"""Rutas REST para inspeccionar y revocar reglas de aprobación recordadas («No volver a preguntar»)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from praxeon.server.auth_deps import get_current_tenant
from praxeon.server.dependencies import RuntimeApplicationService, get_runtime_service
from praxeon.server.remote_policy import (
    enforce_remote_session_permission,
    is_remote_caller,
    resolve_workspace_for_request,
)
from praxeon.server.schemas.common import APIResponse
from praxeon.server.services.auth_service import TenantContext

router = APIRouter(prefix="/v1/approval-rules", tags=["Approval Rules"])


@router.get("", response_model=APIResponse[list[dict[str, Any]]])
def list_approval_rules(
    scope: str | None = None,
    workspace: str | None = None,
    chat_id: str | None = None,
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[list[dict[str, Any]]]:
    """Lista las reglas de aprobación recordadas (de ámbito `chat` o `workspace`)."""
    canonical_ws = resolve_workspace_for_request(
        workspace,
        is_remote=is_remote_caller(request, tenant),
        required_for_remote=False,
        require_known_always=bool(workspace),
    )
    rules = service.approval_rules.list_rules(
        scope=scope,
        workspace_root=canonical_ws,
        chat_id=chat_id,
    )
    return APIResponse(data=rules)


@router.delete("/{rule_id}", response_model=APIResponse[dict[str, Any]])
def revoke_approval_rule(
    rule_id: str,
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[dict[str, Any]]:
    """Revoca una regla de aprobación recordada concreta."""
    enforce_remote_session_permission(
        request,
        tenant,
        service.get_remote_device_service(),
        is_full_access=False,
    )
    revoked = service.approval_rules.revoke_rule(rule_id)
    if not revoked:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Regla de aprobación '{rule_id}' no encontrada.",
        )
    return APIResponse(data={"rule_id": rule_id, "revoked": True})


@router.delete("", response_model=APIResponse[dict[str, Any]])
def clear_approval_rules(
    scope: str | None = None,
    workspace: str | None = None,
    chat_id: str | None = None,
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[dict[str, Any]]:
    """Revoca en bloque reglas de aprobación recordadas (filtrables por scope, workspace o chat_id)."""
    remote = is_remote_caller(request, tenant)
    if remote and not (scope or workspace or chat_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="El borrado global sin filtros solo se permite desde el escritorio local.",
        )
    enforce_remote_session_permission(
        request,
        tenant,
        service.get_remote_device_service(),
        is_full_access=False,
    )
    canonical_ws = resolve_workspace_for_request(
        workspace,
        is_remote=remote,
        required_for_remote=False,
        require_known_always=bool(workspace),
    )
    revoked_count = service.approval_rules.clear_rules(
        scope=scope,
        workspace_root=canonical_ws,
        chat_id=chat_id,
    )
    return APIResponse(data={"revoked_count": revoked_count})
