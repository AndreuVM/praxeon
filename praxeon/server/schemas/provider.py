"""Esquemas para el catálogo y telemetría de providers (praxeon/server/schemas/provider.py)."""

from pydantic import BaseModel, Field


class DecisionProviderInfo(BaseModel):
    """Información y estado operativo de un DecisionProvider registrado."""
    provider_id: str
    name: str
    model_id: str
    version: str | None = None
    backend: str = "local"
    supported_backends: list[str] = Field(default_factory=list)
    description: str = ""
    available: bool = True
    installed: bool = True
    required_extra: str | None = None
    average_latency_ms: float | None = None
    average_latency_display: str = "N/A"
    fallbacks: list[str] = Field(default_factory=list)
    category: str = "decision_provider"


class LLMProviderInfo(BaseModel):
    """Información de un proveedor de LLM compatible."""
    provider_id: str
    name: str
    default_model: str
    type: str = "cloud"
    models: list[str] = Field(default_factory=list)
    models_source: str = "static"
    models_updated_at: str | None = None
    auto_refresh_supported: bool = False


class ProvidersCatalogResponse(BaseModel):
    """Respuesta completa del catálogo dinámico de providers."""
    decision_providers: list[DecisionProviderInfo]
    llm_providers: list[LLMProviderInfo]


class ProviderModelsInfo(BaseModel):
    """Catálogo vivo/cacheado de modelos de un proveedor concreto."""
    provider_id: str
    default_model: str = ""
    models: list[str] = Field(default_factory=list)
    labels: dict[str, str] = Field(default_factory=dict)
    source: str = "static"
    updated_at: str | None = None
    auto_refresh_supported: bool = True
    note: str | None = None
    error: str | None = None


class ModelsCatalogResponse(BaseModel):
    """Catálogo de modelos por proveedor con indicador de refresco en curso."""
    providers: dict[str, ProviderModelsInfo] = Field(default_factory=dict)
    refreshing: bool = False


class RefreshModelsRequest(BaseModel):
    """Solicitud de refresco en vivo de modelos para uno o todos los proveedores."""
    provider: str | None = Field(
        None,
        description="Proveedor concreto a refrescar (ej. 'agy', 'gemini', 'ollama'). Vacío = todos los proveedores.",
    )
    force: bool = Field(True, description="Si es True, ignora el TTL de la caché y consulta en vivo.")
    api_key: str | None = Field(
        None,
        description="Clave efímera opcional para consultar el proveedor (nunca se guarda ni se registra en disco).",
    )
    base_url: str | None = Field(
        None,
        description="URL base personalizada opcional (solo escritorio local; rechazada desde dispositivos remotos).",
    )
