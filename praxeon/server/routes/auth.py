"""Rutas y Controladores de Autenticación personal, Tokens JWT y Cookies HttpOnly (Fase 8 - ROAD-04).

Expone:
- POST /v1/auth/login: Autenticación por API Key o credenciales; emite access + refresh token (JSON + cookies HttpOnly).
- POST /v1/auth/refresh: Rotación de refresh token y emisión de nuevo access token.
- POST /v1/auth/logout: Revocación de tokens y limpieza segura de cookies HttpOnly.
- GET /v1/auth/me: Inspección del contexto del tenant actual y permisos RBAC.
"""

import logging
from typing import Any
from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from praxeon.server.auth_deps import (
    INVALID_CREDENTIALS,
    effective_client_host,
    get_auth_service,
    get_current_tenant,
    get_remote_security_guard,
    is_auth_required,
)
from praxeon.server.services.auth_service import (
    AuthService,
    Role,
    TenantContext,
    TokenPair,
)
from praxeon.server.services.remote_security import RemoteSecurityGuard, rate_limit_client_key

auth_router = APIRouter(prefix="/v1/auth", tags=["auth"])
logger = logging.getLogger(__name__)

# Rol de toda sesión iniciada con la credencial: instalación de un único usuario, que es el operador.
OPERATOR_ROLE = Role.ADMIN


class LoginRequest(BaseModel):
    api_key: str | None = Field(default=None, description="Clave API de acceso")
    tenant_id: str = Field(default="default_tenant", description="Etiqueta informativa (instalación de un único usuario; no aísla datos)")
    user_id: str = Field(default="admin", description="Identificador del usuario")
    # Sin campo `role` (auditoría S-04/S-10): PRAXEON es de un solo usuario y el rol no lo elige quien inicia sesión.
    # Quien presenta la credencial es el operador. Un `role` enviado por clientes antiguos se ignora.


class RefreshRequest(BaseModel):
    refresh_token: str | None = Field(default=None, description="Refresh token para rotación si no se usa cookie")


def _is_secure_request(request: Request) -> bool:
    """HTTPS directo o detrás de un proxy que lo indica: las cookies se marcan `Secure`."""
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or forwarded == "https"


def _set_auth_cookies(response: Response, tokens: TokenPair, secure: bool = False) -> None:
    """Configura las cookies seguras HttpOnly en la respuesta HTTP."""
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


def _clear_auth_cookies(response: Response) -> None:
    """Elimina las cookies de autenticación de la respuesta HTTP."""
    response.delete_cookie(key=AuthService.COOKIE_ACCESS_NAME, path="/")
    response.delete_cookie(key=AuthService.COOKIE_REFRESH_NAME, path="/")


@auth_router.post("/login", response_model=dict[str, Any])
def login(
    req: LoginRequest,
    request: Request,
    response: Response,
    auth_service: AuthService = Depends(get_auth_service),
    remote_guard: RemoteSecurityGuard = Depends(get_remote_security_guard),
) -> dict[str, Any]:
    """Inicia sesión emitiendo un par de tokens JWT (HS256) y cookies HttpOnly."""
    client_key = rate_limit_client_key(request)
    allowed, retry_after = remote_guard.check_auth(client_key)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Demasiados intentos de autenticación. Inténtalo más tarde.",
            headers={"Retry-After": str(retry_after)},
        )

    # La credencial es obligatoria siempre que haya una clave configurada (nunca se omite la verificación).
    if auth_service.get_configured_api_key():
        if not req.api_key or not auth_service.verify_api_key(req.api_key):
            remote_guard.record_auth(client_key, success=False)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=INVALID_CREDENTIALS,
            )
    elif is_auth_required(
        profile=getattr(request.app.state, "security_profile", None),
        client_host=effective_client_host(request),
    ):
        # Autenticación exigida pero sin clave configurada: no se emiten tokens (fail-closed).
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Servidor sin credencial configurada: no se pueden emitir tokens.",
        )

    remote_guard.record_auth(client_key, success=True)
    tokens = auth_service.issue_token_pair(
        tenant_id=req.tenant_id,
        user_id=req.user_id,
        role=OPERATOR_ROLE,
    )

    _set_auth_cookies(response, tokens, secure=_is_secure_request(request))

    return {
        "status": "success",
        "data": {
            "tokens": tokens.model_dump(),
            "tenant_id": req.tenant_id,
            "user_id": req.user_id,
            "role": OPERATOR_ROLE.value,
        },
    }


@auth_router.post("/refresh", response_model=dict[str, Any])
def refresh_token(
    request: Request,
    response: Response,
    req: RefreshRequest | None = None,
    praxeon_refresh_token: str | None = Cookie(None, alias=AuthService.COOKIE_REFRESH_NAME),
    auth_service: AuthService = Depends(get_auth_service),
    remote_guard: RemoteSecurityGuard = Depends(get_remote_security_guard),
) -> dict[str, Any]:
    """Rota el refresh token y emite un nuevo par de tokens."""
    client_key = rate_limit_client_key(request)
    allowed, retry_after = remote_guard.check_auth(client_key)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Demasiados intentos de renovación de sesión. Inténtalo más tarde.",
            headers={"Retry-After": str(retry_after)},
        )

    cookie_token = praxeon_refresh_token if isinstance(praxeon_refresh_token, str) else None
    token = (req.refresh_token if req and req.refresh_token else None) or cookie_token
    if not token:
        remote_guard.record_auth(client_key, success=False)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token no proporcionado (ni en body ni en cookie HttpOnly).",
        )

    try:
        new_tokens = auth_service.refresh_token_pair(token)
    except ValueError as e:
        remote_guard.record_auth(client_key, success=False)
        _clear_auth_cookies(response)
        logger.info("Refresh token rechazado: %s", e)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=INVALID_CREDENTIALS,
        ) from e

    remote_guard.record_auth(client_key, success=True)
    _set_auth_cookies(response, new_tokens, secure=_is_secure_request(request))

    return {
        "status": "success",
        "data": {
            "tokens": new_tokens.model_dump(),
            "tenant_id": new_tokens.tenant_id,
            "user_id": new_tokens.user_id,
            "role": new_tokens.role.value,
        },
    }


@auth_router.post("/logout", response_model=dict[str, Any])
def logout(
    response: Response,
    praxeon_access_token: str | None = Cookie(None, alias=AuthService.COOKIE_ACCESS_NAME),
    authorization: str | None = Header(None, alias="Authorization"),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict[str, Any]:
    """Revoca el token actual y limpia las cookies HttpOnly."""
    token = praxeon_access_token if isinstance(praxeon_access_token, str) else None
    if not token and isinstance(authorization, str) and authorization.startswith("Bearer "):
        token = authorization[7:].strip()

    if token:
        auth_service.revoke_token(token)

    _clear_auth_cookies(response)

    return {
        "status": "success",
        "message": "Sesión cerrada y cookies eliminadas exitosamente.",
    }


@auth_router.get("/me", response_model=dict[str, Any])
def get_me(
    tenant: TenantContext = Depends(get_current_tenant),
) -> dict[str, Any]:
    """Devuelve la información de identidad del tenant actual, sus permisos RBAC y alcance remoto si aplica."""
    is_remote = bool(tenant.metadata.get("remote") is True)
    data: dict[str, Any] = {
        "tenant_id": tenant.tenant_id,
        "user_id": tenant.user_id,
        "role": tenant.role.value,
        "permissions": [p.value for p in tenant.permissions],
        "remote": is_remote,
    }
    if is_remote:
        data["device_id"] = tenant.metadata.get("device_id")
        data["device_name"] = tenant.metadata.get("device_name")
        data["remote_scope"] = tenant.metadata.get("remote_scope")
        data["transport"] = tenant.metadata.get("transport")
    return {
        "status": "success",
        "data": data,
    }
