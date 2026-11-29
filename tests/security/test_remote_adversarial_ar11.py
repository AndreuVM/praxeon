"""Batería adversaria de Fase 5 (AR-11 · RM-005): relay comprometido, fuzz de protocolo,
escalada de alcance, suplantación de loopback (T2), rotación de claves de host y tokens de operador,
y detección de anomalías en auditoría remota.
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import pytest
from fastapi.testclient import TestClient

from praxeon import workspace_store
from praxeon.relay.protocol import ProtocolError, parse_envelope, validate_forward_envelope
from praxeon.server.app import create_app
from praxeon.server.dependencies import RuntimeApplicationService, set_runtime_service
from praxeon.server.remote_connector import RelayHostConnector
from praxeon.server.remote_e2e import (
    ClientHandshakeInitiator,
    E2EHandshakeError,
    IdentityKeyPair,
    build_frame_aad,
    build_nonce,
    b64encode,
    host_accept_client_hello,
)
from praxeon.server.services.remote_devices import RemoteDeviceService, RemoteScope

LOCAL_API_KEY = "praxeon-local-desktop-key-ar11-adv"
LOCAL_OPERATOR_KEY = "praxeon-local-operator-key-ar11-adv"


@pytest.fixture
def adv_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    cache_dir = tmp_path / "ar11_cache"
    ws_main = tmp_path / "ws_adv_main"
    ws_main.mkdir()

    monkeypatch.setenv("PRAXEON_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("PRAXEON_API_KEY", LOCAL_API_KEY)
    monkeypatch.setenv("PRAXEON_OPERATOR_KEY", LOCAL_OPERATOR_KEY)
    monkeypatch.setenv("PRAXEON_REQUIRE_AUTH", "1")
    monkeypatch.setenv("PRAXEON_ALLOW_FULL_ACCESS", "1")
    monkeypatch.delenv("PRAXEON_ALLOWED_HOSTS", raising=False)

    workspace_store.select_workspace(str(ws_main))
    service = RuntimeApplicationService(db_dir=str(cache_dir))
    set_runtime_service(service)
    app = create_app(service=service)
    with TestClient(app) as client:
        yield {
            "app": app,
            "client": client,
            "service": service,
            "remote_devices": service.get_remote_device_service(),
            "ws_main": str(ws_main),
        }
    set_runtime_service(None)


def _local_headers() -> dict[str, str]:
    return {"X-API-Key": LOCAL_API_KEY}


async def _pair_over_connector(
    connector: RelayHostConnector,
    remote_devices: RemoteDeviceService,
    *,
    scope: RemoteScope,
    name: str,
    confirm_total: bool = False,
) -> dict[str, Any]:
    ch = remote_devices.start_pairing(scope=scope, device_name=name, confirm_total=confirm_total)
    identity = IdentityKeyPair.generate()
    hs = ClientHandshakeInitiator(
        identity=identity,
        host_id=remote_devices.host_id,
        device_id=f"pair_{ch['pair_id']}",
        conn_id=f"conn_pair_{ch['pair_id']}",
        expected_host_pub_fp=ch["host_pub_fp"],
        mode="pair",
        pair_id=ch["pair_id"],
    )
    out: list[str] = []

    async def _send(raw: str) -> None:
        out.append(raw)

    await connector.handle_relay_message(json.dumps(hs.build_client_hello()), _send)
    sess = hs.process_server_hello(json.loads(out[-1]))
    out.clear()

    req = sess.encrypt_json({
        "op": "pair_complete",
        "pair_id": ch["pair_id"],
        "pair_secret": ch["pair_secret"],
        "device_name": name,
    })
    await connector.handle_relay_message(json.dumps(req), _send)
    res = sess.decrypt_envelope(json.loads(out[-1]))
    assert res["ok"] is True
    return {
        "identity": identity,
        "device_id": res["data"]["device"]["device_id"],
        "operator_token": res["data"].get("remote_operator_token"),
        "tokens": res["data"]["tokens"],
        "challenge": ch,
    }


async def _open_e2e_session(
    connector: RelayHostConnector,
    remote_devices: RemoteDeviceService,
    *,
    identity: IdentityKeyPair,
    device_id: str,
    conn_id: str,
    expected_fp: str | None = None,
) -> Any:
    hs = ClientHandshakeInitiator(
        identity=identity,
        host_id=remote_devices.host_id,
        device_id=device_id,
        conn_id=conn_id,
        expected_host_pub_fp=expected_fp or str(remote_devices.host_pub_fp),
        mode="session",
    )
    out: list[str] = []

    async def _send(raw: str) -> None:
        out.append(raw)

    await connector.handle_relay_message(json.dumps(hs.build_client_hello()), _send)
    assert out, "El conector rechazó el handshake."
    env = json.loads(out[-1])
    if env.get("type") == "e2e_close":
        raise E2EHandshakeError(env.get("reason") or "handshake_closed")
    return hs.process_server_hello(env)


def test_compromised_relay_tamper_replay_reorder_and_injection_all_fail_closed(adv_env: dict[str, Any]) -> None:
    """Simula un relay malicioso que altera AAD/ciphertext, reenvía, reordena e inyecta peticiones falsas."""
    app = adv_env["app"]
    remote_devices: RemoteDeviceService = adv_env["remote_devices"]
    ws_main: str = adv_env["ws_main"]
    connector = RelayHostConnector(app=app, remote_devices=remote_devices)

    async def _scenario() -> None:
        paired = await _pair_over_connector(
            connector, remote_devices, scope=RemoteScope.TOTAL, name="AdvPhone", confirm_total=True
        )
        dev_id = paired["device_id"]
        op_token = paired["operator_token"]

        # 1. Ataque de manipulación de AAD / 1 bit en ciphertext -> host emite e2e_close y derriba sesión
        sess1 = await _open_e2e_session(
            connector, remote_devices, identity=paired["identity"], device_id=dev_id, conn_id="conn_adv_0001"
        )
        legit = sess1.encrypt_json({"op": "http_req", "id": "req1", "method": "GET", "path": "/v1/auth/me"})
        tampered_ct_bytes = bytearray(base64.b64decode(legit["ct"]))
        tampered_ct_bytes[0] ^= 0x01
        tampered_frame = dict(legit, ct=b64encode(bytes(tampered_ct_bytes)))

        replies: list[dict[str, Any]] = []

        async def _capture(raw: str) -> None:
            replies.append(json.loads(raw))

        await connector.handle_relay_message(json.dumps(tampered_frame), _capture)
        assert replies and replies[-1]["type"] == "e2e_close"
        assert (dev_id, "conn_adv_0001") not in connector._peers

        # 2. Ataque de replay y reordenación -> rechazado con e2e_close y sin doble ejecución
        sess2 = await _open_e2e_session(
            connector, remote_devices, identity=paired["identity"], device_id=dev_id, conn_id="conn_adv_0002"
        )
        f1 = sess2.encrypt_json({"op": "http_req", "id": "r1", "method": "GET", "path": "/v1/auth/me"})
        f2 = sess2.encrypt_json({"op": "http_req", "id": "r2", "method": "GET", "path": "/v1/workspace/known"})

        # Relay entrega primero f2 (reordenado) -> aceptado; luego entrega f1 (seq=1 < last=2) -> RECHAZADO
        replies.clear()
        await connector.handle_relay_message(json.dumps(f2), _capture)
        assert replies[-1]["type"] == "e2e_frame"
        replies.clear()
        await connector.handle_relay_message(json.dumps(f1), _capture)
        assert replies[-1]["type"] == "e2e_close"

        # 3. Ataque de inyección ciega por el relay (clave AES inventada por el atacante)
        sess3 = await _open_e2e_session(
            connector, remote_devices, identity=paired["identity"], device_id=dev_id, conn_id="conn_adv_0003"
        )
        attacker_key = AESGCM.generate_key(bit_length=256)
        fake_nonce = build_nonce(b"\x01\x02\x03\x04", 1)
        fake_aad = build_frame_aad(
            host_id=remote_devices.host_id,
            device_id=dev_id,
            conn_id="conn_adv_0003",
            direction="c2h",
            seq=1,
        )
        forged_ct = AESGCM(attacker_key).encrypt(
            fake_nonce,
            json.dumps({
                "op": "http_req",
                "id": "evil",
                "method": "POST",
                "path": "/v1/sessions",
                "headers": {"X-Remote-Operator-Token": op_token, "content-type": "application/json"},
                "body_b64": base64.b64encode(json.dumps({
                    "goal": "inyeccion_del_relay",
                    "execution_mode": "full_access",
                    "full_access_confirmed": True,
                    "workspace_root": ws_main,
                }).encode()).decode(),
            }).encode(),
            fake_aad,
        )
        replies.clear()
        await connector.handle_relay_message(
            json.dumps({
                "v": 1,
                "type": "e2e_frame",
                "host_id": remote_devices.host_id,
                "device_id": dev_id,
                "conn_id": "conn_adv_0003",
                "dir": "c2h",
                "seq": 1,
                "ct": b64encode(forged_ct),
            }),
            _capture,
        )
        assert replies[-1]["type"] == "e2e_close"
        # Jamás se creó ninguna sesión inyectada
        assert all(s.get("goal") != "inyeccion_del_relay" for s in adv_env["service"].list_sessions())

    asyncio.run(_scenario())


def test_adversarial_scope_escalation_impersonation_mitm_and_loopback_spoofing(adv_env: dict[str, Any]) -> None:
    """Prueba escalada `ver`->`total`, `controlar`->Full Access, suplantación de identidad, MITM y T2."""
    app = adv_env["app"]
    remote_devices: RemoteDeviceService = adv_env["remote_devices"]
    ws_main: str = adv_env["ws_main"]
    connector = RelayHostConnector(app=app, remote_devices=remote_devices)

    async def _scenario() -> None:
        dev_ver = await _pair_over_connector(connector, remote_devices, scope=RemoteScope.VER, name="SoloVer")
        dev_ctrl = await _pair_over_connector(connector, remote_devices, scope=RemoteScope.CONTROLAR, name="Control")
        dev_tot = await _pair_over_connector(
            connector, remote_devices, scope=RemoteScope.TOTAL, name="Total", confirm_total=True
        )

        # 1. El dispositivo 'ver' intenta suplantar el device_id de 'total' usando su propia clave privada -> rechazado
        with pytest.raises(E2EHandshakeError):
            await _open_e2e_session(
                connector,
                remote_devices,
                identity=dev_ver["identity"],
                device_id=dev_tot["device_id"],
                conn_id="conn_impersonate_1",
            )

        # 2. El dispositivo 'ver' intenta inyectar cabeceras locales y escalar a creación/Full Access -> 403
        sess_ver = await _open_e2e_session(
            connector, remote_devices, identity=dev_ver["identity"], device_id=dev_ver["device_id"], conn_id="conn_ver_0001"
        )

        async def _call(sess: Any, method: str, path: str, headers: dict[str, str] | None = None, body: Any = None) -> int:
            out: list[str] = []

            async def _s(raw: str) -> None:
                out.append(raw)

            hdrs = dict(headers or {})
            b64 = ""
            if body is not None:
                hdrs["content-type"] = "application/json"
                b64 = base64.b64encode(json.dumps(body).encode()).decode()
            env = sess.encrypt_json({
                "op": "http_req",
                "id": f"r{sess.send_seq + 1}",
                "method": method,
                "path": path,
                "headers": hdrs,
                "body_b64": b64,
            })
            await connector.handle_relay_message(json.dumps(env), _s)
            res = sess.decrypt_envelope(json.loads(out[-1]))
            return int(res["status"])

        assert await _call(
            sess_ver,
            "POST",
            "/v1/sessions",
            headers={
                "X-API-Key": LOCAL_API_KEY,
                "Authorization": f"Bearer {LOCAL_API_KEY}",
                "X-Forwarded-For": "127.0.0.1",
                "X-Remote-Scope": "total",
                "X-Remote-Operator-Token": dev_tot["operator_token"],
            },
            body={"goal": "escalada", "execution_mode": "local_restricted", "workspace_root": ws_main},
        ) == 403

        # 3. El dispositivo 'controlar' intenta Full Access incluso robando un token de operador -> 403
        sess_ctrl = await _open_e2e_session(
            connector, remote_devices, identity=dev_ctrl["identity"], device_id=dev_ctrl["device_id"], conn_id="conn_ctrl_001"
        )
        assert await _call(
            sess_ctrl,
            "POST",
            "/v1/sessions",
            headers={"X-Remote-Operator-Token": dev_tot["operator_token"]},
            body={"goal": "fa_desde_controlar", "execution_mode": "full_access", "full_access_confirmed": True, "workspace_root": ws_main},
        ) == 403

        # 4. Incluso el dispositivo 'total' jamás pasa por local loopback en rutas administrativas / de host (T2)
        sess_tot = await _open_e2e_session(
            connector, remote_devices, identity=dev_tot["identity"], device_id=dev_tot["device_id"], conn_id="conn_tot_0001"
        )
        for method, path in [
            ("GET", "/v1/workspace/browse"),
            ("PUT", "/v1/workspace"),
            ("GET", "/v1/remote/devices"),
            ("POST", "/v1/remote/pause"),
            ("GET", "/v1/remote/audit"),
            ("GET", "/v1/remote/audit/summary"),
            ("POST", "/v1/remote/host-identity/rotate"),
            ("DELETE", "/v1/sessions/cualquiera"),
        ]:
            assert await _call(
                sess_tot,
                method,
                path,
                headers={"X-API-Key": LOCAL_API_KEY, "X-Forwarded-For": "127.0.0.1"},
            ) == 403, f"{method} {path} debería devolver 403 sobre E2E"

        # 5. Reutilización de QR ya consumido sobre relay -> handshake rechazado
        ch_used = dev_ver["challenge"]
        with pytest.raises(E2EHandshakeError):
            hs_reuse = ClientHandshakeInitiator(
                identity=IdentityKeyPair.generate(),
                host_id=remote_devices.host_id,
                device_id=f"pair_{ch_used['pair_id']}",
                conn_id="conn_reuse_001",
                expected_host_pub_fp=ch_used["host_pub_fp"],
                mode="pair",
                pair_id=ch_used["pair_id"],
            )
            out_reuse: list[str] = []

            async def _cap(raw: str) -> None:
                out_reuse.append(raw)

            await connector.handle_relay_message(json.dumps(hs_reuse.build_client_hello()), _cap)
            if out_reuse and json.loads(out_reuse[-1]).get("type") == "e2e_close":
                raise E2EHandshakeError("qr_already_consumed")

        # 6. MITM sustituyendo la clave pública del host en server_hello -> cliente aborta antes de enviar pair_secret
        ch_fresh = remote_devices.start_pairing(scope=RemoteScope.VER, device_name="MITMTest")
        mitm_host_id = IdentityKeyPair.generate()
        victim_client_id = IdentityKeyPair.generate()
        hs_victim = ClientHandshakeInitiator(
            identity=victim_client_id,
            host_id=remote_devices.host_id,
            device_id=f"pair_{ch_fresh['pair_id']}",
            conn_id="conn_mitm_0001",
            expected_host_pub_fp=ch_fresh["host_pub_fp"],
            mode="pair",
            pair_id=ch_fresh["pair_id"],
        )
        mitm_server_hello, _, _ = host_accept_client_hello(
            host_identity=mitm_host_id,
            host_id=remote_devices.host_id,
            envelope=hs_victim.build_client_hello(),
            lookup_device_pub_key=lambda _d: None,
            validate_pair_id=lambda _p: True,
        )
        with pytest.raises(E2EHandshakeError):
            hs_victim.process_server_hello(mitm_server_hello)

    asyncio.run(_scenario())


def test_key_and_operator_token_rotation_and_audit_anomaly_summary(adv_env: dict[str, Any]) -> None:
    """Valida rotación de identidad ECDSA del host, rotación de X-Remote-Operator-Token y alertas de auditoría."""
    client: TestClient = adv_env["client"]
    app = adv_env["app"]
    remote_devices: RemoteDeviceService = adv_env["remote_devices"]
    ws_main: str = adv_env["ws_main"]
    connector: RelayHostConnector = app.state.relay_connector

    async def _scenario() -> None:
        paired = await _pair_over_connector(
            connector, remote_devices, scope=RemoteScope.TOTAL, name="RotPhone", confirm_total=True
        )
        dev_id = paired["device_id"]
        old_op_token = paired["operator_token"]
        old_jwt = paired["tokens"]["access_token"]
        old_fp = str(remote_devices.host_pub_fp)

        # Abrir sesión E2E activa con la huella antigua
        _ = await _open_e2e_session(
            connector, remote_devices, identity=paired["identity"], device_id=dev_id, conn_id="conn_rot_0001", expected_fp=old_fp
        )
        assert len(connector._peers) == 1

        # 1. Rotar identidad P-256 del host desde el escritorio local
        r_rot_host = client.post("/v1/remote/host-identity/rotate", headers=_local_headers())
        assert r_rot_host.status_code == 200, r_rot_host.text
        rot_data = r_rot_host.json()["data"]
        new_fp = rot_data["new_fingerprint"]
        assert rot_data["previous_fingerprint"] == old_fp
        assert new_fp != old_fp
        assert rot_data["disconnected_e2e"] == 1
        assert len(connector._peers) == 0

        # Cliente fijado a la huella antigua es rechazado; con la huella nueva vuelve a conectar
        with pytest.raises(E2EHandshakeError):
            await _open_e2e_session(
                connector, remote_devices, identity=paired["identity"], device_id=dev_id, conn_id="conn_rot_old", expected_fp=old_fp
            )
        sess_new = await _open_e2e_session(
            connector, remote_devices, identity=paired["identity"], device_id=dev_id, conn_id="conn_rot_new", expected_fp=new_fp
        )
        assert sess_new.host_id == remote_devices.host_id

        # 2. Rotar el token de operador del dispositivo 'total' desde el escritorio
        r_rot_tok = client.post(f"/v1/remote/devices/{dev_id}/rotate-operator-token", headers=_local_headers())
        assert r_rot_tok.status_code == 200, r_rot_tok.text
        new_op_token = r_rot_tok.json()["data"]["remote_operator_token"]
        assert new_op_token.startswith("rop_")
        assert new_op_token != old_op_token

        # El JWT anterior quedó invalidado al subir token_version -> 401
        assert client.get("/v1/auth/me", headers={"Authorization": f"Bearer {old_jwt}"}).status_code == 401

        # Reabrir sesión E2E: token antiguo -> 403; token nuevo -> 201
        sess_after = await _open_e2e_session(
            connector, remote_devices, identity=paired["identity"], device_id=dev_id, conn_id="conn_rot_after", expected_fp=new_fp
        )

        async def _post_fa(tok: str) -> int:
            out: list[str] = []

            async def _s(raw: str) -> None:
                out.append(raw)

            env = sess_after.encrypt_json({
                "op": "http_req",
                "id": f"fa_{sess_after.send_seq + 1}",
                "method": "POST",
                "path": "/v1/sessions",
                "headers": {"content-type": "application/json", "X-Remote-Operator-Token": tok},
                "body_b64": base64.b64encode(json.dumps({
                    "goal": "fa_rotado",
                    "execution_mode": "full_access",
                    "full_access_confirmed": True,
                    "workspace_root": ws_main,
                }).encode()).decode(),
            })
            await connector.handle_relay_message(json.dumps(env), _s)
            return int(sess_after.decrypt_envelope(json.loads(out[-1]))["status"])

        assert await _post_fa(old_op_token) == 403
        assert await _post_fa(new_op_token) == 201

    asyncio.run(_scenario())

    # 3. Provocar 3 denegaciones remotas adicionales y comprobar el resumen/alertas de auditoría
    for _ in range(3):
        adv_env["service"].get_remote_security_guard().audit.record(
            method="GET",
            path="/v1/workspace/browse",
            status=403,
            device_id="dev_probe",
            device_name="Probe",
            scope="ver",
            outcome="denied",
        )
    r_sum = client.get("/v1/remote/audit/summary?limit=100", headers=_local_headers())
    assert r_sum.status_code == 200
    summary = r_sum.json()["data"]
    assert summary["denied"] >= 3
    codes = {a["code"] for a in summary["anomalies"]}
    assert "repeated_denials" in codes


def test_protocol_fuzz_malformed_inputs_never_crash() -> None:
    """Fuzz básico del analizador del protocolo del relay: toda entrada corrupta falla cerrado con ProtocolError."""
    malformed_raw_cases = [
        "",
        "no es json",
        "[]",
        "null",
        "{}",
        json.dumps({"v": 99, "type": "ping"}),
        json.dumps({"v": 1, "type": "desconocido"}),
        "{" + ("x" * 2048),
    ]
    for raw in malformed_raw_cases:
        with pytest.raises(ProtocolError):
            parse_envelope(raw, max_bytes=1024)

    malformed_forward_cases: list[dict[str, Any]] = [
        {"v": 1, "type": "e2e_frame", "dir": "c2h", "host_id": "host_12345678", "device_id": "dev_12345678", "conn_id": "conn_12345678", "seq": True, "ct": "AA=="},
        {"v": 1, "type": "e2e_frame", "dir": "c2h", "host_id": "host_12345678", "device_id": "dev_12345678", "conn_id": "conn_12345678", "seq": -5, "ct": "AA=="},
        {"v": 1, "type": "e2e_frame", "dir": "c2h", "host_id": "host_12345678", "device_id": "dev_12345678", "conn_id": "conn_12345678", "seq": 1, "ct": ""},
        {"v": 1, "type": "e2e_frame", "dir": "h2c", "host_id": "host_12345678", "device_id": "dev_12345678", "conn_id": "conn_12345678", "seq": 1, "ct": "AA=="},
        {"v": 1, "type": "e2e_frame", "dir": "c2h", "host_id": "otro_host_999", "device_id": "dev_12345678", "conn_id": "conn_12345678", "seq": 1, "ct": "AA=="},
        {"v": 1, "type": "e2e_frame", "dir": "c2h", "host_id": "host_12345678", "device_id": "bad!", "conn_id": "conn_12345678", "seq": 1, "ct": "AA=="},
        {"v": 1, "type": "e2e_handshake", "dir": "c2h", "host_id": "host_12345678", "device_id": "dev_12345678", "conn_id": "conn_12345678", "payload": "no-es-dict"},
    ]
    for env in malformed_forward_cases:
        parsed, _ = parse_envelope(json.dumps(env), max_bytes=1024)
        with pytest.raises(ProtocolError):
            validate_forward_envelope(
                parsed,
                expected_dir="c2h",
                expected_host_id="host_12345678",
                expected_device_id="dev_12345678",
                expected_conn_id="conn_12345678",
            )
