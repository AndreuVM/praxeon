"""Rutas REST de acceso remoto: emparejamiento físico QR, gestión de dispositivos, push y pausa (AR-02 · RM-002).

- Las operaciones de gobierno (emparejar, listar, revocar uno o todos, pausar/reanudar) exigen `require_local_operator`
  (solo el escritorio local; jamás accesibles desde un dispositivo remoto ni a través de proxy/relay).
- Completar emparejamiento, rotar tokens, registrar Web Push y cerrar sesión del móvil se autentican con el secreto QR de
  un solo uso o el token JWT del dispositivo (`iss == 'praxeon-remote'`).
- Al revocar un dispositivo, revocar todos o pausar el acceso remoto se cierran de inmediato los WebSockets remotos activos.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field

from praxeon.server.auth_deps import (
    INVALID_CREDENTIALS,
    REMOTE_PAUSED_DETAIL,
    get_current_tenant,
    get_remote_context,
    get_remote_device_service,
    get_remote_security_guard,
    require_local_operator,
)
from praxeon.server.schemas.common import APIResponse
from praxeon.server.services.auth_service import AuthService, TenantContext
from praxeon.server.services.remote_devices import (
    DEFAULT_PAIRING_TTL_SECONDS,
    MAX_PAIRING_TTL_SECONDS,
    MIN_PAIRING_TTL_SECONDS,
    RemoteDeviceContext,
    RemoteDeviceService,
    RemoteScope,
    RemoteTokenPair,
)
from praxeon.server.services.remote_security import RemoteSecurityGuard, rate_limit_client_key
from praxeon.server.websocket import ws_manager

router = APIRouter(prefix="/v1/remote", tags=["Remote"])
logger = logging.getLogger("praxeon.server.routes.remote")


class PairStartRequest(BaseModel):
    scope: RemoteScope = Field(default=RemoteScope.VER, description="Alcance del dispositivo: ver, controlar o total")
    device_name: str | None = Field(default=None, max_length=64, description="Nombre sugerido para el dispositivo")
    ttl_seconds: int = Field(
        default=DEFAULT_PAIRING_TTL_SECONDS,
        ge=MIN_PAIRING_TTL_SECONDS,
        le=MAX_PAIRING_TTL_SECONDS,
        description="Vigencia del reto QR en segundos (30–300, por defecto 120)",
    )
    confirm_total: bool = Field(
        default=False,
        description="Confirmación explícita obligatoria en el escritorio cuando scope == 'total' (incluye Full Access)",
    )
    relay_url: str | None = Field(
        default=None,
        max_length=256,
        description="URL opcional del relay autoalojado a incluir en el sobre QR",
    )


class PairCompleteRequest(BaseModel):
    pair_id: str | None = Field(default=None, min_length=1, max_length=128)
    pair_secret: str | None = Field(default=None, min_length=1, max_length=256)
    manual_code: str | None = Field(
        default=None,
        min_length=1,
        max_length=384,
        description="Alternativa al QR: código completo '<pair_id>.<pair_secret>'",
    )
    device_name: str | None = Field(default=None, max_length=64)


class RemoteRefreshRequest(BaseModel):
    refresh_token: str | None = Field(default=None, description="Refresh token del dispositivo si no se usa cookie")


class RemoteLogoutRequest(BaseModel):
    refresh_token: str | None = Field(default=None, description="Refresh token opcional a revocar al cerrar sesión")


class PushKeysPayload(BaseModel):
    p256dh: str = Field(..., min_length=1, max_length=256)
    auth: str = Field(..., min_length=1, max_length=128)


class PushSubscribeRequest(BaseModel):
    endpoint: str = Field(..., min_length=1, max_length=2048)
    keys: PushKeysPayload
    user_agent: str | None = Field(default=None, max_length=200)


class PushUnsubscribeRequest(BaseModel):
    endpoint: str | None = Field(default=None, max_length=2048)


def _is_secure_request(request: Request) -> bool:
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or forwarded == "https"


def _set_remote_cookies(response: Response, tokens: RemoteTokenPair, secure: bool) -> None:
    response.set_cookie(
        key=AuthService.COOKIE_ACCESS_NAME,
        value=tokens.access_token,
        max_age=tokens.expires_in,
        httponly=True,
        samesite="strict",
        secure=secure,
        path="/",
    )
    response.set_cookie(
        key=AuthService.COOKIE_REFRESH_NAME,
        value=tokens.refresh_token,
        max_age=tokens.refresh_expires_in,
        httponly=True,
        samesite="strict",
        secure=secure,
        path="/",
    )


def _clear_remote_cookies(response: Response) -> None:
    response.delete_cookie(key=AuthService.COOKIE_ACCESS_NAME, path="/")
    response.delete_cookie(key=AuthService.COOKIE_REFRESH_NAME, path="/")


def _relay_connector(request: Request | None) -> Any | None:
    if request is None:
        return None
    app = getattr(request, "app", None)
    state = getattr(app, "state", None)
    return getattr(state, "relay_connector", None)


def _resolve_remote_device(request: Request, tenant: TenantContext) -> RemoteDeviceContext | None:
    ctx = get_remote_context(request)
    if isinstance(ctx, RemoteDeviceContext):
        return ctx
    meta_ctx = tenant.metadata.get("remote_context")
    return meta_ctx if isinstance(meta_ctx, RemoteDeviceContext) else None


def _require_paired_remote_device(
    request: Request,
    tenant: TenantContext,
    remote_devices: RemoteDeviceService,
) -> RemoteDeviceContext:
    if remote_devices.is_paused:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=REMOTE_PAUSED_DETAIL)
    ctx = _resolve_remote_device(request, tenant)
    if ctx is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Las suscripciones Web Push móviles requieren un dispositivo remoto emparejado.",
        )
    return ctx


@router.get("/status", response_model=APIResponse[dict[str, Any]])
def get_remote_status(
    request: Request = None,  # type: ignore[assignment]
    _local: TenantContext = Depends(require_local_operator),
    remote_devices: RemoteDeviceService = Depends(get_remote_device_service),
) -> APIResponse[dict[str, Any]]:
    """Estado del acceso remoto para el panel del escritorio (solo local)."""
    active_devices = remote_devices.list_devices(include_revoked=False)
    connector = _relay_connector(request)
    relay_info = (
        connector.status_snapshot()
        if connector is not None
        else {"configured": False, "connected": False, "relay_url": None, "active_e2e_sessions": 0, "host_pub_fp": remote_devices.host_pub_fp}
    )
    return APIResponse(
        data={
            "host_id": remote_devices.host_id,
            "host_pub_fp": remote_devices.host_pub_fp,
            "paused": remote_devices.is_paused,
            "active_devices": len(active_devices),
            "active_ws_connections": ws_manager.active_remote_count(),
            "relay": relay_info,
        }
    )


@router.post("/pair/start", response_model=APIResponse[dict[str, Any]], status_code=status.HTTP_201_CREATED)
def start_pairing(
    req: PairStartRequest,
    _local: TenantContext = Depends(require_local_operator),
    remote_devices: RemoteDeviceService = Depends(get_remote_device_service),
) -> APIResponse[dict[str, Any]]:
    """Genera un reto de emparejamiento físico QR/manual de un solo uso (solo escritorio local)."""
    try:
        challenge = remote_devices.start_pairing(
            scope=req.scope,
            device_name=req.device_name,
            ttl_seconds=req.ttl_seconds,
            confirm_total=req.confirm_total,
            relay_url=req.relay_url,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return APIResponse(data=challenge)


@router.post("/pair/complete", response_model=APIResponse[dict[str, Any]])
def complete_pairing(
    req: PairCompleteRequest,
    request: Request,
    response: Response,
    remote_devices: RemoteDeviceService = Depends(get_remote_device_service),
    remote_guard: RemoteSecurityGuard = Depends(get_remote_security_guard),
) -> APIResponse[dict[str, Any]]:
    """Canjea un reto QR/manual válido por credenciales persistentes del dispositivo móvil."""
    if remote_devices.is_paused:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=REMOTE_PAUSED_DETAIL)

    client_key = rate_limit_client_key(request)
    allowed, retry_after = remote_guard.check_pairing(client_key)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Demasiados intentos de emparejamiento. Bloqueo temporal activo.",
            headers={"Retry-After": str(retry_after)},
        )

    pair_id = (req.pair_id or "").strip()
    pair_secret = (req.pair_secret or "").strip()
    if (not pair_id or not pair_secret) and req.manual_code:
        parts = req.manual_code.strip().split(".", 1)
        if len(parts) == 2:
            pair_id, pair_secret = parts[0].strip(), parts[1].strip()

    try:
        paired = remote_devices.complete_pairing(
            pair_id=pair_id,
            pair_secret=pair_secret,
            device_name=req.device_name,
        )
    except ValueError as exc:
        remote_guard.record_pairing(client_key, success=False)
        logger.info("Intento de emparejamiento remoto rechazado: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Código de emparejamiento inválido o caducado.",
        ) from exc

    remote_guard.record_pairing(client_key, success=True)
    token_pair = RemoteTokenPair(**paired["tokens"])
    _set_remote_cookies(response, token_pair, secure=_is_secure_request(request))
    return APIResponse(data=paired)


@router.post("/token/refresh", response_model=APIResponse[dict[str, Any]])
def refresh_remote_token(
    request: Request,
    response: Response,
    req: RemoteRefreshRequest | None = None,
    praxeon_refresh_token: str | None = Cookie(None, alias=AuthService.COOKIE_REFRESH_NAME),
    remote_devices: RemoteDeviceService = Depends(get_remote_device_service),
    remote_guard: RemoteSecurityGuard = Depends(get_remote_security_guard),
) -> APIResponse[dict[str, Any]]:
    """Rota estrictamente el refresh token de un dispositivo remoto y emite un nuevo par de tokens."""
    if remote_devices.is_paused:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=REMOTE_PAUSED_DETAIL)

    client_key = rate_limit_client_key(request)
    allowed, retry_after = remote_guard.check_auth(client_key)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Demasiados intentos de renovación remota. Inténtalo más tarde.",
            headers={"Retry-After": str(retry_after)},
        )

    cookie_token = praxeon_refresh_token if isinstance(praxeon_refresh_token, str) else None
    token = (req.refresh_token.strip() if req and req.refresh_token else None) or cookie_token
    if not token:
        remote_guard.record_auth(client_key, success=False)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token remoto no proporcionado.",
        )
    try:
        device, new_tokens = remote_devices.refresh_device_tokens(token)
    except ValueError as exc:
        remote_guard.record_auth(client_key, success=False)
        _clear_remote_cookies(response)
        logger.info("Refresh token remoto rechazado: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=INVALID_CREDENTIALS,
        ) from exc

    remote_guard.record_auth(client_key, success=True)
    _set_remote_cookies(response, new_tokens, secure=_is_secure_request(request))
    return APIResponse(data={"device": device, "tokens": new_tokens.model_dump()})


@router.post("/logout", response_model=APIResponse[dict[str, Any]])
def logout_remote_device(
    response: Response,
    req: RemoteLogoutRequest | None = None,
    praxeon_access_token: str | None = Cookie(None, alias=AuthService.COOKIE_ACCESS_NAME),
    praxeon_refresh_token: str | None = Cookie(None, alias=AuthService.COOKIE_REFRESH_NAME),
    authorization: str | None = Header(None, alias="Authorization"),
    remote_devices: RemoteDeviceService = Depends(get_remote_device_service),
) -> APIResponse[dict[str, Any]]:
    """Revoca los tokens activos del dispositivo móvil, limpia cookies y borra sus suscripciones Web Push."""
    access = praxeon_access_token if isinstance(praxeon_access_token, str) else None
    if not access and isinstance(authorization, str) and authorization.startswith("Bearer "):
        access = authorization[7:].strip()
    refresh = (req.refresh_token if req and req.refresh_token else None) or (
        praxeon_refresh_token if isinstance(praxeon_refresh_token, str) else None
    )

    device_id = (
        (remote_devices.extract_device_id_from_token(access) if access else None)
        or (remote_devices.extract_device_id_from_token(refresh) if refresh else None)
    )
    revoked_any = False
    if access:
        revoked_any = remote_devices.revoke_device_token(access) or revoked_any
    if refresh:
        revoked_any = remote_devices.revoke_device_token(refresh) or revoked_any
    if device_id and revoked_any:
        remote_devices.unregister_push_subscription(device_id)
    _clear_remote_cookies(response)
    return APIResponse(data={"logged_out": True, "revoked": revoked_any})


@router.get("/push/vapid-key", response_model=APIResponse[dict[str, Any]])
def get_remote_push_vapid_key(
    request: Request,
    tenant: TenantContext = Depends(get_current_tenant),
    remote_devices: RemoteDeviceService = Depends(get_remote_device_service),
) -> APIResponse[dict[str, Any]]:
    """Devuelve la clave pública VAPID y el estado de suscripción push del dispositivo actual."""
    ctx = _resolve_remote_device(request, tenant)
    if ctx is not None and remote_devices.is_paused:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=REMOTE_PAUSED_DETAIL)
    pub_key = remote_devices.vapid_public_key
    subs = remote_devices.list_active_push_subscriptions(device_id=ctx.device_id) if ctx is not None else []
    return APIResponse(
        data={
            "enabled": bool(pub_key),
            "public_key": pub_key,
            "subscribed": len(subs) > 0,
            "subscription_count": len(subs),
        }
    )


@router.post("/push/subscribe", response_model=APIResponse[dict[str, Any]])
def subscribe_remote_push(
    req: PushSubscribeRequest,
    request: Request,
    tenant: TenantContext = Depends(get_current_tenant),
    remote_devices: RemoteDeviceService = Depends(get_remote_device_service),
) -> APIResponse[dict[str, Any]]:
    """Registra la suscripción Web Push del navegador móvil para avisos del sistema."""
    ctx = _require_paired_remote_device(request, tenant, remote_devices)
    if remote_devices.vapid_public_key is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Notificaciones Web Push no disponibles (falta la dependencia opcional 'cryptography').",
        )
    try:
        saved = remote_devices.register_push_subscription(
            ctx.device_id,
            endpoint=req.endpoint,
            p256dh=req.keys.p256dh,
            auth=req.keys.auth,
            user_agent=req.user_agent or request.headers.get("user-agent"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return APIResponse(data={**saved, "subscribed": True})


@router.post("/push/unsubscribe", response_model=APIResponse[dict[str, Any]])
@router.delete("/push/subscribe", response_model=APIResponse[dict[str, Any]])
def unsubscribe_remote_push(
    request: Request,
    req: PushUnsubscribeRequest | None = None,
    endpoint: str | None = Query(default=None, max_length=2048),
    tenant: TenantContext = Depends(get_current_tenant),
    remote_devices: RemoteDeviceService = Depends(get_remote_device_service),
) -> APIResponse[dict[str, Any]]:
    """Elimina una o todas las suscripciones Web Push del dispositivo autenticado."""
    ctx = _require_paired_remote_device(request, tenant, remote_devices)
    target_ep = (req.endpoint if req and req.endpoint else endpoint) or None
    removed = remote_devices.unregister_push_subscription(ctx.device_id, endpoint=target_ep)
    return APIResponse(data={"unsubscribed": True, "removed": removed})


@router.post("/push/test", response_model=APIResponse[dict[str, Any]])
def send_test_remote_push(
    request: Request,
    tenant: TenantContext = Depends(get_current_tenant),
    remote_devices: RemoteDeviceService = Depends(get_remote_device_service),
) -> APIResponse[dict[str, Any]]:
    """Envía una notificación Web Push de prueba al dispositivo remoto que la solicita."""
    ctx = _require_paired_remote_device(request, tenant, remote_devices)
    subs = remote_devices.list_active_push_subscriptions(device_id=ctx.device_id)
    if not subs:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Este dispositivo no tiene ninguna suscripción Web Push registrada.",
        )
    try:
        from praxeon.server.services.web_push import WebPushSender
    except ImportError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Notificaciones Web Push no disponibles (falta 'cryptography').",
        ) from exc

    app_state = getattr(getattr(request, "app", None), "state", None)
    sender = getattr(app_state, "mobile_push_sender", None) or WebPushSender(remote_devices)
    results = sender.send_to_device(
        ctx.device_id,
        {
            "title": "PRAXEON · Notificaciones activas",
            "body": "Cuando una sesión pida confirmación humana recibirás un aviso aquí.",
            "tag": f"praxeon-test-{ctx.device_id}",
            "url": "/?tab=approvals",
            "data": {"kind": "push.test", "url": "/?tab=approvals"},
        },
    )
    sent = sum(1 for r in results if r.ok)
    gone = sum(1 for r in results if r.gone)
    failed = len(results) - sent
    return APIResponse(
        data={
            "sent": sent,
            "failed": failed,
            "gone": gone,
            "results": [
                {"status_code": r.status_code, "ok": r.ok, "gone": r.gone, "error": r.error}
                for r in results
            ],
        }
    )


@router.get("/devices", response_model=APIResponse[list[dict[str, Any]]])
def list_remote_devices(
    include_revoked: bool = False,
    _local: TenantContext = Depends(require_local_operator),
    remote_devices: RemoteDeviceService = Depends(get_remote_device_service),
) -> APIResponse[list[dict[str, Any]]]:
    """Lista los dispositivos remotos emparejados (solo escritorio local)."""
    return APIResponse(data=remote_devices.list_devices(include_revoked=include_revoked))


@router.delete("/devices/{device_id}", response_model=APIResponse[dict[str, Any]])
@router.post("/devices/{device_id}/revoke", response_model=APIResponse[dict[str, Any]])
async def revoke_remote_device(
    device_id: str,
    request: Request = None,  # type: ignore[assignment]
    _local: TenantContext = Depends(require_local_operator),
    remote_devices: RemoteDeviceService = Depends(get_remote_device_service),
) -> APIResponse[dict[str, Any]]:
    """Revoca inmediatamente un dispositivo emparejado y cierra sus WebSockets y sesiones E2E activas (solo local)."""
    revoked = remote_devices.revoke_device(device_id)
    if not revoked:
        existing = remote_devices.get_device(device_id)
        if existing is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Dispositivo remoto '{device_id}' no encontrado.",
            )
    disconnected = await ws_manager.disconnect_device(device_id, reason="Dispositivo revocado desde el escritorio.")
    connector = _relay_connector(request)
    disconnected_e2e = await connector.disconnect_device(device_id) if connector is not None else 0
    return APIResponse(
        data={
            "device_id": device_id,
            "revoked": True,
            "already_revoked": not revoked,
            "disconnected_ws": disconnected,
            "disconnected_e2e": disconnected_e2e,
        }
    )


@router.post("/devices/revoke-all", response_model=APIResponse[dict[str, Any]])
async def revoke_all_remote_devices(
    request: Request = None,  # type: ignore[assignment]
    _local: TenantContext = Depends(require_local_operator),
    remote_devices: RemoteDeviceService = Depends(get_remote_device_service),
) -> APIResponse[dict[str, Any]]:
    """Revoca todos los dispositivos emparejados y corta todos los WebSockets y túneles E2E activos (solo local)."""
    revoked_count = remote_devices.revoke_all_devices()
    disconnected = await ws_manager.disconnect_all_remote(
        reason="Todos los dispositivos remotos fueron revocados desde el escritorio."
    )
    connector = _relay_connector(request)
    disconnected_e2e = await connector.disconnect_all() if connector is not None else 0
    return APIResponse(
        data={
            "revoked_count": revoked_count,
            "disconnected_ws": disconnected,
            "disconnected_e2e": disconnected_e2e,
        }
    )


@router.post("/pause", response_model=APIResponse[dict[str, Any]])
async def pause_remote_access(
    request: Request = None,  # type: ignore[assignment]
    _local: TenantContext = Depends(require_local_operator),
    remote_devices: RemoteDeviceService = Depends(get_remote_device_service),
) -> APIResponse[dict[str, Any]]:
    """Interruptor «Pausar acceso remoto»: corta WebSockets remotos y desconecta el conector del relay sin tocar sesiones locales."""
    remote_devices.set_paused(True)
    disconnected = await ws_manager.disconnect_all_remote(reason=REMOTE_PAUSED_DETAIL)
    connector = _relay_connector(request)
    disconnected_e2e = await connector.on_pause() if connector is not None else 0
    return APIResponse(data={"paused": True, "disconnected_ws": disconnected, "disconnected_e2e": disconnected_e2e})


@router.post("/resume", response_model=APIResponse[dict[str, Any]])
def resume_remote_access(
    _local: TenantContext = Depends(require_local_operator),
    remote_devices: RemoteDeviceService = Depends(get_remote_device_service),
) -> APIResponse[dict[str, Any]]:
    """Reanuda el acceso remoto previamente pausado desde el escritorio local."""
    remote_devices.set_paused(False)
    return APIResponse(data={"paused": False})


@router.post("/host-identity/rotate", response_model=APIResponse[dict[str, Any]])
async def rotate_host_identity(
    request: Request = None,  # type: ignore[assignment]
    _local: TenantContext = Depends(require_local_operator),
    remote_devices: RemoteDeviceService = Depends(get_remote_device_service),
) -> APIResponse[dict[str, Any]]:
    """Rota el par ECDSA P-256 del escritorio y cierra las sesiones E2E en curso (solo local)."""
    rotated = remote_devices.rotate_host_identity()
    connector = _relay_connector(request)
    disconnected_e2e = await connector.disconnect_all(reason="Clave de identidad del host rotada.") if connector is not None else 0
    return APIResponse(data={**rotated, "disconnected_e2e": disconnected_e2e})


@router.post("/devices/{device_id}/rotate-operator-token", response_model=APIResponse[dict[str, Any]])
async def rotate_device_operator_token(
    device_id: str,
    request: Request = None,  # type: ignore[assignment]
    _local: TenantContext = Depends(require_local_operator),
    remote_devices: RemoteDeviceService = Depends(get_remote_device_service),
) -> APIResponse[dict[str, Any]]:
    """Rota el `X-Remote-Operator-Token` de un dispositivo activo `total` y cierra sus canales activos (solo local)."""
    try:
        new_token = remote_devices.rotate_device_operator_token(device_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    disconnected_ws = await ws_manager.disconnect_device(device_id, reason="Credenciales rotadas desde el escritorio.")
    connector = _relay_connector(request)
    disconnected_e2e = await connector.disconnect_device(device_id, reason="Credenciales rotadas.") if connector is not None else 0
    return APIResponse(
        data={
            "device_id": device_id,
            "remote_operator_token": new_token,
            "disconnected_ws": disconnected_ws,
            "disconnected_e2e": disconnected_e2e,
        }
    )


@router.get("/audit", response_model=APIResponse[list[dict[str, Any]]])
def list_remote_audit(
    limit: int = Query(default=100, ge=1, le=500),
    _local: TenantContext = Depends(require_local_operator),
    remote_guard: RemoteSecurityGuard = Depends(get_remote_security_guard),
) -> APIResponse[list[dict[str, Any]]]:
    """Devuelve las entradas recientes de auditoría remota (sin tokens ni payloads; solo escritorio local)."""
    return APIResponse(data=remote_guard.audit.read_recent(limit=limit))


@router.get("/audit/summary", response_model=APIResponse[dict[str, Any]])
def summarize_remote_audit(
    limit: int = Query(default=200, ge=1, le=500),
    _local: TenantContext = Depends(require_local_operator),
    remote_guard: RemoteSecurityGuard = Depends(get_remote_security_guard),
) -> APIResponse[dict[str, Any]]:
    """Resumen de auditoría remota con contadores por dispositivo y alertas ante anomalías (solo escritorio local)."""
    return APIResponse(data=remote_guard.audit.summarize_recent(limit=limit))
