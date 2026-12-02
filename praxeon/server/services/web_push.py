"""Notificaciones Web Push (RFC 8291 aes128gcm + RFC 8292 VAPID) para la PWA móvil de PRAXEON.

Implementado íntegramente con `cryptography` y `httpx` (ya incluidos en PRAXEON), sin dependencias nuevas:
- Clave VAPID ECDSA P-256 persistente en `remote_devices.db`.
- Cifrado extremo a extremo del payload entre este servidor y el navegador del teléfono (`aes128gcm`).
- Validación estricta anti-SSRF sobre URLs `endpoint` de suscripción.
- Despacho asíncrono no bloqueante desde `EventBus` ante `approval.requested`.
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import threading
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from praxeon.desktop.notifications import describe_event
from praxeon.domain.events import EventType, RuntimeEvent

if TYPE_CHECKING:
    from praxeon.server.services.remote_devices import RemoteDeviceService

logger = logging.getLogger("praxeon.server.web_push")

DEFAULT_VAPID_SUBJECT = "mailto:praxeon@localhost"
MAX_PUSH_ENDPOINT_LEN = 2048
MAX_PUSH_BODY_CHARS = 180
MAX_PUSH_JSON_BYTES = 3072
_RECORD_SIZE = 4096
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")
_TOPIC_RE = re.compile(r"[^A-Za-z0-9_-]+")


class WebPushValidationError(ValueError):
    """Error de validación en endpoint o claves criptográficas de una suscripción Web Push."""


@dataclass(frozen=True)
class PushDeliveryResult:
    """Resultado individual del envío a una suscripción Web Push."""

    subscription_id: str
    device_id: str
    endpoint: str
    status_code: int | None
    ok: bool
    gone: bool = False
    error: str | None = None


def b64url_encode(data: bytes) -> str:
    """Codifica bytes en base64url sin relleno `=`, compatible con Web Push / VAPID."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(data: str) -> bytes:
    """Decodifica base64url (con o sin relleno) validando el alfabeto estrictamente."""
    cleaned = (data or "").strip()
    if not cleaned or not _B64URL_RE.match(cleaned):
        raise WebPushValidationError("Cadena base64url inválida en suscripción Web Push.")
    padding = (-len(cleaned)) % 4
    if padding:
        cleaned += "=" * padding
    try:
        return base64.urlsafe_b64decode(cleaned.encode("ascii"))
    except ValueError as exc:
        raise WebPushValidationError("No se pudo decodificar la clave base64url Web Push.") from exc


def encode_vapid_public_key(private_key: ec.EllipticCurvePrivateKey) -> str:
    """Serializa la clave pública VAPID P-256 en punto SEC1 sin comprimir (65 bytes) base64url."""
    raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return b64url_encode(raw)


def generate_vapid_keypair() -> tuple[ec.EllipticCurvePrivateKey, str]:
    """Genera un par VAPID ECDSA P-256 y su clave pública en base64url."""
    priv = ec.generate_private_key(ec.SECP256R1())
    return priv, encode_vapid_public_key(priv)


def load_vapid_private_key(pem_bytes: bytes) -> tuple[ec.EllipticCurvePrivateKey, str]:
    """Carga una clave privada VAPID P-256 en formato PEM PKCS8."""
    loaded = serialization.load_pem_private_key(pem_bytes, password=None)
    if not isinstance(loaded, ec.EllipticCurvePrivateKey) or not isinstance(loaded.curve, ec.SECP256R1):
        raise ValueError("La clave VAPID almacenada no es una clave EC P-256 válida.")
    return loaded, encode_vapid_public_key(loaded)


def export_vapid_private_pem(private_key: ec.EllipticCurvePrivateKey) -> str:
    """Serializa una clave privada VAPID a PEM sin cifrar para guardarla en `remote_devices.db`."""
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")


def _parse_ip(ip_str: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(ip_str)
    except ValueError:
        return None


def validate_push_endpoint(endpoint: str, *, allow_private: bool = False) -> str:
    """Valida que `endpoint` sea una URL HTTPS pública segura (defensa anti-SSRF)."""
    cleaned = (endpoint or "").strip()
    if not cleaned or len(cleaned) > MAX_PUSH_ENDPOINT_LEN:
        raise WebPushValidationError("Endpoint de suscripción Web Push ausente o demasiado largo.")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise WebPushValidationError("El endpoint Web Push debe usar HTTPS con un host válido.")
    if parsed.username or parsed.password or parsed.fragment:
        raise WebPushValidationError("El endpoint Web Push no puede incluir credenciales ni fragmento.")

    host = parsed.hostname.strip().lower().rstrip(".")
    if not allow_private:
        if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            raise WebPushValidationError("El endpoint Web Push no puede apuntar a un host local o interno.")
        ip_obj = _parse_ip(host)
        if ip_obj is not None:
            if not ip_obj.is_global:
                raise WebPushValidationError("El endpoint Web Push no puede apuntar a una IP privada o loopback.")
        else:
            try:
                infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
            except socket.gaierror:
                infos = []
            for info in infos:
                addr = str(info[4][0]).split("%", 1)[0]
                resolved_ip = _parse_ip(addr)
                if resolved_ip is not None and not resolved_ip.is_global:
                    raise WebPushValidationError(
                        "El endpoint Web Push resuelve a una dirección privada o no enrutable."
                    )
    return cleaned


def validate_subscription_keys(p256dh: str, auth: str) -> tuple[bytes, bytes]:
    """Valida las claves `p256dh` (punto P-256 de 65 bytes) y `auth` (16 bytes) del navegador."""
    ua_pub_raw = b64url_decode(p256dh)
    if len(ua_pub_raw) != 65 or ua_pub_raw[0] != 0x04:
        raise WebPushValidationError("Clave pública `p256dh` inválida (se esperan 65 bytes P-256 sin comprimir).")
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub_raw)
    except ValueError as exc:
        raise WebPushValidationError("Punto elíptico P-256 inválido en `p256dh`.") from exc

    auth_raw = b64url_decode(auth)
    if len(auth_raw) != 16:
        raise WebPushValidationError("Secreto `auth` inválido (se esperan 16 bytes).")
    return ua_pub_raw, auth_raw


def encrypt_web_push_payload(plaintext: bytes, p256dh: str, auth: str) -> bytes:
    """Cifra una carga útil para Web Push según RFC 8291 (`aes128gcm`) y RFC 8188."""
    ua_pub_raw, auth_secret = validate_subscription_keys(p256dh, auth)
    ua_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub_raw)

    as_priv = ec.generate_private_key(ec.SECP256R1())
    as_pub_raw = as_priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    salt = secrets.token_bytes(16)
    ecdh_secret = as_priv.exchange(ec.ECDH(), ua_pub)

    key_info = b"WebPush: info\x00" + ua_pub_raw + as_pub_raw
    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=key_info,
    ).derive(ecdh_secret)

    cek = HKDF(
        algorithm=hashes.SHA256(),
        length=16,
        salt=salt,
        info=b"Content-Encoding: aes128gcm\x00",
    ).derive(ikm)
    nonce = HKDF(
        algorithm=hashes.SHA256(),
        length=12,
        salt=salt,
        info=b"Content-Encoding: nonce\x00",
    ).derive(ikm)

    # Delimitador final de registro único según RFC 8188 §2
    padded = plaintext + b"\x02"
    ciphertext = AESGCM(cek).encrypt(nonce, padded, b"")
    header = salt + _RECORD_SIZE.to_bytes(4, "big") + bytes([len(as_pub_raw)]) + as_pub_raw
    return header + ciphertext


def build_vapid_headers(
    *,
    endpoint: str,
    private_key: ec.EllipticCurvePrivateKey,
    public_b64url: str,
    subject: str = DEFAULT_VAPID_SUBJECT,
    ttl_seconds: int = 3600,
    now: float | None = None,
) -> dict[str, str]:
    """Construye la cabecera `Authorization: vapid t=..., k=...` conforme a RFC 8292 (ES256)."""
    parsed = urlsplit(endpoint)
    audience = f"{parsed.scheme.lower()}://{parsed.netloc}"
    cur = int(now if now is not None else time.time())
    exp = cur + max(60, min(int(ttl_seconds), 43200))

    header_bytes = json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode("utf-8")
    claims_bytes = json.dumps(
        {"aud": audience, "exp": exp, "sub": subject},
        separators=(",", ":"),
    ).encode("utf-8")
    signing_input = f"{b64url_encode(header_bytes)}.{b64url_encode(claims_bytes)}".encode("ascii")
    der_sig = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_sig)
    sig_raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    jwt_token = f"{signing_input.decode('ascii')}.{b64url_encode(sig_raw)}"
    return {"Authorization": f"vapid t={jwt_token}, k={public_b64url}"}


def _encode_push_json(payload: dict[str, Any]) -> bytes:
    data = dict(payload)
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) <= MAX_PUSH_JSON_BYTES:
        return raw
    body = str(data.get("body") or "")
    if len(body) > 90:
        data["body"] = body[:87] + "..."
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) <= MAX_PUSH_JSON_BYTES:
        return raw
    minimal = {
        "title": str(data.get("title") or "PRAXEON · Confirmación requerida")[:80],
        "body": "Una sesión espera tu aprobación humana.",
        "tag": str(data.get("tag") or "praxeon-approval")[:64],
        "url": str(data.get("url") or "/?tab=approvals")[:256],
    }
    return json.dumps(minimal, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _push_topic(tag: str | None) -> str | None:
    if not tag:
        return None
    cleaned = _TOPIC_RE.sub("-", tag).strip("-")
    if len(cleaned) > 32:
        cleaned = hashlib.sha256(tag.encode("utf-8")).hexdigest()[:24]
    return cleaned or None


def build_approval_push_payload(event: RuntimeEvent) -> dict[str, Any]:
    """Construye un payload mínimo y sin secretos/comandos crudos para notificación push móvil."""
    title, body = describe_event(event)
    if len(body) > MAX_PUSH_BODY_CHARS:
        body = body[: MAX_PUSH_BODY_CHARS - 3].rstrip() + "..."
    raw_sid = str(event.session_id or "").strip()
    link_sid = raw_sid[4:] if raw_sid.startswith("wfx-") else raw_sid
    target_part = str(event.node_id or event.decision_id or "pending").strip()
    tag = f"praxeon-approval-{link_sid}-{target_part}"[:128]
    url = f"/?tab=approvals&session={quote(link_sid, safe='')}" if link_sid else "/?tab=approvals"
    return {
        "title": f"PRAXEON · {title}",
        "body": body,
        "tag": tag,
        "url": url,
        "data": {
            "kind": event.type.value if hasattr(event.type, "value") else str(event.type),
            "sessionId": link_sid,
            "nodeId": event.node_id,
            "decisionId": event.decision_id,
            "url": url,
        },
    }


def build_praxis_push_payload(event: RuntimeEvent) -> dict[str, Any]:
    """Construye una notificación Web Push compacta para el resultado de un bot Praxis."""
    p = event.payload or {}
    bot_name = str(p.get("bot_name") or p.get("bot_id") or "Bot Praxis").strip()[:60]
    bot_id = str(p.get("bot_id") or "").strip()
    run_id = str(p.get("run_id") or "").strip()
    session_id = str(p.get("session_id") or event.session_id or "").strip()
    failed = event.type == EventType.PRAXIS_RUN_FAILED
    title = f"PRAXEON · Praxis falló: {bot_name}" if failed else f"PRAXEON · Praxis completado: {bot_name}"
    raw_body = str(p.get("error") or p.get("summary") or ("Revisa el historial del bot." if failed else "Ejecución finalizada.")).strip()
    if len(raw_body) > MAX_PUSH_BODY_CHARS:
        raw_body = raw_body[: MAX_PUSH_BODY_CHARS - 3].rstrip() + "..."
    tag = f"praxeon-praxis-{bot_id or 'bot'}-{run_id or 'run'}"[:128]
    url = f"/?tab=praxis&session={quote(session_id, safe='')}" if session_id else "/?tab=praxis"
    return {
        "title": title[:90],
        "body": raw_body,
        "tag": tag,
        "url": url,
        "data": {
            "kind": event.type.value if hasattr(event.type, "value") else str(event.type),
            "botId": bot_id,
            "runId": run_id,
            "sessionId": session_id,
            "url": url,
        },
    }


class WebPushSender:
    """Envía notificaciones Web Push cifradas a las suscripciones activas de dispositivos remotos."""

    def __init__(
        self,
        remote_devices: RemoteDeviceService,
        *,
        http_client: httpx.Client | None = None,
        subject: str | None = None,
        timeout: float = 5.0,
        allow_private_endpoints: bool = False,
    ) -> None:
        self._remote_devices = remote_devices
        self._http_client = http_client
        self._subject = (subject or os.environ.get("PRAXEON_VAPID_SUBJECT") or DEFAULT_VAPID_SUBJECT).strip()
        self._timeout = float(timeout)
        self._allow_private_endpoints = bool(allow_private_endpoints)

    def _post(self, url: str, *, content: bytes, headers: dict[str, str]) -> httpx.Response:
        if self._http_client is not None:
            return self._http_client.post(url, content=content, headers=headers, timeout=self._timeout, follow_redirects=False)
        with httpx.Client(timeout=self._timeout, follow_redirects=False) as client:
            return client.post(url, content=content, headers=headers)

    def send_to_subscription(
        self,
        sub: dict[str, Any],
        payload: dict[str, Any],
        *,
        ttl_seconds: int = 600,
    ) -> PushDeliveryResult:
        sub_id = str(sub["subscription_id"])
        dev_id = str(sub["device_id"])
        endpoint = str(sub["endpoint"])
        try:
            valid_endpoint = validate_push_endpoint(endpoint, allow_private=self._allow_private_endpoints)
            plaintext = _encode_push_json(payload)
            encrypted = encrypt_web_push_payload(plaintext, str(sub["p256dh"]), str(sub["auth"]))
            priv_key, pub_b64url = self._remote_devices.get_vapid_identity()
            vapid_hdrs = build_vapid_headers(
                endpoint=valid_endpoint,
                private_key=priv_key,
                public_b64url=pub_b64url,
                subject=self._subject,
                ttl_seconds=ttl_seconds,
            )
        except (WebPushValidationError, ValueError) as exc:
            self._remote_devices.mark_push_result(sub_id, ok=False, error=str(exc))
            return PushDeliveryResult(sub_id, dev_id, endpoint, None, ok=False, error=str(exc))

        headers = {
            **vapid_hdrs,
            "Content-Type": "application/octet-stream",
            "Content-Encoding": "aes128gcm",
            "TTL": str(max(60, int(ttl_seconds))),
            "Urgency": "high",
        }
        topic = _push_topic(str(payload.get("tag") or "") or None)
        if topic:
            headers["Topic"] = topic

        try:
            resp = self._post(valid_endpoint, content=encrypted, headers=headers)
        except httpx.HTTPError as exc:
            msg = str(exc) or exc.__class__.__name__
            logger.warning("Fallo de red enviando Web Push a dispositivo %s: %s", dev_id, msg)
            self._remote_devices.mark_push_result(sub_id, ok=False, error=msg[:240])
            return PushDeliveryResult(sub_id, dev_id, valid_endpoint, None, ok=False, error=msg)

        code = int(resp.status_code)
        if 200 <= code < 300:
            self._remote_devices.mark_push_result(sub_id, ok=True)
            return PushDeliveryResult(sub_id, dev_id, valid_endpoint, code, ok=True)
        if code in (404, 410):
            logger.info("Suscripción Web Push caducada (%s) para dispositivo %s; eliminando.", code, dev_id)
            self._remote_devices.mark_push_gone(valid_endpoint)
            return PushDeliveryResult(sub_id, dev_id, valid_endpoint, code, ok=False, gone=True, error=f"HTTP {code}")

        err_msg = f"HTTP {code}"
        logger.warning("Servicio Web Push rechazó envío para %s: %s", dev_id, err_msg)
        self._remote_devices.mark_push_result(sub_id, ok=False, error=err_msg)
        return PushDeliveryResult(sub_id, dev_id, valid_endpoint, code, ok=False, error=err_msg)

    def send_to_device(
        self,
        device_id: str,
        payload: dict[str, Any],
        *,
        ttl_seconds: int = 600,
    ) -> list[PushDeliveryResult]:
        if self._remote_devices.is_paused:
            return []
        subs = self._remote_devices.list_active_push_subscriptions(device_id=device_id)
        return [self.send_to_subscription(sub, payload, ttl_seconds=ttl_seconds) for sub in subs]

    def broadcast(
        self,
        payload: dict[str, Any],
        *,
        ttl_seconds: int = 600,
    ) -> list[PushDeliveryResult]:
        if self._remote_devices.is_paused:
            return []
        subs = self._remote_devices.list_active_push_subscriptions()
        return [self.send_to_subscription(sub, payload, ttl_seconds=ttl_seconds) for sub in subs]


class MobilePushNotifier:
    """Escucha `EventBus` y envía notificaciones Web Push a móviles ante `approval.requested`."""

    def __init__(
        self,
        remote_devices: RemoteDeviceService,
        sender: WebPushSender | None = None,
        *,
        dedupe_seconds: float = 30.0,
        async_dispatch: bool = True,
    ) -> None:
        self._remote_devices = remote_devices
        self._sender = sender or WebPushSender(remote_devices)
        self._dedupe_seconds = float(dedupe_seconds)
        self._async_dispatch = bool(async_dispatch)
        self._lock = threading.Lock()
        self._pending: set[tuple[str, str]] = set()
        self._recent: dict[tuple[str, str], float] = {}
        self._unsubscribe: Callable[[], None] | None = None
        self._executor: ThreadPoolExecutor | None = (
            ThreadPoolExecutor(max_workers=2, thread_name_prefix="praxeon-webpush") if self._async_dispatch else None
        )
        self._closed = False

    def attach(self, event_bus: Any) -> None:
        self.detach()
        self._unsubscribe = event_bus.subscribe(self.handle_event)

    def detach(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None

    def close(self, wait: bool = False) -> None:
        self.detach()
        with self._lock:
            self._closed = True
            ex = self._executor
            self._executor = None
        if ex is not None:
            ex.shutdown(wait=wait, cancel_futures=not wait)

    def _key(self, event: RuntimeEvent) -> tuple[str, str]:
        raw_sid = str(event.session_id or "")
        sid = raw_sid[4:] if raw_sid.startswith("wfx-") else raw_sid
        return (sid, str(event.node_id or event.decision_id or "").strip())

    def handle_event(self, event: RuntimeEvent) -> None:
        try:
            if event.type == EventType.APPROVAL_REQUESTED:
                self._on_requested(event)
            elif event.type == EventType.APPROVAL_COMPLETED:
                self._on_completed(event)
            elif event.type in (EventType.PRAXIS_RUN_COMPLETED, EventType.PRAXIS_RUN_FAILED):
                self._on_praxis_finished(event)
        except Exception:  # noqa: BLE001 - un fallo de notificación jamás debe afectar al bus del runtime
            logger.warning("Error procesando notificación móvil Web Push", exc_info=True)

    def _on_praxis_finished(self, event: RuntimeEvent) -> None:
        p = event.payload or {}
        notify_policy = str(p.get("notify_policy") or "always").strip().lower()
        if notify_policy == "silent":
            return
        if notify_policy == "on_error" and event.type != EventType.PRAXIS_RUN_FAILED:
            return
        with self._lock:
            if self._closed:
                return
            ex = self._executor
        if self._remote_devices.is_paused:
            return
        if not self._remote_devices.list_active_push_subscriptions():
            return
        payload = build_praxis_push_payload(event)
        if ex is not None:
            ex.submit(self._safe_broadcast, payload)
        else:
            self._safe_broadcast(payload)

    def _on_requested(self, event: RuntimeEvent) -> None:
        key = self._key(event)
        now = time.monotonic()
        with self._lock:
            if self._closed:
                return
            is_new = key not in self._pending
            self._pending.add(key)
            last = self._recent.get(key)
            duplicated = last is not None and (now - last) < self._dedupe_seconds
            self._recent[key] = now
            ex = self._executor
        if not is_new or duplicated:
            return
        if self._remote_devices.is_paused:
            return
        if not self._remote_devices.list_active_push_subscriptions():
            return
        payload = build_approval_push_payload(event)
        if ex is not None:
            ex.submit(self._safe_broadcast, payload)
        else:
            self._safe_broadcast(payload)

    def _on_completed(self, event: RuntimeEvent) -> None:
        key = self._key(event)
        with self._lock:
            self._pending.discard(key)

    def _safe_broadcast(self, payload: dict[str, Any]) -> None:
        try:
            self._sender.broadcast(payload)
        except Exception:  # noqa: BLE001 - aislamiento de hilo en segundo plano
            logger.warning("Error enviando Web Push en segundo plano", exc_info=True)


__all__ = [
    "DEFAULT_VAPID_SUBJECT",
    "MAX_PUSH_BODY_CHARS",
    "MAX_PUSH_ENDPOINT_LEN",
    "MAX_PUSH_JSON_BYTES",
    "MobilePushNotifier",
    "PushDeliveryResult",
    "WebPushSender",
    "WebPushValidationError",
    "b64url_decode",
    "b64url_encode",
    "build_approval_push_payload",
    "build_praxis_push_payload",
    "build_vapid_headers",
    "encode_vapid_public_key",
    "encrypt_web_push_payload",
    "export_vapid_private_pem",
    "generate_vapid_keypair",
    "load_vapid_private_key",
    "validate_push_endpoint",
    "validate_subscription_keys",
]
