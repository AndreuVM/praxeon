"""La terminal integrada dentro del servidor (R-093, RQ-013): la crea la raíz de composición y el lifespan la apaga.

Crear el servicio no debe arrancar nada (ni pseudoterminal ni shells), y al apagar el servidor no puede quedar ninguna shell
viva con sus procesos. Sin procesos reales: backend falso.
"""

import os

from fastapi.testclient import TestClient

from praxeon.runtime.terminal import TerminalManager
from praxeon.runtime.terminal import manager as manager_module
from praxeon.server.app import create_app
from praxeon.server.bootstrap import build_runtime_service

from tests.terminal_fakes import FakeBackend, make_manager


def test_the_service_owns_a_terminal_manager_that_starts_nothing_until_used(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(manager_module, "create_default_backend", lambda: calls.append(1) or FakeBackend())
    db_dir = tmp_path / "db"
    service = build_runtime_service(security_profile="dev", db_dir=str(db_dir))

    terminals = service.terminal_manager
    assert isinstance(terminals, TerminalManager)
    assert terminals.list_terminals() == [] and calls == []         # ni pseudoterminal ni shells al construir
    assert terminals.audit.log_path == os.path.join(str(db_dir), "terminal_audit.jsonl")


def test_shutting_down_the_server_closes_every_open_terminal(tmp_path):
    backend = FakeBackend()
    terminals = make_manager(str(tmp_path), backend)
    service = build_runtime_service(security_profile="dev", db_dir=str(tmp_path / "db"), terminal_manager=terminals)
    app = create_app(profile="dev", service=service)

    with TestClient(app):
        terminals.create()
        terminals.create()
        assert all(not pty.terminated for pty in backend.spawned)

    assert len(backend.spawned) == 2 and all(pty.terminated and pty.closed for pty in backend.spawned)
    assert terminals.list_terminals() == []
    reasons = {e["reason"] for e in terminals.audit.read_recent() if e["event"] == "terminal.closed"}
    assert reasons == {"server_shutdown"}
