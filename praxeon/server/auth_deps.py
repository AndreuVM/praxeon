"""Autenticación y perfil de seguridad del servidor web (praxeon/server/auth_deps.py).

Dependencias de FastAPI para autenticar peticiones (API key, JWT, cookie HttpOnly con defensa CSRF), exigir permisos por
ruta y decidir si la autenticación es obligatoria según el perfil. Separado de `dependencies.py` (auditoría A-03); los
nombres siguen importándose también desde `praxeon.server.dependencies` por compatibilidad.
"""

import logging
import os
import warnings
from collections.abc import Callable
from typing import Any

from fastapi import Cookie, Depends, Header, HTTPException, Request, status

from praxeon.server.dependencies import RuntimeApplicationService, get_runtime_service
from praxeon.server.services.auth_service import (
    AuthService,
    Permission,
    Role,
    ROLE_PERMISSIONS,
    TenantContext,
    constant_time_equals,
)
from praxeon.server.services.remote_devices import (
    REMOTE_SCOPE_KEY,
    RemoteDeviceContext,
    RemoteDeviceService,
    is_remote_jwt,
)
from praxeon.server.services.remote_security import RemoteSecurityGuard

logger = logging.getLogger("praxeon.server.dependencies")

# Mensaje único para cualquier credencial rechazada: no revela si falló la clave, la firma, la caducidad o la revocación
INVALID_CREDENTIALS = "Credenciales inválidas o caducadas."
REMOTE_PAUSED_DETAIL = "Acceso remoto pausado desde el escritorio."
LOCAL_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "testclient"})


def set_active_security_profile(profile: str | None) -> None:
    """Obsoleto (se retira en v2.0.0): el perfil lo fija ``create_app(profile=...)`` en la aplicación y en su servicio.

    Por compatibilidad, cambia el perfil del servicio del proceso si ya existe (nunca lo crea).
    """
    warnings.warn(
        "set_active_security_profile está en desuso: el perfil lo fija create_app(profile=...) (se retira en v2.0.0).",
        DeprecationWarning,
        stacklevel=2,
    )
    from praxeon.server import dependencies
    from praxeon.server.bootstrap import resolve_security_profile

    service = dependencies._runtime_service_instance
    if service is not None:
        service.security_profile = resolve_security_profile(profile)


def get_active_security_profile() -> str | None:
    """Obsoleto (se retira en v2.0.0): perfil del servicio del proceso, si existe; usa ``service.security_profile``."""
    from praxeon.server import dependencies

    service = dependencies._runtime_service_instance
    return getattr(service, "security_profile", None) if service is not None else None


def _warn_dev_auth_once(request: Request | None) -> None:
    """Avisa una vez por aplicación de que se atiende sin autenticación (perfil dev desde localhost)."""
    state = getattr(getattr(request, "app", None), "state", None)
    if state is None:
        return
    if not getattr(state, "dev_auth_warned", False):
        logger.warning("WARNING: PRAXEON running without API key authentication. Do not use in production.")
        state.dev_auth_warned = True


PROXY_HEADERS = ("x-forwarded-for", "forwarded", "x-real-ip")


def get_injected_remote_context(conn: Any) -> RemoteDeviceContext | None:
    """Devuelve el `RemoteDeviceContext` inyectado en `scope['praxeon.remote']` por el conector ASGI en proceso."""
    if conn is None:
        return None
    scope = getattr(conn, "scope", None)
    if not isinstance(scope, dict):
        return None
    ctx = scope.get(REMOTE_SCOPE_KEY)
    return ctx if isinstance(ctx, RemoteDeviceContext) else None


def effective_client_host(conn: Any) -> str | None:
    """Host del cliente para decidir si es local.

    Prioridad fail-closed:
    1. Si el conector en proceso inyectó `scope['praxeon.remote']`, SIEMPRE se trata como externo aunque el socket sea loopback (T2).
    2. Si llegan cabeceras de proxy inverso, el peer TCP no es el cliente real: se trata como externo ("proxied").
    3. En caso contrario, el host del peer TCP.
    """
    injected = get_injected_remote_context(conn)
    if injected is not None:
        return f"remote:{injected.transport}"
    headers = getattr(conn, "headers", None)
    if headers is not None and any(headers.get(h) for h in PROXY_HEADERS):
        return "proxied"
    client = getattr(conn, "client", None)
    return client.host if client else None


def is_local_request(conn: Any) -> bool:
    """True únicamente para peticiones locales directas sin contexto de dispositivo remoto ni proxy inverso."""
    if conn is None:
        return False
    if get_injected_remote_context(conn) is not None:
        return False
    state = getattr(conn, "state", None)
    if state is not None and getattr(state, "remote_context", None) is not None:
        return False
    host = effective_client_host(conn)
    return bool(host and host.lower() in LOCAL_LOOPBACK_HOSTS)


def get_remote_context(conn: Any) -> RemoteDeviceContext | None:
    """Contexto de dispositivo remoto asociado a la petición o WebSocket actual, si procede."""
    if conn is None:
        return None
    state = getattr(conn, "state", None)
    if state is not None:
        ctx = getattr(state, "remote_context", None)
        if isinstance(ctx, RemoteDeviceContext):
            return ctx
    return get_injected_remote_context(conn)


def enforce_cookie_csrf(request: Any, token_from_cookie: bool) -> None:
    """Defensa CSRF para autenticación por cookie: en métodos mutantes, un `Origin` de otro sitio se rechaza.

    Las peticiones con cabecera explícita (Authorization / X-API-Key) no son vulnerables a CSRF.
    """
    if not token_from_cookie or request is None or request.method in ("GET", "HEAD", "OPTIONS"):
        return
    origin = request.headers.get("origin")
    if origin:
        from urllib.parse import urlparse

        if urlparse(origin).netloc.lower() != (request.headers.get("host") or "").lower():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Origen no permitido para una petición autenticada por cookie (protección CSRF).",
            )


def is_auth_required(profile: str | None = None, client_host: str | None = None) -> bool:
    """Determina si la autenticación por API key es obligatoria.
    
    Es obligatoria si:
    1. PRAXEON_PROFILE == 'production' o PRAXEON_ENV == 'production' (o perfil activo == 'production').
    2. PRAXEON_REQUIRE_AUTH == '1' / 'true'.
    3. PRAXEON_API_KEY está configurada explícitamente en el entorno.
    4. La petición proviene de una interfaz de red externa (no localhost/loopback).
    """
    if client_host and client_host.lower() not in ("127.0.0.1", "localhost", "::1", "testclient"):
        return True
    from praxeon.server.bootstrap import resolve_security_profile

    prof = resolve_security_profile(profile)
    if prof == "production":
        return True
    if os.environ.get("PRAXEON_REQUIRE_AUTH", "").strip().lower() in ("1", "true", "yes"):
        return True
    if bool(os.environ.get("PRAXEON_API_KEY", "").strip()):
        return True
    return False




def get_auth_service(runtime: RuntimeApplicationService = Depends(get_runtime_service)) -> AuthService:
    """Dependency para inyectar la instancia de AuthService del runtime."""
    return runtime.get_auth_service()


def get_remote_device_service(runtime: RuntimeApplicationService = Depends(get_runtime_service)) -> RemoteDeviceService:
    """Dependency para inyectar la instancia de RemoteDeviceService del runtime."""
    return runtime.get_remote_device_service()


def get_remote_security_guard(runtime: RuntimeApplicationService = Depends(get_runtime_service)) -> RemoteSecurityGuard:
    """Dependency para inyectar el controlador de límites de tasa y auditoría remota del runtime."""
    return runtime.get_remote_security_guard()


def _tenant_from_remote_context(ctx: RemoteDeviceContext) -> TenantContext:
    """Construye un `TenantContext` estrictamente acotado al alcance del dispositivo remoto (nunca ADMIN)."""
    return TenantContext(
        tenant_id="remote_device",
        user_id=f"device:{ctx.device_id}",
        role=ctx.scope.rbac_role(),
        permissions=ctx.scope.permissions(),
        metadata={
            "remote": True,
            "device_id": ctx.device_id,
            "device_name": ctx.device_name,
            "remote_scope": ctx.scope.value,
            "transport": ctx.transport,
            "remote_context": ctx,
            **({"jti": ctx.jti} if ctx.jti else {}),
        },
    )


def get_current_tenant(
    request: Request = None,  # type: ignore[assignment]  # FastAPI lo inyecta por su clase: `Request | None` no es válido
    x_api_key: str | None = Header(None, alias="X-API-Key"),
    authorization: str | None = Header(None, alias="Authorization"),
    praxeon_access_token: str | None = Cookie(None, alias=AuthService.COOKIE_ACCESS_NAME),
    auth_service: AuthService = Depends(get_auth_service),
    remote_devices: RemoteDeviceService = Depends(get_remote_device_service),
) -> TenantContext:
    """Dependency que autentica e inyecta el TenantContext con RBAC desde ASGI remoto, JWT, Cookie o API Key."""
    remote_svc = (
        remote_devices
        if isinstance(remote_devices, RemoteDeviceService)
        else get_runtime_service().get_remote_device_service()
    )

    # 0. Identidad remota inyectada por el conector ASGI en proceso (scope["praxeon.remote"]): nunca hereda loopback
    injected = get_injected_remote_context(request)
    if injected is not None:
        if remote_svc.is_paused:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=REMOTE_PAUSED_DETAIL,
            )
        try:
            active_ctx = remote_svc.verify_active_context(injected)
        except ValueError as e:
            logger.info("Contexto remoto ASGI rechazado: %s", e)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=INVALID_CREDENTIALS,
                headers={"WWW-Authenticate": "Bearer"},
            ) from e
        if request is not None:
            request.state.remote_context = active_ctx
        return _tenant_from_remote_context(active_ctx)

    app_profile = getattr(request.app.state, "security_profile", None) if (request and hasattr(request, "app") and hasattr(request.app, "state")) else None
    client_host = effective_client_host(request) if request else None
    required = is_auth_required(profile=app_profile, client_host=client_host)

    cookie_val = praxeon_access_token if isinstance(praxeon_access_token, str) else None
    api_key_val = x_api_key if isinstance(x_api_key, str) else None
    auth_val = authorization if isinstance(authorization, str) else None
    service = auth_service if isinstance(auth_service, AuthService) else get_runtime_service().get_auth_service()

    # 1. Intentar token desde cookie HttpOnly o API Key
    token = cookie_val or api_key_val
    enforce_cookie_csrf(request, bool(cookie_val) and not api_key_val)

    # 2. Intentar token desde cabeceras
    if not token and auth_val:
        if auth_val.startswith("Bearer "):
            token = auth_val[7:].strip()
        else:
            token = auth_val.strip()

    if not required and not token:
        # Modo dev sin autenticación obligatoria
        _warn_dev_auth_once(request)
        return TenantContext(
            tenant_id="dev_tenant",
            user_id="dev_user",
            role=Role.ADMIN,
            permissions=ROLE_PERMISSIONS[Role.ADMIN],
        )

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Autenticación requerida: proporcione cookie 'praxeon_access_token', 'Authorization: Bearer <token>' o 'X-API-Key'.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Si parece un JWT (3 segmentos)
    if token.count(".") == 2:
        if is_remote_jwt(token):
            try:
                ctx = remote_svc.authenticate_device_jwt(token)
            except ValueError as e:
                logger.info("JWT de dispositivo remoto rechazado: %s", e)
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail=INVALID_CREDENTIALS,
                    headers={"WWW-Authenticate": "Bearer"},
                ) from e
            if remote_svc.is_paused:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=REMOTE_PAUSED_DETAIL,
                )
            if request is not None:
                request.state.remote_context = ctx
            return _tenant_from_remote_context(ctx)
        try:
            return service.authenticate_jwt(token)
        except ValueError as e:
            # El motivo (caducado, revocado, firma…) va al log, no al cliente (auditoría S-13)
            logger.info("JWT rechazado: %s", e)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=INVALID_CREDENTIALS,
                headers={"WWW-Authenticate": "Bearer"},
            ) from e

    # Si es una API Key estática
    expected_key = os.environ.get("PRAXEON_API_KEY")
    if expected_key and constant_time_equals(token, expected_key):
        return TenantContext(
            tenant_id="default_tenant",
            user_id="admin_apikey",
            role=Role.ADMIN,
            permissions=ROLE_PERMISSIONS[Role.ADMIN],
        )

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=INVALID_CREDENTIALS,
        headers={"WWW-Authenticate": "Bearer"},
    )


def require_local_operator(
    request: Request,
    tenant: TenantContext = Depends(get_current_tenant),
) -> TenantContext:
    """Exige que la petición provenga del escritorio local (loopback sin proxy ni dispositivo remoto)."""
    if (
        not is_local_request(request)
        or tenant.metadata.get("remote") is True
        or not tenant.has_permission(Permission.ADMIN_SETTINGS)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Esta operación solo está permitida desde el escritorio local.",
        )
    return tenant


def require_permission(permission: Permission) -> Callable[..., TenantContext]:
    """Dependency factory para enforcing declarativo de permisos RBAC en rutas FastAPI."""
    def _perm_checker(tenant: TenantContext = Depends(get_current_tenant)) -> TenantContext:
        if not tenant.has_permission(permission):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permiso insuficiente: se requiere '{permission.value}'.",
            )
        return tenant
    return _perm_checker


def require_route_permission(read: Permission, write: Permission) -> Callable[..., TenantContext]:
    """Dependency para routers: exige `read` en GET/HEAD/OPTIONS y `write` en métodos mutantes."""
    def _checker(
        request: Request,
        tenant: TenantContext = Depends(get_current_tenant),
    ) -> TenantContext:
        needed = read if request.method in ("GET", "HEAD", "OPTIONS") else write
        if not tenant.has_permission(needed):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permiso insuficiente: se requiere '{needed.value}'.",
            )
        return tenant
    return _checker


def verify_api_key(
    request: Request = None,  # type: ignore[assignment]  # FastAPI lo inyecta por su clase: `Request | None` no es válido
    x_api_key: str | None = Header(None, alias="X-API-Key"),
    authorization: str | None = Header(None, alias="Authorization"),
    praxeon_access_token: str | None = Cookie(None, alias=AuthService.COOKIE_ACCESS_NAME),
    auth_service: AuthService = Depends(get_auth_service),
    remote_devices: RemoteDeviceService = Depends(get_remote_device_service),
) -> str | None:
    """Dependency de FastAPI para validar la presencia y autenticidad de API Key, JWT local o dispositivo remoto."""
    remote_svc = (
        remote_devices
        if isinstance(remote_devices, RemoteDeviceService)
        else get_runtime_service().get_remote_device_service()
    )

    injected = get_injected_remote_context(request)
    if injected is not None:
        if remote_svc.is_paused:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=REMOTE_PAUSED_DETAIL,
            )
        try:
            active_ctx = remote_svc.verify_active_context(injected)
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=INVALID_CREDENTIALS,
                headers={"WWW-Authenticate": "Bearer"},
            ) from e
        if request is not None:
            request.state.remote_context = active_ctx
        return f"remote:{active_ctx.device_id}"

    app_profile = getattr(request.app.state, "security_profile", None) if (request and hasattr(request, "app") and hasattr(request.app, "state")) else None
    client_host = effective_client_host(request) if request else None
    required = is_auth_required(profile=app_profile, client_host=client_host)
    expected_key = os.environ.get("PRAXEON_API_KEY")

    cookie_val = praxeon_access_token if isinstance(praxeon_access_token, str) else None
    api_key_val = x_api_key if isinstance(x_api_key, str) else None
    auth_val = authorization if isinstance(authorization, str) else None
    service = auth_service if isinstance(auth_service, AuthService) else get_runtime_service().get_auth_service()

    # Extraer token de cookie o cabeceras
    token = cookie_val or api_key_val
    enforce_cookie_csrf(request, bool(cookie_val) and not api_key_val)
    if not token and auth_val:
        if auth_val.startswith("Bearer "):
            token = auth_val[7:].strip()
        else:
            token = auth_val.strip()

    if not required and not token:
        _warn_dev_auth_once(request)
        return None

    if not token:
        if not expected_key:
            logger.error("Fallo de seguridad evitado: Autenticación requerida pero no hay PRAXEON_API_KEY configurada.")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Error de configuración del servidor: Autenticación requerida pero no se ha establecido PRAXEON_API_KEY.",
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Autenticación requerida: proporcione 'X-API-Key' o 'Authorization: Bearer <token>'.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 1. Si es un JWT válido (dispositivo remoto o local)
    if token.count(".") == 2:
        if is_remote_jwt(token):
            try:
                ctx = remote_svc.authenticate_device_jwt(token)
            except ValueError as e:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail=INVALID_CREDENTIALS,
                    headers={"WWW-Authenticate": "Bearer"},
                ) from e
            if remote_svc.is_paused:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=REMOTE_PAUSED_DETAIL,
                )
            if request is not None:
                request.state.remote_context = ctx
            return token
        try:
            service.authenticate_jwt(token)
            return token
        except ValueError:
            pass

    # 2. Si es una API Key estática
    if expected_key and constant_time_equals(token, expected_key):
        return token

    # Si no había expected_key pero tampoco es JWT válido
    if not expected_key:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error de configuración del servidor: Autenticación requerida pero no se ha establecido PRAXEON_API_KEY.",
        )

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=INVALID_CREDENTIALS,
        headers={"WWW-Authenticate": "Bearer"},
    )
