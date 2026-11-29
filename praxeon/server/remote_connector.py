"""Conector saliente del escritorio al relay ciego y despacho ASGI en proceso (AR-10 · RM-004).

Invariante de seguridad crítico (T2, D10):
- **JAMÁS reenvía HTTP a `127.0.0.1`.** Cada petición descifrada del túnel E2E se despacha
  **en memoria vía ASGI** (`await app(scope, receive, send)`) inyectando
  `scope["praxeon.remote"] = RemoteDeviceContext(..., transport="relay_e2e", verified=True)`
  y `scope["client"] = ("relay", 0)`.
- El alcance (`ver` / `controlar` / `total`) se consulta siempre en el `remote_devices.db` local del
  escritorio por `device_id`, jamás desde un campo enviado por el relay o el cliente.
- Las cabeceras locales o de proxy (`X-API-Key`, `Authorization`, `Cookie`, `X-Forwarded-*`) se
  eliminan antes de entrar en ASGI; únicamente se conserva `X-Remote-Operator-Token` para D10.
- Con «Pausar acceso remoto» o al revocar dispositivos se cierran al instante todas las sesiones E2E
  y sus WebSockets ASGI en proceso.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import json
import logging
import os
import random
from typing import Any

from starlette.types import ASGIApp, Message, Scope

from praxeon.relay.protocol import (
    BLIND_FORWARD_TYPES,
    PROTOCOL_VERSION,
    make_control_message,
)
from praxeon.server.remote_e2e import (
    E2EError,
    E2EHandshakeError,
    E2ESession,
    host_accept_client_hello,
)
from praxeon.server.services.remote_devices import (
    REMOTE_SCOPE_KEY,
    RemoteDeviceContext,
    RemoteDeviceService,
    RemoteScope,
)

logger = logging.getLogger("praxeon.server.remote_connector")

# Cabeceras que JAMÁS pueden entrar por el túnel E2E desde el cliente/relay
_STRIPPED_INBOUND_HEADERS = frozenset(
    {
        "host",
        "x-api-key",
        "authorization",
        "cookie",
        "x-forwarded-for",
        "x-forwarded-proto",
        "x-forwarded-host",
        "x-real-ip",
        "forwarded",
        "origin",
    }
)

_MAX_HTTP_BODY_BYTES = 10 * 1024 * 1024  # 10 MiB


def _sanitize_inbound_headers(raw_headers: dict[str, Any] | None) -> list[tuple[bytes, bytes]]:
    cleaned: list[tuple[bytes, bytes]] = [(b"host", b"127.0.0.1")]
    if not isinstance(raw_headers, dict):
        return cleaned
    for k, v in raw_headers.items():
        lk = str(k).strip().lower()
        if not lk or lk in _STRIPPED_INBOUND_HEADERS:
            continue
        val = str(v)
        if "\r" in lk or "\n" in lk or "\r" in val or "\n" in val:
            continue
        cleaned.append((lk.encode("latin-1"), val.encode("latin-1")))
    return cleaned


class InProcessASGIDispatcher:
    """Despacha peticiones HTTP y WebSockets directamente contra la app FastAPI en memoria (sin loopback TCP)."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def dispatch_http(
        self,
        remote_ctx: RemoteDeviceContext,
        *,
        method: str,
        path: str,
        query: str = "",
        headers: dict[str, Any] | None = None,
        body_b64: str = "",
    ) -> dict[str, Any]:
        """Ejecuta una petición HTTP en proceso inyectando `scope['praxeon.remote'] = remote_ctx`."""
        clean_path = path if path.startswith("/") else f"/{path}"
        body = b""
        if body_b64:
            body = base64.b64decode(body_b64.encode("ascii"))
            if len(body) > _MAX_HTTP_BODY_BYTES:
                return {"status": 413, "headers": {}, "body_b64": ""}

        asgi_headers = _sanitize_inbound_headers(headers)
        if body and not any(k == b"content-length" for k, _ in asgi_headers):
            asgi_headers.append((b"content-length", str(len(body)).encode("ascii")))

        scope: Scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": str(method or "GET").upper(),
            "scheme": "https",
            "path": clean_path,
            "raw_path": clean_path.encode("utf-8"),
            "query_string": str(query or "").encode("utf-8"),
            "root_path": "",
            "headers": asgi_headers,
            "client": ("relay", 0),
            "server": ("praxeon-inprocess", 443),
            "state": {},
            REMOTE_SCOPE_KEY: remote_ctx,
        }

        body_sent = False

        async def receive() -> Message:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        status_code = 500
        resp_headers: dict[str, str] = {}
        chunks: list[bytes] = []

        async def send(message: Message) -> None:
            nonlocal status_code
            mtype = message["type"]
            if mtype == "http.response.start":
                status_code = int(message.get("status", 500))
                for hk, hv in message.get("headers") or []:
                    key_s = hk.decode("latin-1").lower()
                    # No filtrar Set-Cookie ni cabeceras hop-by-hop por el túnel E2E
                    if key_s in {"transfer-encoding", "connection"}:
                        continue
                    resp_headers[key_s] = hv.decode("latin-1")
            elif mtype == "http.response.body":
                part = message.get("body") or b""
                if part:
                    chunks.append(bytes(part))

        await self._app(scope, receive, send)
        raw_body = b"".join(chunks)
        return {
            "status": status_code,
            "headers": resp_headers,
            "body_b64": base64.b64encode(raw_body).decode("ascii") if raw_body else "",
        }

    def open_websocket(
        self,
        remote_ctx: RemoteDeviceContext,
        *,
        stream_id: str,
        path: str,
        query: str = "",
        headers: dict[str, Any] | None = None,
        on_open: Any = None,
        on_text: Any = None,
        on_close: Any = None,
    ) -> InProcessASGIWebSocket:
        ws = InProcessASGIWebSocket(
            app=self._app,
            remote_ctx=remote_ctx,
            stream_id=stream_id,
            path=path,
            query=query,
            headers=headers,
            on_open=on_open,
            on_text=on_text,
            on_close=on_close,
        )
        ws.start()
        return ws


class InProcessASGIWebSocket:
    """Puente WebSocket ASGI en proceso multiplexado sobre un canal E2E (sin socket TCP local)."""

    def __init__(
        self,
        *,
        app: ASGIApp,
        remote_ctx: RemoteDeviceContext,
        stream_id: str,
        path: str,
        query: str = "",
        headers: dict[str, Any] | None = None,
        on_open: Any = None,
        on_text: Any = None,
        on_close: Any = None,
    ) -> None:
        self._app = app
        self._remote_ctx = remote_ctx
        self.stream_id = stream_id
        self._path = path if path.startswith("/") else f"/{path}"
        self._query = str(query or "")
        self._headers = _sanitize_inbound_headers(headers)
        self._on_open = on_open
        self._on_text = on_text
        self._on_close = on_close
        self._inbound: asyncio.Queue[Message] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._closed = False

    def start(self) -> None:
        self._inbound.put_nowait({"type": "websocket.connect"})
        self._task = asyncio.create_task(self._run(), name=f"asgi-ws-{self.stream_id[:10]}")

    async def send_client_text(self, text: str) -> None:
        if not self._closed:
            await self._inbound.put({"type": "websocket.receive", "text": text})

    async def close_from_client(self, code: int = 1000) -> None:
        if self._closed:
            return
        self._closed = True
        await self._inbound.put({"type": "websocket.disconnect", "code": code})
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - cierre best-effort
                logger.debug("Error cerrando tarea ASGI WS %s", self.stream_id, exc_info=True)

    async def _run(self) -> None:
        scope: Scope = {
            "type": "websocket",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "scheme": "wss",
            "path": self._path,
            "raw_path": self._path.encode("utf-8"),
            "query_string": self._query.encode("utf-8"),
            "root_path": "",
            "headers": self._headers,
            "subprotocols": [],
            "client": ("relay", 0),
            "server": ("praxeon-inprocess", 443),
            "state": {},
            REMOTE_SCOPE_KEY: self._remote_ctx,
        }

        async def receive() -> Message:
            return await self._inbound.get()

        async def send(message: Message) -> None:
            mtype = message["type"]
            if mtype == "websocket.accept":
                if self._on_open is not None:
                    await self._on_open(self.stream_id)
            elif mtype == "websocket.send":
                text = message.get("text")
                if text is not None and self._on_text is not None:
                    await self._on_text(self.stream_id, str(text))
            elif mtype == "websocket.close":
                self._closed = True
                code = int(message.get("code", 1000))
                reason = str(message.get("reason") or "")
                if self._on_close is not None:
                    await self._on_close(self.stream_id, code, reason)

        try:
            await self._app(scope, receive, send)
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001 - aislar fallos de un stream del resto del conector
            logger.warning("Error en stream ASGI WS %s", self.stream_id, exc_info=True)
            if not self._closed and self._on_close is not None:
                self._closed = True
                await self._on_close(self.stream_id, 1011, "error_interno")


@dataclass
class _ActivePeerSession:
    device_id: str
    conn_id: str
    mode: str
    e2e: E2ESession
    client_identity_pub: str
    pair_id: str = ""
    pair_completed: bool = False
    streams: dict[str, InProcessASGIWebSocket] = field(default_factory=dict)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class RelayHostConnector:
    """Conector saliente WSS del escritorio hacia el relay ciego con despacho ASGI en proceso."""

    def __init__(
        self,
        *,
        app: ASGIApp,
        remote_devices: RemoteDeviceService,
        relay_url: str | None = None,
        host_token: str | None = None,
        base_backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 30.0,
    ) -> None:
        self.dispatcher = InProcessASGIDispatcher(app)
        self.remote_devices = remote_devices
        self.relay_url = (relay_url or os.environ.get("PRAXEON_RELAY_URL") or "").strip()
        self.host_token = (host_token or os.environ.get("PRAXEON_RELAY_HOST_TOKEN") or "").strip()
        self._base_backoff = base_backoff_seconds
        self._max_backoff = max_backoff_seconds

        self._peers: dict[tuple[str, str], _ActivePeerSession] = {}
        self._outbound_send: Any = None
        self._running = False
        self._connected = False
        self._runner_task: asyncio.Task[None] | None = None
        self._active_ws: Any = None

    @property
    def configured(self) -> bool:
        return bool(self.relay_url and self.host_token)

    @property
    def connected(self) -> bool:
        return self._connected

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "connected": self._connected,
            "relay_url": self.relay_url or None,
            "active_e2e_sessions": len(self._peers),
            "host_pub_fp": self.remote_devices.host_pub_fp,
        }

    def _ws_host_url(self) -> str:
        clean = self.relay_url.rstrip("/")
        if clean.startswith("wss://") or clean.startswith("ws://"):
            return clean if clean.endswith("/ws/host") else f"{clean}/ws/host"
        if clean.startswith("https://"):
            return f"wss://{clean[8:]}/ws/host"
        if clean.startswith("http://"):
            return f"ws://{clean[7:]}/ws/host"
        return f"wss://{clean}/ws/host"

    def start(self) -> None:
        if not self.configured or self._running:
            return
        self._running = True
        self._runner_task = asyncio.create_task(self._connect_loop(), name="praxeon-relay-connector")

    async def stop(self) -> None:
        self._running = False
        await self.disconnect_all(reason="Conector detenido.")
        ws = self._active_ws
        self._active_ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001, S110 - el socket puede estar ya cerrado
                pass
        task = self._runner_task
        self._runner_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def on_pause(self) -> int:
        """Corta de inmediato todas las sesiones E2E y desconecta del relay al pulsar «Pausar acceso remoto»."""
        closed = await self.disconnect_all(reason="Acceso remoto pausado desde el escritorio.")
        ws = self._active_ws
        self._active_ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001, S110 - cierre best-effort
                pass
        return closed

    async def disconnect_device(self, device_id: str, reason: str = "Dispositivo revocado.") -> int:
        """Cierra de inmediato las sesiones E2E y streams ASGI de un dispositivo revocado."""
        targets = [key for key in list(self._peers.keys()) if key[0] == device_id]
        for key in targets:
            await self._teardown_peer(key, reason=reason, notify_relay=True)
        return len(targets)

    async def disconnect_all(self, reason: str = "Acceso remoto revocado o pausado.") -> int:
        targets = list(self._peers.keys())
        for key in targets:
            await self._teardown_peer(key, reason=reason, notify_relay=True)
        return len(targets)

    async def _teardown_peer(self, key: tuple[str, str], *, reason: str = "", notify_relay: bool = False) -> None:
        dev_id, conn_id = key
        peer = self._peers.pop(key, None)
        if peer is not None:
            for stream in list(peer.streams.values()):
                await stream.close_from_client(code=1008)
            peer.streams.clear()
        if notify_relay and self._outbound_send is not None and dev_id and conn_id:
            close_env = {
                "v": PROTOCOL_VERSION,
                "type": "e2e_close",
                "host_id": self.remote_devices.host_id,
                "device_id": dev_id,
                "conn_id": conn_id,
                "dir": "h2c",
                "reason": reason[:100],
            }
            try:
                await self._outbound_send(json.dumps(close_env, separators=(",", ":")))
            except Exception:  # noqa: BLE001, S110 - el relay puede haberse cerrado
                pass

    async def _send_encrypted(self, peer: _ActivePeerSession, payload: dict[str, Any]) -> None:
        if self._outbound_send is None:
            return
        async with peer.send_lock:
            frame = peer.e2e.encrypt_json(payload)
            await self._outbound_send(json.dumps(frame, separators=(",", ":")))

    def _build_verified_context(self, device_id: str) -> RemoteDeviceContext:
        """Resuelve siempre el alcance real desde `remote_devices.db` (jamás desde el relay ni el cliente)."""
        row = self.remote_devices.get_device(device_id)
        if row is None or not row.get("active"):
            raise ValueError("Dispositivo remoto revocado o inexistente.")
        return RemoteDeviceContext(
            device_id=device_id,
            device_name=str(row["name"]),
            scope=RemoteScope(str(row["scope"])),
            transport="relay_e2e",
            verified=True,
        )

    async def handle_relay_message(self, raw_text: str, send_text: Any) -> None:
        """Procesa una trama entrante del relay (callable directamente en tests sin red TCP)."""
        self._outbound_send = send_text
        try:
            msg = json.loads(raw_text)
        except json.JSONDecodeError:
            return
        if not isinstance(msg, dict):
            return

        mtype = msg.get("type")
        if mtype == "ping":
            await send_text(make_control_message("pong"))
            return
        if mtype in {"registered", "pong", "client_attached"}:
            return
        if mtype == "client_detached":
            dev_id = str(msg.get("device_id") or "")
            conn_id = str(msg.get("conn_id") or "")
            await self._teardown_peer((dev_id, conn_id), notify_relay=False)
            return
        if mtype not in BLIND_FORWARD_TYPES:
            return

        dev_id = str(msg.get("device_id") or "")
        conn_id = str(msg.get("conn_id") or "")
        key = (dev_id, conn_id)

        if mtype == "e2e_close":
            await self._teardown_peer(key, notify_relay=False)
            return

        # Si el acceso remoto está pausado, rechazar de inmediato y cerrar el canal
        if self.remote_devices.is_paused:
            await self._teardown_peer(key, reason="remote_paused", notify_relay=True)
            return

        if mtype == "e2e_handshake":
            try:
                server_hello, e2e_sess, meta = host_accept_client_hello(
                    host_identity=self.remote_devices.get_host_identity(),
                    host_id=self.remote_devices.host_id,
                    envelope=msg,
                    lookup_device_pub_key=self.remote_devices.get_device_e2e_pub_key,
                    validate_pair_id=self.remote_devices.has_valid_pairing_challenge,
                )
            except (E2EHandshakeError, E2EError) as exc:
                logger.info("Handshake E2E rechazado para %s: %s", dev_id[:12], exc)
                await self._teardown_peer(key, reason="handshake_rejected", notify_relay=True)
                return

            # Reemplazar cualquier sesión previa con el mismo (device_id, conn_id)
            await self._teardown_peer(key, notify_relay=False)
            self._peers[key] = _ActivePeerSession(
                device_id=dev_id,
                conn_id=conn_id,
                mode=str(meta["mode"]),
                e2e=e2e_sess,
                client_identity_pub=str(meta["client_identity_pub"]),
                pair_id=str(meta.get("pair_id") or ""),
            )
            await send_text(json.dumps(server_hello, separators=(",", ":")))
            return

        if mtype == "e2e_frame":
            peer = self._peers.get(key)
            if peer is None:
                return
            try:
                inner = peer.e2e.decrypt_envelope(msg)
            except E2EError as exc:
                logger.warning("Trama E2E rechazada (%s): %s", dev_id[:12], exc)
                await self._teardown_peer(key, reason="e2e_auth_failed", notify_relay=True)
                return

            await self._handle_decrypted_payload(peer, inner)

    async def _handle_decrypted_payload(self, peer: _ActivePeerSession, inner: dict[str, Any]) -> None:
        op = inner.get("op")
        if op == "ping":
            await self._send_encrypted(peer, {"op": "pong"})
            return

        # Modo emparejamiento sobre relay: solo permite `pair_complete` una sola vez
        if peer.mode == "pair":
            if op != "pair_complete" or peer.pair_completed:
                await self._send_encrypted(peer, {"op": "pair_result", "ok": False, "detail": "Operación no permitida en modo emparejamiento."})
                return
            peer.pair_completed = True
            pair_id = str(inner.get("pair_id") or peer.pair_id)
            pair_secret = str(inner.get("pair_secret") or "")
            device_name = str(inner.get("device_name") or "").strip() or None
            if pair_id != peer.pair_id:
                await self._send_encrypted(peer, {"op": "pair_result", "ok": False, "detail": "pair_id no coincide."})
                return
            try:
                paired = self.remote_devices.complete_pairing(
                    pair_id=pair_id,
                    pair_secret=pair_secret,
                    device_name=device_name,
                    e2e_pub_key=peer.client_identity_pub,
                )
            except ValueError as exc:
                await self._send_encrypted(peer, {"op": "pair_result", "ok": False, "detail": str(exc)})
                self._peers.pop((peer.device_id, peer.conn_id), None)
                return
            await self._send_encrypted(peer, {"op": "pair_result", "ok": True, "data": paired})
            # El canal temporal de emparejamiento es de un solo uso y se cierra al entregar pair_result
            self._peers.pop((peer.device_id, peer.conn_id), None)
            return

        # Modo sesión autenticada: resolver contexto remoto verificado desde SQLite local (jamás del relay)
        try:
            ctx = self._build_verified_context(peer.device_id)
        except ValueError:
            await self._teardown_peer((peer.device_id, peer.conn_id), reason="Dispositivo revocado.", notify_relay=True)
            return

        if op == "http_req":
            req_id = str(inner.get("id") or "")
            result = await self.dispatcher.dispatch_http(
                ctx,
                method=str(inner.get("method") or "GET"),
                path=str(inner.get("path") or "/"),
                query=str(inner.get("query") or ""),
                headers=inner.get("headers") if isinstance(inner.get("headers"), dict) else None,
                body_b64=str(inner.get("body_b64") or ""),
            )
            await self._send_encrypted(peer, {"op": "http_res", "id": req_id, **result})
            return

        if op == "ws_open":
            stream_id = str(inner.get("stream_id") or "")
            if not stream_id or stream_id in peer.streams:
                return

            async def _on_open(sid: str) -> None:
                await self._send_encrypted(peer, {"op": "ws_opened", "stream_id": sid})

            async def _on_text(sid: str, text: str) -> None:
                await self._send_encrypted(peer, {"op": "ws_frame", "stream_id": sid, "text": text})

            async def _on_close(sid: str, code: int, reason: str) -> None:
                peer.streams.pop(sid, None)
                await self._send_encrypted(peer, {"op": "ws_close", "stream_id": sid, "code": code, "reason": reason})

            stream = self.dispatcher.open_websocket(
                ctx,
                stream_id=stream_id,
                path=str(inner.get("path") or "/"),
                query=str(inner.get("query") or ""),
                headers=inner.get("headers") if isinstance(inner.get("headers"), dict) else None,
                on_open=_on_open,
                on_text=_on_text,
                on_close=_on_close,
            )
            peer.streams[stream_id] = stream
            return

        if op == "ws_frame":
            stream_id = str(inner.get("stream_id") or "")
            target_stream = peer.streams.get(stream_id)
            if target_stream is not None and isinstance(inner.get("text"), str):
                await target_stream.send_client_text(inner["text"])
            return

        if op == "ws_close":
            stream_id = str(inner.get("stream_id") or "")
            closing_stream = peer.streams.pop(stream_id, None)
            if closing_stream is not None:
                await closing_stream.close_from_client(code=int(inner.get("code", 1000)))

    async def _connect_loop(self) -> None:
        """Mantiene la conexión saliente WSS con backoff exponencial + jitter; pausada cuando is_paused=True."""
        import websockets

        backoff = self._base_backoff
        while self._running:
            if self.remote_devices.is_paused:
                self._connected = False
                await asyncio.sleep(1.0)
                continue
            url = self._ws_host_url()
            try:
                async with websockets.connect(url, max_size=2 * 1024 * 1024) as ws:
                    self._active_ws = ws
                    reg = json.dumps(
                        {
                            "v": PROTOCOL_VERSION,
                            "type": "register_host",
                            "host_id": self.remote_devices.host_id,
                            "host_token": self.host_token,
                        },
                        separators=(",", ":"),
                    )
                    await ws.send(reg)
                    self._connected = True
                    backoff = self._base_backoff
                    logger.info("Conector saliente conectado al relay (%s).", url)

                    async for raw in ws:
                        if isinstance(raw, bytes):
                            raw = raw.decode("utf-8", errors="replace")
                        await self.handle_relay_message(raw, ws.send)
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001 - reconexión resiliente frente a cortes de red/relay
                logger.info("Conexión con relay interrumpida (%s); reintentando en %.1fs.", exc, backoff)
            finally:
                self._connected = False
                self._active_ws = None
                await self.disconnect_all(reason="Conexión con relay reiniciada.")

            if not self._running:
                break
            jitter = backoff * (0.8 + random.random() * 0.4)  # nosec B311 - jitter de reconexión, no criptográfico
            await asyncio.sleep(jitter)
            backoff = min(self._max_backoff, backoff * 2.0)
