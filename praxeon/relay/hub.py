"""Hub en memoria del relay ciego con colas acotadas, backpressure y límites anti-DoS (AR-07 · AR-08).

Invariantes de seguridad:
- Cero persistencia en disco: todo el estado de enrutamiento vive en memoria y se limpia al cerrar.
- Jamás actúa como relay abierto: exige token de registro del host (comparación en tiempo constante)
  salvo que se habilite explícitamente `allow_insecure_open=True` para pruebas locales.
- Máximo 1 conexión activa por `host_id` y 1 por `(host_id, device_id)` (la nueva reemplaza a la anterior).
- Cola acotada por conexión (`max_queue_frames`, `max_queue_bytes`): un extremo lento no acumula RAM.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import hmac
import logging
import os
import time
from typing import Any

from fastapi import WebSocket

from praxeon.relay.protocol import (
    CLOSE_BACKPRESSURE,
    CLOSE_HOST_OFFLINE,
    CLOSE_POLICY,
    CLOSE_REPLACED,
    MAX_FRAME_BYTES_DEFAULT,
    make_control_message,
)

logger = logging.getLogger("praxeon.relay.hub")


def _parse_csv_set(raw: str | None) -> frozenset[str]:
    if not raw:
        return frozenset()
    return frozenset(item.strip() for item in raw.split(",") if item.strip())


def _parse_int_env(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _parse_float_env(name: str, default: float, *, minimum: float = 0.1) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, float(raw))
    except ValueError:
        return default


@dataclass(frozen=True)
class RelayConfig:
    """Configuración del servidor relay autoalojado (leída de variables `PRAXEON_RELAY_*`)."""

    registration_tokens: frozenset[str] = field(default_factory=frozenset)
    allow_insecure_open: bool = False
    host_allowlist: frozenset[str] = field(default_factory=frozenset)
    allowed_origins: frozenset[str] = field(default_factory=frozenset)
    max_frame_bytes: int = MAX_FRAME_BYTES_DEFAULT
    max_queue_frames: int = 64
    max_queue_bytes: int = 4 * 1024 * 1024  # 4 MiB
    max_clients_per_host: int = 16
    max_hosts: int = 64
    idle_timeout_seconds: float = 180.0
    handshake_timeout_seconds: float = 10.0
    connect_rate_limit_per_min: int = 60
    auth_failure_limit: int = 10
    auth_lockout_seconds: float = 300.0

    @classmethod
    def from_env(cls) -> RelayConfig:
        tokens = set(_parse_csv_set(os.environ.get("PRAXEON_RELAY_HOST_TOKENS")))
        single = os.environ.get("PRAXEON_RELAY_HOST_TOKEN", "").strip()
        if single:
            tokens.add(single)
        return cls(
            registration_tokens=frozenset(tokens),
            allow_insecure_open=os.environ.get("PRAXEON_RELAY_ALLOW_INSECURE_OPEN", "").strip().lower()
            in {"1", "true", "yes"},
            host_allowlist=_parse_csv_set(os.environ.get("PRAXEON_RELAY_HOST_ALLOWLIST")),
            allowed_origins=_parse_csv_set(os.environ.get("PRAXEON_RELAY_ALLOWED_ORIGINS")),
            max_frame_bytes=_parse_int_env("PRAXEON_RELAY_MAX_FRAME_BYTES", MAX_FRAME_BYTES_DEFAULT, minimum=1024),
            max_queue_frames=_parse_int_env("PRAXEON_RELAY_MAX_QUEUE_FRAMES", 64, minimum=2),
            max_queue_bytes=_parse_int_env("PRAXEON_RELAY_MAX_QUEUE_BYTES", 4 * 1024 * 1024, minimum=4096),
            max_clients_per_host=_parse_int_env("PRAXEON_RELAY_MAX_CLIENTS_PER_HOST", 16, minimum=1),
            max_hosts=_parse_int_env("PRAXEON_RELAY_MAX_HOSTS", 64, minimum=1),
            idle_timeout_seconds=_parse_float_env("PRAXEON_RELAY_IDLE_TIMEOUT", 180.0, minimum=1.0),
            handshake_timeout_seconds=_parse_float_env("PRAXEON_RELAY_HANDSHAKE_TIMEOUT", 10.0, minimum=0.5),
            connect_rate_limit_per_min=_parse_int_env("PRAXEON_RELAY_CONNECT_RATE_LIMIT", 60, minimum=1),
            auth_failure_limit=_parse_int_env("PRAXEON_RELAY_AUTH_FAILURE_LIMIT", 10, minimum=1),
            auth_lockout_seconds=_parse_float_env("PRAXEON_RELAY_AUTH_LOCKOUT", 300.0, minimum=1.0),
        )


class RelayRateLimiter:
    """Limitador en memoria por IP para conexiones entrantes y fallos de autenticación de host."""

    def __init__(
        self,
        *,
        connect_limit_per_min: int,
        auth_failure_limit: int,
        auth_lockout_seconds: float,
    ) -> None:
        self._connect_limit = connect_limit_per_min
        self._auth_failure_limit = auth_failure_limit
        self._auth_lockout = auth_lockout_seconds
        self._connects: dict[str, deque[float]] = {}
        self._auth_failures: dict[str, deque[float]] = {}
        self._locked_until: dict[str, float] = {}

    def _prune(self, bucket: deque[float], now: float, window: float) -> None:
        cutoff = now - window
        while bucket and bucket[0] < cutoff:
            bucket.popleft()

    def check_connect(self, client_ip: str) -> bool:
        now = time.monotonic()
        if self._locked_until.get(client_ip, 0.0) > now:
            return False
        bucket = self._connects.setdefault(client_ip, deque())
        self._prune(bucket, now, 60.0)
        if len(bucket) >= self._connect_limit:
            return False
        bucket.append(now)
        return True

    def record_auth_failure(self, client_ip: str) -> None:
        now = time.monotonic()
        bucket = self._auth_failures.setdefault(client_ip, deque())
        self._prune(bucket, now, 60.0)
        bucket.append(now)
        if len(bucket) >= self._auth_failure_limit:
            self._locked_until[client_ip] = now + self._auth_lockout
            bucket.clear()

    def record_auth_success(self, client_ip: str) -> None:
        self._auth_failures.pop(client_ip, None)
        self._locked_until.pop(client_ip, None)


class BoundedConnection:
    """Envoltorio de WebSocket con cola acotada en tramas y bytes + tarea escritora dedicada."""

    def __init__(
        self,
        websocket: WebSocket,
        *,
        label: str,
        max_queue_frames: int,
        max_queue_bytes: int,
    ) -> None:
        self.websocket = websocket
        self.label = label
        self._max_frames = max_queue_frames
        self._max_bytes = max_queue_bytes
        self._queue: asyncio.Queue[tuple[str, int] | None] = asyncio.Queue(maxsize=max_queue_frames)
        self._queued_bytes = 0
        self._closed = False
        self._writer_task: asyncio.Task[None] | None = None
        self.frames_sent = 0
        self.bytes_sent = 0

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def queued_frames(self) -> int:
        return self._queue.qsize()

    @property
    def queued_bytes(self) -> int:
        return self._queued_bytes

    def start(self) -> None:
        if self._writer_task is None:
            self._writer_task = asyncio.create_task(self._writer_loop(), name=f"relay-writer-{self.label}")

    async def _writer_loop(self) -> None:
        try:
            while True:
                item = await self._queue.get()
                if item is None:
                    break
                text, size = item
                self._queued_bytes = max(0, self._queued_bytes - size)
                try:
                    await self.websocket.send_text(text)
                    self.frames_sent += 1
                    self.bytes_sent += size
                except Exception:  # noqa: BLE001 - el socket remoto pudo cerrarse durante el envío
                    self._closed = True
                    break
        except asyncio.CancelledError:
            pass
        finally:
            self._closed = True

    def enqueue(self, text: str, size_bytes: int | None = None) -> bool:
        """Encola una trama sin bloquear; devuelve False si supera el límite de tramas o bytes."""
        if self._closed:
            return False
        sz = size_bytes if size_bytes is not None else len(text.encode("utf-8"))
        if self._queued_bytes + sz > self._max_bytes:
            return False
        try:
            self._queue.put_nowait((text, sz))
        except asyncio.QueueFull:
            return False
        self._queued_bytes += sz
        return True

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self._closed:
            return
        self._closed = True
        task = self._writer_task
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - limpieza best-effort de la tarea escritora
                logger.debug("Error al detener writer del relay %s", self.label, exc_info=True)
            self._writer_task = None
        try:
            await self.websocket.close(code=code, reason=reason[:120])
        except Exception:  # noqa: BLE001, S110 - el socket remoto puede estar ya cerrado
            pass


@dataclass
class ClientSlot:
    host_id: str
    device_id: str
    conn_id: str
    conn: BoundedConnection
    connected_at: float = field(default_factory=time.monotonic)


@dataclass
class HostSlot:
    host_id: str
    conn: BoundedConnection
    clients: dict[str, ClientSlot] = field(default_factory=dict)
    connected_at: float = field(default_factory=time.monotonic)


class RelayHub:
    """Enrutador ciego en memoria entre hosts PRAXEON (salientes) y clientes móviles (WSS)."""

    def __init__(self, config: RelayConfig | None = None) -> None:
        self.config = config or RelayConfig.from_env()
        self.rate_limiter = RelayRateLimiter(
            connect_limit_per_min=self.config.connect_rate_limit_per_min,
            auth_failure_limit=self.config.auth_failure_limit,
            auth_lockout_seconds=self.config.auth_lockout_seconds,
        )
        self._hosts: dict[str, HostSlot] = {}
        self._lock = asyncio.Lock()

    def stats(self) -> dict[str, int]:
        clients = sum(len(slot.clients) for slot in self._hosts.values())
        return {"hosts_online": len(self._hosts), "clients_online": clients}

    def is_origin_allowed(self, origin: str | None) -> bool:
        if not self.config.allowed_origins:
            return True
        if not origin:
            return False
        return origin.strip() in self.config.allowed_origins

    def verify_host_registration(self, host_id: str, host_token: str | None) -> bool:
        """Verifica token de registro en tiempo constante y lista opcional de hosts permitidos."""
        if self.config.host_allowlist and host_id not in self.config.host_allowlist:
            return False
        if not self.config.registration_tokens:
            return self.config.allow_insecure_open
        if not host_token or not isinstance(host_token, str):
            return False
        matched = False
        for expected in self.config.registration_tokens:
            if hmac.compare_digest(host_token, expected):
                matched = True
        return matched

    async def register_host(self, host_id: str, websocket: WebSocket) -> HostSlot | None:
        """Registra una conexión de host; si existía otra para ese `host_id`, la reemplaza."""
        replaced_conn: BoundedConnection | None = None
        old_clients: list[ClientSlot] = []
        async with self._lock:
            existing = self._hosts.get(host_id)
            if existing is None and len(self._hosts) >= self.config.max_hosts:
                return None
            if existing is not None:
                replaced_conn = existing.conn
                old_clients = list(existing.clients.values())
            conn = BoundedConnection(
                websocket,
                label=f"host:{host_id[:12]}",
                max_queue_frames=self.config.max_queue_frames,
                max_queue_bytes=self.config.max_queue_bytes,
            )
            conn.start()
            slot = HostSlot(host_id=host_id, conn=conn)
            self._hosts[host_id] = slot

        if replaced_conn is not None:
            await replaced_conn.close(code=CLOSE_REPLACED, reason="Host reconectado desde otra conexión.")
        for cslot in old_clients:
            await cslot.conn.close(code=CLOSE_HOST_OFFLINE, reason="El host se reconectó; reabre la sesión E2E.")
        logger.info("Host registrado en relay: %s", host_id[:12])
        return slot

    async def unregister_host(self, slot: HostSlot) -> None:
        """Elimina el host solo si sigue siendo la instancia activa y cierra sus clientes adjuntos."""
        clients_to_close: list[ClientSlot] = []
        async with self._lock:
            current = self._hosts.get(slot.host_id)
            if current is slot:
                del self._hosts[slot.host_id]
                clients_to_close = list(slot.clients.values())
                slot.clients.clear()

        await slot.conn.close()
        for cslot in clients_to_close:
            await cslot.conn.close(code=CLOSE_HOST_OFFLINE, reason="El escritorio se desconectó del relay.")

    async def attach_client(
        self,
        host_id: str,
        device_id: str,
        conn_id: str,
        websocket: WebSocket,
    ) -> tuple[ClientSlot | None, str | None]:
        """Adjunta un móvil a un host online (máximo 1 conexión por par `(host_id, device_id)`)."""
        replaced_conn: BoundedConnection | None = None
        host_conn: BoundedConnection | None = None
        async with self._lock:
            hslot = self._hosts.get(host_id)
            if hslot is None or hslot.conn.closed:
                return None, "host_offline"
            existing = hslot.clients.get(device_id)
            if existing is None and len(hslot.clients) >= self.config.max_clients_per_host:
                return None, "host_client_limit"
            if existing is not None:
                replaced_conn = existing.conn
            conn = BoundedConnection(
                websocket,
                label=f"dev:{device_id[:12]}",
                max_queue_frames=self.config.max_queue_frames,
                max_queue_bytes=self.config.max_queue_bytes,
            )
            conn.start()
            cslot = ClientSlot(host_id=host_id, device_id=device_id, conn_id=conn_id, conn=conn)
            hslot.clients[device_id] = cslot
            host_conn = hslot.conn

        if replaced_conn is not None:
            await replaced_conn.close(code=CLOSE_REPLACED, reason="Nueva conexión activa para este dispositivo.")

        # Notificar al host que un cliente se adjuntó
        if host_conn is not None:
            notice = make_control_message(
                "client_attached",
                host_id=host_id,
                device_id=device_id,
                conn_id=conn_id,
            )
            if not host_conn.enqueue(notice):
                await host_conn.close(code=CLOSE_BACKPRESSURE, reason="Cola del host saturada.")
                return None, "backpressure"
        return cslot, None

    async def detach_client(self, cslot: ClientSlot) -> None:
        """Desadjunta un cliente y avisa al host para cerrar su sesión E2E."""
        host_conn: BoundedConnection | None = None
        async with self._lock:
            hslot = self._hosts.get(cslot.host_id)
            if hslot is not None and hslot.clients.get(cslot.device_id) is cslot:
                del hslot.clients[cslot.device_id]
                host_conn = hslot.conn

        await cslot.conn.close()
        if host_conn is not None and not host_conn.closed:
            notice = make_control_message(
                "client_detached",
                host_id=cslot.host_id,
                device_id=cslot.device_id,
                conn_id=cslot.conn_id,
            )
            host_conn.enqueue(notice)

    async def forward_from_client(
        self,
        cslot: ClientSlot,
        raw_text: str,
        size_bytes: int,
    ) -> tuple[bool, str | None]:
        """Reenvía ciegamente un sobre `c2h` del móvil hacia el host en memoria."""
        async with self._lock:
            hslot = self._hosts.get(cslot.host_id)
            if hslot is None or hslot.conn.closed:
                return False, "host_offline"
            host_conn = hslot.conn

        if not host_conn.enqueue(raw_text, size_bytes):
            await host_conn.close(code=CLOSE_BACKPRESSURE, reason="Cola de salida del host saturada.")
            return False, "backpressure"
        return True, None

    async def forward_from_host(
        self,
        hslot: HostSlot,
        device_id: str,
        conn_id: str,
        raw_text: str,
        size_bytes: int,
    ) -> tuple[bool, str | None]:
        """Reenvía ciegamente un sobre `h2c` del host hacia el móvil adjunto."""
        async with self._lock:
            cslot = hslot.clients.get(device_id)
            if cslot is None or cslot.conn.closed or cslot.conn_id != conn_id:
                return False, "client_offline"
            client_conn = cslot.conn

        if not client_conn.enqueue(raw_text, size_bytes):
            await client_conn.close(code=CLOSE_BACKPRESSURE, reason="Cola de salida del cliente saturada.")
            await self.detach_client(cslot)
            return False, "backpressure"
        return True, None


def extract_client_ip(websocket: WebSocket) -> str:
    """Extrae la IP del cliente para límites de tasa (soporta X-Forwarded-For tras Caddy/nginx)."""
    forwarded = websocket.headers.get("x-forwarded-for", "").strip()
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first
    client = websocket.client
    return client.host if client is not None else "unknown"


def extract_bearer_token(websocket: WebSocket) -> str | None:
    auth = websocket.headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        return tok or None
    return None


def safe_close_code(exc: Any) -> int:
    code = getattr(exc, "close_code", CLOSE_POLICY)
    return code if isinstance(code, int) and 1000 <= code <= 4999 else CLOSE_POLICY
