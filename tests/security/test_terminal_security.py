"""Seguridad de la terminal integrada (R-094, RQ-013): cada vía de abuso del plan (§5) tiene su prueba.

Una shell abierta desde fuera de la máquina es Full Access sin supervisión, así que aquí se comprueba que:
- un dispositivo emparejado, el relay (conector ASGI), un proxy inverso o un peer no local no llegan ni a la API ni al WebSocket;
- una web de otro sitio no puede conectar con la terminal local (Origin) ni siquiera ampliando `PRAXEON_ALLOWED_ORIGINS`;
- el ticket es la única credencial del canal: de un solo uso, ligado a UNA terminal y emitido a un cliente local;
- `PRAXEON_TERMINAL=0` la apaga entera;
- la terminal no se mezcla con los agentes ni con el bus de eventos, y la auditoría nunca guarda lo tecleado ni la salida.

Sin procesos reales: el gestor lleva un backend falso (`tests/terminal_fakes.py`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import Headers
from starlette.websockets import WebSocketDisconnect

from praxeon import workspace_store
from praxeon.runtime.terminal.audit import ALLOWED_FIELDS, TerminalAuditLog
from praxeon.runtime.terminal.manager import default_workspace_resolver
from praxeon.server import terminal_ws
from praxeon.server import websocket as websocket_module
from praxeon.server.app import create_app
from praxeon.server.bootstrap import build_runtime_service
from praxeon.server.dependencies import set_runtime_service
from praxeon.server.services.auth_service import AuthService
from praxeon.server.services.remote_devices import REMOTE_SCOPE_KEY, RemoteDeviceContext, RemoteScope

from tests.terminal_fakes import FakeBackend, Probe, control, make_dir_link, make_manager, wait_until

LOCAL_API_KEY = "praxeon-local-desktop-key-terminal-0001"
REPO_ROOT = Path(__file__).resolve().parents[2]
MAX_TERMINALS = 3


@pytest.fixture
def sec(tmp_path, monkeypatch):
    """Servidor con autenticación obligatoria, un gestor de terminales falso y el escritorio local como único cliente válido.

    Los workspaces son los de verdad (`workspace_store`, aislado en la caché de la prueba): `proyecto` (activo) y `otro`
    (favorito) son conocidos; `privada` existe pero no está registrada. Solo el pseudoterminal, las shells y el entorno son falsos.
    """
    cache = tmp_path / "cache"
    workspace, other, private = (tmp_path / name for name in ("proyecto", "otro", "privada"))
    for folder in (workspace, other, private):
        folder.mkdir()
    monkeypatch.setenv("PRAXEON_CACHE_DIR", str(cache))
    monkeypatch.setenv("PRAXEON_API_KEY", LOCAL_API_KEY)
    monkeypatch.setenv("PRAXEON_REQUIRE_AUTH", "1")
    for name in ("PRAXEON_TERMINAL", "PRAXEON_ALLOWED_ORIGINS", "PRAXEON_ALLOWED_HOSTS", "PRAXEON_REMOTE_JWT_SECRET",
                 "PRAXEON_REMOTE_OPERATOR_KEY", "PRAXEON_DEFAULT_WORKSPACE_ROOT", "PRAXEON_WORKSPACE_ROOT"):
        monkeypatch.delenv(name, raising=False)
    workspace_store.select_workspace(str(workspace))
    workspace_store.pin_workspace(str(other), pinned=True)

    backend = FakeBackend()
    audit = TerminalAuditLog(str(cache / "terminal_audit.jsonl"))
    terminals = make_manager(
        str(workspace), backend, audit=audit, workspace_resolver=default_workspace_resolver, max_terminals=MAX_TERMINALS
    )
    service = build_runtime_service(security_profile="dev", db_dir=str(cache), terminal_manager=terminals)
    set_runtime_service(service)
    app = create_app(service=service)
    yield SimpleNamespace(
        app=app, service=service, terminals=terminals, backend=backend, audit=audit, cache=cache,
        workspace=workspace, other=other, private=private,
        client=TestClient(app),
        remote_peer=TestClient(app, client=("203.0.113.5", 50000)),          # un host que no es loopback con la clave correcta
    )
    terminals.close_all("test")
    set_runtime_service(None)


def local() -> dict[str, str]:
    return {"X-API-Key": LOCAL_API_KEY}


def pair(client: TestClient, *, scope: str, name: str, confirm_total: bool = False) -> dict[str, Any]:
    start = client.post("/v1/remote/pair/start", json={"scope": scope, "device_name": name, "confirm_total": confirm_total}, headers=local())
    assert start.status_code == 201, start.text
    challenge = start.json()["data"]
    done = client.post(
        "/v1/remote/pair/complete",
        json={"pair_id": challenge["pair_id"], "pair_secret": challenge["pair_secret"], "device_name": name},
    )
    assert done.status_code == 200, done.text
    client.cookies.clear()
    return done.json()["data"]


def create(sec: SimpleNamespace, **body: Any) -> Any:
    """`POST /v1/terminal` como el escritorio local, sin dar por buena la respuesta (para probar los rechazos)."""
    return sec.client.post("/v1/terminal", json=body, headers=local())


def open_terminal(sec: SimpleNamespace) -> str:
    response = create(sec)
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def ticket_for(sec: SimpleNamespace, terminal_id: str) -> str:
    response = sec.client.post(f"/v1/terminal/{terminal_id}/ticket", headers=local())
    assert response.status_code == 200, response.text
    return response.json()["data"]["ticket"]


def stream_url(terminal_id: str, ticket: str | None) -> str:
    return f"/v1/terminal/{terminal_id}/stream" + (f"?ticket={ticket}" if ticket is not None else "")


def expect_closed(client: TestClient, url: str, code: int = 1008, **kwargs: Any) -> None:
    with pytest.raises(WebSocketDisconnect) as closed, client.websocket_connect(url, **kwargs):
        pass
    assert closed.value.code == code, (url, closed.value.code)


def rest_routes(terminal_id: str) -> list[tuple[str, str, Any]]:
    return [
        ("GET", "/v1/terminal/shells", None),
        ("GET", "/v1/terminal", None),
        ("POST", "/v1/terminal", {}),
        ("DELETE", f"/v1/terminal/{terminal_id}", None),
        ("POST", f"/v1/terminal/{terminal_id}/ticket", None),
    ]


def terminal_tickets(terminal_id: str) -> list[str]:
    """Tickets aún sin gastar ligados a esa terminal (el almacén es global al proceso: se filtra por el id de la prueba)."""
    return [scope for scope, *_rest in websocket_module._ws_tickets.values() if scope == f"terminal:{terminal_id}"]


class InjectRemote:
    """Envoltorio ASGI como el del conector del relay: peer en loopback pero con `scope["praxeon.remote"]` inyectado."""

    def __init__(self, inner: Any, context: RemoteDeviceContext) -> None:
        self.inner = inner
        self.context = context

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        patched = dict(scope)
        if patched.get("type") in ("http", "websocket"):
            patched["client"] = ("127.0.0.1", 54321)
            patched[REMOTE_SCOPE_KEY] = self.context
        await self.inner(patched, receive, send)


class InjectState:
    """Envoltorio ASGI que deja el contexto de un dispositivo en `scope["state"]`, que es lo que lee `request.state.remote_context`."""

    def __init__(self, inner: Any, context: RemoteDeviceContext) -> None:
        self.inner = inner
        self.context = context

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        patched = dict(scope)
        if patched.get("type") in ("http", "websocket"):
            patched["state"] = {**patched.get("state", {}), "remote_context": self.context}
        await self.inner(patched, receive, send)


# ---------------------------------------------------------------- 1. clientes remotos


def test_the_local_desktop_can_use_the_whole_api(sec):
    """Control de la matriz: con las mismas rutas, el escritorio local SÍ funciona (si no, la matriz no probaría nada)."""
    tid = open_terminal(sec)
    assert sec.client.get("/v1/terminal/shells", headers=local()).status_code == 200
    assert sec.client.get("/v1/terminal", headers=local()).status_code == 200
    assert sec.client.post("/v1/terminal", json={}, headers=local()).status_code == 201
    with sec.client.websocket_connect(stream_url(tid, ticket_for(sec, tid))) as ws:
        assert Probe(ws).read(lambda p: p.events).events[0]["type"] == "ready"
    assert sec.client.delete(f"/v1/terminal/{tid}", headers=local()).status_code == 200


def test_remote_clients_are_denied_every_rest_route(sec):
    """Dispositivos emparejados (todos los alcances), proxies inversos y peers no loopback: 403 en cada ruta, sin efectos."""
    tid = open_terminal(sec)
    devices = {
        scope: pair(sec.client, scope=scope, name=f"Movil-{scope}", confirm_total=(scope == "total"))
        for scope in ("ver", "controlar", "total")
    }
    identities: list[tuple[str, TestClient, dict[str, str]]] = [
        (f"dispositivo-{scope}", sec.client, {"Authorization": f"Bearer {paired['tokens']['access_token']}"})
        for scope, paired in devices.items()
    ] + [
        ("proxy X-Forwarded-For", sec.client, {**local(), "X-Forwarded-For": "203.0.113.55"}),
        ("proxy Forwarded", sec.client, {**local(), "Forwarded": "for=203.0.113.9"}),
        ("proxy X-Real-IP", sec.client, {**local(), "X-Real-IP": "203.0.113.10"}),
        ("peer no loopback", sec.remote_peer, local()),
    ]
    for label, client, headers in identities:
        for method, path, body in rest_routes(tid):
            response = client.request(method, path, json=body, headers=headers)
            assert response.status_code == 403, (label, method, path, response.status_code, response.text)

    # Sin credenciales o con una clave errónea ni siquiera llegan a la comprobación de local: 401
    for headers in ({}, {"X-API-Key": "clave-incorrecta"}):
        for method, path, body in rest_routes(tid):
            assert sec.client.request(method, path, json=body, headers=headers).status_code == 401, (headers, method, path)

    # Nada cambió: una sola terminal (la del escritorio), viva, y ningún ticket emitido para ella
    assert len(sec.backend.spawned) == 1 and not sec.backend.spawned[0].terminated
    assert [t.id for t in sec.terminals.list_terminals()] == [tid]
    assert terminal_tickets(tid) == []

    # Los intentos remotos quedaron en la auditoría remota (el middleware registra cada petición externa a /v1/*)
    entries = sec.service.get_remote_security_guard().audit.read_recent(500)
    denied_names = {e["device_name"] for e in entries if e["path"].startswith("/v1/terminal") and e["status"] == 403}
    assert {"Movil-ver", "Movil-controlar", "Movil-total"} <= denied_names


def test_remote_clients_cannot_open_the_websocket_even_with_a_valid_ticket(sec):
    tid = open_terminal(sec)
    device = pair(sec.client, scope="total", name="MovilTotal", confirm_total=True)["tokens"]["access_token"]
    cases: list[tuple[str, TestClient, dict[str, str]]] = [
        ("proxy X-Forwarded-For", sec.client, {"X-Forwarded-For": "203.0.113.55"}),
        ("proxy Forwarded", sec.client, {"Forwarded": "for=203.0.113.9"}),
        ("proxy X-Real-IP", sec.client, {"X-Real-IP": "203.0.113.10"}),
        ("peer no loopback", sec.remote_peer, {}),
        ("JWT de dispositivo en Authorization", sec.client, {"Authorization": f"Bearer {device}"}),
        ("JWT de dispositivo en X-API-Key", sec.client, {"X-API-Key": device}),
        ("JWT de dispositivo en X-API-Key tras otro Authorization", sec.client, {"Authorization": f"Bearer {LOCAL_API_KEY}", "X-API-Key": device}),
        ("JWT de dispositivo en Authorization tras otro X-API-Key", sec.client, {"X-API-Key": LOCAL_API_KEY, "Authorization": f"Bearer {device}"}),
        ("JWT de dispositivo en la cookie", sec.client, {"Cookie": f"{AuthService.COOKIE_ACCESS_NAME}={device}"}),
    ]
    for label, client, headers in cases:
        ticket = ticket_for(sec, tid)                                         # ticket legítimo emitido al escritorio local
        try:
            expect_closed(client, stream_url(tid, ticket), headers=headers)
        except AssertionError as exc:
            raise AssertionError(f"{label}: {exc}") from exc
    assert sec.backend.spawned[0].written == []                                # nadie llegó a teclear

    entries = [e for e in sec.service.get_remote_security_guard().audit.read_recent(200) if e["method"] == "WS"]
    assert len(entries) == len(cases) and all(e["status"] == 403 and e["outcome"] == "denied" for e in entries)
    assert all(e["path"] == f"/v1/terminal/{tid}/stream" for e in entries)
    assert "wst_" not in json.dumps(entries)                                   # el ticket no llega a la auditoría


def test_a_device_jwt_is_found_in_any_credential_header_even_when_repeated(sec):
    """Una cabecera repetida o una segunda credencial no esconden el JWT de un dispositivo: todas se examinan."""
    device = pair(sec.client, scope="ver", name="MovilVer")["tokens"]["access_token"]

    def connection(raw_headers: list[tuple[bytes, bytes]], cookies: dict[str, str] | None = None) -> Any:
        return SimpleNamespace(headers=Headers(raw=raw_headers), cookies=cookies or {})

    assert terminal_ws._presents_remote_credentials(
        connection([(b"authorization", b"Bearer otra"), (b"authorization", f"Bearer {device}".encode())])
    )
    assert terminal_ws._presents_remote_credentials(connection([(b"x-api-key", b"otra"), (b"x-api-key", device.encode())]))
    assert terminal_ws._presents_remote_credentials(connection([(b"authorization", b"Bearer otra"), (b"x-api-key", device.encode())]))
    assert terminal_ws._presents_remote_credentials(connection([], {AuthService.COOKIE_ACCESS_NAME: device}))
    only_local = connection([(b"authorization", f"Bearer {LOCAL_API_KEY}".encode()), (b"x-api-key", LOCAL_API_KEY.encode())])
    assert not terminal_ws._presents_remote_credentials(only_local)
    assert not terminal_ws._presents_remote_credentials(connection([]))


def test_a_relay_connection_over_a_loopback_socket_is_still_remote(sec):
    """El conector ASGI del relay llega por 127.0.0.1: el contexto inyectado manda y se trata como externo (T2)."""
    paired = pair(sec.client, scope="total", name="RelayPhone", confirm_total=True)
    context = RemoteDeviceContext(
        device_id=paired["device"]["device_id"], device_name="RelayPhone", scope=RemoteScope.TOTAL, transport="relay_e2e"
    )
    relay = TestClient(InjectRemote(sec.app, context))
    tid = open_terminal(sec)

    for method, path, body in rest_routes(tid):
        assert relay.request(method, path, json=body).status_code == 403, (method, path)
    expect_closed(relay, stream_url(tid, ticket_for(sec, tid)))

    audited = [e for e in sec.service.get_remote_security_guard().audit.read_recent(200) if e["method"] == "WS"]
    assert len(audited) == 1
    assert (audited[0]["device_id"], audited[0]["transport"], audited[0]["status"], audited[0]["outcome"]) == (
        context.device_id, "relay_e2e", 403, "denied",
    )
    assert len(sec.terminals.list_terminals()) == 1 and sec.backend.spawned[0].written == []


def test_a_remote_context_left_in_the_connection_state_is_still_remote(sec):
    """Un contexto de dispositivo ya adjunto a la conexión (`state.remote_context`) la hace remota aunque el peer sea local."""
    paired = pair(sec.client, scope="total", name="EstadoPhone", confirm_total=True)
    context = RemoteDeviceContext(
        device_id=paired["device"]["device_id"], device_name="EstadoPhone", scope=RemoteScope.TOTAL, transport="vpn_direct"
    )
    carrying = TestClient(InjectState(sec.app, context))
    tid = open_terminal(sec)

    for method, path, body in rest_routes(tid):
        assert carrying.request(method, path, json=body, headers=local()).status_code == 403, (method, path)
    expect_closed(carrying, stream_url(tid, ticket_for(sec, tid)))
    assert len(sec.terminals.list_terminals()) == 1 and sec.backend.spawned[0].written == []


# ---------------------------------------------------------------- 2. webs de otro sitio (Origin y Host)


EVIL_ORIGINS = [
    "https://evil.example", "http://localhost.evil.example", "http://127.0.0.1.evil.example", "null",
    "http://192.168.1.50:8000", "http://localhost@evil.example", "file://",
]


def test_a_web_page_from_another_origin_cannot_use_the_terminal(sec, monkeypatch):
    tid = open_terminal(sec)
    monkeypatch.setenv("PRAXEON_ALLOWED_ORIGINS", "*")                         # ni ampliando la lista general de orígenes
    for origin in EVIL_ORIGINS:
        expect_closed(sec.client, stream_url(tid, ticket_for(sec, tid)), headers={"Origin": origin})
        for method, path, body in rest_routes(tid):
            response = sec.client.request(method, path, json=body, headers={**local(), "Origin": origin})
            assert response.status_code == 403, (origin, method, path, response.status_code)
    assert len(sec.terminals.list_terminals()) == 1 and not sec.backend.spawned[0].terminated
    assert terminal_tickets(tid) == []


def test_the_origins_of_the_local_interface_are_accepted(sec):
    tid = open_terminal(sec)
    for origin in ("http://127.0.0.1:5173", "http://localhost:8000", "http://[::1]:3000"):
        with sec.client.websocket_connect(stream_url(tid, ticket_for(sec, tid)), headers={"Origin": origin}) as ws:
            assert Probe(ws).read(lambda p: p.events).events[0]["type"] == "ready", origin
        assert sec.client.get("/v1/terminal/shells", headers={**local(), "Origin": origin}).status_code == 200


def test_a_matching_host_and_origin_do_not_open_the_websocket(sec, monkeypatch):
    """Si alguien amplió `PRAXEON_ALLOWED_HOSTS`, «Origin = Host» (válido para las sesiones) no sirve para la terminal."""
    monkeypatch.setenv("PRAXEON_ALLOWED_HOSTS", "evil.example,testserver")
    tid = open_terminal(sec)
    expect_closed(sec.client, stream_url(tid, ticket_for(sec, tid)), headers={"Host": "evil.example", "Origin": "http://evil.example"})


def test_dns_rebinding_is_stopped_before_reaching_the_terminal(sec):
    tid = open_terminal(sec)
    response = sec.client.get("/v1/terminal/shells", headers={**local(), "Host": "evil.example"})
    assert response.status_code == 400
    expect_closed(sec.client, stream_url(tid, ticket_for(sec, tid)), headers={"Host": "evil.example"})


# ---------------------------------------------------------------- 3. el ticket es la única credencial del canal


def test_the_websocket_needs_a_valid_ticket_and_nothing_else_opens_it(sec):
    tid = open_terminal(sec)
    expect_closed(sec.client, stream_url(tid, None))                                         # sin ticket
    expect_closed(sec.client, stream_url(tid, ""))
    expect_closed(sec.client, stream_url(tid, "wst_no-lo-emitio-nadie"))                     # inventado
    # la clave de la API no sustituye al ticket, ni en la URL ni en cabeceras (el perfil con autenticación no cambia nada)
    expect_closed(sec.client, f"/v1/terminal/{tid}/stream?token={LOCAL_API_KEY}")
    expect_closed(sec.client, stream_url(tid, None), headers=local())
    expect_closed(sec.client, stream_url(tid, None), headers={"Authorization": f"Bearer {LOCAL_API_KEY}"})
    assert sec.backend.spawned[0].written == []


def test_a_ticket_works_once_and_only_for_its_own_terminal(sec):
    first, second = open_terminal(sec), open_terminal(sec)
    ticket = ticket_for(sec, first)
    with sec.client.websocket_connect(stream_url(first, ticket)) as ws:
        assert Probe(ws).read(lambda p: p.events).events[0]["type"] == "ready"
    expect_closed(sec.client, stream_url(first, ticket))                                      # reutilizado
    expect_closed(sec.client, stream_url(second, ticket_for(sec, first)))                     # de otra terminal
    assert terminal_tickets(first) == [] and terminal_tickets(second) == []                  # y no queda ninguno suelto


def test_expired_and_remote_issued_tickets_are_refused(sec):
    tid = open_terminal(sec)
    scope = f"terminal:{tid}"
    expired = asyncio.run(websocket_module.issue_ws_ticket(scope, ttl_seconds=-1.0))
    expect_closed(sec.client, stream_url(tid, expired))
    from_a_device = asyncio.run(websocket_module.issue_ws_ticket(scope, device_id="dev_x", is_remote=True))
    expect_closed(sec.client, stream_url(tid, from_a_device))
    from_a_remote_host = asyncio.run(websocket_module.issue_ws_ticket(scope, is_remote=True))
    expect_closed(sec.client, stream_url(tid, from_a_remote_host))


def test_session_tickets_do_not_open_terminals_and_terminal_tickets_cannot_be_minted_elsewhere(sec):
    tid = open_terminal(sec)
    session_ticket = sec.client.post("/v1/auth/ws-ticket", json={"session_id": "sess_cualquiera"}, headers=local()).json()["ticket"]
    expect_closed(sec.client, stream_url(tid, session_ticket))

    scope = f"terminal:{tid}"
    assert sec.client.post("/v1/auth/ws-ticket", json={"session_id": scope}, headers=local()).status_code == 400
    assert sec.client.post(f"/v1/sessions/{scope}/ws-ticket", headers=local()).status_code == 400
    device = pair(sec.client, scope="total", name="MovilTotal", confirm_total=True)["tokens"]["access_token"]
    assert sec.client.post("/v1/auth/ws-ticket", json={"session_id": scope}, headers={"Authorization": f"Bearer {device}"}).status_code == 400
    assert terminal_tickets(tid) == []


def test_only_the_terminal_endpoint_issues_tickets_and_it_requires_authentication(sec):
    tid = open_terminal(sec)
    assert sec.client.post(f"/v1/terminal/{tid}/ticket").status_code == 401
    assert sec.client.post(f"/v1/terminal/{tid}/ticket", headers={"X-API-Key": "otra"}).status_code == 401
    assert sec.client.post("/v1/terminal/term_inexistente/ticket", headers=local()).status_code == 404   # sin ticket de un id ajeno
    assert terminal_tickets(tid) == []


# ---------------------------------------------------------------- 4. interruptor


@pytest.mark.parametrize("value", ["0", "false", "no", "off", "OFF"])
def test_the_feature_switch_turns_the_terminal_off_everywhere(sec, monkeypatch, value):
    tid = open_terminal(sec)
    ticket = ticket_for(sec, tid)
    monkeypatch.setenv("PRAXEON_TERMINAL", value)

    assert sec.client.get("/v1/terminal/shells", headers=local()).json()["data"]["enabled"] is False
    created = sec.client.post("/v1/terminal", json={}, headers=local())
    assert created.status_code == 403 and created.json()["code"] == "terminal_disabled"
    assert sec.client.post(f"/v1/terminal/{tid}/ticket", headers=local()).status_code == 403
    expect_closed(sec.client, stream_url(tid, ticket))                                      # ni con un ticket que ya tenía
    assert len(sec.backend.spawned) == 1


# ---------------------------------------------------------------- 5. aislamiento de agentes y del bus de eventos


def test_using_the_terminal_emits_nothing_on_the_mission_event_bus(sec):
    seen: list[Any] = []
    sec.service.event_bus.subscribe(seen.append)
    sessions_before = sec.service.event_bus.list_sessions()

    tid = open_terminal(sec)
    pty = sec.backend.spawned[0]
    with sec.client.websocket_connect(stream_url(tid, ticket_for(sec, tid))) as ws:
        probe = Probe(ws).read(lambda p: p.events)
        pty.feed(b"salida\r\n")
        probe.read(lambda p: b"salida" in p.output)
        ws.send_bytes(b"entrada\r")
        control(ws, type="resize", cols=100, rows=30)
        assert wait_until(lambda: pty.written == [b"entrada\r"] and pty.size == (100, 30))
    assert sec.client.delete(f"/v1/terminal/{tid}", headers=local()).status_code == 200

    assert seen == [] and sec.service.event_bus.list_sessions() == sessions_before


def test_no_agent_policy_or_tool_module_can_reach_the_terminal():
    """Análisis estático: solo el propio paquete, la API y la raíz de composición mencionan la terminal (D1)."""
    allowed = {
        "praxeon/server/terminal_guard.py", "praxeon/server/terminal_ws.py", "praxeon/server/routes/terminal.py",
        "praxeon/server/routes/__init__.py", "praxeon/server/app.py", "praxeon/server/websocket.py",
        "praxeon/server/bootstrap.py", "praxeon/server/dependencies.py", "praxeon/server/runtime_service/host.py",
    }
    pattern = re.compile(r"terminal_manager|runtime\.terminal|routes\.terminal|terminal_ws|terminal_guard|TerminalManager")
    offenders = []
    for path in (REPO_ROOT / "praxeon").rglob("*.py"):
        relative = path.relative_to(REPO_ROOT).as_posix()
        if relative.startswith("praxeon/runtime/terminal/") or relative in allowed:
            continue
        if pattern.search(path.read_text(encoding="utf-8", errors="replace")):
            offenders.append(relative)
    assert offenders == []


def test_the_terminal_package_does_not_import_agents_policy_or_the_event_bus():
    """El paquete de la terminal tampoco depende de nada que supervise o alimente a los agentes."""
    forbidden = re.compile(r"^\s*(from|import)\s+praxeon\.(agents|policy|domain|mcp|agy_tools|server\.services\.mission_service)", re.M)
    event_bus = re.compile(r"event_bus|EventBus|RuntimeEvent")
    for path in (REPO_ROOT / "praxeon" / "runtime" / "terminal").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not forbidden.search(text), path.name
        assert not event_bus.search(text), path.name


# ---------------------------------------------------------------- 6. lo tecleado y la salida no llegan a ningún registro


def test_typed_text_and_output_never_reach_audit_files_or_logs(sec, caplog):
    secret_in = "CLAVE-TECLEADA-9f3a"
    secret_out = "SALIDA-SECRETA-7b21"
    caplog.set_level(logging.DEBUG)
    tid = open_terminal(sec)
    pty = sec.backend.spawned[0]
    ticket = ticket_for(sec, tid)
    with sec.client.websocket_connect(stream_url(tid, ticket)) as ws:
        probe = Probe(ws).read(lambda p: p.events)
        ws.send_bytes(f"echo {secret_in}\r".encode())
        assert wait_until(lambda: len(pty.written) == 1)
        pty.feed(f"{secret_out}\r\n".encode())
        probe.read(lambda p: secret_out.encode() in p.output)
    # un intento remoto también deja rastro, pero nunca el contenido ni el ticket
    expect_closed(sec.client, stream_url(tid, ticket_for(sec, tid)), headers={"X-Forwarded-For": "203.0.113.7"})
    assert sec.client.delete(f"/v1/terminal/{tid}", headers=local()).status_code == 200

    files = [p for p in Path(sec.cache).rglob("*.jsonl")]
    assert any(p.name == "terminal_audit.jsonl" for p in files)
    haystack = "\n".join(p.read_text(encoding="utf-8") for p in files) + "\n" + caplog.text
    haystack += json.dumps(sec.audit.read_recent(100)) + json.dumps(sec.service.get_remote_security_guard().audit.read_recent(100))
    for needle in (secret_in, secret_out, ticket, LOCAL_API_KEY):
        assert needle not in haystack, needle
    events = [e["event"] for e in sec.audit.read_recent(100)]
    assert "terminal.opened" in events and "terminal.closed" in events


def test_the_audit_records_shell_folder_pid_exit_code_and_duration(sec):
    (sec.workspace / "src").mkdir()
    tid = create(sec, shell_id="cmd", cwd="src").json()["data"]["id"]
    pty = sec.backend.spawned[0]
    pty.finish(7)                                                              # la shell termina sola con código 7
    assert wait_until(lambda: any(e["event"] == "terminal.closed" for e in sec.audit.read_recent(50)))
    by_user = open_terminal(sec)
    assert sec.client.delete(f"/v1/terminal/{by_user}", headers=local()).status_code == 200

    lines = [json.loads(line) for line in (sec.cache / "terminal_audit.jsonl").read_text(encoding="utf-8").splitlines()]
    opened = next(e for e in lines if e["event"] == "terminal.opened" and e["terminal_id"] == tid)
    closed = next(e for e in lines if e["event"] == "terminal.closed" and e["terminal_id"] == tid)
    assert (opened["shell"], opened["cwd"], opened["pid"]) == ("cmd", "src", pty.pid)
    assert not os.path.isabs(opened["cwd"]) and not os.path.isabs(closed["cwd"])                 # carpeta RELATIVA al workspace
    assert (closed["shell"], closed["cwd"], closed["pid"], closed["exit_code"], closed["reason"]) == ("cmd", "src", pty.pid, 7, "exited")
    assert isinstance(closed["duration_seconds"], (int, float)) and closed["duration_seconds"] >= 0
    assert all(set(entry) <= ALLOWED_FIELDS | {"ts", "event"} for entry in lines)               # solo metadatos, ningún campo extra

    closed_by_user = next(e for e in lines if e["event"] == "terminal.closed" and e["terminal_id"] == by_user)
    assert closed_by_user["reason"] == "closed_by_user"


# ---------------------------------------------------------------- 7. parámetros de apertura: carpeta, shell, límite y workspace


def test_the_initial_folder_cannot_leave_the_workspace(sec):
    (sec.workspace / "src").mkdir()
    (sec.workspace / "leeme.txt").write_text("x", encoding="utf-8")
    refused = [
        "..", "../", "..\\", "src/../..", "src\\..\\..", "../privada", "src/../../privada",          # suben fuera del workspace
        str(sec.workspace), str(sec.workspace.parent), str(sec.private),                            # absolutas
        "/etc", "C:\\Windows", "C:/Windows", "C:", "\\\\servidor\\recurso",                         # absolutas o de unidad de otro SO
        "leeme.txt", "no-existe", "src/no-existe", "con\x00nul",                                    # no son una carpeta válida
    ]
    for cwd in refused:
        response = create(sec, cwd=cwd)
        assert response.status_code == 400 and response.json()["code"] == "terminal_path", repr(cwd)
    assert sec.backend.spawned == []                                                                # ninguna rechazada arrancó nada
    inside = create(sec, cwd="src")
    assert inside.status_code == 201 and inside.json()["data"]["cwd"] == "src"


def test_a_link_pointing_outside_the_workspace_cannot_be_the_initial_folder(sec):
    (sec.private / "secreta").mkdir()
    (sec.workspace / "src").mkdir()
    make_dir_link(sec.workspace / "atajo", sec.private)                                            # enlace hacia fuera
    make_dir_link(sec.workspace / "interno", sec.workspace / "src")                                # enlace que se queda dentro
    for cwd in ("atajo", "atajo/secreta"):
        response = create(sec, cwd=cwd)
        assert response.status_code == 400 and response.json()["code"] == "terminal_path", cwd
    assert sec.backend.spawned == []

    inside = create(sec, cwd="interno")                                                            # control: no se rechazan todos los enlaces
    assert inside.status_code == 201 and inside.json()["data"]["cwd"] == "src"
    assert Path(sec.backend.spawned[0].spawn_args["cwd"]).resolve() == (sec.workspace / "src").resolve()


@pytest.mark.parametrize(
    "shell_id",
    ["/bin/sh", "C:\\Windows\\System32\\cmd.exe", "cmd.exe", "cmd /c calc", "cmd;calc", "../cmd", "git-bash", "powershell", "sh\x00"],
)
def test_an_unknown_shell_id_is_refused_and_nothing_is_launched(sec, shell_id):
    response = create(sec, shell_id=shell_id)
    assert response.status_code == 400 and response.json()["code"] == "terminal_shell", repr(shell_id)
    assert sec.backend.spawned == []


def test_the_client_cannot_choose_the_executable_the_arguments_or_the_environment(sec):
    assert create(sec, shell_id="x" * 33).status_code == 422                                       # un id es corto; una ruta no cabe
    for extra in ({"argv": ["calc.exe"]}, {"args": ["/c", "calc"]}, {"command": "calc"}, {"env": {"PATH": "x"}},
                  {"executable": "cmd.exe"}, {"shell": "cmd"}, {"path": "C:\\Windows\\System32\\cmd.exe"}):
        assert create(sec, **extra).status_code == 422, extra
    assert sec.backend.spawned == []
    assert create(sec, shell_id="cmd").status_code == 201                                          # y por id sí
    assert sec.backend.spawned[0].spawn_args["argv"] == ["C:\\Windows\\System32\\cmd.exe", "/K"]  # lo decide el servidor


def test_the_limit_answers_429_and_a_closed_or_finished_terminal_frees_its_slot(sec):
    ids = [open_terminal(sec) for _ in range(MAX_TERMINALS)]
    over = create(sec)
    assert over.status_code == 429 and over.json()["code"] == "terminal_limit"
    assert len(sec.backend.spawned) == MAX_TERMINALS                                               # la rechazada no arrancó nada

    assert sec.client.delete(f"/v1/terminal/{ids[0]}", headers=local()).status_code == 200
    assert create(sec).status_code == 201                                                          # cerrar libera un hueco
    assert create(sec).status_code == 429

    sec.backend.spawned[1].finish(0)                                                               # una que termina sola, otro
    assert wait_until(lambda: sec.terminals.get_session(ids[1]).status == "exited")
    assert create(sec).status_code == 201


def test_concurrent_requests_cannot_exceed_the_limit(sec):
    attempts = MAX_TERMINALS + 5
    start = threading.Barrier(attempts)
    results: list[int] = []

    def attempt() -> None:
        client = TestClient(sec.app)
        start.wait(10)
        results.append(client.post("/v1/terminal", json={}, headers=local()).status_code)

    threads = [threading.Thread(target=attempt) for _ in range(attempts)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert sorted(results) == [201] * MAX_TERMINALS + [429] * 5
    assert len(sec.backend.spawned) == MAX_TERMINALS and len(sec.terminals.list_terminals()) == MAX_TERMINALS


def test_each_terminal_belongs_to_a_known_workspace_and_is_listed_only_there(sec):
    mine = create(sec).json()["data"]
    theirs = create(sec, workspace=str(sec.other)).json()["data"]
    assert Path(mine["workspace"]).resolve() == sec.workspace.resolve()
    assert Path(theirs["workspace"]).resolve() == sec.other.resolve()
    assert Path(sec.backend.spawned[1].spawn_args["cwd"]).resolve() == sec.other.resolve()         # arrancó en el suyo

    def listed(**params: str) -> list[str]:
        return [t["id"] for t in sec.client.get("/v1/terminal", params=params, headers=local()).json()["data"]]

    assert listed(workspace=str(sec.workspace)) == [mine["id"]]
    assert listed(workspace=str(sec.other)) == [theirs["id"]]
    assert listed(workspace=str(sec.private)) == []                                                # uno desconocido: nada, sin error
    assert set(listed()) == {mine["id"], theirs["id"]}


def test_a_workspace_that_is_not_known_cannot_host_a_terminal(sec, tmp_path):
    for workspace in (str(sec.private), str(tmp_path), ".", "..", "no/existe", str(REPO_ROOT)):
        response = create(sec, workspace=workspace)
        assert response.status_code == 400 and response.json()["code"] == "terminal_workspace", workspace
    assert sec.backend.spawned == []


def test_the_initial_folder_of_a_workspace_cannot_point_into_another_one(sec):
    for cwd in ("../proyecto", "../privada", str(sec.workspace), str(sec.private)):
        response = create(sec, workspace=str(sec.other), cwd=cwd)
        assert response.status_code == 400 and response.json()["code"] == "terminal_path", cwd
    assert sec.backend.spawned == []
