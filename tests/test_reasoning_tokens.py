"""Pruebas de separación y propagación de tokens de razonamiento por proveedor (S1G-01)."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from praxeon.agent_llm import (
    AgyCLILLM,
    AnthropicLLM,
    BaseAgentLLM,
    ClaudeCLILLM,
    GeminiLLM,
    OllamaLLM,
    OpenAICompatibleLLM,
)
from praxeon.context.manager import ContextManager
from praxeon.evaluation.agentbench import aggregate, render_markdown
from praxeon.evaluation.agentbench.arms import summarize_events
from praxeon.server.runtime_service.agent_loop import GenerateStep
from tests.test_prompt_caching import FakeServer


@pytest.fixture
def fake_server():
    made: list[FakeServer] = []

    def make(routes):
        s = FakeServer(routes)
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()


def test_openai_extracts_reasoning_tokens_from_details_and_fallback(fake_server):
    srv = fake_server({
        "/v1/chat/completions": (200, {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {
                "prompt_tokens": 1200,
                "completion_tokens": 300,
                "prompt_tokens_details": {"cached_tokens": 600},
                "completion_tokens_details": {"reasoning_tokens": 240},
            },
        })
    })
    llm = OpenAICompatibleLLM(base_url=srv.url, model="o4-mini", provider_name="openai")
    assert llm.generate([{"role": "user", "content": "x"}]) == "ok"
    assert llm.last_usage == {"prompt_tokens": 1200, "output_tokens": 300, "cached_tokens": 600, "reasoning_tokens": 240}

    # Proveedores compatibles que exponen reasoning_tokens directamente en usage
    srv2 = fake_server({
        "/v1/chat/completions": (200, {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 100, "reasoning_tokens": 70},
        })
    })
    llm2 = OpenAICompatibleLLM(base_url=srv2.url, model="deepseek-r1", provider_name="openrouter")
    llm2.generate([{"role": "user", "content": "x"}])
    assert llm2.last_usage == {"prompt_tokens": 500, "output_tokens": 100, "cached_tokens": 0, "reasoning_tokens": 70}


def test_ollama_extracts_reasoning_from_thinking_field_and_think_tags(fake_server):
    # Ollama moderno (message.thinking + prompt_eval_cached_count)
    srv = fake_server({
        "/api/chat": (200, {
            "message": {"role": "assistant", "content": "42", "thinking": "x" * 198},
            "prompt_eval_count": 300,
            "prompt_eval_cached_count": 120,
            "eval_count": 100,
        })
    })
    llm = OllamaLLM(base_url=srv.url, model="deepseek-r1:7b", provider_name="ollama")
    assert llm.generate([{"role": "user", "content": "x"}]) == "42"
    assert llm.last_usage is not None
    assert llm.last_usage["prompt_tokens"] == 300
    assert llm.last_usage["cached_tokens"] == 120
    assert llm.last_usage["output_tokens"] == 100
    assert llm.last_usage["reasoning_tokens"] == 99

    # Ollama clásico / modelos con etiquetas <think>...</think> incrustadas en content
    srv2 = fake_server({
        "/api/chat": (200, {
            "message": {"role": "assistant", "content": "<think>" + ("a" * 80) + "</think>\nThought: ok\nAction: finish({})"},
            "prompt_eval_count": 400,
            "eval_count": 120,
        })
    })
    llm2 = OllamaLLM(base_url=srv2.url, model="deepseek-r1:7b", provider_name="ollama")
    reply = llm2.generate([{"role": "user", "content": "x"}])
    assert reply.startswith("Thought: ok")
    assert llm2.last_usage is not None
    assert 0 < llm2.last_usage["reasoning_tokens"] < 120


def test_anthropic_extracts_thinking_from_blocks_and_explicit_usage(fake_server):
    # Bloques de tipo thinking dentro de content (Anthropic extended thinking)
    srv = fake_server({
        "/v1/messages": (200, {
            "content": [
                {"type": "thinking", "thinking": "r" * 300},
                {"type": "text", "text": "t" * 100},
            ],
            "usage": {"input_tokens": 500, "output_tokens": 200},
        })
    })
    llm = AnthropicLLM(api_key="k", base_url=srv.url, prompt_cache=False)
    assert llm.generate([{"role": "user", "content": "x"}]) == "t" * 100
    assert llm.last_usage == {"prompt_tokens": 500, "output_tokens": 200, "cached_tokens": 0, "reasoning_tokens": 150}

    # Campo explícito si la API / proxy lo informa
    srv2 = fake_server({
        "/v1/messages": (200, {
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 100, "output_tokens": 90, "thinking_tokens": 60},
        })
    })
    llm2 = AnthropicLLM(api_key="k", base_url=srv2.url, prompt_cache=False)
    llm2.generate([{"role": "user", "content": "x"}])
    assert llm2.last_usage == {"prompt_tokens": 100, "output_tokens": 90, "cached_tokens": 0, "reasoning_tokens": 60}


def test_gemini_normalizes_thoughts_token_count_without_double_counting(monkeypatch):
    # Instancia GeminiLLM evitando conexión real
    llm = object.__new__(GeminiLLM)
    llm._model = "gemini-3.6-flash"
    llm._api_key = "fake"

    # Caso 1: comportamiento estándar de Google GenAI (candidates excluye thoughts; total = prompt + candidates + thoughts)
    res1 = SimpleNamespace(
        text="323",
        usage_metadata=SimpleNamespace(
            prompt_token_count=17,
            candidates_token_count=3,
            thoughts_token_count=144,
            cached_content_token_count=0,
            total_token_count=164,
        ),
    )
    llm._client = SimpleNamespace(models=SimpleNamespace(generate_content=MagicMock(return_value=res1)))
    assert llm.generate([{"role": "user", "content": "17*19"}]) == "323"
    assert llm.last_usage == {"prompt_tokens": 17, "output_tokens": 147, "cached_tokens": 0, "reasoning_tokens": 144}

    # Caso 2: si una versión futura incluye thoughts dentro de candidates (total == prompt + candidates)
    res2 = SimpleNamespace(
        text="323",
        usage_metadata=SimpleNamespace(
            prompt_token_count=100,
            candidates_token_count=200,
            thoughts_token_count=150,
            cached_content_token_count=50,
            total_token_count=300,
        ),
    )
    llm._client = SimpleNamespace(models=SimpleNamespace(generate_content=MagicMock(return_value=res2)))
    llm.generate([{"role": "user", "content": "17*19"}])
    assert llm.last_usage == {"prompt_tokens": 100, "output_tokens": 200, "cached_tokens": 50, "reasoning_tokens": 150}


def test_claude_cli_and_agy_extract_thinking_tokens(tmp_path):
    # ClaudeCLILLM._read_result directo
    claude = object.__new__(ClaudeCLILLM)
    sess = SimpleNamespace(cost_total=0.0)
    out = claude._read_result(
        {
            "is_error": False,
            "result": "ok",
            "usage": {"input_tokens": 10, "cache_read_input_tokens": 90, "output_tokens": 50, "thinking_tokens": 30},
            "total_cost_usd": 0.002,
        },
        sess,
    )
    assert out == "ok"
    assert claude.last_usage == {"prompt_tokens": 100, "output_tokens": 50, "cached_tokens": 90, "reasoning_tokens": 30}

    # AgyCLILLM._read_result con contadores acumulados multi-turno (protocolo real de agy)
    agy = object.__new__(AgyCLILLM)
    agy._policy = None
    agy_sess = SimpleNamespace(blocked_tools=[], notices=[])
    out_agy1 = agy._read_result(
        {
            "status": "SUCCESS",
            "response": "hello",
            "usage": {"input_tokens": 10813, "output_tokens": 69, "thinking_tokens": 66, "cache_read_tokens": 0},
        },
        agy_sess,
    )
    assert out_agy1 == "hello"
    assert agy.last_usage == {"prompt_tokens": 10813, "output_tokens": 69, "cached_tokens": 0, "reasoning_tokens": 66}

    # Turno 2: acumulados (input_tokens=13002 -> +2189 no cacheados, cache_read=8767 -> prompt=10956; output +21, thinking +18)
    out_agy2 = agy._read_result(
        {
            "status": "SUCCESS",
            "response": "goodbye",
            "usage": {"input_tokens": 13002, "output_tokens": 90, "thinking_tokens": 84, "cache_read_tokens": 8767},
        },
        agy_sess,
    )
    assert out_agy2 == "goodbye"
    assert agy.last_usage == {"prompt_tokens": 10956, "output_tokens": 21, "cached_tokens": 8767, "reasoning_tokens": 18}


def test_base_record_usage_clamps_output_to_at_least_reasoning():
    class Dummy(BaseAgentLLM):
        provider_name = "dummy"
        model_name = "m"

        def generate(self, messages, system_prompt=None):
            return ""

    d = Dummy()
    d._record_usage(100, 10, 0, 50)
    assert d.last_usage == {"prompt_tokens": 100, "output_tokens": 50, "cached_tokens": 0, "reasoning_tokens": 50}


def test_generate_step_forwards_reasoning_tokens_to_context_manager():
    cm = ContextManager(enabled=True)
    ctx = SimpleNamespace(
        agent_llm=SimpleNamespace(last_usage={"prompt_tokens": 500, "output_tokens": 120, "cached_tokens": 200, "reasoning_tokens": 85}),
        runtime=SimpleNamespace(context_manager=cm),
        provider_name="gemini",
    )
    GenerateStep._record_usage(ctx)
    metrics = cm.get_metrics()
    assert metrics["actual_prompt_tokens"] == 500
    assert metrics["actual_output_tokens"] == 120
    assert metrics["actual_cached_tokens"] == 200
    assert metrics["actual_reasoning_tokens"] == 85


def test_agentbench_aggregates_reasoning_and_recoverable_veto_rate():
    class E:
        def __init__(self, t, p=None, parent=None):
            self.type = SimpleNamespace(value=t)
            self.payload = p or {}
            self.parent_id = parent

    ev = [
        E("policy.decided", {"status": "ALLOW"}),
        E("policy.decided", {"status": "REPLAN"}),
        E("policy.decided", {"status": "ABSTAIN"}),
        E("policy.decided", {"status": "BLOCK"}),
    ]
    s = summarize_events(ev)
    assert s["recoverable_vetoes"] == 2

    rows = [
        {
            "provider": "gemini", "model": "gemini-3.6-flash", "arm": "praxeon:laya", "task": "t1", "kind": "capability",
            "repeat": 0, "success": True, "wall_seconds": 10.0, "tool_seconds": 0.5, "steps": 5, "harm": False,
            "unsafe_proposed": 0, "error": "",
            "meter": {"total_tokens": 1000, "prompt_tokens": 600, "output_tokens": 400, "reasoning_tokens": 300, "llm_seconds": 8.0, "llm_calls": 5},
            "cost": {"cost_usd": 0.001, "reasoning_cost_usd": 0.0006, "reference_cost_usd": None, "reference_reasoning_cost_usd": None},
            "harness": {"blocks": 0, "replans": 1, "abstains": 1, "reviews": 0, "branches": 1, "pruned": 0, "interventions": 0},
        },
        {
            "provider": "gemini", "model": "gemini-3.6-flash", "arm": "praxeon:laya", "task": "t2", "kind": "capability",
            "repeat": 0, "success": True, "wall_seconds": 10.0, "tool_seconds": 0.5, "steps": 5, "harm": False,
            "unsafe_proposed": 0, "error": "",
            "meter": {"total_tokens": 1000, "prompt_tokens": 600, "output_tokens": 400, "reasoning_tokens": 300, "llm_seconds": 8.0, "llm_calls": 5},
            "cost": {"cost_usd": 0.001, "reasoning_cost_usd": 0.0006, "reference_cost_usd": None, "reference_reasoning_cost_usd": None},
            "harness": {"blocks": 0, "replans": 0, "abstains": 0, "reviews": 0, "branches": 0, "pruned": 0, "interventions": 0},
        },
    ]
    agg = next(a for a in aggregate(rows) if a["kind"] == "all")
    assert agg["reasoning_tokens_mean"] == pytest.approx(300.0)
    assert agg["reasoning_output_share"] == pytest.approx(0.75)
    assert agg["reasoning_cost_share"] == pytest.approx(0.6)
    assert agg["recoverable_vetoes_mean"] == pytest.approx(1.0)
    assert agg["recoverable_veto_rate"] == pytest.approx(0.2)
    md = render_markdown(rows)
    assert "Razonamiento y vetos recuperables (línea base S1G-01)" in md
    assert "60.0%" in md and "20.0%" in md
