"""Middleware ASGI puro para seguridad remota: límite de mutaciones por dispositivo, TLS opcional y auditoría JSONL (AR-04).

Opera directamente a nivel ASGI sin tamponar cuerpos ni interferir con WebSockets ni respuestas en streaming:
- Si `PRAXEON_REQUIRE_TLS=1`, rechaza peticiones HTTP remotas directas sin HTTPS (`426 Upgrade Required`).
- Limita mutaciones de dispositivos remotos a 30 peticiones/min/dispositivo (`429 Too Many Requests` + `Retry-After`).
- Registra en `<caché>/remote_audit.jsonl` toda petición remota (`/v1/*` externa o de dispositivo emparejado) sin incluir
  tokens, cabeceras, query strings ni cuerpos.
"""

from __future__ import annotations

from http.cookies import SimpleCookie
import json
import os
import re
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from praxeon.server.auth_deps import LOCAL_LOOPBACK_HOSTS, PROXY_HEADERS
from praxeon.server.dependencies import RuntimeApplicationService, get_runtime_service
from praxeon.server.services.auth_service import AuthService
from praxeon.server.services.remote_devices import (
    REMOTE_SCOPE_KEY,
    RemoteDeviceContext,
    is_remote_jwt,
)

_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_AUTH_OWN_LIMIT_PATHS = frozenset({
    "/v1/remote/pair/complete",
    "/v1/remote/token/refresh",
    "/v1/remote/logout",
    "/v1/auth/login",
    "/v1/auth/refresh",
})
_SESSION_PATH_RE = re.compile(r"^/v1/sessions/([^/]+)")
_NON_SESSION_SEGMENTS = frozenset({"run", "clear"})


def _headers_map(scope: Scope) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw_k, raw_v in scope.get("headers") or ():
        key = raw_k.decode("latin-1").lower()
        val = raw_v.decode("latin-1")
        if key in out:
            out[key] = f"{out[key]}, {val}"
        else:
            out[key] = val
    return out


def _cookie_token(cookie_header: str | None) -> str | None:
    if not cookie_header:
        return None
    jar: SimpleCookie = SimpleCookie()
    try:
        jar.load(cookie_header)
    except Exception:  # noqa: BLE001 - cabecera Cookie malformada: se ignora sin romper la petición
        return None
    morsel = jar.get(AuthService.COOKIE_ACCESS_NAME)
    return morsel.value if morsel is not None and morsel.value else None


def _extract_remote_jwt(headers: dict[str, str]) -> str | None:
    cookie_tok = _cookie_token(headers.get("cookie"))
    if cookie_tok and cookie_tok.count(".") == 2 and is_remote_jwt(cookie_tok):
        return cookie_tok
    auth = headers.get("authorization") or headers.get("x-api-key") or ""
    tok = auth[7:].strip() if auth.startswith("Bearer ") else auth.strip()
    if tok and tok.count(".") == 2 and is_remote_jwt(tok):
        return tok
    return None


def _is_external_http(scope: Scope, headers: dict[str, str]) -> bool:
    if isinstance(scope.get(REMOTE_SCOPE_KEY), RemoteDeviceContext):
        return True
    if any(headers.get(h) for h in PROXY_HEADERS):
        return True
    client = scope.get("client")
    host = client[0] if isinstance(client, (tuple, list)) and client else None
    return bool(host and str(host).lower() not in LOCAL_LOOPBACK_HOSTS)


def _is_https(scope: Scope, headers: dict[str, str]) -> bool:
    scheme = str(scope.get("scheme") or "http").lower()
    if scheme == "https":
        return True
    forwarded_proto = (headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return forwarded_proto == "https"


def _session_id_from_path(path: str) -> str | None:
    m = _SESSION_PATH_RE.match(path)
    if not m:
        return None
    candidate = m.group(1)
    return None if candidate in _NON_SESSION_SEGMENTS else candidate


def _service_from_scope(scope: Scope) -> RuntimeApplicationService:
    app = scope.get("app")
    state = getattr(app, "state", None)
    svc = getattr(state, "service", None)
    if isinstance(svc, RuntimeApplicationService):
        return svc
    return get_runtime_service()


async def _send_json(send: Send, status_code: int, payload: dict[str, Any], extra_headers: list[tuple[bytes, bytes]] | None = None) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers: list[tuple[bytes, bytes]] = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": status_code, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class RemoteSecurityMiddleware:
    """Middleware ASGI para rate limit de mutaciones por dispositivo, TLS estricto opt-in y auditoría remota."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "")
        method = str(scope.get("method") or "GET").upper()
        headers = _headers_map(scope)
        service = _service_from_scope(scope)
        guard = service.get_remote_security_guard()
        remote_devices = service.get_remote_device_service()

        injected = scope.get(REMOTE_SCOPE_KEY)
        injected_ctx = injected if isinstance(injected, RemoteDeviceContext) else None
        external_http = _is_external_http(scope, headers)

        # 1. Opt-in estricto TLS para despliegues expuestos (no bloquea /health ni relay E2E ya cifrado)
        require_tls = os.environ.get("PRAXEON_REQUIRE_TLS", "").strip().lower() in ("1", "true", "yes")
        is_relay_e2e = injected_ctx is not None and injected_ctx.transport == "relay_e2e"
        if require_tls and external_http and not is_relay_e2e and path not in ("/health", "/v1/health"):
            if not _is_https(scope, headers):
                await _send_json(
                    send,
                    426,
                    {"detail": "Se requiere HTTPS (TLS) para el acceso remoto (PRAXEON_REQUIRE_TLS=1)."},
                    extra_headers=[(b"upgrade", b"TLS/1.2")],
                )
                guard.audit.record(
                    method=method,
                    path=path,
                    status=426,
                    transport="vpn_direct",
                    session_id=_session_id_from_path(path),
                    outcome="denied",
                )
                return

        # 2. Límite de mutaciones por dispositivo remoto (30/min/dispositivo)
        pre_ctx: RemoteDeviceContext | None = injected_ctx
        if pre_ctx is None and method in _MUTATING_METHODS and path not in _AUTH_OWN_LIMIT_PATHS:
            raw_rjwt = _extract_remote_jwt(headers)
            if raw_rjwt:
                try:
                    pre_ctx = remote_devices.authenticate_device_jwt(raw_rjwt)
                except ValueError:
                    pre_ctx = None

        if pre_ctx is not None and method in _MUTATING_METHODS and path not in _AUTH_OWN_LIMIT_PATHS:
            allowed, retry_after = guard.check_device_mutation(pre_ctx.device_id)
            if not allowed:
                await _send_json(
                    send,
                    429,
                    {"detail": "Demasiadas peticiones de escritura desde este dispositivo. Espera unos segundos."},
                    extra_headers=[(b"retry-after", str(retry_after).encode("ascii"))],
                )
                guard.audit.record(
                    method=method,
                    path=path,
                    status=429,
                    device_id=pre_ctx.device_id,
                    device_name=pre_ctx.device_name,
                    scope=pre_ctx.scope.value,
                    transport=pre_ctx.transport,
                    session_id=_session_id_from_path(path),
                    outcome="rate_limited",
                )
                return

        # 3. Ejecutar la aplicación capturando el código de estado para auditoría remota
        status_code = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message.get("type") == "http.response.start":
                status_code = int(message.get("status", 500))
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            state = scope.get("state")
            state_dict = state if isinstance(state, dict) else {}
            final_ctx = state_dict.get("remote_context")
            if not isinstance(final_ctx, RemoteDeviceContext):
                final_ctx = pre_ctx or injected_ctx

            should_audit = final_ctx is not None or (external_http and path.startswith("/v1/"))
            if should_audit and path not in ("/health", "/v1/health"):
                guard.audit.record(
                    method=method,
                    path=path,
                    status=status_code,
                    device_id=final_ctx.device_id if final_ctx else None,
                    device_name=final_ctx.device_name if final_ctx else None,
                    scope=final_ctx.scope.value if final_ctx else None,
                    transport=final_ctx.transport if final_ctx else "vpn_direct",
                    workspace=str(state_dict["audit_workspace"]) if state_dict.get("audit_workspace") else None,
                    session_id=(
                        str(state_dict["audit_session_id"])
                        if state_dict.get("audit_session_id")
                        else _session_id_from_path(path)
                    ),
                    execution_mode=(
                        str(state_dict["audit_execution_mode"])
                        if state_dict.get("audit_execution_mode")
                        else None
                    ),
                )


__all__ = ["RemoteSecurityMiddleware"]
