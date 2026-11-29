"""Rutas REST para gestión de sesiones y propuestas de acción (praxeon/server/routes/sessions.py)."""

from datetime import UTC, datetime
import os
from pathlib import Path
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Request, status

from praxeon import agy_tools, attachments, vision, workspace_files
from praxeon.agent_llm import PROVIDER_PRESETS
from praxeon.server.auth_deps import get_current_tenant
from praxeon.server.dependencies import RuntimeApplicationService, get_runtime_service
from praxeon.server.remote_policy import (
    emit_remote_full_access_activity,
    enforce_remote_session_permission,
    is_remote_caller,
    require_local_only,
    resolve_workspace_for_request,
    workspace_matches,
)
from praxeon.server.runtime_service.mission_runtime import MissionLimitError
from praxeon.server.schemas.action import ProposeActionRequest
from praxeon.server.schemas.common import APIResponse
from praxeon.server.schemas.decision import DecisionResponse
from praxeon.server.schemas.session import (
    CreateSessionRequest,
    RunMissionRequest,
    SessionSnapshotResponse,
    SessionSummaryResponse,
)
from praxeon.server.services.auth_service import TenantContext, constant_time_equals

router = APIRouter(prefix="/v1/sessions", tags=["Sessions"])



def is_full_access_authorized(execution_mode: str | None, full_access_confirmed: bool) -> bool:
    """Full Access queda autorizado solo con la doble confirmación explícita del operador.

    La petición ya llega autenticada y con permiso de ejecución (RBAC del router); la segunda confirmación
    es la marca `full_access_confirmed` que la interfaz envía tras el aviso de seguridad.
    """
    return (execution_mode or "").lower() == "full_access" and bool(full_access_confirmed)


def ensure_full_access_available(execution_mode: str | None, service: Any) -> None:
    """Rechaza al crear la sesión (y no a mitad de misión) un Full Access que este proceso no tiene habilitado."""
    if (execution_mode or "").lower() != "full_access":
        return
    executor = getattr(service, "executor", None)
    if executor is not None and not getattr(executor, "allow_full_access", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Full Access no está disponible en este servidor. Usa la app de escritorio o arranca con "
            "PRAXEON_ALLOW_FULL_ACCESS=1.",
        )


def agy_tools_selection(
    req: RunMissionRequest,
    tenant: TenantContext | None = None,
    *,
    explicit_workspace: str | None = None,
) -> tuple[list[str], dict[str, Any] | None]:
    """Grupos de herramientas de agy pedidos, ya validados y CONFIRMADOS (con doble confirmación si son críticos; 400 si no)."""
    if not req.agy_tools:
        return [], None
    if (req.llm_provider or "").lower().strip() not in ("agy", "antigravity"):
        raise HTTPException(status_code=400, detail="Las herramientas de agy solo se pueden activar con el proveedor agy.")
    try:
        chosen = list(
            agy_tools.validate(
                req.agy_tools,
                req.agy_tools_ack,
                critical_confirmed=bool(req.agy_tools_critical_confirmed),
            )
        )
        effective_ws = explicit_workspace or req.workspace_root or req.workspace
        active = workspace_files.workspace_root()
        if any(agy_tools.GROUPS[g].needs_images for g in chosen):
            if effective_ws and os.path.realpath(effective_ws) != os.path.realpath(active):
                raise ValueError("Las imágenes generadas se guardan en el workspace activo y esta misión usa otra carpeta.")
        if agy_tools.needs_workspace(chosen):
            target_ws = effective_ws or str(active)
            if not os.path.isdir(target_ws):
                raise ValueError("La carpeta de trabajo indicada para las herramientas de agy no existe.")
    except (ValueError, workspace_files.WorkspacePathError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    now_iso = datetime.now(UTC).isoformat()
    actor = tenant.user_id if isinstance(tenant, TenantContext) else "local_operator"
    role = tenant.role.value if isinstance(tenant, TenantContext) else "admin"
    crit = agy_tools.critical_groups(chosen)
    audit: dict[str, Any] = {
        "actor": actor,
        "role": role,
        "confirmed_at": now_iso,
        "config_confirmation": {
            "actor": actor,
            "role": role,
            "at": req.agy_tools_config_confirmed_at or now_iso,
            "groups": chosen,
        },
        "double_confirmation_required": bool(crit),
    }
    if crit:
        audit["launch_confirmation"] = {
            "actor": actor,
            "role": role,
            "at": req.agy_tools_launch_confirmed_at or now_iso,
            "critical_groups": crit,
        }
    return chosen, audit


def attachments_prompt_block(
    req: RunMissionRequest,
    *,
    explicit_workspace: str | None = None,
) -> tuple[str | None, list[str]]:
    """Bloque de adjuntos del mensaje y rutas de sus imágenes, validados en el servidor.

    400 si algún adjunto no es válido, si la misión usa otro workspace (en local sin workspace explícito) o si hay imágenes y el modelo no las admite.
    """
    if not req.attachments:
        return None, []
    if len(req.attachments) > attachments.limits()["max_files"]:
        raise HTTPException(status_code=400, detail=f"Demasiados adjuntos: el máximo es {attachments.limits()['max_files']} por mensaje.")
    try:
        attach_root: Path | None = None
        if explicit_workspace:
            attach_root = Path(explicit_workspace)
        else:
            active = workspace_files.workspace_root()
            if req.workspace_root and os.path.realpath(req.workspace_root) != os.path.realpath(active):
                raise workspace_files.WorkspacePathError("Los adjuntos se guardan en el workspace activo y esta misión usa otra carpeta.")
        block = attachments.build_prompt_block(req.attachments, root=attach_root)
        images = attachments.image_paths(req.attachments, root=attach_root)
    except workspace_files.WorkspaceTooLarge as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except workspace_files.WorkspacePathError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if images:
        provider = (req.llm_provider or "simulator").lower()
        model = req.llm_model or PROVIDER_PRESETS.get(provider, {}).get("default_model")
        cap = vision.capability(provider, model, req.base_url)
        if not cap["supported"]:
            raise HTTPException(status_code=400, detail=cap["reason"] or "Este modelo no admite imágenes.")
    return block, images


def _session_is_full_access(service: RuntimeApplicationService, session_id: str) -> tuple[bool, str | None]:
    sess = service.get_session(session_id)
    if not sess:
        return False, None
    raw_meta = sess.get("metadata")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    mode = str(sess.get("execution_mode") or meta.get("execution_mode") or "").lower()
    ws = meta.get("workspace_root") or meta.get("working_directory")
    return mode == "full_access", (str(ws) if ws else None)


@router.post("/run", response_model=APIResponse[SessionSummaryResponse], status_code=status.HTTP_201_CREATED)
def run_mission(
    req: RunMissionRequest,
    request: Request = None,  # type: ignore[assignment]  # FastAPI lo inyecta por su clase
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[SessionSummaryResponse]:
    """Inicia una nueva misión interactiva con ejecución y supervisión en tiempo real."""
    remote = is_remote_caller(request, tenant)
    existing_fa, existing_ws = _session_is_full_access(service, req.session_id) if req.session_id else (False, None)
    requested_ws = req.workspace_root or req.workspace or (existing_ws if remote else None)
    resolved_ws = resolve_workspace_for_request(
        requested_ws,
        is_remote=remote,
        required_for_remote=True,
        require_known_always=bool(req.workspace and not req.workspace_root),
    )

    is_fa = (req.execution_mode or "").lower() == "full_access" or existing_fa
    has_critical_agy = bool(req.agy_tools and agy_tools.critical_groups(req.agy_tools))
    needs_total = is_fa or has_critical_agy
    double_ok = (bool(req.full_access_confirmed) if is_fa else True) and (
        bool(req.agy_tools_critical_confirmed) if has_critical_agy else True
    )
    remote_ctx = enforce_remote_session_permission(
        request,
        tenant,
        service.get_remote_device_service(),
        is_full_access=needs_total,
        require_operator_token=needs_total,
        double_confirmed=double_ok,
    )

    ensure_full_access_available(req.execution_mode, service)
    full_access_authorized = is_full_access_authorized(req.execution_mode, req.full_access_confirmed)
    prompt_context, image_paths = attachments_prompt_block(req, explicit_workspace=resolved_ws if remote else None)
    agy_groups, agy_audit = agy_tools_selection(req, tenant, explicit_workspace=resolved_ws if remote else None)
    mission_meta: dict[str, Any] = {
        "created_by": f"remote:{remote_ctx.device_id}" if remote_ctx else "api_client",
        "full_access_authorized_by_operator": full_access_authorized,
        "require_step_confirmation": bool(req.require_step_confirmation),
        **({"agy_tools_audit": agy_audit} if agy_audit else {}),
    }
    if remote_ctx is not None:
        mission_meta["remote_device_id"] = remote_ctx.device_id
        mission_meta["remote_device_name"] = remote_ctx.device_name
        mission_meta["remote_scope"] = remote_ctx.scope.value
        mission_meta["remote_transport"] = remote_ctx.transport
    try:
        meta = service.start_mission(
            workflow_id=req.workflow_id,
            goal=req.goal,
            session_id=req.session_id,
            chat_id=req.chat_id,
            agent_name=req.agent_name or "CodingAgent",
            execution_mode=req.execution_mode,
            workspace_root=resolved_ws,
            llm_provider=req.llm_provider or "simulator",
            llm_model=req.llm_model,
            reasoning_level=req.reasoning_level,
            reasoning_escalation=req.reasoning_escalation,
            facts_frame=req.facts_frame,
            api_key=req.api_key,
            base_url=req.base_url,
            supervisor=req.supervisor or "laya",
            decision_model=req.decision_model,
            max_steps=25 if req.max_steps is None else req.max_steps,
            step_delay_ms=900 if req.step_delay_ms is None else req.step_delay_ms,
            autonomous=bool(req.autonomous or req.allow_unattended_execution or full_access_authorized),
            allow_unattended_execution=bool(req.autonomous or req.allow_unattended_execution or full_access_authorized),
            llm_failure_policy=req.llm_failure_policy or "synthetic_fallback",
            chat_history=req.chat_history,
            prompt_context=prompt_context,
            image_paths=image_paths,
            agy_tools=agy_groups,
            metadata=mission_meta,
        )
    except MissionLimitError as exc:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if request is not None:
        request.state.audit_workspace = resolved_ws
        request.state.audit_execution_mode = req.execution_mode
        request.state.audit_session_id = str(meta["session_id"])

    if remote_ctx is not None and needs_total:
        emit_remote_full_access_activity(
            service,
            remote_ctx,
            session_id=str(meta["session_id"]),
            action="Inició misión Full Access" if is_fa else "Activó herramientas críticas agy",
            workspace=resolved_ws,
        )

    summary = service.get_session_summary(meta["session_id"])
    if not summary:
        raise HTTPException(status_code=500, detail="Error inicializando el resumen de la misión.")
    return APIResponse(data=SessionSummaryResponse(**summary))


@router.post("/{session_id}/pause", response_model=APIResponse[dict[str, Any]])
def pause_mission(
    session_id: str,
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[dict[str, Any]]:
    """Pausa temporalmente una misión en ejecución."""
    is_fa, ws = _session_is_full_access(service, session_id)
    remote_ctx = enforce_remote_session_permission(
        request, tenant, service.get_remote_device_service(), is_full_access=is_fa
    )
    ok = service.pause_mission(session_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Misión activa para sesión '{session_id}' no encontrada.")
    if request is not None:
        request.state.audit_workspace = ws
        request.state.audit_execution_mode = "full_access" if is_fa else None
        request.state.audit_session_id = session_id
    if remote_ctx is not None and is_fa:
        emit_remote_full_access_activity(service, remote_ctx, session_id=session_id, action="Pausó sesión Full Access", workspace=ws)
    return APIResponse(data={"session_id": session_id, "status": "Paused"})


@router.post("/{session_id}/resume", response_model=APIResponse[dict[str, Any]])
def resume_mission(
    session_id: str,
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[dict[str, Any]]:
    """Reanuda una misión pausada."""
    is_fa, ws = _session_is_full_access(service, session_id)
    remote_ctx = enforce_remote_session_permission(
        request, tenant, service.get_remote_device_service(), is_full_access=is_fa
    )
    ok = service.resume_mission(session_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Misión activa para sesión '{session_id}' no encontrada.")
    if request is not None:
        request.state.audit_workspace = ws
        request.state.audit_execution_mode = "full_access" if is_fa else None
        request.state.audit_session_id = session_id
    if remote_ctx is not None and is_fa:
        emit_remote_full_access_activity(service, remote_ctx, session_id=session_id, action="Reanudó sesión Full Access", workspace=ws)
    return APIResponse(data={"session_id": session_id, "status": "Resumed"})


@router.post("/{session_id}/stop", response_model=APIResponse[dict[str, Any]])
def stop_mission(
    session_id: str,
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[dict[str, Any]]:
    """Detiene definitivamente una misión en ejecución."""
    is_fa, ws = _session_is_full_access(service, session_id)
    remote_ctx = enforce_remote_session_permission(
        request, tenant, service.get_remote_device_service(), is_full_access=is_fa
    )
    ok = service.stop_mission(session_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Misión activa para sesión '{session_id}' no encontrada.")
    if request is not None:
        request.state.audit_workspace = ws
        request.state.audit_execution_mode = "full_access" if is_fa else None
        request.state.audit_session_id = session_id
    if remote_ctx is not None and is_fa:
        emit_remote_full_access_activity(service, remote_ctx, session_id=session_id, action="Detuvo sesión Full Access", workspace=ws)
    return APIResponse(data={"session_id": session_id, "status": "Stopped"})


@router.post("/{session_id}/rollback", response_model=APIResponse[dict[str, Any]])
def rollback_session(
    session_id: str,
    req: dict[str, Any] | None = None,
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[dict[str, Any]]:
    """Revierte la sesión a un checkpoint de estado seguro."""
    is_fa, ws = _session_is_full_access(service, session_id)
    remote_ctx = enforce_remote_session_permission(
        request,
        tenant,
        service.get_remote_device_service(),
        is_full_access=is_fa,
        require_operator_token=is_fa,
    )
    data = req or {}
    checkpoint_id = data.get("checkpoint_id")
    culprit_tool = data.get("culprit_tool")
    reason = data.get("reason", "Rollback formal por degradación de trayectoria")
    try:
        res = service.rollback_session(
            session_id,
            checkpoint_id=checkpoint_id,
            culprit_tool=culprit_tool,
            reason=reason,
        )
        if request is not None:
            request.state.audit_workspace = ws
            request.state.audit_execution_mode = "full_access" if is_fa else None
            request.state.audit_session_id = session_id
        if remote_ctx is not None and is_fa:
            emit_remote_full_access_activity(service, remote_ctx, session_id=session_id, action="Revirtió sesión Full Access", workspace=ws)
        return APIResponse(data=res)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e).strip("'")) from e
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e)) from e



@router.post("", response_model=APIResponse[SessionSummaryResponse], status_code=status.HTTP_201_CREATED)
def create_session(
    req: CreateSessionRequest,
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[SessionSummaryResponse]:
    """Crea una nueva sesión de supervisión para un agente autónomo."""
    remote = is_remote_caller(request, tenant)
    requested_ws = req.workspace_root or req.workspace
    resolved_ws = resolve_workspace_for_request(
        requested_ws,
        is_remote=remote,
        required_for_remote=True,
        require_known_always=bool(req.workspace and not req.workspace_root),
    )
    is_fa = (req.execution_mode or "").lower() == "full_access"
    remote_ctx = enforce_remote_session_permission(
        request,
        tenant,
        service.get_remote_device_service(),
        is_full_access=is_fa,
        require_operator_token=is_fa,
        double_confirmed=bool(req.full_access_confirmed) if is_fa else True,
    )

    ensure_full_access_available(req.execution_mode, service)
    metadata = dict(req.metadata or {})
    metadata["created_by"] = f"remote:{remote_ctx.device_id}" if remote_ctx else "api_client"
    if remote_ctx is not None:
        metadata["remote_device_id"] = remote_ctx.device_id
        metadata["remote_device_name"] = remote_ctx.device_name
        metadata["remote_scope"] = remote_ctx.scope.value
        metadata["remote_transport"] = remote_ctx.transport
        # Un cliente remoto nunca valida contra PRAXEON_OPERATOR_KEY ni PRAXEON_API_KEY locales (D10)
        metadata["full_access_authorized_by_operator"] = bool(is_fa and req.full_access_confirmed)
    else:
        # Un llamante HTTP untrusted no puede auto-aprobarse full_access autónomo sin verificar credencial de operador
        operator_token = metadata.get("operator_token") or metadata.get("operator_approval_token")
        expected_secret = os.environ.get("PRAXEON_OPERATOR_KEY") or os.environ.get("PRAXEON_API_KEY")
        token_ok = bool(
            operator_token and expected_secret and constant_time_equals(str(operator_token), str(expected_secret))
        )
        metadata["full_access_authorized_by_operator"] = bool(
            token_ok or is_full_access_authorized(req.execution_mode, req.full_access_confirmed)
        )
    metadata["require_step_confirmation"] = bool(req.require_step_confirmation)

    if req.confirmation_required_for_full_access is not None:
        metadata["confirmation_required_for_full_access"] = req.confirmation_required_for_full_access
    if req.allow_unattended_execution is not None:
        metadata["allow_unattended_execution"] = req.allow_unattended_execution
    if req.autonomous is not None:
        metadata["autonomous"] = req.autonomous
    if resolved_ws is not None:
        metadata["working_directory"] = resolved_ws
        metadata["workspace_root"] = resolved_ws
    if req.network_policy is not None:
        metadata["network_policy"] = req.network_policy
    if req.decision_model is not None:
        metadata["decision_model"] = req.decision_model
    if req.llm_config is not None:
        metadata["llm_config"] = req.llm_config

    meta = service.create_session(
        goal=req.goal,
        session_id=req.session_id,
        agent_name=req.agent_name or "CodingAgent",
        execution_mode=req.execution_mode,
        metadata=metadata,
    )
    if request is not None:
        request.state.audit_workspace = resolved_ws
        request.state.audit_execution_mode = req.execution_mode
        request.state.audit_session_id = str(meta["session_id"])
    if remote_ctx is not None and is_fa:
        emit_remote_full_access_activity(
            service,
            remote_ctx,
            session_id=str(meta["session_id"]),
            action="Creó sesión Full Access",
            workspace=resolved_ws,
        )
    summary = service.get_session_summary(meta["session_id"])
    if not summary:
        raise HTTPException(status_code=500, detail="Error inicializando el resumen de la sesión.")
    return APIResponse(data=SessionSummaryResponse(**summary))


@router.get("", response_model=APIResponse[list[SessionSummaryResponse]])
def list_sessions(
    workspace: str | None = None,
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[list[SessionSummaryResponse]]:
    """Devuelve la lista de sesiones registradas (opcionalmente filtradas por un workspace conocido sin mutar el escritorio)."""
    canonical_ws = resolve_workspace_for_request(
        workspace,
        is_remote=is_remote_caller(request, tenant),
        required_for_remote=False,
        require_known_always=bool(workspace),
    )
    summaries = service.list_sessions()
    if canonical_ws:
        summaries = [s for s in summaries if workspace_matches(s.get("workspace_root"), canonical_ws)]
    return APIResponse(data=[SessionSummaryResponse(**s) for s in summaries])


@router.get("/{session_id}", response_model=APIResponse[SessionSnapshotResponse])
@router.get("/{session_id}/snapshot", response_model=APIResponse[SessionSnapshotResponse])
def get_session_snapshot(
    session_id: str,
    service: RuntimeApplicationService = Depends(get_runtime_service),
) -> APIResponse[SessionSnapshotResponse]:
    """Obtiene el snapshot completo de una sesión junto con el árbol de decisiones derivado."""
    snapshot = service.get_session_snapshot(session_id)
    if not snapshot:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Sesión '{session_id}' no encontrada.")
    return APIResponse(data=SessionSnapshotResponse(**snapshot))


@router.post("/{session_id}/actions", response_model=APIResponse[DecisionResponse])
def propose_action(
    session_id: str,
    proposal: ProposeActionRequest,
    request: Request = None,  # type: ignore[assignment]
    service: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[DecisionResponse]:
    """Propone una acción para su evaluación formal a través del pipeline de supervisión."""
    is_fa, ws = _session_is_full_access(service, session_id)
    remote_ctx = enforce_remote_session_permission(
        request,
        tenant,
        service.get_remote_device_service(),
        is_full_access=is_fa,
        require_operator_token=is_fa,
    )
    try:
        decision_resp = service.propose_action(session_id, proposal)
        if request is not None:
            request.state.audit_workspace = ws
            request.state.audit_execution_mode = "full_access" if is_fa else None
            request.state.audit_session_id = session_id
        if remote_ctx is not None and is_fa:
            emit_remote_full_access_activity(
                service,
                remote_ctx,
                session_id=session_id,
                action="Propuso acción en sesión Full Access",
                workspace=ws,
            )
        return APIResponse(data=decision_resp)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Error en supervisión de la propuesta: {str(e)}",
        ) from e


@router.get("/{session_id}/decisions", response_model=APIResponse[list[dict[str, Any]]])
def list_session_decisions(
    session_id: str,
    service: RuntimeApplicationService = Depends(get_runtime_service),
) -> APIResponse[list[dict[str, Any]]]:
    """Lista las decisiones emitidas en el contexto de una sesión."""
    decisions = service.list_decisions_for_session(session_id)
    return APIResponse(data=decisions)


@router.delete("/{session_id}", response_model=APIResponse[dict[str, Any]], dependencies=[Depends(require_local_only)])
@router.delete("/{session_id}/", response_model=APIResponse[dict[str, Any]], dependencies=[Depends(require_local_only)])
@router.post("/{session_id}/delete", response_model=APIResponse[dict[str, Any]], dependencies=[Depends(require_local_only)])
def delete_session(
    session_id: str,
    service: RuntimeApplicationService = Depends(get_runtime_service),
) -> APIResponse[dict[str, Any]]:
    """Elimina permanentemente una sesión y todos sus registros asociados."""
    ok = service.delete_session(session_id)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sesión '{session_id}' no encontrada.",
        )
    return APIResponse(data={"session_id": session_id, "deleted": True})


@router.delete("", response_model=APIResponse[dict[str, Any]], dependencies=[Depends(require_local_only)])
@router.delete("/", response_model=APIResponse[dict[str, Any]], dependencies=[Depends(require_local_only)])
@router.post("/clear", response_model=APIResponse[dict[str, Any]], dependencies=[Depends(require_local_only)])
def clear_old_sessions(
    only_completed: bool = True,
    exclude_session_id: str | None = None,
    service: RuntimeApplicationService = Depends(get_runtime_service),
) -> APIResponse[dict[str, Any]]:
    """Purga sesiones antiguas para liberar espacio acumulado."""
    deleted_count = service.clear_old_sessions(
        only_completed=only_completed,
        exclude_session_id=exclude_session_id,
    )
    return APIResponse(data={"deleted_count": deleted_count})


@router.get("/{session_id}/context-stats", response_model=APIResponse[dict[str, Any]])
def get_session_context_stats(
    session_id: str,
    service: RuntimeApplicationService = Depends(get_runtime_service),
) -> APIResponse[dict[str, Any]]:
    """Retorna las métricas cuantitativas de context caching e invalidación para esta sesión."""
    session = service.get_session(session_id)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sesión '{session_id}' no encontrada.",
        )
    metrics = service.context_manager.get_metrics()
    reasoning_telemetry = service.get_session_reasoning_telemetry(session_id)
    return APIResponse(data={
        "session_id": session_id,
        "context_metrics": metrics,
        "reasoning_telemetry": reasoning_telemetry,
    })


@router.get("/{session_id}/export", response_model=APIResponse[dict[str, Any]])
def export_session(
    session_id: str,
    service: RuntimeApplicationService = Depends(get_runtime_service),
) -> APIResponse[dict[str, Any]]:
    """Exporta la sesión completa (resumen, árbol, eventos, decisiones, métricas de contexto y telemetría de razonamiento S1G-04)."""
    exported = service.export_session(session_id)
    if not exported:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sesión '{session_id}' no encontrada.",
        )
    return APIResponse(data=exported)



