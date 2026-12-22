"""Gestor de terminales interactivas del operador (praxeon/runtime/terminal/manager.py, plan RQ-013).

Cada terminal es una shell conectada a un pseudoterminal real que vive en el servidor hasta que se cierra su pestaña o la
aplicación: cambiar de vista, de workspace o recargar la interfaz NO la mata, y al volver el cliente se reengancha y recibe la
salida reciente. Lo escrito y lo mostrado solo existen en memoria (búfer circular de 256 KB por terminal), nunca en disco.

Diseño:
- Un hilo lector por terminal vuelca la salida en un búfer circular con offsets absolutos. Cada cliente (WebSocket) lleva su
  propio offset: si es lento y el búfer se le adelanta, salta a lo más antiguo que queda (la salida queda acotada al búfer).
- Un solo cliente escritor por terminal (el último en reclamar el turno); los demás solo miran.
- Es una herramienta del OPERADOR, no del agente (D1): nada de este módulo se registra como herramienta ni emite eventos al
  bus de las misiones.
"""

from __future__ import annotations

import asyncio
import atexit
import logging
import os
import secrets
import threading
import time
import weakref
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from praxeon import workspace_files, workspace_store
from praxeon.runtime.terminal.audit import EVENT_CLOSED, EVENT_OPENED, TerminalAuditLog
from praxeon.runtime.terminal.backend import READ_CHUNK, PtyBackend, PtyProcess, create_default_backend
from praxeon.runtime.terminal.environment import terminal_environment
from praxeon.runtime.terminal.errors import (
    PtyUnavailableError,
    TerminalDisabledError,
    TerminalLimitError,
    TerminalNotFoundError,
    TerminalPathError,
    TerminalShellError,
    TerminalWorkspaceError,
)
from praxeon.runtime.terminal.shells import ShellInfo, default_shell_id, discover_shells, resolve_shell

logger = logging.getLogger("praxeon.runtime.terminal")

DEFAULT_MAX_TERMINALS = 6                 # D7 (`PRAXEON_TERMINAL_MAX`)
MAX_TERMINALS_CEILING = 20
BUFFER_BYTES = 256 * 1024                 # D6: búfer de reenganche por terminal
MAX_INPUT_FRAME = 64 * 1024               # D7: tamaño máximo de un marco de entrada del cliente
OUTPUT_CHUNK = 64 * 1024                  # lo máximo que se entrega a un cliente de una vez
DEFAULT_COLS, DEFAULT_ROWS = 80, 24
MIN_COLS, MAX_COLS = 10, 500
MIN_ROWS, MAX_ROWS = 3, 300
EXITED_RETENTION_SECONDS = 600.0          # una terminal terminada sigue consultable (salida y código) este tiempo
EXIT_WAIT_SECONDS = 2.0                   # cuánto se espera al código de salida tras acabar la salida
CLOSE_ALL_TIMEOUT_SECONDS = 30.0          # tope para cerrar todas a la vez (cada cierre tarda unos segundos como mucho)
_FIRST_JOIN_SECONDS = 1.0
_SECOND_JOIN_SECONDS = 2.0

STATUS_RUNNING = "running"
STATUS_EXITED = "exited"


def terminal_enabled() -> bool:
    """La terminal integrada está activa salvo que `PRAXEON_TERMINAL` valga 0/false/no/off."""
    return os.environ.get("PRAXEON_TERMINAL", "1").strip().lower() not in ("0", "false", "no", "off")


def configured_max_terminals() -> int:
    """Terminales simultáneas permitidas: `PRAXEON_TERMINAL_MAX` (por defecto 6, entre 1 y 20)."""
    raw = os.environ.get("PRAXEON_TERMINAL_MAX", "").strip()
    try:
        value = int(raw) if raw else DEFAULT_MAX_TERMINALS
    except ValueError:
        value = DEFAULT_MAX_TERMINALS
    return max(1, min(MAX_TERMINALS_CEILING, value))


def clamp_size(cols: int, rows: int) -> tuple[int, int]:
    """Tamaño acotado a valores razonables (el cliente propone, el servidor decide)."""
    return max(MIN_COLS, min(MAX_COLS, int(cols))), max(MIN_ROWS, min(MAX_ROWS, int(rows)))


def default_workspace_resolver(workspace: str | None) -> str:
    """Workspace conocido (o el de por defecto). Lanza `PermissionError` si no es conocido y `ValueError` si no es una carpeta."""
    if workspace and workspace.strip():
        return workspace_store.resolve_known_workspace(workspace.strip())
    path, _source = workspace_store.resolve_default_workspace()
    return path


def _align_replay(chunk: bytes) -> bytes:
    """Recorta el comienzo de una repetición que arranca a mitad del flujo: sin caracteres UTF-8 ni línea partidos."""
    start = 0
    while start < len(chunk) and 0x80 <= chunk[start] <= 0xBF:  # continuación de un carácter cuyo inicio ya no está
        start += 1
    newline = chunk.find(b"\n", start, start + 1024)
    if newline != -1:
        start = newline + 1  # la primera línea puede traer una secuencia de escape cortada
    return chunk[start:]


class OutputBuffer:
    """Búfer circular de bytes con offsets absolutos: el offset 0 es el primer byte que produjo la terminal."""

    def __init__(self, capacity: int = BUFFER_BYTES) -> None:
        self._capacity = max(1, capacity)
        self._data = bytearray()
        self._start = 0  # offset absoluto del primer byte guardado

    @property
    def start(self) -> int:
        return self._start

    @property
    def end(self) -> int:
        return self._start + len(self._data)

    def append(self, data: bytes) -> None:
        self._data += data
        overflow = len(self._data) - self._capacity
        if overflow > 0:
            del self._data[:overflow]
            self._start += overflow

    def read_from(self, offset: int | None, limit: int = OUTPUT_CHUNK) -> tuple[bytes, int, int]:
        """`(datos, siguiente offset, bytes perdidos)`. `offset=None` pide todo lo que hay; uno ya descartado, lo más antiguo."""
        skipped = 0
        if offset is None:
            offset = self._start
        elif offset < self._start:
            skipped = self._start - offset
            offset = self._start
        begin = offset - self._start
        raw = bytes(self._data[begin:begin + max(1, limit)])
        chunk = _align_replay(raw) if (self._start > 0 and offset == self._start) else raw
        return chunk, offset + len(raw), skipped


@dataclass(frozen=True)
class TerminalInfo:
    """Instantánea pública de una terminal (lo que devuelve la API; nunca incluye salida ni entrada)."""

    id: str
    workspace: str
    cwd: str                    # carpeta inicial relativa al workspace ("" = la raíz)
    shell: str                  # ID de la shell
    shell_label: str
    pid: int
    cols: int
    rows: int
    status: str                 # "running" | "exited"
    exit_code: int | None
    created_at: float           # segundos desde la época
    exited_at: float | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class OutputChunk:
    """Un trozo de salida para un cliente: los datos, desde dónde seguir y si ya no habrá más."""

    data: bytes
    next_offset: int
    skipped: int                # bytes que el cliente se perdió porque el búfer se le adelantó
    exited: bool                # la terminal terminó Y el cliente ya recibió toda su salida
    exit_code: int | None


class TerminalSession:
    """Una shell en un pseudoterminal, con su búfer de salida y el turno de escritura."""

    def __init__(
        self,
        *,
        terminal_id: str,
        workspace: str,
        cwd: str,
        shell: ShellInfo,
        process: PtyProcess,
        cols: int,
        rows: int,
        buffer_bytes: int,
        on_finished: Callable[[TerminalSession], None],
    ) -> None:
        self.id = terminal_id
        self.workspace = workspace
        self.cwd = cwd
        self.shell = shell
        self.created_at = time.time()
        self.close_reason: str | None = None
        self.duration_seconds = 0.0
        self._process = process
        self._cols = cols
        self._rows = rows
        self._buffer = OutputBuffer(buffer_bytes)
        self._on_finished = on_finished
        self._started = time.monotonic()
        self._lock = threading.Lock()            # estado, búfer y lista de esperas
        self._finish_lock = threading.Lock()
        self._shutdown_lock = threading.Lock()
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        self._status = STATUS_RUNNING
        self._exit_code: int | None = None
        self._exited_at: float | None = None
        self._finished = False
        self._resources_closed = False
        self._writer: int | None = None
        self._writer_seq = 0
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._pump, name=f"praxeon-terminal-{terminal_id}", daemon=True)

    # ------------------------------------------------------------------ ciclo de vida

    def start(self) -> None:
        self._thread.start()

    @property
    def status(self) -> str:
        return self._status

    @property
    def exited_at(self) -> float | None:
        return self._exited_at

    def info(self) -> TerminalInfo:
        with self._lock:
            return TerminalInfo(
                id=self.id, workspace=self.workspace, cwd=self.cwd, shell=self.shell.id, shell_label=self.shell.label,
                pid=self._process.pid, cols=self._cols, rows=self._rows, status=self._status, exit_code=self._exit_code,
                created_at=self.created_at, exited_at=self._exited_at,
            )

    def shutdown(self, reason: str) -> None:
        """Termina la shell y todo su árbol de procesos y libera el pseudoterminal. Idempotente."""
        with self._shutdown_lock:
            if self.close_reason is None:
                self.close_reason = reason
            self._stopping.set()
            if not self._resources_closed:
                try:
                    self._process.terminate()
                except Exception:  # noqa: BLE001 - un fallo del backend al matar no debe impedir limpiar ni avisar a los clientes
                    logger.warning("Fallo al terminar la terminal %s", self.id, exc_info=True)
                self._join(_FIRST_JOIN_SECONDS)
                try:
                    self._process.close()  # además despierta a un lector bloqueado esperando salida
                except Exception:  # noqa: BLE001 - idem
                    logger.warning("Fallo al cerrar el pseudoterminal de %s", self.id, exc_info=True)
                self._join(_SECOND_JOIN_SECONDS)
                if self._thread.is_alive():
                    logger.warning("El hilo lector de la terminal %s no terminó", self.id)
                self._resources_closed = True
        self._finish()

    def _join(self, timeout: float) -> None:
        if self._thread.ident is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def _pump(self) -> None:
        try:
            while not self._stopping.is_set():
                try:
                    data = self._process.read(READ_CHUNK)
                except EOFError:
                    break
                except OSError:
                    logger.debug("Lectura de la terminal %s terminada por un error de E/S", self.id, exc_info=True)
                    break
                if data:
                    self._append(data)
        except Exception:  # noqa: BLE001 - un fallo inesperado del backend no debe dejar la terminal «viva» sin lector
            logger.exception("Fallo leyendo la terminal %s", self.id)
        finally:
            self._finish()

    def _poll(self) -> int | None:
        try:
            return self._process.poll()
        except Exception:  # noqa: BLE001 - cada backend falla a su manera (OSError, WinptyError…) y aquí basta con saber que acabó
            return -1  # el pseudoterminal ya no responde: se da por terminada, de código desconocido

    def _wait_exit(self, timeout: float) -> int | None:
        deadline = time.monotonic() + timeout
        while True:
            code = self._poll()
            if code is not None:
                return code
            if time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        # La salida acabó pero la shell sigue: no se deja un proceso vivo sin terminal
        try:
            self._process.terminate()
        except Exception:  # noqa: BLE001 - mejor esfuerzo
            logger.warning("No se pudo terminar la shell de %s", self.id, exc_info=True)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            code = self._poll()
            if code is not None:
                return code
            time.sleep(0.02)
        return None

    def _finish(self) -> None:
        """Registra que terminó (una sola vez), avisa a los clientes y a quien gestiona las terminales."""
        with self._finish_lock:
            if self._finished:
                return
            code = self._wait_exit(EXIT_WAIT_SECONDS)
            with self._lock:
                self._exit_code = code if code is not None else -1
                self._exited_at = time.time()
                self._status = STATUS_EXITED
            self.duration_seconds = round(time.monotonic() - self._started, 3)
            self._finished = True
        self._notify()
        try:
            self._on_finished(self)
        except Exception:  # noqa: BLE001 - la auditoría o la limpieza no deben romper el cierre de la terminal
            logger.warning("Fallo al registrar el fin de la terminal %s", self.id, exc_info=True)

    # ------------------------------------------------------------------ salida

    def _append(self, data: bytes) -> None:
        with self._lock:
            self._buffer.append(data)
        self._notify()

    def _notify(self) -> None:
        with self._lock:
            waiters = list(self._waiters)
        for loop, event in waiters:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass  # el bucle del cliente ya se cerró

    @property
    def replay_truncated(self) -> bool:
        """True si la salida más antigua ya no está en el búfer (una repetición empezará a mitad del flujo)."""
        with self._lock:
            return self._buffer.start > 0

    def end_offset(self) -> int:
        with self._lock:
            return self._buffer.end

    def read_output(self, offset: int | None, limit: int = OUTPUT_CHUNK) -> OutputChunk:
        """Salida desde `offset` (`None` = todo lo que hay en el búfer). No bloquea."""
        with self._lock:
            data, next_offset, skipped = self._buffer.read_from(offset, limit)
            exited = self._status == STATUS_EXITED and next_offset >= self._buffer.end
            return OutputChunk(data, next_offset, skipped, exited, self._exit_code if exited else None)

    async def wait_output(self, offset: int, timeout: float | None = None) -> None:
        """Espera a que haya salida pasado `offset` o a que la terminal termine (o a que venza el plazo)."""
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        entry = (loop, event)
        with self._lock:
            if self._buffer.end > offset or self._status == STATUS_EXITED:
                return
            self._waiters.append(entry)
        try:
            await asyncio.wait_for(event.wait(), timeout)
        except TimeoutError:
            pass
        finally:
            with self._lock:
                if entry in self._waiters:
                    self._waiters.remove(entry)

    # ------------------------------------------------------------------ entrada

    def claim_writer(self) -> int:
        """El cliente que llama pasa a ser el único que escribe; devuelve su turno (el anterior deja de poder escribir).

        Despierta a los clientes en espera para que anuncien el cambio sin aguardar a la próxima salida de la shell.
        """
        with self._lock:
            self._writer_seq += 1
            self._writer = self._writer_seq
            token = self._writer_seq
        self._notify()
        return token

    def is_writer(self, token: int) -> bool:
        return self._writer == token

    def release_writer(self, token: int) -> None:
        with self._lock:
            released = self._writer == token
            if released:
                self._writer = None
        if released:
            self._notify()

    def write(self, data: bytes) -> None:
        """Teclea `data` en la shell. Puede bloquear si la shell no lee: llamarlo fuera del bucle de eventos.

        Un marco de más de `MAX_INPUT_FRAME` bytes se rechaza con `ValueError` (D7): quien recibe la entrada del cliente debe
        trocear lo que sea mayor (p. ej. un pegado largo). `EOFError` si la terminal ya terminó.
        """
        if len(data) > MAX_INPUT_FRAME:
            raise ValueError(f"Entrada demasiado grande: {len(data)} bytes (máximo {MAX_INPUT_FRAME} por marco).")
        if self._status != STATUS_RUNNING:
            raise EOFError("La terminal ya terminó.")
        self._process.write(data)

    def resize(self, cols: int, rows: int) -> None:
        """Cambia el tamaño (acotado). Una terminal ya terminada lo ignora; un fallo del pseudoterminal se propaga."""
        cols, rows = clamp_size(cols, rows)
        if self._status != STATUS_RUNNING:
            return
        self._process.resize(cols, rows)
        with self._lock:
            self._cols, self._rows = cols, rows


_MANAGERS: weakref.WeakSet[TerminalManager] = weakref.WeakSet()
_ATEXIT_LOCK = threading.Lock()
_atexit_registered = False


def _close_all_managers() -> None:
    for manager in list(_MANAGERS):
        manager.close_all("process_exit")


def _register_atexit() -> None:
    """Al salir del intérprete (también la app de escritorio al cerrar su ventana) no se dejan shells vivas."""
    global _atexit_registered
    with _ATEXIT_LOCK:
        if not _atexit_registered:
            atexit.register(_close_all_managers)
            _atexit_registered = True


class TerminalManager:
    """Crea, lista y cierra las terminales del operador. Todo lo que toca el sistema es inyectable (pruebas sin procesos)."""

    def __init__(
        self,
        *,
        backend: PtyBackend | None = None,
        backend_factory: Callable[[], PtyBackend] | None = None,
        shells: Callable[[], list[ShellInfo]] | None = None,
        environment: Callable[[], dict[str, str]] | None = None,
        workspace_resolver: Callable[[str | None], str] | None = None,
        audit: TerminalAuditLog | None = None,
        max_terminals: int | None = None,
        enabled: Callable[[], bool] | None = None,
        buffer_bytes: int = BUFFER_BYTES,
    ) -> None:
        self._backend = backend
        self._backend_factory = backend_factory or create_default_backend
        self._shells = shells or discover_shells
        self._environment = environment or terminal_environment
        self._workspace_resolver = workspace_resolver or default_workspace_resolver
        self.audit = audit if audit is not None else TerminalAuditLog()
        self._max_terminals = max_terminals
        self._enabled = enabled or terminal_enabled
        self._buffer_bytes = buffer_bytes
        self._lock = threading.RLock()
        self._sessions: dict[str, TerminalSession] = {}
        _MANAGERS.add(self)

    # ------------------------------------------------------------------ estado general

    @property
    def max_terminals(self) -> int:
        return self._max_terminals if self._max_terminals is not None else configured_max_terminals()

    def is_enabled(self) -> bool:
        return bool(self._enabled())

    def _get_backend(self) -> PtyBackend:
        """El backend (creado la primera vez). Lanza `PtyUnavailableError` si el sistema no ofrece pseudoterminal."""
        with self._lock:
            if self._backend is None:
                self._backend = self._backend_factory()
            return self._backend

    def capabilities(self) -> dict[str, Any]:
        """Qué ofrece este equipo, para que la interfaz explique el estado: activa, con pseudoterminal, shells y límite.

        Con la función apagada no se sondea nada (ni el pseudoterminal ni las shells instaladas): solo se dice que está apagada.
        """
        enabled = self.is_enabled()
        shells = self._shells() if enabled else []
        backend_name: str | None = None
        hint: str | None = None
        if enabled:
            try:
                backend_name = self._get_backend().name
            except PtyUnavailableError as exc:
                hint = str(exc)
        return {
            "enabled": enabled,
            "pty_available": backend_name is not None,
            "backend": backend_name,
            "install_hint": hint,
            "max_terminals": self.max_terminals,
            "shells": [shell.public() for shell in shells],
            "default_shell": default_shell_id(shells),
            "buffer_bytes": self._buffer_bytes,
        }

    # ------------------------------------------------------------------ validaciones (D5)

    def _resolve_workspace(self, workspace: str | None) -> str:
        try:
            return self._workspace_resolver(workspace)
        except (PermissionError, ValueError) as exc:
            raise TerminalWorkspaceError(str(exc)) from exc

    @staticmethod
    def _resolve_cwd(root: str, cwd: str | None) -> tuple[str, str]:
        """Carpeta inicial real (symlinks resueltos) dentro del workspace y su ruta relativa. Rechaza `..` y rutas absolutas."""
        root_path = Path(root).resolve()
        try:
            target = workspace_files.resolve_inside(cwd or "", root=root_path)
        except workspace_files.WorkspacePathError as exc:
            raise TerminalPathError(str(exc)) from exc
        if not target.is_dir():
            raise TerminalPathError("La carpeta inicial no existe o no es una carpeta.")
        relative = target.relative_to(root_path).as_posix()
        return str(target), ("" if relative == "." else relative)

    # ------------------------------------------------------------------ crear, consultar, cerrar

    def create(
        self,
        *,
        workspace: str | None = None,
        cwd: str | None = None,
        shell: str | None = None,
        cols: int = DEFAULT_COLS,
        rows: int = DEFAULT_ROWS,
    ) -> TerminalSession:
        """Abre una terminal nueva. La carpeta inicial es el punto de partida, no un confinamiento (D5)."""
        if not self.is_enabled():
            raise TerminalDisabledError("La terminal integrada está desactivada (PRAXEON_TERMINAL=0).")
        backend = self._get_backend()
        root = self._resolve_workspace(workspace)
        cwd_abs, cwd_rel = self._resolve_cwd(root, cwd)
        shell_info = resolve_shell(shell, self._shells())
        cols, rows = clamp_size(cols, rows)
        with self._lock:
            self._reap_exited()
            running = sum(1 for session in self._sessions.values() if session.status == STATUS_RUNNING)
            if running >= self.max_terminals:
                raise TerminalLimitError(
                    f"Se alcanzó el máximo de {self.max_terminals} terminales a la vez. Cierra alguna para abrir otra."
                )
            process = backend.spawn(shell_info.argv(), cwd=cwd_abs, env=self._environment(), cols=cols, rows=rows)
            session = TerminalSession(
                terminal_id=f"term_{secrets.token_urlsafe(9)}", workspace=root, cwd=cwd_rel, shell=shell_info,
                process=process, cols=cols, rows=rows, buffer_bytes=self._buffer_bytes, on_finished=self._on_session_finished,
            )
            self._sessions[session.id] = session
        _register_atexit()
        # Antes de arrancar el lector: una shell que termina al instante no debe dejar su cierre anotado antes que su apertura
        self.audit.record(
            EVENT_OPENED, terminal_id=session.id, shell=shell_info.id, workspace=root, cwd=cwd_rel or ".", pid=process.pid
        )
        try:
            session.start()
        except RuntimeError as exc:  # sin hilo lector (p. ej. el sistema no admite más hilos) no se deja una shell viva y muda
            session.shutdown("start_failed")
            with self._lock:
                self._sessions.pop(session.id, None)
            raise TerminalShellError("No se pudo iniciar la terminal: el servidor no puede crear más hilos.") from exc
        return session

    def get_session(self, terminal_id: str) -> TerminalSession:
        with self._lock:
            session = self._sessions.get(terminal_id)
        if session is None:
            raise TerminalNotFoundError("No existe esa terminal (puede que ya se haya cerrado).")
        return session

    def list_terminals(self, workspace: str | None = None) -> list[TerminalInfo]:
        """Las terminales abiertas (y las terminadas aún consultables), de la más antigua a la más reciente."""
        wanted = _path_key(workspace) if workspace and workspace.strip() else None
        with self._lock:
            self._reap_exited()
            sessions = list(self._sessions.values())
        infos = [session.info() for session in sessions if wanted is None or _path_key(session.workspace) == wanted]
        return sorted(infos, key=lambda info: info.created_at)

    def close(self, terminal_id: str, reason: str = "closed_by_user") -> TerminalInfo:
        """Cierra una terminal: mata la shell y todos sus procesos. Después deja de existir para la API."""
        session = self.get_session(terminal_id)
        session.shutdown(reason)
        with self._lock:
            self._sessions.pop(terminal_id, None)
        return session.info()

    def close_all(self, reason: str = "server_shutdown") -> int:
        """Cierra todas, en paralelo (al apagar el servidor o al salir del intérprete). Devuelve cuántas había.

        Usa hilos propios y no un `ThreadPoolExecutor`: durante `atexit` este ya no acepta trabajo nuevo («cannot schedule new
        futures after interpreter shutdown») y las shells quedarían vivas. Si no se puede crear un hilo, se cierra en este.
        """
        with self._lock:
            sessions = list(self._sessions.values())
        workers: list[threading.Thread] = []
        for session in sessions:
            worker = threading.Thread(
                target=session.shutdown, args=(reason,), name=f"praxeon-terminal-close-{session.id}", daemon=True
            )
            try:
                worker.start()
            except RuntimeError:
                session.shutdown(reason)
                continue
            workers.append(worker)
        deadline = time.monotonic() + CLOSE_ALL_TIMEOUT_SECONDS
        for worker in workers:
            worker.join(max(0.0, deadline - time.monotonic()))
            if worker.is_alive():
                logger.warning("El cierre de una terminal no terminó a tiempo (%s)", worker.name)
        with self._lock:
            for session in sessions:
                self._sessions.pop(session.id, None)
        return len(sessions)

    def resize(self, terminal_id: str, cols: int, rows: int) -> None:
        self.get_session(terminal_id).resize(cols, rows)

    # ------------------------------------------------------------------ internos

    def _reap_exited(self) -> None:
        """Descarta las terminadas hace más de `EXITED_RETENTION_SECONDS` (sin hilo propio: se hace al crear y al listar)."""
        now = time.time()
        with self._lock:
            stale = [
                terminal_id for terminal_id, session in self._sessions.items()
                if session.status == STATUS_EXITED and session.exited_at is not None
                and now - session.exited_at > EXITED_RETENTION_SECONDS
            ]
            for terminal_id in stale:
                del self._sessions[terminal_id]

    def _on_session_finished(self, session: TerminalSession) -> None:
        info = session.info()
        self.audit.record(
            EVENT_CLOSED,
            terminal_id=session.id,
            shell=session.shell.id,
            workspace=session.workspace,
            cwd=session.cwd or ".",
            pid=info.pid,
            exit_code=info.exit_code,
            duration_seconds=session.duration_seconds,
            reason=session.close_reason or "exited",
        )


def _path_key(path: str) -> str:
    """Clave para comparar rutas sin distinguir mayúsculas en Windows ni enlaces simbólicos."""
    try:
        return os.path.normcase(os.path.realpath(path))
    except OSError:
        return os.path.normcase(os.path.abspath(path))
