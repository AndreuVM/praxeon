"""Rutas REST para catálogo y telemetría de providers (praxeon/server/routes/providers.py)."""

import os
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from praxeon import agy_tools, vision
from praxeon.model_catalog import CATALOG_PROVIDERS, canonical_provider
from praxeon.server.auth_deps import get_current_tenant
from praxeon.server.dependencies import RuntimeApplicationService, get_runtime_service
from praxeon.server.remote_policy import enforce_remote_session_permission, is_remote_caller
from praxeon.server.schemas.common import APIResponse
from praxeon.server.schemas.provider import (
    ModelsCatalogResponse,
    ProviderModelsInfo,
    ProvidersCatalogResponse,
    RefreshModelsRequest,
)
from praxeon.server.services.auth_service import TenantContext

router = APIRouter(prefix="/v1/providers", tags=["Providers"])


def _auto_refresh_allowed() -> bool:
    """Evita sondas de red/subproceso no solicitadas durante pytest o cuando se desactiva por entorno."""
    if os.environ.get("PRAXEON_DISABLE_MODEL_AUTOREFRESH", "").strip() in ("1", "true", "yes"):
        return False
    return not bool(os.environ.get("PYTEST_CURRENT_TEST"))


@router.get("", response_model=APIResponse[ProvidersCatalogResponse])
def get_providers(
    service: RuntimeApplicationService = Depends(get_runtime_service),
) -> APIResponse[ProvidersCatalogResponse]:
    """Retorna el catálogo dinámico de Decision Providers y LLM Providers con disponibilidad y telemetría observada."""
    data = service.get_available_providers()
    return APIResponse(data=ProvidersCatalogResponse(**data))


@router.get("/models", response_model=APIResponse[ModelsCatalogResponse])
def get_provider_models(
    provider: str | None = Query(None, description="Filtrar por un proveedor concreto (ej. 'agy', 'gemini', 'ollama')."),
    refresh: bool = Query(False, description="Si es True, consulta en vivo antes de responder."),
    auto_refresh: bool = Query(True, description="Si es True y la caché expiró, dispara un refresco en segundo plano."),
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[ModelsCatalogResponse]:
    """Devuelve los modelos disponibles por proveedor (en vivo, cacheados o integrados)."""
    catalog = service.model_catalog
    canon = canonical_provider(provider) if provider else None
    if canon and canon not in CATALOG_PROVIDERS and canon != "simulator":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Proveedor desconocido: {provider}")

    if refresh:
        enforce_remote_session_permission(
            request,
            tenant,
            service.get_remote_device_service(),
            is_full_access=False,
        )
        if canon:
            snap = catalog.refresh_provider(canon, force=True)
            return APIResponse(
                data=ModelsCatalogResponse(
                    providers={snap.provider_id: ProviderModelsInfo(**snap.to_dict())},
                    refreshing=catalog.is_refreshing,
                )
            )
        snaps = catalog.refresh_all(force=True)
        return APIResponse(
            data=ModelsCatalogResponse(
                providers={pid: ProviderModelsInfo(**s.to_dict()) for pid, s in snaps.items()},
                refreshing=catalog.is_refreshing,
            )
        )

    if auto_refresh and _auto_refresh_allowed():
        targets = [canon] if canon and canon in CATALOG_PROVIDERS else None
        catalog.refresh_all_async(force=False, providers=targets)

    payload = catalog.to_response_dict(canon)
    return APIResponse(
        data=ModelsCatalogResponse(
            providers={pid: ProviderModelsInfo(**entry) for pid, entry in payload["providers"].items()},
            refreshing=bool(payload["refreshing"]),
        )
    )


@router.post("/models/refresh", response_model=APIResponse[ModelsCatalogResponse])
def refresh_provider_models(
    req: RefreshModelsRequest,
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[ModelsCatalogResponse]:
    """Refresca en vivo el catálogo de modelos de un proveedor (o de todos) y devuelve la lista actualizada."""
    remote = is_remote_caller(request, tenant)
    enforce_remote_session_permission(
        request,
        tenant,
        service.get_remote_device_service(),
        is_full_access=False,
    )
    if remote and req.base_url:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No se permite especificar `base_url` personalizado desde clientes remotos.",
        )

    catalog = service.model_catalog
    if req.provider:
        canon = canonical_provider(req.provider)
        if canon not in CATALOG_PROVIDERS and canon != "simulator":
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Proveedor desconocido: {req.provider}")
        snap = catalog.refresh_provider(
            canon,
            force=req.force,
            api_key=req.api_key,
            base_url=req.base_url,
        )
        return APIResponse(
            data=ModelsCatalogResponse(
                providers={snap.provider_id: ProviderModelsInfo(**snap.to_dict())},
                refreshing=catalog.is_refreshing,
            )
        )

    snaps = catalog.refresh_all(force=req.force)
    return APIResponse(
        data=ModelsCatalogResponse(
            providers={pid: ProviderModelsInfo(**s.to_dict()) for pid, s in snaps.items()},
            refreshing=catalog.is_refreshing,
        )
    )


@router.get("/agy/tools", response_model=APIResponse[dict[str, Any]])
def get_agy_tools() -> APIResponse[dict[str, Any]]:
    """Herramientas propias de agy que se pueden activar a mano, con su nivel de riesgo, avisos y lo que no se puede blindar."""
    return APIResponse(
        data={
            "groups": agy_tools.catalog(),
            "images_available": vision.available(),
            "unsupported": dict(agy_tools.UNSUPPORTED_TOOLS),
            "unblinded_limits": list(agy_tools.UNBLINDED_LIMITS),
        }
    )
