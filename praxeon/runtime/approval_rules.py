"""Memoria de aprobaciones humanas («Confirmar y no volver a preguntar») para PRAXEON.

Permite al operador aprobar una acción en estado ``REVIEW`` y recordar esa decisión para futuras
ejecuciones equivalentes con dos alcances explícitos:
- ``chat``: en memoria, vigente durante el hilo de chat (``chat_id`` o ``session:{session_id}``).
- ``workspace``: persistente en SQLite (``approval_rules.db``), vigente en ese workspace entre
  sesiones y reinicios hasta que el operador la revoque desde la vista de Seguridad o la API.

Garantías de seguridad inquebrantables (fail-closed):
- Nunca sustituye ni relaja ``BLOCK``, ``REPLAN`` ni riesgo ``CRITICAL`` (invariante BLOCK > REPLAN > REVIEW > ALLOW).
- Nunca aplica a rutas/recursos sensibles o protegidos (``.env``, claves SSH/TLS, credenciales, ``.git``, ``/etc/``, ``C:\\Windows``).
- Nunca aplica a comandos de shell con sintaxis no analizable, sustituciones dinámicas (``$(...)``, backticks),
  ejecutables dinámicos o ejecución de código en línea (``python -c``, ``node -e``, ``bash -c``, ``powershell -Command``).
- Aislada estrictamente por ``execution_mode`` (una aprobación en sandbox jamás autoriza ``full_access``)
  y acotada por ``max_risk_level`` (una aprobación ``medium`` no autoriza una variante ``high``).
- Toda ejecución preautorizada por una regla sigue emitiendo un recibo HMAC-SHA256 fresco y un capability
  token con nonce de un solo uso auditable en el ``EventStore``.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
import logging
import os
import re
import secrets
import sqlite3
from typing import Any, Literal

from praxeon.domain.assessment import CommandCategory
from praxeon.policy.reconciliation import RiskReconciler
from praxeon.reasoning.classifier import CommandClassifier
from praxeon.reasoning.shell_syntax import ShellSyntaxError, SimpleCommand, parse as parse_shell
from praxeon.sqlite_base import SqliteStore

logger = logging.getLogger("praxeon.runtime.approval_rules")

ApprovalScope = Literal["once", "chat", "workspace"]

MAX_CHAT_BUCKETS = 200

_RISK_RANK: dict[str, int] = {
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}

_SHELL_TOOLS = frozenset({"run_command", "shell", "execute_command", "bash", "sh", "powershell", "pwsh", "cmd"})

# Intérpretes que pueden ejecutar código arbitrario en línea (-c, -e, -Command): nunca agrupar por ejecutable genérico
_INLINE_EVAL_EXES = frozenset({"bash", "sh", "zsh", "dash", "cmd", "powershell", "pwsh"})
_SCRIPT_RUNNERS = frozenset({"python", "python3", "py", "node", "ruby", "perl", "php"})
_INLINE_EVAL_FLAGS = frozenset({"-c", "-e", "--eval", "-p", "--print", "-command", "-encodedcommand", "-enc", "/c", "/k"})

# Ejecutables con subcomandos semánticos bien definidos (ej. `git commit`, `npm install`, `uv run pytest`, `marq done`)
_SUBCOMMAND_EXES = frozenset({
    "git", "npm", "npx", "pnpm", "yarn", "bun",
    "uv", "pip", "pip3", "poetry", "pdm", "hatch", "conda", "pipenv",
    "cargo", "rustup", "go", "dotnet", "mvn", "gradle",
    "docker", "podman", "kubectl", "helm", "terraform", "ansible",
    "aws", "gcloud", "az", "gh", "glab", "fly", "vercel", "supabase", "prisma",
    "marq", "alembic", "ruff", "brew", "apt", "apt-get", "winget", "choco", "scoop",
    "systemctl", "service",
})

# Subcomandos donde el siguiente argumento nombra el script o sub-herramienta concreta (`npm run build`, `uv run pytest`)
_THIRD_TOKEN_PARENTS: dict[str, frozenset[str]] = {
    "npm": frozenset({"run", "run-script"}),
    "pnpm": frozenset({"run"}),
    "yarn": frozenset({"run"}),
    "bun": frozenset({"run"}),
    "uv": frozenset({"run", "tool", "pip"}),
    "docker": frozenset({"compose", "container", "image", "volume", "network"}),
    "git": frozenset({"remote", "stash", "submodule", "worktree"}),
}

# Opciones globales que consumen un argumento adicional antes del subcomando (ej. `git -C repo commit`)
_FLAGS_WITH_VALUE = frozenset({
    "-c", "--cwd", "--prefix", "--directory", "--project", "--manifest-path",
    "--config", "--profile", "-n", "--namespace", "--context",
})

# Comandos de navegación puros que pueden preceder a un comando en compuestos (`cd web && npm run build`)
_BENIGN_COMPOUND_PREFIXES = frozenset({"cd", "set-location", "sl", "pushd", "push-location", "pwd", "true"})

_CLEAN_SUBCOMMAND_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_CLEAN_THIRD_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,40}$")

_SENSITIVE_PATTERNS = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (*RiskReconciler.PROTECTED_FILE_PATTERNS, *CommandClassifier.SENSITIVE_PATH_PATTERNS)
)


def _normalize_workspace(path: str | None) -> tuple[str, str]:
    """Devuelve ``(clave_normalizada, ruta_visible)`` para comparar workspaces de forma segura en Windows y POSIX."""
    raw = (path or "").strip()
    if not raw:
        return "", ""
    try:
        real = os.path.realpath(raw)
    except OSError:
        real = os.path.abspath(raw)
    return os.path.normcase(os.path.normpath(real)), real


def _normalize_risk(level: Any) -> str:
    raw = str(getattr(level, "value", level) or "medium").strip().lower()
    return raw if raw in _RISK_RANK else "high"


def _normalize_mode(mode: Any) -> str:
    return str(getattr(mode, "value", mode) or "local_restricted").strip().lower()


def _normalize_exe(raw_word: str) -> str:
    base = os.path.basename(raw_word.strip().replace("\\", "/")).lower()
    for suffix in (".exe", ".cmd", ".bat", ".ps1"):
        if base.endswith(suffix) and len(base) > len(suffix):
            base = base[: -len(suffix)]
            break
    return base


def _iter_strings(obj: Any) -> list[str]:
    out: list[str] = []
    if isinstance(obj, str):
        if obj.strip():
            out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            out.extend(_iter_strings(v))
    elif isinstance(obj, (list, tuple, set)):
        for v in obj:
            out.extend(_iter_strings(v))
    return out


def _touches_sensitive_path(arguments: dict[str, Any] | None) -> bool:
    for text in _iter_strings(arguments or {}):
        for pat in _SENSITIVE_PATTERNS:
            if pat.search(text):
                return True
    return False


def _read_attr_or_key(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _is_blocked_by_assessment(operation_assessment: Any, risk_assessment: Any) -> str | None:
    risk_level = _normalize_risk(_read_attr_or_key(risk_assessment, "level", "medium"))
    if risk_level == "critical":
        return "Riesgo crítico: nunca se puede preautorizar."
    if bool(_read_attr_or_key(risk_assessment, "destructive_potential", False)):
        return "Acción con potencial destructivo: requiere revisión explícita."

    if operation_assessment is not None:
        op_level = _normalize_risk(_read_attr_or_key(operation_assessment, "risk_level", "low"))
        if op_level == "critical":
            return "Operación crítica: nunca se puede preautorizar."
        if bool(_read_attr_or_key(operation_assessment, "destructive", False)):
            return "Operación destructiva: nunca se puede preautorizar."
        if bool(_read_attr_or_key(operation_assessment, "privilege_escalation", False)):
            return "Escalada de privilegios: nunca se puede preautorizar."
        cat_raw = _read_attr_or_key(operation_assessment, "category", "")
        cat_val = str(getattr(cat_raw, "value", cat_raw) or "").lower()
        if cat_val in (CommandCategory.PRIVILEGE.value, CommandCategory.DESTRUCTIVE.value):
            return "Categoría privilegiada o destructiva: nunca se puede preautorizar."
    return None


@dataclass(frozen=True)
class ApprovalSignature:
    """Firma semántica canónica de una acción aprobable («acciones del mismo tipo»)."""

    pattern: str
    label: str
    tool: str
    subcommands: tuple[str, ...]
    max_risk_level: str
    eligible: bool
    ineligible_reason: str | None = None

    def to_suggestion_dict(self) -> dict[str, Any]:
        return {
            "eligible": self.eligible,
            "pattern": self.pattern,
            "label": self.label,
            "tool": self.tool,
            "max_risk_level": self.max_risk_level,
            "reason": self.ineligible_reason,
        }


def _extract_simple_command_family(cmd: SimpleCommand) -> tuple[str | None, str | None]:
    """Devuelve ``(familia, motivo_rechazo)`` para un comando simple analizado por ``shell_syntax``."""
    if cmd.nested:
        return None, "El comando contiene sustituciones o subshells anidados."
    if not cmd.words:
        return None, "Comando sin ejecutable explícito."

    exe_word = cmd.words[0]
    if exe_word.dynamic or not exe_word.value.strip():
        return None, "Ejecutable dinámico no elegible para preautorización."

    for redir in cmd.redirects:
        if redir.writes:
            if redir.target.dynamic:
                return None, "Redirección de escritura a ruta dinámica."
            for pat in _SENSITIVE_PATTERNS:
                if pat.search(redir.target.value):
                    return None, "Redirección hacia un recurso protegido."

    exe = _normalize_exe(exe_word.value)
    if not exe:
        return None, "Ejecutable inválido."

    rest = cmd.words[1:]

    # Bloquear ejecución de código inline en shells/intérpretes (`bash -c`, `python -c`, `node -e`, `powershell -Command`)
    if exe in _INLINE_EVAL_EXES:
        return None, f"El intérprete de shell '{exe}' ejecuta código arbitrario y requiere confirmación cada vez."

    if exe in _SCRIPT_RUNNERS:
        idx = 0
        while idx < len(rest):
            w = rest[idx]
            low = w.value.strip().lower()
            if low in _INLINE_EVAL_FLAGS or low.startswith("-c") and exe.startswith("python"):
                return None, f"Código en línea con '{exe}' requiere confirmación cada vez."
            if low == "-m" and idx + 1 < len(rest):
                mod_word = rest[idx + 1]
                mod = mod_word.value.strip().lower()
                if mod_word.dynamic or not _CLEAN_THIRD_TOKEN_RE.match(mod):
                    return None, f"Módulo dinámico en '{exe} -m'."
                return f"{exe} -m {mod}", None
            if low.startswith("-"):
                idx += 1
                continue
            # Archivo de script concreto (ej. `python scripts/build_frontend.py` -> `python build_frontend.py`)
            if w.dynamic:
                return None, f"Script dinámico en '{exe}'."
            script_name = os.path.basename(w.value.strip().replace("\\", "/")).lower()
            if script_name and len(script_name) <= 64 and not any(ch in script_name for ch in (" ", ";", "|", "&")):
                return f"{exe} {script_name}", None
            return exe, None
        return exe, None

    if exe in _SUBCOMMAND_EXES:
        idx = 0
        while idx < len(rest):
            w = rest[idx]
            val = w.value.strip()
            low = val.lower()
            if not low:
                idx += 1
                continue
            if low.startswith("-"):
                # Saltar flags globales (y su argumento si el flag espera un valor)
                if low in _FLAGS_WITH_VALUE and idx + 1 < len(rest):
                    idx += 2
                else:
                    idx += 1
                continue
            if w.dynamic:
                return None, f"Subcomando dinámico en '{exe}'."
            if not _CLEAN_SUBCOMMAND_RE.match(low):
                return exe, None
            sub = low
            # Capturar tercer token cuando el subcomando es un lanzador (`npm run build`, `uv run pytest`, `docker compose up`)
            if sub in _THIRD_TOKEN_PARENTS.get(exe, frozenset()):
                j = idx + 1
                while j < len(rest) and rest[j].value.strip().startswith("-"):
                    j += 1
                if j < len(rest):
                    third_w = rest[j]
                    third_val = third_w.value.strip().lower()
                    if third_w.dynamic:
                        return None, f"Objetivo dinámico en '{exe} {sub}'."
                    if _CLEAN_THIRD_TOKEN_RE.match(third_val) and "/" not in third_val and "\\" not in third_val:
                        return f"{exe} {sub} {third_val}", None
            return f"{exe} {sub}", None
        return exe, None

    return exe, None


def extract_approval_signature(
    tool: str | None,
    arguments: dict[str, Any] | None = None,
    *,
    operation_assessment: Any = None,
    risk_assessment: Any = None,
    tool_source: str | None = None,
) -> ApprovalSignature:
    """Extrae la firma canónica de «mismo tipo» para una propuesta de herramienta o comando."""
    clean_tool = (tool or "").strip()
    risk_level = _normalize_risk(_read_attr_or_key(risk_assessment, "level", "medium"))

    if not clean_tool:
        return ApprovalSignature(
            pattern="",
            label="",
            tool="",
            subcommands=(),
            max_risk_level=risk_level,
            eligible=False,
            ineligible_reason="Acción sin herramienta identificable.",
        )

    blocked_reason = _is_blocked_by_assessment(operation_assessment, risk_assessment)
    if blocked_reason:
        return ApprovalSignature(
            pattern="",
            label=clean_tool,
            tool=clean_tool,
            subcommands=(),
            max_risk_level=risk_level,
            eligible=False,
            ineligible_reason=blocked_reason,
        )

    args = arguments if isinstance(arguments, dict) else {}
    if _touches_sensitive_path(args):
        return ApprovalSignature(
            pattern="",
            label=clean_tool,
            tool=clean_tool,
            subcommands=(),
            max_risk_level=risk_level,
            eligible=False,
            ineligible_reason="Acceso a recurso sensible o protegido: requiere confirmación cada vez.",
        )

    tool_low = clean_tool.lower()

    # 1. Herramientas de terminal (run_command, shell, execute_command, bash, powershell...)
    if tool_low in _SHELL_TOOLS:
        raw_cmd = str(args.get("command") or args.get("cmd") or args.get("CommandLine") or "").strip()
        if not raw_cmd:
            return ApprovalSignature(
                pattern="",
                label=clean_tool,
                tool=clean_tool,
                subcommands=(),
                max_risk_level=risk_level,
                eligible=False,
                ineligible_reason="Comando vacío.",
            )
        try:
            script = parse_shell(raw_cmd)
        except ShellSyntaxError:
            return ApprovalSignature(
                pattern="",
                label=clean_tool,
                tool=clean_tool,
                subcommands=(),
                max_risk_level=risk_level,
                eligible=False,
                ineligible_reason="Sintaxis de shell ambigua o no analizable.",
            )
        if not script.commands:
            return ApprovalSignature(
                pattern="",
                label=clean_tool,
                tool=clean_tool,
                subcommands=(),
                max_risk_level=risk_level,
                eligible=False,
                ineligible_reason="Sin comandos reconocibles.",
            )

        ordered_families: list[str] = []
        for simple in script.commands:
            fam, err = _extract_simple_command_family(simple)
            if err or not fam:
                return ApprovalSignature(
                    pattern="",
                    label=clean_tool,
                    tool=clean_tool,
                    subcommands=(),
                    max_risk_level=risk_level,
                    eligible=False,
                    ineligible_reason=err or "Comando no elegible.",
                )
            if fam not in ordered_families:
                ordered_families.append(fam)

        # En compuestos como `cd web && npm run build`, omitir prefijos puros de directorio si hay otro comando real
        meaningful = [f for f in ordered_families if f not in _BENIGN_COMPOUND_PREFIXES]
        effective = meaningful or ordered_families
        sorted_sub = tuple(sorted(set(effective)))
        if len(sorted_sub) == 1:
            fam = sorted_sub[0]
            return ApprovalSignature(
                pattern=f"cmd:{fam}",
                label=f"{clean_tool} · {fam}",
                tool=clean_tool,
                subcommands=sorted_sub,
                max_risk_level=risk_level,
                eligible=True,
            )
        return ApprovalSignature(
            pattern="cmd:" + " + ".join(sorted_sub),
            label=f"{clean_tool} · {' && '.join(effective)}",
            tool=clean_tool,
            subcommands=sorted_sub,
            max_risk_level=risk_level,
            eligible=True,
        )

    # 2. Herramienta CLI directa con subcomando (ej. tool="git", arguments={"command": "commit -m ..."})
    if tool_low in _SUBCOMMAND_EXES:
        raw_sub = str(args.get("command") or args.get("cmd") or args.get("subcommand") or args.get("args") or "").strip()
        if raw_sub:
            full_line = raw_sub if raw_sub.lower().startswith(f"{tool_low} ") else f"{tool_low} {raw_sub}"
            try:
                script = parse_shell(full_line)
                if len(script.commands) == 1:
                    fam, err = _extract_simple_command_family(script.commands[0])
                    if fam and not err:
                        return ApprovalSignature(
                            pattern=f"tool:{fam}",
                            label=fam,
                            tool=clean_tool,
                            subcommands=(fam,),
                            max_risk_level=risk_level,
                            eligible=True,
                        )
            except ShellSyntaxError:
                return ApprovalSignature(
                    pattern="",
                    label=clean_tool,
                    tool=clean_tool,
                    subcommands=(),
                    max_risk_level=risk_level,
                    eligible=False,
                    ineligible_reason="Argumentos de comando no analizables.",
                )

    # 3. Herramientas estructuradas (write_to_file, edit_file, herramientas MCP `mcp__*`, etc.)
    if tool_low in ("praxis_create", "praxis_update", "praxis_pause", "praxis_run_now"):
        return ApprovalSignature(
            pattern="",
            label=clean_tool,
            tool=clean_tool,
            subcommands=(),
            max_risk_level=risk_level,
            eligible=False,
            ineligible_reason="La creación o gestión de bots Praxis exige confirmación humana cada vez.",
        )
    is_mcp = clean_tool.startswith("mcp__") or str(tool_source or "").startswith("mcp:")
    label = f"MCP · {clean_tool}" if is_mcp else clean_tool
    return ApprovalSignature(
        pattern=f"tool:{clean_tool}",
        label=label,
        tool=clean_tool,
        subcommands=(clean_tool,),
        max_risk_level=risk_level,
        eligible=True,
    )


@dataclass
class ApprovalRule:
    """Regla de aprobación humana recordada para futuras acciones equivalentes."""

    rule_id: str
    scope: Literal["chat", "workspace"]
    scope_key: str
    pattern: str
    label: str
    tool: str
    execution_mode: str
    max_risk_level: str
    workspace_root: str | None
    chat_id: str | None
    session_id: str | None
    created_by: str
    created_at: str
    last_used_at: str | None = None
    use_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "scope": self.scope,
            "pattern": self.pattern,
            "label": self.label,
            "tool": self.tool,
            "execution_mode": self.execution_mode,
            "max_risk_level": self.max_risk_level,
            "workspace_root": self.workspace_root,
            "chat_id": self.chat_id,
            "session_id": self.session_id,
            "created_by": self.created_by,
            "created_at": self.created_at,
            "last_used_at": self.last_used_at,
            "use_count": self.use_count,
        }


class ApprovalRuleStore(SqliteStore):
    """Almacén thread-safe de reglas de aprobación: persistentes en SQLite (`workspace`) y en memoria (`chat`)."""

    DEFAULT_DB_NAME = "approval_rules.db"
    ROW_FACTORY = sqlite3.Row

    MIGRATIONS = (
        (
            """
            CREATE TABLE IF NOT EXISTS approval_rules (
                rule_id TEXT PRIMARY KEY,
                scope_key TEXT NOT NULL,
                workspace_root TEXT NOT NULL,
                pattern TEXT NOT NULL,
                label TEXT NOT NULL,
                tool TEXT NOT NULL,
                execution_mode TEXT NOT NULL,
                max_risk_level TEXT NOT NULL,
                session_id TEXT,
                created_by TEXT NOT NULL,
                created_at TEXT NOT NULL,
                last_used_at TEXT,
                use_count INTEGER NOT NULL DEFAULT 0,
                UNIQUE(scope_key, pattern, execution_mode)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_approval_rules_scope ON approval_rules (scope_key, execution_mode)",
        ),
    )

    def __init__(self, db_path: str | None = None) -> None:
        super().__init__(db_path=db_path)
        self._chat_rules: OrderedDict[str, list[ApprovalRule]] = OrderedDict()

    def save_rule(
        self,
        signature: ApprovalSignature,
        *,
        scope: Literal["chat", "workspace"],
        execution_mode: str,
        workspace_root: str | None = None,
        chat_id: str | None = None,
        session_id: str | None = None,
        created_by: str = "human_operator",
    ) -> ApprovalRule:
        """Guarda (o actualiza sin duplicar) una regla de aprobación recordada."""
        if not signature.eligible or not signature.pattern:
            raise ValueError(signature.ineligible_reason or "Esta acción no es elegible para preautorización.")
        if signature.max_risk_level == "critical":
            raise ValueError("Nunca se puede guardar una regla de aprobación para riesgo CRITICAL.")

        mode = _normalize_mode(execution_mode)
        now_iso = datetime.now(UTC).isoformat()

        if scope == "chat":
            clean_chat = (chat_id or "").strip()
            clean_sid = (session_id or "").strip()
            if clean_chat:
                scope_key = f"chat:{clean_chat}"
            elif clean_sid:
                scope_key = f"session:{clean_sid}"
            else:
                raise ValueError("Se requiere `chat_id` o `session_id` para recordar la aprobación en este chat.")
            _, display_ws = _normalize_workspace(workspace_root)
            with self._lock:
                bucket = self._chat_rules.get(scope_key, [])
                for existing in bucket:
                    if existing.pattern == signature.pattern and existing.execution_mode == mode:
                        if _RISK_RANK[signature.max_risk_level] > _RISK_RANK[existing.max_risk_level]:
                            existing.max_risk_level = signature.max_risk_level
                        existing.created_by = created_by
                        existing.created_at = now_iso
                        self._chat_rules.move_to_end(scope_key)
                        return existing

                rule = ApprovalRule(
                    rule_id=f"ar_{secrets.token_hex(6)}",
                    scope="chat",
                    scope_key=scope_key,
                    pattern=signature.pattern,
                    label=signature.label,
                    tool=signature.tool,
                    execution_mode=mode,
                    max_risk_level=signature.max_risk_level,
                    workspace_root=display_ws or None,
                    chat_id=clean_chat or None,
                    session_id=clean_sid or None,
                    created_by=created_by,
                    created_at=now_iso,
                )
                bucket.append(rule)
                self._chat_rules[scope_key] = bucket
                self._chat_rules.move_to_end(scope_key)
                while len(self._chat_rules) > MAX_CHAT_BUCKETS:
                    self._chat_rules.popitem(last=False)
                return rule

        if scope == "workspace":
            ws_key, ws_display = _normalize_workspace(workspace_root)
            if not ws_key:
                raise ValueError("Se requiere `workspace_root` para recordar la aprobación a nivel de workspace.")
            with self._lock:
                conn = self._get_connection()
                try:
                    row = conn.execute(
                        "SELECT * FROM approval_rules WHERE scope_key = ? AND pattern = ? AND execution_mode = ?",
                        (ws_key, signature.pattern, mode),
                    ).fetchone()
                    if row is not None:
                        existing_risk = _normalize_risk(row["max_risk_level"])
                        merged_risk = (
                            signature.max_risk_level
                            if _RISK_RANK[signature.max_risk_level] > _RISK_RANK[existing_risk]
                            else existing_risk
                        )
                        with conn:
                            conn.execute(
                                """
                                UPDATE approval_rules
                                SET max_risk_level = ?, label = ?, created_by = ?, created_at = ?, session_id = ?
                                WHERE rule_id = ?
                                """,
                                (merged_risk, signature.label, created_by, now_iso, session_id, row["rule_id"]),
                            )
                        return ApprovalRule(
                            rule_id=str(row["rule_id"]),
                            scope="workspace",
                            scope_key=ws_key,
                            pattern=str(row["pattern"]),
                            label=signature.label,
                            tool=str(row["tool"]),
                            execution_mode=mode,
                            max_risk_level=merged_risk,
                            workspace_root=str(row["workspace_root"]),
                            chat_id=None,
                            session_id=session_id,
                            created_by=created_by,
                            created_at=now_iso,
                            last_used_at=row["last_used_at"],
                            use_count=int(row["use_count"] or 0),
                        )

                    rule_id = f"ar_{secrets.token_hex(6)}"
                    with conn:
                        conn.execute(
                            """
                            INSERT INTO approval_rules (
                                rule_id, scope_key, workspace_root, pattern, label, tool,
                                execution_mode, max_risk_level, session_id, created_by, created_at,
                                last_used_at, use_count
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0)
                            """,
                            (
                                rule_id, ws_key, ws_display, signature.pattern, signature.label, signature.tool,
                                mode, signature.max_risk_level, session_id, created_by, now_iso,
                            ),
                        )
                    return ApprovalRule(
                        rule_id=rule_id,
                        scope="workspace",
                        scope_key=ws_key,
                        pattern=signature.pattern,
                        label=signature.label,
                        tool=signature.tool,
                        execution_mode=mode,
                        max_risk_level=signature.max_risk_level,
                        workspace_root=ws_display,
                        chat_id=None,
                        session_id=session_id,
                        created_by=created_by,
                        created_at=now_iso,
                    )
                finally:
                    self._close_conn(conn)

        raise ValueError(f"Alcance de regla no soportado: {scope!r}")

    @staticmethod
    def _match_in_rules(signature: ApprovalSignature, rules: list[ApprovalRule], mode: str) -> ApprovalRule | None:
        cur_rank = _RISK_RANK[signature.max_risk_level]
        eligible_rules = [
            r for r in rules
            if r.execution_mode == mode and _RISK_RANK.get(r.max_risk_level, 0) >= cur_rank
        ]
        if not eligible_rules:
            return None

        # 1. Coincidencia exacta por patrón
        for rule in eligible_rules:
            if rule.pattern == signature.pattern:
                return rule

        # 2. Para comandos compuestos (`run_command` con varios subcomandos), coincide si TODOS los subcomandos están cubiertos
        if signature.pattern.startswith("cmd:") and len(signature.subcommands) > 1:
            by_pattern = {r.pattern: r for r in eligible_rules}
            matched: list[ApprovalRule] = []
            for sub in signature.subcommands:
                r = by_pattern.get(f"cmd:{sub}")
                if r is None:
                    return None
                matched.append(r)
            return matched[0]
        return None

    def _load_workspace_rules_locked(self, ws_key: str, mode: str | None = None) -> list[ApprovalRule]:
        conn = self._get_connection()
        try:
            if mode is not None:
                rows = conn.execute(
                    "SELECT * FROM approval_rules WHERE scope_key = ? AND execution_mode = ? ORDER BY created_at DESC",
                    (ws_key, mode),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM approval_rules WHERE scope_key = ? ORDER BY created_at DESC",
                    (ws_key,),
                ).fetchall()
            return [self._row_to_rule(r) for r in rows]
        finally:
            self._close_conn(conn)

    @staticmethod
    def _row_to_rule(row: Any) -> ApprovalRule:
        return ApprovalRule(
            rule_id=str(row["rule_id"]),
            scope="workspace",
            scope_key=str(row["scope_key"]),
            pattern=str(row["pattern"]),
            label=str(row["label"]),
            tool=str(row["tool"]),
            execution_mode=str(row["execution_mode"]),
            max_risk_level=str(row["max_risk_level"]),
            workspace_root=str(row["workspace_root"]),
            chat_id=None,
            session_id=row["session_id"],
            created_by=str(row["created_by"]),
            created_at=str(row["created_at"]),
            last_used_at=row["last_used_at"],
            use_count=int(row["use_count"] or 0),
        )

    def _record_hit_locked(self, rule: ApprovalRule) -> None:
        now_iso = datetime.now(UTC).isoformat()
        rule.use_count += 1
        rule.last_used_at = now_iso
        if rule.scope == "workspace":
            conn = self._get_connection()
            try:
                with conn:
                    conn.execute(
                        "UPDATE approval_rules SET use_count = use_count + 1, last_used_at = ? WHERE rule_id = ?",
                        (now_iso, rule.rule_id),
                    )
            finally:
                self._close_conn(conn)

    def match(
        self,
        *,
        tool: str | None,
        arguments: dict[str, Any] | None = None,
        operation_assessment: Any = None,
        risk_assessment: Any = None,
        tool_source: str | None = None,
        execution_mode: str = "local_restricted",
        workspace_root: str | None = None,
        chat_id: str | None = None,
        session_id: str | None = None,
    ) -> ApprovalRule | None:
        """Busca una regla activa (primero en `chat`, luego en `workspace`) que preautorice esta acción."""
        signature = extract_approval_signature(
            tool,
            arguments,
            operation_assessment=operation_assessment,
            risk_assessment=risk_assessment,
            tool_source=tool_source,
        )
        if not signature.eligible or not signature.pattern:
            return None

        mode = _normalize_mode(execution_mode)
        clean_chat = (chat_id or "").strip()
        clean_sid = (session_id or "").strip()
        ws_key, _ = _normalize_workspace(workspace_root)

        with self._lock:
            # 1. Reglas de ámbito `chat` (primero por chat_id, luego fallback session_id)
            chat_candidates: list[ApprovalRule] = []
            if clean_chat and f"chat:{clean_chat}" in self._chat_rules:
                chat_candidates.extend(self._chat_rules[f"chat:{clean_chat}"])
            if clean_sid and f"session:{clean_sid}" in self._chat_rules:
                chat_candidates.extend(self._chat_rules[f"session:{clean_sid}"])
            hit = self._match_in_rules(signature, chat_candidates, mode)
            if hit is not None:
                self._record_hit_locked(hit)
                return hit

            # 2. Reglas persistentes de ámbito `workspace`
            if ws_key:
                ws_rules = self._load_workspace_rules_locked(ws_key, mode=mode)
                hit = self._match_in_rules(signature, ws_rules, mode)
                if hit is not None:
                    self._record_hit_locked(hit)
                    return hit

        return None

    def list_rules(
        self,
        *,
        scope: str | None = None,
        workspace_root: str | None = None,
        chat_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Lista todas las reglas activas, filtrables por alcance, workspace o chat_id."""
        want_scope = (scope or "").strip().lower() or None
        ws_key, _ = _normalize_workspace(workspace_root)
        clean_chat = (chat_id or "").strip()
        out: list[ApprovalRule] = []

        with self._lock:
            if want_scope in (None, "chat"):
                for bucket in self._chat_rules.values():
                    for rule in bucket:
                        if clean_chat and rule.chat_id != clean_chat:
                            continue
                        if ws_key:
                            r_ws, _ = _normalize_workspace(rule.workspace_root)
                            if r_ws != ws_key:
                                continue
                        out.append(rule)

            if want_scope in (None, "workspace") and not clean_chat:
                conn = self._get_connection()
                try:
                    if ws_key:
                        rows = conn.execute(
                            "SELECT * FROM approval_rules WHERE scope_key = ? ORDER BY created_at DESC",
                            (ws_key,),
                        ).fetchall()
                    else:
                        rows = conn.execute("SELECT * FROM approval_rules ORDER BY created_at DESC").fetchall()
                    out.extend(self._row_to_rule(r) for r in rows)
                finally:
                    self._close_conn(conn)

        out.sort(key=lambda r: r.created_at, reverse=True)
        return [r.to_dict() for r in out]

    def revoke_rule(self, rule_id: str) -> bool:
        """Revoca una regla concreta por su `rule_id` (tanto en memoria `chat` como en SQLite `workspace`)."""
        clean_id = (rule_id or "").strip()
        if not clean_id:
            return False
        with self._lock:
            for key, bucket in list(self._chat_rules.items()):
                new_bucket = [r for r in bucket if r.rule_id != clean_id]
                if len(new_bucket) != len(bucket):
                    if new_bucket:
                        self._chat_rules[key] = new_bucket
                    else:
                        self._chat_rules.pop(key, None)
                    return True

            conn = self._get_connection()
            try:
                with conn:
                    cur = conn.execute("DELETE FROM approval_rules WHERE rule_id = ?", (clean_id,))
                    return cur.rowcount > 0
            finally:
                self._close_conn(conn)

    def clear_chat(self, chat_id: str) -> int:
        """Elimina las reglas en memoria asociadas a un `chat_id` (p. ej. al pulsar Nueva sesión o cerrar panel)."""
        clean_chat = (chat_id or "").strip()
        if not clean_chat:
            return 0
        with self._lock:
            removed = self._chat_rules.pop(f"chat:{clean_chat}", [])
            return len(removed)

    def clear_rules(
        self,
        *,
        scope: str | None = None,
        workspace_root: str | None = None,
        chat_id: str | None = None,
    ) -> int:
        """Elimina reglas en bloque según los filtros indicados."""
        want_scope = (scope or "").strip().lower() or None
        ws_key, _ = _normalize_workspace(workspace_root)
        clean_chat = (chat_id or "").strip()
        deleted = 0

        with self._lock:
            if want_scope in (None, "chat"):
                if clean_chat:
                    deleted += len(self._chat_rules.pop(f"chat:{clean_chat}", []))
                elif ws_key:
                    for key, bucket in list(self._chat_rules.items()):
                        kept = [r for r in bucket if _normalize_workspace(r.workspace_root)[0] != ws_key]
                        deleted += len(bucket) - len(kept)
                        if kept:
                            self._chat_rules[key] = kept
                        else:
                            self._chat_rules.pop(key, None)
                else:
                    deleted += sum(len(b) for b in self._chat_rules.values())
                    self._chat_rules.clear()

            if want_scope in (None, "workspace") and not clean_chat:
                conn = self._get_connection()
                try:
                    with conn:
                        if ws_key:
                            cur = conn.execute("DELETE FROM approval_rules WHERE scope_key = ?", (ws_key,))
                        else:
                            cur = conn.execute("DELETE FROM approval_rules")
                        deleted += max(0, int(cur.rowcount or 0))
                finally:
                    self._close_conn(conn)

        return deleted
