"""Protocolo criptográfico E2E `praxeon-relay/1` (AR-09 · RM-004).

Primitivas elegidas por interoperabilidad nativa 1:1 con Web Crypto API (`crypto.subtle`)
sin dependencias JS externas:
- Identidad: ECDSA P-256 (`SECP256R1`) con firmas en formato IEEE P1363 raw `r || s` (64 bytes).
- Acuerdo efímero (secreto hacia adelante): ECDH P-256 por conexión.
- Derivación direccional: HKDF-SHA256 (`salt = SHA-256(c_nonce || h_nonce)`, 72 bytes -> `k_c2h`, `k_h2c`, `iv_c2h`, `iv_h2c`).
- Cifrado autenticado: AES-256-GCM con `nonce = iv_prefix(4B) || seq(8B BE)` y `AAD` canónico sobre la cabecera.
- Anti-replay estricto: exige `seq > last_recv_seq` (no se actualiza ante etiquetas inválidas) y vida máxima de sesión (24 h).
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import json
import secrets
import time
from typing import Any

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import (
    decode_dss_signature,
    encode_dss_signature,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PROTOCOL_VERSION = 1
PROTOCOL_LABEL = "praxeon-relay/1"
MAX_SESSION_AGE_SECONDS = 24 * 60 * 60
MAX_SEQUENCE = (1 << 53) - 1  # Seguro también en Number de JavaScript (Number.MAX_SAFE_INTEGER)


class E2EError(ValueError):
    """Error base del protocolo E2E `praxeon-relay/1`."""


class E2EHandshakeError(E2EError):
    """Fallo de verificación de identidad, firma o huella durante el handshake."""


class E2EReplayError(E2EError):
    """Trama repetida o fuera de orden (`seq <= last_recv_seq`)."""


class E2EAuthError(E2EError):
    """Fallo de verificación de etiqueta AES-256-GCM o AAD manipulado."""


class E2EExpiredError(E2EError):
    """Sesión E2E caducada (requiere un nuevo handshake efímero)."""


def b64encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64decode(data: str) -> bytes:
    try:
        return base64.b64decode(data.encode("ascii"), validate=True)
    except Exception as exc:  # noqa: BLE001 - entrada no confiable procedente del relay
        raise E2EError("Cadena base64 inválida en sobre E2E.") from exc


def encode_public_key_raw(pub: ec.EllipticCurvePublicKey) -> str:
    """Codifica una clave pública P-256 en punto SEC1 sin comprimir (65 bytes) en Base64."""
    raw = pub.public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return b64encode(raw)


def decode_public_key_raw(pub_b64: str) -> ec.EllipticCurvePublicKey:
    """Decodifica un punto SEC1 P-256 sin comprimir (65 bytes) desde Base64."""
    raw = b64decode(pub_b64)
    if len(raw) != 65 or raw[0] != 0x04:
        raise E2EHandshakeError("Clave pública P-256 inválida (se esperan 65 bytes sin comprimir).")
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
    except ValueError as exc:
        raise E2EHandshakeError("Punto de curva P-256 inválido.") from exc


def public_key_fingerprint(pub_or_b64: ec.EllipticCurvePublicKey | str) -> str:
    """Huella SHA-256 en hexadecimal minúsculas (64 chars) del punto público P-256 sin comprimir."""
    if isinstance(pub_or_b64, str):
        raw = b64decode(pub_or_b64)
        if len(raw) != 65 or raw[0] != 0x04:
            raise E2EHandshakeError("Clave pública P-256 inválida al calcular huella.")
    else:
        raw = pub_or_b64.public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint,
        )
    return hashlib.sha256(raw).hexdigest()


def sign_p1363(private_key: ec.EllipticCurvePrivateKey, data: bytes) -> str:
    """Firma ECDSA-P256-SHA256 en formato IEEE P1363 raw `r || s` (64 bytes, compatible con Web Crypto)."""
    der_sig = private_key.sign(data, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_sig)
    raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return b64encode(raw)


def verify_p1363(pub_b64: str, data: bytes, sig_b64: str) -> bool:
    """Verifica una firma ECDSA-P256-SHA256 en formato IEEE P1363 raw `r || s` (64 bytes)."""
    try:
        pub = decode_public_key_raw(pub_b64)
        raw_sig = b64decode(sig_b64)
        if len(raw_sig) != 64:
            return False
        r = int.from_bytes(raw_sig[:32], "big")
        s = int.from_bytes(raw_sig[32:], "big")
        der_sig = encode_dss_signature(r, s)
        pub.verify(der_sig, data, ec.ECDSA(hashes.SHA256()))
        return True
    except (InvalidSignature, E2EError, ValueError):
        return False


class IdentityKeyPair:
    """Par de identidad persistente ECDSA P-256 (del escritorio o del dispositivo móvil)."""

    def __init__(self, private_key: ec.EllipticCurvePrivateKey) -> None:
        self._private = private_key
        self._public = private_key.public_key()
        self.public_b64 = encode_public_key_raw(self._public)
        self.fingerprint = public_key_fingerprint(self._public)

    @classmethod
    def generate(cls) -> IdentityKeyPair:
        return cls(ec.generate_private_key(ec.SECP256R1()))

    @classmethod
    def from_pem(cls, pem_bytes: bytes) -> IdentityKeyPair:
        loaded = serialization.load_pem_private_key(pem_bytes, password=None)
        if not isinstance(loaded, ec.EllipticCurvePrivateKey) or not isinstance(loaded.curve, ec.SECP256R1):
            raise E2EHandshakeError("El archivo de identidad no contiene una clave privada P-256 válida.")
        return cls(loaded)

    def to_pem_bytes(self) -> bytes:
        return self._private.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )

    def sign(self, data: bytes) -> str:
        return sign_p1363(self._private, data)


def client_hello_transcript(
    *,
    mode: str,
    host_id: str,
    device_id: str,
    conn_id: str,
    client_eph_pub: str,
    client_nonce: str,
    client_identity_pub: str = "",
    pair_id: str = "",
) -> bytes:
    """Transcripción canónica firmada por el cliente en `client_hello` (idéntica en Python y JS)."""
    parts = [
        PROTOCOL_LABEL,
        "client_hello",
        mode,
        host_id,
        device_id,
        conn_id,
        client_eph_pub,
        client_nonce,
        client_identity_pub,
        pair_id,
    ]
    return "|".join(parts).encode("utf-8")


def server_hello_transcript(
    *,
    mode: str,
    host_id: str,
    device_id: str,
    conn_id: str,
    client_eph_pub: str,
    client_nonce: str,
    host_identity_pub: str,
    host_eph_pub: str,
    host_nonce: str,
    pair_id: str = "",
) -> bytes:
    """Transcripción canónica firmada por el host en `server_hello` (vincula ambas claves efímeras y nonces)."""
    parts = [
        PROTOCOL_LABEL,
        "server_hello",
        mode,
        host_id,
        device_id,
        conn_id,
        client_eph_pub,
        client_nonce,
        host_identity_pub,
        host_eph_pub,
        host_nonce,
        pair_id,
    ]
    return "|".join(parts).encode("utf-8")


def build_frame_aad(
    *,
    host_id: str,
    device_id: str,
    conn_id: str,
    direction: str,
    seq: int,
) -> bytes:
    """AAD canónico que liga la cabecera del sobre `praxeon-relay/1` a la etiqueta AES-256-GCM."""
    return f"{PROTOCOL_LABEL}|{host_id}|{device_id}|{conn_id}|{direction}|{seq}".encode()


def build_nonce(iv_prefix: bytes, seq: int) -> bytes:
    if len(iv_prefix) != 4:
        raise E2EError("Prefijo de nonce inválido (debe tener 4 bytes).")
    if seq < 1 or seq > MAX_SEQUENCE:
        raise E2EError(f"Secuencia fuera de rango: {seq}")
    return iv_prefix + seq.to_bytes(8, "big")


@dataclass(frozen=True)
class SessionKeyMaterial:
    k_c2h: bytes
    k_h2c: bytes
    iv_c2h: bytes
    iv_h2c: bytes


def derive_session_keys(
    *,
    shared_secret: bytes,
    client_nonce: bytes,
    host_nonce: bytes,
    host_id: str,
    device_id: str,
    conn_id: str,
) -> SessionKeyMaterial:
    """Deriva claves y prefijos de nonce direccionales mediante HKDF-SHA256."""
    salt = hashlib.sha256(client_nonce + host_nonce).digest()
    info = f"{PROTOCOL_LABEL}|{host_id}|{device_id}|{conn_id}".encode()
    okm = HKDF(
        algorithm=hashes.SHA256(),
        length=72,
        salt=salt,
        info=info,
    ).derive(shared_secret)
    return SessionKeyMaterial(
        k_c2h=okm[0:32],
        k_h2c=okm[32:64],
        iv_c2h=okm[64:68],
        iv_h2c=okm[68:72],
    )


class E2ESession:
    """Canal autenticado y cifrado AES-256-GCM con contadores monótonos por dirección."""

    def __init__(
        self,
        *,
        role: str,
        host_id: str,
        device_id: str,
        conn_id: str,
        keys: SessionKeyMaterial,
        max_age_seconds: float = MAX_SESSION_AGE_SECONDS,
        created_at: float | None = None,
    ) -> None:
        if role not in {"host", "client"}:
            raise ValueError("role debe ser 'host' o 'client'.")
        self.role = role
        self.host_id = host_id
        self.device_id = device_id
        self.conn_id = conn_id
        self._max_age = max_age_seconds
        self.created_at = created_at if created_at is not None else time.monotonic()

        if role == "client":
            self.send_dir = "c2h"
            self.recv_dir = "h2c"
            self._send_aead = AESGCM(keys.k_c2h)
            self._recv_aead = AESGCM(keys.k_h2c)
            self._send_iv_prefix = keys.iv_c2h
            self._recv_iv_prefix = keys.iv_h2c
        else:
            self.send_dir = "h2c"
            self.recv_dir = "c2h"
            self._send_aead = AESGCM(keys.k_h2c)
            self._recv_aead = AESGCM(keys.k_c2h)
            self._send_iv_prefix = keys.iv_h2c
            self._recv_iv_prefix = keys.iv_c2h

        self._send_seq = 0
        self._last_recv_seq = 0

    @property
    def send_seq(self) -> int:
        return self._send_seq

    @property
    def last_recv_seq(self) -> int:
        return self._last_recv_seq

    def is_expired(self, now: float | None = None) -> bool:
        cur = now if now is not None else time.monotonic()
        return (cur - self.created_at) >= self._max_age

    def encrypt_json(self, payload: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
        """Cifra un objeto JSON y devuelve un sobre `e2e_frame` listo para el relay."""
        if self.is_expired(now):
            raise E2EExpiredError("Sesión E2E caducada; requiere nuevo handshake.")
        if self._send_seq >= MAX_SEQUENCE:
            raise E2EExpiredError("Contador de secuencia agotado; requiere nuevo handshake.")
        next_seq = self._send_seq + 1
        nonce = build_nonce(self._send_iv_prefix, next_seq)
        aad = build_frame_aad(
            host_id=self.host_id,
            device_id=self.device_id,
            conn_id=self.conn_id,
            direction=self.send_dir,
            seq=next_seq,
        )
        plaintext = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ct = self._send_aead.encrypt(nonce, plaintext, aad)
        self._send_seq = next_seq
        return {
            "v": PROTOCOL_VERSION,
            "type": "e2e_frame",
            "host_id": self.host_id,
            "device_id": self.device_id,
            "conn_id": self.conn_id,
            "dir": self.send_dir,
            "seq": next_seq,
            "ct": b64encode(ct),
        }

    def decrypt_envelope(self, envelope: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
        """Valida cabecera, AAD, anti-replay (`seq > last_recv_seq`) y descifra el contenido JSON."""
        if self.is_expired(now):
            raise E2EExpiredError("Sesión E2E caducada; requiere nuevo handshake.")
        if envelope.get("v") != PROTOCOL_VERSION or envelope.get("type") != "e2e_frame":
            raise E2EAuthError("Tipo o versión de sobre E2E inválido.")
        if (
            envelope.get("host_id") != self.host_id
            or envelope.get("device_id") != self.device_id
            or envelope.get("conn_id") != self.conn_id
            or envelope.get("dir") != self.recv_dir
        ):
            raise E2EAuthError("La cabecera del sobre no coincide con la sesión E2E activa.")

        seq = envelope.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1 or seq > MAX_SEQUENCE:
            raise E2EAuthError("Secuencia de trama inválida.")
        if seq <= self._last_recv_seq:
            raise E2EReplayError(f"Trama repetida o fuera de orden (seq={seq} <= last={self._last_recv_seq}).")

        ct_b64 = envelope.get("ct")
        if not isinstance(ct_b64, str) or not ct_b64:
            raise E2EAuthError("Texto cifrado ausente.")
        ct = b64decode(ct_b64)
        nonce = build_nonce(self._recv_iv_prefix, seq)
        aad = build_frame_aad(
            host_id=self.host_id,
            device_id=self.device_id,
            conn_id=self.conn_id,
            direction=self.recv_dir,
            seq=seq,
        )
        try:
            plaintext = self._recv_aead.decrypt(nonce, ct, aad)
        except InvalidTag as exc:
            raise E2EAuthError("Etiqueta AES-256-GCM inválida (trama alterada o clave incorrecta).") from exc

        # Avanzar el contador anti-replay únicamente tras autenticar la trama
        self._last_recv_seq = seq
        try:
            parsed = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise E2EError("Contenido descifrado no es JSON válido.") from exc
        if not isinstance(parsed, dict):
            raise E2EError("El mensaje interno E2E debe ser un objeto JSON.")
        return parsed


class ClientHandshakeInitiator:
    """Iniciador de handshake E2E del lado cliente (útil para tests Python y clientes CLI)."""

    def __init__(
        self,
        *,
        identity: IdentityKeyPair,
        host_id: str,
        device_id: str,
        conn_id: str,
        expected_host_pub_fp: str,
        mode: str = "session",
        pair_id: str = "",
    ) -> None:
        self.identity = identity
        self.host_id = host_id
        self.device_id = device_id
        self.conn_id = conn_id
        self.expected_host_pub_fp = expected_host_pub_fp.lower().strip()
        self.mode = mode
        self.pair_id = pair_id
        self._eph_priv = ec.generate_private_key(ec.SECP256R1())
        self.client_eph_pub = encode_public_key_raw(self._eph_priv.public_key())
        self._client_nonce_bytes = secrets.token_bytes(16)
        self.client_nonce = b64encode(self._client_nonce_bytes)

    def build_client_hello(self) -> dict[str, Any]:
        client_id_pub = self.identity.public_b64 if self.mode == "pair" else ""
        transcript = client_hello_transcript(
            mode=self.mode,
            host_id=self.host_id,
            device_id=self.device_id,
            conn_id=self.conn_id,
            client_eph_pub=self.client_eph_pub,
            client_nonce=self.client_nonce,
            client_identity_pub=client_id_pub,
            pair_id=self.pair_id,
        )
        sig = self.identity.sign(transcript)
        payload: dict[str, Any] = {
            "step": "client_hello",
            "mode": self.mode,
            "client_eph_pub": self.client_eph_pub,
            "client_nonce": self.client_nonce,
            "client_sig": sig,
        }
        if self.mode == "pair":
            payload["client_identity_pub"] = client_id_pub
            payload["pair_id"] = self.pair_id
        return {
            "v": PROTOCOL_VERSION,
            "type": "e2e_handshake",
            "host_id": self.host_id,
            "device_id": self.device_id,
            "conn_id": self.conn_id,
            "dir": "c2h",
            "payload": payload,
        }

    def process_server_hello(self, envelope: dict[str, Any]) -> E2ESession:
        if envelope.get("v") != PROTOCOL_VERSION or envelope.get("type") != "e2e_handshake" or envelope.get("dir") != "h2c":
            raise E2EHandshakeError("Sobre server_hello inválido.")
        if (
            envelope.get("host_id") != self.host_id
            or envelope.get("device_id") != self.device_id
            or envelope.get("conn_id") != self.conn_id
        ):
            raise E2EHandshakeError("Cabecera de server_hello no coincide con la conexión.")

        payload = envelope.get("payload")
        if not isinstance(payload, dict) or payload.get("step") != "server_hello":
            raise E2EHandshakeError("Se esperaba step='server_hello'.")

        host_id_pub = str(payload.get("host_identity_pub") or "")
        host_eph_pub = str(payload.get("host_eph_pub") or "")
        host_nonce_b64 = str(payload.get("host_nonce") or "")
        server_sig = str(payload.get("server_sig") or "")

        # Verificar huella fijada en el QR físico (defensa contra relay/MITM que sustituya clave del host)
        actual_fp = public_key_fingerprint(host_id_pub)
        if not secrets.compare_digest(actual_fp, self.expected_host_pub_fp):
            raise E2EHandshakeError("La huella de la clave pública del host no coincide con la del emparejamiento.")

        transcript = server_hello_transcript(
            mode=self.mode,
            host_id=self.host_id,
            device_id=self.device_id,
            conn_id=self.conn_id,
            client_eph_pub=self.client_eph_pub,
            client_nonce=self.client_nonce,
            host_identity_pub=host_id_pub,
            host_eph_pub=host_eph_pub,
            host_nonce=host_nonce_b64,
            pair_id=self.pair_id,
        )
        if not verify_p1363(host_id_pub, transcript, server_sig):
            raise E2EHandshakeError("Firma del host inválida en server_hello.")

        host_nonce_bytes = b64decode(host_nonce_b64)
        if len(host_nonce_bytes) != 16:
            raise E2EHandshakeError("host_nonce inválido.")

        host_eph_key = decode_public_key_raw(host_eph_pub)
        shared = self._eph_priv.exchange(ec.ECDH(), host_eph_key)
        keys = derive_session_keys(
            shared_secret=shared,
            client_nonce=self._client_nonce_bytes,
            host_nonce=host_nonce_bytes,
            host_id=self.host_id,
            device_id=self.device_id,
            conn_id=self.conn_id,
        )
        return E2ESession(
            role="client",
            host_id=self.host_id,
            device_id=self.device_id,
            conn_id=self.conn_id,
            keys=keys,
        )


def host_accept_client_hello(
    *,
    host_identity: IdentityKeyPair,
    host_id: str,
    envelope: dict[str, Any],
    lookup_device_pub_key: Any,
    validate_pair_id: Any = None,
) -> tuple[dict[str, Any], E2ESession, dict[str, Any]]:
    """Valida `client_hello` en el escritorio, responde `server_hello` firmado y devuelve la `E2ESession`.

    - En `mode == "session"`: consulta `lookup_device_pub_key(device_id)` (debe devolver la clave pública
      P-256 registrada del dispositivo activo y no revocado).
    - En `mode == "pair"`: valida que `pair_id` exista mediante `validate_pair_id(pair_id)` y verifica
      la firma con `client_identity_pub` para cifrar el intercambio de `pair_secret` en el paso 1.
    """
    if envelope.get("v") != PROTOCOL_VERSION or envelope.get("type") != "e2e_handshake" or envelope.get("dir") != "c2h":
        raise E2EHandshakeError("Sobre client_hello inválido.")
    if envelope.get("host_id") != host_id:
        raise E2EHandshakeError("host_id del handshake no corresponde a este escritorio.")

    device_id = str(envelope.get("device_id") or "")
    conn_id = str(envelope.get("conn_id") or "")
    payload = envelope.get("payload")
    if not device_id or not conn_id or not isinstance(payload, dict) or payload.get("step") != "client_hello":
        raise E2EHandshakeError("Mensaje client_hello incompleto.")

    mode = str(payload.get("mode") or "")
    if mode not in {"session", "pair"}:
        raise E2EHandshakeError(f"Modo de handshake inválido: {mode!r}.")

    client_eph_pub = str(payload.get("client_eph_pub") or "")
    client_nonce_b64 = str(payload.get("client_nonce") or "")
    client_sig = str(payload.get("client_sig") or "")
    client_nonce_bytes = b64decode(client_nonce_b64)
    if len(client_nonce_bytes) != 16:
        raise E2EHandshakeError("client_nonce inválido.")

    pair_id = ""
    client_id_pub_field = ""
    if mode == "session":
        verify_pub_b64 = lookup_device_pub_key(device_id)
        if not verify_pub_b64:
            raise E2EHandshakeError("Dispositivo desconocido, revocado o sin clave pública E2E registrada.")
    else:
        pair_id = str(payload.get("pair_id") or "")
        client_id_pub_field = str(payload.get("client_identity_pub") or "")
        if not pair_id or not client_id_pub_field:
            raise E2EHandshakeError("Handshake de emparejamiento requiere pair_id y client_identity_pub.")
        if validate_pair_id is not None and not validate_pair_id(pair_id):
            raise E2EHandshakeError("Reto de emparejamiento inexistente, usado o caducado.")
        verify_pub_b64 = client_id_pub_field

    c_transcript = client_hello_transcript(
        mode=mode,
        host_id=host_id,
        device_id=device_id,
        conn_id=conn_id,
        client_eph_pub=client_eph_pub,
        client_nonce=client_nonce_b64,
        client_identity_pub=client_id_pub_field,
        pair_id=pair_id,
    )
    if not verify_p1363(verify_pub_b64, c_transcript, client_sig):
        raise E2EHandshakeError("Firma del cliente inválida en client_hello.")

    client_eph_key = decode_public_key_raw(client_eph_pub)
    host_eph_priv = ec.generate_private_key(ec.SECP256R1())
    host_eph_pub = encode_public_key_raw(host_eph_priv.public_key())
    host_nonce_bytes = secrets.token_bytes(16)
    host_nonce_b64 = b64encode(host_nonce_bytes)

    s_transcript = server_hello_transcript(
        mode=mode,
        host_id=host_id,
        device_id=device_id,
        conn_id=conn_id,
        client_eph_pub=client_eph_pub,
        client_nonce=client_nonce_b64,
        host_identity_pub=host_identity.public_b64,
        host_eph_pub=host_eph_pub,
        host_nonce=host_nonce_b64,
        pair_id=pair_id,
    )
    server_sig = host_identity.sign(s_transcript)

    shared = host_eph_priv.exchange(ec.ECDH(), client_eph_key)
    keys = derive_session_keys(
        shared_secret=shared,
        client_nonce=client_nonce_bytes,
        host_nonce=host_nonce_bytes,
        host_id=host_id,
        device_id=device_id,
        conn_id=conn_id,
    )
    session = E2ESession(
        role="host",
        host_id=host_id,
        device_id=device_id,
        conn_id=conn_id,
        keys=keys,
    )
    server_hello = {
        "v": PROTOCOL_VERSION,
        "type": "e2e_handshake",
        "host_id": host_id,
        "device_id": device_id,
        "conn_id": conn_id,
        "dir": "h2c",
        "payload": {
            "step": "server_hello",
            "host_identity_pub": host_identity.public_b64,
            "host_eph_pub": host_eph_pub,
            "host_nonce": host_nonce_b64,
            "server_sig": server_sig,
        },
    }
    meta = {
        "mode": mode,
        "pair_id": pair_id,
        "client_identity_pub": verify_pub_b64,
    }
    return server_hello, session, meta
