"""Pruebas de humo REALES de la terminal integrada (R-093, RQ-013): procesos de verdad en un pseudoterminal de verdad.

Corren en las dos plataformas de la matriz de CI: Linux (módulo `pty`) y Windows (ConPTY con `pywinpty`, extra `terminal`).
Si el equipo no tiene pseudoterminal (p. ej. Windows sin el extra) se saltan con el motivo. Cubren lo que un backend falso no
puede: eco y UTF-8, redimensionado, Ctrl+C, código de salida y que cerrar la terminal no deja procesos huérfanos.
"""

import os
import re
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from praxeon.runtime.terminal import (
    PtyUnavailableError,
    TerminalAuditLog,
    TerminalManager,
    create_default_backend,
    discover_shells,
)

WINDOWS = sys.platform == "win32"
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]|\x1b[=>]")


def plain(text: str) -> str:
    """El texto que ve el usuario: sin secuencias de escape ni retornos de carro."""
    return ANSI.sub("", text).replace("\r", "")


class Collector:
    """Lee la salida de un proceso en un hilo, como hace el gestor, para que el test pueda esperar a que aparezca algo."""

    def __init__(self, proc):
        self.proc = proc
        self._data = bytearray()
        self._lock = threading.Lock()
        self.eof = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while True:
            try:
                chunk = self.proc.read(65536)
            except (EOFError, OSError):
                break
            if chunk:
                with self._lock:
                    self._data += chunk
        self.eof.set()

    def text(self) -> str:
        with self._lock:
            return plain(bytes(self._data).decode("utf-8", "replace"))

    def wait_for(self, needle: str, timeout: float = 20.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if needle in self.text():
                return True
            time.sleep(0.02)
        return needle in self.text()

    def join(self, timeout: float = 5.0) -> None:
        self._thread.join(timeout)


def pid_alive(pid: int) -> bool:
    if WINDOWS:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            return handle.read().decode("utf-8", "replace").rsplit(")", 1)[-1].split()[0] != "Z"  # un zombi ya no corre
    except FileNotFoundError:
        return False
    except OSError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.fixture(scope="module")
def backend():
    try:
        return create_default_backend()
    except PtyUnavailableError as exc:
        pytest.skip(f"Este equipo no tiene pseudoterminal real: {exc}")


@pytest.fixture
def start_python(backend, tmp_path):
    """Lanza un programa Python (determinista, sin depender de una shell) conectado a un pseudoterminal."""
    started = []

    def start(source, cols=80, rows=24):
        script = tmp_path / f"hijo_{len(started)}.py"
        script.write_text(textwrap.dedent(source), encoding="utf-8")
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
        proc = backend.spawn([sys.executable, "-X", "utf8", str(script)], cwd=str(tmp_path), env=env, cols=cols, rows=rows)
        collector = Collector(proc)
        started.append((proc, collector))
        return proc, collector

    yield start
    for proc, collector in started:
        proc.terminate()
        proc.close()
        collector.join()


# ---------------------------------------------------------------- backend


def test_output_is_utf8_and_typed_input_reaches_the_program(start_python):
    proc, out = start_python("""
        import sys
        print("LISTO héllo ✓ 日本", flush=True)
        linea = sys.stdin.readline()
        print("RECIBIDO:" + linea.strip(), flush=True)
    """)
    assert out.wait_for("LISTO héllo ✓ 日本"), out.text()
    proc.write("dato-ñ-✓\r".encode())
    assert out.wait_for("RECIBIDO:dato-ñ-✓"), out.text()


def test_the_program_sees_the_terminal_size_and_each_resize(start_python):
    proc, out = start_python("""
        import os, sys
        print("TAM0", *os.get_terminal_size(), flush=True)
        sys.stdin.readline()
        print("TAM1", *os.get_terminal_size(), flush=True)
    """, cols=80, rows=24)
    assert out.wait_for("TAM0 80 24"), out.text()
    proc.resize(100, 30)
    time.sleep(0.4)                       # el cambio se propaga de forma asíncrona (SIGWINCH / ConPTY)
    proc.write(b"\r")
    assert out.wait_for("TAM1 100 30"), out.text()


@pytest.fixture
def ctrl_c_enabled():
    """En Windows, Ctrl+C "ignorado" se hereda: si pytest lo lanza un arnés o un supervisor que lo ignora (o un proceso creado
    con CREATE_NEW_PROCESS_GROUP), el programa dentro del pseudoterminal tampoco lo recibe y la prueba mediría cómo se lanzó
    pytest, no el backend. Una consola normal no lo ignora; aquí se restablece ese estado. No hace falta restaurarlo."""
    if WINDOWS:
        import ctypes

        ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
    yield


def test_ctrl_c_interrupts_the_foreground_program(start_python, ctrl_c_enabled):
    proc, out = start_python("""
        import time
        print("CORRIENDO", flush=True)
        try:
            time.sleep(120)
        except KeyboardInterrupt:
            print("INTERRUMPIDO", flush=True)
    """)
    assert out.wait_for("CORRIENDO"), out.text()
    proc.write(b"\x03")
    assert out.wait_for("INTERRUMPIDO"), out.text()


def test_the_exit_code_is_reported_when_the_program_ends_by_itself(start_python):
    proc, out = start_python("""
        print("ADIOS", flush=True)
        raise SystemExit(5)
    """)
    assert out.wait_for("ADIOS"), out.text()
    assert out.eof.wait(15), "la salida debe terminar cuando termina el proceso"
    deadline = time.monotonic() + 10
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert proc.poll() == 5


def test_terminate_kills_the_grandchildren_too(start_python, tmp_path):
    pidfile = tmp_path / "nieto.pid"
    proc, out = start_python(f"""
        import subprocess, sys, time
        nieto = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
        open(r"{pidfile}", "w").write(str(nieto.pid))
        print("NIETO-LISTO", flush=True)
        time.sleep(300)
    """)
    assert out.wait_for("NIETO-LISTO"), out.text()
    grandchild = int(pidfile.read_text())
    assert pid_alive(grandchild)

    started = time.monotonic()
    proc.terminate()
    assert time.monotonic() - started < 10
    deadline = time.monotonic() + 10
    while pid_alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not pid_alive(grandchild), "el nieto sobrevivió al cierre de la terminal"
    deadline = time.monotonic() + 10
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert proc.poll() is not None
    assert out.eof.wait(10), "tras terminar, la lectura debe acabar para no dejar hilos colgados"


def test_a_missing_folder_or_program_is_a_clear_error_not_a_crash(backend, tmp_path):
    from praxeon.runtime.terminal import TerminalShellError

    with pytest.raises(TerminalShellError):
        backend.spawn([str(tmp_path / "no-existe-xyz")], cwd=str(tmp_path), env=dict(os.environ), cols=80, rows=24)


# ---------------------------------------------------------------- gestor con una shell real


def _real_shell() -> str:
    """La shell más predecible de cada sistema para probar comandos: CMD en Windows; sh/bash/zsh en POSIX (nunca fish)."""
    ids = [shell.id for shell in discover_shells()]
    for candidate in (("cmd",) if WINDOWS else ("sh", "bash", "zsh", "system")):
        if candidate in ids:
            return candidate
    pytest.skip("No se detectó ninguna shell compatible con la prueba.")


@pytest.fixture
def manager(backend, tmp_path):
    (tmp_path / "carpeta").mkdir()
    mgr = TerminalManager(
        workspace_resolver=lambda _ws: str(tmp_path), audit=TerminalAuditLog(str(tmp_path / "audit.jsonl"))
    )
    yield mgr
    mgr.close_all()


def _drain(session, deadline_seconds: float, until=None) -> str:
    """Lo que la terminal ha mostrado hasta ahora; con `until` (un texto o una función sobre lo mostrado) para en cuanto se cumple.

    Siempre se lee desde el principio del búfer. Si `until` nunca se cumple, devuelve lo mostrado al vencer el plazo (la
    comprobación posterior del test es la que falla, con ese texto a la vista).
    """
    check = (lambda text: until in text) if isinstance(until, str) else until
    deadline = time.monotonic() + deadline_seconds
    data = bytearray()
    offset: int | None = None
    while time.monotonic() < deadline:
        chunk = session.read_output(offset)
        if chunk.data:
            data += chunk.data
            offset = chunk.next_offset
            if check and check(plain(bytes(data).decode("utf-8", "replace"))):
                break
        else:
            offset = chunk.next_offset
            time.sleep(0.03)
    return plain(bytes(data).decode("utf-8", "replace"))


def _wait_prompt(session, seconds: float = 20.0) -> str:
    """Espera a que la shell muestre su prompt: CMD termina en «>», sh/bash en «$» (o «#» si es root) y zsh en «%»."""
    return _drain(session, seconds, until=lambda text: text.rstrip().endswith((">", "$", "#", "%")))


def _has_line(text: str, wanted: str) -> bool:
    """True si alguna línea del texto es exactamente `wanted` (rutas sin distinguir mayúsculas en Windows)."""
    wanted = os.path.normcase(wanted)
    return any(os.path.normcase(line.strip()) == wanted for line in text.splitlines())


def test_a_real_shell_runs_a_command_in_the_chosen_folder_and_exits_with_its_code(manager, tmp_path):
    session = manager.create(shell=_real_shell(), cwd="carpeta", cols=100, rows=30)
    sum_command = "set /a 6*7\r\n" if WINDOWS else "echo $((6*7))\n"
    _wait_prompt(session)
    session.write(sum_command.encode())
    # En una línea propia: «42» suelto también aparece en rutas como `pytest-1442` y no probaría que la shell calculó nada
    shown = _drain(session, 20, until=lambda text: _has_line(text, "42"))
    assert _has_line(shown, "42"), f"la shell no ejecutó el comando: {shown[-300:]!r}"

    # Carpeta actual: la elegida dentro del workspace. Se compara la línea entera: el prompt de CMD ya muestra la ruta
    expected = os.path.realpath(tmp_path / "carpeta")
    session.write(b"cd\r\n" if WINDOWS else b"pwd\n")
    shown = _drain(session, 20, until=lambda text: _has_line(text, expected))
    assert _has_line(shown, expected), f"la shell no arrancó en la carpeta elegida ({expected}): {shown[-400:]!r}"

    session.write(b"exit 3\r\n" if WINDOWS else b"exit 3\n")
    deadline = time.monotonic() + 20
    while session.status != "exited" and time.monotonic() < deadline:
        time.sleep(0.05)
    info = session.info()
    assert info.status == "exited" and info.exit_code == 3
    closed = [e for e in manager.audit.read_recent() if e["event"] == "terminal.closed"]
    assert closed and closed[0]["reason"] == "exited" and closed[0]["exit_code"] == 3 and closed[0]["cwd"] == "carpeta"


def test_the_real_shell_has_no_praxeon_secrets_but_keeps_the_users_environment(manager, monkeypatch):
    monkeypatch.setenv("PRAXEON_API_KEY", "token-de-este-arranque-no-debe-llegar")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-no-debe-llegar")
    monkeypatch.setenv("VARIABLE_DEL_USUARIO_PRAXEON_TEST", "se-conserva")
    session = manager.create(shell=_real_shell())
    _wait_prompt(session)
    # Se espera a un marcador que solo aparece YA EXPANDIDO (lo tecleado lleva `%OS%` o `$((6*7))`) y detrás de todo el listado.
    # No vale esperar a un texto del propio entorno (p. ej. `TERM_PROGRAM=praxeon`): el valor de cualquier variable del equipo
    # puede contenerlo (un lanzador que guarde su encargo en el entorno, por ejemplo) y la lectura acabaría a medias
    if WINDOWS:
        session.write(b"set & echo FIN-%OS%\r\n")
        marker = "FIN-Windows_NT"
    else:
        session.write(b"env; echo FIN-$((6*7))\n")
        marker = "FIN-42"
    shown = _drain(session, 20, until=marker)
    assert marker in shown, shown[-500:]

    # Nombre -> valor de lo que listó la shell: se comprueba por NOMBRE de variable, no por texto suelto
    listed = dict(re.findall(r"^([^=\s]+)=(.*)$", shown, re.MULTILINE))
    assert listed.get("TERM_PROGRAM") == "praxeon"
    assert listed.get("TERM") == "xterm-256color"
    assert listed.get("COLORTERM") == "truecolor"
    assert listed.get("VARIABLE_DEL_USUARIO_PRAXEON_TEST") == "se-conserva"
    assert "PRAXEON_API_KEY" not in listed and "token-de-este-arranque" not in shown
    assert "OPENAI_API_KEY" not in listed and "sk-no-debe-llegar" not in shown


def test_a_real_shell_shows_utf8_text(manager):
    session = manager.create(shell=_real_shell())
    _wait_prompt(session)
    session.write("echo hola ñ ✓ 日本\r\n".encode() if WINDOWS else "echo hola ñ ✓ 日本\n".encode())
    # una vez por el eco de lo tecleado y otra por la salida del propio comando
    shown = _drain(session, 20, until=lambda text: text.count("hola ñ ✓ 日本") >= 2)
    assert shown.count("hola ñ ✓ 日本") >= 2, shown


def _wait_dead(pid: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    return not pid_alive(pid)


def test_a_process_that_exits_without_closing_its_terminals_leaves_no_shell_or_child_behind(backend, tmp_path):
    """Si el servidor sale sin cerrarlas (p. ej. se cierra la ventana de escritorio), `atexit` mata cada shell con su árbol."""
    shell = _real_shell()
    pidfile = tmp_path / "nieto.pid"
    grandchild = tmp_path / "nieto.py"
    grandchild.write_text(f"import os, time\nopen({str(pidfile)!r}, 'w').write(str(os.getpid()))\ntime.sleep(300)\n")
    if WINDOWS:
        launch = f'start "" /b "{sys.executable}" "{grandchild}"\r\n'
    else:
        launch = f"nohup '{sys.executable}' '{grandchild}' >/dev/null 2>&1 &\n"  # nohup: que no lo salve ni lo mate un SIGHUP
    server = tmp_path / "servidor.py"
    server.write_text(textwrap.dedent(f"""
        import os, sys, time
        from praxeon.runtime.terminal import TerminalManager

        manager = TerminalManager(workspace_resolver=lambda _ws: {str(tmp_path)!r})
        session = manager.create(shell={shell!r})
        time.sleep(1.5)                                   # que la shell muestre su prompt
        session.write({launch.encode()!r})
        deadline = time.monotonic() + 30
        while not os.path.exists({str(pidfile)!r}) and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.3)
        print("SHELL", session.info().pid, flush=True)
        # sale SIN cerrar la terminal
    """), encoding="utf-8")
    repo = str(Path(__file__).resolve().parents[2])
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [repo, os.environ.get("PYTHONPATH")]))}
    result = subprocess.run(
        [sys.executable, str(server)], cwd=repo, env=env, capture_output=True, text=True, timeout=90, check=False
    )
    assert result.returncode == 0, result.stderr
    match = re.search(r"SHELL (\d+)", result.stdout)
    assert match and pidfile.exists(), (result.stdout, result.stderr)
    shell_pid, grandchild_pid = int(match.group(1)), int(pidfile.read_text())

    assert _wait_dead(shell_pid), "la shell sobrevivió a la salida del proceso"
    assert _wait_dead(grandchild_pid), "el proceso lanzado desde la shell sobrevivió a la salida del servidor"


@pytest.mark.skipif(WINDOWS, reason="el control de trabajos y los grupos de procesos de POSIX no existen en Windows")
def test_closing_a_posix_shell_also_kills_its_background_jobs(manager):
    # bash puede aparecer como "bash" o, si es la shell del usuario ($SHELL), como "system" (se deduplican por ruta real)
    bash = next((shell for shell in discover_shells() if os.path.basename(shell.path) == "bash"), None)
    if bash is None:
        pytest.skip("la prueba usa bash para el control de trabajos")
    session = manager.create(shell=bash.id)
    _wait_prompt(session)
    session.write(b"sleep 300 & echo BG$!\n")
    # El eco de lo tecleado lleva `BG$!`; solo la salida del comando lleva el número, y se espera a su salto de línea final
    shown = _drain(session, 20, until=lambda text: re.search(r"BG\d+\n", text) is not None)
    match = re.search(r"BG(\d+)\n", shown)
    assert match, f"no se obtuvo el pid del trabajo en segundo plano: {shown[-300:]!r}"
    background = int(match.group(1))
    assert pid_alive(background)

    manager.close(session.id)
    deadline = time.monotonic() + 10
    while pid_alive(background) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not pid_alive(background), "el trabajo en segundo plano sobrevivió al cierre de la terminal"
