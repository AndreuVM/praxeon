"""Validación E2E VPN/túnel del acceso remoto completo (AR-06 · RM-006 · Puerta de decisión 2).

Simula un despliegue real detrás de Tailscale Serve / WireGuard / Cloudflare Tunnel
(`PRAXEON_REQUIRE_TLS=1`, `PRAXEON_ALLOWED_HOSTS=mi-pc.tailnet.ts.net`,
`X-Forwarded-Proto: https`, `X-Forwarded-For: 100.64.0.21`) cubriendo:
1. Exigencia TLS (426 en HTTP plano), validación de Host (400 en host no permitido) y entrega PWA
   (`/manifest.webmanifest`, `/sw.js`, `/icon-192.png`) con `Cache-Control: no-cache`.
2. Emparejamiento QR/manual con cookies `Secure; HttpOnly; SameSite=Strict`, acceso a workspaces
   conocidos sin mutar el workspace del escritorio, sesiones filtradas por workspace y streaming
   WebSocket con reconexión y gap recovery exacto (`after_sequence`).
3. Paridad Full Access (D10) desde móvil `total` con `X-Remote-Operator-Token` + notificación OS
   inmediata en el escritorio, pausa/reanudación sin pérdida de emparejamiento, revocación
   inmediata y auditoría limpia sin fuga de secretos.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from praxeon import workspace_store
from praxeon.desktop.notifications import ApprovalNotifier, RecordingNotifier
from praxeon.domain.events import EventType
from praxeon.server.app import create_app
from praxeon.server.dependencies import RuntimeApplicationService, set_runtime_service

LOCAL_API_KEY = "praxeon-local-desktop-key-ar06-e2e"
LOCAL_OPERATOR_KEY = "praxeon-local-operator-key-ar06-e2e"
TUNNEL_HOST = "mi-pc.tailnet.ts.net"
WEB_DIST = Path(__file__).resolve().parents[2] / "web" / "dist"


def _local_headers() -> dict[str, str]:
    return {"X-API-Key": LOCAL_API_KEY, "Host": "127.0.0.1"}


def _tunnel_https_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    hdrs = {
        "Host": TUNNEL_HOST,
        "X-Forwarded-Proto": "https",
        "X-Forwarded-For": "100.64.0.21",
    }
    if extra:
        hdrs.update(extra)
    return hdrs


@pytest.fixture
def vpn_e2e_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    cache_dir = tmp_path / "ar06_e2e_cache"
    ws_desktop = tmp_path / "proyecto_escritorio"
    ws_mobile = tmp_path / "proyecto_movil"
    ws_desktop.mkdir()
    ws_mobile.mkdir()

    monkeypatch.setenv("PRAXEON_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("PRAXEON_API_KEY", LOCAL_API_KEY)
    monkeypatch.setenv("PRAXEON_OPERATOR_KEY", LOCAL_OPERATOR_KEY)
    monkeypatch.setenv("PRAXEON_REQUIRE_AUTH", "1")
    monkeypatch.setenv("PRAXEON_REQUIRE_TLS", "1")
    monkeypatch.setenv("PRAXEON_ALLOWED_HOSTS", f"127.0.0.1,localhost,{TUNNEL_HOST}")
    monkeypatch.setenv("PRAXEON_ALLOW_FULL_ACCESS", "1")
    monkeypatch.delenv("PRAXEON_REMOTE_JWT_SECRET", raising=False)
    monkeypatch.delenv("PRAXEON_REMOTE_OPERATOR_KEY", raising=False)

    workspace_store.select_workspace(str(ws_desktop))
    workspace_store.pin_workspace(str(ws_mobile), pinned=True)

    service = RuntimeApplicationService(db_dir=str(cache_dir))
    set_runtime_service(service)

    recorder = RecordingNotifier()
    notifier = ApprovalNotifier(recorder)
    notifier.attach(service.event_bus)

    app = create_app(service=service)
    with (
        TestClient(app, base_url="http://127.0.0.1") as desktop_client,
        TestClient(app, base_url=f"https://{TUNNEL_HOST}") as mobile_client,
        TestClient(app, base_url=f"http://{TUNNEL_HOST}") as plain_mobile_client,
    ):
        yield {
            "desktop": desktop_client,
            "mobile": mobile_client,
            "plain_mobile": plain_mobile_client,
            "service": service,
            "recorder": recorder,
            "cache_dir": cache_dir,
            "ws_desktop": str(ws_desktop),
            "ws_mobile": str(ws_mobile),
        }

    notifier.detach()
    set_runtime_service(None)


def test_e2e_vpn_tls_host_guard_and_pwa_assets(vpn_e2e_env: dict[str, Any]) -> None:
    mobile: TestClient = vpn_e2e_env["mobile"]
    plain_mobile: TestClient = vpn_e2e_env["plain_mobile"]

    # 1. HTTP plano sin TLS a través de proxy remoto -> 426 Upgrade Required
    r_plain = plain_mobile.get(
        "/v1/auth/me",
        headers={"Host": TUNNEL_HOST, "X-Forwarded-For": "100.64.0.21"},
    )
    assert r_plain.status_code == 426

    # 2. Host no permitido -> 400 (HostGuardMiddleware)
    r_bad_host = mobile.get(
        "/v1/auth/me",
        headers={"Host": "atacante.example.com", "X-Forwarded-Proto": "https", "X-Forwarded-For": "100.64.0.21"},
    )
    assert r_bad_host.status_code == 400

    # 3. Cliente móvil sin emparejar por HTTPS válido -> 401 (nunca acceso libre)
    r_unauth = mobile.get("/v1/auth/me", headers=_tunnel_https_headers())
    assert r_unauth.status_code == 401

    # 4. Assets PWA servidos correctamente a través del túnel HTTPS (si web/dist existe)
    if (WEB_DIST / "manifest.webmanifest").is_file():
        r_manifest = mobile.get("/manifest.webmanifest", headers=_tunnel_https_headers())
        assert r_manifest.status_code == 200
        assert "manifest+json" in r_manifest.headers.get("content-type", "")
        assert r_manifest.headers.get("cache-control") == "no-cache"

        r_sw = mobile.get("/sw.js", headers=_tunnel_https_headers())
        assert r_sw.status_code == 200
        assert r_sw.headers.get("cache-control") == "no-cache"


def test_e2e_vpn_pairing_workspaces_sessions_and_ws_gap_recovery(vpn_e2e_env: dict[str, Any]) -> None:
    desktop: TestClient = vpn_e2e_env["desktop"]
    mobile: TestClient = vpn_e2e_env["mobile"]
    service: RuntimeApplicationService = vpn_e2e_env["service"]
    ws_desktop: str = vpn_e2e_env["ws_desktop"]
    ws_mobile: str = vpn_e2e_env["ws_mobile"]

    # 1. El escritorio local inicia reto QR con alcance 'controlar'
    r_start = desktop.post(
        "/v1/remote/pair/start",
        json={"scope": "controlar", "device_name": "Pixel E2E", "ttl_seconds": 120},
        headers=_local_headers(),
    )
    assert r_start.status_code == 201, r_start.text
    challenge = r_start.json()["data"]

    # 2. El móvil completa el emparejamiento mediante código manual a través del túnel HTTPS
    r_pair = mobile.post(
        "/v1/remote/pair/complete",
        json={"manual_code": challenge["manual_code"], "device_name": "Pixel E2E"},
        headers=_tunnel_https_headers(),
    )
    assert r_pair.status_code == 200, r_pair.text
    set_cookies = " | ".join(r_pair.headers.get_list("set-cookie")).lower()
    assert "httponly" in set_cookies
    assert "samesite=strict" in set_cookies
    assert "secure" in set_cookies

    # 3. Identidad remota confirmada usando solo cookies HttpOnly
    r_me = mobile.get("/v1/auth/me", headers=_tunnel_https_headers())
    assert r_me.status_code == 200
    me = r_me.json()["data"]
    assert me["remote"] is True
    assert me["remote_scope"] == "controlar"
    assert me["device_name"] == "Pixel E2E"

    # 4. Workspaces conocidos accesibles; exploración de disco y mutación prohibidas (403)
    r_known = mobile.get("/v1/workspace/known", headers=_tunnel_https_headers())
    assert r_known.status_code == 200
    known_paths = {w["path"] for w in r_known.json()["data"]}
    assert ws_desktop in known_paths
    assert ws_mobile in known_paths

    assert mobile.get("/v1/workspace/browse", headers=_tunnel_https_headers()).status_code == 403
    assert mobile.put("/v1/workspace", json={"path": ws_mobile}, headers=_tunnel_https_headers()).status_code == 403

    # 5. Móvil crea sesión en ws_mobile sin mutar el workspace activo del escritorio
    r_sess = mobile.post(
        "/v1/sessions",
        json={"goal": "Validar túnel VPN", "execution_mode": "local_restricted", "workspace_root": ws_mobile},
        headers=_tunnel_https_headers(),
    )
    assert r_sess.status_code == 201, r_sess.text
    sid = r_sess.json()["data"]["session_id"]

    r_desktop_ws = desktop.get("/v1/workspace", headers=_local_headers())
    assert r_desktop_ws.status_code == 200
    assert r_desktop_ws.json()["data"]["path"] == ws_desktop

    # Filtrado de sesiones por workspace
    r_list_mobile = mobile.get("/v1/sessions", params={"workspace": ws_mobile}, headers=_tunnel_https_headers())
    assert r_list_mobile.status_code == 200
    assert any(s["session_id"] == sid for s in r_list_mobile.json()["data"])

    # 6. Streaming WebSocket + reconexión con gap recovery exacto (after_sequence)
    ev1 = service.event_bus.emit(
        session_id=sid,
        event_type=EventType.ACTION_PROPOSED,
        payload={"step": 1, "tool": "read_file"},
    )
    ev2 = service.event_bus.emit(
        session_id=sid,
        event_type=EventType.ACTION_PROPOSED,
        payload={"step": 2, "tool": "run_tests"},
    )

    r_ticket1 = mobile.post(f"/v1/sessions/{sid}/ws-ticket", headers=_tunnel_https_headers())
    assert r_ticket1.status_code == 200
    ticket1 = r_ticket1.json()["ticket"]

    received_phase1: list[int] = []
    with mobile.websocket_connect(
        f"/v1/sessions/{sid}/stream?after_sequence=0&ticket={ticket1}",
        headers=_tunnel_https_headers(),
    ) as ws:
        for _ in range(10):
            msg = ws.receive_json()
            if msg.get("action") == "event":
                received_phase1.append(int(msg["data"]["sequence"]))
                if ev2.sequence in received_phase1:
                    break

    assert ev1.sequence in received_phase1
    assert ev2.sequence in received_phase1
    last_seen = max(received_phase1)

    # Mientras el móvil está desconectado (p. ej. cambio Wi-Fi -> 4G), ocurren 2 eventos más
    ev3 = service.event_bus.emit(
        session_id=sid,
        event_type=EventType.ACTION_PROPOSED,
        payload={"step": 3, "tool": "lint"},
    )
    ev4 = service.event_bus.emit(
        session_id=sid,
        event_type=EventType.SESSION_COMPLETED,
        payload={"final_answer": "Todo verificado"},
    )

    # El móvil reconecta con un ticket nuevo y after_sequence=last_seen -> recupera SOLO ev3 y ev4
    r_ticket2 = mobile.post(f"/v1/sessions/{sid}/ws-ticket", headers=_tunnel_https_headers())
    assert r_ticket2.status_code == 200
    ticket2 = r_ticket2.json()["ticket"]

    recovered_seqs: list[int] = []
    with mobile.websocket_connect(
        f"/v1/sessions/{sid}/stream?after_sequence={last_seen}&ticket={ticket2}",
        headers=_tunnel_https_headers(),
    ) as ws:
        for _ in range(6):
            msg = ws.receive_json()
            if msg.get("action") == "event":
                recovered_seqs.append(int(msg["data"]["sequence"]))
                if len(recovered_seqs) >= 2:
                    break

    assert recovered_seqs == [ev3.sequence, ev4.sequence]


def test_e2e_vpn_full_access_d10_pause_resume_revocation_and_clean_audit(vpn_e2e_env: dict[str, Any]) -> None:
    desktop: TestClient = vpn_e2e_env["desktop"]
    mobile: TestClient = vpn_e2e_env["mobile"]
    recorder: RecordingNotifier = vpn_e2e_env["recorder"]
    cache_dir: Path = vpn_e2e_env["cache_dir"]
    ws_mobile: str = vpn_e2e_env["ws_mobile"]

    # 1. Alcance 'total' exige confirm_total=True en escritorio
    r_no_confirm = desktop.post(
        "/v1/remote/pair/start",
        json={"scope": "total", "device_name": "iPhone Total", "confirm_total": False},
        headers=_local_headers(),
    )
    assert r_no_confirm.status_code == 400

    r_start = desktop.post(
        "/v1/remote/pair/start",
        json={"scope": "total", "device_name": "iPhone Total", "confirm_total": True},
        headers=_local_headers(),
    )
    assert r_start.status_code == 201
    ch = r_start.json()["data"]

    r_pair = mobile.post(
        "/v1/remote/pair/complete",
        json={"pair_id": ch["pair_id"], "pair_secret": ch["pair_secret"], "device_name": "iPhone Total"},
        headers=_tunnel_https_headers(),
    )
    assert r_pair.status_code == 200
    paired = r_pair.json()["data"]
    device_id = paired["device"]["device_id"]
    op_token = paired["remote_operator_token"]
    assert op_token and op_token.startswith("rop_")

    # 2. Full Access sin token o con token erróneo -> 403; con token válido -> 201 + aviso OS en escritorio
    payload_fa = {
        "goal": "Desplegar parche controlado D10",
        "execution_mode": "full_access",
        "full_access_confirmed": True,
        "workspace_root": ws_mobile,
    }
    assert mobile.post("/v1/sessions", json=payload_fa, headers=_tunnel_https_headers()).status_code == 403
    assert mobile.post(
        "/v1/sessions",
        json=payload_fa,
        headers=_tunnel_https_headers({"X-Remote-Operator-Token": LOCAL_OPERATOR_KEY}),
    ).status_code == 403

    r_fa = mobile.post(
        "/v1/sessions",
        json=payload_fa,
        headers=_tunnel_https_headers({"X-Remote-Operator-Token": op_token}),
    )
    assert r_fa.status_code == 201, r_fa.text
    assert any("Full Access" in title or "Full Access" in body for title, body in recorder.messages)

    # 3. Interruptor «Pausar acceso remoto» desde escritorio -> 503 al móvil, escritorio sigue 200
    r_pause = desktop.post("/v1/remote/pause", headers=_local_headers())
    assert r_pause.status_code == 200
    assert r_pause.json()["data"]["paused"] is True

    assert mobile.get("/v1/auth/me", headers=_tunnel_https_headers()).status_code == 503
    assert mobile.post("/v1/remote/token/refresh", json={}, headers=_tunnel_https_headers()).status_code == 503
    assert desktop.get("/v1/remote/status", headers=_local_headers()).status_code == 200

    # 4. Reanudar acceso remoto -> móvil vuelve a operar con las mismas cookies sin re-emparejar
    r_resume = desktop.post("/v1/remote/resume", headers=_local_headers())
    assert r_resume.status_code == 200
    assert mobile.get("/v1/auth/me", headers=_tunnel_https_headers()).status_code == 200

    # 5. Rotación de refresh token vía cookie HttpOnly funciona limpia
    r_refresh = mobile.post("/v1/remote/token/refresh", json={}, headers=_tunnel_https_headers())
    assert r_refresh.status_code == 200
    assert mobile.get("/v1/workspace/known", headers=_tunnel_https_headers()).status_code == 200

    # 6. Revocación desde el escritorio corta el acceso al instante (401)
    r_revoke = desktop.delete(f"/v1/remote/devices/{device_id}", headers=_local_headers())
    assert r_revoke.status_code == 200
    assert mobile.get("/v1/auth/me", headers=_tunnel_https_headers()).status_code == 401
    assert mobile.post("/v1/remote/token/refresh", json={}, headers=_tunnel_https_headers()).status_code == 401

    # 7. Auditoría accesible en escritorio y completamente libre de secretos
    r_audit = desktop.get("/v1/remote/audit?limit=100", headers=_local_headers())
    assert r_audit.status_code == 200
    assert len(r_audit.json()["data"]) >= 3

    raw_audit = (cache_dir / "remote_audit.jsonl").read_text(encoding="utf-8")
    assert op_token not in raw_audit
    assert ch["pair_secret"] not in raw_audit
    assert LOCAL_API_KEY not in raw_audit
    assert LOCAL_OPERATOR_KEY not in raw_audit
    assert "Desplegar parche controlado D10" not in raw_audit
