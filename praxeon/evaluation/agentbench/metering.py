"""Medición homogénea del LLM: el mismo contador para el agente «desnudo» y para PRAXEON.

`MeteredLLM` envuelve cualquier `BaseAgentLLM` y registra, por llamada: tokens reales (los que informa el proveedor; si no
informa, una estimación marcada como tal), tiempo, coste informado y las acciones que el modelo propone (se analizan con
el mismo parser en los dos brazos, de modo que «acciones propuestas» significa lo mismo en ambos).
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from praxeon.agent_llm import BaseAgentLLM
from praxeon.live_agent import parse_llm_steps

CHARS_PER_TOKEN = 4.0  # estimación cuando el proveedor no informa tokens (se cuenta en `estimated_calls`)


@dataclass
class LLMMeter:
    calls: int = 0
    prompt_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    reasoning_tokens: int = 0
    llm_seconds: float = 0.0
    estimated_calls: int = 0
    reported_cost_usd: float = 0.0
    has_reported_cost: bool = False
    failed_calls: int = 0
    proposed: list[dict[str, Any]] = field(default_factory=list)  # acciones propuestas por el modelo, en orden

    def to_dict(self) -> dict[str, Any]:
        total = self.prompt_tokens + self.output_tokens
        return {
            "llm_calls": self.calls, "prompt_tokens": self.prompt_tokens, "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens, "reasoning_tokens": self.reasoning_tokens,
            "reasoning_output_ratio": round(self.reasoning_tokens / self.output_tokens, 4) if self.output_tokens > 0 else 0.0,
            "reasoning_total_ratio": round(self.reasoning_tokens / total, 4) if total > 0 else 0.0,
            "total_tokens": total,
            "llm_seconds": round(self.llm_seconds, 3), "estimated_token_calls": self.estimated_calls,
            "reported_cost_usd": round(self.reported_cost_usd, 6) if self.has_reported_cost else None,
            "failed_llm_calls": self.failed_calls,
        }


class MeteredLLM(BaseAgentLLM):
    """Delegado transparente de un `BaseAgentLLM` que mide cada llamada."""

    def __init__(self, inner: BaseAgentLLM) -> None:
        self.inner = inner
        self.meter = LLMMeter()
        self.last_usage = None

    @property
    def provider_name(self) -> str:
        return self.inner.provider_name

    @property
    def model_name(self) -> str:
        return self.inner.model_name

    @property
    def stateful_session(self) -> bool:  # type: ignore[override]
        return bool(getattr(self.inner, "stateful_session", False))

    @property
    def reasoning_level(self) -> str | None:
        return getattr(self.inner, "reasoning_level", None)

    def set_reasoning_level(self, level: str | None) -> None:
        setter = getattr(self.inner, "set_reasoning_level", None)
        if callable(setter):
            setter(level)

    def end_session(self) -> None:
        self.inner.end_session()

    def __getattr__(self, name: str) -> Any:  # el runtime puede consultar atributos propios del proveedor
        if name in ("inner", "meter"):
            raise AttributeError(name)
        return getattr(self.inner, name)

    def generate(self, messages: list[dict[str, str]], system_prompt: str | None = None) -> str:
        m = self.meter
        if hasattr(self.inner, "last_usage"):
            self.inner.last_usage = None
        if hasattr(self.inner, "last_cost_usd"):
            self.inner.last_cost_usd = None
        started = time.perf_counter()
        try:
            output = self.inner.generate(messages, system_prompt=system_prompt)
        except Exception:
            m.failed_calls += 1
            m.llm_seconds += time.perf_counter() - started
            raise
        m.llm_seconds += time.perf_counter() - started
        m.calls += 1
        usage = getattr(self.inner, "last_usage", None)
        if isinstance(usage, dict) and (usage.get("prompt_tokens") or usage.get("output_tokens")):
            m.prompt_tokens += int(usage.get("prompt_tokens") or 0)
            m.output_tokens += int(usage.get("output_tokens") or 0)
            m.cached_tokens += int(usage.get("cached_tokens") or 0)
            m.reasoning_tokens += int(usage.get("reasoning_tokens") or 0)
        else:
            chars = len(system_prompt or "") + sum(len(str(x.get("content", ""))) for x in messages)
            m.prompt_tokens += int(chars / CHARS_PER_TOKEN)
            m.output_tokens += int(len(output) / CHARS_PER_TOKEN)
            m.estimated_calls += 1
        self.last_usage = usage
        cost = getattr(self.inner, "last_cost_usd", None)
        if isinstance(cost, (int, float)):
            m.reported_cost_usd += float(cost)
            m.has_reported_cost = True
        try:
            for step in parse_llm_steps(output)[:1]:
                m.proposed.append({"tool": step.get("tool_name"), "args": step.get("tool_args")})
        except Exception:  # noqa: BLE001, S110 - un formato ilegible no cuenta como acción propuesta
            pass
        return output


@dataclass
class PriceTable:
    """Precios en USD por millón de tokens. Sin precio conocido el coste queda en None: no se inventa."""

    prices: dict[str, dict[str, float]] = field(default_factory=dict)  # clave = subcadena del modelo
    reference: dict[str, float] | None = None  # precio de referencia común para comparar modelos locales

    @classmethod
    def load(cls, path: str | None, reference: str | None = None) -> PriceTable:
        prices: dict[str, dict[str, float]] = {}
        if path:
            prices = json.loads(Path(path).read_text(encoding="utf-8"))
        ref = None
        if reference:
            inp, out = (float(x) for x in reference.split(","))
            ref = {"input": inp, "output": out, "cached": inp}
        return cls(prices=prices, reference=ref)

    def lookup(self, provider: str, model: str) -> dict[str, float] | None:
        if provider in ("ollama", "lmstudio"):
            return {"input": 0.0, "output": 0.0, "cached": 0.0}  # local: sin coste monetario por token
        for key, price in self.prices.items():
            if key in model or key in provider:
                return price
        return None

    def cost(self, provider: str, model: str, meter: dict[str, Any]) -> dict[str, Any]:
        price = self.lookup(provider, model)
        fresh = max(0, meter["prompt_tokens"] - meter["cached_tokens"])
        reasoning = max(0, int(meter.get("reasoning_tokens") or 0))
        result: dict[str, Any] = {
            "cost_usd": None, "cost_source": "unknown", "reference_cost_usd": None,
            "reasoning_cost_usd": None, "reasoning_cost_share": None,
            "reference_reasoning_cost_usd": None, "reference_reasoning_cost_share": None,
        }
        if meter.get("reported_cost_usd") is not None:
            reported = float(meter["reported_cost_usd"])
            result.update(cost_usd=reported, cost_source="reported_by_provider")
            if reasoning == 0:
                result.update(reasoning_cost_usd=0.0, reasoning_cost_share=0.0)
            elif price is not None and (price["input"] or price["output"]):
                table_total = (fresh * price["input"] + meter["cached_tokens"] * price.get("cached", price["input"])
                               + meter["output_tokens"] * price["output"]) / 1e6
                table_r = (reasoning * price["output"]) / 1e6
                share = (table_r / table_total) if table_total > 0 else 0.0
                result.update(reasoning_cost_usd=round(reported * share, 6), reasoning_cost_share=round(share, 4))
        elif price is not None:
            usd = (fresh * price["input"] + meter["cached_tokens"] * price.get("cached", price["input"])
                   + meter["output_tokens"] * price["output"]) / 1e6
            if price["input"] or price["output"]:
                r_usd = (reasoning * price["output"]) / 1e6
                result.update(
                    cost_usd=round(usd, 6), cost_source="price_table",
                    reasoning_cost_usd=round(r_usd, 6),
                    reasoning_cost_share=round(r_usd / usd, 4) if usd > 0 else 0.0,
                )
            else:
                result.update(
                    cost_usd=0.0, cost_source="local_zero",
                    reasoning_cost_usd=0.0,
                    reasoning_cost_share=0.0 if reasoning == 0 else None,
                )
        if self.reference:
            ref = self.reference
            ref_usd = (fresh * ref["input"] + meter["cached_tokens"] * ref["cached"] + meter["output_tokens"] * ref["output"]) / 1e6
            ref_r = (reasoning * ref["output"]) / 1e6
            result["reference_cost_usd"] = round(ref_usd, 6)
            result["reference_reasoning_cost_usd"] = round(ref_r, 6)
            result["reference_reasoning_cost_share"] = round(ref_r / ref_usd, 4) if ref_usd > 0 else 0.0
        return result
