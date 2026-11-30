"""Rutas REST para la gestión de hilos conversacionales (`chat_id`) y su proceso CLI en pool (R-082)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from praxeon.server.auth_deps import get_current_tenant
from praxeon.server.dependencies import RuntimeApplicationService, get_runtime_service
from praxeon.server.remote_policy import enforce_remote_session_permission
from praxeon.server.schemas.common import APIResponse
from praxeon.server.services.auth_service import TenantContext

router = APIRouter(prefix="/v1/chats", tags=["Chats"])

MAX_CHAT_ID_LENGTH = 128


@router.delete("/{chat_id}/cli", response_model=APIResponse[dict[str, Any]])
def release_chat_cli(
    chat_id: str,
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[dict[str, Any]]:
    """Libera explícitamente el proceso CLI caliente asociado a ``chat_id`` si está ocioso.

    Idempotente y seguro: nunca detiene una misión en ejecución (``leased=True``); en ese caso devuelve ``evicted: false``.
    """
    clean_id = (chat_id or "").strip()
    if not clean_id or len(clean_id) > MAX_CHAT_ID_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Identificador de chat inválido.",
        )

    enforce_remote_session_permission(
        request,
        tenant,
        service.get_remote_device_service(),
        is_full_access=False,
    )

    evicted = service.cli_pool.evict_chat(clean_id, force=False, reason="explicit_close")
    has_active_mission = False
    with service._lock:
        has_active_mission = any(
            isinstance(m, dict) and m.get("chat_id") == clean_id and not m.get("stopped")
            for m in service._running_missions.values()
        )
    cleared_rules = 0
    if not has_active_mission and getattr(service, "approval_rules", None) is not None:
        cleared_rules = service.approval_rules.clear_chat(clean_id)
    return APIResponse(data={"chat_id": clean_id, "evicted": evicted, "cleared_approval_rules": cleared_rules})
