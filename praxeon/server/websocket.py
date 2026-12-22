"""Gestor de conexiones WebSocket y streaming de eventos en tiempo real (praxeon/server/websocket.py).

Especificación PRAXEON 1.0 (Sección 3.1 y Sección 4).
Canal en tiempo real /v1/sessions/{session_id}/stream con:
1. Streaming continuo de RuntimeEvent ordenados por secuencia.
2. Recuperación de huecos (gap recovery) tras reconexión sin duplicación.
3. Limpieza garantizada de colas al desconectar el cliente.
"""

import asyncio
from datetime import date, datetime, UTC
from enum import Enum
import json
import logging
from typing import Any
import uuid
from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect

import os
import secrets
from starlette.status import WS_1008_POLICY_VIOLATION
from praxeon.domain.events import RuntimeEvent
from praxeon.server.auth_deps import (
    REMOTE_PAUSED_DETAIL,
    effective_client_host,
    get_injected_remote_context,
    get_remote_context,
    is_auth_required,
    verify_api_key,
)
from praxeon.server.dependencies import RuntimeApplicationService, get_runtime_service
from praxeon.server.services.auth_service import AuthService, Permission, constant_time_equals
from praxeon.server.services.remote_devices import is_remote_jwt
from praxeon.server.terminal_guard import RESERVED_TICKET_PREFIX

logger = logging.getLogger("praxeon.server.websocket")
ws_router = APIRouter()



def safe_json_dumps(data: Any) -> str:
    """Serializa estructuras de datos a JSON de forma segura ante datetime, UUID, Enum o modelos."""
    def _default(obj: Any) -> Any:
        if isinstance(obj, (datetime, date)):
            return obj.isoformat()
        if isinstance(obj, uuid.UUID):
            return str(obj)
        if isinstance(obj, Enum):
            return obj.value
        if hasattr(obj, "model_dump") and callable(obj.model_dump):
            try:
                return obj.model_dump(mode="json")
            except Exception:  # noqa: BLE001 - si el modelo no serializa en modo json se usa el volcado normal
                return obj.model_dump()
        if hasattr(obj, "to_dict") and callable(obj.to_dict):
            return obj.to_dict()
        return str(obj)

    return json.dumps(data, default=_default, separators=(",", ":"), ensure_ascii=False)


async def send_ws_json(websocket: WebSocket, data: Any) -> None:
    """Envía un payload codificado en JSON por WebSocket de forma a prueba de fallos."""
    text = safe_json_dumps(data)
    await websocket.send_text(text)


class WebSocketConnectionManager:
    """Administrador concurrente de conexiones WebSocket agrupadas por sesión y dispositivo remoto."""

    def __init__(self) -> None:
        self._active_connections: dict[str, set[WebSocket]] = {}
        self._ws_meta: dict[WebSocket, tuple[str, str | None, bool]] = {}
        self._lock = asyncio.Lock()

    async def connect(
        self,
        session_id: str,
        websocket: WebSocket,
        *,
        device_id: str | None = None,
        is_remote: bool = False,
    ) -> None:
        await websocket.accept()
        async with self._lock:
            if session_id not in self._active_connections:
                self._active_connections[session_id] = set()
            self._active_connections[session_id].add(websocket)
            self._ws_meta[websocket] = (session_id, device_id, bool(is_remote or device_id is not None))

    async def disconnect(self, session_id: str, websocket: WebSocket) -> None:
        async with self._lock:
            if session_id in self._active_connections:
                self._active_connections[session_id].discard(websocket)
                if not self._active_connections[session_id]:
                    del self._active_connections[session_id]
            self._ws_meta.pop(websocket, None)

    def active_remote_count(self) -> int:
        """Número de conexiones WebSocket remotas activas en este momento."""
        return sum(1 for _, _, remote in self._ws_meta.values() if remote)

    async def disconnect_device(self, device_id: str, reason: str = "Dispositivo revocado.") -> int:
        """Cierra de inmediato todas las conexiones WebSocket activas de un dispositivo remoto."""
        targets: list[WebSocket] = []
        async with self._lock:
            for ws, (sid, dev_id, _remote) in list(self._ws_meta.items()):
                if dev_id == device_id:
                    targets.append(ws)
                    self._ws_meta.pop(ws, None)
                    if sid in self._active_connections:
                        self._active_connections[sid].discard(ws)
                        if not self._active_connections[sid]:
                            del self._active_connections[sid]
        for ws in targets:
            try:
                await ws.close(code=WS_1008_POLICY_VIOLATION, reason=reason)
            except Exception:  # noqa: BLE001 - cierre best-effort de un socket que puede haberse cerrado ya
                logger.debug("Error cerrando WebSocket de dispositivo %s", device_id, exc_info=True)
        return len(targets)

    async def disconnect_all_remote(self, reason: str = "Acceso remoto revocado o pausado.") -> int:
        """Cierra de inmediato todas las conexiones WebSocket remotas sin afectar a las locales del escritorio."""
        targets: list[WebSocket] = []
        async with self._lock:
            for ws, (sid, _dev_id, remote) in list(self._ws_meta.items()):
                if remote:
                    targets.append(ws)
                    self._ws_meta.pop(ws, None)
                    if sid in self._active_connections:
                        self._active_connections[sid].discard(ws)
                        if not self._active_connections[sid]:
                            del self._active_connections[sid]
        for ws in targets:
            try:
                await ws.close(code=WS_1008_POLICY_VIOLATION, reason=reason)
            except Exception:  # noqa: BLE001 - cierre best-effort de un socket que puede haberse cerrado ya
                logger.debug("Error cerrando WebSocket remoto", exc_info=True)
        return len(targets)

    async def send_to_session(self, session_id: str, message: dict[str, Any]) -> None:
        async with self._lock:
            conns = list(self._active_connections.get(session_id, []))

        text_data = safe_json_dumps(message)
        for ws in conns:
            try:
                await ws.send_text(text_data)
            except Exception:  # noqa: BLE001 - frontera de red WebSocket: un cliente caído no bloquea al resto
                logger.debug('No se pudo enviar un mensaje a un WebSocket (cliente desconectado)', exc_info=True)


ws_manager = WebSocketConnectionManager()


from urllib.parse import urlparse

def _is_origin_allowed(websocket: WebSocket) -> bool:
    """Verifica si la cabecera Origin del WebSocket es legítima para prevenir CSWSH (Finding 20)."""
    origin = websocket.headers.get("origin")
    if not origin:
        # Clientes no-navegador (CLI, tests, curl)
        return True

    allowed_env = os.environ.get("PRAXEON_ALLOWED_ORIGINS")
    if allowed_env:
        if allowed_env.strip() == "*":
            return True
        allowed_list = [o.strip().lower() for o in allowed_env.split(",") if o.strip()]
        if origin.lower() in allowed_list:
            return True

    try:
        parsed = urlparse(origin)
        origin_host = (parsed.hostname or "").lower()
    except Exception:  # noqa: BLE001 - fail-closed: un Origin ilegible se rechaza
        return False

    # Permitir loopback local y clientes de prueba
    if origin_host in ("localhost", "127.0.0.1", "::1", "testserver"):
        return True

    # Permitir si coincide con el host del propio servidor
    host_header = websocket.headers.get("host", "").split(":")[0].lower()
    if host_header and origin_host == host_header:
        return True

    return False


# Almacenamiento concurrente de tickets efímeros de streaming:
# ticket -> (session_id, expires_at_timestamp, device_id, is_remote)
_ws_tickets: dict[str, tuple[str, float, str | None, bool]] = {}
_ws_ticket_lock = asyncio.Lock()


async def issue_ws_ticket(
    session_id: str,
    ttl_seconds: float = 60.0,
    *,
    device_id: str | None = None,
    is_remote: bool = False,
) -> str:
    """Emite un ticket efímero criptográficamente seguro de un solo uso para WebSocket."""
    ticket = f"wst_{secrets.token_urlsafe(32)}"
    expires_at = datetime.now(UTC).timestamp() + ttl_seconds
    async with _ws_ticket_lock:
        now = datetime.now(UTC).timestamp()
        expired = [t for t, (_, exp, _, _) in _ws_tickets.items() if exp < now]
        for t in expired:
            _ws_tickets.pop(t, None)
        _ws_tickets[ticket] = (session_id, expires_at, device_id, bool(is_remote or device_id is not None))
    return ticket


async def consume_ws_ticket_info(ticket: str, session_id: str) -> dict[str, Any] | None:
    """Consume un ticket efímero de un solo uso y devuelve sus metadatos si es válido para la sesión."""
    async with _ws_ticket_lock:
        data = _ws_tickets.pop(ticket, None)
        if not data:
            return None
        ticket_session, expires_at, device_id, is_remote = data
        if ticket_session != session_id:
            return None
        now = datetime.now(UTC).timestamp()
        if now > expires_at:
            return None
        return {"session_id": ticket_session, "device_id": device_id, "is_remote": is_remote}


async def consume_ws_ticket(ticket: str, session_id: str) -> bool:
    """Consume un ticket efímero de un solo uso. Retorna True si es válido para la sesión y no ha expirado."""
    return (await consume_ws_ticket_info(ticket, session_id)) is not None


def _runtime_service_for_ws(websocket: WebSocket) -> RuntimeApplicationService:
    app = getattr(websocket, "app", None)
    state = getattr(app, "state", None)
    svc = getattr(state, "service", None)
    if isinstance(svc, RuntimeApplicationService):
        return svc
    return get_runtime_service()


def is_remote_client(client_host: str | None) -> bool:
    return bool(client_host and client_host.lower() not in ("127.0.0.1", "localhost", "::1", "testclient"))


@ws_router.post("/v1/sessions/{session_id}/ws-ticket", response_model=None)
@ws_router.post("/v1/auth/ws-ticket", response_model=None)
async def create_ws_ticket(
    request: Request,
    session_id: str | None = None,
    payload: dict[str, Any] | None = None,
    api_key: str | None = Depends(verify_api_key),
) -> dict[str, Any]:
    """Genera un ticket efímero de un solo uso para conectarse al canal WebSocket de una sesión."""
    target_session = session_id or (payload.get("session_id") if payload else None)
    if not target_session:
        raise HTTPException(status_code=400, detail="Se requiere 'session_id' para emitir un ticket de streaming.")
    if str(target_session).startswith(RESERVED_TICKET_PREFIX):
        # Los tickets de la terminal integrada solo los emite `POST /v1/terminal/{id}/ticket` (solo escritorio local)
        raise HTTPException(status_code=400, detail="Identificador de sesión reservado.")
    remote_ctx = get_remote_context(request)
    is_remote = remote_ctx is not None or is_remote_client(effective_client_host(request))
    ticket = await issue_ws_ticket(
        target_session,
        ttl_seconds=60.0,
        device_id=remote_ctx.device_id if remote_ctx else None,
        is_remote=is_remote,
    )
    return {
        "ticket": ticket,
        "session_id": target_session,
        "expires_in": 60,
    }


@ws_router.websocket("/v1/sessions/{session_id}/stream")
@ws_router.websocket("/ws/{session_id}")
async def websocket_session_stream(
    websocket: WebSocket,
    session_id: str,
    after_sequence: int | None = None,
    token: str | None = None,
    ticket: str | None = None,
) -> None:
    """Endpoint WebSocket para recibir en tiempo real los eventos de la sesión con gap recovery."""
    # 0. Finding 20: Prevención de CSWSH (Cross-Site WebSocket Hijacking)
    if not _is_origin_allowed(websocket):
        logger.warning(
            "Fallo de seguridad evitado: Conexión WebSocket rechazada por Origin no autorizado (CSWSH): %s",
            websocket.headers.get("origin"),
        )
        await websocket.close(code=WS_1008_POLICY_VIOLATION, reason="Origin no permitido.")
        return

    service = _runtime_service_for_ws(websocket)
    remote_devices = service.get_remote_device_service()
    ws_device_id: str | None = None
    ws_is_remote = False

    # 1. Verificación de autenticación de WebSocket (incluye ASGI remoto inyectado y dispositivos emparejados)
    injected = get_injected_remote_context(websocket)
    app_profile = getattr(websocket.app.state, "security_profile", None) if (hasattr(websocket, "app") and hasattr(websocket.app, "state")) else None
    client_host = effective_client_host(websocket)
    req_ticket = ticket or websocket.query_params.get("ticket")
    raw_hdr = websocket.headers.get("x-api-key") or websocket.headers.get("authorization")
    hdr_token: str | None = None
    if raw_hdr:
        hdr_token = raw_hdr[7:].strip() if raw_hdr.startswith("Bearer ") else raw_hdr.strip()
    cookie_tok = websocket.cookies.get(AuthService.COOKIE_ACCESS_NAME)
    has_remote_credential = bool(
        (hdr_token and hdr_token.count(".") == 2 and is_remote_jwt(hdr_token))
        or (cookie_tok and cookie_tok.count(".") == 2 and is_remote_jwt(cookie_tok))
        or req_ticket
    )

    if injected is not None:
        if remote_devices.is_paused:
            await websocket.close(code=WS_1008_POLICY_VIOLATION, reason=REMOTE_PAUSED_DETAIL)
            return
        try:
            active_ctx = remote_devices.verify_active_context(injected)
        except ValueError:
            await websocket.close(code=WS_1008_POLICY_VIOLATION, reason="Dispositivo remoto revocado o invalido.")
            return
        ws_device_id = active_ctx.device_id
        ws_is_remote = True
    elif is_auth_required(profile=app_profile, client_host=client_host) or has_remote_credential:
        expected_key = os.environ.get("PRAXEON_API_KEY")
        is_authenticated = False

        # A. Ticket efímero de un solo uso (ligado a (device_id, session_id); previene fuga de clave en URLs/logs)
        if req_ticket:
            ticket_info = await consume_ws_ticket_info(req_ticket, session_id)
            if ticket_info is not None:
                t_dev_id = ticket_info.get("device_id")
                t_remote = bool(ticket_info.get("is_remote"))
                if t_dev_id:
                    # Comprobación estricta de device-binding: si también llegó un JWT remoto de otro dispositivo, rechazar
                    presented_jwt = (
                        hdr_token
                        if (hdr_token and hdr_token.count(".") == 2 and is_remote_jwt(hdr_token))
                        else (cookie_tok if (cookie_tok and cookie_tok.count(".") == 2 and is_remote_jwt(cookie_tok)) else None)
                    )
                    if presented_jwt:
                        try:
                            presented_ctx = remote_devices.authenticate_device_jwt(presented_jwt)
                            if presented_ctx.device_id != str(t_dev_id):
                                service.get_remote_security_guard().audit.record(
                                    method="WS",
                                    path=f"/v1/sessions/{session_id}/stream",
                                    status=403,
                                    device_id=presented_ctx.device_id,
                                    device_name=presented_ctx.device_name,
                                    scope=presented_ctx.scope.value,
                                    session_id=session_id,
                                    outcome="denied",
                                )
                                await websocket.close(
                                    code=WS_1008_POLICY_VIOLATION,
                                    reason="Ticket WebSocket no corresponde a este dispositivo.",
                                )
                                return
                        except ValueError:
                            await websocket.close(
                                code=WS_1008_POLICY_VIOLATION,
                                reason="Credencial remota invalida junto al ticket WebSocket.",
                            )
                            return
                    if remote_devices.is_paused:
                        await websocket.close(code=WS_1008_POLICY_VIOLATION, reason=REMOTE_PAUSED_DETAIL)
                        return
                    dev = remote_devices.get_device(str(t_dev_id))
                    if dev is None or not dev.get("active"):
                        await websocket.close(code=WS_1008_POLICY_VIOLATION, reason="Dispositivo remoto revocado.")
                        return
                    ws_device_id = str(t_dev_id)
                    ws_is_remote = True
                    is_authenticated = True
                else:
                    ws_is_remote = t_remote or is_remote_client(client_host)
                    is_authenticated = True

        # B. Token en cabecera o (solo local directo) query param
        if not is_authenticated:
            query_token = token or websocket.query_params.get("token")
            auth_token = query_token if client_host != "proxied" and not is_remote_client(client_host) else None
            if not auth_token:
                auth_token = hdr_token
            if auth_token and auth_token.count(".") == 2 and is_remote_jwt(auth_token):
                try:
                    ctx = remote_devices.authenticate_device_jwt(auth_token)
                    if remote_devices.is_paused:
                        await websocket.close(code=WS_1008_POLICY_VIOLATION, reason=REMOTE_PAUSED_DETAIL)
                        return
                    ws_device_id = ctx.device_id
                    ws_is_remote = True
                    is_authenticated = True
                except ValueError:
                    is_authenticated = False
            elif auth_token and expected_key and constant_time_equals(auth_token, expected_key):
                ws_is_remote = is_remote_client(client_host)
                is_authenticated = True
            elif auth_token and auth_token.count(".") == 2:
                try:
                    tenant = service.get_auth_service().authenticate_jwt(auth_token)
                    is_authenticated = tenant.has_permission(Permission.SESSION_READ)
                    ws_is_remote = is_remote_client(client_host)
                except ValueError:
                    is_authenticated = False

        # C. Cookie HttpOnly (dispositivo remoto o local)
        if not is_authenticated and cookie_tok:
            if cookie_tok.count(".") == 2 and is_remote_jwt(cookie_tok):
                try:
                    ctx = remote_devices.authenticate_device_jwt(cookie_tok)
                    if remote_devices.is_paused:
                        await websocket.close(code=WS_1008_POLICY_VIOLATION, reason=REMOTE_PAUSED_DETAIL)
                        return
                    ws_device_id = ctx.device_id
                    ws_is_remote = True
                    is_authenticated = True
                except ValueError:
                    is_authenticated = False
            else:
                try:
                    tenant = service.get_auth_service().authenticate_jwt(cookie_tok)
                    is_authenticated = tenant.has_permission(Permission.SESSION_READ)
                    ws_is_remote = is_remote_client(client_host)
                except ValueError:
                    is_authenticated = False

        if not is_authenticated:
            if not expected_key and not req_ticket and not has_remote_credential:
                logger.error("Fallo de seguridad evitado en WS: Autenticación requerida pero no hay PRAXEON_API_KEY configurada.")
                await websocket.close(code=WS_1008_POLICY_VIOLATION, reason="Servidor sin clave configurada.")
                return
            await websocket.close(code=WS_1008_POLICY_VIOLATION, reason="Autenticacion requerida o token invalido.")
            return

    await ws_manager.connect(session_id, websocket, device_id=ws_device_id, is_remote=ws_is_remote)
    if ws_is_remote:
        dev_info = remote_devices.get_device(ws_device_id) if ws_device_id else None
        service.get_remote_security_guard().audit.record(
            method="WS",
            path=f"/v1/sessions/{session_id}/stream",
            status=101,
            device_id=ws_device_id,
            device_name=str(dev_info["name"]) if dev_info else None,
            scope=str(dev_info["scope"]) if dev_info else None,
            transport=injected.transport if injected is not None else "vpn_direct",
            session_id=session_id,
            outcome="allowed",
        )


    queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=1000)
    unregister = service.event_bus.register_async_queue(queue, session_id=session_id)
    sent_event_ids: set[str] = set()

    try:
        # 1. Determinar after_sequence inicial
        after_seq_val: int | None = after_sequence
        if after_seq_val is None and "after_sequence" in websocket.query_params:
            try:
                after_seq_val = int(websocket.query_params["after_sequence"])
            except ValueError:  # after_sequence no numérico: se ignora
                after_seq_val = None

        all_events = service.event_bus.get_all_events(session_id)
        latest_seq = all_events[-1].sequence if all_events else 0

        # Mensaje de bienvenida con sincronización inicial
        await send_ws_json(websocket, {
            "action": "connected",
            "session_id": session_id,
            "event_count": len(all_events),
            "latest_sequence": latest_seq,
        })

        # Gap recovery inicial: si after_sequence fue especificado, enviar eventos posteriores
        if after_seq_val is not None:
            catchup_events = service.event_bus.get_events(session_id, after_sequence=after_seq_val)
            for ev in catchup_events:
                sent_event_ids.add(ev.event_id)
                await send_ws_json(websocket, {
                    "action": "event",
                    "data": ev.to_dict(),
                })

        # 2. Tarea concurrente para escuchar mensajes entrantes del cliente (sync / ping)
        async def client_listener() -> None:
            while True:
                try:
                    data_text = await websocket.receive_text()
                    msg = json.loads(data_text)
                    action = msg.get("action")
                    if action == "sync":
                        after_seq = int(msg.get("after_sequence", 0))
                        missing = service.event_bus.get_events(session_id, after_sequence=after_seq)
                        for ev in missing:
                            if ev.event_id not in sent_event_ids:
                                sent_event_ids.add(ev.event_id)
                                await send_ws_json(websocket, {
                                    "action": "event",
                                    "data": ev.to_dict(),
                                })
                    elif action == "ping":
                        await send_ws_json(websocket, {"action": "pong"})
                except (WebSocketDisconnect, asyncio.CancelledError, RuntimeError):
                    break
                except Exception as ex:  # noqa: BLE001 - un mensaje entrante malformado no debe cerrar la conexión
                    logger.debug("Error procesando mensaje entrante WebSocket: %s", ex)

        # 3. Tarea concurrente para despachar eventos emitidos por el EventBus
        async def event_dispatcher() -> None:
            while True:
                try:
                    event: RuntimeEvent = await queue.get()
                except (asyncio.CancelledError, GeneratorExit):
                    break

                try:
                    if event.session_id == session_id and event.event_id not in sent_event_ids:
                        sent_event_ids.add(event.event_id)
                        await send_ws_json(websocket, {
                            "action": "event",
                            "data": event.to_dict(),
                        })
                except (WebSocketDisconnect, asyncio.CancelledError, RuntimeError):
                    queue.task_done()
                    break
                except Exception as ex:
                    logger.error("Error despachando evento por WebSocket: %s", ex, exc_info=True)
                finally:
                    try:
                        queue.task_done()
                    except ValueError:
                        pass

        listener_task = asyncio.create_task(client_listener())
        dispatcher_task = asyncio.create_task(event_dispatcher())

        done, pending = await asyncio.wait(
            [listener_task, dispatcher_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()

    except WebSocketDisconnect:
        pass
    except Exception as e:  # noqa: BLE001 - frontera de la conexión WebSocket: cualquier fallo la cierra sin tumbar el servidor
        logger.debug("Excepción en conexión WebSocket para sesión '%s': %s", session_id, e)
    finally:
        unregister()
        await ws_manager.disconnect(session_id, websocket)
