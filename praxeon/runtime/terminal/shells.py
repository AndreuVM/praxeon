"""Shells disponibles para la terminal integrada (praxeon/runtime/terminal/shells.py).

El cliente solo elige un ID de esta lista: nunca envía una ruta de ejecutable ni argumentos. Windows: `pwsh`, `powershell`,
`cmd`, `git-bash` y `wsl` (solo los que existen en el equipo). POSIX: `system` (la de `$SHELL`), `bash`, `zsh`, `fish` y `sh`.

Todo lo que toca el sistema (variables, `which`, comprobar archivos) se inyecta para probar la lógica de Windows y de POSIX
desde cualquier sistema operativo.
"""

from __future__ import annotations

import ntpath
import os
import posixpath
import shutil
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from praxeon.runtime.terminal.errors import TerminalShellError

SHELL_PWSH = "pwsh"
SHELL_POWERSHELL = "powershell"
SHELL_CMD = "cmd"
SHELL_GIT_BASH = "git-bash"
SHELL_WSL = "wsl"
SHELL_SYSTEM = "system"
POSIX_SHELL_NAMES = ("bash", "zsh", "fish", "sh")

# PowerShell arranca con UTF-8 sin BOM en la salida (acentos, ✓, 日本…), sin saltarse el perfil del usuario (sin -NoProfile)
_POWERSHELL_UTF8 = "$u = [System.Text.UTF8Encoding]::new($false); [Console]::OutputEncoding = $u; $OutputEncoding = $u"
# CMD con la página de códigos 65001 (UTF-8), sin ruido en pantalla
_CMD_UTF8 = "chcp 65001>nul"


@dataclass(frozen=True)
class ShellInfo:
    """Una shell detectada: su ID fijo, el nombre que ve el usuario y cómo se inicia."""

    id: str
    label: str
    path: str
    args: tuple[str, ...] = ()

    def argv(self) -> list[str]:
        return [self.path, *self.args]

    def public(self) -> dict[str, str]:
        """Lo que se muestra al cliente. La ruta del ejecutable no sale del servidor."""
        return {"id": self.id, "label": self.label}


def _env_get(env: Mapping[str, str], name: str) -> str:
    """Variable de entorno sin distinguir mayúsculas (en Windows `SystemRoot` y `SYSTEMROOT` son la misma)."""
    wanted = name.upper()
    for key, value in env.items():
        if key.upper() == wanted:
            return value
    return ""


def _windows_shells(
    env: Mapping[str, str], which: Callable[[str], str | None], is_file: Callable[[str], bool]
) -> list[ShellInfo]:
    system_root = _env_get(env, "SystemRoot") or "C:\\Windows"
    found: list[ShellInfo] = []

    def first_existing(candidates: Sequence[str]) -> str | None:
        # Solo rutas absolutas: con una variable vacía `ntpath.join` deja una ruta relativa y se buscaría en la carpeta actual
        return next((c for c in candidates if c and ntpath.isabs(c) and is_file(c)), None)

    pwsh = which("pwsh") or first_existing([ntpath.join(_env_get(env, "ProgramFiles"), "PowerShell", "7", "pwsh.exe")])
    if pwsh:
        found.append(ShellInfo(SHELL_PWSH, "PowerShell 7", pwsh, ("-NoLogo", "-NoExit", "-Command", _POWERSHELL_UTF8)))

    powershell = first_existing([ntpath.join(system_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")])
    if powershell:
        found.append(
            ShellInfo(SHELL_POWERSHELL, "Windows PowerShell", powershell, ("-NoLogo", "-NoExit", "-Command", _POWERSHELL_UTF8))
        )

    cmd = first_existing([_env_get(env, "ComSpec"), ntpath.join(system_root, "System32", "cmd.exe")])
    if cmd:
        found.append(ShellInfo(SHELL_CMD, "Símbolo del sistema (CMD)", cmd, ("/K", _CMD_UTF8)))

    git_bash = first_existing(
        [ntpath.join(base, "Git", "bin", "bash.exe") for base in (
            _env_get(env, "ProgramFiles"), _env_get(env, "ProgramW6432"), _env_get(env, "ProgramFiles(x86)"),
        ) if base]
        + [ntpath.join(_env_get(env, "LocalAppData"), "Programs", "Git", "bin", "bash.exe")]
    )
    if git_bash is None:
        # Git instalado en otra carpeta: `git.exe` está en `<Git>\cmd` (o `<Git>\mingw64\bin`) y `bash.exe` en `<Git>\bin`
        git = which("git")
        folder = ntpath.dirname(git) if git else ""
        for _ in range(3):
            if not folder or folder == ntpath.dirname(folder):
                break
            candidate = ntpath.join(ntpath.dirname(folder), "bin", "bash.exe")
            if is_file(candidate):
                git_bash = candidate
                break
            folder = ntpath.dirname(folder)
    if git_bash:
        found.append(ShellInfo(SHELL_GIT_BASH, "Git Bash", git_bash, ("--login", "-i")))

    wsl = first_existing([ntpath.join(system_root, "System32", "wsl.exe")])
    if wsl:
        found.append(ShellInfo(SHELL_WSL, "WSL (Linux)", wsl))
    return found


def _posix_shells(
    platform: str, env: Mapping[str, str], which: Callable[[str], str | None], is_file: Callable[[str], bool]
) -> list[ShellInfo]:
    # macOS abre las shells como de login: una app lanzada desde Finder no hereda el PATH que el usuario define en sus perfiles
    login = ("-l",) if platform == "darwin" else ()
    found: list[ShellInfo] = []
    seen: set[str] = set()

    def add(shell_id: str, label: str, path: str) -> None:
        real = os.path.realpath(path)
        if real in seen:
            return
        seen.add(real)
        found.append(ShellInfo(shell_id, label, path, login))

    configured = _env_get(env, "SHELL")
    usable = bool(configured) and posixpath.isabs(configured) and posixpath.basename(configured) not in ("nologin", "false")
    system = configured if usable and is_file(configured) else None
    if system is None and is_file("/bin/sh"):
        system = "/bin/sh"
    if system:
        add(SHELL_SYSTEM, f"Shell del sistema ({posixpath.basename(system)})", system)
    for name in POSIX_SHELL_NAMES:
        path = which(name)
        if path:
            add(name, name, path)
    return found


def discover_shells(
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] | None = None,
    is_file: Callable[[str], bool] | None = None,
) -> list[ShellInfo]:
    """Shells instaladas en este equipo, en orden de preferencia. Vacío si no se detecta ninguna."""
    plat = platform if platform is not None else sys.platform
    environment = os.environ if env is None else env
    finder = which if which is not None else shutil.which
    exists = is_file if is_file is not None else os.path.isfile
    if plat == "win32":
        return _windows_shells(environment, finder, exists)
    return _posix_shells(plat, environment, finder, exists)


def default_shell_id(shells: Sequence[ShellInfo]) -> str | None:
    """La shell por defecto: PowerShell 7 si está instalado y, si no, Windows PowerShell; en POSIX, la del sistema."""
    ids = [shell.id for shell in shells]
    for preferred in (SHELL_PWSH, SHELL_POWERSHELL, SHELL_SYSTEM, SHELL_CMD):
        if preferred in ids:
            return preferred
    return ids[0] if ids else None


def resolve_shell(shell_id: str | None, shells: Sequence[ShellInfo]) -> ShellInfo:
    """La shell con ese ID (o la de por defecto si no se indica). `TerminalShellError` si no existe o no hay ninguna."""
    if not shells:
        raise TerminalShellError("No se ha detectado ninguna shell en este equipo.")
    wanted = (shell_id or "").strip().lower() or default_shell_id(shells)
    for shell in shells:
        if shell.id == wanted:
            return shell
    available = ", ".join(shell.id for shell in shells)
    raise TerminalShellError(f"La shell «{shell_id}» no está disponible. Opciones: {available}.")
