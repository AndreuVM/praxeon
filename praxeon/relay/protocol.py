"""Contrato de sobres y validaciones de cabecera para `praxeon-relay/1` (AR-07 · RM-003).

El relay únicamente inspecciona el sobre externo de enrutamiento (`v`, `type`, `host_id`,
`device_id`, `conn_id`, `dir`, `seq`). Jamás descifra ni persiste `ct` ni `payload`.
"""

from __future__ import annotations

import json
import re
from typing import Any

PROTOCOL_VERSION = 1
PROTOCOL_NAME = "praxeon-relay/1"

MAX_FRAME_BYTES_DEFAULT = 1_048_576  # 1 MiB (T9)

# Códigos de cierre WebSocket del relay (RFC 6455 + códigos privados 4000-4099)
CLOSE_POLICY = 1008
CLOSE_TOO_BIG = 1009
CLOSE_IDLE_TIMEOUT = 4000
CLOSE_REPLACED = 4001
CLOSE_HOST_OFFLINE = 4002
CLOSE_BACKPRESSURE = 4003
CLOSE_RATE_LIMITED = 4004

OPAQUE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")

BLIND_FORWARD_TYPES = frozenset({"e2e_handshake", "e2e_frame", "e2e_close"})
CONTROL_TYPES = frozenset({"register_host", "attach_client", "ping", "pong"})
ALL_INBOUND_TYPES = BLIND_FORWARD_TYPES | CONTROL_TYPES
VALID_DIRS = frozenset({"c2h", "h2c"})


class ProtocolError(ValueError):
    """Error de formato o validación en un sobre `praxeon-relay/1`."""

    def __init__(self, message: str, *, close_code: int = CLOSE_POLICY) -> None:
        super().__init__(message)
        self.close_code = close_code


class FrameTooLargeError(ProtocolError):
    """La trama supera el tope máximo permitido (`max_frame_bytes`)."""

    def __init__(self, size_bytes: int, limit_bytes: int) -> None:
        super().__init__(
            f"Trama demasiado grande ({size_bytes} bytes > límite de {limit_bytes} bytes).",
            close_code=CLOSE_TOO_BIG,
        )


def is_valid_opaque_id(value: Any) -> bool:
    """Valida que un identificador de enrutamiento sea una cadena opaca segura (8–128 chars URL-safe)."""
    return isinstance(value, str) and bool(OPAQUE_ID_RE.fullmatch(value))


def parse_envelope(raw_text: str, *, max_bytes: int = MAX_FRAME_BYTES_DEFAULT) -> tuple[dict[str, Any], int]:
    """Valida tamaño y cabecera JSON básica de una trama entrante sin inspeccionar texto cifrado."""
    raw_bytes = raw_text.encode("utf-8")
    size = len(raw_bytes)
    if size > max_bytes:
        raise FrameTooLargeError(size, max_bytes)

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ProtocolError("Trama JSON mal formada.") from exc

    if not isinstance(parsed, dict):
        raise ProtocolError("El sobre debe ser un objeto JSON.")

    if parsed.get("v") != PROTOCOL_VERSION:
        raise ProtocolError(f"Versión de protocolo no soportada: {parsed.get('v')!r}.")

    msg_type = parsed.get("type")
    if not isinstance(msg_type, str) or msg_type not in ALL_INBOUND_TYPES:
        raise ProtocolError(f"Tipo de mensaje no reconocido: {msg_type!r}.")

    return parsed, size


def validate_forward_envelope(
    msg: dict[str, Any],
    *,
    expected_dir: str,
    expected_host_id: str,
    expected_device_id: str | None = None,
    expected_conn_id: str | None = None,
) -> tuple[str, str, str]:
    """Valida la cabecera de enrutamiento de un sobre ciego (`e2e_handshake`, `e2e_frame`, `e2e_close`).

    Devuelve `(host_id, device_id, conn_id)` si coincide estrictamente con la identidad de la conexión;
    rechaza cualquier intento de suplantar otro `host_id`, `device_id`, `conn_id` o dirección.
    """
    direction = msg.get("dir")
    if direction != expected_dir or direction not in VALID_DIRS:
        raise ProtocolError(f"Dirección de trama inválida: se esperaba '{expected_dir}'.")

    host_id = msg.get("host_id")
    device_id = msg.get("device_id")
    conn_id = msg.get("conn_id")
    if not is_valid_opaque_id(host_id) or not is_valid_opaque_id(device_id) or not is_valid_opaque_id(conn_id):
        raise ProtocolError("Identificadores de enrutamiento inválidos en el sobre.")

    assert isinstance(host_id, str)
    assert isinstance(device_id, str)
    assert isinstance(conn_id, str)

    if host_id != expected_host_id:
        raise ProtocolError("host_id del sobre no coincide con la sesión autenticada.")
    if expected_device_id is not None and device_id != expected_device_id:
        raise ProtocolError("device_id del sobre no coincide con la sesión adjunta.")
    if expected_conn_id is not None and conn_id != expected_conn_id:
        raise ProtocolError("conn_id del sobre no coincide con la conexión activa.")

    msg_type = msg["type"]
    if msg_type == "e2e_frame":
        seq = msg.get("seq")
        ct = msg.get("ct")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise ProtocolError("El campo 'seq' de e2e_frame debe ser un entero no negativo.")
        if not isinstance(ct, str) or not ct:
            raise ProtocolError("El campo 'ct' de e2e_frame debe ser una cadena base64 no vacía.")
    elif msg_type == "e2e_handshake":
        if not isinstance(msg.get("payload"), dict):
            raise ProtocolError("El campo 'payload' de e2e_handshake debe ser un objeto JSON.")

    return host_id, device_id, conn_id


def make_control_message(msg_type: str, **fields: Any) -> str:
    """Serializa un mensaje de control del relay (`registered`, `attached`, `client_attached`, `pong`, `error`, ...)."""
    body: dict[str, Any] = {"v": PROTOCOL_VERSION, "type": msg_type}
    body.update(fields)
    return json.dumps(body, separators=(",", ":"))
