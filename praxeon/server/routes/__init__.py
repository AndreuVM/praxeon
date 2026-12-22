"""Registro consolidado de routers de la API REST de PRAXEON 1.0."""

from fastapi import APIRouter, Depends

from praxeon.server.auth_deps import require_route_permission
from praxeon.server.remote_policy import require_local_only
from praxeon.server.services.auth_service import Permission as P
from praxeon.server.terminal_guard import require_loopback_origin
from praxeon.server.routes.agents import router as agents_router
from praxeon.server.routes.approval_rules import router as approval_rules_router
from praxeon.server.routes.auth import auth_router
from praxeon.server.routes.chats import router as chats_router
from praxeon.server.routes.decisions import router as decisions_router
from praxeon.server.routes.events import router as events_router
from praxeon.server.routes.health import router as health_router
from praxeon.server.routes.mcp import router as mcp_router
from praxeon.server.routes.metrics import router as metrics_router
from praxeon.server.routes.praxis import router as praxis_router
from praxeon.server.routes.providers import router as providers_router
from praxeon.server.routes.remote import router as remote_router
from praxeon.server.routes.sessions import router as sessions_router
from praxeon.server.routes.skills import router as skills_router
from praxeon.server.routes.terminal import router as terminal_router
from praxeon.server.routes.web import router as web_router
from praxeon.server.routes.workflows import approvals_router as workflow_approvals_router
from praxeon.server.routes.workflows import router as workflows_router
from praxeon.server.routes.workspace import attachments_router as workspace_attachments_router
from praxeon.server.routes.workspace import router as workspace_router

api_router = APIRouter()
api_router.include_router(auth_router)
api_router.include_router(remote_router)
api_router.include_router(sessions_router, dependencies=[Depends(require_route_permission(P.SESSION_READ, P.SESSION_EXECUTE))])
api_router.include_router(chats_router, dependencies=[Depends(require_route_permission(P.SESSION_READ, P.SESSION_EXECUTE))])
api_router.include_router(agents_router, dependencies=[Depends(require_route_permission(P.AGENT_READ, P.AGENT_WRITE))])
api_router.include_router(decisions_router, dependencies=[Depends(require_route_permission(P.SESSION_READ, P.SESSION_EXECUTE))])
api_router.include_router(approval_rules_router, dependencies=[Depends(require_route_permission(P.SESSION_READ, P.SESSION_EXECUTE))])
api_router.include_router(praxis_router, dependencies=[Depends(require_route_permission(P.SESSION_READ, P.SESSION_EXECUTE))])
api_router.include_router(events_router, dependencies=[Depends(require_route_permission(P.SESSION_READ, P.SESSION_EXECUTE))])
api_router.include_router(health_router)
api_router.include_router(metrics_router, dependencies=[Depends(require_route_permission(P.METRICS_READ, P.ADMIN_SETTINGS))])
api_router.include_router(providers_router, dependencies=[Depends(require_route_permission(P.AGENT_READ, P.SESSION_EXECUTE))])
api_router.include_router(workflow_approvals_router, dependencies=[Depends(require_route_permission(P.WORKFLOW_READ, P.SESSION_EXECUTE))])
api_router.include_router(workflows_router, dependencies=[Depends(require_route_permission(P.WORKFLOW_READ, P.WORKFLOW_WRITE))])
api_router.include_router(mcp_router, dependencies=[Depends(require_route_permission(P.ADMIN_SETTINGS, P.ADMIN_SETTINGS)), Depends(require_local_only)])
api_router.include_router(skills_router, dependencies=[Depends(require_route_permission(P.ADMIN_SETTINGS, P.ADMIN_SETTINGS)), Depends(require_local_only)])
api_router.include_router(web_router, dependencies=[Depends(require_route_permission(P.ADMIN_SETTINGS, P.ADMIN_SETTINGS)), Depends(require_local_only)])
# Terminal integrada (RQ-013): solo el escritorio local, con permiso de administración y un Origin de loopback. El WebSocket
# (`praxeon.server.terminal_ws`) se registra aparte en `create_app` y aplica las mismas barreras antes de aceptar.
api_router.include_router(
    terminal_router,
    dependencies=[
        Depends(require_route_permission(P.ADMIN_SETTINGS, P.ADMIN_SETTINGS)),
        Depends(require_local_only),
        Depends(require_loopback_origin),
    ],
)
api_router.include_router(workspace_attachments_router, dependencies=[Depends(require_route_permission(P.SESSION_READ, P.SESSION_EXECUTE))])
api_router.include_router(workspace_router, dependencies=[Depends(require_route_permission(P.SESSION_READ, P.ADMIN_SETTINGS))])



__all__ = ["api_router"]
