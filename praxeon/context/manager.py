"""Gestor orquestador central de contexto y caché (ContextManager).

Coordina la selección DAG-aware, el presupuesto de tokens, el cálculo determinista
de fingerprints criptográficos y el almacenamiento en caché L1/L2.

Axioma de Seguridad de PRAXEON:
Un cache hit NUNCA otorga permisos ni veredictos ALLOW, NUNCA genera una Capability HMAC
y NUNCA ejecuta comandos ni herramientas en el sistema anfitrión. Su único efecto es
optimizar la representación de entrada suministrada al razonador.
"""

from collections.abc import Iterable
import time
from typing import Any

from praxeon.context.budget import TokenBudget
from praxeon.context.builder import ContextSnapshotBuilder
from praxeon.context.cache import ContextCache, ContextSnapshot, InMemoryContextCache, InMemoryFragmentCache
from praxeon.context.delta import ContextDelta
from praxeon.context.entities import (
    ContextDependency,
    ContextDependencyType,
    ContextItem,
    ContextReference,
)
from praxeon.context.fingerprint import ContextFingerprint
from praxeon.context.fragments import compute_content_hash
from praxeon.context.policies import (
    invalidate_by_dependency,
    invalidate_by_evidence_id,
    invalidate_by_node,
    invalidate_by_session,
)
from praxeon.context.selector import DAGContextSelector
from praxeon.domain.action import ActionCandidate

# Tarifas orientativas (USD / 1M tokens) alineadas con la línea base S1G-01 y praxeon/runtime/efficiency.py.
# Solo se aplican cuando el proveedor no informa el coste real; los modelos desconocidos quedan con cost_usd=None.
_MODEL_PRICE_HINTS: tuple[tuple[str, dict[str, float]], ...] = (
    ("gemini-3.8-flash", {"input": 0.75, "output": 3.75, "cached": 0.075}),
    ("gemini-3.6-flash", {"input": 0.75, "output": 3.75, "cached": 0.075}),
    ("gemini-2.5-flash", {"input": 0.30, "output": 2.50, "cached": 0.03}),
    ("gemini-2.5-pro", {"input": 1.25, "output": 10.00, "cached": 0.125}),
    ("claude-opus", {"input": 15.00, "output": 75.00, "cached": 1.50}),
    ("claude-sonnet", {"input": 3.00, "output": 15.00, "cached": 0.30}),
    ("claude-3-5-sonnet", {"input": 3.00, "output": 15.00, "cached": 0.30}),
    ("claude-haiku", {"input": 0.80, "output": 4.00, "cached": 0.08}),
    ("gpt-4o-mini", {"input": 0.15, "output": 0.60, "cached": 0.075}),
    ("gpt-4o", {"input": 2.50, "output": 10.00, "cached": 1.25}),
    ("o4-mini", {"input": 1.10, "output": 4.40, "cached": 0.275}),
    ("o3-mini", {"input": 1.10, "output": 4.40, "cached": 0.55}),
    ("deepseek-r1", {"input": 0.55, "output": 2.19, "cached": 0.14}),
    ("llama-3.3-70b", {"input": 0.59, "output": 0.79, "cached": 0.59}),
)
_LOCAL_ZERO_COST_PROVIDERS = frozenset({"ollama", "lmstudio", "simulator", "simulated", "mock", "sim"})
_MAX_TRACKED_SESSIONS = 200
_MAX_STEPS_PER_SESSION = 500


def _lookup_price_hint(provider: str | None, model: str | None) -> tuple[dict[str, float] | None, str]:
    prov = (provider or "").strip().lower()
    if prov in _LOCAL_ZERO_COST_PROVIDERS:
        return {"input": 0.0, "output": 0.0, "cached": 0.0}, "local_zero"
    mdl = (model or "").strip().lower()
    for needle, tariff in _MODEL_PRICE_HINTS:
        if needle in mdl:
            return tariff, "catalog_estimate"
    return None, "unknown"


def estimate_step_cost(
    *,
    provider: str | None,
    model: str | None,
    prompt_tokens: int,
    cached_tokens: int,
    output_tokens: int,
    reasoning_tokens: int,
    reported_cost_usd: float | None = None,
) -> tuple[float | None, float | None, str]:
    """Devuelve `(cost_usd, reasoning_cost_usd, cost_source)` sin inventar precios para modelos desconocidos."""
    fresh_in = max(0, prompt_tokens - cached_tokens)
    tariff, source = _lookup_price_hint(provider, model)

    if reported_cost_usd is not None and reported_cost_usd >= 0:
        total = round(float(reported_cost_usd), 6)
        if reasoning_tokens <= 0:
            return total, 0.0, "reported_by_provider"
        if tariff is not None and (tariff["input"] or tariff["output"]):
            est_total = (fresh_in * tariff["input"] + cached_tokens * tariff["cached"] + output_tokens * tariff["output"]) / 1e6
            est_r = (reasoning_tokens * tariff["output"]) / 1e6
            share = (est_r / est_total) if est_total > 0 else 0.0
            return total, round(total * share, 6), "reported_by_provider"
        if output_tokens > 0:
            share = reasoning_tokens / max(1, prompt_tokens + output_tokens)
            return total, round(total * share, 6), "reported_by_provider"
        return total, 0.0, "reported_by_provider"

    if tariff is None:
        return None, None, "unknown"
    if source == "local_zero":
        return 0.0, 0.0, "local_zero"
    total_usd = (fresh_in * tariff["input"] + cached_tokens * tariff["cached"] + output_tokens * tariff["output"]) / 1e6
    reasoning_usd = (reasoning_tokens * tariff["output"]) / 1e6
    return round(total_usd, 6), round(reasoning_usd, 6), source


def _summarize_bucket(steps: list[dict[str, Any]]) -> dict[str, Any]:
    count = len(steps)
    total_tokens = sum(int(s.get("total_tokens") or 0) for s in steps)
    reasoning_tokens = sum(int(s.get("reasoning_tokens") or 0) for s in steps)
    output_tokens = sum(int(s.get("output_tokens") or 0) for s in steps)
    billed_tokens = sum(int(s.get("billed_tokens") or 0) for s in steps)
    llm_ms_vals = [float(s["llm_ms"]) for s in steps if isinstance(s.get("llm_ms"), (int, float))]
    cost_vals = [float(s["cost_usd"]) for s in steps if isinstance(s.get("cost_usd"), (int, float))]
    r_cost_vals = [float(s["reasoning_cost_usd"]) for s in steps if isinstance(s.get("reasoning_cost_usd"), (int, float))]
    total_cost = round(sum(cost_vals), 6) if cost_vals else None
    total_r_cost = round(sum(r_cost_vals), 6) if r_cost_vals else None
    return {
        "steps": count,
        "total_tokens": total_tokens,
        "avg_total_tokens": round(total_tokens / count, 1) if count else 0.0,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "avg_reasoning_tokens": round(reasoning_tokens / count, 1) if count else 0.0,
        "reasoning_output_ratio": round(reasoning_tokens / output_tokens, 4) if output_tokens > 0 else 0.0,
        "billed_tokens": billed_tokens,
        "avg_billed_tokens": round(billed_tokens / count, 1) if count else 0.0,
        "cost_usd": total_cost,
        "avg_cost_usd": round(sum(cost_vals) / len(cost_vals), 6) if cost_vals else None,
        "reasoning_cost_usd": total_r_cost,
        "avg_llm_ms": round(sum(llm_ms_vals) / len(llm_ms_vals), 1) if llm_ms_vals else 0.0,
    }


def summarize_reasoning_steps(
    steps: list[dict[str, Any]],
    escalations: list[dict[str, Any]] | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Agrega la telemetría de razonamiento paso a paso, separando pasos normales y escalados (S1G-04)."""
    esc_list = list(escalations or [])
    normal_steps = [s for s in steps if not s.get("escalated")]
    escalated_steps = [s for s in steps if s.get("escalated")]
    levels_used: dict[str, int] = {}
    for s in steps:
        lvl = str(s.get("reasoning_level") or "default")
        levels_used[lvl] = levels_used.get(lvl, 0) + 1

    prompt_total = sum(int(s.get("prompt_tokens") or 0) for s in steps)
    cached_total = sum(int(s.get("cached_tokens") or 0) for s in steps)
    output_total = sum(int(s.get("output_tokens") or 0) for s in steps)
    reasoning_total = sum(int(s.get("reasoning_tokens") or 0) for s in steps)
    billed_total = sum(int(s.get("billed_tokens") or 0) for s in steps)
    llm_ms_total = round(sum(float(s.get("llm_ms") or 0.0) for s in steps), 1)
    cost_vals = [float(s["cost_usd"]) for s in steps if isinstance(s.get("cost_usd"), (int, float))]
    r_cost_vals = [float(s["reasoning_cost_usd"]) for s in steps if isinstance(s.get("reasoning_cost_usd"), (int, float))]
    cost_total = round(sum(cost_vals), 6) if cost_vals else None
    r_cost_total = round(sum(r_cost_vals), 6) if r_cost_vals else None

    return {
        "session_id": session_id,
        "steps_count": len(steps),
        "non_escalated_steps_count": len(normal_steps),
        "escalated_steps_count": len(escalated_steps),
        "escalations_count": len(esc_list),
        "levels_used": levels_used,
        "totals": {
            "prompt_tokens": prompt_total,
            "cached_tokens": cached_total,
            "output_tokens": output_total,
            "reasoning_tokens": reasoning_total,
            "total_tokens": prompt_total + output_total,
            "billed_tokens": billed_total,
            "reasoning_output_ratio": round(reasoning_total / output_total, 4) if output_total > 0 else 0.0,
            "cost_usd": cost_total,
            "reasoning_cost_usd": r_cost_total,
            "llm_ms": llm_ms_total,
        },
        "by_escalation": {
            "normal": _summarize_bucket(normal_steps),
            "escalated": _summarize_bucket(escalated_steps),
        },
        "escalations": esc_list,
        "steps": list(steps),
    }


def reasoning_telemetry_from_events(events: Iterable[Any], session_id: str | None = None) -> dict[str, Any]:
    """Reconstruye la telemetría de razonamiento por paso desde el stream persistido del EventBus."""
    steps: list[dict[str, Any]] = []
    escalations: list[dict[str, Any]] = []
    for ev in events:
        ev_type = getattr(getattr(ev, "type", None), "value", None) or (ev.get("type") if isinstance(ev, dict) else "")
        payload = getattr(ev, "payload", None) if not isinstance(ev, dict) else ev.get("payload")
        if not isinstance(payload, dict):
            continue
        seq = getattr(ev, "sequence", None) if not isinstance(ev, dict) else ev.get("sequence")
        if ev_type == "reasoning.recorded":
            entry = dict(payload)
            if seq is not None and "sequence" not in entry:
                entry["sequence"] = seq
            steps.append(entry)
        elif ev_type == "reasoning.escalated":
            entry = dict(payload)
            if seq is not None and "sequence" not in entry:
                entry["sequence"] = seq
            escalations.append(entry)
    return summarize_reasoning_steps(steps, escalations=escalations, session_id=session_id)


class ContextManager:
    """Orquestador central para la construcción, presupuestado y caching de contexto."""

    def __init__(
        self,
        cache: ContextCache | None = None,
        fragment_cache: InMemoryFragmentCache | None = None,
        selector: DAGContextSelector | None = None,
        budget: TokenBudget | None = None,
        builder: ContextSnapshotBuilder | None = None,
        enabled: bool = True,
        strategy_version: str = "dag_priority_v1",
        policy_version: str = "v1.0",
    ):
        self.cache = cache or InMemoryContextCache()
        self.fragment_cache = fragment_cache or InMemoryFragmentCache()
        self.selector = selector or DAGContextSelector()
        self.budget = budget or TokenBudget()
        self.builder = builder or ContextSnapshotBuilder()
        self.enabled = enabled
        self.strategy_version = strategy_version
        self.policy_version = policy_version

        # Registro formal de entidades de contexto (Fase 2)
        self._items: dict[str, ContextItem] = {}
        self._dependencies: list[ContextDependency] = []
        self._references: dict[str, ContextReference] = {}

        # Telemetría y observabilidad según Sección 13 del PDF y Change Request CHG-11
        self._builds_total = 0
        self._rebuilds_total = 0
        self._cache_hits_total = 0
        self._prefix_hits_total = 0
        self._cache_misses_total = 0
        self._invalidations_total = 0
        self._estimated_tokens_before = 0
        self._estimated_tokens_after = 0
        self._estimated_tokens_saved = 0
        self._actual_prompt_tokens = 0
        self._actual_cached_tokens = 0
        self._actual_output_tokens = 0
        self._actual_reasoning_tokens = 0
        self._reasoning_escalations_total = 0
        self._session_reasoning_steps: dict[str, list[dict[str, Any]]] = {}
        self._session_reasoning_escalations: dict[str, list[dict[str, Any]]] = {}
        self._cache_hit_status = "none"
        self._fragments_reused = 0
        self._latencies_ms: list[float] = []

    @property
    def _tokens_before(self) -> int:
        return self._estimated_tokens_before

    @_tokens_before.setter
    def _tokens_before(self, val: int) -> None:
        self._estimated_tokens_before = val

    @property
    def _tokens_after(self) -> int:
        return self._estimated_tokens_after

    @_tokens_after.setter
    def _tokens_after(self, val: int) -> None:
        self._estimated_tokens_after = val

    @property
    def _tokens_saved(self) -> int:
        return self._estimated_tokens_saved

    @_tokens_saved.setter
    def _tokens_saved(self, val: int) -> None:
        self._estimated_tokens_saved = val

    def record_actual_tokens(
        self,
        prompt_tokens: int,
        output_tokens: int,
        cached_tokens: int = 0,
        cache_hit_status: str = "none",
        reasoning_tokens: int = 0,
        *,
        session_id: str | None = None,
        step: int | None = None,
        reasoning_level: str | None = None,
        base_reasoning_level: str | None = None,
        escalated: bool = False,
        provider: str | None = None,
        model: str | None = None,
        llm_ms: float | None = None,
        cost_usd: float | None = None,
    ) -> dict[str, Any]:
        """Registra tokens reales consumidos (globales y por paso/sesión con nivel de razonamiento y escalada, S1G-04)."""
        p_tok = max(0, int(prompt_tokens or 0))
        c_tok = max(0, int(cached_tokens or 0))
        o_tok = max(0, int(output_tokens or 0))
        r_tok = max(0, int(reasoning_tokens or 0))
        if r_tok > o_tok:
            o_tok = r_tok
        self._actual_prompt_tokens += p_tok
        self._actual_cached_tokens += c_tok
        self._actual_output_tokens += o_tok
        self._actual_reasoning_tokens += r_tok
        if cache_hit_status != "none":
            self._cache_hit_status = cache_hit_status

        billed = max(0, p_tok - c_tok + o_tok)
        est_cost, est_r_cost, cost_source = estimate_step_cost(
            provider=provider,
            model=model,
            prompt_tokens=p_tok,
            cached_tokens=c_tok,
            output_tokens=o_tok,
            reasoning_tokens=r_tok,
            reported_cost_usd=cost_usd,
        )
        entry: dict[str, Any] = {
            "step": step,
            "reasoning_level": reasoning_level,
            "base_reasoning_level": base_reasoning_level,
            "escalated": bool(escalated),
            "prompt_tokens": p_tok,
            "cached_tokens": c_tok,
            "output_tokens": o_tok,
            "reasoning_tokens": r_tok,
            "total_tokens": p_tok + o_tok,
            "billed_tokens": billed,
            "reasoning_output_ratio": round(r_tok / o_tok, 4) if o_tok > 0 else 0.0,
            "cache_hit_status": cache_hit_status,
            "llm_ms": round(float(llm_ms), 1) if isinstance(llm_ms, (int, float)) else None,
            "cost_usd": est_cost,
            "reasoning_cost_usd": est_r_cost,
            "cost_source": cost_source,
            "provider": provider,
            "model": model,
        }
        if session_id:
            if session_id not in self._session_reasoning_steps and len(self._session_reasoning_steps) >= _MAX_TRACKED_SESSIONS:
                oldest = next(iter(self._session_reasoning_steps))
                self._session_reasoning_steps.pop(oldest, None)
                self._session_reasoning_escalations.pop(oldest, None)
            bucket = self._session_reasoning_steps.setdefault(session_id, [])
            bucket.append(entry)
            if len(bucket) > _MAX_STEPS_PER_SESSION:
                del bucket[:-_MAX_STEPS_PER_SESSION]
        return entry

    def record_reasoning_escalation(self, session_id: str | None, payload: dict[str, Any]) -> None:
        """Contabiliza una escalada S1G-03 sobre la contabilidad existente del gestor de contexto."""
        self._reasoning_escalations_total += 1
        if session_id:
            esc_bucket = self._session_reasoning_escalations.setdefault(session_id, [])
            esc_bucket.append(dict(payload))
            if len(esc_bucket) > _MAX_STEPS_PER_SESSION:
                del esc_bucket[:-_MAX_STEPS_PER_SESSION]

    def clear_session(self, session_id: str) -> None:
        """Libera la telemetría en memoria de una sesión eliminada."""
        self._session_reasoning_steps.pop(session_id, None)
        self._session_reasoning_escalations.pop(session_id, None)

    def get_session_reasoning_telemetry(
        self,
        session_id: str,
        events: Iterable[Any] | None = None,
    ) -> dict[str, Any]:
        """Devuelve la telemetría de razonamiento por paso de una sesión (memoria o replay determinista de EventBus)."""
        in_mem_steps = self._session_reasoning_steps.get(session_id)
        in_mem_esc = self._session_reasoning_escalations.get(session_id)
        if in_mem_steps:
            esc = list(in_mem_esc) if in_mem_esc is not None else []
            if not esc and events is not None:
                esc = reasoning_telemetry_from_events(events, session_id=session_id)["escalations"]
            return summarize_reasoning_steps(list(in_mem_steps), escalations=esc, session_id=session_id)
        if events is not None:
            return reasoning_telemetry_from_events(events, session_id=session_id)
        return summarize_reasoning_steps([], escalations=list(in_mem_esc or []), session_id=session_id)

    def compute_delta(
        self,
        base_snapshot: ContextSnapshot | None,
        target_snapshot: ContextSnapshot,
    ) -> ContextDelta:
        """Calcula el delta incremental entre dos instantáneas de contexto."""
        return ContextDelta.compute(base_snapshot, target_snapshot)

    def build_with_delta(
        self,
        state: Any,
        candidate_action: ActionCandidate | None = None,
        previous_snapshot: ContextSnapshot | None = None,
        session_context: Any | None = None,
        max_tokens: int | None = None,
        force_refresh: bool = False,
        model_profile: str = "default",
        active_node_id: str | None = None,
        dependency_graph: Any | None = None,
    ) -> tuple[ContextSnapshot, bool, ContextDelta]:
        """Construye un ContextSnapshot y calcula el ContextDelta respecto al snapshot previo."""
        snapshot, is_hit = self.build(
            state=state,
            candidate_action=candidate_action,
            session_context=session_context,
            max_tokens=max_tokens,
            force_refresh=force_refresh,
            model_profile=model_profile,
            active_node_id=active_node_id,
            dependency_graph=dependency_graph,
        )
        delta = self.compute_delta(previous_snapshot, snapshot)
        return (snapshot, is_hit, delta)

    def build(
        self,
        state: Any,
        candidate_action: ActionCandidate | None = None,
        session_context: Any | None = None,
        max_tokens: int | None = None,
        force_refresh: bool = False,
        model_profile: str = "default",
        active_node_id: str | None = None,
        dependency_graph: Any | None = None,
    ) -> tuple[ContextSnapshot, bool]:
        """Obtiene o construye de forma incremental un ContextSnapshot para el estado dado.
        
        Retorna:
            (snapshot, is_cache_hit)
        """
        start_t = time.perf_counter()
        self._builds_total += 1

        session_id = getattr(state, "session_id", "session_default")

        # 1. Si el caché está desactivado globalmente, construir sin consultar ni almacenar
        if not self.enabled:
            self._rebuilds_total += 1
            raw_fragments = self.selector.select(
                state=state,
                candidate_action=candidate_action,
                session_context=session_context,
                active_node_id=active_node_id,
                dependency_graph=dependency_graph,
            )
            budgeted_fragments, truncated, total_tokens = self.budget.allocate(
                raw_fragments, max_tokens=max_tokens
            )
            snapshot = self.builder.build_snapshot(
                fingerprint="no_cache",
                session_id=session_id,
                fragments=budgeted_fragments,
                candidate_action=candidate_action,
                truncated=truncated,
            )
            elapsed_ms = (time.perf_counter() - start_t) * 1000.0
            self._latencies_ms.append(elapsed_ms)
            return (snapshot, False)

        # 2. Selección estructural determinista de fragmentos
        extracted_fragments = self.selector.select(
            state=state,
            candidate_action=candidate_action,
            session_context=session_context,
            active_node_id=active_node_id,
            dependency_graph=dependency_graph,
        )

        # L1: Reutilizar fragmentos atómicos mediante InMemoryFragmentCache
        raw_fragments = []
        for frag in extracted_fragments:
            cached_frag = self.fragment_cache.get(frag.content_hash)
            if cached_frag is not None:
                self._fragments_reused += 1
                raw_fragments.append(cached_frag)
            else:
                self.fragment_cache.put(frag)
                raw_fragments.append(frag)

        raw_tokens_estimate = sum(f.token_estimate for f in raw_fragments)
        self._tokens_before += raw_tokens_estimate

        # 3. Extraer componentes para el fingerprint determinista
        goal_frag = next((f for f in raw_fragments if f.fragment_type.value == "goal"), None)
        goal_hash = goal_frag.content_hash if goal_frag else compute_content_hash(str(getattr(state, "goal", "")))

        fragment_hashes = [f.content_hash for f in raw_fragments]

        # 3a. Huella del prefijo de estado base (independiente de la acción candidata)
        base_node_ids = [active_node_id] if active_node_id else []
        base_fingerprint = ContextFingerprint.generate(
            session_id=session_id,
            goal_hash=goal_hash,
            relevant_node_ids=base_node_ids,
            fragment_hashes=fragment_hashes,
            policy_context_version=self.policy_version,
            context_strategy_version=self.strategy_version,
            model_context_profile=model_profile,
        )

        # 3b. Huella completa (incluye la acción candidata si existe)
        full_node_ids = list(base_node_ids)
        if candidate_action:
            full_node_ids.append(candidate_action.id)

        fingerprint = ContextFingerprint.generate(
            session_id=session_id,
            goal_hash=goal_hash,
            relevant_node_ids=full_node_ids,
            fragment_hashes=fragment_hashes,
            policy_context_version=self.policy_version,
            context_strategy_version=self.strategy_version,
            model_context_profile=model_profile,
        )

        # 4. Comprobar caché L2 (Exact Hit y Prefix Hit)
        if not force_refresh:
            # 4a. Exact Cache Hit: Snapshot completo para estado + acción idénticos
            cached_snapshot = self.cache.get(fingerprint.value)
            if cached_snapshot is not None:
                self._cache_hits_total += 1
                tokens_saved_this_call = cached_snapshot.total_tokens
                self._tokens_saved += tokens_saved_this_call
                self._fragments_reused += len(cached_snapshot.fragments)
                elapsed_ms = (time.perf_counter() - start_t) * 1000.0
                self._latencies_ms.append(elapsed_ms)
                return (cached_snapshot, True)

            # 4b. Prefix Cache Hit: El estado base ya está en caché para esta sesión
            if candidate_action:
                cached_base = self.cache.get(base_fingerprint.value)
                if cached_base is not None:
                    # Reutilizar fragmentos base presupuestados sin recalcular el DAG
                    snapshot = self.builder.build_snapshot(
                        fingerprint=fingerprint.value,
                        session_id=session_id,
                        fragments=cached_base.fragments,
                        candidate_action=candidate_action,
                        truncated=cached_base.truncated,
                        extra_metadata={
                            "strategy": self.strategy_version,
                            "model_profile": model_profile,
                            "prefix_hit": True,
                        },
                    )
                    self.cache.put(fingerprint.value, snapshot)
                    self._cache_hits_total += 1
                    self._prefix_hits_total += 1
                    tokens_saved_this_call = cached_base.total_tokens
                    self._tokens_saved += tokens_saved_this_call
                    self._fragments_reused += len(cached_base.fragments)
                    elapsed_ms = (time.perf_counter() - start_t) * 1000.0
                    self._latencies_ms.append(elapsed_ms)
                    return (snapshot, True)

        # 5. Cache Miss: Aplicar presupuesto de tokens y compilar snapshot
        self._cache_misses_total += 1
        self._rebuilds_total += 1
        budgeted_fragments, truncated, total_tokens = self.budget.allocate(
            raw_fragments, max_tokens=max_tokens
        )
        self._tokens_after += total_tokens

        # Guardar en caché el snapshot base para permitir Prefix Hits futuros
        if candidate_action:
            base_snapshot = self.builder.build_snapshot(
                fingerprint=base_fingerprint.value,
                session_id=session_id,
                fragments=budgeted_fragments,
                candidate_action=None,
                truncated=truncated,
                extra_metadata={"is_base_prefix": True},
            )
            self.cache.put(base_fingerprint.value, base_snapshot)

        snapshot = self.builder.build_snapshot(
            fingerprint=fingerprint.value,
            session_id=session_id,
            fragments=budgeted_fragments,
            candidate_action=candidate_action,
            truncated=truncated,
            extra_metadata={
                "strategy": self.strategy_version,
                "model_profile": model_profile,
                "node_id": active_node_id,
            },
        )

        # 6. Almacenar snapshot completo en caché de manera idempotente
        self.cache.put(fingerprint.value, snapshot)

        elapsed_ms = (time.perf_counter() - start_t) * 1000.0
        self._latencies_ms.append(elapsed_ms)

        return (snapshot, False)

    def invalidate_evidence(self, evidence_id: str) -> int:
        """Invalida quirúrgicamente snapshots dependientes de una evidencia revocada o alterada."""
        count = self.cache.invalidate(invalidate_by_evidence_id(evidence_id))
        self._invalidations_total += count
        return count

    def invalidate_session(self, session_id: str) -> int:
        """Invalida todos los snapshots de una sesión."""
        count = self.cache.invalidate(invalidate_by_session(session_id))
        self._invalidations_total += count
        return count

    def invalidate_node(self, node_id: str) -> int:
        """Invalida todos los snapshots vinculados a un nodo específico en el árbol de razonamiento."""
        if hasattr(self.cache, "invalidate_node"):
            count = self.cache.invalidate_node(node_id)
        else:
            count = self.cache.invalidate(invalidate_by_node(node_id))
        self._invalidations_total += count
        return count

    def invalidate_dependency(self, target_id: str) -> int:
        """Invalida en cascada todos los snapshots que dependan del target_id especificado."""
        count = self.cache.invalidate(invalidate_by_dependency(target_id))
        self._invalidations_total += count
        return count

    def add_item(self, item: ContextItem) -> None:
        """Registra un ContextItem y almacena su fragmento subyacente en la caché L1."""
        self._items[item.item_id] = item
        frag = item.to_fragment()
        self.fragment_cache.put(frag)
        for dep in item.dependencies:
            self.register_dependency(dep)
        for ref in item.references:
            self.register_reference(ref)

    def get_item(self, item_id: str) -> ContextItem | None:
        """Recupera un ContextItem registrado por su ID."""
        return self._items.get(item_id)

    def get_items(self) -> list[ContextItem]:
        """Devuelve todos los ContextItem registrados en el gestor."""
        return list(self._items.values())

    def register_dependency(self, dependency: ContextDependency) -> None:
        """Registra una dependencia formal y dirigida entre entidades de contexto."""
        if dependency not in self._dependencies:
            self._dependencies.append(dependency)

    def register_reference(self, reference: ContextReference) -> None:
        """Registra una referencia a origen o recurso canónico."""
        self._references[reference.reference_id] = reference

    def get_dependencies(
        self,
        item_id: str,
        dependency_type: ContextDependencyType | None = None,
    ) -> list[ContextDependency]:
        """Obtiene las dependencias asociadas a un elemento."""
        deps = [d for d in self._dependencies if d.source_id == item_id]
        if dependency_type is not None:
            deps = [d for d in deps if d.dependency_type == dependency_type]
        return deps

    def clear(self) -> None:
        """Limpia el almacenamiento de caché y el registro de entidades."""
        self.cache.clear()
        self.fragment_cache.clear()
        self._items.clear()
        self._dependencies.clear()
        self._references.clear()

    def get_metrics(self) -> dict[str, Any]:
        """Genera el reporte cuantitativo estandarizado de observabilidad de contexto (CHG-11)."""
        cache_stats = self.cache.stats()
        frag_stats = self.fragment_cache.stats()
        total_requests = self._cache_hits_total + self._cache_misses_total
        hit_rate = (self._cache_hits_total / total_requests) if total_requests > 0 else 0.0

        reduction_ratio = (
            (self._tokens_saved / (self._tokens_saved + self._tokens_after))
            if (self._tokens_saved + self._tokens_after) > 0
            else 0.0
        )

        avg_latency = (
            sum(self._latencies_ms) / len(self._latencies_ms)
            if self._latencies_ms
            else 0.0
        )

        snapshot_evictions = cache_stats.get("evictions", 0)
        fragment_evictions = frag_stats.get("evictions", 0)
        total_evictions = snapshot_evictions + fragment_evictions
        exact_hits = self._cache_hits_total - self._prefix_hits_total

        actual_billed = max(0, self._actual_prompt_tokens - self._actual_cached_tokens + self._actual_output_tokens)

        return {
            "context_builds_total": self._builds_total,
            "context_rebuilds_total": self._rebuilds_total,
            "rebuild_count": self._rebuilds_total,
            "context_cache_hits_total": self._cache_hits_total,
            "context_prefix_hits_total": self._prefix_hits_total,
            "context_cache_misses_total": self._cache_misses_total,
            "context_cache_hit_rate": round(hit_rate, 4),
            "context_invalidations_total": self._invalidations_total,
            "context_cache_evictions_total": total_evictions,
            "eviction_count": total_evictions,
            "snapshot_evictions": snapshot_evictions,
            "fragment_evictions": fragment_evictions,
            "snapshot_cache_hits": exact_hits,
            "prefix_cache_hits": self._prefix_hits_total,
            # Métricas estimadas de contexto (heurísticas locales)
            "estimated_context_tokens_before": self._estimated_tokens_before,
            "estimated_context_tokens_after": self._estimated_tokens_after,
            "estimated_context_tokens_saved": self._estimated_tokens_saved,
            "estimated_reduction_ratio": round(reduction_ratio, 4),
            # Métricas reales facturadas del proveedor LLM
            "actual_prompt_tokens": self._actual_prompt_tokens,
            "actual_cached_tokens": self._actual_cached_tokens,
            "actual_output_tokens": self._actual_output_tokens,
            "actual_reasoning_tokens": self._actual_reasoning_tokens,
            "actual_reasoning_output_ratio": round(self._actual_reasoning_tokens / self._actual_output_tokens, 4) if self._actual_output_tokens > 0 else 0.0,
            "reasoning_escalations_total": self._reasoning_escalations_total,
            "actual_billed_tokens": actual_billed,
            "cache_hit_status": self._cache_hit_status,
            # Aliases para compatibilidad con versiones anteriores
            "context_tokens_before": self._estimated_tokens_before,
            "context_tokens_after": self._estimated_tokens_after,
            "context_tokens_saved": self._estimated_tokens_saved,
            "context_reduction_ratio": round(reduction_ratio, 4),
            "tokens_before": self._estimated_tokens_before,
            "tokens_after": self._estimated_tokens_after,
            "tokens_saved": self._estimated_tokens_saved,
            "context_fragments_reused": self._fragments_reused,
            "context_build_latency_ms": round(avg_latency, 3),
            "cache_entries": cache_stats.get("entries_count", 0),
            "fragment_cache_entries": frag_stats.get("entries_count", 0),
            "fragment_cache_hits": frag_stats.get("hits", 0),
            "fragment_cache_misses": frag_stats.get("misses", 0),
            "fragment_cache_evictions": fragment_evictions,
        }

    def assemble_mission_prompt(
        self,
        goal: str,
        system_prompt: str = "",
        steps_history: list[dict[str, Any]] | None = None,
        environment_info: str = "",
        max_context_tokens: int = 8192,
        preserve_recent_steps: int = 4,
        chat_history: list[dict[str, Any]] | None = None,
        node_mode: bool = False,
        compress_batch: int = 1,
        compress: bool = True,
        images: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Ensambla el historial y prompt optimizado para el LLM actuando como autoridad única (CTX-01).

        Garantiza:
        1. Inclusión determinista del prompt inicial con objetivo y restricciones de la misión.
        2. Compresión semántica de pasos de ejecución antiguos reteniendo el feedback de supervisión.
        3. Preservación intacta de los últimos `preserve_recent_steps` con sus observaciones completas.
        4. Control estricto de presupuesto de tokens y telemetría de reducción.

        `compress_batch` > 1 comprime por lotes: el resumen solo cambia cada `compress_batch` pasos y, entre medias,
        la conversación solo crece por el final. Así el prefijo se mantiene idéntico entre turnos y el caché de
        prompt del proveedor (o la sesión abierta de la CLI) puede reutilizarlo. Con `compress=False` no se
        comprime nada (proveedores que ya guardan la conversación en una sesión con contexto amplio).
        """
        import json

        messages: list[dict[str, Any]] = []
        steps = steps_history or []

        # 1. Chat history previo si existe
        if chat_history:
            for item in chat_history:
                if isinstance(item, dict) and "role" in item and "content" in item:
                    role = "assistant" if item.get("role") == "assistant" else "user"
                    content = str(item.get("content") or "").strip()
                    if content:
                        messages.append({"role": role, "content": content})

        # 2. Mensaje de usuario raíz con la tarea
        root_content = f"Tarea: {goal}"
        if node_mode:
            # El briefing del nodo ya va en las instrucciones de sistema: no se repite (ahorra tokens) ni se
            # le sugiere responder directamente con finish
            root_content = "Comienza tu misión siguiendo el briefing y las reglas de tus instrucciones. Responde con Thought y Action."
        if environment_info:
            root_content += f"\n\nContexto del Entorno y Espacio de Trabajo:\n{environment_info}"
        root_message: dict[str, Any] = {"role": "user", "content": root_content}
        if images:
            root_message["images"] = images          # imágenes adjuntas (FE-006): cada cliente de modelo las pone con la forma de su proveedor
        messages.append(root_message)
        image_tokens = sum(int(im.get("tokens") or 0) for im in images or [])

        total_steps = len(steps)
        if total_steps == 0:
            self._tokens_after += sum(len(m.get("content", "")) for m in messages) // 4 + image_tokens
            return messages

        # Particionar pasos: antiguos (comprimibles) y recientes (intactos)
        if not compress:
            cutoff = 0
        else:
            excess = max(0, total_steps - preserve_recent_steps)
            batch = max(1, int(compress_batch))
            cutoff = (excess // batch) * batch   # solo avanza de lote en lote: el resumen queda congelado entre medias
        older_steps = steps[:cutoff]
        recent_steps = steps[cutoff:]

        # Resumen semántico condensado de pasos antiguos
        if older_steps:
            summary_lines = [
                f"[RESUMEN SEMÁNTICO DE PASOS ANTERIORES 1-{cutoff} COMPRIMIDO POR CONTEXT_MANAGER]:"
            ]
            for s in older_steps:
                s_idx = s.get("step", 1)
                tool = s.get("tool", "unknown")
                args_summary = str(s.get("arguments", {}))
                if len(args_summary) > 60:
                    args_summary = args_summary[:57] + "..."
                verdict = s.get("verdict", "ALLOW")
                obs = str(s.get("observation", "")).strip()
                if len(obs) > 80:
                    obs = obs[:77] + "..."
                summary_lines.append(
                    f"- Paso {s_idx}: {tool}({args_summary}) -> Veredicto Supervisor: {verdict} | Obs: {obs}"
                )
            summary_text = "\n".join(summary_lines)
            messages.append({
                "role": "user",
                "content": summary_text,
            })

        # Pasos recientes preservados con fidelidad causal completa
        for s in recent_steps:
            thought = s.get("thought", "")
            tool = s.get("tool", "")
            args_str = json.dumps(s.get("arguments", {}), ensure_ascii=False)
            obs = str(s.get("observation", "")).strip()
            verdict = s.get("verdict", "ALLOW")

            # Formatear acción del asistente
            messages.append({
                "role": "assistant",
                "content": f"Thought: {thought}\nAction: {tool}({args_str})",
            })

            # Observación con feedback del supervisor
            obs_content = f"Observación de {tool}:\n{obs}"
            if verdict in ("BLOCK", "REPLAN", "REVIEW"):
                obs_content += f"\n[Supervisión PRAXEON]: Veredicto emitido = {verdict}. Motivo: {s.get('reason_code', '')}"
            messages.append({
                "role": "user",
                "content": obs_content,
            })

        # Actualizar telemetría de estimación
        total_chars = sum(len(m.get("content", "")) for m in messages)
        estimated_tokens = total_chars // 4 + image_tokens      # una imagen no son caracteres: se cuenta por sus píxeles (vision.estimate_tokens)
        self._tokens_after += estimated_tokens

        return messages

