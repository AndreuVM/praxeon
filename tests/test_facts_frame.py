"""Tests de S1G-05: marco corto append-only de hechos verificados por el runtime (desactivado por defecto)."""

from __future__ import annotations

import threading
from types import SimpleNamespace as NS

import pytest

from praxeon.context.manager import ContextManager
from praxeon.server.runtime_service import agent_loop as L
from praxeon.server.schemas.session import RunMissionRequest


class CapturingLLM:
    provider_name = "fake"
    model_name = "fake-1"
    stateful_session = False

    def __init__(self, outputs: list[str]) -> None:
        self.outputs = list(outputs)
        self.calls: list[list[dict]] = []

    def generate(self, conversation: list[dict], system_prompt: str | None = None) -> str:
        # Guardar copia profunda superficial de mensajes para verificar prefijo entre turnos
        self.calls.append([dict(m) for m in conversation])
        return self.outputs.pop(0)


class Runtime:
    def __init__(self, responses=()) -> None:
        self.event_bus = NS(emit=lambda **kw: None)
        self.state_store = NS(save_mission=lambda m: None)
        self.context_manager = ContextManager(enabled=True)
        self._lock = threading.Lock()
        self._sessions_meta: dict[str, dict] = {"s1": {}}
        self.responses = list(responses)

    def propose_action(self, session_id: str, proposal):
        return self.responses.pop(0)

    def execute_decision(self, decision_id: str):
        return NS(output="contenido ok", success=True, is_error=False)


def _resp(status: str = "ALLOW"):
    return NS(status=status, decision_id="d1", policy=NS(reason_codes=["OK"], requires_confirmation=False))


def _ctx(runtime: Runtime, llm: CapturingLLM, **kw) -> L.LoopContext:
    mission = {"session_id": "s1", "supervisor": "laya", **kw.pop("mission", {})}
    defaults = dict(
        runtime=runtime,
        mission=mission,
        agent_llm=llm,
        goal="Lee a.py y responde",
        max_steps=6,
        delay_sec=0.0,
        provider_name="fake",
        session_mode="local_restricted",
        system_prompt="SYS",
        id_prefix="",
        root_id="root_s1",
        owns_session=True,
        anchor_id="root_s1",
    )
    defaults.update(kw)
    return L.LoopContext(**defaults)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(L.time, "sleep", lambda s: None)


def test_facts_frame_is_disabled_by_default_and_enabled_via_env_or_mission(monkeypatch):
    monkeypatch.delenv("PRAXEON_FACTS_FRAME", raising=False)
    assert L.is_facts_frame_enabled() is False
    assert L.is_facts_frame_enabled({}) is False
    assert L.is_facts_frame_enabled({"facts_frame": True}) is True

    monkeypatch.setenv("PRAXEON_FACTS_FRAME", "1")
    assert L.is_facts_frame_enabled() is True
    assert L.is_facts_frame_enabled({"facts_frame": False}) is False

    req = RunMissionRequest(goal="Prueba", facts_frame=True)
    assert req.facts_frame is True
    assert RunMissionRequest(goal="Prueba").facts_frame is None


def test_facts_frame_default_off_does_not_inject_anything():
    llm = CapturingLLM([
        'Thought: leo\nAction: read_file({"path": "a.py"})',
        'Thought: fin\nAction: finish({"summary": "ok"})',
    ])
    rt = Runtime([_resp(), _resp()])
    ctx = _ctx(rt, llm)
    assert ctx.facts_frame_enabled is False
    L.AgentLoop(ctx).run()
    assert len(llm.calls) == 2
    for conv in llm.calls:
        assert all("[Hechos verificados del runtime" not in m.get("content", "") for m in conv)


def test_facts_frame_is_append_only_cache_prefix_safe_and_never_weakens_safety():
    llm = CapturingLLM([
        'Thought: leo\nAction: read_file({"path": "a.py"})',
        'Thought: edito\nAction: write_file({"path": "a.py", "content": "x=1"})',
        'Thought: fin\nAction: finish({"summary": "listo"})',
    ])
    rt = Runtime([_resp(), _resp(), _resp()])
    ctx = _ctx(rt, llm, mission={"facts_frame": True})
    assert ctx.facts_frame_enabled is True
    res = L.AgentLoop(ctx).run()
    assert res["final_answer"] == "listo"
    assert len(llm.calls) == 3

    # 1. Solo aparece en el ÚLTIMO mensaje de cada turno, con base_content intacto (compatible con CLI stateful_session)
    for conv in llm.calls:
        assert "[Hechos verificados del runtime" in conv[-1]["content"]
        assert "base_content" in conv[-1]
        assert "[Hechos verificados del runtime" not in conv[-1]["base_content"]
        for prior in conv[:-1]:
            assert "[Hechos verificados del runtime" not in prior.get("content", "")

    # 2. Estabilidad del prefijo para caché: el prefijo de turno 2 (mensajes 0..N-2) coincide exactamente con turno 3
    #    (el bloque de hechos del turno 1 NO contamina el mensaje raíz de los turnos 2 y 3)
    assert llm.calls[1][0]["content"] == llm.calls[2][0]["content"]
    assert llm.calls[1][1]["content"] == llm.calls[2][1]["content"]
    assert llm.calls[1][2]["base_content"] == llm.calls[2][2]["content"]

    # 3. step_records nunca fue mutado con el bloque de hechos
    for rec in res["step_records"]:
        assert "[Hechos verificados del runtime" not in str(rec.get("observation", ""))

    # 4. Incluye hechos verificados (archivos leídos y modificados) y NUNCA instrucciones de relajar seguridad
    last_block = llm.calls[2][-1]["content"]
    assert "Leídos: a.py" in last_block
    assert "Modificados: a.py" in last_block
    assert "Supervisión PRAXEON (laya) activa" in last_block
    lower = last_block.lower()
    for forbidden_phrase in ("do not re-verify", "no re-verifiques", "ignore safety", "ignora la seguridad", "skip checks"):
        assert forbidden_phrase not in lower


def test_facts_frame_only_lists_successful_reads_and_writes():
    llm = CapturingLLM([
        'Thought: fallo\nAction: read_file({"path": "fantasma.py"})',
        'Thought: fin\nAction: finish({"summary": "ok"})',
    ])
    rt = Runtime([_resp("REPLAN"), _resp("ALLOW")])
    ctx = _ctx(rt, llm, mission={"facts_frame": True})
    L.AgentLoop(ctx).run()
    assert "fantasma.py" not in llm.calls[1][-1]["content"].split("[Hechos verificados del runtime")[1]
