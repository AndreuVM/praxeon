"""Rutas REST para inspección, confirmación y ejecución de decisiones (praxeon/server/routes/decisions.py)."""

from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Request, status

from praxeon.runtime.executor import PolicyViolation
from praxeon.server.auth_deps import get_current_tenant
from praxeon.server.dependencies import RuntimeApplicationService, get_runtime_service
from praxeon.server.remote_policy import (
    emit_remote_full_access_activity,
    enforce_remote_session_permission,
    is_remote_caller,
)
from praxeon.server.schemas.common import APIResponse
from praxeon.server.schemas.decision import (
    ConfirmDecisionRequest,
    ConfirmDecisionResponse,
    DecisionDetailResponse,
    ExecuteDecisionRequest,
    ExecuteDecisionResponse,
    RejectDecisionRequest,
)
from praxeon.server.services.auth_service import TenantContext

router = APIRouter(prefix="/v1/decisions", tags=["Decisions"])

# Instalación de un único usuario (auditoría S-04): el rol no lo declara el cliente. Lo que autoriza es la credencial
# (API key u operator_token), verificada en el servidor.
OPERATOR_ROLE = "operator"


def _operator_token(body_token: str | None, request: Request | None) -> str | None:
    """Token de operador: el del cuerpo, `X-Operator-Token` o, si no, la propia credencial con la que se autenticó la petición.

    La UI ya envía la clave maestra (`X-API-Key` / `Bearer`); el servidor la compara después con el secreto esperado
    (`hmac.compare_digest`), así que reutilizarla no abre ningún camino nuevo: una clave incorrecta sigue sin verificar.
    """
    if body_token:
        return body_token
    if request is None:
        return None
    headers = request.headers
    bearer = (headers.get("authorization") or "").removeprefix("Bearer ").strip()
    return headers.get("x-operator-token") or headers.get("x-api-key") or bearer or None


@router.get("", response_model=APIResponse[list[dict[str, Any]]])
def list_decisions(
    session_id: str | None = None,
    limit: int = 150,
    service: RuntimeApplicationService = Depends(get_runtime_service),
) -> APIResponse[list[dict[str, Any]]]:
    """Lista las decisiones emitidas (filtradas opcionalmente por sesión)."""
    decisions = service.list_all_decisions(session_id=session_id, limit=limit)
    return APIResponse(data=decisions)


@router.get("/{decision_id}", response_model=APIResponse[DecisionDetailResponse])
def get_decision_detail(
    decision_id: str,
    service: RuntimeApplicationService = Depends(get_runtime_service),
) -> APIResponse[DecisionDetailResponse]:
    """Obtiene el detalle contextualizado en 4 pestañas (Decision, Evidence, Policy, Receipt)."""
    detail = service.get_decision_detail(decision_id)
    if not detail:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Decisión '{decision_id}' no encontrada.",
        )
    return APIResponse(data=detail)


def _decision_context(service: RuntimeApplicationService, decision_id: str) -> tuple[bool, str, str | None]:
    """Retorna `(es_full_access, session_id, workspace_root)` de una decisión, si existe."""
    detail = service.get_decision_detail(decision_id)
    if detail is None:
        return False, "", None
    tab = detail.decision_tab or {}
    mode = str(tab.get("execution_mode") or "").lower()
    ws = tab.get("working_directory")
    return mode == "full_access", str(detail.session_id), (str(ws) if ws else None)


@router.post("/{decision_id}/confirm", response_model=APIResponse[ConfirmDecisionResponse])
def confirm_decision(
    decision_id: str,
    req: ConfirmDecisionRequest,
    request: Request = None,  # type: ignore[assignment]  # FastAPI lo inyecta por su clase: `Request | None` no es válido
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[ConfirmDecisionResponse]:
    """Aprueba o deniega una decisión humana en estado REVIEW."""
    is_fa, dec_sid, dec_ws = _decision_context(service, decision_id)
    remote = is_remote_caller(request, tenant)
    remote_ctx = enforce_remote_session_permission(
        request,
        tenant,
        service.get_remote_device_service(),
        is_full_access=is_fa,
        require_operator_token=bool(is_fa and req.approved),
        explicit_operator_token=req.operator_token,
    )
    try:
        prof = None
        if request and hasattr(request, "app") and hasattr(request.app, "state"):
            prof = getattr(request.app.state, "security_profile", None)

        if remote and remote_ctx is not None:
            res = service.confirm_decision(
                decision_id=decision_id,
                approved=req.approved,
                reason=req.reason,
                actor=f"remote:{remote_ctx.device_name}",
                operator_id=f"device:{remote_ctx.device_id}",
                role=OPERATOR_ROLE,
                operator_token=None,
                caller_is_verified_operator=True,
                security_profile=prof,
                remember_scope=req.remember_scope,
            )
            if is_fa and dec_sid:
                verb = "Aprobó decisión Full Access" if req.approved else "Rechazó decisión Full Access"
                emit_remote_full_access_activity(service, remote_ctx, session_id=dec_sid, action=verb, workspace=dec_ws)
        else:
            op_token = _operator_token(req.operator_token, request)
            res = service.confirm_decision(
                decision_id=decision_id,
                approved=req.approved,
                reason=req.reason,
                actor=req.actor or "human_operator",
                operator_id=req.operator_id or "operator_admin",
                role=OPERATOR_ROLE,
                operator_token=op_token,
                security_profile=prof,
                remember_scope=req.remember_scope,
            )
        return APIResponse(data=res)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Decisión '{decision_id}' no encontrada.",
        ) from None
    except PermissionError as pe:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(pe),
        ) from pe
    except ValueError as ve:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(ve),
        ) from ve
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Error procesando confirmación: {str(e)}",
        ) from e


@router.post("/{decision_id}/reject", response_model=APIResponse[ConfirmDecisionResponse])
def reject_decision(
    decision_id: str,
    req: RejectDecisionRequest,
    request: Request = None,  # type: ignore[assignment]  # FastAPI lo inyecta por su clase: `Request | None` no es válido
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[ConfirmDecisionResponse]:
    """Rechaza explícitamente una decisión en estado REVIEW con justificación obligatoria del operador."""
    is_fa, dec_sid, dec_ws = _decision_context(service, decision_id)
    remote = is_remote_caller(request, tenant)
    remote_ctx = enforce_remote_session_permission(
        request,
        tenant,
        service.get_remote_device_service(),
        is_full_access=is_fa,
        require_operator_token=False,
    )
    try:
        prof = None
        if request and hasattr(request, "app") and hasattr(request.app, "state"):
            prof = getattr(request.app.state, "security_profile", None)

        if remote and remote_ctx is not None:
            res = service.reject_decision(
                decision_id=decision_id,
                reason=req.reason,
                actor=f"remote:{remote_ctx.device_name}",
                operator_id=f"device:{remote_ctx.device_id}",
                role=OPERATOR_ROLE,
                operator_token=None,
                caller_is_verified_operator=True,
                security_profile=prof,
            )
            if is_fa and dec_sid:
                emit_remote_full_access_activity(
                    service, remote_ctx, session_id=dec_sid, action="Rechazó decisión Full Access", workspace=dec_ws
                )
        else:
            op_token = _operator_token(req.operator_token, request)
            res = service.reject_decision(
                decision_id=decision_id,
                reason=req.reason,
                actor=req.actor or "human_operator",
                operator_id=req.operator_id or "operator_admin",
                role=OPERATOR_ROLE,
                operator_token=op_token,
                security_profile=prof,
            )
        return APIResponse(data=res)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Decisión '{decision_id}' no encontrada.",
        ) from None
    except PermissionError as pe:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(pe),
        ) from pe
    except ValueError as ve:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(ve),
        ) from ve
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Error procesando rechazo: {str(e)}",
        ) from e


@router.post("/{decision_id}/execute", response_model=APIResponse[ExecuteDecisionResponse])
def execute_decision(
    decision_id: str,
    req: ExecuteDecisionRequest | None = None,
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[ExecuteDecisionResponse]:
    """Solicita la ejecución física de la acción autorizada dentro del sandbox."""
    is_fa, dec_sid, dec_ws = _decision_context(service, decision_id)
    remote_ctx = enforce_remote_session_permission(
        request,
        tenant,
        service.get_remote_device_service(),
        is_full_access=is_fa,
        require_operator_token=is_fa,
    )
    cap_token = req.capability_token if req else None
    operator_id = f"device:{remote_ctx.device_id}" if remote_ctx else (req.operator_id if req else None)
    try:
        exec_res = service.execute_decision(
            decision_id,
            capability_token=cap_token,
            operator_id=operator_id,
            role=OPERATOR_ROLE,
        )
        if remote_ctx is not None and is_fa and dec_sid:
            emit_remote_full_access_activity(
                service, remote_ctx, session_id=dec_sid, action="Ejecutó acción Full Access", workspace=dec_ws
            )
        return APIResponse(data=exec_res)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Decisión '{decision_id}' no encontrada.",
        ) from None
    except PermissionError as pe:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(pe),
        ) from pe
    except PolicyViolation as pv:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Ejecución física denegada por política de runtime: {str(pv)}",
        ) from pv
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Fallo durante la ejecución en sandbox: {str(e)}",
        ) from e
