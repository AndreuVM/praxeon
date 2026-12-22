"""Envoltorio de ConPTY (`WindowsPtyBackend`) con un módulo `winpty` falso (R-093, RQ-013).

Comprueba en cualquier sistema operativo la lógica propia: texto UTF-8 hacia y desde pywinpty, el final de la salida, los
errores al arrancar, que cerrar mata todo el árbol de procesos (`taskkill /T`) y no solo la shell, y las dos rarezas de pywinpty
que el envoltorio corrige (el marcador `0011Ignore` pegado a la salida y los sockets que su `close()` deja abiertos).
"""

import types

import pytest

from praxeon.runtime.terminal import PtyUnavailableError, TerminalShellError
from praxeon.runtime.terminal import windows_backend
from praxeon.runtime.terminal.windows_backend import PYWINPTY_EMPTY_MARKER, WindowsPtyBackend, WindowsPtyProcess


class FakeSocket:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class FakeWinptyProcess:
    """Imita lo que usamos de `winpty.PtyProcess`: `read` devuelve texto; `''` no es el final y `EOFError` sí.

    Como el real, `isalive()` de alto nivel se da por cerrado al ver el proceso muerto y entonces `close()` ya no hace nada;
    el PTY nativo (`pty`) responde sin efectos secundarios.
    """

    def __init__(self, reads=()):
        self.pid = 4321
        self._reads = list(reads)
        self.written: list[str] = []
        self.size = None
        self.alive = True
        self.exitstatus = None
        self.closed = False
        self.close_calls: list[bool] = []
        self.cancelled = 0
        self.fileobj = FakeSocket()
        self._server = FakeSocket()
        self.pty = types.SimpleNamespace(
            cancel_io=self._cancel, isalive=lambda: self.alive, get_exitstatus=lambda: self.exitstatus
        )

    def _cancel(self):
        self.cancelled += 1

    def read(self, size=1024):
        item = self._reads.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def write(self, text):
        self.written.append(text)

    def setwinsize(self, rows, cols):
        self.size = (rows, cols)

    def isalive(self):
        self.closed = not self.alive
        return self.alive

    def close(self, force=False):
        self.close_calls.append(force)
        if not self.closed:
            self.fileobj.close()
            self._server.close()
            self.closed = True


def fake_module(proc=None, error=None):
    spawn_calls = []

    def spawn(argv, cwd=None, env=None, dimensions=(24, 80), backend=None):
        spawn_calls.append({"argv": argv, "cwd": cwd, "env": env, "dimensions": dimensions})
        if error is not None:
            raise error
        return proc

    module = types.ModuleType("winpty")
    module.PtyProcess = types.SimpleNamespace(spawn=spawn)
    module.calls = spawn_calls
    return module


def test_without_pywinpty_the_backend_explains_how_to_install_it(monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "winpty", None)  # `import winpty` falla con ImportError
    with pytest.raises(PtyUnavailableError, match=r"praxeon\[terminal\]"):
        WindowsPtyBackend()


def test_spawn_passes_the_command_folder_environment_and_size_as_rows_by_columns():
    proc = FakeWinptyProcess()
    module = fake_module(proc)
    process = WindowsPtyBackend(module).spawn(["cmd.exe", "/K"], cwd="C:\\ws", env={"A": "1"}, cols=120, rows=40)
    call = module.calls[0]
    assert call == {"argv": ["cmd.exe", "/K"], "cwd": "C:\\ws", "env": {"A": "1"}, "dimensions": (40, 120)}
    assert process.pid == 4321


def test_spawn_failures_become_clear_shell_errors():
    with pytest.raises(TerminalShellError, match="No se encontró"):
        WindowsPtyBackend(fake_module(error=FileNotFoundError("pwsh.exe"))).spawn(["pwsh.exe"], cwd="C:\\", env={}, cols=80, rows=24)
    with pytest.raises(TerminalShellError, match="No se pudo iniciar"):
        WindowsPtyBackend(fake_module(error=RuntimeError("ConPTY no disponible"))).spawn(["cmd.exe"], cwd="C:\\", env={}, cols=80, rows=24)


def test_output_is_delivered_as_utf8_bytes_and_empty_text_is_not_the_end():
    proc = FakeWinptyProcess(reads=["hola ñ ✓ 日本\r\n", "", "otra"])
    process = WindowsPtyProcess(proc)
    assert process.read() == "hola ñ ✓ 日本\r\n".encode()
    assert process.read() == b""               # pywinpty usa '' para «aún nada»
    assert process.read() == b"otra"


def test_the_pywinpty_empty_marker_never_reaches_the_terminal_even_when_glued_to_real_output():
    # Con un lector algo lento, el socket interno de pywinpty entrega la última salida y su marcador en la misma lectura
    proc = FakeWinptyProcess(reads=[
        "adios\r\n" + PYWINPTY_EMPTY_MARKER,
        PYWINPTY_EMPTY_MARKER + "C:\\ws>" + PYWINPTY_EMPTY_MARKER,
        PYWINPTY_EMPTY_MARKER,
    ])
    process = WindowsPtyProcess(proc)
    assert process.read() == b"adios\r\n"
    assert process.read() == b"C:\\ws>"
    assert process.read() == b""               # solo el marcador: «aún nada», no el final


@pytest.mark.parametrize("error", [EOFError("Pty is closed"), OSError("socket cerrado"), ValueError("fd")])
def test_the_end_of_the_output_is_always_an_eoferror(error):
    process = WindowsPtyProcess(FakeWinptyProcess(reads=[error]))
    with pytest.raises(EOFError):
        process.read()


def test_input_is_decoded_as_utf8_even_when_a_character_arrives_split_in_two_frames():
    proc = FakeWinptyProcess()
    process = WindowsPtyProcess(proc)
    snowman = "☃".encode()                      # 3 bytes
    process.write(b"echo ")
    process.write(snowman[:2])
    process.write(snowman[2:] + b"\r")
    assert "".join(proc.written) == "echo ☃\r"
    process.write(b"")                          # un marco vacío no escribe nada
    assert "".join(proc.written) == "echo ☃\r"


def test_resize_swaps_to_rows_by_columns_and_poll_reports_the_exit_status():
    proc = FakeWinptyProcess()
    process = WindowsPtyProcess(proc)
    process.resize(cols=100, rows=30)
    assert proc.size == (30, 100)

    assert process.poll() is None
    proc.alive, proc.exitstatus = False, 7
    assert process.poll() == 7
    proc.exitstatus = None
    assert process.poll() == -1                # terminó sin que Windows diera su código: desconocido, no «éxito»


def test_a_resize_that_the_pty_rejects_is_reported_as_an_oserror():
    proc = FakeWinptyProcess()

    def broken(rows, cols):
        raise RuntimeError("WinptyError: el ConPTY ya no existe")

    proc.setwinsize = broken
    with pytest.raises(OSError, match="tamaño"):
        WindowsPtyProcess(proc).resize(80, 24)


def test_polling_asks_the_native_pty_so_closing_still_releases_the_internal_sockets():
    proc = FakeWinptyProcess()
    process = WindowsPtyProcess(proc)
    proc.alive, proc.exitstatus = False, 0
    assert process.poll() == 0
    assert proc.closed is False                # `PtyProcess.isalive()` lo habría marcado como cerrado
    process.close()
    assert proc.fileobj.closed and proc._server.closed


def test_closing_releases_the_internal_sockets_even_if_pywinpty_already_thinks_it_is_closed():
    proc = FakeWinptyProcess()
    proc.alive = False
    proc.isalive()                             # alguien preguntó a pywinpty con la shell ya muerta: su close() no hará nada
    WindowsPtyProcess(proc).close()
    assert proc.close_calls == [True]
    assert proc.fileobj.closed and proc._server.closed


def test_terminate_kills_the_whole_process_tree_not_only_the_shell(monkeypatch):
    killed = []
    monkeypatch.setattr(windows_backend, "kill_pid_tree", killed.append)
    proc = FakeWinptyProcess()
    WindowsPtyProcess(proc).terminate()
    assert killed == [4321]                    # `taskkill /T`: los hijos de la shell (un `npm run dev`…) mueren también
    assert proc.cancelled == 1                 # y se despierta a quien esperaba salida


def test_terminate_survives_a_pty_that_cannot_cancel_io(monkeypatch):
    monkeypatch.setattr(windows_backend, "kill_pid_tree", lambda pid: None)
    proc = FakeWinptyProcess()
    proc.pty = types.SimpleNamespace(cancel_io=lambda: (_ for _ in ()).throw(OSError("ya cerrado")))
    WindowsPtyProcess(proc).terminate()        # no lanza


def test_close_is_idempotent_and_stops_all_io():
    proc = FakeWinptyProcess(reads=["x"])
    process = WindowsPtyProcess(proc)
    process.close()
    process.close()
    assert proc.close_calls == [True]
    with pytest.raises(EOFError):
        process.read()
    with pytest.raises(EOFError):
        process.write(b"x")
    process.resize(80, 24)                     # tras cerrar no toca el pseudoterminal
    assert proc.size is None
