"""Terminal integrada del operador: shells reales (PowerShell, CMD, Git Bash, WSL, la del sistema) en un pseudoterminal.

Es una herramienta del OPERADOR HUMANO, no del agente: no pasa por `PolicyEngine`, ningún agente puede leerla ni escribir en
ella, y la API solo la ofrece al escritorio local. Plan: `docs/plans/2026-12-22-terminal-integrada.md` (RQ-013).
"""

from praxeon.runtime.terminal.audit import EVENT_CLOSED, EVENT_OPENED, TerminalAuditLog
from praxeon.runtime.terminal.backend import PtyBackend, PtyProcess, create_default_backend, install_hint
from praxeon.runtime.terminal.environment import PROVIDER_SECRET_ENV, terminal_environment
from praxeon.runtime.terminal.errors import (
    PtyUnavailableError,
    TerminalDisabledError,
    TerminalError,
    TerminalLimitError,
    TerminalNotFoundError,
    TerminalPathError,
    TerminalShellError,
    TerminalWorkspaceError,
)
from praxeon.runtime.terminal.manager import (
    BUFFER_BYTES,
    DEFAULT_MAX_TERMINALS,
    MAX_INPUT_FRAME,
    OutputBuffer,
    OutputChunk,
    TerminalInfo,
    TerminalManager,
    TerminalSession,
    clamp_size,
    configured_max_terminals,
    terminal_enabled,
)
from praxeon.runtime.terminal.shells import ShellInfo, default_shell_id, discover_shells, resolve_shell

__all__ = [
    "BUFFER_BYTES",
    "DEFAULT_MAX_TERMINALS",
    "EVENT_CLOSED",
    "EVENT_OPENED",
    "MAX_INPUT_FRAME",
    "PROVIDER_SECRET_ENV",
    "OutputBuffer",
    "OutputChunk",
    "PtyBackend",
    "PtyProcess",
    "PtyUnavailableError",
    "ShellInfo",
    "TerminalAuditLog",
    "TerminalDisabledError",
    "TerminalError",
    "TerminalInfo",
    "TerminalLimitError",
    "TerminalManager",
    "TerminalNotFoundError",
    "TerminalPathError",
    "TerminalSession",
    "TerminalShellError",
    "TerminalWorkspaceError",
    "clamp_size",
    "configured_max_terminals",
    "create_default_backend",
    "default_shell_id",
    "discover_shells",
    "install_hint",
    "resolve_shell",
    "terminal_enabled",
    "terminal_environment",
]
