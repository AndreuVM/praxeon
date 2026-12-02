"""Herramientas nativas de Praxis para agentes en el chat (praxeon/praxis/tools.py).

Registra `praxis_list`, `praxis_create`, `praxis_update`, `praxis_pause` y `praxis_run_now` en
`ToolRegistry` y `SecureExecutor`. Toda creación o modificación pasa por la confirmación humana
obligatoria (`requires_confirmation=True`, `auto_confirm=False`) y los agentes del chat jamás
pueden asignar `execution_mode="full_access"` ni crear otros bots desde dentro de un bot Praxis.
"""

from __future__ import annotations

from collections.abc import Callable
import json
from typing import Any

from praxeon.domain.models import RiskLevel
from praxeon.praxis.models import (
    DEFAULT_APPROVAL_TIMEOUT_SECONDS,
    MisfirePolicy,
    NotifyPolicy,
    PraxisSchedule,
    ReviewPolicy,
    ScheduleKind,
)
from praxeon.praxis.schedule import describe_schedule
from praxeon.praxis.scheduler import PraxisBusyError, PraxisScheduler
from praxeon.praxis.store import PraxisStore
from praxeon.policy.registry import ToolSpec

PRAXIS_MUTATING_TOOLS: frozenset[str] = frozenset({
    "praxis_create",
    "praxis_update",
    "praxis_pause",
    "praxis_run_now",
})
PRAXIS_ALL_TOOLS: frozenset[str] = frozenset({"praxis_list", *PRAXIS_MUTATING_TOOLS})

_TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="praxis_list",
        category="inspection",
        risk_level=RiskLevel.LOW,
        read_only=True,
        reversible=True,
        external_side_effect=False,
        requires_confirmation=False,
        auto_confirm=True,
        source="praxis",
        description="Lista los bots programables Praxis configurados con su horario, estado y última ejecución.",
    ),
    ToolSpec(
        name="praxis_create",
        category="mutation",
        risk_level=RiskLevel.HIGH,
        read_only=False,
        reversible=True,
        external_side_effect=True,
        requires_confirmation=True,
        auto_confirm=False,
        source="praxis",
        description="Propone crear un bot programable Praxis recurrente o puntual (requiere confirmación humana).",
    ),
    ToolSpec(
        name="praxis_update",
        category="mutation",
        risk_level=RiskLevel.HIGH,
        read_only=False,
        reversible=True,
        external_side_effect=True,
        requires_confirmation=True,
        auto_confirm=False,
        source="praxis",
        description="Propone modificar el prompt, horario o política de un bot Praxis existente (requiere confirmación humana).",
    ),
    ToolSpec(
        name="praxis_pause",
        category="mutation",
        risk_level=RiskLevel.MEDIUM,
        read_only=False,
        reversible=True,
        external_side_effect=True,
        requires_confirmation=True,
        auto_confirm=False,
        source="praxis",
        description="Pausa o reanuda un bot Praxis existente (requiere confirmación humana).",
    ),
    ToolSpec(
        name="praxis_run_now",
        category="system",
        risk_level=RiskLevel.HIGH,
        read_only=False,
        reversible=False,
        external_side_effect=True,
        requires_confirmation=True,
        auto_confirm=False,
        source="praxis",
        description="Dispara inmediatamente una ejecución de un bot Praxis existente (requiere confirmación humana).",
    ),
)


def _default_workspace() -> str:
    try:
        from praxeon import workspace_files

        ws = str(workspace_files.workspace_root() or "").strip()
        if ws:
            return ws
    except Exception:  # noqa: BLE001, S110 - degradación limpia a get_default_workspace_root si workspace_files no está inicializado
        pass
    from praxeon.runtime.sandbox import get_default_workspace_root

    return get_default_workspace_root()


def _parse_schedule_from_args(args: dict[str, Any]) -> PraxisSchedule:
    nested = args.get("schedule")
    if isinstance(nested, dict):
        return PraxisSchedule.from_dict(nested)

    kind_raw = str(args.get("schedule_kind") or args.get("kind") or "").strip().lower()
    if not kind_raw:
        if args.get("cron"):
            kind_raw = "cron"
        elif args.get("interval_seconds") is not None or args.get("interval_minutes") is not None:
            kind_raw = "interval"
        elif args.get("run_at"):
            kind_raw = "once"
    if kind_raw not in ("cron", "interval", "once"):
        raise ValueError("Especifica schedule_kind ('cron', 'interval' o 'once') junto con cron, interval_seconds/interval_minutes o run_at.")
    kind: ScheduleKind = kind_raw  # type: ignore[assignment]

    interval_sec: int | None = None
    if args.get("interval_seconds") is not None:
        interval_sec = int(args["interval_seconds"])
    elif args.get("interval_minutes") is not None:
        interval_sec = int(args["interval_minutes"]) * 60

    misfire_raw = str(args.get("misfire_policy") or "skip").strip().lower()
    misfire: MisfirePolicy = "run_once" if misfire_raw == "run_once" else "skip"
    return PraxisSchedule(
        kind=kind,
        cron=(str(args["cron"]).strip() if args.get("cron") else None),
        interval_seconds=interval_sec,
        run_at=(str(args["run_at"]).strip() if args.get("run_at") else None),
        timezone=str(args.get("timezone") or "local").strip() or "local",
        misfire_policy=misfire,
    )


class PraxisTools:
    """Conecta los bots Praxis como herramientas nativas invocables por los agentes en el chat."""

    def __init__(
        self,
        store: PraxisStore,
        scheduler: PraxisScheduler,
        registry: Any,
        executor: Any,
    ) -> None:
        self.store = store
        self.scheduler = scheduler
        self.registry = registry
        self.executor = executor

    def register(self) -> None:
        handlers: dict[str, Callable[[dict[str, Any]], str]] = {
            "praxis_list": self._handle_list,
            "praxis_create": self._handle_create,
            "praxis_update": self._handle_update,
            "praxis_pause": self._handle_pause,
            "praxis_run_now": self._handle_run_now,
        }
        for spec in _TOOL_SPECS:
            self.registry.register_tool(spec)
            self.executor.register_handler(spec.name, handlers[spec.name])

    def _resolve_bot(self, args: dict[str, Any]) -> Any:
        bot_id = str(args.get("bot_id") or args.get("id") or "").strip()
        name = str(args.get("name") or "").strip()
        bot = self.store.get_bot(bot_id) if bot_id else None
        if bot is None and name:
            bot = self.store.find_bot_by_name(name)
        if bot is None:
            raise ValueError(f"No se encontró ningún bot Praxis con id={bot_id!r} o name={name!r}.")
        return bot

    def _handle_list(self, args: dict[str, Any]) -> str:
        ws = str(args.get("workspace_root") or "").strip() or None
        only_enabled = args.get("only_enabled")
        enabled_filter = bool(only_enabled) if only_enabled is not None else None
        bots = self.store.list_bots(workspace_root=ws, enabled=enabled_filter)
        active_ids = self.scheduler.active_bot_ids()
        payload = [
            {
                "bot_id": b.bot_id,
                "name": b.name,
                "enabled": b.enabled,
                "is_running": b.bot_id in active_ids,
                "schedule": describe_schedule(b.schedule),
                "next_run_at": b.next_run_at,
                "last_run_at": b.last_run_at,
                "last_run_status": b.last_run_status,
                "review_policy": b.review_policy,
                "memory_enabled": b.memory_enabled,
                "workspace_root": b.workspace_root,
            }
            for b in bots
        ]
        if not payload:
            return "No hay bots Praxis configurados todavía."
        return json.dumps({"count": len(payload), "bots": payload}, ensure_ascii=False, indent=2)

    def _handle_create(self, args: dict[str, Any]) -> str:
        mode = str(args.get("execution_mode") or "local_restricted").strip().lower()
        if mode == "full_access":
            raise ValueError(
                "Los agentes en el chat no pueden crear bots Praxis con execution_mode='full_access'. "
                "Usa 'local_restricted' o 'container'; solo el operador puede habilitar Full Access desde la vista Praxis."
            )
        schedule = _parse_schedule_from_args(args)
        ws = str(args.get("workspace_root") or "").strip() or _default_workspace()
        review_raw = str(args.get("review_policy") or "pause_and_notify").strip().lower()
        review_policy: ReviewPolicy = "strict_preapproved" if review_raw == "strict_preapproved" else "pause_and_notify"
        notify_raw = str(args.get("notify_policy") or "always").strip().lower()
        notify_policy: NotifyPolicy = (
            "on_error" if notify_raw == "on_error" else ("silent" if notify_raw == "silent" else "always")
        )
        bot = self.store.create_bot(
            name=str(args.get("name") or ""),
            description=str(args.get("description") or ""),
            prompt=str(args.get("prompt") or ""),
            workspace_root=ws,
            schedule=schedule,
            enabled=bool(args.get("enabled", True)),
            llm_provider=str(args.get("llm_provider") or "agy"),
            llm_model=(str(args["llm_model"]).strip() if args.get("llm_model") else None),
            reasoning_level=(str(args["reasoning_level"]).strip() if args.get("reasoning_level") else None),
            supervisor=str(args.get("supervisor") or "laya"),
            execution_mode=mode,
            max_steps=int(args.get("max_steps") or 20),
            review_policy=review_policy,
            approval_timeout_seconds=int(args.get("approval_timeout_seconds") or DEFAULT_APPROVAL_TIMEOUT_SECONDS),
            memory_enabled=bool(args.get("memory_enabled", True)),
            notify_policy=notify_policy,
            workflow_id=(str(args["workflow_id"]).strip() if args.get("workflow_id") else None),
            created_by="agent_chat",
        )
        return json.dumps(
            {
                "created": True,
                "bot_id": bot.bot_id,
                "name": bot.name,
                "schedule": describe_schedule(bot.schedule),
                "next_run_at": bot.next_run_at,
                "review_policy": bot.review_policy,
                "memory_enabled": bot.memory_enabled,
                "workspace_root": bot.workspace_root,
            },
            ensure_ascii=False,
            indent=2,
        )

    def _handle_update(self, args: dict[str, Any]) -> str:
        bot = self._resolve_bot(args)
        patch: dict[str, Any] = {}
        if "execution_mode" in args and str(args["execution_mode"] or "").strip().lower() == "full_access":
            raise ValueError("Los agentes en el chat no pueden cambiar un bot Praxis a execution_mode='full_access'.")
        for key in (
            "new_name", "description", "prompt", "enabled", "llm_provider", "llm_model",
            "reasoning_level", "execution_mode", "max_steps", "review_policy",
            "approval_timeout_seconds", "memory_enabled", "notify_policy", "clear_memory",
        ):
            if key in args:
                target = "name" if key == "new_name" else key
                patch[target] = args[key]
        if any(k in args for k in ("schedule", "schedule_kind", "cron", "interval_seconds", "interval_minutes", "run_at")):
            patch["schedule"] = _parse_schedule_from_args(args)
        updated = self.store.update_bot(bot.bot_id, patch)
        assert updated is not None
        return json.dumps(
            {
                "updated": True,
                "bot_id": updated.bot_id,
                "name": updated.name,
                "enabled": updated.enabled,
                "schedule": describe_schedule(updated.schedule),
                "next_run_at": updated.next_run_at,
            },
            ensure_ascii=False,
            indent=2,
        )

    def _handle_pause(self, args: dict[str, Any]) -> str:
        bot = self._resolve_bot(args)
        enabled = bool(args.get("enabled", False))
        updated = self.store.update_bot(bot.bot_id, {"enabled": enabled})
        assert updated is not None
        return json.dumps(
            {
                "bot_id": updated.bot_id,
                "name": updated.name,
                "enabled": updated.enabled,
                "next_run_at": updated.next_run_at,
            },
            ensure_ascii=False,
        )

    def _handle_run_now(self, args: dict[str, Any]) -> str:
        bot = self._resolve_bot(args)
        try:
            run = self.scheduler.trigger_bot(bot.bot_id, trigger="agent")
        except PraxisBusyError as exc:
            return json.dumps({"started": False, "busy": True, "message": str(exc)}, ensure_ascii=False)
        return json.dumps(
            {
                "started": True,
                "bot_id": bot.bot_id,
                "name": bot.name,
                "run_id": run.run_id,
                "session_id": run.session_id,
            },
            ensure_ascii=False,
        )

    def prompt_section(
        self,
        allowed: Callable[[str], str | None] | None = None,
        *,
        is_praxis_session: bool = False,
    ) -> str:
        """Líneas concisas para que los agentes en chat sepan crear y consultar bots Praxis."""
        if is_praxis_session:
            return ""
        lines: list[str] = []
        catalog = (
            ("praxis_list", "- praxis_list() - lista los bots programados Praxis y su próxima ejecución"),
            (
                "praxis_create",
                '- praxis_create({"name", "prompt", "schedule_kind": "cron"|"interval"|"once", '
                '"cron"|"interval_minutes"|"run_at", "review_policy"?: "pause_and_notify"|"strict_preapproved", '
                '"memory_enabled"?: true, "llm_provider"?: "agy", "llm_model"?: "..."}) - propone crear un bot programado',
            ),
            ("praxis_update", '- praxis_update({"bot_id"|"name", ...}) - propone modificar un bot programado'),
            ("praxis_pause", '- praxis_pause({"bot_id"|"name", "enabled": false|true}) - pausa o reanuda un bot programado'),
            ("praxis_run_now", '- praxis_run_now({"bot_id"|"name"}) - lanza ahora una ejecución de un bot programado'),
        )
        for name, desc in catalog:
            if allowed is not None and allowed(name) is not None:
                continue
            lines.append(desc)
        if not lines:
            return ""
        return "Bots programables (Praxis):\n" + "\n".join(lines)
