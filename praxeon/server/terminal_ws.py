"""Canal WebSocket de la terminal integrada (praxeon/server/terminal_ws.py, RQ-013, plan §3 y §5).

`/v1/terminal/{id}/stream?ticket=<ticket>` es el único camino interactivo a una shell. Se comprueba SIEMPRE y en este orden,
también con el perfil `dev` y sin API key (una shell no admite «fail-open»); cada rechazo cierra con `1008` antes de aceptar:

0. El ticket se GASTA al presentarlo, valga o no la conexión: un ticket que ha pasado por un rechazo no se puede reintentar
   desde otro contexto (otro Origin, otro host…).
1. Solo el escritorio local: sin contexto de dispositivo remoto, sin JWT de dispositivo, sin cabeceras de proxy inverso y con
   el peer en loopback. Un intento remoto queda en `remote_audit.jsonl` (sin credenciales ni contenido).
2. `Origin` de loopback (ver `terminal_guard`): una web de otro sitio no puede conectar con el servidor local.
3. La función está activa (`PRAXEON_TERMINAL`).
4. Ticket de un solo uso, ligado a ESTA terminal y emitido a un cliente local (`POST /v1/terminal/{id}/ticket`). La clave de la
   API no se acepta aquí, ni en la URL ni en cabeceras: el ticket es la única credencial del canal.
5. La terminal existe (si no, se cierra con `4404`).

Protocolo (la salida son bytes de la shell tal cual, sin interpretar):

- servidor → cliente, binario: salida de la shell. Al conectar llega primero lo que hay en el búfer de reenganche.
- servidor → cliente, texto JSON: `ready` (terminal, si este cliente escribe y si la repetición empieza a mitad del flujo),
  `skipped` (bytes que el cliente no recibió por ir lento), `writer` (cambió quién teclea), `exit` (código; ya se envió toda la
  salida y el servidor cierra) y `pong`.
- cliente → servidor, binario: teclas o texto pegado (máximo 64 KB por marco; mayor ⇒ cierre `1009`).
- cliente → servidor, texto JSON: `resize` (`cols`, `rows`), `claim` (pide el teclado) y `ping`.

Solo escribe un cliente a la vez (el último en conectar o en pedir el teclado); los demás ven la salida y su entrada se ignora.
Cerrar el socket NO mata la terminal: sigue viva en el servidor hasta `DELETE /v1/terminal/{id}` o hasta cerrar la aplicación.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
from typing import Any, TypeGuard

from fastapi import APIRouter, WebSocket
from starlette.status import WS_1000_NORMAL_CLOSURE, WS_1008_POLICY_VIOLATION, WS_1009_MESSAGE_TOO_BIG
from starlette.websockets import WebSocketDisconnect

from praxeon.runtime.terminal.errors import TerminalNotFoundError
from praxeon.runtime.terminal.manager import MAX_INPUT_FRAME, TerminalSession
from praxeon.server.auth_deps import get_injected_remote_context, is_local_request
from praxeon.server.dependencies import RuntimeApplicationService
from praxeon.server.services.auth_service import AuthService
from praxeon.server.services.remote_devices import RemoteDeviceContext, is_remote_jwt
from praxeon.server.terminal_guard import is_loopback_origin, terminal_ticket_scope
from praxeon.server.websocket import _runtime_service_for_ws, consume_ws_ticket_info

logger = logging.getLogger("praxeon.server.terminal")

terminal_ws_router = APIRouter()

WS_CLOSE_TERMINAL_GONE = 4404   # la terminal no existe o ya se cerró (el cliente no debe reintentar con el mismo id)
MAX_CONTROL_FRAME = 4096        # un marco JSON de control (resize, claim, ping) cabe en muy poco
MAX_TERMINAL_SIZE = 10_000      # tope de cordura de `resize`; el gestor acota después a lo razonable
PUMP_WAIT_SECONDS = 2.0         # tope de espera a nueva salida; revisar el estado cada tanto cubre un aviso que llegue justo antes


class _Sender:
    """Serializa los envíos de un WebSocket: la salida y los avisos salen de tareas distintas."""

    def __init__(self, websocket: WebSocket) -> None:
        self._websocket = websocket
        self._lock = asyncio.Lock()

    async def text(self, payload: dict[str, Any]) -> None:
        async with self._lock:
            await self._websocket.send_text(json.dumps(payload, separators=(",", ":")))

    async def binary(self, data: bytes) -> None:
        async with self._lock:
            await self._websocket.send_bytes(data)


class _Client:
    """El turno de escritura de esta conexión (cambia si vuelve a pedir el teclado)."""

    def __init__(self, token: int) -> None:
        self.token = token


def _audit_denied(service: RuntimeApplicationService, terminal_id: str, injected: RemoteDeviceContext | None) -> None:
    """Anota un intento remoto en el registro de auditoría remota (método `WS`, sin credenciales ni contenido)."""
    try:
        service.get_remote_security_guard().audit.record(
            method="WS",
            path=f"/v1/terminal/{terminal_id[:64]}/stream",
            status=403,
            device_id=injected.device_id if injected is not None else None,
            device_name=injected.device_name if injected is not None else None,
            scope=injected.scope.value if injected is not None else None,
            transport=injected.transport if injected is not None else "vpn_direct",
            outcome="denied",
        )
    except Exception:  # noqa: BLE001 - no poder anotar la denegación no debe impedir cerrar el socket
        logger.warning("No se pudo anotar el intento remoto de abrir una terminal", exc_info=True)


def _presents_remote_credentials(websocket: WebSocket) -> bool:
    """True si el cliente trae el JWT de un dispositivo emparejado (cabecera o cookie): eso es un cliente remoto aunque el
    socket llegue por loopback (p. ej. a través de un túnel que termina en este equipo).

    Se miran TODAS las credenciales presentes (`Authorization`, `X-API-Key`, cada repetición de una cabecera y la cookie), no la
    primera que aparezca: un JWT de dispositivo escondido tras otra credencial sigue siendo un cliente remoto.
    """
    raw_values = [
        *websocket.headers.getlist("authorization"),
        *websocket.headers.getlist("x-api-key"),
        websocket.cookies.get(AuthService.COOKIE_ACCESS_NAME) or "",
    ]
    for raw in raw_values:
        token = raw[7:].strip() if raw.startswith("Bearer ") else raw.strip()
        if token.count(".") == 2 and is_remote_jwt(token):
            return True
    return False


def _is_size(value: object) -> TypeGuard[int]:
    """Un tamaño de `resize` válido: un entero (no un booleano) entre 1 y `MAX_TERMINAL_SIZE`."""
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value <= MAX_TERMINAL_SIZE


async def _pump_output(session: TerminalSession, sender: _Sender, client: _Client) -> None:
    """Envía la salida (primero lo que ya había en el búfer) hasta que la shell termina y el cliente la recibió toda."""
    offset: int | None = None  # None = repetición de todo lo que hay en el búfer
    announced_writer = True    # `ready` ya dijo que este cliente escribe
    while True:
        chunk = session.read_output(offset)
        if chunk.skipped:
            await sender.text({"type": "skipped", "bytes": chunk.skipped})
        if chunk.data:
            await sender.binary(chunk.data)
        offset = chunk.next_offset
        if chunk.exited:
            await sender.text({"type": "exit", "code": chunk.exit_code})
            return
        writer = session.is_writer(client.token)
        if writer != announced_writer:
            announced_writer = writer
            await sender.text({"type": "writer", "active": writer})
        if not chunk.data:
            await session.wait_output(offset, timeout=PUMP_WAIT_SECONDS)


async def _type(session: TerminalSession, data: bytes) -> None:
    try:
        await asyncio.to_thread(session.write, data)  # puede bloquear si la shell no lee: fuera del bucle de eventos
    except EOFError:
        pass  # la shell ya terminó: el bombeo de salida lo anuncia con `exit`
    except OSError:
        logger.debug("Terminal %s: no se pudo escribir en la shell", session.id, exc_info=True)


async def _control(text: str, session: TerminalSession, sender: _Sender, client: _Client) -> None:
    try:
        command = json.loads(text)
    except ValueError:
        return
    if not isinstance(command, dict):
        return
    kind = command.get("type")
    if kind == "ping":
        await sender.text({"type": "pong"})
    elif kind == "claim":
        client.token = session.claim_writer()
    elif kind == "resize" and session.is_writer(client.token):
        cols, rows = command.get("cols"), command.get("rows")
        if _is_size(cols) and _is_size(rows):
            try:
                await asyncio.to_thread(session.resize, cols, rows)
            except Exception:  # noqa: BLE001 - un fallo del pseudoterminal al redimensionar no debe cortar la conexión
                logger.debug("Terminal %s: no se pudo cambiar el tamaño", session.id, exc_info=True)


async def _receive_input(websocket: WebSocket, session: TerminalSession, sender: _Sender, client: _Client) -> None:
    """Teclas (binario) y órdenes de control (JSON) del cliente, hasta que se desconecta."""
    while True:
        message = await websocket.receive()
        if message.get("type") == "websocket.disconnect":
            return
        data = message.get("bytes")
        text = message.get("text")
        if data is not None:
            if len(data) > MAX_INPUT_FRAME:
                await websocket.close(code=WS_1009_MESSAGE_TOO_BIG, reason="Marco de entrada demasiado grande.")
                return
            if data and session.is_writer(client.token):
                await _type(session, data)
        elif text is not None:
            if len(text) > MAX_CONTROL_FRAME:
                await websocket.close(code=WS_1009_MESSAGE_TOO_BIG, reason="Marco de control demasiado grande.")
                return
            await _control(text, session, sender, client)


def _report_failure(session_id: str, task: asyncio.Task[None]) -> None:
    """Deja constancia de un fallo inesperado de una tarea del canal (un cliente que se va no lo es)."""
    if task.cancelled():
        return
    failure = task.exception()
    if failure is not None and not isinstance(failure, (WebSocketDisconnect, RuntimeError)):
        logger.warning("Terminal %s: fallo en el canal WebSocket", session_id, exc_info=failure)


async def _serve(websocket: WebSocket, session: TerminalSession, client: _Client) -> None:
    sender = _Sender(websocket)
    await sender.text({
        "type": "ready",
        "terminal": session.info().to_dict(),
        "writer": True,
        "truncated": session.replay_truncated,
    })
    pump = asyncio.create_task(_pump_output(session, sender, client), name=f"terminal-pump-{session.id}")
    receiver = asyncio.create_task(_receive_input(websocket, session, sender, client), name=f"terminal-input-{session.id}")
    for task in (pump, receiver):
        task.add_done_callback(functools.partial(_report_failure, session.id))
    try:
        await asyncio.wait({pump, receiver}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        # Se cancelan sin esperarlas (nada de `gather` aquí): bajo la cancelación de un scope de anyio (el cliente de pruebas de
        # Starlette, y cualquier servidor que cancele el manejador) esa espera dejaba escapar un `CancelledError` del manejador.
        pump.cancel()
        receiver.cancel()
    try:
        await websocket.close(code=WS_1000_NORMAL_CLOSURE)  # ya cerrado por el cliente o por una tarea: no pasa nada
    except Exception:  # noqa: BLE001
        logger.debug("Terminal %s: el socket ya estaba cerrado", session.id, exc_info=True)


@terminal_ws_router.websocket("/v1/terminal/{terminal_id}/stream")
async def terminal_stream(websocket: WebSocket, terminal_id: str, ticket: str | None = None) -> None:
    """Conecta con una terminal: salida en tiempo real y entrada del teclado (ver el protocolo en la cabecera del módulo)."""
    service = _runtime_service_for_ws(websocket)

    # 0. El ticket se gasta al presentarlo, también si la conexión se rechaza por otro motivo
    ticket_info = await consume_ws_ticket_info(ticket, terminal_ticket_scope(terminal_id)) if ticket else None

    # 1. Solo el escritorio local (el conector ASGI y las cabeceras de proxy cuentan como externos)
    injected = get_injected_remote_context(websocket)
    if injected is not None or not is_local_request(websocket) or _presents_remote_credentials(websocket):
        _audit_denied(service, terminal_id, injected)
        await websocket.close(code=WS_1008_POLICY_VIOLATION, reason="La terminal solo está disponible en el escritorio local.")
        return

    # 2. Origin de loopback (defensa contra el secuestro del WebSocket desde otra web)
    origin = websocket.headers.get("origin")
    if not is_loopback_origin(origin):
        logger.warning("Terminal: WebSocket rechazado por Origin no permitido (%r)", (origin or "")[:100])
        await websocket.close(code=WS_1008_POLICY_VIOLATION, reason="Origin no permitido.")
        return

    # 3. Interruptor de la función
    terminals = service.terminal_manager
    if not terminals.is_enabled():
        await websocket.close(code=WS_1008_POLICY_VIOLATION, reason="La terminal integrada está desactivada.")
        return

    # 4. Ticket de un solo uso ligado a esta terminal y emitido a un cliente local
    if ticket_info is None or ticket_info.get("is_remote") or ticket_info.get("device_id"):
        await websocket.close(code=WS_1008_POLICY_VIOLATION, reason="Ticket de la terminal no válido o caducado.")
        return

    # 5. La terminal existe (`get_session` toma el candado del gestor, que `create` mantiene mientras lanza el proceso)
    try:
        session = await asyncio.to_thread(terminals.get_session, terminal_id)
    except TerminalNotFoundError:
        await websocket.close(code=WS_CLOSE_TERMINAL_GONE, reason="La terminal ya no existe.")
        return

    await websocket.accept()
    client = _Client(session.claim_writer())
    try:
        await _serve(websocket, session, client)
    finally:
        session.release_writer(client.token)
