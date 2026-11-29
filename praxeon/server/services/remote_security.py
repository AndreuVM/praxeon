"""Límites de tasa, bloqueo temporal y auditoría append-only de acceso remoto (AR-04 · RM-002).

Implementa los controles de `docs/seguridad/acceso-remoto.md` §5.3:
- Emparejamiento (`/v1/remote/pair/complete`): 5 intentos/min/IP + bloqueo temporal de 10 min tras 5 fallos consecutivos.
- Autenticación (`/v1/auth/login`, `/v1/auth/refresh`, `/v1/remote/token/refresh`): 10 intentos/min/IP + bloqueo temporal
  de 10 min tras 5 fallos consecutivos (un acierto reinicia el contador de fallos consecutivos).
- Mutaciones remotas por dispositivo: 30 peticiones/min/device_id.
- Registro de auditoría append-only `<caché>/remote_audit.jsonl` (sin tokens, cabeceras, query strings ni payloads).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
import json
import logging
import math
import os
import threading
import time
from typing import Any

logger = logging.getLogger("praxeon.server.remote_security")

DEFAULT_PAIRING_MAX_PER_MIN = 5
DEFAULT_PAIRING_FAILURE_THRESHOLD = 5
DEFAULT_AUTH_MAX_PER_MIN = 10
DEFAULT_AUTH_FAILURE_THRESHOLD = 5
DEFAULT_LOCKOUT_SECONDS = 600.0
DEFAULT_MUTATION_MAX_PER_MIN = 30
DEFAULT_WINDOW_SECONDS = 60.0
_MAX_IN_MEMORY_AUDIT = 500


def _outcome_for_status(status_code: int) -> str:
    if status_code < 400:
        return "allowed"
    if status_code == 429:
        return "rate_limited"
    if status_code == 503:
        return "paused"
    if status_code in (401, 403, 426):
        return "denied"
    return "error"


def rate_limit_client_key(conn: Any) -> str:
    """Identificador estable de origen (IP del cliente o primer salto en cabeceras de proxy) para limitar tasa."""
    headers = getattr(conn, "headers", None)
    if headers is not None:
        xff = headers.get("x-forwarded-for")
        if xff:
            first = str(xff).split(",")[0].strip()
            if first:
                return first.lower()
        xri = headers.get("x-real-ip")
        if xri and str(xri).strip():
            return str(xri).strip().lower()
    client = getattr(conn, "client", None)
    host = getattr(client, "host", None) if client is not None else None
    return str(host).strip().lower() if host else "unknown"


class _BucketLimiter:
    """Ventana deslizante con bloqueo temporal opcional tras N fallos consecutivos (thread-safe)."""

    def __init__(
        self,
        *,
        max_requests: int,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        failure_threshold: int | None = None,
        lockout_seconds: float = DEFAULT_LOCKOUT_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._max_requests = max(1, int(max_requests))
        self._window = float(window_seconds)
        self._failure_threshold = failure_threshold
        self._lockout_seconds = float(lockout_seconds)
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}
        self._failures: dict[str, int] = {}
        self._locked_until: dict[str, float] = {}

    def check_and_consume(self, key: str) -> tuple[bool, int]:
        """Comprueba bloqueo temporal y ventana deslizante; si permite, registra el intento y retorna `(True, 0)`."""
        now = self._clock()
        with self._lock:
            locked_until = self._locked_until.get(key)
            if locked_until is not None:
                if now < locked_until:
                    return False, max(1, math.ceil(locked_until - now))
                self._locked_until.pop(key, None)
                self._failures.pop(key, None)

            bucket = self._hits.get(key)
            if bucket is None:
                bucket = deque()
                self._hits[key] = bucket
            cutoff = now - self._window
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self._max_requests:
                retry = max(1, math.ceil((bucket[0] + self._window) - now))
                return False, retry

            bucket.append(now)
            return True, 0

    def record_outcome(self, key: str, success: bool) -> int:
        """Actualiza fallos consecutivos; si alcanza el umbral activa bloqueo temporal y retorna sus segundos."""
        if self._failure_threshold is None:
            return 0
        now = self._clock()
        with self._lock:
            if success:
                self._failures.pop(key, None)
                self._locked_until.pop(key, None)
                return 0
            count = self._failures.get(key, 0) + 1
            self._failures[key] = count
            if count >= self._failure_threshold:
                self._locked_until[key] = now + self._lockout_seconds
                return max(1, math.ceil(self._lockout_seconds))
            return 0


class RemoteAuditLog:
    """Registro append-only JSONL de actividad remota (`<caché>/remote_audit.jsonl`) sin secretos ni payloads."""

    def __init__(self, log_path: str | None = None, max_in_memory: int = _MAX_IN_MEMORY_AUDIT) -> None:
        self.log_path = log_path
        self._lock = threading.Lock()
        self._recent: deque[dict[str, Any]] = deque(maxlen=max_in_memory)

    def record(
        self,
        *,
        method: str,
        path: str,
        status: int,
        device_id: str | None = None,
        device_name: str | None = None,
        scope: str | None = None,
        transport: str = "vpn_direct",
        workspace: str | None = None,
        session_id: str | None = None,
        execution_mode: str | None = None,
        outcome: str | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(),
            "device_id": device_id,
            "device_name": device_name,
            "scope": scope,
            "transport": transport,
            "method": method.upper(),
            "path": path,
            "workspace": workspace,
            "session_id": session_id,
            "execution_mode": execution_mode,
            "status": int(status),
            "outcome": outcome or _outcome_for_status(int(status)),
        }
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._recent.append(entry)
            if self.log_path:
                try:
                    parent = os.path.dirname(os.path.abspath(self.log_path))
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    with open(self.log_path, "a", encoding="utf-8") as fh:
                        fh.write(line + "\n")
                except OSError as exc:
                    logger.warning("No se pudo escribir en el registro de auditoría remota %s: %s", self.log_path, exc)
        return entry

    def read_recent(self, limit: int = 100) -> list[dict[str, Any]]:
        """Devuelve las últimas `limit` entradas (de memoria o desde disco si acaba de arrancar el proceso)."""
        capped = max(1, min(int(limit), _MAX_IN_MEMORY_AUDIT))
        with self._lock:
            if self._recent:
                items = list(self._recent)[-capped:]
                return list(reversed(items))
        if not self.log_path or not os.path.isfile(self.log_path):
            return []
        loaded: deque[dict[str, Any]] = deque(maxlen=capped)
        try:
            with open(self.log_path, encoding="utf-8") as fh:
                for raw in fh:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            loaded.append(parsed)
                    except ValueError:
                        continue
        except OSError:
            return []
        return list(reversed(list(loaded)))

    def summarize_recent(self, limit: int = 200) -> dict[str, Any]:
        """Genera métricas agregadas y alertas ante anomalías sobre las últimas `limit` entradas remotas."""
        entries = self.read_recent(limit=limit)
        allowed = 0
        denied = 0
        rate_limited = 0
        paused_hits = 0
        full_access_events = 0
        by_device: dict[str, dict[str, Any]] = {}

        for e in entries:
            outcome = str(e.get("outcome") or "")
            status_code = int(e.get("status") or 0)
            if outcome == "allowed":
                allowed += 1
            elif outcome == "denied" or status_code in (401, 403):
                denied += 1
            elif outcome == "rate_limited" or status_code == 429:
                rate_limited += 1
            elif outcome == "paused" or status_code == 503:
                paused_hits += 1

            if str(e.get("execution_mode") or "").lower() == "full_access":
                full_access_events += 1

            dev_id = str(e.get("device_id") or "anonimo")
            slot = by_device.setdefault(
                dev_id,
                {
                    "device_id": e.get("device_id"),
                    "device_name": e.get("device_name") or dev_id,
                    "scope": e.get("scope"),
                    "total": 0,
                    "denied": 0,
                    "rate_limited": 0,
                    "full_access": 0,
                },
            )
            slot["total"] += 1
            if outcome == "denied" or status_code in (401, 403):
                slot["denied"] += 1
            if outcome == "rate_limited" or status_code == 429:
                slot["rate_limited"] += 1
            if str(e.get("execution_mode") or "").lower() == "full_access":
                slot["full_access"] += 1

        anomalies: list[dict[str, Any]] = []
        if rate_limited > 0:
            anomalies.append(
                {
                    "code": "rate_limit_triggered",
                    "severity": "high",
                    "count": rate_limited,
                    "message": f"Se registraron {rate_limited} bloqueo(s) por límite de tasa (HTTP 429).",
                }
            )
        if denied >= 3:
            anomalies.append(
                {
                    "code": "repeated_denials",
                    "severity": "high" if denied >= 10 else "medium",
                    "count": denied,
                    "message": f"Se detectaron {denied} intento(s) remotos denegados o no autorizados (401/403).",
                }
            )
        if full_access_events > 0:
            anomalies.append(
                {
                    "code": "remote_full_access_activity",
                    "severity": "info",
                    "count": full_access_events,
                    "message": f"{full_access_events} operación(es) remota(s) en modo Full Access registradas.",
                }
            )

        return {
            "total": len(entries),
            "allowed": allowed,
            "denied": denied,
            "rate_limited": rate_limited,
            "paused": paused_hits,
            "full_access": full_access_events,
            "anomalies": anomalies,
            "by_device": list(by_device.values()),
            "entries": entries,
        }


class RemoteSecurityGuard:
    """Agrupa limitadores de tasa, bloqueos temporales y auditoría append-only por instancia de servidor."""

    def __init__(
        self,
        *,
        audit_log_path: str | None = None,
        pairing_max_per_min: int = DEFAULT_PAIRING_MAX_PER_MIN,
        pairing_failure_threshold: int = DEFAULT_PAIRING_FAILURE_THRESHOLD,
        auth_max_per_min: int = DEFAULT_AUTH_MAX_PER_MIN,
        auth_failure_threshold: int = DEFAULT_AUTH_FAILURE_THRESHOLD,
        lockout_seconds: float = DEFAULT_LOCKOUT_SECONDS,
        mutation_max_per_min: int = DEFAULT_MUTATION_MAX_PER_MIN,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.pairing_limiter = _BucketLimiter(
            max_requests=pairing_max_per_min,
            window_seconds=DEFAULT_WINDOW_SECONDS,
            failure_threshold=pairing_failure_threshold,
            lockout_seconds=lockout_seconds,
            clock=clock,
        )
        self.auth_limiter = _BucketLimiter(
            max_requests=auth_max_per_min,
            window_seconds=DEFAULT_WINDOW_SECONDS,
            failure_threshold=auth_failure_threshold,
            lockout_seconds=lockout_seconds,
            clock=clock,
        )
        self.mutation_limiter = _BucketLimiter(
            max_requests=mutation_max_per_min,
            window_seconds=DEFAULT_WINDOW_SECONDS,
            failure_threshold=None,
            lockout_seconds=0.0,
            clock=clock,
        )
        self.audit = RemoteAuditLog(log_path=audit_log_path)

    def check_pairing(self, client_key: str) -> tuple[bool, int]:
        return self.pairing_limiter.check_and_consume(client_key)

    def record_pairing(self, client_key: str, success: bool) -> int:
        return self.pairing_limiter.record_outcome(client_key, success)

    def check_auth(self, client_key: str) -> tuple[bool, int]:
        return self.auth_limiter.check_and_consume(client_key)

    def record_auth(self, client_key: str, success: bool) -> int:
        return self.auth_limiter.record_outcome(client_key, success)

    def check_device_mutation(self, device_id: str) -> tuple[bool, int]:
        return self.mutation_limiter.check_and_consume(device_id)


__all__ = [
    "DEFAULT_AUTH_FAILURE_THRESHOLD",
    "DEFAULT_AUTH_MAX_PER_MIN",
    "DEFAULT_LOCKOUT_SECONDS",
    "DEFAULT_MUTATION_MAX_PER_MIN",
    "DEFAULT_PAIRING_FAILURE_THRESHOLD",
    "DEFAULT_PAIRING_MAX_PER_MIN",
    "RemoteAuditLog",
    "RemoteSecurityGuard",
    "rate_limit_client_key",
]
