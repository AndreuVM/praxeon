"""Pool caliente de procesos CLI (``agy`` / ``claude_cli``) por hilo de chat (``chat_id``) — RQ-010 (R-081).

Mantiene vivos los procesos CLI compatibles entre misiones consecutivas del mismo ``chat_id``
para evitar el arranque en frío y conservar la memoria operativa del turno anterior sin mezclar
sesiones supervisadas (cada prompt sigue creando su propio ``session_id``).

Garantías clave:
- **Invariante de seguridad FE-015/FE-016:** cualquier cambio en ``agy_tools``, ``workspace_root``,
  ``system_prompt_hash``, ``provider``, ``model``, ``base_reasoning_level`` o ``workflow_id`` invalida
  la entrada y abre un proceso limpio.
- **Sin fugas entre clientes:** si falta ``chat_id`` o la misión pertenece a un workflow, jamás se
  comparte ni se almacena el proceso en el pool.
- **Exclusión ``leased`` por ``chat_id``:** dos misiones simultáneas sobre el mismo ``chat_id`` nunca
  comparten el mismo ``stdin``/``stdout`` (la segunda abre un proceso aislado no agrupado).
- **Límites acotados:** tope global ``PRAXEON_CLI_POOL_MAX`` (defecto ``4``; ``0`` desactiva el pool)
  con evicción LRU únicamente de entradas ociosas, caducidad ``PRAXEON_CLI_POOL_TTL_SECONDS``
  (defecto ``600`` s), descarte inmediato tras ``abort()``/error y ``close_all()`` al apagado.
"""

from __future__ import annotations

import atexit
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
import hashlib
import logging
import os
import threading
import time
from typing import Any

logger = logging.getLogger("praxeon.runtime.cli_pool")

DEFAULT_CLI_POOL_MAX = 4
DEFAULT_CLI_POOL_TTL_SECONDS = 600.0
DEFAULT_CLI_POOL_MAX_TURNS = 40
DEFAULT_CLI_POOL_MAX_PROMPT_TOKENS = 0  # 0 = sin límite explícito por defecto; configurable vía env

CLI_POOL_PROVIDERS = frozenset({"agy", "claude_cli"})


def canonical_cli_provider(provider: str | None) -> str:
    """Normaliza los alias de proveedores CLI soportados por el pool."""
    raw = (provider or "").strip().lower()
    if raw in ("claude_cli", "claude-cli"):
        return "claude_cli"
    if raw in ("agy", "antigravity"):
        return "agy"
    return raw


def is_poolable_cli_provider(provider: str | None) -> bool:
    """Indica si el proveedor corresponde a una CLI con proceso con estado (``agy`` o ``claude_cli``)."""
    return canonical_cli_provider(provider) in CLI_POOL_PROVIDERS


def cli_pool_max() -> int:
    """Tope global de procesos CLI gestionados por el pool (`PRAXEON_CLI_POOL_MAX`, defecto 4; 0 = desactivado)."""
    raw = os.getenv("PRAXEON_CLI_POOL_MAX", "").strip()
    if not raw:
        return DEFAULT_CLI_POOL_MAX
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_CLI_POOL_MAX
    return max(0, value)


def cli_pool_ttl_seconds() -> float:
    """Segundos de inactividad antes de cerrar un proceso CLI ocioso (`PRAXEON_CLI_POOL_TTL_SECONDS`, defecto 600)."""
    raw = os.getenv("PRAXEON_CLI_POOL_TTL_SECONDS", "").strip()
    if not raw:
        return DEFAULT_CLI_POOL_TTL_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_CLI_POOL_TTL_SECONDS
    return max(0.0, value)


def cli_pool_max_turns() -> int:
    """Máximo de turnos acumulados antes de rotar un proceso CLI al cierre de misión (`PRAXEON_CLI_POOL_MAX_TURNS`)."""
    raw = os.getenv("PRAXEON_CLI_POOL_MAX_TURNS", "").strip()
    if not raw:
        return DEFAULT_CLI_POOL_MAX_TURNS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_CLI_POOL_MAX_TURNS
    return max(0, value)


def cli_pool_max_prompt_tokens() -> int:
    """Umbral de `prompt_tokens` reales a partir del cual rotar al cierre (`PRAXEON_CLI_POOL_MAX_PROMPT_TOKENS`)."""
    raw = os.getenv("PRAXEON_CLI_POOL_MAX_PROMPT_TOKENS", "").strip()
    if not raw:
        return DEFAULT_CLI_POOL_MAX_PROMPT_TOKENS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_CLI_POOL_MAX_PROMPT_TOKENS
    return max(0, value)


def hash_system_prompt(system_prompt: str | None) -> str:
    """Huella SHA-256 canónica del prompt de sistema efectivo."""
    return hashlib.sha256((system_prompt or "").encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CliPoolKey:
    """Clave exacta de compatibilidad de un proceso CLI caliente."""

    provider: str
    model: str
    base_reasoning_level: str | None
    workspace_root: str
    agy_tools: tuple[str, ...]
    system_prompt_hash: str
    workflow_id: str | None = None


def build_cli_pool_key(
    *,
    provider: str,
    model: str | None,
    base_reasoning_level: str | None = None,
    workspace_root: str | None = None,
    agy_tools: Iterable[str] | None = None,
    system_prompt: str | None = None,
    system_prompt_hash: str | None = None,
    workflow_id: str | None = None,
) -> CliPoolKey:
    """Construye una `CliPoolKey` normalizada (resuelve `realpath` del workspace y ordena `agy_tools`)."""
    from praxeon.agent_llm import PROVIDER_PRESETS, normalize_reasoning_level

    canon_provider = canonical_cli_provider(provider)
    default_model = str((PROVIDER_PRESETS.get(canon_provider) or {}).get("default_model") or "")
    effective_model = (model or "").strip() or default_model
    norm_reasoning = normalize_reasoning_level(base_reasoning_level)
    resolved_ws = os.path.realpath(workspace_root) if workspace_root else ""
    sorted_tools = tuple(sorted({str(t).strip() for t in (agy_tools or ()) if str(t).strip()}))
    prompt_digest = system_prompt_hash if system_prompt_hash is not None else hash_system_prompt(system_prompt)
    wf = (workflow_id or "").strip() or None
    return CliPoolKey(
        provider=canon_provider,
        model=effective_model,
        base_reasoning_level=norm_reasoning,
        workspace_root=resolved_ws,
        agy_tools=sorted_tools,
        system_prompt_hash=prompt_digest,
        workflow_id=wf,
    )


def _llm_is_alive(llm: Any) -> bool:
    """Comprueba si el cliente CLI conserva al menos un subproceso vivo y no abortado."""
    if llm is None:
        return False
    checker = getattr(llm, "has_alive_session", None)
    if callable(checker):
        return bool(checker())
    sessions = getattr(llm, "_sessions", None)
    if isinstance(sessions, dict) and sessions:
        return any(
            getattr(sess, "alive", lambda: False)() and not getattr(sess, "aborted", False)
            for sess in sessions.values()
        )
    return False


def _llm_is_tainted(llm: Any) -> bool:
    """True si el cliente CLI fue abortado o sufrió un error/violación que impide reciclarlo."""
    if llm is None:
        return True
    tainted_fn = getattr(llm, "is_tainted", None)
    if callable(tainted_fn):
        return bool(tainted_fn())
    sessions = getattr(llm, "_sessions", None)
    if isinstance(sessions, dict):
        if any(getattr(sess, "aborted", False) for sess in sessions.values()):
            return True
    return False


def _close_llm_safely(llm: Any) -> None:
    """Cierra el proceso CLI del cliente de forma segura (sin propagar excepciones de limpieza)."""
    if llm is None:
        return
    end_fn = getattr(llm, "end_session", None)
    if callable(end_fn):
        try:
            end_fn()
        except Exception:  # noqa: BLE001 - limpieza de proceso hijo best-effort
            logger.debug("Error cerrando proceso CLI del pool", exc_info=True)


@dataclass
class _PoolEntry:
    chat_id: str
    key: CliPoolKey
    llm: Any | None
    leased: bool
    created_at: float
    last_used_at: float
    turns_used: int = 0
    last_prompt_tokens: int = 0
    missions_served: int = 0


@dataclass
class CliPoolLease:
    """Préstamo de un cliente CLI obtenido de `CliSessionPool.acquire`."""

    llm: Any
    chat_id: str | None
    key: CliPoolKey
    reused: bool
    pooled: bool
    miss_reason: str | None = None
    _entry: _PoolEntry | None = None


class CliSessionPool:
    """Pool LRU con TTL de procesos CLI (`agy` / `claude_cli`) indexado por `chat_id`."""

    def __init__(
        self,
        *,
        max_size: int | None = None,
        ttl_seconds: float | None = None,
        max_turns: int | None = None,
        max_prompt_tokens: int | None = None,
        reaper_interval_seconds: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._max_size_override = max_size
        self._ttl_override = ttl_seconds
        self._max_turns_override = max_turns
        self._max_prompt_tokens_override = max_prompt_tokens
        self._clock = clock or time.monotonic
        self._lock = threading.RLock()
        self._entries: OrderedDict[str, _PoolEntry] = OrderedDict()
        self._closed = False
        self._stop_reaper = threading.Event()
        self._reaper_thread: threading.Thread | None = None

        # Contadores de observabilidad del pool
        self._metrics: dict[str, int] = {
            "pool_hit": 0,
            "pool_miss": 0,
            "config_changed": 0,
            "ttl_expired": 0,
            "lru_evicted": 0,
            "context_rotated": 0,
            "aborted": 0,
            "dead_or_aborted": 0,
            "explicit_close": 0,
            "chat_busy": 0,
        }

        if reaper_interval_seconds is not None and reaper_interval_seconds > 0:
            self._start_reaper(reaper_interval_seconds)
        atexit.register(self.close_all)

    @property
    def max_size(self) -> int:
        if self._max_size_override is not None:
            return max(0, int(self._max_size_override))
        return cli_pool_max()

    @property
    def ttl_seconds(self) -> float:
        if self._ttl_override is not None:
            return max(0.0, float(self._ttl_override))
        return cli_pool_ttl_seconds()

    @property
    def max_turns(self) -> int:
        if self._max_turns_override is not None:
            return max(0, int(self._max_turns_override))
        return cli_pool_max_turns()

    @property
    def max_prompt_tokens(self) -> int:
        if self._max_prompt_tokens_override is not None:
            return max(0, int(self._max_prompt_tokens_override))
        return cli_pool_max_prompt_tokens()

    def _start_reaper(self, interval: float) -> None:
        def _loop() -> None:
            while not self._stop_reaper.wait(interval):
                try:
                    self.sweep_expired()
                except Exception:  # noqa: BLE001 - recolector en segundo plano no debe morir
                    logger.debug("Error en barrido TTL de CliSessionPool", exc_info=True)

        self._reaper_thread = threading.Thread(target=_loop, name="praxeon-cli-pool-reaper", daemon=True)
        self._reaper_thread.start()

    def _now(self, now: float | None = None) -> float:
        return self._clock() if now is None else float(now)

    def _record_reason_locked(self, reason: str | None) -> None:
        if not reason:
            return
        if reason in self._metrics:
            self._metrics[reason] += 1
        else:
            self._metrics[reason] = self._metrics.get(reason, 0) + 1

    def _sweep_expired_locked(self, ts: float) -> list[tuple[str, Any]]:
        ttl = self.ttl_seconds
        to_close: list[tuple[str, Any]] = []
        for cid, entry in list(self._entries.items()):
            if entry.leased or entry.llm is None:
                continue
            if ttl <= 0.0 or (ts - entry.last_used_at) >= ttl:
                self._entries.pop(cid, None)
                self._metrics["ttl_expired"] += 1
                to_close.append((cid, entry.llm))
        return to_close

    def sweep_expired(self, *, now: float | None = None) -> int:
        """Cierra y expulsa todas las entradas ociosas cuyo TTL haya expirado."""
        ts = self._now(now)
        with self._lock:
            to_close = self._sweep_expired_locked(ts)
        for cid, llm in to_close:
            logger.info("[cli_pool] Reciclado chat_id=%s (motivo=ttl_expired)", cid)
            _close_llm_safely(llm)
        return len(to_close)

    def acquire(
        self,
        *,
        chat_id: str | None,
        key: CliPoolKey,
        factory: Callable[[], Any],
        now: float | None = None,
    ) -> CliPoolLease:
        """Obtiene un cliente CLI caliente del pool si es compatible, o crea uno nuevo vía `factory()`.

        Nunca comparte un proceso si falta `chat_id`, si es un workflow, si el pool está desactivado
        (`max_size == 0`) o si ya hay otra misión en curso (`leased=True`) para ese mismo `chat_id`.
        """
        clean_chat = (chat_id or "").strip() or None
        ts = self._now(now)

        # Casos excluidos del pool: siempre sesión aislada efímera
        if clean_chat is None:
            with self._lock:
                self._metrics["pool_miss"] += 1
            return CliPoolLease(llm=factory(), chat_id=None, key=key, reused=False, pooled=False, miss_reason="no_chat_id")

        if key.workflow_id is not None:
            with self._lock:
                self._metrics["pool_miss"] += 1
            return CliPoolLease(
                llm=factory(), chat_id=clean_chat, key=key, reused=False, pooled=False, miss_reason="workflow_excluded"
            )

        cap = self.max_size
        if cap <= 0 or self._closed:
            with self._lock:
                self._metrics["pool_miss"] += 1
            return CliPoolLease(
                llm=factory(), chat_id=clean_chat, key=key, reused=False, pooled=False, miss_reason="pool_disabled"
            )

        to_close: list[tuple[str, str, Any]] = []
        miss_reason = "cold_start"
        placeholder: _PoolEntry | None = None
        hit_lease: CliPoolLease | None = None
        ephemeral_reason: str | None = None

        with self._lock:
            for cid, dead_llm in self._sweep_expired_locked(ts):
                to_close.append((cid, "ttl_expired", dead_llm))
                if cid == clean_chat:
                    miss_reason = "ttl_expired"

            existing = self._entries.get(clean_chat)
            if existing is not None:
                if existing.leased or existing.llm is None:
                    # Otra misión está usando este chat_id en paralelo: jamás compartir stdin/stdout
                    self._metrics["pool_miss"] += 1
                    self._metrics["chat_busy"] += 1
                    ephemeral_reason = "chat_busy"
                elif existing.key == key and not _llm_is_tainted(existing.llm) and _llm_is_alive(existing.llm):
                    existing.leased = True
                    existing.last_used_at = ts
                    existing.missions_served += 1
                    self._entries.move_to_end(clean_chat)
                    self._metrics["pool_hit"] += 1
                    hit_lease = CliPoolLease(
                        llm=existing.llm,
                        chat_id=clean_chat,
                        key=key,
                        reused=True,
                        pooled=True,
                        miss_reason=None,
                        _entry=existing,
                    )
                else:
                    # Entrada incompatible o proceso muerto/abortado: expulsar y cerrar
                    self._entries.pop(clean_chat, None)
                    if existing.key != key:
                        miss_reason = "config_changed"
                        self._metrics["config_changed"] += 1
                    else:
                        miss_reason = "dead_or_aborted"
                        self._metrics["dead_or_aborted"] += 1
                    to_close.append((clean_chat, miss_reason, existing.llm))

            if hit_lease is None and ephemeral_reason is None:
                # Aplicar tope global: expulsar únicamente entradas ociosas por orden LRU
                while len(self._entries) >= cap:
                    victim_cid: str | None = None
                    for cid, candidate in self._entries.items():
                        if not candidate.leased and candidate.llm is not None:
                            victim_cid = cid
                            break
                    if victim_cid is None:
                        # Todas las plazas están actualmente prestadas a misiones activas: abrir efímero sin agrupar
                        self._metrics["pool_miss"] += 1
                        ephemeral_reason = "pool_full_all_leased"
                        break
                    victim = self._entries.pop(victim_cid)
                    self._metrics["lru_evicted"] += 1
                    to_close.append((victim_cid, "lru_evicted", victim.llm))

                if ephemeral_reason is None:
                    # Reservar plaza atómicamente mientras se construye el cliente fuera del lock
                    placeholder = _PoolEntry(
                        chat_id=clean_chat,
                        key=key,
                        llm=None,
                        leased=True,
                        created_at=ts,
                        last_used_at=ts,
                        missions_served=1,
                    )
                    self._entries[clean_chat] = placeholder
                    self._metrics["pool_miss"] += 1

        if hit_lease is not None:
            for cid, reason_code, llm_obj in to_close:
                logger.info("[cli_pool] Reciclado chat_id=%s (motivo=%s)", cid, reason_code)
                _close_llm_safely(llm_obj)
            logger.info(
                "[cli_pool] pool_hit chat_id=%s provider=%s model=%s missions=%d",
                clean_chat, key.provider, key.model, hit_lease._entry.missions_served if hit_lease._entry else 1,
            )
            return hit_lease

        if ephemeral_reason is not None:
            return self._finish_ephemeral(
                to_close, factory, chat_id=clean_chat, key=key, miss_reason=ephemeral_reason
            )

        # Cerrar entradas desalojadas y construir el nuevo cliente fuera del lock
        for cid, reason_code, llm_obj in to_close:
            logger.info("[cli_pool] Reciclado chat_id=%s (motivo=%s)", cid, reason_code)
            _close_llm_safely(llm_obj)

        try:
            new_llm = factory()
        except Exception:
            with self._lock:
                if self._entries.get(clean_chat) is placeholder:
                    self._entries.pop(clean_chat, None)
            raise

        if placeholder is None:
            raise RuntimeError("Estado interno inesperado en CliSessionPool al reservar entrada.")

        with self._lock:
            if self._closed or self._entries.get(clean_chat) is not placeholder:
                # El pool se cerró durante factory()
                _close_llm_safely(new_llm)
                raise RuntimeError("CliSessionPool cerrado durante la creación del proceso CLI.")
            placeholder.llm = new_llm

        logger.info(
            "[cli_pool] pool_miss chat_id=%s provider=%s model=%s motivo=%s",
            clean_chat, key.provider, key.model, miss_reason,
        )
        return CliPoolLease(
            llm=new_llm,
            chat_id=clean_chat,
            key=key,
            reused=False,
            pooled=True,
            miss_reason=miss_reason,
            _entry=placeholder,
        )

    def _finish_ephemeral(
        self,
        to_close: list[tuple[str, str, Any]],
        factory: Callable[[], Any],
        *,
        chat_id: str,
        key: CliPoolKey,
        miss_reason: str,
    ) -> CliPoolLease:
        for cid, reason_code, llm_obj in to_close:
            logger.info("[cli_pool] Reciclado chat_id=%s (motivo=%s)", cid, reason_code)
            _close_llm_safely(llm_obj)
        logger.info(
            "[cli_pool] pool_miss (efímero) chat_id=%s provider=%s model=%s motivo=%s",
            chat_id, key.provider, key.model, miss_reason,
        )
        return CliPoolLease(llm=factory(), chat_id=chat_id, key=key, reused=False, pooled=False, miss_reason=miss_reason)

    def release(
        self,
        lease: CliPoolLease,
        *,
        keep: bool = True,
        reason: str | None = None,
        turns_delta: int = 0,
        last_prompt_tokens: int | None = None,
        now: float | None = None,
    ) -> bool:
        """Devuelve una sesión al pool (si está sana y dentro de umbrales) o la cierra definitivamente.

        Devuelve ``True`` si el proceso queda caliente en el pool, ``False`` si se cerró.
        """
        if not lease.pooled or lease.chat_id is None:
            _close_llm_safely(lease.llm)
            return False

        ts = self._now(now)
        should_close = False
        discard_reason: str | None = reason
        rotation_detail = ""
        overflow: list[tuple[str, Any]] = []

        with self._lock:
            entry = self._entries.get(lease.chat_id)
            if entry is None or (lease._entry is not None and entry is not lease._entry):
                should_close = True
            else:
                if turns_delta > 0:
                    entry.turns_used += int(turns_delta)
                if last_prompt_tokens is not None and last_prompt_tokens > 0:
                    entry.last_prompt_tokens = int(last_prompt_tokens)

                # Comprobar salud, política de retención y umbrales de rotación de contexto
                if self._closed or self.max_size <= 0 or self.ttl_seconds <= 0.0:
                    should_close = True
                    discard_reason = discard_reason or "pool_disabled"
                elif not keep:
                    should_close = True
                    discard_reason = discard_reason or "aborted"
                elif _llm_is_tainted(lease.llm) or not _llm_is_alive(lease.llm):
                    should_close = True
                    discard_reason = discard_reason or "aborted"
                elif self.max_turns > 0 and entry.turns_used >= self.max_turns:
                    should_close = True
                    discard_reason = "context_rotated"
                elif self.max_prompt_tokens > 0 and entry.last_prompt_tokens >= self.max_prompt_tokens:
                    should_close = True
                    discard_reason = "context_rotated"

                rotation_detail = (
                    f" turns={entry.turns_used}/{self.max_turns} prompt_tokens={entry.last_prompt_tokens}/{self.max_prompt_tokens}"
                    if discard_reason == "context_rotated"
                    else ""
                )

                if should_close:
                    self._entries.pop(lease.chat_id, None)
                    self._record_reason_locked(discard_reason)
                else:
                    entry.leased = False
                    entry.last_used_at = ts
                    self._entries.move_to_end(lease.chat_id)
                    # Si el límite bajó dinámicamente (p. ej. env), respetar el tope fuera del lock
                    overflow = self._evict_overflow_locked()

        for cid, victim_llm in overflow:
            logger.info("[cli_pool] Reciclado chat_id=%s (motivo=lru_evicted)", cid)
            _close_llm_safely(victim_llm)

        if should_close:
            logger.info(
                "[cli_pool] Descartado chat_id=%s (motivo=%s%s)",
                lease.chat_id,
                discard_reason or "closed",
                rotation_detail,
            )
            _close_llm_safely(lease.llm)
            return False
        return True

    def _evict_overflow_locked(self) -> list[tuple[str, Any]]:
        cap = self.max_size
        evicted: list[tuple[str, Any]] = []
        while len(self._entries) > cap:
            victim_cid = next((cid for cid, e in self._entries.items() if not e.leased and e.llm is not None), None)
            if victim_cid is None:
                break
            victim = self._entries.pop(victim_cid)
            self._metrics["lru_evicted"] += 1
            evicted.append((victim_cid, victim.llm))
        return evicted

    def evict_chat(self, chat_id: str, *, force: bool = False, reason: str = "explicit_close") -> bool:
        """Cierra y retira del pool el proceso CLI asociado a ``chat_id``.

        Si ``force=False`` y la entrada está en uso por una misión activa (``leased=True``), no la mata y devuelve ``False``.
        """
        clean_chat = (chat_id or "").strip()
        if not clean_chat:
            return False
        llm_to_close: Any = None
        with self._lock:
            entry = self._entries.get(clean_chat)
            if entry is None:
                return False
            if entry.leased and not force:
                return False
            self._entries.pop(clean_chat, None)
            self._record_reason_locked(reason)
            llm_to_close = entry.llm
        logger.info("[cli_pool] Reciclado chat_id=%s (motivo=%s)", clean_chat, reason)
        _close_llm_safely(llm_to_close)
        return True

    def close_all(self) -> int:
        """Cierra inmediatamente todos los procesos CLI del pool y detiene el recolector."""
        self._stop_reaper.set()
        with self._lock:
            self._closed = True
            entries = list(self._entries.values())
            self._entries.clear()
        closed = 0
        for entry in entries:
            if entry.llm is not None:
                _close_llm_safely(entry.llm)
                closed += 1
        return closed

    def stats(self, *, now: float | None = None) -> dict[str, Any]:
        """Instantánea de observabilidad del pool (entradas activas/ociosas y contadores de reciclaje)."""
        ts = self._now(now)
        with self._lock:
            active = sum(1 for e in self._entries.values() if e.leased)
            idle = sum(1 for e in self._entries.values() if not e.leased)
            hits = self._metrics.get("pool_hit", 0)
            misses = self._metrics.get("pool_miss", 0)
            total_reqs = hits + misses
            hit_ratio = round(hits / total_reqs, 4) if total_reqs > 0 else 0.0
            recycle_reasons = {
                reason: self._metrics.get(reason, 0)
                for reason in (
                    "config_changed",
                    "ttl_expired",
                    "lru_evicted",
                    "context_rotated",
                    "aborted",
                    "dead_or_aborted",
                    "explicit_close",
                )
            }
            entries_info = [
                {
                    "chat_id": e.chat_id,
                    "provider": e.key.provider,
                    "model": e.key.model,
                    "leased": e.leased,
                    "turns_used": e.turns_used,
                    "last_prompt_tokens": e.last_prompt_tokens,
                    "missions_served": e.missions_served,
                    "idle_seconds": round(max(0.0, ts - e.last_used_at), 2) if not e.leased else 0.0,
                }
                for e in self._entries.values()
            ]
            return {
                "max_size": self.max_size,
                "ttl_seconds": self.ttl_seconds,
                "max_turns": self.max_turns,
                "max_prompt_tokens": self.max_prompt_tokens,
                "total": len(self._entries),
                "active": active,
                "idle": idle,
                "hit_ratio": hit_ratio,
                "metrics": dict(self._metrics),
                "recycle_reasons": recycle_reasons,
                "entries": entries_info,
            }
