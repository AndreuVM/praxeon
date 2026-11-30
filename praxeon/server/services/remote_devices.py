"""Identidad persistente de dispositivos remotos, emparejamiento físico QR y alcances (AR-02 · RM-002).

Separa la confianza del escritorio local (token efímero de `praxeon app` o clave local) de los dispositivos remotos:
- Almacén SQLite independiente (`<caché>/remote_devices.db`) con secreto JWT persistente propio (`praxeon-remote`),
  de modo que los dispositivos emparejados sobreviven a reinicios del escritorio sin debilitar el token efímero local.
- Emparejamiento físico obligatorio iniciado en el escritorio con secreto de un solo uso (>= 128 bits) y TTL estricto.
- Alcances por dispositivo (`ver`, `controlar`, `total`) que intersectan sobre RBAC sin conceder nunca `ADMIN_SETTINGS`.
- Credencial de operador remoto separada (`scrypt`) para alcance `total` (Full Access D10), nunca intercambiable con
  `PRAXEON_API_KEY` ni `PRAXEON_OPERATOR_KEY`.
- Revocación individual y masiva persistente más estado de pausa global («Pausar acceso remoto»).
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from enum import Enum
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from typing import Any, Literal
import uuid

from pydantic import BaseModel, ConfigDict

from praxeon.env import env_setting
from praxeon.server.services.auth_service import (
    Permission,
    Role,
    constant_time_equals,
    encode_jwt_hs256,
)
from praxeon.sqlite_base import MEMORY, SqliteStore

logger = logging.getLogger("praxeon.server.remote_devices")

REMOTE_JWT_ISSUER = "praxeon-remote"
REMOTE_SCOPE_KEY = "praxeon.remote"
DEFAULT_PAIRING_TTL_SECONDS = 120
MIN_PAIRING_TTL_SECONDS = 30
MAX_PAIRING_TTL_SECONDS = 300
DEFAULT_ACCESS_TTL_SECONDS = 900
DEFAULT_REFRESH_TTL_SECONDS = 604800
_LAST_SEEN_THROTTLE_SECONDS = 30.0
_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32


class RemoteScope(str, Enum):
    """Alcance otorgado físicamente en el escritorio a un dispositivo remoto (docs/seguridad/acceso-remoto.md §5.1)."""

    VER = "ver"
    CONTROLAR = "controlar"
    TOTAL = "total"

    def allows_write(self) -> bool:
        """Indica si el dispositivo puede lanzar misiones, controlarlas o aprobar decisiones no-Full-Access."""
        return self in (RemoteScope.CONTROLAR, RemoteScope.TOTAL)

    def allows_full_access(self) -> bool:
        """Solo el alcance `total` puede iniciar, escribir o confirmar en sesiones Full Access (D10)."""
        return self == RemoteScope.TOTAL

    def rbac_role(self) -> Role:
        """Rol RBAC base (nunca ADMIN: los permisos efectivos se restringen a `permissions()`)."""
        if self == RemoteScope.VER:
            return Role.VIEWER
        return Role.OPERATOR

    def permissions(self) -> set[Permission]:
        """Conjunto exacto de permisos RBAC concedidos al alcance (nunca incluye ADMIN_SETTINGS ni borrado)."""
        base = {
            Permission.SESSION_READ,
            Permission.AGENT_READ,
            Permission.WORKFLOW_READ,
        }
        if self in (RemoteScope.CONTROLAR, RemoteScope.TOTAL):
            base.update({Permission.SESSION_CREATE, Permission.SESSION_EXECUTE})
        return base


class RemoteDeviceContext(BaseModel):
    """Identidad y alcance verificados de un cliente remoto (VPN/túnel o conector ASGI en proceso)."""

    model_config = ConfigDict(frozen=True)

    device_id: str
    device_name: str
    scope: RemoteScope
    transport: Literal["vpn_direct", "relay_e2e"] = "vpn_direct"
    verified: bool = True
    remote: Literal[True] = True
    jti: str | None = None


class RemoteTokenPair(BaseModel):
    """Par de tokens JWT (acceso corto + refresh rotativo) propios de un dispositivo remoto."""

    model_config = ConfigDict(frozen=True)

    access_token: str
    refresh_token: str
    token_type: str = "Bearer"
    expires_in: int = DEFAULT_ACCESS_TTL_SECONDS
    refresh_expires_in: int = DEFAULT_REFRESH_TTL_SECONDS
    device_id: str
    scope: RemoteScope


def _b64url_decode(data: str) -> bytes:
    padding = 4 - (len(data) % 4)
    if padding and padding != 4:
        data += "=" * padding
    return base64.urlsafe_b64decode(data.encode("utf-8"))


def is_remote_jwt(token: str) -> bool:
    """Inspecciona sin confiar en la firma si el JWT declara `iss == 'praxeon-remote'` para enrutar su verificación."""
    parts = token.strip().split(".")
    if len(parts) != 3:
        return False
    try:
        payload = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False
    return isinstance(payload, dict) and payload.get("iss") == REMOTE_JWT_ISSUER


def decode_remote_jwt_hs256(token: str, secret_key: str) -> dict[str, Any]:
    """Verifica firma HS256, algoritmo, expiración y emisor `praxeon-remote` de un JWT de dispositivo."""
    parts = token.strip().split(".")
    if len(parts) != 3:
        raise ValueError("Token JWT remoto malformado.")

    segment1, segment2, segment3 = parts
    try:
        header = json.loads(_b64url_decode(segment1).decode("utf-8"))
        provided_sig = _b64url_decode(segment3)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("Codificación inválida en token JWT remoto.") from exc

    if not isinstance(header, dict) or header.get("alg") != "HS256":
        raise ValueError("Algoritmo JWT remoto no permitido.")

    signing_input = f"{segment1}.{segment2}".encode()
    expected_sig = hmac.new(secret_key.encode("utf-8"), signing_input, hashlib.sha256).digest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise ValueError("Firma criptográfica del token JWT remoto inválida.")

    try:
        payload = json.loads(_b64url_decode(segment2).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("Carga útil inválida en token JWT remoto.") from exc

    if not isinstance(payload, dict):
        raise ValueError("Carga útil JWT remota no es un objeto JSON.")

    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool):
        raise ValueError("Token JWT remoto sin expiración válida.")
    if time.time() > exp:
        raise ValueError("Token JWT remoto caducado.")
    if payload.get("iss") != REMOTE_JWT_ISSUER or payload.get("remote") is not True:
        raise ValueError("Emisor o marca remota del token JWT no válida.")

    return payload


def _hash_pairing_secret(pepper: str, salt_hex: str, secret_value: str) -> str:
    msg = f"{salt_hex}:{secret_value}".encode()
    return hmac.new(pepper.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _hash_operator_secret(secret_value: str, salt_hex: str | None = None) -> tuple[str, str]:
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    digest = hashlib.scrypt(
        secret_value.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return digest.hex(), salt.hex()


def _sanitize_device_name(name: str | None, fallback: str = "Dispositivo móvil") -> str:
    cleaned = " ".join((name or "").split()).strip()
    if not cleaned:
        return fallback
    return cleaned[:64]


def _iso_from_ts(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=UTC).isoformat()


class RemoteDeviceStore(SqliteStore):
    """Almacén SQLite versionado para dispositivos emparejados, retos QR, revocaciones, push y estado de pausa."""

    DEFAULT_DB_NAME = "remote_devices.db"
    BUSY_TIMEOUT_SECONDS = 5.0
    ROW_FACTORY = sqlite3.Row
    MIGRATIONS = (
        (
            """
            CREATE TABLE IF NOT EXISTS remote_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS devices (
                device_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                scope TEXT NOT NULL,
                created_at REAL NOT NULL,
                last_seen_at REAL,
                revoked_at REAL,
                operator_key_hash TEXT,
                operator_key_salt TEXT,
                token_version INTEGER NOT NULL DEFAULT 1
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS pairing_challenges (
                pair_id TEXT PRIMARY KEY,
                secret_hash TEXT NOT NULL,
                secret_salt TEXT NOT NULL,
                scope TEXT NOT NULL,
                device_name_hint TEXT,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                consumed_at REAL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS revoked_device_jtis (
                jti TEXT PRIMARY KEY,
                device_id TEXT NOT NULL,
                exp REAL NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_revoked_device_jtis_exp ON revoked_device_jtis (exp)",
            "CREATE INDEX IF NOT EXISTS idx_pairing_expires ON pairing_challenges (expires_at)",
        ),
        (
            "ALTER TABLE devices ADD COLUMN e2e_pub_key TEXT",
        ),
        (
            """
            CREATE TABLE IF NOT EXISTS device_push_subscriptions (
                subscription_id TEXT PRIMARY KEY,
                device_id TEXT NOT NULL,
                endpoint TEXT NOT NULL UNIQUE,
                p256dh TEXT NOT NULL,
                auth TEXT NOT NULL,
                user_agent TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                last_sent_at REAL,
                last_error TEXT
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_push_subs_device ON device_push_subscriptions (device_id)",
        ),
    )

    def __init__(self, db_path: str | None = None) -> None:
        super().__init__(db_path=db_path)
        if self.db_path != MEMORY and os.name != "nt":
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                logger.debug("No se pudieron ajustar permisos 0600 en %s", self.db_path)

    def get_or_create_meta(self, key: str, default_factory: Any) -> str:
        with self._lock:
            conn = self._get_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute("SELECT value FROM remote_meta WHERE key = ?", (key,)).fetchone()
                    if row is not None:
                        conn.commit()
                        return str(row["value"])
                    val = str(default_factory())
                    conn.execute("INSERT INTO remote_meta (key, value) VALUES (?, ?)", (key, val))
                    conn.commit()
                    return val
                except BaseException:
                    conn.rollback()
                    raise
            finally:
                self._close_conn(conn)

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            conn = self._get_connection()
            try:
                row = conn.execute("SELECT value FROM remote_meta WHERE key = ?", (key,)).fetchone()
                return str(row["value"]) if row is not None else None
            finally:
                self._close_conn(conn)

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            conn = self._get_connection()
            try:
                with conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO remote_meta (key, value) VALUES (?, ?)",
                        (key, value),
                    )
            finally:
                self._close_conn(conn)

    def create_pairing_challenge(
        self,
        *,
        pair_id: str,
        secret_hash: str,
        secret_salt: str,
        scope: RemoteScope,
        device_name_hint: str | None,
        created_at: float,
        expires_at: float,
    ) -> None:
        with self._lock:
            conn = self._get_connection()
            try:
                with conn:
                    conn.execute(
                        "DELETE FROM pairing_challenges WHERE expires_at < ? OR consumed_at IS NOT NULL",
                        (created_at,),
                    )
                    conn.execute(
                        """
                        INSERT INTO pairing_challenges
                            (pair_id, secret_hash, secret_salt, scope, device_name_hint, created_at, expires_at, consumed_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                        """,
                        (
                            pair_id,
                            secret_hash,
                            secret_salt,
                            scope.value,
                            device_name_hint,
                            created_at,
                            expires_at,
                        ),
                    )
            finally:
                self._close_conn(conn)

    def has_valid_pairing_challenge(self, pair_id: str, now: float) -> bool:
        """Comprueba sin consumir si un reto de emparejamiento existe, no ha caducado ni ha sido usado."""
        with self._lock:
            conn = self._get_connection()
            try:
                row = conn.execute(
                    """
                    SELECT expires_at, consumed_at
                    FROM pairing_challenges
                    WHERE pair_id = ?
                    """,
                    (pair_id,),
                ).fetchone()
                return row is not None and row["consumed_at"] is None and float(row["expires_at"]) >= now
            finally:
                self._close_conn(conn)

    def consume_pairing_and_create_device(
        self,
        *,
        pair_id: str,
        pair_secret: str,
        pepper: str,
        device_name: str | None,
        now: float,
        e2e_pub_key: str | None = None,
    ) -> tuple[dict[str, Any], str | None]:
        """Consume atómicamente un reto QR válido y crea el dispositivo persistente en la misma transacción."""
        with self._lock:
            conn = self._get_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(
                        """
                        SELECT pair_id, secret_hash, secret_salt, scope, device_name_hint, expires_at, consumed_at
                        FROM pairing_challenges
                        WHERE pair_id = ?
                        """,
                        (pair_id,),
                    ).fetchone()
                    if row is None or row["consumed_at"] is not None or float(row["expires_at"]) < now:
                        conn.rollback()
                        raise ValueError("Código de emparejamiento inválido o caducado.")

                    expected_hash = str(row["secret_hash"])
                    candidate_hash = _hash_pairing_secret(pepper, str(row["secret_salt"]), pair_secret)
                    if not hmac.compare_digest(candidate_hash, expected_hash):
                        conn.rollback()
                        raise ValueError("Código de emparejamiento inválido o caducado.")

                    scope = RemoteScope(str(row["scope"]))
                    final_name = _sanitize_device_name(device_name or row["device_name_hint"])
                    device_id = f"dev_{uuid.uuid4().hex}"

                    operator_token: str | None = None
                    op_hash: str | None = None
                    op_salt: str | None = None
                    if scope == RemoteScope.TOTAL:
                        operator_token = f"rop_{secrets.token_urlsafe(24)}"
                        op_hash, op_salt = _hash_operator_secret(operator_token)

                    conn.execute(
                        "UPDATE pairing_challenges SET consumed_at = ? WHERE pair_id = ?",
                        (now, pair_id),
                    )
                    conn.execute(
                        """
                        INSERT INTO devices
                            (device_id, name, scope, created_at, last_seen_at, revoked_at,
                             operator_key_hash, operator_key_salt, token_version, e2e_pub_key)
                        VALUES (?, ?, ?, ?, ?, NULL, ?, ?, 1, ?)
                        """,
                        (device_id, final_name, scope.value, now, now, op_hash, op_salt, e2e_pub_key),
                    )
                    conn.commit()
                    record = {
                        "device_id": device_id,
                        "name": final_name,
                        "scope": scope.value,
                        "created_at": now,
                        "last_seen_at": now,
                        "revoked_at": None,
                        "has_operator_key": op_hash is not None,
                        "e2e_pub_key": e2e_pub_key,
                        "token_version": 1,  # nosec B105 - contador entero de versión de credenciales, no es una contraseña
                    }
                    return record, operator_token
                except BaseException:
                    if bool(conn.in_transaction):
                        conn.rollback()
                    raise
            finally:
                self._close_conn(conn)

    def get_device_row(self, device_id: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._get_connection()
            try:
                row = conn.execute(
                    """
                    SELECT device_id, name, scope, created_at, last_seen_at, revoked_at,
                           operator_key_hash, operator_key_salt, token_version, e2e_pub_key
                    FROM devices
                    WHERE device_id = ?
                    """,
                    (device_id,),
                ).fetchone()
                return dict(row) if row is not None else None
            finally:
                self._close_conn(conn)

    def list_device_rows(self, include_revoked: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._get_connection()
            try:
                sql = (
                    "SELECT device_id, name, scope, created_at, last_seen_at, revoked_at, "
                    "operator_key_hash, token_version, e2e_pub_key FROM devices "
                )
                if not include_revoked:
                    sql += "WHERE revoked_at IS NULL "
                sql += "ORDER BY created_at DESC"
                rows = conn.execute(sql).fetchall()
                return [dict(r) for r in rows]
            finally:
                self._close_conn(conn)

    def rotate_device_operator_key(self, device_id: str, op_hash: str, op_salt: str, now: float) -> bool:
        """Rota el hash del token de operador e incrementa token_version para un dispositivo activo 'total'."""
        with self._lock:
            conn = self._get_connection()
            try:
                with conn:
                    cur = conn.execute(
                        """
                        UPDATE devices
                        SET operator_key_hash = ?, operator_key_salt = ?,
                            token_version = token_version + 1, last_seen_at = ?
                        WHERE device_id = ? AND revoked_at IS NULL AND scope = ?
                        """,
                        (op_hash, op_salt, now, device_id, RemoteScope.TOTAL.value),
                    )
                    return cur.rowcount > 0
            finally:
                self._close_conn(conn)

    def touch_last_seen(self, device_id: str, now: float) -> None:
        with self._lock:
            conn = self._get_connection()
            try:
                with conn:
                    conn.execute(
                        "UPDATE devices SET last_seen_at = ? WHERE device_id = ? AND revoked_at IS NULL",
                        (now, device_id),
                    )
            finally:
                self._close_conn(conn)

    def revoke_device(self, device_id: str, now: float) -> bool:
        with self._lock:
            conn = self._get_connection()
            try:
                with conn:
                    cur = conn.execute(
                        """
                        UPDATE devices
                        SET revoked_at = ?, token_version = token_version + 1
                        WHERE device_id = ? AND revoked_at IS NULL
                        """,
                        (now, device_id),
                    )
                    conn.execute("DELETE FROM device_push_subscriptions WHERE device_id = ?", (device_id,))
                    return cur.rowcount > 0
            finally:
                self._close_conn(conn)

    def revoke_all_devices(self, now: float) -> int:
        with self._lock:
            conn = self._get_connection()
            try:
                with conn:
                    cur = conn.execute(
                        """
                        UPDATE devices
                        SET revoked_at = ?, token_version = token_version + 1
                        WHERE revoked_at IS NULL
                        """,
                        (now,),
                    )
                    conn.execute("DELETE FROM device_push_subscriptions")
                    return int(cur.rowcount)
            finally:
                self._close_conn(conn)

    def is_jti_revoked(self, jti: str) -> bool:
        with self._lock:
            conn = self._get_connection()
            try:
                row = conn.execute("SELECT 1 FROM revoked_device_jtis WHERE jti = ?", (jti,)).fetchone()
                return row is not None
            finally:
                self._close_conn(conn)

    def revoke_jti(self, jti: str, device_id: str, exp: float, now: float) -> None:
        with self._lock:
            conn = self._get_connection()
            try:
                with conn:
                    conn.execute("DELETE FROM revoked_device_jtis WHERE exp < ?", (now,))
                    conn.execute(
                        "INSERT OR REPLACE INTO revoked_device_jtis (jti, device_id, exp) VALUES (?, ?, ?)",
                        (jti, device_id, exp),
                    )
            finally:
                self._close_conn(conn)

    def consume_refresh_jti_atomic(
        self,
        *,
        jti: str,
        device_id: str,
        token_version: int,
        exp: float,
        now: float,
    ) -> dict[str, Any]:
        """Verifica dispositivo activo + rotación estricta de un solo uso del refresh token en transacción atómica."""
        with self._lock:
            conn = self._get_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    existing = conn.execute("SELECT 1 FROM revoked_device_jtis WHERE jti = ?", (jti,)).fetchone()
                    if existing is not None:
                        conn.rollback()
                        raise ValueError("Refresh token remoto revocado o ya utilizado.")

                    dev = conn.execute(
                        """
                        SELECT device_id, name, scope, created_at, last_seen_at, revoked_at,
                               operator_key_hash, token_version
                        FROM devices
                        WHERE device_id = ?
                        """,
                        (device_id,),
                    ).fetchone()
                    if dev is None or dev["revoked_at"] is not None:
                        conn.rollback()
                        raise ValueError("Dispositivo remoto revocado o inexistente.")
                    if int(dev["token_version"]) != token_version:
                        conn.rollback()
                        raise ValueError("Versión de credenciales del dispositivo remota inválida.")

                    conn.execute("DELETE FROM revoked_device_jtis WHERE exp < ?", (now,))
                    conn.execute(
                        "INSERT INTO revoked_device_jtis (jti, device_id, exp) VALUES (?, ?, ?)",
                        (jti, device_id, exp),
                    )
                    conn.execute(
                        "UPDATE devices SET last_seen_at = ? WHERE device_id = ?",
                        (now, device_id),
                    )
                    conn.commit()
                    return dict(dev)
                except BaseException:
                    if bool(conn.in_transaction):
                        conn.rollback()
                    raise
            finally:
                self._close_conn(conn)

    def upsert_push_subscription(
        self,
        *,
        subscription_id: str,
        device_id: str,
        endpoint: str,
        p256dh: str,
        auth: str,
        user_agent: str | None,
        now: float,
    ) -> dict[str, Any]:
        """Registra o actualiza una suscripción Web Push asociada a un dispositivo remoto activo."""
        with self._lock:
            conn = self._get_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    dev = conn.execute(
                        "SELECT device_id, revoked_at FROM devices WHERE device_id = ?",
                        (device_id,),
                    ).fetchone()
                    if dev is None or dev["revoked_at"] is not None:
                        conn.rollback()
                        raise ValueError("Dispositivo remoto revocado o desconocido.")
                    conn.execute(
                        """
                        INSERT INTO device_push_subscriptions
                            (subscription_id, device_id, endpoint, p256dh, auth, user_agent,
                             created_at, updated_at, last_sent_at, last_error)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                        ON CONFLICT(endpoint) DO UPDATE SET
                            device_id = excluded.device_id,
                            p256dh = excluded.p256dh,
                            auth = excluded.auth,
                            user_agent = excluded.user_agent,
                            updated_at = excluded.updated_at,
                            last_error = NULL
                        """,
                        (subscription_id, device_id, endpoint, p256dh, auth, user_agent, now, now),
                    )
                    row = conn.execute(
                        """
                        SELECT subscription_id, device_id, endpoint, p256dh, auth, user_agent,
                               created_at, updated_at, last_sent_at, last_error
                        FROM device_push_subscriptions
                        WHERE endpoint = ?
                        """,
                        (endpoint,),
                    ).fetchone()
                    conn.commit()
                    if row is None:
                        raise ValueError("No se pudo leer la suscripción Web Push registrada.")
                    return dict(row)
                except BaseException:
                    if bool(conn.in_transaction):
                        conn.rollback()
                    raise
            finally:
                self._close_conn(conn)

    def delete_push_subscription(self, *, device_id: str, endpoint: str | None = None) -> int:
        """Elimina una suscripción concreta (o todas las del dispositivo) de `device_push_subscriptions`."""
        with self._lock:
            conn = self._get_connection()
            try:
                with conn:
                    if endpoint:
                        cur = conn.execute(
                            "DELETE FROM device_push_subscriptions WHERE device_id = ? AND endpoint = ?",
                            (device_id, endpoint),
                        )
                    else:
                        cur = conn.execute(
                            "DELETE FROM device_push_subscriptions WHERE device_id = ?",
                            (device_id,),
                        )
                    return int(cur.rowcount)
            finally:
                self._close_conn(conn)

    def delete_push_subscription_by_endpoint(self, endpoint: str) -> int:
        with self._lock:
            conn = self._get_connection()
            try:
                with conn:
                    cur = conn.execute(
                        "DELETE FROM device_push_subscriptions WHERE endpoint = ?",
                        (endpoint,),
                    )
                    return int(cur.rowcount)
            finally:
                self._close_conn(conn)

    def list_push_subscriptions(
        self,
        *,
        device_id: str | None = None,
        active_only: bool = True,
    ) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._get_connection()
            try:
                sql = (
                    "SELECT s.subscription_id, s.device_id, s.endpoint, s.p256dh, s.auth, "
                    "s.user_agent, s.created_at, s.updated_at, s.last_sent_at, s.last_error "
                    "FROM device_push_subscriptions s "
                    "JOIN devices d ON d.device_id = s.device_id "
                )
                clauses: list[str] = []
                params: list[Any] = []
                if active_only:
                    clauses.append("d.revoked_at IS NULL")
                if device_id is not None:
                    clauses.append("s.device_id = ?")
                    params.append(device_id)
                if clauses:
                    sql += "WHERE " + " AND ".join(clauses) + " "
                sql += "ORDER BY s.updated_at DESC"
                rows = conn.execute(sql, params).fetchall()
                return [dict(r) for r in rows]
            finally:
                self._close_conn(conn)

    def count_push_subscriptions_by_device(self) -> dict[str, int]:
        with self._lock:
            conn = self._get_connection()
            try:
                rows = conn.execute(
                    """
                    SELECT s.device_id, COUNT(*) AS cnt
                    FROM device_push_subscriptions s
                    JOIN devices d ON d.device_id = s.device_id
                    WHERE d.revoked_at IS NULL
                    GROUP BY s.device_id
                    """
                ).fetchall()
                return {str(r["device_id"]): int(r["cnt"]) for r in rows}
            finally:
                self._close_conn(conn)

    def mark_push_delivery(self, subscription_id: str, *, sent_at: float | None = None, error: str | None = None) -> None:
        with self._lock:
            conn = self._get_connection()
            try:
                with conn:
                    if sent_at is not None:
                        conn.execute(
                            "UPDATE device_push_subscriptions SET last_sent_at = ?, last_error = NULL WHERE subscription_id = ?",
                            (sent_at, subscription_id),
                        )
                    else:
                        conn.execute(
                            "UPDATE device_push_subscriptions SET last_error = ? WHERE subscription_id = ?",
                            (error, subscription_id),
                        )
            finally:
                self._close_conn(conn)


class RemoteDeviceService:
    """Servicio de dominio para identidad persistente de dispositivos remotos, emparejamiento QR y revocación."""

    def __init__(
        self,
        db_path: str | None = None,
        jwt_secret: str | None = None,
    ) -> None:
        self._store = RemoteDeviceStore(db_path=db_path)
        self._lock = threading.Lock()
        env_secret = (os.environ.get("PRAXEON_REMOTE_JWT_SECRET") or "").strip() or None
        self._jwt_secret = (
            jwt_secret
            or env_secret
            or self._store.get_or_create_meta("jwt_secret", lambda: secrets.token_urlsafe(48))
        )
        self._host_id = self._store.get_or_create_meta("host_id", lambda: uuid.uuid4().hex)
        paused_raw = self._store.get_meta("remote_paused")
        self._paused = paused_raw == "1"
        self._last_seen_cache: dict[str, float] = {}
        self._host_identity: Any | None = None
        self._vapid_identity: tuple[Any, str] | None = None

    @property
    def host_id(self) -> str:
        """Identificador opaco de 128 bits de esta instalación (sin hostname ni usuario del SO)."""
        return self._host_id

    def get_host_identity(self) -> Any:
        """Devuelve (o crea de forma persistente) el par de identidad ECDSA P-256 del escritorio."""
        with self._lock:
            if self._host_identity is not None:
                return self._host_identity
        from praxeon.server.remote_e2e import IdentityKeyPair

        pem_str = self._store.get_or_create_meta(
            "host_identity_pem",
            lambda: IdentityKeyPair.generate().to_pem_bytes().decode("ascii"),
        )
        identity = IdentityKeyPair.from_pem(pem_str.encode("ascii"))
        with self._lock:
            self._host_identity = identity
        return identity

    @property
    def host_pub_fp(self) -> str | None:
        """Huella SHA-256 de la clave pública E2E del host (None si no está instalado `cryptography`)."""
        try:
            identity = self.get_host_identity()
            return str(identity.fingerprint)
        except ImportError:
            return None

    def get_vapid_identity(self) -> tuple[Any, str]:
        """Devuelve (o crea de forma persistente) el par VAPID P-256 para notificaciones Web Push."""
        with self._lock:
            if self._vapid_identity is not None:
                return self._vapid_identity
        from praxeon.server.services.web_push import (
            export_vapid_private_pem,
            generate_vapid_keypair,
            load_vapid_private_key,
        )

        def _create_pem() -> str:
            priv, _pub = generate_vapid_keypair()
            return export_vapid_private_pem(priv)

        pem_str = self._store.get_or_create_meta("vapid_private_pem", _create_pem)
        pair = load_vapid_private_key(pem_str.encode("ascii"))
        with self._lock:
            self._vapid_identity = pair
        return pair

    @property
    def vapid_public_key(self) -> str | None:
        """Clave pública VAPID en base64url (None si falta `cryptography`)."""
        try:
            _priv, pub_b64url = self.get_vapid_identity()
            return pub_b64url
        except ImportError:
            return None

    def rotate_host_identity(self) -> dict[str, str]:
        """Rota el par ECDSA P-256 del escritorio; invalida la huella anterior en clientes no re-emparejados."""
        from praxeon.server.remote_e2e import IdentityKeyPair

        old_fp = self.host_pub_fp or ""
        fresh = IdentityKeyPair.generate()
        self._store.set_meta("host_identity_pem", fresh.to_pem_bytes().decode("ascii"))
        with self._lock:
            self._host_identity = fresh
        return {
            "previous_fingerprint": old_fp,
            "new_fingerprint": fresh.fingerprint,
            "host_identity_pub": fresh.public_b64,
        }

    def rotate_device_operator_token(self, device_id: str) -> str:
        """Rota el token de operador remoto (`rop_…`) de un dispositivo activo con alcance `total`."""
        new_token = f"rop_{secrets.token_urlsafe(24)}"
        op_hash, op_salt = _hash_operator_secret(new_token)
        updated = self._store.rotate_device_operator_key(device_id, op_hash, op_salt, time.time())
        if not updated:
            raise ValueError(f"No existe un dispositivo activo con alcance 'total' para '{device_id}'.")
        return new_token

    def has_valid_pairing_challenge(self, pair_id: str) -> bool:
        """Indica si `pair_id` corresponde a un reto QR vigente y sin consumir."""
        if not pair_id:
            return False
        return self._store.has_valid_pairing_challenge(pair_id.strip(), time.time())

    def get_device_e2e_pub_key(self, device_id: str) -> str | None:
        """Devuelve la clave pública P-256 registrada de un dispositivo activo y no revocado."""
        row = self._store.get_device_row(device_id)
        if row is None or row.get("revoked_at") is not None:
            return None
        val = row.get("e2e_pub_key")
        return str(val) if isinstance(val, str) and val.strip() else None

    @property
    def is_paused(self) -> bool:
        """True cuando el operador pulsó «Pausar acceso remoto» desde el escritorio."""
        with self._lock:
            return self._paused

    def set_paused(self, paused: bool) -> bool:
        """Activa o desactiva el corte inmediato de acceso remoto (persistente entre reinicios)."""
        flag = bool(paused)
        self._store.set_meta("remote_paused", "1" if flag else "0")
        with self._lock:
            self._paused = flag
        return flag

    def _public_device(self, row: dict[str, Any], push_subscriptions: int = 0) -> dict[str, Any]:
        return {
            "device_id": str(row["device_id"]),
            "name": str(row["name"]),
            "scope": str(row["scope"]),
            "active": row.get("revoked_at") is None,
            "created_at": _iso_from_ts(float(row["created_at"])),
            "last_seen_at": _iso_from_ts(float(row["last_seen_at"])) if row.get("last_seen_at") is not None else None,
            "revoked_at": _iso_from_ts(float(row["revoked_at"])) if row.get("revoked_at") is not None else None,
            "has_operator_key": bool(row.get("has_operator_key") or row.get("operator_key_hash")),
            "has_e2e_key": bool(row.get("e2e_pub_key")),
            "push_subscriptions": int(push_subscriptions),
        }

    def start_pairing(
        self,
        *,
        scope: RemoteScope | str = RemoteScope.VER,
        device_name: str | None = None,
        ttl_seconds: int = DEFAULT_PAIRING_TTL_SECONDS,
        confirm_total: bool = False,
        relay_url: str | None = None,
    ) -> dict[str, Any]:
        """Inicia un reto de emparejamiento físico (solo invocable desde el escritorio local)."""
        resolved_scope = scope if isinstance(scope, RemoteScope) else RemoteScope(str(scope).strip().lower())
        if resolved_scope == RemoteScope.TOTAL and not confirm_total:
            raise ValueError(
                "Seleccionar alcance 'total' (incluye sesiones Full Access sin sandbox) requiere confirmación "
                "explícita (confirm_total=true) en el escritorio."
            )
        if ttl_seconds < MIN_PAIRING_TTL_SECONDS or ttl_seconds > MAX_PAIRING_TTL_SECONDS:
            raise ValueError(
                f"El TTL de emparejamiento debe estar entre {MIN_PAIRING_TTL_SECONDS} y {MAX_PAIRING_TTL_SECONDS} segundos."
            )

        now = time.time()
        expires_at = now + float(ttl_seconds)
        pair_id = f"pair_{secrets.token_hex(8)}"
        pair_secret = secrets.token_urlsafe(24)  # 192 bits (>= 128 bits)
        salt_hex = secrets.token_hex(16)
        secret_hash = _hash_pairing_secret(self._jwt_secret, salt_hex, pair_secret)
        name_hint = _sanitize_device_name(device_name, fallback="") or None

        self._store.create_pairing_challenge(
            pair_id=pair_id,
            secret_hash=secret_hash,
            secret_salt=salt_hex,
            scope=resolved_scope,
            device_name_hint=name_hint,
            created_at=now,
            expires_at=expires_at,
        )

        expires_iso = _iso_from_ts(expires_at)
        host_fp = self.host_pub_fp
        eff_relay_url = (relay_url or os.environ.get("PRAXEON_RELAY_URL") or "").strip() or None
        qr_payload: dict[str, Any] = {
            "v": 1,
            "host_id": self._host_id,
            "pair_id": pair_id,
            "pair_secret": pair_secret,
            "scope": resolved_scope.value,
            "expires_at": expires_iso,
        }
        if host_fp:
            qr_payload["host_pub_fp"] = host_fp
        if eff_relay_url:
            qr_payload["relay_url"] = eff_relay_url
        return {
            "pair_id": pair_id,
            "pair_secret": pair_secret,
            "manual_code": f"{pair_id}.{pair_secret}",
            "scope": resolved_scope.value,
            "expires_in": ttl_seconds,
            "expires_at": expires_iso,
            "host_pub_fp": host_fp,
            "relay_url": eff_relay_url,
            "qr_payload": qr_payload,
        }

    def _issue_device_tokens(
        self,
        *,
        device_id: str,
        scope: RemoteScope,
        token_version: int,
        access_ttl_seconds: int = DEFAULT_ACCESS_TTL_SECONDS,
        refresh_ttl_seconds: int = DEFAULT_REFRESH_TTL_SECONDS,
    ) -> RemoteTokenPair:
        now = time.time()
        jti_access = f"rjti_acc_{secrets.token_hex(16)}"
        jti_refresh = f"rjti_ref_{secrets.token_hex(16)}"

        access_payload: dict[str, Any] = {
            "iss": REMOTE_JWT_ISSUER,
            "remote": True,
            "sub": f"device:{device_id}",
            "device_id": device_id,
            "scope": scope.value,
            "ver": token_version,
            "jti": jti_access,
            "iat": int(now),
            "exp": int(now + access_ttl_seconds),
            "type": "access",
        }
        refresh_payload: dict[str, Any] = {
            "iss": REMOTE_JWT_ISSUER,
            "remote": True,
            "sub": f"device:{device_id}",
            "device_id": device_id,
            "scope": scope.value,
            "ver": token_version,
            "jti": jti_refresh,
            "iat": int(now),
            "exp": int(now + refresh_ttl_seconds),
            "type": "refresh",
        }
        return RemoteTokenPair(
            access_token=encode_jwt_hs256(access_payload, self._jwt_secret),
            refresh_token=encode_jwt_hs256(refresh_payload, self._jwt_secret),
            expires_in=access_ttl_seconds,
            refresh_expires_in=refresh_ttl_seconds,
            device_id=device_id,
            scope=scope,
        )

    def complete_pairing(
        self,
        *,
        pair_id: str,
        pair_secret: str,
        device_name: str | None = None,
        e2e_pub_key: str | None = None,
    ) -> dict[str, Any]:
        """Completa el emparejamiento consumiendo atómicamente el reto QR y emitiendo credenciales del dispositivo."""
        if not pair_id or not pair_secret:
            raise ValueError("Código de emparejamiento inválido o caducado.")
        normalized_e2e_pub: str | None = None
        if e2e_pub_key:
            from praxeon.server.remote_e2e import decode_public_key_raw, encode_public_key_raw

            normalized_e2e_pub = encode_public_key_raw(decode_public_key_raw(e2e_pub_key.strip()))
        now = time.time()
        record, operator_token = self._store.consume_pairing_and_create_device(
            pair_id=pair_id.strip(),
            pair_secret=pair_secret.strip(),
            pepper=self._jwt_secret,
            device_name=device_name,
            now=now,
            e2e_pub_key=normalized_e2e_pub,
        )
        scope = RemoteScope(str(record["scope"]))
        tokens = self._issue_device_tokens(
            device_id=str(record["device_id"]),
            scope=scope,
            token_version=int(record["token_version"]),
        )
        result: dict[str, Any] = {
            "device": self._public_device(record),
            "tokens": tokens.model_dump(),
        }
        if operator_token is not None:
            # Se devuelve una única vez al completar el emparejamiento con alcance `total` (nunca se almacena en claro)
            result["remote_operator_token"] = operator_token
        return result

    def authenticate_device_jwt(
        self,
        token: str,
        *,
        transport: Literal["vpn_direct", "relay_e2e"] = "vpn_direct",
    ) -> RemoteDeviceContext:
        """Valida un access token JWT remoto contra el registro persistente de dispositivos y revocaciones."""
        payload = decode_remote_jwt_hs256(token, self._jwt_secret)
        if payload.get("type") != "access":
            raise ValueError("Token remoto inválido: se requiere tipo 'access'.")

        jti = str(payload.get("jti") or "")
        device_id = str(payload.get("device_id") or "")
        if not jti or not device_id:
            raise ValueError("Token remoto incompleto.")
        if self._store.is_jti_revoked(jti):
            raise ValueError("Token de dispositivo remoto revocado.")

        row = self._store.get_device_row(device_id)
        if row is None or row["revoked_at"] is not None:
            raise ValueError("Dispositivo remoto revocado o desconocido.")

        token_ver = payload.get("ver")
        if not isinstance(token_ver, int) or isinstance(token_ver, bool) or token_ver != int(row["token_version"]):
            raise ValueError("Credenciales del dispositivo remoto invalidadas.")

        db_scope = RemoteScope(str(row["scope"]))
        if payload.get("scope") != db_scope.value:
            raise ValueError("Alcance del token remoto no coincide con el registrado.")

        self._maybe_touch_last_seen(device_id)
        return RemoteDeviceContext(
            device_id=device_id,
            device_name=str(row["name"]),
            scope=db_scope,
            transport=transport,
            verified=True,
            jti=jti,
        )

    def verify_active_context(self, ctx: RemoteDeviceContext) -> RemoteDeviceContext:
        """Verifica en disco que un contexto inyectado en `scope['praxeon.remote']` corresponde a un dispositivo activo."""
        row = self._store.get_device_row(ctx.device_id)
        if row is None or row["revoked_at"] is not None:
            raise ValueError("Dispositivo remoto revocado o desconocido.")
        db_scope = RemoteScope(str(row["scope"]))
        self._maybe_touch_last_seen(ctx.device_id)
        return RemoteDeviceContext(
            device_id=ctx.device_id,
            device_name=str(row["name"]),
            scope=db_scope,
            transport=ctx.transport,
            verified=True,
            jti=ctx.jti,
        )

    def _maybe_touch_last_seen(self, device_id: str) -> None:
        now = time.time()
        should_write = False
        with self._lock:
            prev = self._last_seen_cache.get(device_id, 0.0)
            if now - prev >= _LAST_SEEN_THROTTLE_SECONDS:
                self._last_seen_cache[device_id] = now
                should_write = True
        if should_write:
            try:
                self._store.touch_last_seen(device_id, now)
            except sqlite3.Error as exc:
                logger.debug("No se pudo actualizar last_seen de %s: %s", device_id, exc)

    def refresh_device_tokens(self, refresh_token: str) -> tuple[dict[str, Any], RemoteTokenPair]:
        """Rota de forma estricta un refresh token de dispositivo remoto."""
        payload = decode_remote_jwt_hs256(refresh_token, self._jwt_secret)
        if payload.get("type") != "refresh":
            raise ValueError("Token remoto inválido: se requiere tipo 'refresh'.")

        jti = str(payload.get("jti") or "")
        device_id = str(payload.get("device_id") or "")
        token_ver = payload.get("ver")
        exp = float(payload["exp"])
        if not jti or not device_id or not isinstance(token_ver, int) or isinstance(token_ver, bool):
            raise ValueError("Refresh token remoto incompleto.")

        dev = self._store.consume_refresh_jti_atomic(
            jti=jti,
            device_id=device_id,
            token_version=token_ver,
            exp=exp,
            now=time.time(),
        )
        scope = RemoteScope(str(dev["scope"]))
        pair = self._issue_device_tokens(
            device_id=device_id,
            scope=scope,
            token_version=int(dev["token_version"]),
        )
        return self._public_device(dev), pair

    def revoke_device_token(self, token: str) -> bool:
        """Revoca el `jti` concreto de un token de dispositivo (logout del móvil)."""
        try:
            payload = decode_remote_jwt_hs256(token, self._jwt_secret)
            jti = str(payload.get("jti") or "")
            device_id = str(payload.get("device_id") or "")
            exp = float(payload.get("exp") or (time.time() + DEFAULT_REFRESH_TTL_SECONDS))
            if jti and device_id:
                self._store.revoke_jti(jti, device_id, exp, time.time())
                return True
        except ValueError:
            logger.debug("Token remoto inválido al intentar revocarlo", exc_info=True)
        return False

    def extract_device_id_from_token(self, token: str) -> str | None:
        """Extrae `device_id` de un JWT remoto validado criptográficamente."""
        try:
            payload = decode_remote_jwt_hs256(token, self._jwt_secret)
        except ValueError:
            return None
        dev_id = str(payload.get("device_id") or "").strip()
        return dev_id or None

    def register_push_subscription(
        self,
        device_id: str,
        *,
        endpoint: str,
        p256dh: str,
        auth: str,
        user_agent: str | None = None,
        allow_private_endpoints: bool = False,
    ) -> dict[str, Any]:
        """Valida y guarda una suscripción Web Push asociada al dispositivo móvil."""
        from praxeon.server.services.web_push import (
            validate_push_endpoint,
            validate_subscription_keys,
        )

        clean_endpoint = validate_push_endpoint(endpoint, allow_private=allow_private_endpoints)
        validate_subscription_keys(p256dh, auth)
        clean_ua = " ".join((user_agent or "").split()).strip()[:200] or None
        sub = self._store.upsert_push_subscription(
            subscription_id=f"psub_{uuid.uuid4().hex[:16]}",
            device_id=device_id,
            endpoint=clean_endpoint,
            p256dh=p256dh.strip(),
            auth=auth.strip(),
            user_agent=clean_ua,
            now=time.time(),
        )
        return {
            "subscription_id": str(sub["subscription_id"]),
            "device_id": str(sub["device_id"]),
            "endpoint": str(sub["endpoint"]),
            "created_at": _iso_from_ts(float(sub["created_at"])),
            "updated_at": _iso_from_ts(float(sub["updated_at"])),
        }

    def unregister_push_subscription(self, device_id: str, *, endpoint: str | None = None) -> int:
        """Elimina una suscripción Web Push del dispositivo (o todas si no se indica `endpoint`)."""
        clean_ep = endpoint.strip() if isinstance(endpoint, str) and endpoint.strip() else None
        return self._store.delete_push_subscription(device_id=device_id, endpoint=clean_ep)

    def list_active_push_subscriptions(self, *, device_id: str | None = None) -> list[dict[str, Any]]:
        """Lista suscripciones Web Push cuyos dispositivos siguen activos (no revocados)."""
        return self._store.list_push_subscriptions(device_id=device_id, active_only=True)

    def mark_push_gone(self, endpoint: str) -> int:
        """Elimina una suscripción caducada tras recibir 404/410 del servicio push."""
        return self._store.delete_push_subscription_by_endpoint(endpoint)

    def mark_push_result(self, subscription_id: str, *, ok: bool, error: str | None = None) -> None:
        self._store.mark_push_delivery(
            subscription_id,
            sent_at=time.time() if ok else None,
            error=None if ok else (error or "error")[:240],
        )

    def verify_remote_operator_token(self, device_id: str, provided_token: str | None) -> bool:
        """Verifica la credencial de operador remoto para Full Access (D10), rechazando claves locales."""
        candidate = (provided_token or "").strip()
        if not candidate:
            return False

        # Nunca aceptar la clave API local ni el token de operador local como sustituto remoto (D10)
        local_api = env_setting("API_KEY", "").strip()
        local_op = (os.environ.get("PRAXEON_OPERATOR_KEY") or "").strip()
        if local_api and constant_time_equals(candidate, local_api):
            return False
        if local_op and constant_time_equals(candidate, local_op):
            return False

        row = self._store.get_device_row(device_id)
        if row is None or row["revoked_at"] is not None:
            return False
        if str(row["scope"]) != RemoteScope.TOTAL.value:
            return False

        op_hash = row.get("operator_key_hash")
        op_salt = row.get("operator_key_salt")
        if isinstance(op_hash, str) and isinstance(op_salt, str) and op_hash and op_salt:
            derived, _ = _hash_operator_secret(candidate, salt_hex=op_salt)
            if hmac.compare_digest(derived, op_hash):
                return True

        env_remote_op = (os.environ.get("PRAXEON_REMOTE_OPERATOR_KEY") or "").strip()
        if env_remote_op and constant_time_equals(candidate, env_remote_op):
            return True
        return False

    def list_devices(self, include_revoked: bool = False) -> list[dict[str, Any]]:
        counts = self._store.count_push_subscriptions_by_device()
        return [
            self._public_device(r, push_subscriptions=counts.get(str(r["device_id"]), 0))
            for r in self._store.list_device_rows(include_revoked=include_revoked)
        ]

    def get_device(self, device_id: str) -> dict[str, Any] | None:
        row = self._store.get_device_row(device_id)
        if row is None:
            return None
        cnt = len(self.list_active_push_subscriptions(device_id=device_id)) if row.get("revoked_at") is None else 0
        return self._public_device(row, push_subscriptions=cnt)

    def revoke_device(self, device_id: str) -> bool:
        return self._store.revoke_device(device_id, time.time())

    def revoke_all_devices(self) -> int:
        return self._store.revoke_all_devices(time.time())


__all__ = [
    "DEFAULT_ACCESS_TTL_SECONDS",
    "DEFAULT_PAIRING_TTL_SECONDS",
    "DEFAULT_REFRESH_TTL_SECONDS",
    "MAX_PAIRING_TTL_SECONDS",
    "MIN_PAIRING_TTL_SECONDS",
    "REMOTE_JWT_ISSUER",
    "REMOTE_SCOPE_KEY",
    "RemoteDeviceContext",
    "RemoteDeviceService",
    "RemoteDeviceStore",
    "RemoteScope",
    "RemoteTokenPair",
    "decode_remote_jwt_hs256",
    "is_remote_jwt",
]
