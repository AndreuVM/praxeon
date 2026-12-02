"""Modelos de dominio para bots programables Praxis (praxeon/praxis/models.py)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

ScheduleKind = Literal["cron", "interval", "once"]
ReviewPolicy = Literal["pause_and_notify", "strict_preapproved"]
MisfirePolicy = Literal["skip", "run_once"]
NotifyPolicy = Literal["always", "on_error", "silent"]
RunStatus = Literal["running", "completed", "failed", "cancelled", "timed_out"]
TriggerKind = Literal["schedule", "manual", "agent", "misfire"]

MIN_INTERVAL_SECONDS = 60
MAX_INTERVAL_SECONDS = 86_400 * 365
DEFAULT_APPROVAL_TIMEOUT_SECONDS = 1800  # 30 minutos
MIN_APPROVAL_TIMEOUT_SECONDS = 30
MAX_APPROVAL_TIMEOUT_SECONDS = 86_400
MAX_SUMMARY_CHARS = 2000
MAX_BOTS_PER_SERVER = 100
DEFAULT_MISFIRE_GRACE_SECONDS = 120


@dataclass(frozen=True)
class PraxisSchedule:
    """Programación temporal de un bot Praxis (`cron`, `interval` o `once`)."""

    kind: ScheduleKind
    cron: str | None = None
    interval_seconds: int | None = None
    run_at: str | None = None
    timezone: str = "local"
    misfire_policy: MisfirePolicy = "skip"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "cron": self.cron,
            "interval_seconds": self.interval_seconds,
            "run_at": self.run_at,
            "timezone": self.timezone,
            "misfire_policy": self.misfire_policy,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PraxisSchedule:
        raw_kind = str(data.get("kind") or "").strip().lower()
        if raw_kind not in ("cron", "interval", "once"):
            raise ValueError(f"Tipo de programación Praxis inválido: {raw_kind!r}. Usa 'cron', 'interval' o 'once'.")
        kind: ScheduleKind = raw_kind  # type: ignore[assignment]
        raw_misfire = str(data.get("misfire_policy") or "skip").strip().lower()
        if raw_misfire not in ("skip", "run_once"):
            raise ValueError(f"Política de misfire inválida: {raw_misfire!r}. Usa 'skip' o 'run_once'.")
        misfire: MisfirePolicy = raw_misfire  # type: ignore[assignment]
        raw_interval = data.get("interval_seconds")
        interval_val = int(raw_interval) if raw_interval is not None and str(raw_interval).strip() != "" else None
        return cls(
            kind=kind,
            cron=(str(data["cron"]).strip() if data.get("cron") else None),
            interval_seconds=interval_val,
            run_at=(str(data["run_at"]).strip() if data.get("run_at") else None),
            timezone=(str(data.get("timezone") or "local").strip() or "local"),
            misfire_policy=misfire,
        )


@dataclass
class PraxisBot:
    """Definición persistente y estado operativo de un bot programable Praxis."""

    bot_id: str
    name: str
    prompt: str
    workspace_root: str
    schedule: PraxisSchedule
    description: str = ""
    enabled: bool = True
    llm_provider: str = "agy"
    llm_model: str | None = None
    reasoning_level: str | None = None
    supervisor: str = "laya"
    execution_mode: str = "local_restricted"
    max_steps: int = 20
    review_policy: ReviewPolicy = "pause_and_notify"
    approval_timeout_seconds: int = DEFAULT_APPROVAL_TIMEOUT_SECONDS
    memory_enabled: bool = True
    last_memory: str | None = None
    notify_policy: NotifyPolicy = "always"
    workflow_id: str | None = None
    created_by: str = "human_operator"
    created_at: str = ""
    updated_at: str = ""
    next_run_at: str | None = None
    last_run_at: str | None = None
    last_run_status: str | None = None
    last_run_summary: str | None = None
    last_session_id: str | None = None
    run_count: int = 0

    def to_dict(self, *, schedule_label: str | None = None, is_running: bool = False) -> dict[str, Any]:
        return {
            "bot_id": self.bot_id,
            "name": self.name,
            "description": self.description,
            "prompt": self.prompt,
            "workspace_root": self.workspace_root,
            "schedule": self.schedule.to_dict(),
            "schedule_label": schedule_label or "",
            "enabled": self.enabled,
            "is_running": is_running,
            "llm_provider": self.llm_provider,
            "llm_model": self.llm_model,
            "reasoning_level": self.reasoning_level,
            "supervisor": self.supervisor,
            "execution_mode": self.execution_mode,
            "max_steps": self.max_steps,
            "review_policy": self.review_policy,
            "approval_timeout_seconds": self.approval_timeout_seconds,
            "memory_enabled": self.memory_enabled,
            "last_memory": self.last_memory,
            "notify_policy": self.notify_policy,
            "workflow_id": self.workflow_id,
            "created_by": self.created_by,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "next_run_at": self.next_run_at,
            "last_run_at": self.last_run_at,
            "last_run_status": self.last_run_status,
            "last_run_summary": self.last_run_summary,
            "last_session_id": self.last_session_id,
            "run_count": self.run_count,
        }


@dataclass
class PraxisRun:
    """Registro histórico de una ejecución individual de un bot Praxis."""

    run_id: str
    bot_id: str
    trigger: TriggerKind = "schedule"
    status: RunStatus = "running"
    session_id: str | None = None
    started_at: str = ""
    finished_at: str | None = None
    summary: str | None = None
    error: str | None = None
    steps_count: int = 0
    cost_usd: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "bot_id": self.bot_id,
            "session_id": self.session_id,
            "trigger": self.trigger,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "summary": self.summary,
            "error": self.error,
            "steps_count": self.steps_count,
            "cost_usd": self.cost_usd,
        }
