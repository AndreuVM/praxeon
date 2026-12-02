"""Esquemas Pydantic para la API REST de bots programables Praxis (praxeon/server/schemas/praxis.py)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from praxeon.praxis.models import DEFAULT_APPROVAL_TIMEOUT_SECONDS


class PraxisScheduleSchema(BaseModel):
    """Programación temporal de un bot Praxis."""

    kind: Literal["cron", "interval", "once"] = Field(..., description="Tipo de disparo: cron, interval o once.")
    cron: str | None = Field(None, description="Expresión cron de 5 campos (ej. '0 9 * * *', '30 8 * * 1-5').")
    interval_seconds: int | None = Field(None, ge=60, description="Intervalo fijo en segundos (mínimo 60s).")
    run_at: str | None = Field(None, description="Fecha/hora ISO-8601 para ejecución única (`once`).")
    timezone: str = Field("local", description="Zona horaria ('local', 'UTC' o nombre IANA).")
    misfire_policy: Literal["skip", "run_once"] = Field("skip", description="Qué hacer si el servidor estaba apagado al vencerse la hora.")


class CreatePraxisRequest(BaseModel):
    """Solicitud para crear un bot programable Praxis."""

    name: str = Field(..., min_length=1, max_length=120)
    description: str = Field("", max_length=500)
    prompt: str = Field(..., min_length=1, max_length=12000)
    workspace_root: str | None = Field(None, description="Workspace donde operará el bot (por defecto el activo).")
    schedule: PraxisScheduleSchema
    enabled: bool = True
    llm_provider: str = Field("agy", description="Proveedor LLM (agy, gemini, ollama, groq, openai, anthropic, claude_cli, openrouter, simulator).")
    llm_model: str | None = None
    reasoning_level: str | None = None
    supervisor: str = "laya"
    execution_mode: Literal["local_restricted", "container", "full_access"] = "local_restricted"
    full_access_confirmed: bool = False
    max_steps: int = Field(20, ge=1, le=100)
    review_policy: Literal["pause_and_notify", "strict_preapproved"] = "pause_and_notify"
    approval_timeout_seconds: int = Field(DEFAULT_APPROVAL_TIMEOUT_SECONDS, ge=30, le=86400)
    memory_enabled: bool = True
    notify_policy: Literal["always", "on_error", "silent"] = "always"
    workflow_id: str | None = None


class UpdatePraxisRequest(BaseModel):
    """Solicitud parcial para actualizar un bot Praxis."""

    name: str | None = Field(None, min_length=1, max_length=120)
    description: str | None = Field(None, max_length=500)
    prompt: str | None = Field(None, min_length=1, max_length=12000)
    workspace_root: str | None = None
    schedule: PraxisScheduleSchema | None = None
    enabled: bool | None = None
    llm_provider: str | None = None
    llm_model: str | None = None
    reasoning_level: str | None = None
    supervisor: str | None = None
    execution_mode: Literal["local_restricted", "container", "full_access"] | None = None
    full_access_confirmed: bool = False
    max_steps: int | None = Field(None, ge=1, le=100)
    review_policy: Literal["pause_and_notify", "strict_preapproved"] | None = None
    approval_timeout_seconds: int | None = Field(None, ge=30, le=86400)
    memory_enabled: bool | None = None
    clear_memory: bool = False
    notify_policy: Literal["always", "on_error", "silent"] | None = None
    workflow_id: str | None = None


class TogglePraxisRequest(BaseModel):
    """Pausa o reanuda un bot Praxis."""

    enabled: bool


class PraxisBotResponse(BaseModel):
    """Representación pública de un bot Praxis."""

    bot_id: str
    name: str
    description: str = ""
    prompt: str
    workspace_root: str
    schedule: PraxisScheduleSchema
    schedule_label: str = ""
    enabled: bool = True
    is_running: bool = False
    llm_provider: str = "agy"
    llm_model: str | None = None
    reasoning_level: str | None = None
    supervisor: str = "laya"
    execution_mode: str = "local_restricted"
    max_steps: int = 20
    review_policy: str = "pause_and_notify"
    approval_timeout_seconds: int = DEFAULT_APPROVAL_TIMEOUT_SECONDS
    memory_enabled: bool = True
    last_memory: str | None = None
    notify_policy: str = "always"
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


class PraxisRunResponse(BaseModel):
    """Registro de una ejecución individual de un bot Praxis."""

    run_id: str
    bot_id: str
    session_id: str | None = None
    trigger: str = "schedule"
    status: str = "running"
    started_at: str = ""
    finished_at: str | None = None
    summary: str | None = None
    error: str | None = None
    steps_count: int = 0
    cost_usd: float | None = None
