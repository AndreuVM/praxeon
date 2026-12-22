"""Backend de Windows de la terminal integrada: ConPTY a través de `pywinpty` (extra opcional `terminal`).

`pywinpty` se importa al crear el backend, no al importar el módulo: sin él (Windows sin el extra) `WindowsPtyBackend()` lanza
`PtyUnavailableError` con cómo instalarlo, y las pruebas de esta lógica pueden usar un módulo `winpty` falso en cualquier sistema.

Dos rarezas de `winpty.PtyProcess` (comprobadas con pywinpty 3.1) que este envoltorio corrige:
- Su hilo interno manda el texto `0011Ignore` por el socket cuando el ConPTY no devuelve nada (al menos una vez, al terminar). Solo
  lo descarta si llega solo; si llega pegado a la salida real (un lector algo lento) aparecería en la terminal: aquí se quita.
- `PtyProcess.isalive()` marca el proceso como cerrado en cuanto lo ve muerto, y desde entonces su `close()` ya no cierra los
  sockets internos. Por eso aquí se consulta al PTY nativo y, al cerrar, se cierran los sockets en cualquier caso.

Límite conocido: si quien lanzó PRAXEON le dejó Ctrl+C ignorado (p. ej. con `CREATE_NEW_PROCESS_GROUP`), Windows hereda esa marca a
las shells y Ctrl+C no interrumpiría los programas de la terminal. Los lanzadores de PRAXEON no lo hacen; no se toca aquí porque
cambiarla afectaría también al propio servidor.
"""

from __future__ import annotations

import codecs
import importlib
import logging
import threading
from collections.abc import Mapping, Sequence
from types import ModuleType
from typing import Any

from praxeon.runtime.child_env import kill_pid_tree
from praxeon.runtime.terminal.backend import INSTALL_HINT_WINDOWS, READ_CHUNK, PtyProcess
from praxeon.runtime.terminal.errors import PtyUnavailableError, TerminalShellError

logger = logging.getLogger("praxeon.runtime.terminal.windows")

# Marcador de «lectura vacía» que el hilo lector de pywinpty mete en su socket (ver la cabecera del módulo)
PYWINPTY_EMPTY_MARKER = "0011Ignore"


class WindowsPtyProcess:
    """Una shell conectada a un pseudoterminal ConPTY (envuelve `winpty.PtyProcess`)."""

    def __init__(self, proc: Any) -> None:
        self._proc = proc
        # La entrada llega como bytes UTF-8 y pywinpty escribe texto: un carácter partido entre dos marcos no debe romperse
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._write_lock = threading.Lock()
        self._closed = False

    @property
    def pid(self) -> int:
        return int(self._proc.pid)

    def read(self, size: int = READ_CHUNK) -> bytes:
        if self._closed:
            raise EOFError("El terminal está cerrado.")
        try:
            text: str = self._proc.read(size)
        except EOFError:
            raise
        except (OSError, ValueError) as exc:  # el socket interno de pywinpty se cerró mientras se esperaba la salida
            raise EOFError("Fin de la salida del terminal.") from exc
        # pywinpty devuelve texto, y `''` no es el final (lo es `EOFError`): es su forma de decir «aún nada»
        if not text:
            return b""
        if PYWINPTY_EMPTY_MARKER in text:
            text = text.replace(PYWINPTY_EMPTY_MARKER, "")
        return text.encode("utf-8")

    def write(self, data: bytes) -> None:
        text = self._decoder.decode(data)
        if not text:
            return
        with self._write_lock:
            if self._closed:
                raise EOFError("El terminal está cerrado.")
            self._proc.write(text)

    def resize(self, cols: int, rows: int) -> None:
        if self._closed:
            return
        try:
            self._proc.setwinsize(rows, cols)
        except Exception as exc:  # noqa: BLE001 - WinptyError y compañía: quien llama solo necesita saber que falló
            raise OSError(f"No se pudo cambiar el tamaño del terminal: {exc}") from exc

    def poll(self) -> int | None:
        # Al PTY nativo, no a `PtyProcess.isalive()`: este además se marca como cerrado y su `close()` dejaría los sockets abiertos
        native = getattr(self._proc, "pty", None)
        if native is not None and hasattr(native, "isalive"):
            if native.isalive():
                return None
            status = native.get_exitstatus()
        else:
            if self._proc.isalive():
                return None
            status = self._proc.exitstatus
        return int(status) if status is not None else -1  # -1: terminó, pero Windows no dio su código

    def terminate(self) -> None:
        # `PtyProcess.terminate()` de pywinpty solo mata a la shell: sus procesos hijos (un `npm run dev`…) seguirían vivos
        kill_pid_tree(self.pid)
        try:
            self._proc.pty.cancel_io()  # despierta a la lectura que espera salida
        except Exception:  # noqa: BLE001 - mejor esfuerzo: la API de winpty puede no ofrecerlo o fallar con el proceso ya cerrado
            logger.debug("No se pudo cancelar la E/S del ConPTY", exc_info=True)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._proc.close(force=True)
        except Exception:  # noqa: BLE001 - winpty lanza errores propios (WinptyError, OSError) si ya estaba cerrado
            logger.debug("Error cerrando el ConPTY", exc_info=True)
        # Si algo llegó a llamar a `PtyProcess.isalive()` con la shell ya muerta, el `close()` de pywinpty no ha hecho nada: los
        # sockets por los que llega la salida se cierran aquí (cerrar dos veces un socket no hace nada)
        for name in ("fileobj", "_server"):
            sock = getattr(self._proc, name, None)
            if sock is not None and hasattr(sock, "close"):
                try:
                    sock.close()
                except OSError:
                    logger.debug("Error cerrando un socket interno del ConPTY", exc_info=True)


class WindowsPtyBackend:
    """Crea shells en pseudoterminales ConPTY."""

    name = "conpty"

    def __init__(self, winpty_module: ModuleType | None = None) -> None:
        if winpty_module is None:
            try:
                winpty_module = importlib.import_module("winpty")
            except ImportError as exc:
                raise PtyUnavailableError(INSTALL_HINT_WINDOWS) from exc
        self._winpty = winpty_module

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
            proc = self._winpty.PtyProcess.spawn(list(argv), cwd=cwd, env=dict(env), dimensions=(rows, cols))
        except FileNotFoundError as exc:
            raise TerminalShellError(f"No se encontró la shell: {exc}") from exc
        except Exception as exc:  # noqa: BLE001 - pywinpty lanza sus propios errores (WinptyError, OSError, RuntimeError) al crear el ConPTY
            raise TerminalShellError(f"No se pudo iniciar la terminal: {exc}") from exc
        return WindowsPtyProcess(proc)
