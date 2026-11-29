"""Rutas REST para el Editor Visual y Motor de Orquestación de Workflows (praxeon/server/routes/workflows.py) (F6-04)."""

from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from praxeon.server.auth_deps import get_current_tenant
from praxeon.server.dependencies import RuntimeApplicationService, get_runtime_service
from praxeon.server.remote_policy import emit_remote_full_access_activity, enforce_remote_session_permission
from praxeon.server.services.auth_service import TenantContext
from praxeon.server.services.workflow_service import WorkflowService
from praxeon.server.schemas.common import APIResponse
from praxeon.workflows.editor_service import WorkflowEditorService
from praxeon.workflows.models import (
    EdgeCondition,
    NodeType,
    UIPosition,
)
import logging

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/workflows", tags=["Workflows"])
approvals_router = APIRouter(prefix="/v1/workflows", tags=["Workflows"])

# Instancia de fallback del servicio de editor
_editor_service = WorkflowEditorService()


def get_workflow_editor_service() -> WorkflowEditorService:
    try:
        from praxeon.server.dependencies import get_runtime_service
        svc = get_runtime_service()
        if svc and hasattr(svc, "get_workflow_editor_service"):
            return svc.get_workflow_editor_service()
    except Exception:
        logger.debug('Servicio de workflows no disponible; se usa uno local', exc_info=True)
    return _editor_service


class CreateWorkflowRequest(BaseModel):
    name: str = Field(description="Nombre del nuevo flujo")
    description: str = Field(default="", description="Descripción del flujo")
    workflow_id: str | None = None


class AddNodeRequest(BaseModel):
    name: str
    node_type: NodeType
    x: float = 300.0
    y: float = 250.0
    agent_id: str | None = None
    tool_name: str | None = None
    inputs: dict[str, Any] = Field(default_factory=dict)
    control_config: dict[str, Any] | None = None


class UpdateNodePositionRequest(BaseModel):
    x: float
    y: float


class UpdateNodeRequest(BaseModel):
    name: str | None = None
    node_type: NodeType | None = None
    agent_id: str | None = None
    tool_name: str | None = None
    inputs: dict[str, Any] | None = None
    control_config: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None


class ApproveNodeRequest(BaseModel):
    approved: bool = True
    comment: str = ""


class ResolveFailedNodeRequest(BaseModel):
    action: str  # retry | skip | abort



class ConnectNodesRequest(BaseModel):
    from_node: str
    to_node: str
    condition: EdgeCondition | None = None
    label: str = ""


class UpdateEdgeRequest(BaseModel):
    label: str | None = None
    condition: EdgeCondition | None = None


class StartExecutionRequest(BaseModel):
    variables: dict[str, Any] = Field(default_factory=dict)


class BacktrackRequest(BaseModel):
    target_node_id: str


@router.get("", response_model=APIResponse[list[dict[str, Any]]])
def list_workflows() -> APIResponse[list[dict[str, Any]]]:
    """Lista todos los flujos de trabajo registrados."""
    service = get_workflow_editor_service()
    return APIResponse(data=service.list_workflows())


@router.post("", response_model=APIResponse[dict[str, Any]])
def create_workflow(payload: CreateWorkflowRequest) -> APIResponse[dict[str, Any]]:
    """Crea un nuevo flujo de trabajo."""
    service = get_workflow_editor_service()
    wf = service.create_workflow(
        name=payload.name,
        description=payload.description,
        workflow_id=payload.workflow_id,
    )
    return APIResponse(data=wf.to_dict())


@router.get("/{workflow_id}", response_model=APIResponse[dict[str, Any]])
def get_workflow_detail(workflow_id: str) -> APIResponse[dict[str, Any]]:
    """Obtiene la definición canónica del workflow."""
    service = get_workflow_editor_service()
    wf = service.get_workflow(workflow_id)
    if not wf:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workflow '{workflow_id}' no encontrado.",
        )
    return APIResponse(data=wf.to_dict())


@router.post("/{workflow_id}/activate", response_model=APIResponse[dict[str, Any]])
def activate_workflow(workflow_id: str) -> APIResponse[dict[str, Any]]:
    """Activa el workflow: queda disponible para gobernar tareas lanzadas por el usuario."""
    return _set_active(workflow_id, True)


@router.post("/{workflow_id}/deactivate", response_model=APIResponse[dict[str, Any]])
def deactivate_workflow(workflow_id: str) -> APIResponse[dict[str, Any]]:
    """Desactiva el workflow: deja de ofrecerse para nuevas tareas (las en curso no se ven afectadas)."""
    return _set_active(workflow_id, False)


def _set_active(workflow_id: str, active: bool) -> APIResponse[dict[str, Any]]:
    try:
        wf = get_workflow_editor_service().set_workflow_active(workflow_id, active)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return APIResponse(data={"workflow_id": wf.workflow_id, "active": bool(wf.metadata.get("active", False))})


@router.post("/{workflow_id}/nodes", response_model=APIResponse[dict[str, Any]])
def add_node(workflow_id: str, payload: AddNodeRequest) -> APIResponse[dict[str, Any]]:
    """Añade un nodo al flujo de trabajo."""
    service = get_workflow_editor_service()
    try:
        node = service.add_node(
            workflow_id=workflow_id,
            name=payload.name,
            node_type=payload.node_type,
            position=UIPosition(x=payload.x, y=payload.y),
            agent_id=payload.agent_id,
            tool_name=payload.tool_name,
            inputs=payload.inputs,
            control_config=payload.control_config,
        )
        return APIResponse(data=node.model_dump(mode="json"))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.put("/{workflow_id}/nodes/{node_id}/position", response_model=APIResponse[dict[str, Any]])
def update_node_position(workflow_id: str, node_id: str, payload: UpdateNodePositionRequest) -> APIResponse[dict[str, Any]]:
    """Actualiza las coordenadas de un nodo en el lienzo tras arrastrar."""
    service = get_workflow_editor_service()
    try:
        updated = service.update_node_position(
            workflow_id=workflow_id,
            node_id=node_id,
            x=payload.x,
            y=payload.y,
        )
        return APIResponse(data=updated.model_dump(mode="json"))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.put("/{workflow_id}/nodes/{node_id}", response_model=APIResponse[dict[str, Any]])
def update_node(workflow_id: str, node_id: str, payload: UpdateNodeRequest) -> APIResponse[dict[str, Any]]:
    """Actualiza las propiedades de un nodo (nombre, agente asignado, tipo, herramienta, inputs, control_config)."""
    service = get_workflow_editor_service()
    try:
        updated = service.update_node(
            workflow_id=workflow_id,
            node_id=node_id,
            name=payload.name,
            node_type=payload.node_type,
            agent_id=payload.agent_id,
            tool_name=payload.tool_name,
            inputs=payload.inputs,
            control_config=payload.control_config,
            metadata=payload.metadata,
        )
        return APIResponse(data=updated.model_dump(mode="json"))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc



@router.delete("/{workflow_id}/nodes/{node_id}", response_model=APIResponse[dict[str, Any]])
def delete_node(workflow_id: str, node_id: str) -> APIResponse[dict[str, Any]]:
    """Elimina un nodo y sus aristas conectadas."""
    service = get_workflow_editor_service()
    try:
        ok = service.remove_node(workflow_id, node_id)
        if not ok:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Nodo no encontrado.")
        return APIResponse(data={"deleted": True, "node_id": node_id})
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/{workflow_id}/edges", response_model=APIResponse[dict[str, Any]])
def connect_nodes(workflow_id: str, payload: ConnectNodesRequest) -> APIResponse[dict[str, Any]]:
    """Crea una arista dirigida entre dos nodos."""
    service = get_workflow_editor_service()
    try:
        edge = service.connect_nodes(
            workflow_id=workflow_id,
            from_node=payload.from_node,
            to_node=payload.to_node,
            condition=payload.condition,
            label=payload.label,
        )
        return APIResponse(data=edge.model_dump(mode="json"))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.put("/{workflow_id}/edges/{edge_id}", response_model=APIResponse[dict[str, Any]])
def update_edge(workflow_id: str, edge_id: str, payload: UpdateEdgeRequest) -> APIResponse[dict[str, Any]]:
    """Actualiza una arista existente (etiqueta, condición lógica de transición/unión)."""
    service = get_workflow_editor_service()
    try:
        edge = service.update_edge(
            workflow_id=workflow_id,
            edge_id=edge_id,
            label=payload.label,
            condition=payload.condition,
        )
        return APIResponse(data=edge.model_dump(mode="json"))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/{workflow_id}/edges/{edge_id}", response_model=APIResponse[dict[str, Any]])
def delete_edge(workflow_id: str, edge_id: str) -> APIResponse[dict[str, Any]]:
    """Elimina una conexión existente."""
    service = get_workflow_editor_service()
    ok = service.disconnect_nodes(workflow_id, edge_id)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Arista no encontrada.")
    return APIResponse(data={"deleted": True, "edge_id": edge_id})


@router.post("/{workflow_id}/validate", response_model=APIResponse[dict[str, Any]])
def validate_workflow(workflow_id: str) -> APIResponse[dict[str, Any]]:
    """Verifica si el grafo es un DAG válido y no contiene ciclos ni nodos huérfanos."""
    service = get_workflow_editor_service()
    wf = service.get_workflow(workflow_id)
    if not wf:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow no encontrado.")
    errors = wf.validate_graph()
    order = wf.topological_sort() if not errors else []
    return APIResponse(data={"is_valid": len(errors) == 0, "errors": errors, "warnings": wf.lint_graph(), "topological_order": order})


@router.post("/{workflow_id}/execute", response_model=APIResponse[dict[str, Any]])
def execute_workflow(workflow_id: str, max_steps: int = Query(100, ge=1, le=1000)) -> APIResponse[dict[str, Any]]:
    """Ejecuta el flujo de trabajo supervisado por gobernanza física."""
    service = get_workflow_editor_service()
    try:
        result = service.execute_workflow(workflow_id=workflow_id, max_steps=max_steps)
        return APIResponse(data=result)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/{workflow_id}/step", response_model=APIResponse[dict[str, Any]])
def step_workflow(workflow_id: str) -> APIResponse[dict[str, Any]]:
    """Avanza un paso en el workflow."""
    service = get_workflow_editor_service()
    try:
        step_result = service.step_workflow(workflow_id)
        return APIResponse(data=step_result)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/{workflow_id}/backtrack", response_model=APIResponse[dict[str, Any]])
def backtrack_workflow(workflow_id: str, payload: BacktrackRequest) -> APIResponse[dict[str, Any]]:
    """Aplica retroceso determinista hacia un nodo objetivo."""
    service = get_workflow_editor_service()
    try:
        res = service.backtrack_workflow(workflow_id, payload.target_node_id)
        return APIResponse(data=res)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/{workflow_id}/reset", response_model=APIResponse[dict[str, Any]])
def reset_workflow(workflow_id: str) -> APIResponse[dict[str, Any]]:
    """Reinicia la ejecución del workflow a IDLE."""
    service = get_workflow_editor_service()
    service.reset_execution(workflow_id)
    return APIResponse(data={"reset": True, "workflow_id": workflow_id})


@router.post("/{workflow_id}/nodes/{node_id}/approve", response_model=APIResponse[dict[str, Any]])
def approve_workflow_node(
    workflow_id: str,
    node_id: str,
    payload: ApproveNodeRequest,
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[dict[str, Any]]:
    """Aprueba o rechaza la ejecución de un nodo en estado WAITING_APPROVAL."""
    service = get_workflow_editor_service()
    try:
        res = service.approve_node(
            workflow_id=workflow_id,
            node_id=node_id,
            approved=payload.approved,
            comment=payload.comment,
            approver_id=tenant.user_id,
        )
        return APIResponse(data=res)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


def _workflow_service() -> WorkflowService:
    from praxeon.server.dependencies import get_runtime_service
    return get_runtime_service().get_workflow_service()


@router.post("/{workflow_id}/executions", response_model=APIResponse[dict[str, Any]])
def start_execution(workflow_id: str, payload: StartExecutionRequest | None = None) -> APIResponse[dict[str, Any]]:
    """Inicia una ejecución independiente (un motor por ejecución) gestionada por el scheduler."""
    execution = _workflow_service().run_workflow_execution(
        workflow_id, initial_variables=(payload.variables if payload else None)
    )
    if execution is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Workflow '{workflow_id}' no encontrado.")
    return APIResponse(data=execution.to_dict())


@router.get("/executions/{execution_id}", response_model=APIResponse[dict[str, Any]])
def get_execution(execution_id: str) -> APIResponse[dict[str, Any]]:
    """Estado actual (o final persistido) de una ejecución."""
    svc = _workflow_service()
    engine = svc.scheduler.get_active_engines().get(execution_id)
    execution = engine.get_execution() if engine else svc.get_execution(execution_id)
    if execution is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ejecución no encontrada.")
    return APIResponse(data=execution.to_dict())


@router.post("/executions/{execution_id}/cancel", response_model=APIResponse[dict[str, Any]])
def cancel_execution(execution_id: str) -> APIResponse[dict[str, Any]]:
    """Cancela una ejecución activa."""
    execution = _workflow_service().cancel_execution(execution_id)
    if execution is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ejecución no encontrada.")
    return APIResponse(data=execution.to_dict())


def _execution_is_full_access(runtime: RuntimeApplicationService, execution_id: str) -> tuple[bool, str | None, str | None]:
    svc = runtime.get_workflow_service()
    engine = svc.scheduler.get_active_engines().get(execution_id)
    execution = engine.get_execution() if engine else svc.get_execution(execution_id)
    if execution is None:
        return False, None, None
    variables = getattr(execution, "variables", None) or {}
    meta = getattr(execution, "metadata", None) or {}
    sid = variables.get("session_id") or meta.get("session_id")
    mode = str(variables.get("execution_mode") or meta.get("execution_mode") or "").lower()
    ws = variables.get("workspace_root") or meta.get("workspace_root")
    if sid:
        sess = runtime.get_session(str(sid))
        if sess:
            raw_meta = sess.get("metadata")
            s_meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
            mode = str(sess.get("execution_mode") or s_meta.get("execution_mode") or mode).lower()
            ws = s_meta.get("workspace_root") or s_meta.get("working_directory") or ws
    return mode == "full_access", (str(sid) if sid else None), (str(ws) if ws else None)


@approvals_router.post("/executions/{execution_id}/nodes/{node_id}/approve", response_model=APIResponse[dict[str, Any]])
def approve_execution_node(
    execution_id: str,
    node_id: str,
    payload: ApproveNodeRequest,
    request: Request = None,  # type: ignore[assignment]
    runtime: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[dict[str, Any]]:
    """Aprueba o rechaza un nodo en espera de una ejecución activa."""
    is_fa, sid, ws = _execution_is_full_access(runtime, execution_id)
    remote_ctx = enforce_remote_session_permission(
        request,
        tenant,
        runtime.get_remote_device_service(),
        is_full_access=is_fa,
        require_operator_token=bool(is_fa and payload.approved),
    )
    ok = runtime.get_workflow_service().approve_execution_node(
        execution_id, node_id, payload.approved, payload.comment, approver_id=tenant.user_id
    )
    if ok is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ejecución no activa.")
    if remote_ctx is not None and is_fa:
        verb = "Aprobó nodo de workflow Full Access" if payload.approved else "Rechazó nodo de workflow Full Access"
        emit_remote_full_access_activity(runtime, remote_ctx, session_id=sid or execution_id, action=verb, workspace=ws)
    return APIResponse(data={"success": ok, "execution_id": execution_id, "node_id": node_id})


@approvals_router.post("/executions/{execution_id}/nodes/{node_id}/resolve", response_model=APIResponse[dict[str, Any]])
def resolve_failed_node(
    execution_id: str,
    node_id: str,
    payload: ResolveFailedNodeRequest,
    request: Request = None,  # type: ignore[assignment]
    runtime: RuntimeApplicationService = Depends(get_runtime_service),
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[dict[str, Any]]:
    """Decide qué hacer con un nodo fallido de una misión con workflow: retry | skip | abort."""
    is_fa, sid, ws = _execution_is_full_access(runtime, execution_id)
    remote_ctx = enforce_remote_session_permission(
        request,
        tenant,
        runtime.get_remote_device_service(),
        is_full_access=is_fa,
        require_operator_token=bool(is_fa and payload.action != "abort"),
    )
    try:
        ok = runtime.get_workflow_service().resolve_failed_node(execution_id, node_id, payload.action)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if ok is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ejecución no activa.")
    if not ok:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="El nodo no está esperando una decisión.")
    if remote_ctx is not None and is_fa:
        emit_remote_full_access_activity(
            runtime,
            remote_ctx,
            session_id=sid or execution_id,
            action=f"Resolvió nodo fallido Full Access ({payload.action})",
            workspace=ws,
        )
    return APIResponse(data={"execution_id": execution_id, "node_id": node_id, "action": payload.action})


@router.get("/templates/canonical", response_model=APIResponse[list[dict[str, Any]]])
def list_canonical_templates() -> APIResponse[list[dict[str, Any]]]:
    """Lista las plantillas canónicas de flujos de trabajo multiagente."""
    service = get_workflow_editor_service()
    return APIResponse(data=service.list_templates())


@router.post("/templates/{template_key}/instantiate", response_model=APIResponse[dict[str, Any]])
def instantiate_canonical_template(template_key: str, name: str | None = None) -> APIResponse[dict[str, Any]]:
    """Crea un nuevo workflow a partir de una plantilla canónica."""
    service = get_workflow_editor_service()
    try:
        wf = service.instantiate_template(template_key=template_key, name=name)
        return APIResponse(data=wf.to_dict())
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
