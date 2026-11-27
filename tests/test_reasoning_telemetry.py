"""Pruebas de S1G-04: telemetría de razonamiento por paso (nivel, escaladas, tokens, coste con/sin escalada),
streaming WebSocket con gap recovery, exportación de sesión y reconstrucción desde EventBus."""

from __future__ import annotations

import threading
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

from praxeon.agent_llm import BaseAgentLLM
from praxeon.context.manager import ContextManager, estimate_step_cost, reasoning_telemetry_from_events
from praxeon.domain.events import EventType
from praxeon.server.app import create_app
from praxeon.server.dependencies import RuntimeApplicationService, set_runtime_service
from praxeon.server.runtime_service import agent_loop as L
from praxeon.telemetry.prometheus import get_prometheus_exporter


@pytest.fixture
def runtime_service(tmp_path, monkeypatch):
    monkeypatch.delenv("PRAXEON_API_KEY", raising=False)
    monkeypatch.delenv("PRAXEON_SECRET_KEY", raising=False)
    service = RuntimeApplicationService(db_dir=str(tmp_path / "db"))
    set_runtime_service(service)
    yield service
    set_runtime_service(None)


def test_estimate_step_cost_handles_reported_local_catalog_and_unknown():
    # 1) Coste real reportado por el proveedor
    c_rep, r_rep, src_rep = estimate_step_cost(
        provider="claude_cli", model="claude-sonnet-5-5",
        prompt_tokens=1000, cached_tokens=0, output_tokens=200, reasoning_tokens=100,
        reported_cost_usd=0.012,
    )
    assert src_rep == "reported_by_provider" and c_rep == pytest.approx(0.012)
    assert r_rep is not None and 0 < r_rep < 0.012

    # 2) Proveedor local -> coste 0.0 explícito
    c_loc, r_loc, src_loc = estimate_step_cost(
        provider="ollama", model="deepseek-r1:7b",
        prompt_tokens=1000, cached_tokens=0, output_tokens=200, reasoning_tokens=150,
    )
    assert (c_loc, r_loc, src_loc) == (0.0, 0.0, "local_zero")

    # 3) Modelo en catálogo (gemini-3.6-flash: $0.75 in / $3.75 out / $0.075 cached)
    c_cat, r_cat, src_cat = estimate_step_cost(
        provider="gemini", model="gemini-3.6-flash",
        prompt_tokens=2000, cached_tokens=1000, output_tokens=400, reasoning_tokens=300,
    )
    expected_total = (1000 * 0.75 + 1000 * 0.075 + 400 * 3.75) / 1e6
    expected_r = (300 * 3.75) / 1e6
    assert src_cat == "catalog_estimate"
    assert c_cat == pytest.approx(expected_total, rel=1e-4)
    assert r_cat == pytest.approx(expected_r, rel=1e-4)

    # 4) Modelo desconocido -> nunca inventa un precio
    c_unk, r_unk, src_unk = estimate_step_cost(
        provider="custom_cloud", model="misterioso-99b",
        prompt_tokens=1000, cached_tokens=0, output_tokens=200, reasoning_tokens=50,
    )
    assert (c_unk, r_unk, src_unk) == (None, None, "unknown")


def test_context_manager_records_per_step_telemetry_and_splits_escalated_vs_normal():
    cm = ContextManager(enabled=True)
    e1 = cm.record_actual_tokens(
        prompt_tokens=1000, output_tokens=100, cached_tokens=0, cache_hit_status="miss", reasoning_tokens=20,
        session_id="s1", step=1, reasoning_level="low", base_reasoning_level="low", escalated=False,
        provider="gemini", model="gemini-3.6-flash", llm_ms=420.0,
    )
    cm.record_reasoning_escalation("s1", {"step": 1, "from_level": "low", "to_level": "medium", "verdict": "REPLAN"})
    e2 = cm.record_actual_tokens(
        prompt_tokens=1200, output_tokens=500, cached_tokens=800, cache_hit_status="hit", reasoning_tokens=400,
        session_id="s1", step=2, reasoning_level="medium", base_reasoning_level="low", escalated=True,
        provider="gemini", model="gemini-3.6-flash", llm_ms=1150.0,
    )
    e3 = cm.record_actual_tokens(
        prompt_tokens=1400, output_tokens=120, cached_tokens=1000, cache_hit_status="hit", reasoning_tokens=30,
        session_id="s1", step=3, reasoning_level="low", base_reasoning_level="low", escalated=False,
        provider="gemini", model="gemini-3.6-flash", llm_ms=380.0,
    )

    assert e1["escalated"] is False and e2["escalated"] is True and e3["escalated"] is False
    summary = cm.get_session_reasoning_telemetry("s1")
    assert summary["steps_count"] == 3
    assert summary["non_escalated_steps_count"] == 2
    assert summary["escalated_steps_count"] == 1
    assert summary["escalations_count"] == 1
    assert summary["levels_used"] == {"low": 2, "medium": 1}

    normal = summary["by_escalation"]["normal"]
    escalated = summary["by_escalation"]["escalated"]
    assert normal["steps"] == 2 and escalated["steps"] == 1
    assert normal["reasoning_tokens"] == 50 and escalated["reasoning_tokens"] == 400
    assert escalated["avg_cost_usd"] > normal["avg_cost_usd"]
    assert summary["totals"]["reasoning_tokens"] == 450
    assert summary["totals"]["cost_usd"] == pytest.approx(normal["cost_usd"] + escalated["cost_usd"], rel=1e-5)

    metrics = cm.get_metrics()
    assert metrics["actual_reasoning_tokens"] == 450
    assert metrics["reasoning_escalations_total"] == 1
    assert metrics["actual_reasoning_output_ratio"] == pytest.approx(450 / 720, rel=1e-3)

    cm.clear_session("s1")
    assert cm.get_session_reasoning_telemetry("s1")["steps_count"] == 0


def test_agent_loop_emits_reasoning_events_with_gap_recovery_and_session_export(runtime_service, tmp_path, monkeypatch):
    """Flujo completo: bucle con escalada S1G-03 -> eventos numerados -> WebSocket gap recovery -> /context-stats -> /export -> replay tras reinicio."""
    monkeypatch.setattr(L.time, "sleep", lambda s: None)
    (tmp_path / "a.txt").write_text("hola mundo", encoding="utf-8")

    sid = "sess-s1g04-e2e"
    runtime_service.create_session(goal="Leer a.txt y resumir", session_id=sid, workspace_root=str(tmp_path))

    class MeteredScriptedLLM(BaseAgentLLM):
        provider_name = "gemini"
        model_name = "gemini-3.6-flash"

        def __init__(self) -> None:
            self.set_reasoning_level("low")
            self.turns = [
                'Thought: intento 1\nAction: read_file({"path": "a.txt"})',
                'Thought: reintento escalado\nAction: list_dir({"path": "."})',
                'Thought: cierro\nAction: finish({"summary": "Contenido leído."})',
            ]

        def generate(self, messages, system_prompt=None) -> str:
            lvl = self.reasoning_level
            if lvl == "medium":
                self._record_usage(prompt=1200, output=450, cached=800, reasoning=380)
            else:
                self._record_usage(prompt=1000, output=100, cached=400, reasoning=25)
            return self.turns.pop(0)

    llm = MeteredScriptedLLM()
    responses = [
        NS(status="REPLAN", decision_id="d1", policy=NS(reason_codes=["LOW_GROUNDED_PROBABILITY"], requires_confirmation=False)),
        NS(status="ALLOW", decision_id="d2", policy=NS(reason_codes=["OK"], requires_confirmation=False)),
        NS(status="ALLOW", decision_id="d3", policy=NS(reason_codes=["OK"], requires_confirmation=False)),
    ]

    orig_propose = runtime_service.propose_action
    orig_exec = runtime_service.execute_decision

    def fake_propose(session_id: str, proposal):
        # Emitir ACTION_PROPOSED real (con reasoning en provenance) para probar también payload de propuesta y numeración
        runtime_service.event_bus.emit(
            session_id=session_id,
            event_type=EventType.ACTION_PROPOSED,
            node_id=proposal.action_id,
            parent_id=proposal.parent_id,
            payload={
                "action_id": proposal.action_id,
                "tool": proposal.tool,
                "step": proposal.provenance.get("step"),
                "reasoning": proposal.provenance.get("reasoning"),
            },
        )
        return responses.pop(0)

    monkeypatch.setattr(runtime_service, "propose_action", fake_propose)
    monkeypatch.setattr(runtime_service, "execute_decision", lambda decision_id: NS(output="ok", success=True, is_error=False))

    ctx = L.LoopContext(
        runtime=runtime_service,
        mission={"session_id": sid, "workspace_root": str(tmp_path)},
        agent_llm=llm,
        goal="Leer a.txt y resumir",
        max_steps=6,
        delay_sec=0.0,
        provider_name="gemini",
        session_mode="local_restricted",
        system_prompt="SYS",
        id_prefix="",
        root_id=f"root_{sid}",
        owns_session=True,
        anchor_id=f"root_{sid}",
    )
    result = L.AgentLoop(ctx).run()
    assert result["final_answer"] == "Contenido leído."
    assert result["reasoning_escalations"] == 1

    monkeypatch.setattr(runtime_service, "propose_action", orig_propose)
    monkeypatch.setattr(runtime_service, "execute_decision", orig_exec)

    # 1. Verificar secuencia estrictamente monótona y eventos reasoning.recorded + reasoning.escalated
    events = runtime_service.event_bus.get_all_events(sid)
    seqs = [e.sequence for e in events]
    assert seqs == list(range(1, len(events) + 1))

    recorded = [e for e in events if e.type == EventType.REASONING_RECORDED]
    escalated = [e for e in events if e.type == EventType.REASONING_ESCALATED]
    proposed = [e for e in events if e.type == EventType.ACTION_PROPOSED]
    assert len(recorded) == 3
    assert len(escalated) == 1
    assert [e.payload["reasoning_level"] for e in recorded] == ["low", "medium", "low"]
    assert [e.payload["escalated"] for e in recorded] == [False, True, False]
    assert [e.payload["reasoning_tokens"] for e in recorded] == [25, 380, 25]
    assert proposed[1].payload["reasoning"]["escalated"] is True
    assert proposed[1].payload["reasoning"]["reasoning_level"] == "medium"

    # 2. Verificar WebSocket gap recovery respetando la numeración exacta sobre eventos de razonamiento
    app = create_app()
    client = TestClient(app)
    cut_seq = escalated[0].sequence - 1
    with client.websocket_connect(f"/v1/sessions/{sid}/stream?after_sequence={cut_seq}") as ws:
        welcome = ws.receive_json()
        assert welcome["action"] == "connected"
        assert welcome["latest_sequence"] == events[-1].sequence
        expected_tail = [e for e in events if e.sequence > cut_seq]
        received = [ws.receive_json()["data"] for _ in expected_tail]
        assert [r["sequence"] for r in received] == [e.sequence for e in expected_tail]
        types = [r["type"] for r in received]
        assert EventType.REASONING_ESCALATED.value in types
        assert EventType.REASONING_RECORDED.value in types

    # 3. Verificar /context-stats y /export
    stats_resp = client.get(f"/v1/sessions/{sid}/context-stats")
    assert stats_resp.status_code == 200
    stats_data = stats_resp.json()["data"]
    rt = stats_data["reasoning_telemetry"]
    assert rt["steps_count"] == 3
    assert rt["escalations_count"] == 1
    assert rt["by_escalation"]["normal"]["steps"] == 2
    assert rt["by_escalation"]["escalated"]["steps"] == 1
    assert rt["by_escalation"]["escalated"]["avg_cost_usd"] > rt["by_escalation"]["normal"]["avg_cost_usd"]

    export_resp = client.get(f"/v1/sessions/{sid}/export")
    assert export_resp.status_code == 200
    exported = export_resp.json()["data"]
    assert exported["session_id"] == sid
    assert exported["exported_at"]
    assert exported["reasoning_telemetry"]["steps_count"] == 3
    assert exported["reasoning_telemetry"]["by_escalation"]["escalated"]["reasoning_tokens"] == 380
    assert exported["context_metrics"]["actual_reasoning_tokens"] == 430
    assert exported["context_metrics"]["reasoning_escalations_total"] == 1
    assert any(ev["type"] == "reasoning.recorded" for ev in exported["events"])
    assert any(ev["type"] == "reasoning.escalated" for ev in exported["events"])

    # 404 para sesión inexistente
    assert client.get("/v1/sessions/no-existe-s1g04/export").status_code == 404

    # 4. Simular reinicio (memoria de ContextManager vaciada) -> replay determinista desde EventBus
    runtime_service.context_manager.clear_session(sid)
    replayed_export = client.get(f"/v1/sessions/{sid}/export").json()["data"]["reasoning_telemetry"]
    assert replayed_export["steps_count"] == 3
    assert replayed_export["escalations_count"] == 1
    assert replayed_export["totals"]["reasoning_tokens"] == 430
    assert replayed_export["by_escalation"]["normal"]["steps"] == 2
    assert replayed_export["by_escalation"]["escalated"]["steps"] == 1
    assert replayed_export["by_escalation"]["escalated"]["avg_cost_usd"] == rt["by_escalation"]["escalated"]["avg_cost_usd"]

    # 5. Prometheus incluye contadores de tokens de razonamiento y escaladas
    prom_text = get_prometheus_exporter().generate_metrics(runtime_service)
    assert "praxeon_llm_reasoning_tokens_total 430" in prom_text
    assert "praxeon_reasoning_escalations_total 1" in prom_text

    # 6. Helper puro reasoning_telemetry_from_events sobre dicts serializados
    from_dicts = reasoning_telemetry_from_events(exported["events"], session_id=sid)
    assert from_dicts["totals"]["reasoning_tokens"] == 430
    assert from_dicts["escalations_count"] == 1
