"""Pruebas de Fase 4 (AR-09 · AR-10 · RM-004): protocolo E2E `praxeon-relay/1`, interoperabilidad
Python <-> Web Crypto (Node.js) y conector saliente con despacho ASGI en proceso sin bypass de loopback (T2).
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import shutil
import subprocess
from typing import Any

import pytest

from praxeon import workspace_store
from praxeon.desktop.notifications import ApprovalNotifier, RecordingNotifier
from praxeon.domain.events import EventType
from praxeon.server.app import create_app
from praxeon.server.dependencies import RuntimeApplicationService, set_runtime_service
from praxeon.server.remote_connector import RelayHostConnector
from praxeon.server.remote_e2e import (
    ClientHandshakeInitiator,
    E2EAuthError,
    E2EExpiredError,
    E2EHandshakeError,
    E2EReplayError,
    IdentityKeyPair,
    host_accept_client_hello,
)
from praxeon.server.services.remote_devices import RemoteDeviceService, RemoteScope

LOCAL_API_KEY = "praxeon-local-desktop-key-ar09-ar10"
REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_E2E_MODULE = REPO_ROOT / "web" / "src" / "services" / "relayE2E.js"


def test_e2e_handshake_forward_secrecy_replay_aad_and_expiry() -> None:
    host_id = "host_e2e_unit_1234"
    device_id = "dev_e2e_unit_1234"
    conn_id = "conn_e2e_unit_1234"

    host_identity = IdentityKeyPair.generate()
    client_identity = IdentityKeyPair.generate()

    client_hs = ClientHandshakeInitiator(
        identity=client_identity,
        host_id=host_id,
        device_id=device_id,
        conn_id=conn_id,
        expected_host_pub_fp=host_identity.fingerprint,
        mode="session",
    )
    client_hello = client_hs.build_client_hello()

    server_hello, host_sess, _ = host_accept_client_hello(
        host_identity=host_identity,
        host_id=host_id,
        envelope=client_hello,
        lookup_device_pub_key=lambda did: client_identity.public_b64 if did == device_id else None,
    )
    client_sess = client_hs.process_server_hello(server_hello)

    # Cifrado bidireccional c2h y h2c
    f1 = client_sess.encrypt_json({"op": "http_req", "path": "/v1/auth/me", "secret": "s1"})
    assert "s1" not in f1["ct"]
    assert host_sess.decrypt_envelope(f1) == {"op": "http_req", "path": "/v1/auth/me", "secret": "s1"}

    r1 = host_sess.encrypt_json({"op": "http_res", "status": 200})
    assert client_sess.decrypt_envelope(r1) == {"op": "http_res", "status": 200}

    # Anti-replay estricto
    with pytest.raises(E2EReplayError):
        host_sess.decrypt_envelope(f1)

    # Manipulación de cabecera (AAD) detectada antes de avanzar last_recv_seq
    f2 = client_sess.encrypt_json({"op": "ping"})
    tampered = dict(f2, seq=99)
    with pytest.raises(E2EAuthError):
        host_sess.decrypt_envelope(tampered)
    # f2 legítimo sigue descifrándose
    assert host_sess.decrypt_envelope(f2) == {"op": "ping"}

    # Expiración tras 24h fuerza nuevo handshake
    future = host_sess.created_at + (25 * 3600)
    with pytest.raises(E2EExpiredError):
        host_sess.encrypt_json({"op": "ping"}, now=future)

    # Huella incorrecta rechazada en el cliente (defensa MITM)
    bad_hs = ClientHandshakeInitiator(
        identity=client_identity,
        host_id=host_id,
        device_id=device_id,
        conn_id="conn_mitm_000001",
        expected_host_pub_fp="0" * 64,
        mode="session",
    )
    sh2, _, _ = host_accept_client_hello(
        host_identity=host_identity,
        host_id=host_id,
        envelope=bad_hs.build_client_hello(),
        lookup_device_pub_key=lambda _did: client_identity.public_b64,
    )
    with pytest.raises(E2EHandshakeError):
        bad_hs.process_server_hello(sh2)


def test_cross_language_python_host_and_browser_webcrypto_interop() -> None:
    """Prueba viva de interoperabilidad bit-a-bit entre `remote_e2e.py` (Python) y `relayE2E.js` (Web Crypto)."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js no disponible en PATH para prueba cruzada Web Crypto.")

    host_id = "host_interop_123456"
    device_id = "dev_interop_123456"
    conn_id = "conn_interop_123456"
    host_identity = IdentityKeyPair.generate()

    module_url = WEB_E2E_MODULE.as_uri()
    js_driver = f"""
import readline from 'node:readline';
import {{ generateIdentityKeyPair, createClientHandshake }} from {json.dumps(module_url)};

const rl = readline.createInterface({{ input: process.stdin }});
const nextLine = () => new Promise((res) => rl.once('line', (l) => res(JSON.parse(l))));
const emit = (obj) => process.stdout.write(JSON.stringify(obj) + '\\n');

const cfg = await nextLine();
const identity = await generateIdentityKeyPair();
const hs = await createClientHandshake({{
  identity,
  hostId: cfg.host_id,
  deviceId: cfg.device_id,
  connId: cfg.conn_id,
  expectedHostPubFp: cfg.host_pub_fp,
  mode: 'session',
}});
emit({{ client_identity_pub: identity.publicB64, client_hello: hs.clientHello }});

const step2 = await nextLine();
const session = await hs.processServerHello(step2.server_hello);
const c2hFrame = await session.encryptJson({{ op: 'http_req', path: '/v1/auth/me', note: 'hola-webcrypto' }});
emit({{ c2h_frame: c2hFrame }});

const step3 = await nextLine();
const decrypted = await session.decryptEnvelope(step3.h2c_frame);
emit({{ decrypted_h2c: decrypted }});
rl.close();
"""
    proc = subprocess.Popen(
        [node_bin, "--input-type=module", "-e", js_driver],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdin.write(json.dumps({
            "host_id": host_id,
            "device_id": device_id,
            "conn_id": conn_id,
            "host_pub_fp": host_identity.fingerprint,
        }) + "\n")
        proc.stdin.flush()

        out1 = json.loads(proc.stdout.readline())
        client_pub = out1["client_identity_pub"]
        server_hello, host_sess, _ = host_accept_client_hello(
            host_identity=host_identity,
            host_id=host_id,
            envelope=out1["client_hello"],
            lookup_device_pub_key=lambda did: client_pub if did == device_id else None,
        )

        proc.stdin.write(json.dumps({"server_hello": server_hello}) + "\n")
        proc.stdin.flush()

        out2 = json.loads(proc.stdout.readline())
        dec_c2h = host_sess.decrypt_envelope(out2["c2h_frame"])
        assert dec_c2h == {"op": "http_req", "path": "/v1/auth/me", "note": "hola-webcrypto"}

        h2c_frame = host_sess.encrypt_json({"op": "http_res", "status": 200, "msg": "saludo-python"})
        proc.stdin.write(json.dumps({"h2c_frame": h2c_frame}) + "\n")
        proc.stdin.flush()

        out3 = json.loads(proc.stdout.readline())
        assert out3["decrypted_h2c"] == {"op": "http_res", "status": 200, "msg": "saludo-python"}
        proc.wait(timeout=10)
        assert proc.returncode == 0, proc.stderr.read()
    finally:
        if proc.poll() is None:
            proc.kill()


def test_in_process_connector_e2e_pairing_http_ws_and_zero_loopback_bypass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prueba integral del conector en proceso sobre sobres cifrados E2E (sin HTTP a 127.0.0.1)."""
    cache_dir = tmp_path / "ar10_cache"
    ws_desktop = tmp_path / "ws_desktop"
    ws_mobile = tmp_path / "ws_mobile"
    ws_desktop.mkdir()
    ws_mobile.mkdir()

    monkeypatch.setenv("PRAXEON_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("PRAXEON_API_KEY", LOCAL_API_KEY)
    monkeypatch.setenv("PRAXEON_REQUIRE_AUTH", "1")
    monkeypatch.setenv("PRAXEON_ALLOW_FULL_ACCESS", "1")
    monkeypatch.delenv("PRAXEON_ALLOWED_HOSTS", raising=False)

    workspace_store.select_workspace(str(ws_desktop))
    workspace_store.pin_workspace(str(ws_mobile), pinned=True)

    service = RuntimeApplicationService(db_dir=str(cache_dir))
    set_runtime_service(service)
    recorder = RecordingNotifier()
    notifier = ApprovalNotifier(recorder)
    notifier.attach(service.event_bus)

    try:
        app = create_app(service=service)
        remote_devices: RemoteDeviceService = service.get_remote_device_service()
        connector = RelayHostConnector(app=app, remote_devices=remote_devices)
        wire_capture: list[str] = []

        async def _send_to_client(raw: str) -> None:
            wire_capture.append(raw)

        async def _exchange(outbound_from_client: dict[str, Any]) -> dict[str, Any]:
            wire_capture.clear()
            raw_in = json.dumps(outbound_from_client)
            wire_capture.append(raw_in)
            await connector.handle_relay_message(raw_in, _send_to_client)
            assert len(wire_capture) >= 2, "El conector no emitió respuesta por el relay."
            return json.loads(wire_capture[-1])

        async def _run_scenario() -> None:
            # 1. Emparejar un dispositivo con alcance 'total' sobre el túnel E2E (pair_secret y rop_ jamás en claro)
            ch = remote_devices.start_pairing(scope=RemoteScope.TOTAL, device_name="MovilE2E", confirm_total=True)
            pair_id = ch["pair_id"]
            pair_secret = ch["pair_secret"]
            host_fp = ch["host_pub_fp"]
            assert host_fp and len(host_fp) == 64

            client_id = IdentityKeyPair.generate()
            pair_hs = ClientHandshakeInitiator(
                identity=client_id,
                host_id=remote_devices.host_id,
                device_id=f"pair_{pair_id}",
                conn_id="conn_pair_00001",
                expected_host_pub_fp=host_fp,
                mode="pair",
                pair_id=pair_id,
            )
            sh_pair = await _exchange(pair_hs.build_client_hello())
            pair_sess = pair_hs.process_server_hello(sh_pair)

            pair_req = pair_sess.encrypt_json({
                "op": "pair_complete",
                "pair_id": pair_id,
                "pair_secret": pair_secret,
                "device_name": "MovilE2E",
            })
            pair_res_env = await _exchange(pair_req)
            # Verificar que ni pair_secret ni remote_operator_token aparecieron en claro en el relay
            raw_wire_pair = "\n".join(wire_capture)
            assert pair_secret not in raw_wire_pair
            pair_res = pair_sess.decrypt_envelope(pair_res_env)
            assert pair_res["ok"] is True
            device_id = pair_res["data"]["device"]["device_id"]
            op_token = pair_res["data"]["remote_operator_token"]
            assert op_token.startswith("rop_")
            assert op_token not in raw_wire_pair

            # 2. Abrir sesión E2E autenticada con el dispositivo emparejado
            sess_hs = ClientHandshakeInitiator(
                identity=client_id,
                host_id=remote_devices.host_id,
                device_id=device_id,
                conn_id="conn_sess_00001",
                expected_host_pub_fp=host_fp,
                mode="session",
            )
            sh_sess = await _exchange(sess_hs.build_client_hello())
            sess = sess_hs.process_server_hello(sh_sess)

            async def _e2e_http(method: str, path: str, *, query: str = "", headers: dict[str, str] | None = None, json_body: Any = None) -> tuple[int, Any]:
                body_b64 = ""
                hdrs = dict(headers or {})
                if json_body is not None:
                    hdrs.setdefault("content-type", "application/json")
                    body_b64 = base64.b64encode(json.dumps(json_body).encode("utf-8")).decode("ascii")
                req_env = sess.encrypt_json({
                    "op": "http_req",
                    "id": f"r_{sess.send_seq + 1}",
                    "method": method,
                    "path": path,
                    "query": query,
                    "headers": hdrs,
                    "body_b64": body_b64,
                })
                res_env = await _exchange(req_env)
                res_inner = sess.decrypt_envelope(res_env)
                raw_b = base64.b64decode(res_inner["body_b64"]) if res_inner.get("body_b64") else b""
                parsed = json.loads(raw_b.decode("utf-8")) if raw_b else None
                return int(res_inner["status"]), parsed

            # 3. /v1/auth/me refleja transporte relay_e2e y alcance total
            st_me, body_me = await _e2e_http("GET", "/v1/auth/me")
            assert st_me == 200
            assert body_me["data"]["remote"] is True
            assert body_me["data"]["transport"] == "relay_e2e"
            assert body_me["data"]["remote_scope"] == "total"

            # 4. Cero bypass de loopback (T2): /v1/workspace/browse y /v1/remote/devices -> 403
            # incluso si el cliente intenta inyectar X-API-Key local y X-Forwarded-For: 127.0.0.1
            st_browse, _ = await _e2e_http(
                "GET",
                "/v1/workspace/browse",
                headers={"X-API-Key": LOCAL_API_KEY, "X-Forwarded-For": "127.0.0.1"},
            )
            assert st_browse == 403
            st_admin, _ = await _e2e_http("GET", "/v1/remote/devices", headers={"X-API-Key": LOCAL_API_KEY})
            assert st_admin == 403

            # 5. Paridad Full Access (D10) sobre el túnel E2E: sin token -> 403; con X-Remote-Operator-Token -> 201 + aviso OS
            fa_body = {
                "goal": "Ejecución Full Access cifrada E2E",
                "execution_mode": "full_access",
                "full_access_confirmed": True,
                "workspace_root": str(ws_mobile),
            }
            st_no_tok, _ = await _e2e_http("POST", "/v1/sessions", json_body=fa_body)
            assert st_no_tok == 403

            st_fa, body_fa = await _e2e_http(
                "POST",
                "/v1/sessions",
                headers={"X-Remote-Operator-Token": op_token},
                json_body=fa_body,
            )
            assert st_fa == 201, body_fa
            sid = body_fa["data"]["session_id"]
            assert any("Full Access" in t or "Full Access" in b for t, b in recorder.messages)
            # El texto del prompt y el token jamás aparecieron en claro en el relay
            assert "Ejecución Full Access cifrada E2E" not in "\n".join(wire_capture)
            assert op_token not in "\n".join(wire_capture)

            # 6. Stream WebSocket multiplexado en proceso dentro del túnel E2E
            service.event_bus.emit(
                session_id=sid,
                event_type=EventType.ACTION_PROPOSED,
                payload={"step": 1, "tool": "pytest", "secret_marker": "SOLO_CIFRADO_E2E"},
            )
            ws_frames_from_host: list[dict[str, Any]] = []

            async def _collect_ws(raw: str) -> None:
                ws_frames_from_host.append(json.loads(raw))

            open_env = sess.encrypt_json({
                "op": "ws_open",
                "stream_id": "st_live_1",
                "path": f"/v1/sessions/{sid}/stream",
                "query": "after_sequence=0",
            })
            await connector.handle_relay_message(json.dumps(open_env), _collect_ws)
            # Esperar brevemente a que el stream ASGI acepte y envíe el historial cifrado
            for _ in range(40):
                if len(ws_frames_from_host) >= 2:
                    break
                await asyncio.sleep(0.02)

            assert len(ws_frames_from_host) >= 2
            # El relay solo vio texto cifrado; la marca secreta jamás aparece en los sobres
            raw_ws_wire = json.dumps(ws_frames_from_host)
            assert "SOLO_CIFRADO_E2E" not in raw_ws_wire

            decrypted_ws = [sess.decrypt_envelope(env) for env in ws_frames_from_host]
            assert any(m.get("op") == "ws_opened" and m.get("stream_id") == "st_live_1" for m in decrypted_ws)
            assert any(
                m.get("op") == "ws_frame" and "SOLO_CIFRADO_E2E" in str(m.get("text"))
                for m in decrypted_ws
            )

            close_ws_env = sess.encrypt_json({"op": "ws_close", "stream_id": "st_live_1", "code": 1000})
            await connector.handle_relay_message(json.dumps(close_ws_env), _collect_ws)

            # 7. Pausa inmediata corta sesiones E2E activas
            remote_devices.set_paused(True)
            closed_n = await connector.on_pause()
            assert closed_n == 1

        asyncio.run(_run_scenario())
    finally:
        notifier.detach()
        set_runtime_service(None)
