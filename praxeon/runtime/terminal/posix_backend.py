"""Backend POSIX (Linux y macOS) de la terminal integrada: el módulo `pty` de la biblioteca estándar.

La shell arranca en una sesión propia (`setsid`) con el pseudoterminal como terminal de control: así funcionan el control de
trabajos, Ctrl+C (el controlador de línea envía SIGINT al grupo en primer plano) y el aviso de redimensionado (SIGWINCH).
"""

from __future__ import annotations

import sys

if sys.platform == "win32":  # pragma: no cover - este módulo solo se importa en Linux y macOS
    raise ImportError("El backend POSIX de la terminal solo está disponible en Linux y macOS.")

import errno
import fcntl
import functools
import logging
import os
import pty
import select
import signal
import struct
import subprocess
import termios
import threading
import time
from collections.abc import Callable, Mapping, Sequence

from praxeon.runtime.terminal.backend import READ_CHUNK, PtyProcess, install_hint
from praxeon.runtime.terminal.errors import PtyUnavailableError, TerminalShellError

logger = logging.getLogger("praxeon.runtime.terminal.posix")

# Cada cuánto despierta el lector aunque no haya salida, para notar que la terminal se cerró
_POLL_SECONDS = 0.2
# Tiempo que se da a la shell para despedirse (guardar su historial) tras SIGHUP, antes de matar todo el árbol
_HUP_GRACE_SECONDS = 0.4
# Tiempo máximo para recoger el código de salida del proceso ya terminado
_REAP_SECONDS = 2.0


def _winsize(cols: int, rows: int) -> bytes:
    return struct.pack("HHHH", rows, cols, 0, 0)


def _login_tty(slave_fd: int) -> Callable[[], None]:
    """Función para `preexec_fn`: convierte a `slave_fd` en el terminal de control y la E/S estándar de la shell.

    Se usa `os.login_tty` (código C del propio Python: crea la sesión, fija el terminal de control y duplica los descriptores)
    para ejecutar en el hijo lo mínimo entre `fork` y `exec`, ya que el servidor tiene más hilos.
    """
    login_tty = getattr(os, "login_tty", None)
    if login_tty is not None:
        return functools.partial(login_tty, slave_fd)

    def fallback() -> None:  # pragma: no cover - solo libc sin login_tty
        os.setsid()
        fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
        for target in (0, 1, 2):
            os.dup2(slave_fd, target)
        if slave_fd > 2:
            os.close(slave_fd)

    return fallback


def _prepare_tty(master_fd: int, slave_fd: int, cols: int, rows: int) -> None:
    """Tamaño inicial y modo UTF-8 del controlador de línea (para que borrar un carácter acentuado quite uno solo)."""
    fcntl.ioctl(master_fd, termios.TIOCSWINSZ, _winsize(cols, rows))
    iutf8 = getattr(termios, "IUTF8", 0)
    if iutf8:
        try:
            attrs = termios.tcgetattr(slave_fd)
            attrs[0] |= iutf8
            termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
        except termios.error:
            logger.debug("El terminal no admite IUTF8", exc_info=True)


def _read_proc_table() -> tuple[dict[int, int], dict[int, int]]:
    """(padre de cada proceso, sesión de cada proceso) leyendo `/proc`; vacíos si no existe (macOS)."""
    parent_of: dict[int, int] = {}
    session_of: dict[int, int] = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return parent_of, session_of
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as handle:
                raw = handle.read().decode("utf-8", "replace")
            # «pid (comando) estado ppid pgrp sesión …»: el comando puede llevar espacios y paréntesis, se corta por el último «)»
            fields = raw.rsplit(")", 1)[-1].split()
            parent_of[int(name)] = int(fields[1])
            session_of[int(name)] = int(fields[3])
        except (OSError, ValueError, IndexError):
            continue
    return parent_of, session_of


def _descendants(root_pid: int) -> list[int]:
    """Procesos descendientes de `root_pid` (hijos, nietos…) y, en Linux, todos los de su sesión aunque los haya adoptado init."""
    parent_of, session_of = _read_proc_table()
    if not parent_of:
        try:
            listing = subprocess.run(
                ["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=3, check=False
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return []
        for line in listing.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                parent_of[int(parts[0])] = int(parts[1])
    children: dict[int, list[int]] = {}
    for pid, ppid in parent_of.items():
        children.setdefault(ppid, []).append(pid)
    found: set[int] = set()
    pending = [root_pid]
    while pending:
        for child in children.get(pending.pop(), []):
            if child not in found:
                found.add(child)
                pending.append(child)
    found.update(pid for pid, session in session_of.items() if session == root_pid)
    found.discard(root_pid)
    found.discard(os.getpid())
    return sorted(found)


def _signal_group(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except OSError:
        pass  # el grupo ya no existe


def _signal_pid(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except OSError:
        pass  # el proceso ya no existe


class PosixPtyProcess:
    """Una shell conectada al lado maestro de un pseudoterminal POSIX."""

    def __init__(self, proc: subprocess.Popen[bytes], master_fd: int) -> None:
        self._proc = proc
        self._fd = master_fd
        self._closed = False
        # Quien lee, escribe o redimensiona retiene su cerrojo mientras usa el descriptor: `close()` espera a que lo suelten antes
        # de cerrarlo, para que otro hilo no acabe usando un descriptor que el sistema reasignó a otro archivo. El de redimensionar
        # va aparte porque una escritura puede quedarse bloqueada si el programa no lee su entrada
        self._read_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._resize_lock = threading.Lock()

    @property
    def pid(self) -> int:
        return self._proc.pid

    def read(self, size: int = READ_CHUNK) -> bytes:
        with self._read_lock:
            if self._closed:
                raise EOFError("El terminal está cerrado.")
            try:
                ready, _, _ = select.select([self._fd], [], [], _POLL_SECONDS)
            except ValueError:
                ready = [self._fd]  # descriptor por encima de FD_SETSIZE: se lee directamente (bloquea hasta que haya salida)
            except OSError as exc:
                raise EOFError("Fin de la salida del terminal.") from exc
            if not ready:
                return b""
            try:
                data = os.read(self._fd, size)
            except OSError as exc:
                if exc.errno in (errno.EIO, errno.EBADF):
                    raise EOFError("Fin de la salida del terminal.") from exc  # Linux avisa con EIO al cerrarse el otro lado
                raise
            if not data:
                raise EOFError("Fin de la salida del terminal.")  # macOS avisa con una lectura vacía
            return data

    def write(self, data: bytes) -> None:
        with self._write_lock:
            if self._closed:
                raise OSError(errno.EBADF, "El terminal está cerrado.")
            view = memoryview(data)
            while len(view):
                written = os.write(self._fd, view)
                view = view[written:]

    def resize(self, cols: int, rows: int) -> None:
        with self._resize_lock:
            if self._closed:
                return
            fcntl.ioctl(self._fd, termios.TIOCSWINSZ, _winsize(cols, rows))

    def poll(self) -> int | None:
        code = self._proc.poll()
        if code is None:
            return None
        return 128 - code if code < 0 else code  # muerto por una señal: 128 + su número, como informan las shells

    def terminate(self) -> None:
        proc = self._proc
        # Antes de avisar: tras la salida de la shell sus nietos pasan a init y ya no se encontrarían por parentesco
        descendants = _descendants(proc.pid)
        _signal_group(proc.pid, signal.SIGHUP)  # la shell es líder de su sesión y de su grupo: pgid == pid
        _signal_group(proc.pid, signal.SIGCONT)  # un proceso parado no recibe SIGHUP hasta que se reanuda
        deadline = time.monotonic() + _HUP_GRACE_SECONDS
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        _signal_group(proc.pid, signal.SIGKILL)
        for pid in descendants:
            _signal_pid(pid, signal.SIGKILL)
        try:
            proc.wait(timeout=_REAP_SECONDS)
        except subprocess.TimeoutExpired:
            logger.warning("La shell %s no terminó tras SIGKILL", proc.pid)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        got_read = self._read_lock.acquire(timeout=1.0)
        got_write = self._write_lock.acquire(timeout=1.0)
        got_resize = self._resize_lock.acquire(timeout=1.0)
        try:
            if got_read and got_write and got_resize:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
            else:
                logger.warning("No se cerró el descriptor del terminal %s: otro hilo seguía usándolo", self.pid)
        finally:
            if got_resize:
                self._resize_lock.release()
            if got_write:
                self._write_lock.release()
            if got_read:
                self._read_lock.release()


class PosixPtyBackend:
    """Crea shells en pseudoterminales POSIX."""

    name = "pty"

    def __init__(self) -> None:
        # Comprobación temprana: sin pseudoterminales no hay terminal (D3)
        try:
            master_fd, slave_fd = pty.openpty()
        except OSError as exc:
            raise PtyUnavailableError(install_hint()) from exc
        os.close(master_fd)
        os.close(slave_fd)

    def spawn(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: Mapping[str, str],
        cols: int,
        rows: int,
    ) -> PtyProcess:
        try:
            master_fd, slave_fd = pty.openpty()
        except OSError as exc:
            raise PtyUnavailableError(install_hint()) from exc
        try:
            _prepare_tty(master_fd, slave_fd, cols, rows)
            proc = subprocess.Popen(  # noqa: S603 - `argv` sale de la lista fija de shells detectadas, nunca del cliente
                list(argv),
                cwd=cwd,
                env=dict(env),
                close_fds=True,
                preexec_fn=_login_tty(slave_fd),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            os.close(master_fd)
            raise TerminalShellError(f"No se pudo iniciar la shell: {exc}") from exc
        except BaseException:
            os.close(master_fd)
            raise
        finally:
            os.close(slave_fd)  # el hijo conserva su copia; sin cerrar la nuestra no llegaría nunca el fin de la salida
        return PosixPtyProcess(proc, master_fd)
