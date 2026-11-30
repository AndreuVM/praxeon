"""Esquemas de respuesta y confirmación de decisiones para PRAXEON 1.0 (Sección 3.3 y 6.3)."""

from datetime import datetime, UTC
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field



class ProviderEvaluationDTO(BaseModel):
    """Evaluación emitida por un proveedor semántico (LAYA / TypeSafe)."""
    model_config = ConfigDict(frozen=True)

    name: str
    score: float | None = None
    verdict: str  # ALLOW, REVIEW, BLOCK, UNAVAILABLE
    available: bool = True


class RiskDTO(BaseModel):
    """Evaluación de riesgo operacional."""
    model_config = ConfigDict(frozen=True)

    level: str  # LOW, MEDIUM, HIGH, CRITICAL
    score: float
    reasons: list[str] = Field(default_factory=list)


class PolicyDTO(BaseModel):
    """Directiva y reglas activadas por PolicyEngine."""
    model_config = ConfigDict(frozen=True)

    decision: str  # ALLOW, BLOCK, REQUIRE_HUMAN_CONFIRMATION, REPLAN
    reason_codes: list[str] = Field(default_factory=list)
    requires_confirmation: bool = False


class DecisionResponse(BaseModel):
    """Contrato de respuesta inmediata para una propuesta (Sección 3.3)."""
    model_config = ConfigDict(frozen=True)

    decision_id: str
    session_id: str
    status: str  # ALLOW, REVIEW, BLOCK, PENDING
    action_hash: str
    risk: RiskDTO
    providers: list[ProviderEvaluationDTO] = Field(default_factory=list)
    policy: PolicyDTO
    execution_mode: str = "local_restricted"
    capability: dict[str, Any] | None = None
    expires_at: datetime | None = None
    operation_assessment: dict[str, Any] | None = None


class DecisionDetailResponse(BaseModel):
    """Detalle completo contextualizado en 4 pestañas para el Decision Inspector (Sección 6.3)."""
    model_config = ConfigDict(frozen=True)

    decision_id: str
    session_id: str
    action_id: str

    # Pestaña 1: Decision
    decision_tab: dict[str, Any]

    # Pestaña 2: Evidence
    evidence_tab: dict[str, Any]

    # Pestaña 3: Policy
    policy_tab: dict[str, Any]

    # Pestaña 4: Receipt
    receipt_tab: dict[str, Any]


class ConfirmDecisionRequest(BaseModel):
    """Petición humana para aprobar o rechazar una decisión en espera (REVIEW)."""
    approved: bool = Field(..., description="True para autorizar la acción; False para bloquearla")
    reason: str | None = Field(None, description="Justificación u observaciones del revisor humano (obligatorio al rechazar)")
    actor: str | None = Field("human_operator", description="Identidad del supervisor humano")
    operator_id: str | None = Field("operator_admin", description="ID de usuario del operador humano")
    operator_token: str | None = Field(None, description="Token o clave del operador para autenticación e integridad de confirmación (Finding 14)")
    remember_scope: Literal["once", "chat", "workspace"] = Field(
        "once",
        description="Alcance de memoria de la aprobación: 'once' (solo esta vez), 'chat' (en este hilo de chat) o 'workspace' (siempre en este workspace)",
    )


class RejectDecisionRequest(BaseModel):
    """Petición explícita para rechazar una decisión en espera (REVIEW) con justificación obligatoria."""
    reason: str = Field(..., description="Justificación obligatoria del rechazo del operador")
    actor: str | None = Field("human_operator", description="Identidad del supervisor humano")
    operator_id: str | None = Field("operator_admin", description="ID de usuario del operador humano")
    operator_token: str | None = Field(None, description="Token o clave del operador para autenticación e integridad de confirmación (Finding 14)")


class ConfirmDecisionResponse(BaseModel):
    """Resultado de la confirmación humana."""
    model_config = ConfigDict(frozen=True)

    decision_id: str
    status: str  # ALLOW o BLOCKED
    message: str
    execution_mode: str | None = "local_restricted"
    operator_id: str | None = None
    role: str | None = None
    capability: dict[str, Any] | None = None
    saved_rule: dict[str, Any] | None = None
    confirmed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))



class ExecuteDecisionRequest(BaseModel):
    """Petición para invocar la ejecución física con capability token."""
    capability_token: dict[str, Any] | None = Field(None, description="Capability token firmado emitido por el runtime")
    operator_id: str | None = Field(None, description="Identificador del operador que dispara la ejecución")


class ExecuteDecisionResponse(BaseModel):
    """Resultado de la ejecución física de la herramienta en sandbox o host."""
    model_config = ConfigDict(frozen=True)

    decision_id: str
    action_id: str
    output: str
    success: bool
    exit_code: int = 0
    execution_time_ms: float = 0.0
    execution_mode: str = "local_restricted"
    tier: str = "local_process"  # "container", "local_process", "dry_run", "full_access"
    fallback_occurred: bool = False
    is_error: bool = False
