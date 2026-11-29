"""Aplicación ASGI standalone del relay autoalojado `praxeon-relay/1` (AR-07 · AR-08 · RM-003)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect

from praxeon.relay.hub import (
    ClientSlot,
    HostSlot,
    RelayConfig,
    RelayHub,
    extract_bearer_token,
    extract_client_ip,
    safe_close_code,
)
from praxeon.relay.protocol import (
    BLIND_FORWARD_TYPES,
    CLOSE_BACKPRESSURE,
    CLOSE_HOST_OFFLINE,
    CLOSE_IDLE_TIMEOUT,
    CLOSE_POLICY,
    CLOSE_RATE_LIMITED,
    PROTOCOL_NAME,
    PROTOCOL_VERSION,
    ProtocolError,
    is_valid_opaque_id,
    make_control_message,
    parse_envelope,
    validate_forward_envelope,
)

logger = logging.getLogger("praxeon.relay.app")


def create_relay_app(config: RelayConfig | None = None) -> FastAPI:
    """Crea la app FastAPI standalone del relay sin dependencia alguna del runtime de PRAXEON."""
    hub = RelayHub(config=config)
    app = FastAPI(
        title="PRAXEON Blind Relay",
        version=str(PROTOCOL_VERSION),
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.relay_hub = hub

    @app.get("/health")
    async def health() -> dict[str, Any]:
        stats = hub.stats()
        return {
            "status": "healthy",
            "protocol": PROTOCOL_NAME,
            "hosts_online": stats["hosts_online"],
            "clients_online": stats["clients_online"],
        }

    @app.websocket("/ws/host")
    async def ws_host(websocket: WebSocket) -> None:
        client_ip = extract_client_ip(websocket)
        if not hub.rate_limiter.check_connect(client_ip):
            await websocket.close(code=CLOSE_RATE_LIMITED, reason="Demasiadas conexiones.")
            return

        await websocket.accept()
        slot: HostSlot | None = None
        try:
            # Paso 1: registro autenticado del host (sin actuar nunca como relay abierto)
            try:
                raw_init = await asyncio.wait_for(
                    websocket.receive_text(),
                    timeout=hub.config.handshake_timeout_seconds,
                )
            except TimeoutError:
                await websocket.close(code=CLOSE_IDLE_TIMEOUT, reason="Tiempo agotado esperando register_host.")
                return

            init_msg, _ = parse_envelope(raw_init, max_bytes=hub.config.max_frame_bytes)
            if init_msg.get("type") != "register_host":
                await websocket.close(code=CLOSE_POLICY, reason="El primer mensaje debe ser register_host.")
                return

            host_id = init_msg.get("host_id") or websocket.headers.get("x-relay-host-id")
            host_token = init_msg.get("host_token") or extract_bearer_token(websocket)
            if not is_valid_opaque_id(host_id):
                hub.rate_limiter.record_auth_failure(client_ip)
                await websocket.close(code=CLOSE_POLICY, reason="host_id inválido.")
                return
            assert isinstance(host_id, str)

            if not hub.verify_host_registration(host_id, host_token if isinstance(host_token, str) else None):
                hub.rate_limiter.record_auth_failure(client_ip)
                await websocket.send_text(make_control_message("error", code="unauthorized", detail="Token de registro rechazado."))
                await websocket.close(code=CLOSE_POLICY, reason="Registro de host no autorizado.")
                return

            hub.rate_limiter.record_auth_success(client_ip)
            slot = await hub.register_host(host_id, websocket)
            if slot is None:
                await websocket.send_text(make_control_message("error", code="capacity_full", detail="Límite de hosts alcanzado."))
                await websocket.close(code=CLOSE_BACKPRESSURE, reason="Límite de hosts alcanzado.")
                return

            slot.conn.enqueue(make_control_message("registered", host_id=host_id, protocol=PROTOCOL_NAME))

            # Paso 2: bucle de recepción y enrutamiento ciego h2c
            while not slot.conn.closed:
                try:
                    raw = await asyncio.wait_for(
                        websocket.receive_text(),
                        timeout=hub.config.idle_timeout_seconds,
                    )
                except TimeoutError:
                    await slot.conn.close(code=CLOSE_IDLE_TIMEOUT, reason="Inactividad agotada.")
                    return

                msg, size = parse_envelope(raw, max_bytes=hub.config.max_frame_bytes)
                mtype = msg["type"]
                if mtype == "ping":
                    slot.conn.enqueue(make_control_message("pong"))
                    continue
                if mtype == "pong":
                    continue
                if mtype not in BLIND_FORWARD_TYPES:
                    await slot.conn.close(code=CLOSE_POLICY, reason="Tipo de mensaje inválido en canal host.")
                    return

                _, target_device, target_conn = validate_forward_envelope(
                    msg,
                    expected_dir="h2c",
                    expected_host_id=host_id,
                )
                ok, err_code = await hub.forward_from_host(slot, target_device, target_conn, raw, size)
                if not ok and err_code == "client_offline":
                    slot.conn.enqueue(
                        make_control_message(
                            "client_detached",
                            host_id=host_id,
                            device_id=target_device,
                            conn_id=target_conn,
                            reason="client_offline",
                        )
                    )
        except ProtocolError as exc:
            await websocket.close(code=safe_close_code(exc), reason=str(exc)[:120])
        except WebSocketDisconnect:
            pass
        finally:
            if slot is not None:
                await hub.unregister_host(slot)

    @app.websocket("/ws/client")
    async def ws_client(websocket: WebSocket) -> None:
        client_ip = extract_client_ip(websocket)
        if not hub.rate_limiter.check_connect(client_ip):
            await websocket.close(code=CLOSE_RATE_LIMITED, reason="Demasiadas conexiones.")
            return
        if not hub.is_origin_allowed(websocket.headers.get("origin")):
            await websocket.close(code=CLOSE_POLICY, reason="Origen no permitido.")
            return

        await websocket.accept()
        cslot: ClientSlot | None = None
        try:
            # Paso 1: adjuntar cliente a (host_id, device_id, conn_id)
            try:
                raw_init = await asyncio.wait_for(
                    websocket.receive_text(),
                    timeout=hub.config.handshake_timeout_seconds,
                )
            except TimeoutError:
                await websocket.close(code=CLOSE_IDLE_TIMEOUT, reason="Tiempo agotado esperando attach_client.")
                return

            init_msg, _ = parse_envelope(raw_init, max_bytes=hub.config.max_frame_bytes)
            if init_msg.get("type") != "attach_client":
                await websocket.close(code=CLOSE_POLICY, reason="El primer mensaje debe ser attach_client.")
                return

            host_id = init_msg.get("host_id")
            device_id = init_msg.get("device_id")
            conn_id = init_msg.get("conn_id")
            if not is_valid_opaque_id(host_id) or not is_valid_opaque_id(device_id) or not is_valid_opaque_id(conn_id):
                await websocket.close(code=CLOSE_POLICY, reason="Identificadores de cliente inválidos.")
                return
            assert isinstance(host_id, str)
            assert isinstance(device_id, str)
            assert isinstance(conn_id, str)

            cslot, attach_err = await hub.attach_client(host_id, device_id, conn_id, websocket)
            if cslot is None:
                code = CLOSE_HOST_OFFLINE if attach_err == "host_offline" else CLOSE_BACKPRESSURE
                await websocket.send_text(
                    make_control_message("error", code=attach_err or "attach_failed", detail="No se pudo adjuntar al host.")
                )
                await websocket.close(code=code, reason=attach_err or "attach_failed")
                return

            cslot.conn.enqueue(
                make_control_message(
                    "attached",
                    host_id=host_id,
                    device_id=device_id,
                    conn_id=conn_id,
                    protocol=PROTOCOL_NAME,
                )
            )

            # Paso 2: bucle de recepción y enrutamiento ciego c2h
            while not cslot.conn.closed:
                try:
                    raw = await asyncio.wait_for(
                        websocket.receive_text(),
                        timeout=hub.config.idle_timeout_seconds,
                    )
                except TimeoutError:
                    await cslot.conn.close(code=CLOSE_IDLE_TIMEOUT, reason="Inactividad agotada.")
                    return

                msg, size = parse_envelope(raw, max_bytes=hub.config.max_frame_bytes)
                mtype = msg["type"]
                if mtype == "ping":
                    cslot.conn.enqueue(make_control_message("pong"))
                    continue
                if mtype == "pong":
                    continue
                if mtype not in BLIND_FORWARD_TYPES:
                    await cslot.conn.close(code=CLOSE_POLICY, reason="Tipo de mensaje inválido en canal cliente.")
                    return

                validate_forward_envelope(
                    msg,
                    expected_dir="c2h",
                    expected_host_id=host_id,
                    expected_device_id=device_id,
                    expected_conn_id=conn_id,
                )
                ok, err_code = await hub.forward_from_client(cslot, raw, size)
                if not ok:
                    close_code = CLOSE_HOST_OFFLINE if err_code == "host_offline" else CLOSE_BACKPRESSURE
                    await cslot.conn.close(code=close_code, reason=err_code or "forward_failed")
                    return
        except ProtocolError as exc:
            await websocket.close(code=safe_close_code(exc), reason=str(exc)[:120])
        except WebSocketDisconnect:
            pass
        finally:
            if cslot is not None:
                await hub.detach_client(cslot)

    return app


def get_default_relay_app() -> FastAPI:
    """Factoría para `uvicorn praxeon.relay.app:get_default_relay_app --factory`."""
    return create_relay_app()
