"""Dobles de prueba de la terminal integrada: un pseudoterminal y un backend falsos, sin procesos reales."""

from __future__ import annotations

import queue
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from praxeon.runtime.terminal import ShellInfo, TerminalManager

SHELLS = [
    ShellInfo("sh", "sh", "/bin/sh"),
    ShellInfo("cmd", "Símbolo del sistema (CMD)", "C:\\Windows\\System32\\cmd.exe", ("/K",)),
]


class FakePty:
    """Pseudoterminal falso: la salida de la «shell» se inyecta con `feed`; lo que se teclea queda en `written`."""

    _next_pid = 5000

    def __init__(self) -> None:
        FakePty._next_pid += 1
        self.pid = FakePty._next_pid
        self.written: list[bytes] = []
        self.size: tuple[int, int] | None = None
        self.terminated = False
        self.closed = False
        self.write_error: Exception | None = None
        self.spawn_args: dict[str, Any] = {}
        self._queue: queue.Queue[bytes | None] = queue.Queue()
        self._exit: int | None = None

    # --- lo que usa el test
    def feed(self, data: bytes) -> None:
        self._queue.put(data)

    def finish(self, code: int = 0) -> None:
        """La «shell» termina por sí sola."""
        self._exit = code
        self._queue.put(None)

    # --- PtyProcess
    def read(self, size: int = 65536) -> bytes:
        try:
            item = self._queue.get(timeout=0.05)
        except queue.Empty:
            return b""
        if item is None:
            raise EOFError("fin")
        return item

    def write(self, data: bytes) -> None:
        if self.write_error is not None:
            raise self.write_error
        self.written.append(data)

    def resize(self, cols: int, rows: int) -> None:
        self.size = (cols, rows)

    def poll(self) -> int | None:
        return self._exit

    def terminate(self) -> None:
        self.terminated = True
        if self._exit is None:
            self.finish(137)

    def close(self) -> None:
        self.closed = True


class FakeBackend:
    """Backend falso: cada `spawn` crea un `FakePty` y recuerda con qué se pidió."""

    name = "fake"

    def __init__(self, fail_with: Exception | None = None) -> None:
        self.spawned: list[FakePty] = []
        self.fail_with = fail_with

    def spawn(self, argv: Sequence[str], *, cwd: str, env: Mapping[str, str], cols: int, rows: int) -> FakePty:
        if self.fail_with is not None:
            raise self.fail_with
        pty = FakePty()
        pty.size = (cols, rows)
        pty.spawn_args = {"argv": list(argv), "cwd": cwd, "env": dict(env), "cols": cols, "rows": rows}
        self.spawned.append(pty)
        return pty


def make_manager(workspace: str, backend: FakeBackend | None = None, **overrides: Any) -> TerminalManager:
    """Un gestor con backend, shells, entorno y workspace falsos."""
    options: dict[str, Any] = {
        "backend": backend or FakeBackend(),
        "shells": lambda: list(SHELLS),
        "environment": lambda: {"TERM": "xterm-256color", "PATH": "/bin"},
        "workspace_resolver": lambda _ws: workspace,
        "max_terminals": 6,
    }
    options.update(overrides)
    return TerminalManager(**options)


def wait_until(predicate: Callable[[], bool], timeout: float = 5.0, interval: float = 0.01) -> bool:
    """Espera a que se cumpla la condición (los hilos lectores acaban un instante después)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()
