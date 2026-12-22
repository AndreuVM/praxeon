"""API REST de la terminal integrada (praxeon/server/routes/terminal.py, RQ-013, plan §3).

Es una herramienta del OPERADOR en el escritorio local, no del agente (D1): el router se registra con `require_local_only` y un
`Origin` de loopback obligatorio, y nada de aquí emite eventos al bus de las misiones.

El cliente solo decide DÓNDE (workspace conocido y carpeta dentro de él) y CON QUÉ shell (un id de `GET /v1/terminal/shells`,
nunca un ejecutable ni argumentos: un campo desconocido en el cuerpo es un `422`). El flujo interactivo va por el WebSocket de
`praxeon.server.terminal_ws`, con un ticket de un solo uso ligado a la terminal que se pide en `POST /{id}/ticket`.

Los errores del dominio responden `{"detail": "<mensaje>", "code": "<código estable>"}` (`detail` sigue siendo una cadena, como en
el resto de la API; la interfaz decide la acción por `code`).
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from praxeon.runtime.terminal import TerminalManager
from praxeon.runtime.terminal.errors import (
    PtyUnavailableError,
    TerminalDisabledError,
    TerminalError,
    TerminalLimitError,
    TerminalNotFoundError,
    TerminalPathError,
    TerminalShellError,
    TerminalWorkspaceError,
)
from praxeon.server.dependencies import RuntimeApplicationService, get_runtime_service
from praxeon.server.schemas.common import APIResponse
from praxeon.server.terminal_guard import TICKET_TTL_SECONDS, terminal_ticket_scope
from praxeon.server.websocket import issue_ws_ticket

router = APIRouter(prefix="/v1/terminal", tags=["Terminal"])

_STATUS_BY_CODE: dict[str, int] = {
    TerminalDisabledError.code: status.HTTP_403_FORBIDDEN,
    PtyUnavailableError.code: status.HTTP_503_SERVICE_UNAVAILABLE,
    TerminalLimitError.code: status.HTTP_429_TOO_MANY_REQUESTS,
    TerminalNotFoundError.code: status.HTTP_404_NOT_FOUND,
    TerminalPathError.code: status.HTTP_400_BAD_REQUEST,
    TerminalWorkspaceError.code: status.HTTP_400_BAD_REQUEST,
    TerminalShellError.code: status.HTTP_400_BAD_REQUEST,
}


class TerminalCreateRequest(BaseModel):
    """Lo único que decide el cliente al abrir una terminal. Cualquier otro campo (`argv`, `env`, `command`…) se rechaza."""

    model_config = ConfigDict(extra="forbid")

    workspace: str | None = Field(default=None, max_length=4096, description="Workspace conocido; por defecto, el activo.")
    cwd: str | None = Field(default=None, max_length=4096, description="Carpeta inicial, relativa al workspace.")
    shell_id: str | None = Field(default=None, max_length=32, description="Id de una shell detectada (`GET /v1/terminal/shells`).")
    cols: int = Field(default=80, ge=1, le=1000, description="Columnas iniciales (el servidor las acota).")
    rows: int = Field(default=24, ge=1, le=1000, description="Filas iniciales (el servidor las acota).")


def _terminals(service: RuntimeApplicationService = Depends(get_runtime_service)) -> TerminalManager:
    return service.terminal_manager


def _error_response(exc: TerminalError) -> JSONResponse:
    code = getattr(exc, "code", TerminalError.code)
    return JSONResponse(
        status_code=_STATUS_BY_CODE.get(code, status.HTTP_500_INTERNAL_SERVER_ERROR),
        content={"detail": str(exc), "code": code},
    )


@router.get("/shells", response_model=APIResponse[dict[str, Any]])
def terminal_capabilities(terminals: TerminalManager = Depends(_terminals)) -> APIResponse[dict[str, Any]]:
    """Qué ofrece este equipo: si la función está activa, si hay pseudoterminal real, las shells detectadas y el límite.

    Responde siempre `200` (también con la terminal desactivada o sin pseudoterminal) para que la interfaz explique el motivo.
    """
    return APIResponse(data=terminals.capabilities())


@router.get("", response_model=APIResponse[list[dict[str, Any]]])
def list_terminals(
    workspace: str | None = Query(default=None, max_length=4096, description="Solo las terminales de este workspace."),
    terminals: TerminalManager = Depends(_terminals),
) -> APIResponse[list[dict[str, Any]]]:
    """Las terminales abiertas (y las terminadas hace poco), de la más antigua a la más reciente. Nunca incluye su salida."""
    return APIResponse(data=[info.to_dict() for info in terminals.list_terminals(workspace)])


@router.post("", status_code=status.HTTP_201_CREATED, response_model=APIResponse[dict[str, Any]])
def create_terminal(body: TerminalCreateRequest, terminals: TerminalManager = Depends(_terminals)) -> Any:
    """Abre una terminal nueva: una shell real en un pseudoterminal, con la carpeta inicial dentro del workspace."""
    try:
        session = terminals.create(workspace=body.workspace, cwd=body.cwd, shell=body.shell_id, cols=body.cols, rows=body.rows)
    except TerminalError as exc:
        return _error_response(exc)
    return APIResponse(data=session.info().to_dict())


@router.delete("/{terminal_id}", response_model=APIResponse[dict[str, Any]])
def close_terminal(terminal_id: str, terminals: TerminalManager = Depends(_terminals)) -> Any:
    """Cierra la terminal: termina la shell y todos sus procesos. Después deja de existir."""
    try:
        info = terminals.close(terminal_id)
    except TerminalError as exc:
        return _error_response(exc)
    return APIResponse(data=info.to_dict())


@router.post("/{terminal_id}/ticket", response_model=APIResponse[dict[str, Any]])
async def create_terminal_ticket(terminal_id: str, terminals: TerminalManager = Depends(_terminals)) -> Any:
    """Ticket de un solo uso (30 s) para conectar el WebSocket de ESTA terminal; la clave de la API nunca va en la URL."""
    if not terminals.is_enabled():
        return _error_response(TerminalDisabledError("La terminal integrada está desactivada (PRAXEON_TERMINAL=0)."))
    try:
        # `get_session` toma el candado del gestor, que `create` mantiene mientras lanza el proceso: fuera del bucle de eventos
        await asyncio.to_thread(terminals.get_session, terminal_id)
    except TerminalError as exc:
        return _error_response(exc)
    ticket = await issue_ws_ticket(terminal_ticket_scope(terminal_id), ttl_seconds=TICKET_TTL_SECONDS, device_id=None, is_remote=False)
    return APIResponse(data={"ticket": ticket, "terminal_id": terminal_id, "expires_in": int(TICKET_TTL_SECONDS)})
