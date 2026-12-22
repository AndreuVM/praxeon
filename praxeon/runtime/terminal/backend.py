"""Contrato del pseudoterminal de la terminal integrada y selección del backend del sistema (praxeon/runtime/terminal/backend.py).

`PtyBackend` es un protocolo inyectable: las pruebas unitarias usan uno falso (sin procesos) y las de humo, el real de cada
sistema. Windows usa ConPTY a través de `pywinpty` (extra opcional `terminal`); Linux y macOS, el módulo `pty` de la biblioteca
estándar. Sin pseudoterminal real NO hay terminal: un modo «tuberías» a medias no tendría colores, ni prompts, ni Ctrl+C (D3).
"""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from typing import Protocol

# Cuánto se lee de golpe del pseudoterminal; el cliente recibe los marcos de la salida ya agrupados por el búfer
READ_CHUNK = 64 * 1024

INSTALL_HINT_WINDOWS = (
    'La terminal integrada necesita ConPTY a través de pywinpty. Instálalo con: pip install "praxeon[terminal]" '
    '(también lo incluye "praxeon[desktop]") y reinicia PRAXEON.'
)
INSTALL_HINT_POSIX = (
    "La terminal integrada necesita el módulo `pty` de Python y un sistema Linux o macOS con pseudoterminales (/dev/ptmx). "
    "Este entorno no lo ofrece: no hay modo alternativo sin pseudoterminal."
)


class PtyProcess(Protocol):
    """Un proceso (normalmente una shell) conectado a un pseudoterminal."""

    @property
    def pid(self) -> int:
        """Identificador del proceso de la shell."""
        ...

    def read(self, size: int = READ_CHUNK) -> bytes:
        """Lee la salida disponible. Bloquea como mucho unos instantes: `b""` significa «aún nada», no el final.

        Lanza `EOFError` cuando el pseudoterminal se cerró y ya no habrá más salida.
        """
        ...

    def write(self, data: bytes) -> None:
        """Escribe en la entrada de la shell (UTF-8). Lanza `OSError` o `EOFError` si el proceso ya terminó."""
        ...

    def resize(self, cols: int, rows: int) -> None:
        """Cambia el tamaño del terminal (la shell y sus programas reciben el aviso del sistema)."""
        ...

    def poll(self) -> int | None:
        """`None` si el proceso sigue vivo; si no, su código de salida (como en las shells: señal = 128 + número)."""
        ...

    def terminate(self) -> None:
        """Termina la shell y TODOS sus descendientes. Idempotente; puede tardar un instante."""
        ...

    def close(self) -> None:
        """Libera los recursos del pseudoterminal. Idempotente; llamarlo después de `terminate` y de dejar de leer."""
        ...


class PtyBackend(Protocol):
    """Fábrica de procesos en un pseudoterminal."""

    name: str

    def spawn(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: Mapping[str, str],
        cols: int,
        rows: int,
    ) -> PtyProcess:
        """Inicia `argv` en `cwd` con ESE entorno (no se hereda nada más) y el tamaño dado."""
        ...


def install_hint() -> str:
    """Cómo conseguir un pseudoterminal en este sistema."""
    return INSTALL_HINT_WINDOWS if sys.platform == "win32" else INSTALL_HINT_POSIX


def create_default_backend() -> PtyBackend:
    """El backend del sistema. Lanza `PtyUnavailableError` (con cómo instalarlo) si no hay pseudoterminal real."""
    if sys.platform == "win32":
        from praxeon.runtime.terminal.windows_backend import WindowsPtyBackend

        return WindowsPtyBackend()
    from praxeon.runtime.terminal.posix_backend import PosixPtyBackend

    return PosixPtyBackend()
