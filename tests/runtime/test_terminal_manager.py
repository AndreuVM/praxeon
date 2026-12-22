"""TerminalManager con un pseudoterminal falso (R-093, RQ-013): ciclo de vida, límites, carpeta inicial, búfer y escritor único.

Sin procesos reales: la salida se inyecta en un `FakePty`. Las pruebas con una shell de verdad están en
`test_terminal_pty_smoke.py`.
"""

import asyncio
import concurrent.futures.thread
import json
import os
import sys
import threading
import time

import pytest

from praxeon.runtime.terminal import (
    MAX_INPUT_FRAME,
    PtyUnavailableError,
    TerminalAuditLog,
    TerminalDisabledError,
    TerminalLimitError,
    TerminalNotFoundError,
    TerminalPathError,
    TerminalSession,
    TerminalShellError,
    TerminalWorkspaceError,
)
from praxeon.runtime.terminal import manager as manager_module
from praxeon.runtime.terminal.manager import OutputBuffer, _align_replay

from tests.terminal_fakes import FakeBackend, FakePty, make_manager, wait_until


@pytest.fixture
def workspace(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app").mkdir()
    (tmp_path / "README.md").write_text("hola", encoding="utf-8")
    return str(tmp_path)


# ---------------------------------------------------------------- búfer circular


def test_buffer_keeps_only_the_last_bytes_and_counts_absolute_offsets():
    buf = OutputBuffer(capacity=10)
    buf.append(b"abcdefghij")
    assert (buf.start, buf.end) == (0, 10)
    buf.append(b"klm")
    assert (buf.start, buf.end) == (3, 13)
    data, nxt, skipped = buf.read_from(None)
    assert nxt == 13 and skipped == 0
    assert data == b"defghijklm"


def test_a_slow_client_skips_to_the_oldest_byte_that_remains_and_is_told_how_much_it_lost():
    buf = OutputBuffer(capacity=8)
    buf.append(b"0123456789ABCDEF")           # sobreescribe: quedan «89ABCDEF» (offsets 8..16)
    data, nxt, skipped = buf.read_from(2)      # el cliente iba por el offset 2
    assert skipped == 6 and nxt == 16 and data == b"89ABCDEF"
    assert buf.read_from(nxt)[0] == b""        # nada nuevo


def test_reading_in_pieces_follows_the_offset():
    buf = OutputBuffer(capacity=100)
    buf.append(b"abcdef")
    first, nxt, _ = buf.read_from(0, limit=4)
    second, nxt2, _ = buf.read_from(nxt, limit=4)
    assert (first, second, nxt2) == (b"abcd", b"ef", 6)


def test_a_replay_that_starts_mid_stream_drops_the_broken_first_line():
    # un carácter UTF-8 sin su inicio y una línea cortada con una secuencia de escape a medias
    assert _align_replay("\x9fé".encode("latin-1") + b"[31mrojo\nlinea completa\n") == b"linea completa\n"
    assert _align_replay(b"\x80\x80abc") == b"abc"
    assert _align_replay(b"limpio") == b"limpio"


def test_a_complete_buffer_is_replayed_untouched():
    buf = OutputBuffer(capacity=100)
    buf.append(b"\x1b[31mrojo\x1b[0m\nlinea\n")  # sin pérdida: no se recorta nada
    assert buf.read_from(None)[0] == b"\x1b[31mrojo\x1b[0m\nlinea\n"


# ---------------------------------------------------------------- crear y validar


def test_create_starts_the_shell_with_the_workspace_folder_and_the_clean_environment(workspace):
    backend = FakeBackend()
    manager = make_manager(workspace, backend, environment=lambda: {"ONLY": "this"})
    session = manager.create(shell="sh", cols=120, rows=40)

    args = backend.spawned[0].spawn_args
    assert args["argv"] == ["/bin/sh"]
    assert os.path.samefile(args["cwd"], workspace)
    assert args["env"] == {"ONLY": "this"}
    assert (args["cols"], args["rows"]) == (120, 40)
    info = session.info()
    assert info.status == "running" and info.cwd == "" and info.shell == "sh"
    assert info.id.startswith("term_") and info.pid == backend.spawned[0].pid
    manager.close_all()


def test_the_start_folder_can_be_a_subfolder_given_relative_to_the_workspace(workspace):
    backend = FakeBackend()
    manager = make_manager(workspace, backend)
    session = manager.create(cwd="src/app")
    assert session.info().cwd == "src/app"
    assert os.path.samefile(backend.spawned[0].spawn_args["cwd"], os.path.join(workspace, "src", "app"))
    manager.close_all()


@pytest.mark.parametrize("bad", ["..", "../fuera", "src/../../fuera", "/etc", "C:\\Windows", "C:/Windows", "src/\x00"])
def test_the_start_folder_cannot_leave_the_workspace_or_be_absolute(workspace, bad):
    manager = make_manager(workspace)
    with pytest.raises(TerminalPathError):
        manager.create(cwd=bad)


def test_the_start_folder_must_exist_and_be_a_folder(workspace):
    manager = make_manager(workspace)
    with pytest.raises(TerminalPathError):
        manager.create(cwd="no-existe")
    with pytest.raises(TerminalPathError):
        manager.create(cwd="README.md")


def test_a_symlink_that_points_outside_the_workspace_is_rejected(workspace, tmp_path_factory):
    outside = tmp_path_factory.mktemp("fuera")
    link = os.path.join(workspace, "enlace")
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("este sistema no permite crear enlaces simbólicos sin privilegios")
    manager = make_manager(workspace)
    with pytest.raises(TerminalPathError):
        manager.create(cwd="enlace")


def test_an_unknown_workspace_is_rejected(workspace):
    def resolver(_ws):
        raise PermissionError("El workspace indicado no pertenece a los workspaces conocidos del escritorio.")

    manager = make_manager(workspace, workspace_resolver=resolver)
    with pytest.raises(TerminalWorkspaceError):
        manager.create(workspace="C:/otro")


def test_only_known_shell_ids_are_accepted_never_a_path(workspace):
    manager = make_manager(workspace)
    for bad in ("powershell", "/bin/bash", "C:\\Windows\\System32\\cmd.exe", "sh -c 'rm -rf /'"):
        with pytest.raises(TerminalShellError):
            manager.create(shell=bad)


def test_without_a_shell_id_the_default_shell_is_used(workspace):
    backend = FakeBackend()
    manager = make_manager(workspace, backend, shells=lambda: [])
    with pytest.raises(TerminalShellError):
        manager.create()

    manager = make_manager(workspace, backend)
    manager.create()
    assert backend.spawned[0].spawn_args["argv"][0] in ("/bin/sh", "C:\\Windows\\System32\\cmd.exe")
    manager.close_all()


def test_the_size_is_clamped_to_sane_values(workspace):
    backend = FakeBackend()
    manager = make_manager(workspace, backend)
    manager.create(cols=1, rows=9999)
    assert (backend.spawned[0].spawn_args["cols"], backend.spawned[0].spawn_args["rows"]) == (10, 300)
    manager.close_all()


# ---------------------------------------------------------------- límite, apagado y falta de PTY


def test_the_terminal_limit_counts_only_running_ones(workspace):
    backend = FakeBackend()
    manager = make_manager(workspace, backend, max_terminals=2)
    manager.create()
    manager.create()
    with pytest.raises(TerminalLimitError):
        manager.create()

    backend.spawned[0].finish(0)               # una termina sola: ya no cuenta
    assert wait_until(lambda: manager.list_terminals()[0].status == "exited")
    manager.create()
    manager.close_all()


def test_the_limit_comes_from_the_environment(workspace, monkeypatch):
    monkeypatch.setenv("PRAXEON_TERMINAL_MAX", "1")
    manager = make_manager(workspace, max_terminals=None)
    manager.create()
    with pytest.raises(TerminalLimitError):
        manager.create()
    manager.close_all()


@pytest.mark.parametrize("value, expected", [("", 6), ("abc", 6), ("0", 1), ("3", 3), ("500", 20)])
def test_configured_limit_is_validated_and_bounded(monkeypatch, value, expected):
    monkeypatch.setenv("PRAXEON_TERMINAL_MAX", value)
    assert manager_module.configured_max_terminals() == expected


@pytest.mark.parametrize("value", ["0", "false", "no", "off", " OFF "])
def test_praxeon_terminal_off_disables_the_feature(workspace, monkeypatch, value):
    monkeypatch.setenv("PRAXEON_TERMINAL", value)
    assert manager_module.terminal_enabled() is False
    manager = make_manager(workspace, enabled=None)
    with pytest.raises(TerminalDisabledError):
        manager.create()
    caps = manager.capabilities()
    assert caps["enabled"] is False and caps["pty_available"] is False
    assert caps["shells"] == [] and caps["default_shell"] is None       # apagada: no se sondea ni se cuenta nada del equipo


def test_the_feature_is_on_by_default(monkeypatch):
    monkeypatch.delenv("PRAXEON_TERMINAL", raising=False)
    assert manager_module.terminal_enabled() is True


def test_without_a_real_pty_there_is_no_terminal_and_the_reason_is_explained(workspace):
    def factory():
        raise PtyUnavailableError('Instala la dependencia: pip install "praxeon[terminal]"')

    manager = make_manager(workspace, backend=None, backend_factory=factory)
    manager._backend = None
    caps = manager.capabilities()
    assert caps["enabled"] is True and caps["pty_available"] is False
    assert "praxeon[terminal]" in caps["install_hint"]
    with pytest.raises(PtyUnavailableError):
        manager.create()


def test_capabilities_list_the_shells_without_exposing_their_paths(workspace):
    manager = make_manager(workspace)
    caps = manager.capabilities()
    assert caps["backend"] == "fake" and caps["pty_available"] is True
    assert caps["shells"] == [{"id": "sh", "label": "sh"}, {"id": "cmd", "label": "Símbolo del sistema (CMD)"}]
    assert "bin" not in json.dumps(caps["shells"]) and "Windows" not in json.dumps(caps["shells"])
    assert caps["max_terminals"] == 6 and caps["default_shell"] in ("sh", "cmd")


def test_a_failing_spawn_does_not_leave_a_half_created_terminal(workspace):
    manager = make_manager(workspace, FakeBackend(fail_with=TerminalShellError("no arranca")))
    with pytest.raises(TerminalShellError):
        manager.create()
    assert manager.list_terminals() == []


# ---------------------------------------------------------------- salida, reenganche y escritor único


def test_the_output_is_buffered_and_a_new_client_receives_the_recent_history(workspace):
    backend = FakeBackend()
    manager = make_manager(workspace, backend)
    session = manager.create()
    backend.spawned[0].feed("hola ñ ✓\r\n".encode())
    backend.spawned[0].feed(b"segunda linea\r\n")
    assert wait_until(lambda: session.end_offset() > 10)

    chunk = session.read_output(None)               # un cliente que se engancha ahora: recibe el historial
    assert chunk.data.decode("utf-8") == "hola ñ ✓\r\nsegunda linea\r\n"
    assert chunk.skipped == 0 and chunk.exited is False
    assert session.read_output(chunk.next_offset).data == b""
    manager.close_all()


def test_two_clients_read_the_same_output_each_at_its_own_pace(workspace):
    backend = FakeBackend()
    manager = make_manager(workspace, backend)
    session = manager.create()
    backend.spawned[0].feed(b"AAAA")
    assert wait_until(lambda: session.end_offset() == 4)
    fast = session.read_output(0)
    backend.spawned[0].feed(b"BBBB")
    assert wait_until(lambda: session.end_offset() == 8)
    assert session.read_output(fast.next_offset).data == b"BBBB"
    assert session.read_output(0).data == b"AAAABBBB"  # el lento sigue desde el principio
    manager.close_all()


def test_the_output_is_bounded_by_the_buffer_size(workspace):
    backend = FakeBackend()
    manager = make_manager(workspace, backend, buffer_bytes=64)
    session = manager.create()
    for _ in range(20):
        backend.spawned[0].feed(b"x" * 32)
    assert wait_until(lambda: session.end_offset() == 640)
    chunk = session.read_output(0)
    assert len(chunk.data) <= 64 and chunk.skipped > 0
    assert session.replay_truncated is True
    manager.close_all()


def test_waiting_for_output_wakes_up_when_the_shell_prints(workspace):
    backend = FakeBackend()
    manager = make_manager(workspace, backend)
    session = manager.create()

    async def scenario():
        offset = session.end_offset()
        waiter = asyncio.create_task(session.wait_output(offset, timeout=5))
        await asyncio.sleep(0.05)
        assert not waiter.done()
        backend.spawned[0].feed(b"ping")
        await asyncio.wait_for(waiter, 2)
        return session.read_output(offset).data

    assert asyncio.run(scenario()) == b"ping"
    manager.close_all()


def test_waiting_for_output_gives_up_at_the_timeout_and_returns_at_once_if_there_is_data(workspace):
    backend = FakeBackend()
    manager = make_manager(workspace, backend)
    session = manager.create()

    async def scenario():
        started = time.monotonic()
        await session.wait_output(session.end_offset(), timeout=0.1)
        waited = time.monotonic() - started
        backend.spawned[0].feed(b"ya hay")
        await asyncio.sleep(0.2)
        started = time.monotonic()
        await session.wait_output(0, timeout=5)      # ya hay datos pasado el offset 0: no espera
        return waited, time.monotonic() - started

    waited, immediate = asyncio.run(scenario())
    assert 0.08 <= waited < 1.0 and immediate < 0.5
    manager.close_all()


def test_typed_input_reaches_the_shell_and_resizing_is_clamped(workspace):
    backend = FakeBackend()
    manager = make_manager(workspace, backend)
    session = manager.create()
    session.write("ls ñ\r".encode())
    session.resize(2, 2)
    assert backend.spawned[0].written == ["ls ñ\r".encode()]
    assert backend.spawned[0].size == (10, 3)
    info = session.info()
    assert (info.cols, info.rows) == (10, 3)
    manager.close_all()


def test_an_input_frame_larger_than_the_limit_is_rejected_without_reaching_the_shell(workspace):
    backend = FakeBackend()
    manager = make_manager(workspace, backend)
    session = manager.create()
    session.write(b"x" * MAX_INPUT_FRAME)                  # justo en el límite: pasa
    with pytest.raises(ValueError, match="demasiado grande"):
        session.write(b"x" * (MAX_INPUT_FRAME + 1))
    assert [len(chunk) for chunk in backend.spawned[0].written] == [MAX_INPUT_FRAME]
    manager.close_all()


def test_resizing_a_terminal_that_already_ended_is_ignored(workspace):
    backend = FakeBackend()
    manager = make_manager(workspace, backend)
    session = manager.create(cols=80, rows=24)
    backend.spawned[0].finish(0)
    assert wait_until(lambda: session.status == "exited")
    session.resize(120, 40)
    assert backend.spawned[0].size == (80, 24) and (session.info().cols, session.info().rows) == (80, 24)
    manager.close(session.id)


def test_only_one_client_writes_at_a_time_and_the_latest_takes_the_turn(workspace):
    manager = make_manager(workspace)
    session = manager.create()
    first = session.claim_writer()
    assert session.is_writer(first)
    second = session.claim_writer()
    assert session.is_writer(second) and not session.is_writer(first)

    session.release_writer(first)                  # el que ya no escribía no puede quitarle el turno al actual
    assert session.is_writer(second)
    session.release_writer(second)
    assert not session.is_writer(second)
    manager.close_all()


def test_claiming_or_releasing_the_keyboard_wakes_the_clients_that_are_waiting(workspace):
    manager = make_manager(workspace)
    session = manager.create()

    async def scenario():
        waiter = asyncio.create_task(session.wait_output(session.end_offset(), timeout=5))
        await asyncio.sleep(0.05)
        assert not waiter.done()
        token = session.claim_writer()
        await asyncio.wait_for(waiter, 2)                  # despierta sin que la shell escriba nada

        waiter = asyncio.create_task(session.wait_output(session.end_offset(), timeout=5))
        await asyncio.sleep(0.05)
        assert not waiter.done()
        session.release_writer(token)
        await asyncio.wait_for(waiter, 2)

    asyncio.run(scenario())
    manager.close_all()


# ---------------------------------------------------------------- fin, cierre y auditoría


def test_a_shell_that_exits_on_its_own_is_recorded_with_its_exit_code(workspace):
    backend = FakeBackend()
    manager = make_manager(workspace, backend)
    session = manager.create()
    backend.spawned[0].feed(b"adios\r\n")
    backend.spawned[0].finish(3)

    assert wait_until(lambda: session.status == "exited")
    info = session.info()
    assert info.exit_code == 3 and info.exited_at is not None
    # el cliente recibe TODA la salida y solo entonces el aviso de fin
    chunk = session.read_output(0)
    assert chunk.data == b"adios\r\n" and chunk.exited is True and chunk.exit_code == 3
    with pytest.raises(EOFError):
        session.write(b"x")
    closed = [e for e in manager.audit.read_recent() if e["event"] == "terminal.closed"]
    assert len(closed) == 1 and closed[0]["reason"] == "exited" and closed[0]["exit_code"] == 3
    manager.close(session.id)


def test_closing_kills_the_whole_tree_releases_the_pty_and_forgets_the_terminal(workspace):
    backend = FakeBackend()
    manager = make_manager(workspace, backend)
    session = manager.create()
    info = manager.close(session.id)

    assert backend.spawned[0].terminated and backend.spawned[0].closed
    assert info.status == "exited"
    with pytest.raises(TerminalNotFoundError):
        manager.get_session(session.id)
    with pytest.raises(TerminalNotFoundError):
        manager.close(session.id)                  # cerrar dos veces avisa en lugar de fallar de otra forma
    closed = [e for e in manager.audit.read_recent() if e["event"] == "terminal.closed"]
    assert len(closed) == 1 and closed[0]["reason"] == "closed_by_user"


def test_closing_is_idempotent_at_session_level(workspace):
    manager = make_manager(workspace)
    session = manager.create()
    session.shutdown("a")
    session.shutdown("b")
    closed = [e for e in manager.audit.read_recent() if e["event"] == "terminal.closed"]
    assert len(closed) == 1 and closed[0]["reason"] == "a"


def test_close_all_terminates_every_terminal_with_the_given_reason(workspace):
    backend = FakeBackend()
    manager = make_manager(workspace, backend)
    for _ in range(3):
        manager.create()
    assert manager.close_all("server_shutdown") == 3
    assert all(p.terminated and p.closed for p in backend.spawned)
    assert manager.list_terminals() == []
    reasons = {e["reason"] for e in manager.audit.read_recent() if e["event"] == "terminal.closed"}
    assert reasons == {"server_shutdown"}


def test_the_exit_handler_closes_every_terminal_even_while_the_interpreter_is_shutting_down(workspace, monkeypatch):
    # Al salir del intérprete, `threading._shutdown()` marca así a `concurrent.futures` ANTES de los manejadores `atexit`:
    # un `ThreadPoolExecutor` ya no acepta trabajo y las shells se quedaban vivas
    monkeypatch.setattr(concurrent.futures.thread, "_shutdown", True)
    backend = FakeBackend()
    manager = make_manager(workspace, backend)
    manager.create()
    manager.create()
    manager_module._close_all_managers()
    assert len(backend.spawned) == 2 and all(p.terminated and p.closed for p in backend.spawned)
    assert manager.list_terminals() == []
    reasons = {e["reason"] for e in manager.audit.read_recent() if e["event"] == "terminal.closed"}
    assert reasons == {"process_exit"}


def test_close_all_closes_them_one_by_one_if_no_new_thread_can_be_started(workspace, monkeypatch):
    backend = FakeBackend()
    manager = make_manager(workspace, backend)
    manager.create()
    manager.create()
    original_start = threading.Thread.start

    def start(thread):
        if thread.name.startswith("praxeon-terminal-close-"):
            raise RuntimeError("can't create new thread at interpreter shutdown")
        return original_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    assert manager.close_all("process_exit") == 2
    assert all(p.terminated and p.closed for p in backend.spawned)


def test_the_opening_is_audited_before_the_closing_even_if_the_shell_ends_at_once(workspace):
    class InstantExitBackend(FakeBackend):
        def spawn(self, argv, **kwargs):
            pty = super().spawn(argv, **kwargs)
            pty.finish(1)                                  # p. ej. WSL sin distribuciones instaladas
            return pty

    manager = make_manager(workspace, InstantExitBackend())
    session = manager.create()
    assert wait_until(lambda: session.status == "exited")
    events = [e["event"] for e in reversed(manager.audit.read_recent())]
    assert events == ["terminal.opened", "terminal.closed"]
    manager.close(session.id)


def test_a_backend_that_fails_when_asked_if_the_shell_ended_does_not_leave_the_terminal_hanging(workspace):
    class NativeError(Exception):
        """Como `winpty.WinptyError`: no deriva de OSError."""

    class BrokenPollPty(FakePty):
        def poll(self):
            raise NativeError("el pseudoterminal ya no existe")

    class BrokenPollBackend(FakeBackend):
        def spawn(self, argv, **kwargs):
            pty = BrokenPollPty()
            self.spawned.append(pty)
            return pty

    backend = BrokenPollBackend()
    manager = make_manager(workspace, backend)
    session = manager.create()
    backend.spawned[0].finish(0)
    assert wait_until(lambda: session.status == "exited")
    assert session.info().exit_code == -1                  # terminó, de código desconocido
    closed = [e for e in manager.audit.read_recent() if e["event"] == "terminal.closed"]
    assert len(closed) == 1 and closed[0]["exit_code"] == -1
    manager.close(session.id)


def test_if_the_reader_thread_cannot_start_the_shell_is_killed_and_the_error_is_clear(workspace, monkeypatch):
    def no_thread(_session):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(TerminalSession, "start", no_thread)
    backend = FakeBackend()
    manager = make_manager(workspace, backend)
    with pytest.raises(TerminalShellError, match="hilos"):
        manager.create()
    assert backend.spawned[0].terminated and backend.spawned[0].closed
    assert manager.list_terminals() == []
    events = [(e["event"], e.get("reason")) for e in reversed(manager.audit.read_recent())]
    assert events == [("terminal.opened", None), ("terminal.closed", "start_failed")]


def test_terminals_that_ended_long_ago_are_forgotten(workspace, monkeypatch):
    backend = FakeBackend()
    manager = make_manager(workspace, backend)
    session = manager.create()
    backend.spawned[0].finish(0)
    assert wait_until(lambda: session.status == "exited")
    assert [i.id for i in manager.list_terminals()] == [session.id]     # recién terminada: aún consultable

    monkeypatch.setattr(manager_module, "EXITED_RETENTION_SECONDS", -1.0)
    assert manager.list_terminals() == []


def test_listing_can_be_filtered_by_workspace(workspace, tmp_path_factory):
    other = str(tmp_path_factory.mktemp("otro-ws"))
    manager = make_manager(workspace, workspace_resolver=lambda ws: ws or workspace)
    mine = manager.create(workspace=workspace)
    theirs = manager.create(workspace=other)
    assert [i.id for i in manager.list_terminals(workspace)] == [mine.id]
    assert [i.id for i in manager.list_terminals(other)] == [theirs.id]
    assert {i.id for i in manager.list_terminals()} == {mine.id, theirs.id}
    manager.close_all()


def test_the_audit_records_metadata_only_never_what_was_typed_or_shown(workspace, tmp_path):
    log_path = tmp_path / "audit" / "terminal_audit.jsonl"
    backend = FakeBackend()
    manager = make_manager(workspace, backend, audit=TerminalAuditLog(str(log_path)))
    session = manager.create(cwd="src", shell="sh")
    session.write(b"export TOKEN=super-secreto\r")
    backend.spawned[0].feed(b"password: hunter2\r\n")
    assert wait_until(lambda: session.end_offset() > 0)
    manager.close(session.id)

    text = log_path.read_text(encoding="utf-8")
    assert "super-secreto" not in text and "hunter2" not in text
    entries = [json.loads(line) for line in text.splitlines()]
    assert [e["event"] for e in entries] == ["terminal.opened", "terminal.closed"]
    opened, closed = entries
    assert opened["terminal_id"] == closed["terminal_id"] == session.id
    assert opened["cwd"] == "src" and opened["shell"] == "sh" and opened["pid"] == backend.spawned[0].pid
    assert closed["exit_code"] == 137 and closed["duration_seconds"] >= 0 and closed["reason"] == "closed_by_user"
    allowed = {"ts", "event", "terminal_id", "shell", "workspace", "cwd", "pid", "exit_code", "duration_seconds", "reason"}
    assert all(set(e) <= allowed for e in entries)


def test_the_audit_log_drops_any_field_that_is_not_whitelisted(tmp_path):
    log = TerminalAuditLog(str(tmp_path / "a.jsonl"))
    entry = log.record("terminal.opened", terminal_id="t1", shell="sh", input="rm -rf /", output="secreto", data=b"x")
    assert set(entry) == {"ts", "event", "terminal_id", "shell"}
    assert "secreto" not in (tmp_path / "a.jsonl").read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform == "win32", reason="los permisos de carpeta de POSIX no aplican en Windows")
def test_an_unwritable_audit_log_does_not_break_opening_a_terminal(workspace, tmp_path):
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        manager = make_manager(workspace, audit=TerminalAuditLog(str(ro / "sub" / "audit.jsonl")))
        manager.create()
        manager.close_all()
    finally:
        ro.chmod(0o700)
