"""API REST y canal WebSocket de la terminal integrada (R-094, RQ-013): crear, listar, cerrar, teclear, reenganchar y salir.

Sin procesos reales: el gestor lleva un backend falso (`tests/terminal_fakes.py`). Las pruebas de seguridad (remoto, Origin,
tickets, interruptor) están en `tests/security/test_terminal_security.py`.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from praxeon.runtime.terminal import TerminalManager
from praxeon.runtime.terminal.errors import PtyUnavailableError
from praxeon.runtime.terminal.manager import MAX_INPUT_FRAME
from praxeon.server import terminal_ws
from praxeon.server.app import create_app
from praxeon.server.bootstrap import build_runtime_service
from praxeon.server.terminal_guard import is_loopback_origin

from tests.terminal_fakes import SHELLS, FakeBackend, Probe, control, make_dir_link, make_manager, wait_until


# ---------------------------------------------------------------- utilidades


@pytest.fixture
def make_env(tmp_path, monkeypatch):
    """Fábrica de entornos: servidor con un gestor de terminales falso, sin autenticación (perfil dev, escritorio local)."""
    monkeypatch.setenv("PRAXEON_CACHE_DIR", str(tmp_path / "cache"))
    for name in ("PRAXEON_TERMINAL", "PRAXEON_API_KEY", "PRAXEON_REQUIRE_AUTH", "PRAXEON_ALLOWED_ORIGINS", "PRAXEON_ALLOWED_HOSTS"):
        monkeypatch.delenv(name, raising=False)
    created: list[Any] = []

    def factory(manager: TerminalManager | None = None, **overrides: Any) -> SimpleNamespace:
        workspace = tmp_path / "proyecto"
        (workspace / "src").mkdir(parents=True, exist_ok=True)
        (workspace / "leeme.txt").write_text("hola", encoding="utf-8")
        backend = FakeBackend()
        terminals = manager or make_manager(str(workspace), backend, **overrides)
        service = build_runtime_service(security_profile="dev", db_dir=str(tmp_path / "db"), terminal_manager=terminals)
        app = create_app(profile="dev", service=service)
        created.append(terminals)
        return SimpleNamespace(
            client=TestClient(app), app=app, service=service, terminals=terminals, backend=backend, workspace=str(workspace)
        )

    yield factory
    for terminals in created:
        terminals.close_all("test")


@pytest.fixture
def env(make_env):
    return make_env()


def create(env: SimpleNamespace, **body: Any) -> dict[str, Any]:
    response = env.client.post("/v1/terminal", json=body)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def ticket_for(env: SimpleNamespace, terminal_id: str) -> str:
    response = env.client.post(f"/v1/terminal/{terminal_id}/ticket")
    assert response.status_code == 200, response.text
    return response.json()["data"]["ticket"]


def connect(env: SimpleNamespace, terminal_id: str, **kwargs: Any) -> Any:
    ticket = kwargs.pop("ticket", None) or ticket_for(env, terminal_id)
    return env.client.websocket_connect(f"/v1/terminal/{terminal_id}/stream?ticket={ticket}", **kwargs)


# ---------------------------------------------------------------- REST


def test_the_capabilities_endpoint_describes_what_this_machine_offers(env):
    response = env.client.get("/v1/terminal/shells")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["enabled"] is True and data["pty_available"] is True and data["backend"] == "fake"
    assert data["max_terminals"] == 6 and data["default_shell"] == "cmd"        # `sh` no es de las preferidas del sistema
    assert [s["id"] for s in data["shells"]] == ["sh", "cmd"]
    assert all("path" not in shell and "argv" not in shell for shell in data["shells"])      # el cliente nunca ve rutas


def test_create_list_and_close_a_terminal(env):
    info = create(env, cols=100, rows=30)
    assert info["id"].startswith("term_") and info["status"] == "running"
    assert (info["cols"], info["rows"], info["shell"], info["cwd"]) == (100, 30, "cmd", "")
    assert info["workspace"] == env.workspace
    assert env.backend.spawned[0].spawn_args["cwd"] == os.path.realpath(env.workspace)

    listed = env.client.get("/v1/terminal").json()["data"]
    assert [item["id"] for item in listed] == [info["id"]]
    assert env.client.get("/v1/terminal", params={"workspace": env.workspace}).json()["data"][0]["id"] == info["id"]
    assert env.client.get("/v1/terminal", params={"workspace": env.workspace + "-otro"}).json()["data"] == []
    assert "output" not in listed[0] and "buffer" not in listed[0]                            # nunca el contenido

    closed = env.client.delete(f"/v1/terminal/{info['id']}")
    assert closed.status_code == 200 and closed.json()["data"]["id"] == info["id"]
    assert env.backend.spawned[0].terminated and env.backend.spawned[0].closed
    assert env.client.get("/v1/terminal").json()["data"] == []


def test_the_initial_folder_must_be_inside_the_workspace(env):
    assert create(env, cwd="src")["cwd"] == "src"
    for bad in ("..", "../fuera", os.path.abspath(env.workspace), "src/../..", "leeme.txt", "no-existe"):
        response = env.client.post("/v1/terminal", json={"cwd": bad})
        assert response.status_code == 400, bad
        assert response.json()["code"] == "terminal_path", bad
    assert len(env.backend.spawned) == 1                                                       # las rechazadas no arrancaron nada


def test_a_link_that_leaves_the_workspace_cannot_be_the_initial_folder(env, tmp_path):
    outside = tmp_path / "fuera"
    outside.mkdir()
    make_dir_link(os.path.join(env.workspace, "atajo"), outside)
    response = env.client.post("/v1/terminal", json={"cwd": "atajo"})
    assert response.status_code == 400 and response.json()["code"] == "terminal_path"
    assert env.backend.spawned == []


def test_each_workspace_only_sees_its_own_terminals(make_env, tmp_path):
    other = tmp_path / "otro-proyecto"
    other.mkdir()
    known = {str(tmp_path / "proyecto"), str(other)}

    def resolver(workspace: str | None) -> str:
        chosen = workspace or str(tmp_path / "proyecto")
        if chosen not in known:
            raise PermissionError("El workspace no está entre los conocidos.")
        return chosen

    env = make_env(workspace_resolver=resolver)
    mine = create(env)
    theirs = create(env, workspace=str(other))
    assert mine["workspace"] != theirs["workspace"]
    assert [t["id"] for t in env.client.get("/v1/terminal", params={"workspace": mine["workspace"]}).json()["data"]] == [mine["id"]]
    assert [t["id"] for t in env.client.get("/v1/terminal", params={"workspace": theirs["workspace"]}).json()["data"]] == [theirs["id"]]
    assert {t["id"] for t in env.client.get("/v1/terminal").json()["data"]} == {mine["id"], theirs["id"]}
    assert env.backend.spawned[1].spawn_args["cwd"] == os.path.realpath(str(other))


def test_the_client_chooses_a_shell_by_id_never_an_executable_or_arguments(env):
    assert create(env, shell_id="cmd")["shell"] == "cmd"
    unknown = env.client.post("/v1/terminal", json={"shell_id": "/bin/sh"})
    assert unknown.status_code == 400 and unknown.json()["code"] == "terminal_shell"
    too_long = env.client.post("/v1/terminal", json={"shell_id": "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"})
    assert too_long.status_code == 422
    for extra in ({"argv": ["calc.exe"]}, {"command": "calc"}, {"env": {"A": "1"}}, {"executable": "x"}, {"shell": "cmd"}):
        assert env.client.post("/v1/terminal", json=extra).status_code == 422, extra
    assert [pty.spawn_args["argv"][0] for pty in env.backend.spawned] == ["C:\\Windows\\System32\\cmd.exe"]


def test_sizes_are_validated_and_clamped(env):
    for body in ({"cols": 0}, {"rows": 0}, {"cols": 100_000}, {"rows": -3}, {"cols": "ancho"}):
        assert env.client.post("/v1/terminal", json=body).status_code == 422, body
    info = create(env, cols=5, rows=4)
    assert (info["cols"], info["rows"]) == (10, 4)                                         # el servidor acota: mínimo 10 columnas


def test_domain_errors_have_stable_codes_and_a_string_detail(make_env):
    limited = make_env(max_terminals=1)
    create(limited)
    over = limited.client.post("/v1/terminal", json={})
    assert over.status_code == 429 and over.json()["code"] == "terminal_limit" and isinstance(over.json()["detail"], str)

    missing = limited.client.delete("/v1/terminal/term_inexistente")
    assert missing.status_code == 404 and missing.json()["code"] == "terminal_not_found"
    assert limited.client.post("/v1/terminal/term_inexistente/ticket").status_code == 404


def test_an_unknown_workspace_is_refused(make_env, tmp_path):
    known = str(tmp_path / "proyecto")

    def resolver(workspace: str | None) -> str:
        if workspace in (None, "", known):
            return known
        raise PermissionError("El workspace no está entre los conocidos.")

    env = make_env(workspace_resolver=resolver)
    response = env.client.post("/v1/terminal", json={"workspace": str(tmp_path)})
    assert response.status_code == 400 and response.json()["code"] == "terminal_workspace"
    assert env.backend.spawned == []


def test_without_a_pseudoterminal_there_is_no_degraded_mode(make_env, tmp_path):
    def missing() -> Any:
        raise PtyUnavailableError("Falta pywinpty: instala el extra «terminal».")

    manager = TerminalManager(
        backend_factory=missing, shells=lambda: list(SHELLS), environment=lambda: {"PATH": "/bin"},
        workspace_resolver=lambda _workspace: str(tmp_path / "proyecto"),
    )
    env = make_env(manager)
    capabilities = env.client.get("/v1/terminal/shells")
    assert capabilities.status_code == 200
    data = capabilities.json()["data"]
    assert data["enabled"] is True and data["pty_available"] is False and "pywinpty" in data["install_hint"]
    response = env.client.post("/v1/terminal", json={})
    assert response.status_code == 503 and response.json()["code"] == "pty_unavailable" and "pywinpty" in response.json()["detail"]


def test_the_feature_switch_turns_everything_off_but_keeps_explaining(make_env):
    state = {"on": True}
    env = make_env(enabled=lambda: state["on"])
    info = create(env)
    state["on"] = False

    data = env.client.get("/v1/terminal/shells").json()["data"]
    assert data["enabled"] is False and data["pty_available"] is False and data["shells"] == []
    created = env.client.post("/v1/terminal", json={})
    assert created.status_code == 403 and created.json()["code"] == "terminal_disabled"
    ticket = env.client.post(f"/v1/terminal/{info['id']}/ticket")
    assert ticket.status_code == 403 and ticket.json()["code"] == "terminal_disabled"
    assert env.client.delete(f"/v1/terminal/{info['id']}").status_code == 200               # cerrar sigue permitido


# ---------------------------------------------------------------- WebSocket


def test_the_websocket_streams_output_takes_keystrokes_and_resizes(env):
    info = create(env)
    pty = env.backend.spawned[0]
    with connect(env, info["id"]) as ws:
        probe = Probe(ws).read(lambda p: p.events)
        ready = probe.events[0]
        assert ready["type"] == "ready" and ready["writer"] is True and ready["truncated"] is False
        assert ready["terminal"]["id"] == info["id"] and ready["terminal"]["status"] == "running"

        pty.feed("hola ñ ✓\r\n".encode())
        probe.read(lambda p: b"\r\n" in p.output)
        assert probe.output == "hola ñ ✓\r\n".encode()                                    # bytes de la shell tal cual

        ws.send_bytes(b"ls\r")
        assert wait_until(lambda: pty.written == [b"ls\r"])
        control(ws, type="resize", cols=120, rows=40)
        assert wait_until(lambda: pty.size == (120, 40))
        control(ws, type="ping")
        probe.read(lambda p: {"type": "pong"} in p.events)


def test_closing_the_socket_keeps_the_shell_and_reattaching_replays_the_recent_output(env):
    info = create(env)
    pty = env.backend.spawned[0]
    with connect(env, info["id"]) as ws:
        pty.feed(b"uno\r\n")
        Probe(ws).read(lambda p: b"uno" in p.output)
    assert not pty.terminated                                                              # soltar el socket no mata la shell
    assert [t["status"] for t in env.client.get("/v1/terminal").json()["data"]] == ["running"]

    pty.feed(b"dos\r\n")                                                                   # sale mientras nadie mira
    assert wait_until(lambda: env.terminals.get_session(info["id"]).end_offset() == len(b"uno\r\ndos\r\n"))
    with connect(env, info["id"]) as ws:
        probe = Probe(ws).read(lambda p: p.output.endswith(b"dos\r\n"))
        assert probe.output == b"uno\r\ndos\r\n"
        assert probe.events[0]["type"] == "ready" and probe.events[0]["writer"] is True


def test_the_exit_code_arrives_after_all_the_output_and_the_socket_closes_normally(env):
    info = create(env)
    pty = env.backend.spawned[0]
    with connect(env, info["id"]) as ws:
        probe = Probe(ws).read(lambda p: p.events)
        pty.feed(b"adios\r\n")
        pty.finish(3)
        probe.read(lambda p: p.close_code is not None)
    assert probe.output == b"adios\r\n"
    assert probe.log[-1] == ("json", {"type": "exit", "code": 3})                          # el aviso va después de toda la salida
    assert probe.close_code == 1000
    assert env.client.get("/v1/terminal").json()["data"][0]["exit_code"] == 3             # sigue consultable un rato

    with connect(env, info["id"]) as ws:                                                  # reenganchar a una terminada también funciona
        again = Probe(ws).read(lambda p: p.close_code is not None)
    assert again.output == b"adios\r\n" and again.log[-1] == ("json", {"type": "exit", "code": 3})


def test_deleting_a_terminal_ends_the_connected_clients(env):
    info = create(env)
    with connect(env, info["id"]) as ws:
        probe = Probe(ws).read(lambda p: p.events)
        assert env.client.delete(f"/v1/terminal/{info['id']}").status_code == 200
        probe.read(lambda p: p.close_code is not None)
    assert probe.events[-1]["type"] == "exit" and probe.close_code == 1000


def test_only_one_client_types_and_a_new_one_takes_the_keyboard(env):
    info = create(env)
    pty = env.backend.spawned[0]
    with connect(env, info["id"]) as first, connect(env, info["id"]) as second:
        p1 = Probe(first).read(lambda p: p.events)
        p2 = Probe(second).read(lambda p: p.events)
        assert p2.events[0]["writer"] is True
        p1.read(lambda p: {"type": "writer", "active": False} in p.events)                # el primero deja de teclear

        first.send_bytes(b"A")                                                             # ya solo mira: se ignora
        control(first, type="resize", cols=77, rows=33)                                    # y no redimensiona
        control(first, type="ping")
        p1.read(lambda p: {"type": "pong"} in p.events)                                    # lo anterior ya está procesado
        assert pty.written == [] and pty.size == (80, 24)
        second.send_bytes(b"B")
        assert wait_until(lambda: pty.written == [b"B"])

        control(first, type="claim")                                                       # y puede recuperar el teclado
        p1.read(lambda p: {"type": "writer", "active": True} in p.events)
        p2.read(lambda p: {"type": "writer", "active": False} in p.events)
        first.send_bytes(b"C")
        assert wait_until(lambda: pty.written == [b"B", b"C"])


def test_input_frames_are_limited_to_64_kb(env):
    info = create(env)
    pty = env.backend.spawned[0]
    with connect(env, info["id"]) as ws:
        probe = Probe(ws).read(lambda p: p.events)
        ws.send_bytes(b"x" * MAX_INPUT_FRAME)                                              # justo el máximo: pasa
        assert wait_until(lambda: [len(chunk) for chunk in pty.written] == [MAX_INPUT_FRAME])
        ws.send_bytes(b"y" * (MAX_INPUT_FRAME + 1))                                        # uno más: cierre 1009
        probe.read(lambda p: p.close_code is not None)
    assert probe.close_code == 1009
    assert [len(chunk) for chunk in pty.written] == [MAX_INPUT_FRAME]


def test_control_frames_are_limited_to_4_kb_and_closing_the_channel_keeps_the_shell(env):
    info = create(env)
    pty = env.backend.spawned[0]
    with connect(env, info["id"]) as ws:
        probe = Probe(ws).read(lambda p: p.events)
        ws.send_text(json.dumps({"type": "ping", "relleno": "x" * terminal_ws.MAX_CONTROL_FRAME}))
        probe.read(lambda p: p.close_code is not None)
    assert probe.close_code == 1009
    assert not pty.terminated and env.terminals.get_session(info["id"]).status == "running"


def test_a_slow_client_cannot_make_the_output_grow_without_limit(make_env, monkeypatch):
    """Si el cliente no acepta datos la shell sigue produciendo, pero en memoria solo queda el búfer y al cliente se le avisa."""
    env = make_env(buffer_bytes=64)
    info = create(env)
    pty = env.backend.spawned[0]
    session = env.terminals.get_session(info["id"])
    entered, release = threading.Event(), threading.Event()
    original = terminal_ws._Sender.binary

    async def stalled(self: Any, data: bytes) -> None:
        entered.set()
        await asyncio.to_thread(release.wait, 10)         # el navegador no acepta más datos hasta que se le libere
        await original(self, data)

    monkeypatch.setattr(terminal_ws._Sender, "binary", stalled)
    flood = b"0123456789" * 30                             # 300 bytes contra un búfer de 64
    with connect(env, info["id"]) as ws:
        probe = Probe(ws).read(lambda p: p.events)
        pty.feed(b"primero")
        assert entered.wait(5)                             # la salida ya va hacia el cliente y está atascada
        pty.feed(flood + b"<FIN>")
        assert wait_until(lambda: session.end_offset() == len(b"primero") + len(flood) + len(b"<FIN>"))
        assert len(session.read_output(None).data) <= 64   # lo que hay en memoria nunca pasa del búfer
        release.set()
        probe.read(lambda p: p.output.endswith(b"<FIN>"))
    skipped = [event for event in probe.events if event["type"] == "skipped"]
    assert skipped and skipped[0]["bytes"] > 0             # se le dice cuánto se perdió
    assert len(probe.output) <= len(b"primero") + 64       # y no recibe más de lo que cabe en el búfer


def test_garbage_control_frames_are_ignored_without_dropping_the_connection(env):
    info = create(env)
    pty = env.backend.spawned[0]
    with connect(env, info["id"]) as ws:
        probe = Probe(ws).read(lambda p: p.events)
        for junk in ("no es json", "[1, 2]", "null", '"resize"', json.dumps({"type": "desconocido"}),
                     json.dumps({"type": "resize", "cols": "ancho", "rows": True}),
                     json.dumps({"type": "resize", "cols": 10**9, "rows": 24}),
                     json.dumps({"type": "resize", "cols": 80})):
            ws.send_text(junk)
        control(ws, type="ping")
        probe.read(lambda p: {"type": "pong"} in p.events)
    assert pty.size == (80, 24)                                                            # el tamaño inicial no cambió


def test_a_failing_shell_write_does_not_break_the_channel(env):
    info = create(env)
    pty = env.backend.spawned[0]
    pty.write_error = OSError("pipe roto")
    with connect(env, info["id"]) as ws:
        probe = Probe(ws).read(lambda p: p.events)
        ws.send_bytes(b"x")
        control(ws, type="ping")
        probe.read(lambda p: {"type": "pong"} in p.events)


def test_a_terminal_that_disappeared_closes_with_4404(env):
    info = create(env)
    ticket = ticket_for(env, info["id"])
    assert env.client.delete(f"/v1/terminal/{info['id']}").status_code == 200
    with pytest.raises(WebSocketDisconnect) as closed, connect(env, info["id"], ticket=ticket):
        pass
    assert closed.value.code == 4404


def test_a_replay_that_starts_mid_stream_is_flagged_as_truncated(make_env):
    env = make_env(buffer_bytes=64)
    info = create(env)
    pty = env.backend.spawned[0]
    pty.feed(b"0123456789" * 30)                                                           # 300 bytes en un búfer de 64
    assert wait_until(lambda: env.terminals.get_session(info["id"]).end_offset() == 300)
    with connect(env, info["id"]) as ws:
        probe = Probe(ws).read(lambda p: len(p.output) > 0)
        assert probe.events[0]["truncated"] is True                                        # la repetición empieza a mitad del flujo
    assert 0 < len(probe.output) <= 64


# ---------------------------------------------------------------- Origin


@pytest.mark.parametrize(
    "origin, allowed",
    [
        (None, True), ("http://localhost", True), ("http://localhost:5173", True), ("https://localhost:8443", True),
        ("http://127.0.0.1:8000", True), ("http://[::1]:8000", True), ("HTTP://LOCALHOST:3000", True),
        ("", False), ("null", False), ("https://evil.example", False), ("http://localhost.evil.example", False),
        ("http://127.0.0.1.evil.example", False), ("http://localhost@evil.example", False),
        ("http://evil.example#@localhost", False), ("ftp://localhost", False), ("file://", False), ("http://[::1", False),
        ("http://192.168.1.10:8000", False), ("http://0.0.0.0:8000", False), ("http://127.0.0.2", False),
    ],
)
def test_only_loopback_origins_are_accepted(origin, allowed):
    assert is_loopback_origin(origin) is allowed
