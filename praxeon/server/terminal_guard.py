"""Barreras de la API y del WebSocket de la terminal integrada (praxeon/server/terminal_guard.py, RQ-013).

Una shell abierta desde fuera de la máquina equivale a Full Access sin supervisión (plan §4, D2), así que aquí se exige más que
en el resto de la API:

- Un `Origin` solo vale si es de loopback. A diferencia de `websocket._is_origin_allowed`, no se amplía con
  `PRAXEON_ALLOWED_ORIGINS` (pensada para otros usos) ni acepta «el mismo host que la cabecera Host»: el servidor puede estar
  detrás de un nombre que un atacante también controle (DNS rebinding) y una shell no debe depender de esa lista.
- Los tickets de la terminal llevan un identificador reservado (`terminal:<id>`) que el emisor genérico de tickets de sesión no
  puede generar: un ticket de sesión nunca abre una terminal.
"""

from __future__ import annotations

import logging
from urllib.parse import urlparse

from fastapi import HTTPException, Request, status

logger = logging.getLogger("praxeon.server.terminal")

LOOPBACK_ORIGIN_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
RESERVED_TICKET_PREFIX = "terminal:"
TICKET_TTL_SECONDS = 30.0  # el cliente pide el ticket justo antes de conectar; uno sin usar caduca enseguida


def terminal_ticket_scope(terminal_id: str) -> str:
    """Identificador con el que se liga un ticket WebSocket a UNA terminal (nunca coincide con el de una sesión)."""
    return f"{RESERVED_TICKET_PREFIX}{terminal_id}"


def is_loopback_origin(origin: str | None) -> bool:
    """Sin `Origin` (CLI, scripts, pruebas: no hay una web de por medio) vale; con él, solo si es http(s) de loopback.

    `null` (páginas `file://`, iframes con sandbox) y cualquier valor ilegible se rechazan: ante la duda, fail-closed.
    """
    if origin is None:
        return True
    try:
        parsed = urlparse(origin.strip())
        host = (parsed.hostname or "").lower()
    except ValueError:  # p. ej. un IPv6 sin cerrar
        return False
    return parsed.scheme in ("http", "https") and host in LOOPBACK_ORIGIN_HOSTS


def require_loopback_origin(request: Request) -> None:
    """Dependencia FastAPI de las rutas REST de la terminal: una web de otro sitio no puede abrir, listar ni cerrar terminales."""
    origin = request.headers.get("origin")
    if not is_loopback_origin(origin):
        logger.warning("Terminal: petición rechazada por Origin no permitido (%r)", (origin or "")[:100])
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Origen no permitido para la terminal integrada.")
