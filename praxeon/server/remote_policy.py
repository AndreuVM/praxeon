"""Política centralizada de acceso remoto: matriz de rutas, workspace explícito y controles Full Access D10 (AR-03 · RM-002).

Aplica de forma uniforme las reglas de `docs/seguridad/acceso-remoto.md` (§5.2 y §5.3) tanto para clientes VPN/túnel
como para dispositivos conectados a través del conector ASGI en proceso (`scope["praxeon.remote"]`):
- Bloqueo `403` incondicional a rutas reservadas al escritorio local (explorar/sondear disco, mutar workspaces,
  editor de archivos, borrado de sesiones, administración de MCP/skills/web y terminal integrada `/v1/terminal*`; el
  WebSocket de esta última aplica las mismas reglas y se cierra con `1008`).
- Validación de `workspace` / `workspace_root` explícito contra los workspaces conocidos sin mutar el del escritorio.
- Controles D10 para Full Access y grupos críticos de `agy_tools`: alcance `total`, doble confirmación, token de
  operador remoto (`X-Remote-Operator-Token`, jamás intercambiable con claves locales) y aviso inmediato del SO en el
  escritorio vía `EventType.REMOTE_FULL_ACCESS_ACTIVITY`.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from fastapi import Depends, HTTPException, Request, status

from praxeon import workspace_store
from praxeon.domain.events import EventType
from praxeon.server.auth_deps import (
    REMOTE_PAUSED_DETAIL,
    get_current_tenant,
    get_remote_context,
    is_local_request,
)
from praxeon.server.services.auth_service import TenantContext
from praxeon.server.services.remote_devices import (
    RemoteDeviceContext,
    RemoteDeviceService,
)

logger = logging.getLogger("praxeon.server.remote_policy")

REMOTE_OPERATOR_HEADER = "X-Remote-Operator-Token"


def is_remote_caller(request: Request | None, tenant: TenantContext | None = None) -> bool:
    """True si la petición proviene de un dispositivo emparejado, del conector ASGI o de un host no local."""
    if tenant is not None and tenant.metadata.get("remote") is True:
        return True
    if request is None:
        return False
    if get_remote_context(request) is not None:
        return True
    return not is_local_request(request)


def require_local_only(
    request: Request,
    tenant: TenantContext = Depends(get_current_tenant),
) -> TenantContext:
    """Dependencia FastAPI: rechaza con `403` cualquier petición que no provenga del escritorio local."""
    if is_remote_caller(request, tenant):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Esta ruta está denegada a clientes remotos y solo se permite desde el escritorio local.",
        )
    return tenant


def extract_remote_operator_token(
    request: Request | None,
    explicit_token: str | None = None,
) -> str | None:
    """Extrae únicamente el token de operador remoto dedicado (`X-Remote-Operator-Token` o campo explícito).

    Nunca reutiliza `X-API-Key`, `Authorization: Bearer` ni `X-Operator-Token` local (cierra la brecha D10).
    """
    if explicit_token and explicit_token.strip():
        return explicit_token.strip()
    if request is None:
        return None
    hdr = request.headers.get(REMOTE_OPERATOR_HEADER)
    return hdr.strip() if hdr and hdr.strip() else None


def resolve_workspace_for_request(
    requested: str | None,
    *,
    is_remote: bool,
    required_for_remote: bool = False,
    require_known_always: bool = False,
) -> str | None:
    """Valida el workspace explícito de la petición sin mutar nunca el workspace activo del escritorio.

    - Para clientes remotos (o si `require_known_always=True`), la ruta debe existir y pertenecer a los
      workspaces conocidos de `workspace_store` (`403` si no es conocida, `400` si no es carpeta válida).
    - Si `is_remote` y `required_for_remote`, la ausencia de workspace devuelve `400`.
    """
    raw = (requested or "").strip()
    if not raw:
        if is_remote and required_for_remote:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Las peticiones remotas deben indicar explícitamente un workspace conocido en 'workspace_root'.",
            )
        return None

    if is_remote or require_known_always:
        try:
            return workspace_store.resolve_known_workspace(raw)
        except PermissionError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return raw


def workspace_matches(session_workspace: str | None, canonical_workspace: str) -> bool:
    """Compara de forma normalizada y tolerante a symlinks/mayúsculas si una sesión pertenece a un workspace."""
    if not session_workspace:
        return False
    try:
        a = os.path.normcase(os.path.realpath(session_workspace))
        b = os.path.normcase(os.path.realpath(canonical_workspace))
        return a == b
    except OSError:
        return os.path.normcase(os.path.abspath(session_workspace)) == os.path.normcase(os.path.abspath(canonical_workspace))


def enforce_remote_session_permission(
    request: Request | None,
    tenant: TenantContext | None,
    remote_devices: RemoteDeviceService,
    *,
    is_full_access: bool,
    require_operator_token: bool = False,
    double_confirmed: bool = True,
    explicit_operator_token: str | None = None,
) -> RemoteDeviceContext | None:
    """Valida el alcance del dispositivo remoto y los controles D10 de Full Access.

    Devuelve `None` si el llamante es el escritorio local; devuelve el `RemoteDeviceContext` verificado si es remoto.
    """
    if not is_remote_caller(request, tenant):
        return None

    if remote_devices.is_paused:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=REMOTE_PAUSED_DETAIL)

    ctx = get_remote_context(request)
    if ctx is None and tenant is not None:
        meta_ctx = tenant.metadata.get("remote_context")
        if isinstance(meta_ctx, RemoteDeviceContext):
            ctx = meta_ctx

    if ctx is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Esta operación remota exige autenticarse con un dispositivo emparejado.",
        )

    if not ctx.scope.allows_write():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="El dispositivo remoto tiene alcance 'ver' (solo lectura).",
        )

    if is_full_access:
        if not ctx.scope.allows_full_access():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Las acciones en Full Access o con herramientas críticas requieren un dispositivo con alcance 'total'.",
            )
        if not double_confirmed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Full Access remoto exige doble confirmación explícita del operador (full_access_confirmed=true).",
            )
        if require_operator_token:
            op_tok = extract_remote_operator_token(request, explicit_operator_token)
            if not remote_devices.verify_remote_operator_token(ctx.device_id, op_tok):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Token de operador remoto ausente o inválido (use la cabecera 'X-Remote-Operator-Token'; no se aceptan claves locales).",
                )

    return ctx


def emit_remote_full_access_activity(
    service: Any,
    ctx: RemoteDeviceContext,
    *,
    session_id: str,
    action: str,
    workspace: str | None = None,
    detail: str | None = None,
) -> None:
    """Emite `remote.full_access_activity` en el bus para disparar el aviso inmediato del SO en el escritorio (D10)."""
    event_bus = getattr(service, "event_bus", None)
    if event_bus is None:
        return
    try:
        event_bus.emit(
            session_id=session_id,
            event_type=EventType.REMOTE_FULL_ACCESS_ACTIVITY,
            payload={
                "device_id": ctx.device_id,
                "device_name": ctx.device_name,
                "scope": ctx.scope.value,
                "transport": ctx.transport,
                "action": action,
                "workspace": workspace,
                "detail": detail,
            },
        )
    except Exception:  # noqa: BLE001 - el aviso de escritorio no debe impedir registrar ni responder en curso
        logger.warning("No se pudo emitir evento de aviso Full Access remoto para sesión %s", session_id, exc_info=True)


__all__ = [
    "REMOTE_OPERATOR_HEADER",
    "emit_remote_full_access_activity",
    "enforce_remote_session_permission",
    "extract_remote_operator_token",
    "is_remote_caller",
    "require_local_only",
    "resolve_workspace_for_request",
    "workspace_matches",
]
