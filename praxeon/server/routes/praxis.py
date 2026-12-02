"""Rutas REST para la gestión y ejecución de bots programables Praxis (praxeon/server/routes/praxis.py)."""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from praxeon import workspace_files, workspace_store
from praxeon.praxis.models import PraxisBot, PraxisSchedule
from praxeon.praxis.schedule import describe_schedule
from praxeon.praxis.scheduler import PraxisBusyError
from praxeon.server.auth_deps import get_current_tenant
from praxeon.server.dependencies import RuntimeApplicationService, get_runtime_service
from praxeon.server.remote_policy import (
    enforce_remote_session_permission,
    is_remote_caller,
    resolve_workspace_for_request,
)
from praxeon.server.routes.sessions import ensure_full_access_available
from praxeon.server.runtime_service.mission_runtime import MissionLimitError
from praxeon.server.schemas.common import APIResponse
from praxeon.server.schemas.praxis import (
    CreatePraxisRequest,
    PraxisBotResponse,
    PraxisRunResponse,
    TogglePraxisRequest,
    UpdatePraxisRequest,
)
from praxeon.server.services.auth_service import TenantContext

router = APIRouter(prefix="/v1/praxis", tags=["Praxis"])


def _norm_ws(path: str | None) -> str:
    raw = (path or "").strip()
    return os.path.normcase(os.path.realpath(raw)) if raw else ""


def _known_ws_norms() -> set[str]:
    known: set[str] = set()
    for entry in workspace_store.list_recent():
        p = str(entry.get("path") or "").strip()
        if p:
            known.add(_norm_ws(p))
    active = str(workspace_files.workspace_root() or "").strip()
    if active:
        known.add(_norm_ws(active))
    return known


def _ensure_remote_bot_visible(bot: PraxisBot, *, remote: bool) -> None:
    if not remote:
        return
    if _norm_ws(bot.workspace_root) not in _known_ws_norms():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="El workspace de este bot Praxis no forma parte de los workspaces conocidos.",
        )


def _serialize_bot(bot: PraxisBot, service: RuntimeApplicationService) -> PraxisBotResponse:
    return PraxisBotResponse(
        **bot.to_dict(
            schedule_label=describe_schedule(bot.schedule),
            is_running=service.praxis_scheduler.is_bot_running(bot.bot_id),
        )
    )


@router.get("", response_model=APIResponse[list[PraxisBotResponse]])
def list_praxis_bots(
    workspace: str | None = Query(None, description="Filtrar por workspace_root."),
    enabled: bool | None = Query(None, description="Filtrar por activos (true) o pausados (false)."),
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[list[PraxisBotResponse]]:
    """Lista todos los bots Praxis configurados con su próxima ejecución y estado en vivo."""
    remote = is_remote_caller(request, tenant)
    ws_filter = workspace
    if remote and workspace:
        ws_filter = resolve_workspace_for_request(workspace, is_remote=True, required_for_remote=False)

    bots = service.praxis_store.list_bots(workspace_root=ws_filter, enabled=enabled)
    if remote:
        allowed = _known_ws_norms()
        bots = [b for b in bots if _norm_ws(b.workspace_root) in allowed]
    return APIResponse(data=[_serialize_bot(b, service) for b in bots])


@router.get("/runs", response_model=APIResponse[list[PraxisRunResponse]])
def list_recent_praxis_runs(
    limit: int = Query(30, ge=1, le=200),
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[list[PraxisRunResponse]]:
    """Lista las ejecuciones más recientes de todos los bots Praxis."""
    remote = is_remote_caller(request, tenant)
    runs = service.praxis_store.list_recent_runs(limit=limit)
    if remote:
        allowed = _known_ws_norms()
        visible_bots = {b.bot_id for b in service.praxis_store.list_bots() if _norm_ws(b.workspace_root) in allowed}
        runs = [r for r in runs if r.bot_id in visible_bots]
    return APIResponse(data=[PraxisRunResponse(**r.to_dict()) for r in runs])


@router.post("", response_model=APIResponse[PraxisBotResponse], status_code=status.HTTP_201_CREATED)
def create_praxis_bot(
    req: CreatePraxisRequest,
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[PraxisBotResponse]:
    """Crea un nuevo bot programable Praxis."""
    remote = is_remote_caller(request, tenant)
    is_fa = req.execution_mode == "full_access"
    remote_ctx = enforce_remote_session_permission(
        request,
        tenant,
        service.get_remote_device_service(),
        is_full_access=is_fa,
        require_operator_token=is_fa,
        double_confirmed=bool(req.full_access_confirmed) if is_fa else True,
    )
    if is_fa:
        ensure_full_access_available("full_access", service)
        if not req.full_access_confirmed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Crear un bot Praxis en modo Full Access requiere confirmación explícita (`full_access_confirmed=true`).",
            )

    ws_resolved = resolve_workspace_for_request(
        req.workspace_root,
        is_remote=remote,
        required_for_remote=True,
    )
    if not ws_resolved:
        ws_resolved = str(workspace_files.workspace_root())

    try:
        schedule = PraxisSchedule.from_dict(req.schedule.model_dump())
        bot = service.praxis_store.create_bot(
            name=req.name,
            description=req.description,
            prompt=req.prompt,
            workspace_root=ws_resolved,
            schedule=schedule,
            enabled=req.enabled,
            llm_provider=req.llm_provider,
            llm_model=req.llm_model,
            reasoning_level=req.reasoning_level,
            supervisor=req.supervisor,
            execution_mode=req.execution_mode,
            max_steps=req.max_steps,
            review_policy=req.review_policy,
            approval_timeout_seconds=req.approval_timeout_seconds,
            memory_enabled=req.memory_enabled,
            notify_policy=req.notify_policy,
            workflow_id=req.workflow_id,
            created_by=(f"remote:{remote_ctx.device_id}" if remote_ctx else "human_operator"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return APIResponse(data=_serialize_bot(bot, service))


@router.get("/{bot_id}", response_model=APIResponse[dict[str, Any]])
def get_praxis_bot(
    bot_id: str,
    runs_limit: int = Query(20, ge=1, le=100),
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[dict[str, Any]]:
    """Devuelve el detalle de un bot Praxis y su historial reciente de ejecuciones."""
    remote = is_remote_caller(request, tenant)
    bot = service.praxis_store.get_bot(bot_id)
    if bot is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Bot Praxis '{bot_id}' no encontrado.")
    _ensure_remote_bot_visible(bot, remote=remote)
    runs = service.praxis_store.list_runs(bot.bot_id, limit=runs_limit)
    return APIResponse(
        data={
            "bot": _serialize_bot(bot, service).model_dump(),
            "runs": [PraxisRunResponse(**r.to_dict()).model_dump() for r in runs],
        }
    )


@router.patch("/{bot_id}", response_model=APIResponse[PraxisBotResponse])
def update_praxis_bot(
    bot_id: str,
    req: UpdatePraxisRequest,
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[PraxisBotResponse]:
    """Actualiza la configuración, prompt o programación de un bot Praxis."""
    remote = is_remote_caller(request, tenant)
    existing = service.praxis_store.get_bot(bot_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Bot Praxis '{bot_id}' no encontrado.")
    _ensure_remote_bot_visible(existing, remote=remote)

    target_mode = req.execution_mode or existing.execution_mode
    is_fa = target_mode == "full_access"
    elevating_to_fa = req.execution_mode == "full_access" and existing.execution_mode != "full_access"
    enforce_remote_session_permission(
        request,
        tenant,
        service.get_remote_device_service(),
        is_full_access=is_fa,
        require_operator_token=is_fa,
        double_confirmed=(bool(req.full_access_confirmed) if elevating_to_fa else True),
    )
    if elevating_to_fa:
        ensure_full_access_available("full_access", service)
        if not req.full_access_confirmed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Activar Full Access en un bot Praxis requiere confirmación explícita (`full_access_confirmed=true`).",
            )

    patch = req.model_dump(exclude_unset=True)
    patch.pop("full_access_confirmed", None)
    if "workspace_root" in patch and patch["workspace_root"] is not None:
        patch["workspace_root"] = resolve_workspace_for_request(
            patch["workspace_root"],
            is_remote=remote,
            required_for_remote=True,
        )

    try:
        updated = service.praxis_store.update_bot(bot_id, patch)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Bot Praxis '{bot_id}' no encontrado.")
    return APIResponse(data=_serialize_bot(updated, service))


@router.post("/{bot_id}/toggle", response_model=APIResponse[PraxisBotResponse])
def toggle_praxis_bot(
    bot_id: str,
    req: TogglePraxisRequest,
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[PraxisBotResponse]:
    """Pausa o reanuda un bot Praxis."""
    remote = is_remote_caller(request, tenant)
    existing = service.praxis_store.get_bot(bot_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Bot Praxis '{bot_id}' no encontrado.")
    _ensure_remote_bot_visible(existing, remote=remote)
    enforce_remote_session_permission(
        request,
        tenant,
        service.get_remote_device_service(),
        is_full_access=(existing.execution_mode == "full_access"),
        require_operator_token=(existing.execution_mode == "full_access"),
    )
    updated = service.praxis_store.update_bot(bot_id, {"enabled": req.enabled})
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Bot Praxis '{bot_id}' no encontrado.")
    return APIResponse(data=_serialize_bot(updated, service))


@router.post("/{bot_id}/run", response_model=APIResponse[PraxisRunResponse])
def run_praxis_bot_now(
    bot_id: str,
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[PraxisRunResponse]:
    """Dispara manualmente una ejecución inmediata de un bot Praxis."""
    remote = is_remote_caller(request, tenant)
    existing = service.praxis_store.get_bot(bot_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Bot Praxis '{bot_id}' no encontrado.")
    _ensure_remote_bot_visible(existing, remote=remote)
    is_fa = existing.execution_mode == "full_access"
    enforce_remote_session_permission(
        request,
        tenant,
        service.get_remote_device_service(),
        is_full_access=is_fa,
        require_operator_token=is_fa,
    )
    if is_fa:
        ensure_full_access_available("full_access", service)

    try:
        run = service.praxis_scheduler.trigger_bot(bot_id, trigger="manual")
    except PraxisBusyError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except MissionLimitError as exc:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return APIResponse(data=PraxisRunResponse(**run.to_dict()))


@router.get("/{bot_id}/runs", response_model=APIResponse[list[PraxisRunResponse]])
def list_praxis_bot_runs(
    bot_id: str,
    limit: int = Query(30, ge=1, le=200),
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[list[PraxisRunResponse]]:
    """Devuelve el historial de ejecuciones de un bot Praxis."""
    remote = is_remote_caller(request, tenant)
    existing = service.praxis_store.get_bot(bot_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Bot Praxis '{bot_id}' no encontrado.")
    _ensure_remote_bot_visible(existing, remote=remote)
    runs = service.praxis_store.list_runs(bot_id, limit=limit)
    return APIResponse(data=[PraxisRunResponse(**r.to_dict()) for r in runs])


@router.delete("/{bot_id}", response_model=APIResponse[dict[str, Any]])
def delete_praxis_bot(
    bot_id: str,
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[dict[str, Any]]:
    """Elimina un bot Praxis y su historial."""
    remote = is_remote_caller(request, tenant)
    existing = service.praxis_store.get_bot(bot_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Bot Praxis '{bot_id}' no encontrado.")
    _ensure_remote_bot_visible(existing, remote=remote)
    enforce_remote_session_permission(
        request,
        tenant,
        service.get_remote_device_service(),
        is_full_access=(existing.execution_mode == "full_access"),
        require_operator_token=(existing.execution_mode == "full_access"),
    )
    deleted = service.praxis_store.delete_bot(bot_id)
    return APIResponse(data={"bot_id": bot_id, "deleted": deleted})
