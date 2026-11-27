"""Pruebas de S1G-02: nivel de razonamiento configurable (off/low/medium/high) por cliente, misión y agente."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import sys
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from praxeon.agent_llm import (
    REASONING_LEVELS,
    AgyCLILLM,
    AnthropicLLM,
    ClaudeCLILLM,
    GeminiLLM,
    OllamaLLM,
    OpenAICompatibleLLM,
    SimulatedAgentLLM,
    create_agent_llm,
    normalize_reasoning_level,
)
from praxeon.agents.definition import AgentDefinition, ModelConfig
from praxeon.server.schemas.session import RunMissionRequest


class _DynamicServer:
    def __init__(self, routes):
        self.routes = routes
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                outer.requests.append({"path": self.path, "body": body})
                target = outer.routes.get(self.path, (404, {"error": "no"}))
                status, payload = target(self.path, body) if callable(target) else target
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


@pytest.fixture
def fake_server():
    made: list[_DynamicServer] = []

    def make(routes):
        s = _DynamicServer(routes)
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()


def test_normalize_reasoning_level_accepts_valid_and_rejects_invalid():
    assert REASONING_LEVELS == ("off", "low", "medium", "high")
    for empty in (None, "", "  ", "default", "AUTO"):
        assert normalize_reasoning_level(empty) is None
    for lvl in ("off", "LOW", " Medium ", "HIGH"):
        assert normalize_reasoning_level(lvl) == lvl.strip().lower()
    with pytest.raises(ValueError, match="Nivel de razonamiento inválido"):
        normalize_reasoning_level("extreme")


# ------------------------------------------------------------------ OpenAI / compatibles

@pytest.mark.parametrize("level,expected", [
    (None, None),
    ("off", "none"),
    ("low", "low"),
    ("medium", "medium"),
    ("high", "high"),
])
def test_openai_compatible_maps_reasoning_level_to_reasoning_effort(fake_server, level, expected):
    srv = fake_server({"/v1/chat/completions": (200, {"choices": [{"message": {"content": "ok"}}]})})
    llm = OpenAICompatibleLLM(base_url=srv.url, model="o4-mini", provider_name="openai", reasoning_level=level)
    assert llm.reasoning_level == level
    assert llm.generate([{"role": "user", "content": "hola"}]) == "ok"
    body = srv.requests[0]["body"]
    if expected is None:
        assert "reasoning_effort" not in body
    else:
        assert body["reasoning_effort"] == expected


def test_openai_compatible_degrades_silently_when_model_rejects_reasoning_effort(fake_server):
    calls = {"n": 0}

    def handler(_req_path, body):
        calls["n"] += 1
        if "reasoning_effort" in body:
            return 400, {"error": {"message": "Unsupported parameter: 'reasoning_effort' is not supported with this model."}}
        return 200, {"choices": [{"message": {"content": "sin effort"}}]}

    srv = fake_server({"/v1/chat/completions": handler})
    llm = OpenAICompatibleLLM(base_url=srv.url, model="gpt-4o-mini", provider_name="openai", reasoning_level="low")
    assert llm.generate([{"role": "user", "content": "x"}]) == "sin effort"
    assert calls["n"] == 2
    assert "reasoning_effort" in srv.requests[0]["body"]
    assert "reasoning_effort" not in srv.requests[1]["body"]
    # Llamada posterior ya no insiste con reasoning_effort
    assert llm.generate([{"role": "user", "content": "y"}]) == "sin effort"
    assert calls["n"] == 3
    assert "reasoning_effort" not in srv.requests[2]["body"]


# ------------------------------------------------------------------ Ollama

@pytest.mark.parametrize("level,expected_think", [
    (None, None),
    ("off", False),
    ("low", "low"),
    ("medium", "medium"),
    ("high", "high"),
])
def test_ollama_maps_reasoning_level_to_think(fake_server, level, expected_think):
    srv = fake_server({"/api/chat": (200, {"message": {"content": "ok"}, "prompt_eval_count": 10, "eval_count": 5})})
    llm = OllamaLLM(base_url=srv.url, model="gpt-oss:20b", provider_name="ollama", reasoning_level=level)
    assert llm.generate([{"role": "user", "content": "hola"}]) == "ok"
    body = srv.requests[0]["body"]
    if expected_think is None:
        assert "think" not in body
    else:
        assert body["think"] is expected_think if isinstance(expected_think, bool) else body["think"] == expected_think


def test_ollama_degrades_string_tier_to_bool_and_unsupported_model_to_omit(fake_server):
    # 1. Modelo que solo acepta think booleano (ej. deepseek-r1)
    def bool_only(_path, body):
        if isinstance(body.get("think"), str):
            return 400, {"error": "invalid think value: expected boolean"}
        return 200, {"message": {"content": "ok-bool"}, "prompt_eval_count": 10, "eval_count": 5}

    srv1 = fake_server({"/api/chat": bool_only})
    llm1 = OllamaLLM(base_url=srv1.url, model="deepseek-r1:7b", provider_name="ollama", reasoning_level="low")
    assert llm1.generate([{"role": "user", "content": "x"}]) == "ok-bool"
    assert [r["body"].get("think") for r in srv1.requests] == ["low", True]
    assert llm1.generate([{"role": "user", "content": "y"}]) == "ok-bool"
    assert srv1.requests[2]["body"]["think"] is True

    # 2. Modelo sin thinking (ej. qwen2.5-coder:7b): degrada en silencio omitiendo `think`
    def no_think(_path, body):
        if "think" in body:
            return 400, {"error": '"qwen2.5-coder:7b" does not support thinking'}
        return 200, {"message": {"content": "ok-plain"}, "prompt_eval_count": 10, "eval_count": 5}

    srv2 = fake_server({"/api/chat": no_think})
    llm2 = OllamaLLM(base_url=srv2.url, model="qwen2.5-coder:7b", provider_name="ollama", reasoning_level="low")
    assert llm2.generate([{"role": "user", "content": "x"}]) == "ok-plain"
    assert "think" in srv2.requests[0]["body"]
    assert "think" not in srv2.requests[-1]["body"]
    # Siguiente turno omite `think` directamente
    prev_count = len(srv2.requests)
    assert llm2.generate([{"role": "user", "content": "y"}]) == "ok-plain"
    assert len(srv2.requests) == prev_count + 1
    assert "think" not in srv2.requests[-1]["body"]


# ------------------------------------------------------------------ Anthropic

def test_anthropic_maps_reasoning_level_and_adjusts_max_tokens_and_temperature(fake_server):
    srv = fake_server({"/v1/messages": (200, {"content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 10, "output_tokens": 5}})})

    # off -> thinking disabled, mantiene temperature
    llm_off = AnthropicLLM(api_key="k", base_url=srv.url, temperature=0.2, reasoning_level="off")
    llm_off.generate([{"role": "user", "content": "x"}])
    b_off = srv.requests[-1]["body"]
    assert b_off["thinking"] == {"type": "disabled"}
    assert b_off["temperature"] == 0.2

    # high -> budget 10240, max_tokens >= 11264, omite temperature
    llm_high = AnthropicLLM(api_key="k", base_url=srv.url, max_tokens=2048, temperature=0.2, reasoning_level="high")
    llm_high.generate([{"role": "user", "content": "x"}])
    b_high = srv.requests[-1]["body"]
    assert b_high["thinking"] == {"type": "enabled", "budget_tokens": 10240}
    assert b_high["max_tokens"] == 11264
    assert "temperature" not in b_high


def test_anthropic_degrades_silently_when_thinking_is_rejected(fake_server):
    def reject_thinking(_path, body):
        if "thinking" in body:
            return 400, {"error": {"message": "thinking is not supported on this model"}}
        return 200, {"content": [{"type": "text", "text": "ok-fallback"}], "usage": {"input_tokens": 5, "output_tokens": 2}}

    srv = fake_server({"/v1/messages": reject_thinking})
    llm = AnthropicLLM(api_key="k", base_url=srv.url, max_tokens=2048, temperature=0.3, reasoning_level="low")
    assert llm.generate([{"role": "user", "content": "x"}]) == "ok-fallback"
    assert "thinking" in srv.requests[0]["body"]
    assert "thinking" not in srv.requests[1]["body"]
    assert srv.requests[1]["body"]["max_tokens"] == 2048
    assert srv.requests[1]["body"]["temperature"] == 0.3


# ------------------------------------------------------------------ Gemini

def test_gemini_maps_reasoning_level_for_v3_v25_and_degrades_on_gemma_or_error():
    from google.genai import types

    def make_gemini(model: str, level: str | None, side_effect=None):
        llm = object.__new__(GeminiLLM)
        llm._model = model
        llm._api_key = "fake"
        llm._reasoning_level = normalize_reasoning_level(level)
        llm._thinking_unsupported = False
        res = SimpleNamespace(
            text="ok",
            usage_metadata=SimpleNamespace(prompt_token_count=10, candidates_token_count=2, thoughts_token_count=0, cached_content_token_count=0, total_token_count=12),
        )
        mock_gen = MagicMock(side_effect=side_effect) if side_effect else MagicMock(return_value=res)
        llm._client = SimpleNamespace(models=SimpleNamespace(generate_content=mock_gen))
        return llm, mock_gen, res

    # Gemini 3+: thinking_level MINIMAL / LOW / HIGH
    llm3, gen3, _ = make_gemini("gemini-3.6-flash", "low")
    assert llm3.generate([{"role": "user", "content": "x"}]) == "ok"
    cfg3 = gen3.call_args.kwargs["config"]
    assert cfg3.thinking_config.thinking_level == types.ThinkingLevel.LOW

    llm3_off, gen3_off, _ = make_gemini("gemini-3.6-flash", "off")
    llm3_off.generate([{"role": "user", "content": "x"}])
    assert gen3_off.call_args.kwargs["config"].thinking_config.thinking_level == types.ThinkingLevel.MINIMAL

    # Gemini 2.5: thinking_budget
    llm25, gen25, _ = make_gemini("gemini-2.5-flash", "off")
    llm25.generate([{"role": "user", "content": "x"}])
    assert gen25.call_args.kwargs["config"].thinking_config.thinking_budget == 0

    # Gemma: degradación silenciosa (sin thinking_config)
    gemma, gen_gemma, _ = make_gemini("gemma-4-26b-a4b-it", "high")
    gemma.generate([{"role": "user", "content": "x"}])
    assert gen_gemma.call_args.kwargs["config"].thinking_config is None

    # Error de API rechazando thinking_config -> reintento silencioso sin thinking_config
    ok_res = SimpleNamespace(text="ok-retry", usage_metadata=None)
    llm_err, gen_err, _ = make_gemini(
        "gemini-custom", "medium",
        side_effect=[RuntimeError("400 INVALID_ARGUMENT: thinking_config is not supported"), ok_res],
    )
    assert llm_err.generate([{"role": "user", "content": "x"}]) == "ok-retry"
    assert gen_err.call_count == 2
    assert gen_err.call_args_list[0].kwargs["config"].thinking_config is not None
    assert gen_err.call_args_list[1].kwargs["config"].thinking_config is None

    # Respuesta vacía con thinking_level bajo (MALFORMED_RESPONSE) -> reintento automático sin thinking_config
    empty_res = SimpleNamespace(text="", candidates=[SimpleNamespace(finish_reason="MALFORMED_RESPONSE")], usage_metadata=None)
    llm_empty, gen_empty, _ = make_gemini("gemini-3.6-flash", "low", side_effect=[empty_res, ok_res])
    assert llm_empty.generate([{"role": "user", "content": "x"}]) == "ok-retry"
    assert gen_empty.call_count == 2
    assert gen_empty.call_args_list[0].kwargs["config"].thinking_config is not None
    assert gen_empty.call_args_list[1].kwargs["config"].thinking_config is None


# ------------------------------------------------------------------ Claude CLI & Agy CLI

def test_claude_cli_passes_effort_flag_only_for_supported_levels(tmp_path):
    script = tmp_path / "fake_claude.py"
    log = tmp_path / "args.jsonl"
    script.write_text(
        f"import json, sys\nopen({str(log)!r}, 'a', encoding='utf-8').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "for _ in sys.stdin:\n"
        "    print(json.dumps({'type': 'result', 'is_error': False, 'result': 'ok', 'usage': {'input_tokens': 1, 'output_tokens': 1}}), flush=True)\n",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        exe = tmp_path / "claude.cmd"
        exe.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        exe = tmp_path / "claude"
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        exe.chmod(0o755)

    for lvl, expect_flag in [("low", "low"), ("high", "high"), ("off", None), (None, None)]:
        llm = ClaudeCLILLM(model="haiku", executable=str(exe), reasoning_level=lvl)
        try:
            assert llm.generate([{"role": "user", "content": "hola"}]) == "ok"
        finally:
            llm.end_session()

    recorded = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert recorded[0][recorded[0].index("--effort") + 1] == "low"
    assert recorded[1][recorded[1].index("--effort") + 1] == "high"
    assert "--effort" not in recorded[2]
    assert "--effort" not in recorded[3]


def test_agy_resolves_suffixed_model_and_effort_and_degrades_single_effort_models():
    assert AgyCLILLM._resolve_model_and_effort("gemini-3.8-flash-medium", None) == ("gemini-3.8-flash-medium", None)
    assert AgyCLILLM._resolve_model_and_effort("gemini-3.8-flash-medium", "low") == ("gemini-3.8-flash", "low")
    assert AgyCLILLM._resolve_model_and_effort("gemini-3.8-flash-medium", "off") == ("gemini-3.8-flash", "low")
    assert AgyCLILLM._resolve_model_and_effort("gemini-4-hydrogen-xhigh", "high") == ("gemini-4-hydrogen", "high")
    assert AgyCLILLM._resolve_model_and_effort("gemini-3.8-flash", "medium") == ("gemini-3.8-flash", "medium")
    # Modelos de nivel único degradan en silencio
    assert AgyCLILLM._resolve_model_and_effort("gpt-oss-120b-medium", "low") == ("gpt-oss-120b-medium", None)
    assert AgyCLILLM._resolve_model_and_effort("gemini-pro-orchestrator", "low") == ("gemini-pro-orchestrator", None)


def test_agy_cli_passes_rewritten_model_and_effort_to_subprocess(tmp_path):
    from tests.test_agy_provider import FAKE

    script = tmp_path / "fake_agy.py"
    script.write_text(FAKE, encoding="utf-8")
    if sys.platform == "win32":
        exe = tmp_path / "agy.cmd"
        exe.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        exe = tmp_path / "agy"
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        exe.chmod(0o755)
    log = tmp_path / "agy.jsonl"
    import os
    old = os.environ.get("FAKE_AGY_LOG")
    os.environ["FAKE_AGY_LOG"] = str(log)
    try:
        llm = AgyCLILLM(model="gemini-3.8-flash-medium", executable=str(exe), reasoning_level="low")
        try:
            assert llm.generate([{"role": "user", "content": "hola"}]) == "turno 1"
        finally:
            llm.end_session()
    finally:
        if old is None:
            os.environ.pop("FAKE_AGY_LOG", None)
        else:
            os.environ["FAKE_AGY_LOG"] = old

    args = json.loads(log.read_text(encoding="utf-8").splitlines()[0])["args"]
    assert args[args.index("--model") + 1] == "gemini-3.8-flash"
    assert args[args.index("--effort") + 1] == "low"


# ------------------------------------------------------------------ Fábrica, esquemas y workflow

def test_factory_and_schemas_validate_and_propagate_reasoning_level():
    sim = create_agent_llm(provider="simulator", reasoning_level="low")
    assert isinstance(sim, SimulatedAgentLLM)
    assert sim.reasoning_level == "low"

    with pytest.raises(ValueError, match="Nivel de razonamiento inválido"):
        create_agent_llm(provider="simulator", reasoning_level="turbo")

    req = RunMissionRequest(goal="hola", llm_provider="gemini", reasoning_level="low")
    assert req.reasoning_level == "low"

    mc = ModelConfig(provider="openai", model_name="o4-mini", reasoning_level="high")
    agent = AgentDefinition(agent_id="ag_r", name="Razonador", role="Auditor", system_prompt="sys", model=mc)
    assert agent.model.reasoning_level == "high"
    reconstructed = AgentDefinition.from_dict(agent.to_dict())
    assert reconstructed.model.reasoning_level == "high"
    assert reconstructed.definition_hash == agent.definition_hash
    # Cambiar reasoning_level cambia definition_hash
    agent_low = agent.clone("ag_r", overrides={"model": ModelConfig(provider="openai", model_name="o4-mini", reasoning_level="low")})
    assert agent_low.definition_hash != agent.definition_hash


def test_workflow_mission_propagates_agent_and_mission_reasoning_level(monkeypatch, tmp_path):
    """En workflows, el agente usa su propio reasoning_level si lo define o hereda el de la misión."""
    from praxeon.server.dependencies import RuntimeApplicationService

    svc = RuntimeApplicationService(db_dir=str(tmp_path / "wf_reasoning"))
    captured: list[dict] = []

    def fake_create(**kwargs):
        captured.append(kwargs)
        return SimulatedAgentLLM(model_name=kwargs.get("model") or "sim", reasoning_level=kwargs.get("reasoning_level"))

    monkeypatch.setattr("praxeon.agent_llm.create_agent_llm", fake_create)

    # Simulamos _run_workflow_mission llamando directamente a la resolución de LLM mediante un driver sustituto
    from praxeon.workflows import mission_driver as md_mod

    captured_llms = {}

    class DummyDriver:
        def __init__(self, **kwargs):
            self.llm_for_agent = kwargs["llm_for_agent"]

        def run(self):
            # 1. Agente sin personalización -> hereda base_llm
            a_default = AgentDefinition(agent_id="a1", name="A1", role="Dev", system_prompt="s")
            captured_llms["default"] = self.llm_for_agent(a_default)
            # 2. Agente que solo cambia reasoning_level -> usa proveedor/modelo de la misión con su reasoning_level
            a_override = AgentDefinition(
                agent_id="a2", name="A2", role="Auditor", system_prompt="s",
                model=ModelConfig(reasoning_level="high"),
            )
            captured_llms["override"] = self.llm_for_agent(a_override)
            # 3. Agente con su propio proveedor/modelo sin reasoning_level -> hereda reasoning_level de la misión
            a_custom_model = AgentDefinition(
                agent_id="a3", name="A3", role="Coder", system_prompt="s",
                model=ModelConfig(provider="openai", model_name="o4-mini"),
            )
            captured_llms["custom_model"] = self.llm_for_agent(a_custom_model)
            return True

        def final_answer(self):
            return "ok"

    monkeypatch.setattr(md_mod, "WorkflowMissionDriver", DummyDriver)
    fake_wf = SimpleNamespace(workflow_id="wf_1")
    monkeypatch.setattr(svc.workflow_editor_service, "get_workflow", lambda _wid: fake_wf)

    base_llm = SimulatedAgentLLM(model_name="base", reasoning_level="low")
    mission = {
        "session_id": "s_wf",
        "goal": "test",
        "workflow_id": "wf_1",
        "llm_provider": "gemini",
        "llm_model": "gemini-3.6-flash",
        "reasoning_level": "low",
    }
    assert svc._run_workflow_mission(mission, base_llm, "local_restricted") is True
    assert captured_llms["default"] is base_llm
    assert captured[0]["provider"] == "gemini"
    assert captured[0]["model"] == "gemini-3.6-flash"
    assert captured[0]["reasoning_level"] == "high"
    assert captured[1]["provider"] == "openai"
    assert captured[1]["model"] == "o4-mini"
    assert captured[1]["reasoning_level"] == "low"


def test_rest_api_accepts_and_validates_reasoning_level_on_missions_and_agents(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from praxeon.server.app import create_app
    from praxeon.server.dependencies import RuntimeApplicationService, set_runtime_service

    key = "test_key_s1g02_reasoning"
    monkeypatch.setenv("PRAXEON_SECRET_KEY", key)
    monkeypatch.setenv("PRAXEON_API_KEY", key)

    service = RuntimeApplicationService(db_dir=str(tmp_path / "rest_reasoning"))
    captured: dict = {}

    def fake_start_mission(**kwargs):
        captured.update(kwargs)
        sid = "sess_s1g02_rest"
        service.create_session(goal=kwargs["goal"], session_id=sid, metadata={"reasoning_level": kwargs.get("reasoning_level")})
        return {"session_id": sid}

    monkeypatch.setattr(service, "start_mission", fake_start_mission)
    set_runtime_service(service)

    client = TestClient(create_app())
    headers = {"x-api-key": key}

    # 1. Misión con reasoning_level válido
    res = client.post(
        "/v1/sessions/run",
        headers=headers,
        json={"goal": "prueba S1G-02", "llm_provider": "gemini", "llm_model": "gemini-3.6-flash", "reasoning_level": "low"},
    )
    assert res.status_code == 201
    assert captured["reasoning_level"] == "low"

    # 2. Misión con reasoning_level inválido -> 422
    bad = client.post(
        "/v1/sessions/run",
        headers=headers,
        json={"goal": "prueba inválida", "llm_provider": "gemini", "reasoning_level": "ultra"},
    )
    assert bad.status_code == 422

    # 3. Agente REST con model.reasoning_level
    ag = client.post(
        "/v1/agents",
        headers=headers,
        json={
            "agent_id": "ag_s1g02",
            "name": "Agente S1G-02",
            "role": "Auditor",
            "system_prompt": "Audita con cuidado.",
            "model": {"provider": "openai", "model_name": "o4-mini", "reasoning_level": "high"},
        },
    )
    assert ag.status_code == 201
    assert ag.json()["data"]["model"]["reasoning_level"] == "high"

