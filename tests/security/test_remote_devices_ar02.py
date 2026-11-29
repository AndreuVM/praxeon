"""Pruebas de seguridad AR-02 (RM-002 1/3): identidad persistente de dispositivos remotos,
emparejamiento físico QR, alcances `ver`/`controlar`/`total`, contexto ASGI `scope["praxeon.remote"]`
y revocación/pausa con cierre inmediato de WebSockets activos.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from praxeon.server.app import create_app
from praxeon.server.auth_deps import effective_client_host, is_local_request
from praxeon.server.dependencies import RuntimeApplicationService, set_runtime_service
from praxeon.server.services.remote_devices import (
    REMOTE_SCOPE_KEY,
    RemoteDeviceContext,
    RemoteDeviceService,
    RemoteScope,
)

LOCAL_API_KEY = "praxeon-local-desktop-ephemeral-key-0001"
LOCAL_OPERATOR_KEY = "praxeon-local-operator-key-0001"


@pytest.fixture
def remote_env(tmp_path, monkeypatch):
    cache_dir = str(tmp_path / "remote_cache")
    monkeypatch.setenv("PRAXEON_API_KEY", LOCAL_API_KEY)
    monkeypatch.setenv("PRAXEON_OPERATOR_KEY", LOCAL_OPERATOR_KEY)
    monkeypatch.setenv("PRAXEON_REQUIRE_AUTH", "1")
    monkeypatch.delenv("PRAXEON_REMOTE_JWT_SECRET", raising=False)
    monkeypatch.delenv("PRAXEON_REMOTE_OPERATOR_KEY", raising=False)
    service = RuntimeApplicationService(db_dir=cache_dir)
    set_runtime_service(service)
    app = create_app(service=service)
    client = TestClient(app)
    yield {"cache_dir": cache_dir, "service": service, "app": app, "client": client}
    set_runtime_service(None)


def _local_headers() -> dict[str, str]:
    return {"X-API-Key": LOCAL_API_KEY}


def _pair_device(
    client: TestClient,
    *,
    scope: str = "ver",
    confirm_total: bool = False,
    device_name: str = "Pixel de pruebas",
    use_manual_code: bool = False,
) -> dict[str, Any]:
    start = client.post(
        "/v1/remote/pair/start",
        json={"scope": scope, "confirm_total": confirm_total, "device_name": device_name},
        headers=_local_headers(),
    )
    assert start.status_code == 201, start.text
    challenge = start.json()["data"]
    payload = (
        {"manual_code": challenge["manual_code"], "device_name": device_name}
        if use_manual_code
        else {"pair_id": challenge["pair_id"], "pair_secret": challenge["pair_secret"], "device_name": device_name}
    )
    completed = client.post("/v1/remote/pair/complete", json=payload)
    assert completed.status_code == 200, completed.text
    client.cookies.clear()
    return {"challenge": challenge, "paired": completed.json()["data"]}


def test_pairing_physical_local_only_entropy_ttl_and_single_use(remote_env):
    client: TestClient = remote_env["client"]

    # 1. Por defecto el alcance es `ver` y el secreto tiene >= 128 bits (24 bytes urlsafe -> 32 chars = 192 bits)
    r_default = client.post("/v1/remote/pair/start", json={}, headers=_local_headers())
    assert r_default.status_code == 201
    ch = r_default.json()["data"]
    assert ch["scope"] == "ver"
    assert ch["expires_in"] == 120
    assert len(ch["pair_secret"]) >= 32
    assert ch["qr_payload"]["v"] == 1
    assert ch["qr_payload"]["pair_id"] == ch["pair_id"]

    # 2. Alcance `total` exige confirmación explícita en el escritorio
    r_total_no_confirm = client.post(
        "/v1/remote/pair/start",
        json={"scope": "total", "confirm_total": False},
        headers=_local_headers(),
    )
    assert r_total_no_confirm.status_code == 400

    # 3. Proxy inverso (X-Forwarded-For) NO puede iniciar emparejamiento ni gestionar dispositivos
    r_proxied = client.post(
        "/v1/remote/pair/start",
        json={"scope": "ver"},
        headers={**_local_headers(), "X-Forwarded-For": "203.0.113.10"},
    )
    assert r_proxied.status_code == 403

    # 4. Secreto erróneo rechazado con 401 genérico
    r_wrong = client.post(
        "/v1/remote/pair/complete",
        json={"pair_id": ch["pair_id"], "pair_secret": "secreto-equivocado-1234567890"},
    )
    assert r_wrong.status_code == 401

    # 5. Consumo único: primer canje funciona, segundo canje del mismo QR falla con 401
    r_ok = client.post(
        "/v1/remote/pair/complete",
        json={"pair_id": ch["pair_id"], "pair_secret": ch["pair_secret"], "device_name": "iPhone"},
    )
    assert r_ok.status_code == 200
    assert "remote_operator_token" not in r_ok.json()["data"]

    r_replay = client.post(
        "/v1/remote/pair/complete",
        json={"pair_id": ch["pair_id"], "pair_secret": ch["pair_secret"], "device_name": "Atacante"},
    )
    assert r_replay.status_code == 401
    client.cookies.clear()

    # 6. Emparejamiento con manual_code funciona igual
    manual = _pair_device(client, scope="controlar", use_manual_code=True)
    assert manual["paired"]["device"]["scope"] == "controlar"


def test_pairing_challenge_expiration_rejected(tmp_path):
    svc = RemoteDeviceService(db_path=str(tmp_path / "exp_remote.db"))
    ch = svc.start_pairing(scope=RemoteScope.VER, ttl_seconds=30)
    # Forzar caducidad en BD para no dormir 30 s
    conn = svc._store._get_connection()
    try:
        with conn:
            conn.execute("UPDATE pairing_challenges SET expires_at = ? WHERE pair_id = ?", (time.time() - 5.0, ch["pair_id"]))
    finally:
        svc._store._close_conn(conn)

    with pytest.raises(ValueError):
        svc.complete_pairing(pair_id=ch["pair_id"], pair_secret=ch["pair_secret"])


def test_device_identity_persists_across_ephemeral_desktop_restarts(remote_env, monkeypatch):
    """Simula reinicio de `praxeon app` con nuevos PRAXEON_API_KEY y PRAXEON_SECRET_KEY efímeros."""
    client: TestClient = remote_env["client"]
    cache_dir: str = remote_env["cache_dir"]

    host_id_1 = remote_env["service"].get_remote_device_service().host_id
    paired = _pair_device(client, scope="controlar", device_name="Móvil Persistente")["paired"]
    access_token = paired["tokens"]["access_token"]
    refresh_token = paired["tokens"]["refresh_token"]
    device_id = paired["device"]["device_id"]

    # Reinicio simulado: nuevo token efímero local y nuevo secreto JWT maestro
    monkeypatch.setenv("PRAXEON_API_KEY", "nuevo-token-efimero-de-escritorio-9999")
    monkeypatch.setenv("PRAXEON_SECRET_KEY", "z" * 48)
    restarted_service = RuntimeApplicationService(db_dir=cache_dir)
    set_runtime_service(restarted_service)
    restarted_app = create_app(service=restarted_service)
    restarted_client = TestClient(restarted_app)

    assert restarted_service.get_remote_device_service().host_id == host_id_1

    # El access token del dispositivo sigue funcionando sin re-emparejar
    me = restarted_client.get("/v1/auth/me", headers={"Authorization": f"Bearer {access_token}"})
    assert me.status_code == 200
    data = me.json()["data"]
    assert data["remote"] is True
    assert data["device_id"] == device_id
    assert data["remote_scope"] == "controlar"

    # El refresh token rota limpiamente tras el reinicio y no permite reutilización
    ref = restarted_client.post("/v1/remote/token/refresh", json={"refresh_token": refresh_token})
    assert ref.status_code == 200
    restarted_client.cookies.clear()
    new_access = ref.json()["data"]["tokens"]["access_token"]
    assert restarted_client.get("/v1/auth/me", headers={"Authorization": f"Bearer {new_access}"}).status_code == 200
    assert restarted_client.post("/v1/remote/token/refresh", json={"refresh_token": refresh_token}).status_code == 401


def test_scopes_rbac_boundaries_and_total_operator_token_separation(remote_env):
    client: TestClient = remote_env["client"]
    remote_svc = remote_env["service"].get_remote_device_service()

    dev_ver = _pair_device(client, scope="ver", device_name="SoloVer")["paired"]
    dev_ctrl = _pair_device(client, scope="controlar", device_name="Control")["paired"]
    dev_tot = _pair_device(client, scope="total", confirm_total=True, device_name="TotalFA")["paired"]

    h_ver = {"Authorization": f"Bearer {dev_ver['tokens']['access_token']}"}
    h_ctrl = {"Authorization": f"Bearer {dev_ctrl['tokens']['access_token']}"}
    h_tot = {"Authorization": f"Bearer {dev_tot['tokens']['access_token']}"}

    # Ningún dispositivo remoto recibe ADMIN_SETTINGS ni puede gestionar /v1/remote ni /v1/mcp
    for hdr, expected_scope in ((h_ver, "ver"), (h_ctrl, "controlar"), (h_tot, "total")):
        me = client.get("/v1/auth/me", headers=hdr)
        assert me.status_code == 200
        d = me.json()["data"]
        assert d["remote"] is True
        assert d["remote_scope"] == expected_scope
        assert d["role"] != "admin"
        assert "admin:settings" not in d["permissions"]
        assert client.get("/v1/mcp/servers", headers=hdr).status_code == 403
        assert client.get("/v1/remote/devices", headers=hdr).status_code == 403
        assert client.post("/v1/remote/pair/start", json={"scope": "ver"}, headers=hdr).status_code == 403
        assert client.post("/v1/remote/pause", headers=hdr).status_code == 403

    # `ver` lee sesiones pero no crea
    assert client.get("/v1/sessions", headers=h_ver).status_code == 200
    assert client.post("/v1/sessions", json={"goal": "intento lectura"}, headers=h_ver).status_code == 403

    # `controlar` lee y crea sesiones (indicando workspace conocido), pero no muta workspace (ADMIN_SETTINGS)
    known_ws = client.get("/v1/workspace", headers=h_ctrl).json()["data"]["path"]
    assert client.get("/v1/sessions", headers=h_ctrl).status_code == 200
    assert client.post("/v1/sessions", json={"goal": "mision controlar", "workspace_root": known_ws}, headers=h_ctrl).status_code == 201
    assert client.put("/v1/workspace", json={"path": "."}, headers=h_ctrl).status_code == 403

    # `total` obtiene un remote_operator_token único distinto de las claves locales y nunca expuesto al listar
    op_tok = dev_tot.get("remote_operator_token")
    assert isinstance(op_tok, str) and op_tok.startswith("rop_")
    tot_id = dev_tot["device"]["device_id"]
    ctrl_id = dev_ctrl["device"]["device_id"]

    assert remote_svc.verify_remote_operator_token(tot_id, op_tok) is True
    assert remote_svc.verify_remote_operator_token(tot_id, LOCAL_API_KEY) is False
    assert remote_svc.verify_remote_operator_token(tot_id, LOCAL_OPERATOR_KEY) is False
    assert remote_svc.verify_remote_operator_token(ctrl_id, op_tok) is False

    # La lista de dispositivos nunca filtra hashes ni secretos
    listed = client.get("/v1/remote/devices", headers=_local_headers())
    assert listed.status_code == 200
    raw_text = listed.text
    assert op_tok not in raw_text
    assert "operator_key_hash" not in raw_text
    assert "operator_key_salt" not in raw_text

    # Logout del dispositivo revoca su access_token de inmediato
    assert client.post("/v1/remote/logout", headers=h_ver).status_code == 200
    assert client.get("/v1/auth/me", headers=h_ver).status_code == 401


@pytest.mark.asyncio
async def test_asgi_injected_remote_context_prevents_loopback_bypass(remote_env):
    """Verifica T2: un conector ASGI en proceso con socket 127.0.0.1 y `scope['praxeon.remote']`
    NUNCA hereda privilegios locales, respeta revocación y aplica el alcance autoritativo de BD.
    """
    client: TestClient = remote_env["client"]
    app = remote_env["app"]
    paired = _pair_device(client, scope="ver", device_name="RelayPhone")["paired"]
    dev_id = paired["device"]["device_id"]

    # Envoltorio ASGI que simula al conector inyectando scope["praxeon.remote"] con peer 127.0.0.1
    # e intenta incluso declarar scope=TOTAL para comprobar que el servidor impone el alcance de BD (`ver`).
    injected_ctx = RemoteDeviceContext(
        device_id=dev_id,
        device_name="RelayPhone",
        scope=RemoteScope.TOTAL,
        transport="relay_e2e",
        verified=True,
    )

    class _InjectRemoteMiddleware:
        def __init__(self, inner_app: Any) -> None:
            self.inner_app = inner_app

        async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
            patched = dict(scope)
            patched["client"] = ("127.0.0.1", 54321)
            patched[REMOTE_SCOPE_KEY] = injected_ctx
            await self.inner_app(patched, receive, send)

    # Comprobación unitaria directa de effective_client_host e is_local_request
    fake_conn = type(
        "FakeConn",
        (),
        {
            "scope": {REMOTE_SCOPE_KEY: injected_ctx},
            "headers": {},
            "client": type("Addr", (), {"host": "127.0.0.1"})(),
            "state": type("St", (), {})(),
        },
    )()
    assert effective_client_host(fake_conn) == "remote:relay_e2e"
    assert is_local_request(fake_conn) is False

    transport = httpx.ASGITransport(app=_InjectRemoteMiddleware(app))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as ac:
        # 1. Autenticado como remoto relay_e2e pero acotado al alcance real en BD (`ver`, no `total`)
        me = await ac.get("/v1/auth/me")
        assert me.status_code == 200
        d = me.json()["data"]
        assert d["remote"] is True
        assert d["transport"] == "relay_e2e"
        assert d["remote_scope"] == "ver"

        # 2. No puede crear sesiones (`ver`), ni gestionar /v1/remote, ni abrir carpetas locales
        assert (await ac.post("/v1/sessions", json={"goal": "escalada"})).status_code == 403
        assert (await ac.post("/v1/remote/pair/start", json={"scope": "ver"})).status_code == 403
        assert (await ac.post("/v1/skills/open-folder")).status_code == 403

        # 3. Al pausar acceso remoto responde 503 de inmediato
        assert client.post("/v1/remote/pause", headers=_local_headers()).status_code == 200
        assert (await ac.get("/v1/auth/me")).status_code == 503
        assert client.post("/v1/remote/resume", headers=_local_headers()).status_code == 200

        # 4. Al revocar el dispositivo en BD, el contexto inyectado falla cerrado con 401
        assert client.delete(f"/v1/remote/devices/{dev_id}", headers=_local_headers()).status_code == 200
        assert (await ac.get("/v1/auth/me")).status_code == 401


def test_revocation_and_pause_disconnect_active_remote_websockets_without_touching_local(remote_env):
    """Verifica cierre inmediato de WebSockets remotos al revocar 1 dispositivo, revocar todos o pausar."""
    client: TestClient = remote_env["client"]
    session_id = "sess_remote_ws_live"

    dev_a = _pair_device(client, scope="ver", device_name="MovilA")["paired"]
    dev_b = _pair_device(client, scope="controlar", device_name="MovilB")["paired"]
    id_a = dev_a["device"]["device_id"]
    tok_a = dev_a["tokens"]["access_token"]
    tok_b = dev_b["tokens"]["access_token"]

    # Emitir tickets WS para A, B y local
    t_a = client.post(f"/v1/sessions/{session_id}/ws-ticket", headers={"Authorization": f"Bearer {tok_a}"}).json()["ticket"]
    t_b = client.post(f"/v1/sessions/{session_id}/ws-ticket", headers={"Authorization": f"Bearer {tok_b}"}).json()["ticket"]
    t_local = client.post(f"/v1/sessions/{session_id}/ws-ticket", headers=_local_headers()).json()["ticket"]

    with client.websocket_connect(f"/v1/sessions/{session_id}/stream?ticket={t_local}") as ws_local:
        assert ws_local.receive_json()["action"] == "connected"

        # 1. Conectar A y revocar solo A -> se cierra A pero local sigue vivo
        with client.websocket_connect(f"/v1/sessions/{session_id}/stream?ticket={t_a}") as ws_a:
            assert ws_a.receive_json()["action"] == "connected"
            rev = client.delete(f"/v1/remote/devices/{id_a}", headers=_local_headers())
            assert rev.status_code == 200
            assert rev.json()["data"]["disconnected_ws"] == 1
            with pytest.raises(WebSocketDisconnect) as exc_a:
                ws_a.receive_json()
            assert exc_a.value.code == 1008

        # El dispositivo A revocado ya no puede abrir WS ni pedir tickets ni llamar REST
        assert client.get("/v1/auth/me", headers={"Authorization": f"Bearer {tok_a}"}).status_code == 401
        with pytest.raises(WebSocketDisconnect) as exc_a2:
            with client.websocket_connect(
                f"/v1/sessions/{session_id}/stream",
                headers={"Authorization": f"Bearer {tok_a}"},
            ):
                pass
        assert exc_a2.value.code == 1008

        # 2. Conectar B y pulsar «Pausar acceso remoto» -> cierra B, local sigue vivo
        with client.websocket_connect(f"/v1/sessions/{session_id}/stream?ticket={t_b}") as ws_b:
            assert ws_b.receive_json()["action"] == "connected"
            paused = client.post("/v1/remote/pause", headers=_local_headers())
            assert paused.status_code == 200
            assert paused.json()["data"]["disconnected_ws"] == 1
            with pytest.raises(WebSocketDisconnect) as exc_b:
                ws_b.receive_json()
            assert exc_b.value.code == 1008

        # En pausa, B recibe 503 en REST y 1008 en WS
        assert client.get("/v1/auth/me", headers={"Authorization": f"Bearer {tok_b}"}).status_code == 503
        with pytest.raises(WebSocketDisconnect) as exc_b_paused:
            with client.websocket_connect(
                f"/v1/sessions/{session_id}/stream",
                headers={"Authorization": f"Bearer {tok_b}"},
            ):
                pass
        assert exc_b_paused.value.code == 1008

        # Reanudar permite a B volver a conectar; luego «Revocar todos» cierra B definitivamente
        assert client.post("/v1/remote/resume", headers=_local_headers()).status_code == 200
        with client.websocket_connect(
            f"/v1/sessions/{session_id}/stream",
            headers={"Authorization": f"Bearer {tok_b}"},
        ) as ws_b2:
            assert ws_b2.receive_json()["action"] == "connected"
            rev_all = client.post("/v1/remote/devices/revoke-all", headers=_local_headers())
            assert rev_all.status_code == 200
            assert rev_all.json()["data"]["revoked_count"] == 1
            assert rev_all.json()["data"]["disconnected_ws"] == 1
            with pytest.raises(WebSocketDisconnect) as exc_b2:
                ws_b2.receive_json()
            assert exc_b2.value.code == 1008

        # Local sigue respondiendo ping -> pong tras revocaciones y pausa
        ws_local.send_json({"action": "ping"})
        assert ws_local.receive_json()["action"] == "pong"
