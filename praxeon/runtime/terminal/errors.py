"""Errores de la terminal integrada (praxeon/runtime/terminal/errors.py).

Cada clase lleva un `code` estable: la API lo devuelve y la interfaz decide el mensaje y la acción según él.
"""

from __future__ import annotations


class TerminalError(Exception):
    """Base de los errores de la terminal integrada."""

    code = "terminal_error"


class TerminalDisabledError(TerminalError):
    """La función está apagada (`PRAXEON_TERMINAL=0`)."""

    code = "terminal_disabled"


class PtyUnavailableError(TerminalError):
    """No hay pseudoterminal real en este equipo (falta ConPTY/`pywinpty` o `pty`): no existe un modo «tuberías»."""

    code = "pty_unavailable"


class TerminalLimitError(TerminalError):
    """Se alcanzó el máximo de terminales a la vez (`PRAXEON_TERMINAL_MAX`)."""

    code = "terminal_limit"


class TerminalNotFoundError(TerminalError):
    """No existe una terminal con ese identificador (o ya se cerró)."""

    code = "terminal_not_found"


class TerminalPathError(TerminalError):
    """La carpeta inicial no es una carpeta válida dentro del workspace."""

    code = "terminal_path"


class TerminalWorkspaceError(TerminalError):
    """El workspace indicado no existe o no es uno de los conocidos."""

    code = "terminal_workspace"


class TerminalShellError(TerminalError):
    """La shell pedida no está disponible o no se pudo iniciar."""

    code = "terminal_shell"
