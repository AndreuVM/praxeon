"""Pruebas de seguridad AR-04 (RM-002 3/3): endurecimiento de auth/WS, límites de tasa con bloqueo temporal,
auditoría append-only `<caché>/remote_audit.jsonl`, device-binding en `ws_ticket` y aviso/exigencia de TLS.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from praxeon import workspace_store
from praxeon.server.app import create_app, tls_exposure_warning
from praxeon.server.dependencies import RuntimeApplicationService, set_runtime_service
from praxeon.server.services.remote_security import RemoteSecurityGuard

LOCAL_API_KEY = "praxeon-local-desktop-key-ar04-0001"


@pytest.fixture
def ar04_env(tmp_path, monkeypatch):
    cache_dir = tmp_path / "ar04_cache"
    ws_a = tmp_path / "proyecto_ar04"
    ws_a.mkdir()
    monkeypatch.setenv("PRAXEON_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("PRAXEON_API_KEY", LOCAL_API_KEY)
    monkeypatch.setenv("PRAXEON_REQUIRE_AUTH", "1")
    monkeypatch.delenv("PRAXEON_REQUIRE_TLS", raising=False)
    monkeypatch.delenv("PRAXEON_TLS_TERMINATED", raising=False)
    workspace_store.select_workspace(str(ws_a))

    service = RuntimeApplicationService(db_dir=str(cache_dir))
    set_runtime_service(service)
    app = create_app(service=service)
    client = TestClient(app)

    yield {"client": client, "service": service, "cache_dir": cache_dir, "ws_a": str(ws_a)}
    set_runtime_service(None)


def _local_headers() -> dict[str, str]:
    return {"X-API-Key": LOCAL_API_KEY}


def _pair(client: TestClient, *, scope: str = "controlar", name: str = "PhoneAR04", confirm_total: bool = False, extra_headers: dict[str, str] | None = None) -> dict[str, Any]:
    start = client.post(
        "/v1/remote/pair/start",
        json={"scope": scope, "device_name": name, "confirm_total": confirm_total},
        headers=_local_headers(),
    )
    assert start.status_code == 201, start.text
    ch = start.json()["data"]
    done = client.post(
        "/v1/remote/pair/complete",
        json={"pair_id": ch["pair_id"], "pair_secret": ch["pair_secret"], "device_name": name},
        headers=extra_headers or {},
    )
    assert done.status_code == 200, done.text
    cookies = dict(done.cookies)
    set_cookie_headers = done.headers.get_list("set-cookie")
    client.cookies.clear()
    return {"data": done.json()["data"], "cookies": cookies, "set_cookie": set_cookie_headers}


def test_login_respects_effective_client_host_behind_reverse_proxy(tmp_path, monkeypatch):
    """Cierra la brecha de routes/auth.py:93: detrás de proxy sin API key configurada, login falla cerrado (503)."""
    monkeypatch.delenv("PRAXEON_API_KEY", raising=False)
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("PRAXEON_REQUIRE_AUTH", raising=False)
    monkeypatch.delenv("PRAXEON_PROFILE", raising=False)

    svc = RuntimeApplicationService(db_dir=str(tmp_path / "proxy_login_cache"))
    set_runtime_service(svc)
    try:
        client = TestClient(create_app(service=svc))
        # Desde detrás de proxy inverso sin PRAXEON_API_KEY: debe rechazar (503), jamás emitir JWT ADMIN
        r_proxy = client.post(
            "/v1/auth/login",
            json={"user_id": "atacante"},
            headers={"X-Forwarded-For": "203.0.113.99"},
        )
        assert r_proxy.status_code == 503

        # En local dev directo sin proxy mantiene compatibilidad
        r_local = client.post("/v1/auth/login", json={"user_id": "dev"})
        assert r_local.status_code == 200
    finally:
        set_runtime_service(None)


def test_pairing_and_login_rate_limits_with_temporary_lockout(ar04_env):
    client: TestClient = ar04_env["client"]

    # 1. Emparejamiento: 5 fallos consecutivos desde IP A -> bloqueo temporal (429 + Retry-After)
    ip_a = {"X-Forwarded-For": "198.51.100.10"}
    ip_b = {"X-Forwarded-For": "198.51.100.20"}

    start_valid = client.post("/v1/remote/pair/start", json={"scope": "ver"}, headers=_local_headers())
    valid_ch = start_valid.json()["data"]

    for _ in range(5):
        r = client.post(
            "/v1/remote/pair/complete",
            json={"pair_id": valid_ch["pair_id"], "pair_secret": "secreto-malo-123456"},
            headers=ip_a,
        )
        assert r.status_code == 401

    # El 6º intento desde IP A queda bloqueado aunque ahora envíe el secreto correcto
    r_locked = client.post(
        "/v1/remote/pair/complete",
        json={"pair_id": valid_ch["pair_id"], "pair_secret": valid_ch["pair_secret"]},
        headers=ip_a,
    )
    assert r_locked.status_code == 429
    assert int(r_locked.headers["retry-after"]) >= 1

    # Otra IP distinta (IP B) sí puede emparejar y recibe cookies Secure bajo X-Forwarded-Proto: https
    r_ip_b = client.post(
        "/v1/remote/pair/complete",
        json={"pair_id": valid_ch["pair_id"], "pair_secret": valid_ch["pair_secret"], "device_name": "MovilB"},
        headers={**ip_b, "X-Forwarded-Proto": "https"},
    )
    assert r_ip_b.status_code == 200
    set_cookies = r_ip_b.headers.get_list("set-cookie")
    assert any("HttpOnly" in c and "SameSite=strict" in c and "Secure" in c for c in set_cookies)
    client.cookies.clear()

    # 2. Login: 5 fallos consecutivos desde IP C -> 6º intento 429 + Retry-After
    ip_c = {"X-Forwarded-For": "198.51.100.30"}
    for _ in range(5):
        assert client.post("/v1/auth/login", json={"api_key": "mala"}, headers=ip_c).status_code == 401
    r_login_locked = client.post("/v1/auth/login", json={"api_key": LOCAL_API_KEY}, headers=ip_c)
    assert r_login_locked.status_code == 429
    assert int(r_login_locked.headers["retry-after"]) >= 1


def test_lockout_expires_deterministically_with_clock():
    now = [1000.0]
    guard = RemoteSecurityGuard(
        pairing_max_per_min=10,
        pairing_failure_threshold=3,
        lockout_seconds=120.0,
        clock=lambda: now[0],
    )
    for _ in range(3):
        allowed, _ = guard.check_pairing("10.0.0.5")
        assert allowed is True
        guard.record_pairing("10.0.0.5", success=False)

    allowed, retry = guard.check_pairing("10.0.0.5")
    assert allowed is False
    assert retry == 120

    # Al pasar los 120 s el bloqueo expira limpiamente
    now[0] += 121.0
    allowed2, retry2 = guard.check_pairing("10.0.0.5")
    assert allowed2 is True
    assert retry2 == 0


def test_device_mutation_rate_limit_and_append_only_audit_redacts_secrets(ar04_env):
    client: TestClient = ar04_env["client"]
    cache_dir: Path = ar04_env["cache_dir"]
    ws_a: str = ar04_env["ws_a"]

    paired = _pair(client, scope="total", name="AuditPhone", confirm_total=True)["data"]
    access_token = paired["tokens"]["access_token"]
    remote_op_token = paired["remote_operator_token"]
    device_id = paired["device"]["device_id"]
    hdr = {"Authorization": f"Bearer {access_token}"}

    # 1. Lectura permitida, ruta prohibida y creación Full Access
    assert client.get("/v1/workspace/known", headers=hdr).status_code == 200
    assert client.get("/v1/workspace/browse", headers=hdr).status_code == 403
    secret_prompt = "NO_REGISTRAR_ESTE_PROMPT_SECRETO_XYZ"
    created = client.post(
        "/v1/sessions",
        json={
            "goal": secret_prompt,
            "execution_mode": "full_access",
            "full_access_confirmed": True,
            "workspace_root": ws_a,
        },
        headers={**hdr, "X-Remote-Operator-Token": remote_op_token},
    )
    assert created.status_code == 201
    sid = created.json()["data"]["session_id"]

    # 2. Completar 30 mutaciones desde este dispositivo (ya llevamos 1: POST /v1/sessions) -> la 31ª devuelve 429
    for _ in range(29):
        resp = client.post(f"/v1/sessions/{sid}/pause", headers=hdr)
        assert resp.status_code in (200, 404)

    r_limited = client.post(f"/v1/sessions/{sid}/pause", headers=hdr)
    assert r_limited.status_code == 429
    assert int(r_limited.headers["retry-after"]) >= 1

    # 3. Verificar archivo append-only `<caché>/remote_audit.jsonl` y endpoint local `/v1/remote/audit`
    audit_file = cache_dir / "remote_audit.jsonl"
    assert audit_file.is_file()
    raw_audit = audit_file.read_text(encoding="utf-8")
    lines = [json.loads(line) for line in raw_audit.splitlines() if line.strip()]
    assert len(lines) >= 3

    # Contiene eventos allowed, denied (browse 403), creación con workspace/session_id/execution_mode y rate_limited (429)
    assert any(e["path"] == "/v1/workspace/known" and e["outcome"] == "allowed" and e["device_id"] == device_id for e in lines)
    assert any(e["path"] == "/v1/workspace/browse" and e["outcome"] == "denied" and e["status"] == 403 for e in lines)
    assert any(
        e["path"] == "/v1/sessions"
        and e["workspace"] == ws_a
        and e["session_id"] == sid
        and e["execution_mode"] == "full_access"
        for e in lines
    )
    assert any(e["status"] == 429 and e["outcome"] == "rate_limited" and e["device_id"] == device_id for e in lines)

    # Jamás filtra tokens, claves ni el texto del prompt
    assert access_token not in raw_audit
    assert remote_op_token not in raw_audit
    assert LOCAL_API_KEY not in raw_audit
    assert secret_prompt not in raw_audit

    # Endpoint `/v1/remote/audit` accesible solo desde escritorio local (403 a remotos)
    assert client.get("/v1/remote/audit", headers=hdr).status_code == 403
    local_audit = client.get("/v1/remote/audit", headers=_local_headers())
    assert local_audit.status_code == 200
    assert len(local_audit.json()["data"]) >= 3


def test_ws_ticket_strict_device_binding_rejects_other_device(ar04_env):
    client: TestClient = ar04_env["client"]
    dev_a = _pair(client, scope="ver", name="DevA")["data"]
    dev_b = _pair(client, scope="ver", name="DevB")["data"]
    tok_a = dev_a["tokens"]["access_token"]
    tok_b = dev_b["tokens"]["access_token"]

    sid = "sess_ws_device_bind"
    ticket_a = client.post(
        f"/v1/sessions/{sid}/ws-ticket",
        headers={"Authorization": f"Bearer {tok_a}"},
    ).json()["ticket"]

    # Dispositivo B intentando usar el ticket emitido para Dispositivo A -> 1008 Policy Violation
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(
            f"/v1/sessions/{sid}/stream?ticket={ticket_a}",
            headers={"Authorization": f"Bearer {tok_b}"},
        ):
            pass
    assert exc_info.value.code == 1008

    # Nuevo ticket de A usado por A funciona y queda auditado como WS 101
    ticket_a2 = client.post(
        f"/v1/sessions/{sid}/ws-ticket",
        headers={"Authorization": f"Bearer {tok_a}"},
    ).json()["ticket"]
    with client.websocket_connect(
        f"/v1/sessions/{sid}/stream?ticket={ticket_a2}",
        headers={"Authorization": f"Bearer {tok_a}"},
    ) as ws:
        assert ws.receive_json()["action"] == "connected"

    entries = client.get("/v1/remote/audit", headers=_local_headers()).json()["data"]
    assert any(e["method"] == "WS" and e["status"] == 403 and e["device_id"] == dev_b["device"]["device_id"] for e in entries)
    assert any(e["method"] == "WS" and e["status"] == 101 and e["device_id"] == dev_a["device"]["device_id"] for e in entries)


def test_tls_exposure_warning_and_require_tls_guard(ar04_env, monkeypatch):
    client: TestClient = ar04_env["client"]

    # 1. Aviso de arranque al enlazar fuera de loopback sin PRAXEON_TLS_TERMINATED
    assert tls_exposure_warning("127.0.0.1") is None
    assert tls_exposure_warning("localhost") is None
    warn = tls_exposure_warning("0.0.0.0")
    assert warn is not None and "TLS" in warn
    monkeypatch.setenv("PRAXEON_TLS_TERMINATED", "1")
    assert tls_exposure_warning("0.0.0.0") is None

    # 2. Modo estricto PRAXEON_REQUIRE_TLS=1 rechaza peticiones remotas en HTTP plano con 426
    monkeypatch.setenv("PRAXEON_REQUIRE_TLS", "1")
    dev = _pair(client, scope="ver", name="TlsPhone")["data"]
    hdr = {"Authorization": f"Bearer {dev['tokens']['access_token']}"}

    # Petición externa sin HTTPS -> 426 Upgrade Required
    r_plain = client.get("/v1/auth/me", headers={**hdr, "X-Forwarded-For": "203.0.113.77"})
    assert r_plain.status_code == 426

    # Misma petición con X-Forwarded-Proto: https -> 200 OK
    r_tls = client.get(
        "/v1/auth/me",
        headers={**hdr, "X-Forwarded-For": "203.0.113.77", "X-Forwarded-Proto": "https"},
    )
    assert r_tls.status_code == 200

    # /health sigue accesible para sondas
    assert client.get("/health", headers={"X-Forwarded-For": "203.0.113.77"}).status_code == 200
