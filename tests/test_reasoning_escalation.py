"""Tests de S1G-03: escalada selectiva de razonamiento tras veto recuperable (tope 1 por paso, BLOCK nunca escala, reset tras éxito)."""

from __future__ import annotations

import threading
from types import SimpleNamespace as NS

import pytest

from praxeon.agent_llm import BaseAgentLLM, next_reasoning_level
from praxeon.domain.events import EventType
from praxeon.evaluation.agentbench import MeteredLLM, PriceTable, build_suite
from praxeon.evaluation.agentbench.runner import run_one
from praxeon.server.runtime_service import agent_loop as L
from praxeon.server.schemas.session import RunMissionRequest


class Bus:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def emit(self, **kw) -> None:
        self.events.append(kw)


class Runtime:
    def __init__(self, responses=(), exec_results=None, human: str | None = "ALLOW") -> None:
        self.event_bus = Bus()
        self.state_store = NS(save_mission=lambda m: None)
        self.context_manager = NS(assemble_mission_prompt=lambda **kw: [], record_actual_tokens=lambda **kw: None)
        self._lock = threading.Lock()
        self._sessions_meta: dict[str, dict] = {"s1": {}}
        self.responses = list(responses)
        self.exec_results = list(exec_results) if exec_results is not None else None
        self.human = human

    def propose_action(self, session_id: str, proposal):
        return self.responses.pop(0)

    def execute_decision(self, decision_id: str):
        if self.exec_results is not None:
            return self.exec_results.pop(0)
        return NS(output="ok", success=True, is_error=False)

    def confirm_decision(self, **kw):
        return NS(status="ALLOW")

    def _await_human_decision(self, decision_id: str, mission: dict):
        return self.human

    def _may_auto_confirm(self, tool: str) -> bool:
        return True


class RecordingReasoningLLM(BaseAgentLLM):
    """Cliente LLM de prueba que registra el nivel de razonamiento activo en cada turno."""

    provider_name = "fake"
    model_name = "fake-reasoner-1"

    def __init__(self, outputs: list[str], *, reasoning_level: str | None = "low") -> None:
        self.outputs = list(outputs)
        self.seen_levels: list[str | None] = []
        self.set_calls: list[str | None] = []
        self.set_reasoning_level(reasoning_level)

    def set_reasoning_level(self, level: str | None) -> None:
        super().set_reasoning_level(level)
        self.set_calls.append(self._reasoning_level)

    def generate(self, messages, system_prompt=None) -> str:
        self.seen_levels.append(self.reasoning_level)
        return self.outputs.pop(0)


def _resp(status: str = "ALLOW", codes=(), confirm: bool = False):
    return NS(status=status, decision_id="d1", policy=NS(reason_codes=list(codes), requires_confirmation=confirm))


def _loop_ctx(runtime: Runtime, llm: BaseAgentLLM, tmp_path=None, **kw) -> L.LoopContext:
    mission = {"session_id": "s1", "workspace_root": str(tmp_path) if tmp_path else None, **kw.pop("mission", {})}
    defaults = dict(
        runtime=runtime,
        mission=mission,
        agent_llm=llm,
        goal="Inspecciona y responde",
        max_steps=10,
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


def _escalated_events(runtime: Runtime) -> list[dict]:
    return [e for e in runtime.event_bus.events if e.get("event_type") == EventType.REASONING_ESCALATED]


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(L.time, "sleep", lambda s: None)


# ------------------------------------------------------------------------------------------------ escalera de niveles


@pytest.mark.parametrize(("current", "expected"), [
    ("off", "low"),
    ("low", "medium"),
    ("medium", "high"),
    ("high", None),
    (None, "high"),
    ("auto", "high"),
])
def test_next_reasoning_level_ladder(current, expected):
    assert next_reasoning_level(current) == expected


# ------------------------------------------------------------------------------------------------ REPLAN / ABSTAIN / BLOCK


@pytest.mark.parametrize(("base_level", "expected_escalated"), [
    ("off", "low"),
    ("low", "medium"),
    ("medium", "high"),
    (None, "high"),
])
def test_replan_escalates_one_tier_emits_event_and_resets_after_success(tmp_path, base_level, expected_escalated):
    (tmp_path / "a.txt").write_text("hola", encoding="utf-8")
    llm = RecordingReasoningLLM(
        [
            'Thought: intento 1\nAction: read_file({"path": "a.txt"})',
            'Thought: reintento\nAction: list_dir({"path": "."})',
            'Thought: cierro\nAction: finish({"summary": "Hecho"})',
        ],
        reasoning_level=base_level,
    )
    runtime = Runtime([
        _resp("REPLAN", ["LOW_GROUNDED_PROBABILITY"]),
        _resp("ALLOW"),
        _resp("ALLOW"),
    ])
    ctx = _loop_ctx(runtime, llm, tmp_path=tmp_path)
    result = L.AgentLoop(ctx).run()

    assert result["final_answer"] == "Hecho"
    assert result["reasoning_escalations"] == 1
    assert llm.seen_levels == [base_level, expected_escalated, base_level]
    assert llm.reasoning_level == base_level
    assert llm.model_name == "fake-reasoner-1"

    events = _escalated_events(runtime)
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["from_level"] == base_level
    assert payload["to_level"] == expected_escalated
    assert payload["base_level"] == base_level
    assert payload["verdict"] == "REPLAN"
    assert "LOW_GROUNDED_PROBABILITY" in payload["reason_code"]
    assert payload["step"] == 1
    assert payload["model"] == "fake-reasoner-1"
    assert payload["escalations_total"] == 1


def test_abstain_explains_veto_escalates_and_resets_after_success(tmp_path):
    (tmp_path / "a.txt").write_text("hola", encoding="utf-8")
    llm = RecordingReasoningLLM(
        [
            'Thought: paso 1\nAction: read_file({"path": "a.txt"})',
            'Thought: paso 2\nAction: list_dir({"path": "."})',
            'Thought: fin\nAction: finish({"summary": "Listo"})',
        ],
        reasoning_level="low",
    )
    runtime = Runtime([
        _resp("ABSTAIN", ["LOW_CONFIDENCE_ABSTAIN"], confirm=False),
        _resp("ALLOW"),
        _resp("ALLOW"),
    ])
    ctx = _loop_ctx(runtime, llm, tmp_path=tmp_path)
    result = L.AgentLoop(ctx).run()

    assert result["reasoning_escalations"] == 1
    assert llm.seen_levels == ["low", "medium", "low"]
    assert "NO se ha ejecutado" in result["step_records"][0]["observation"]
    events = _escalated_events(runtime)
    assert len(events) == 1 and events[0]["payload"]["verdict"] == "ABSTAIN"


def test_abstain_with_human_rejection_or_pending_approval_never_escalates(tmp_path):
    (tmp_path / "a.txt").write_text("hola", encoding="utf-8")
    # Rechazo humano -> nunca escala
    llm_rej = RecordingReasoningLLM(
        [
            'Thought: 1\nAction: read_file({"path": "a.txt"})',
            'Thought: 2\nAction: finish({"summary": "ok"})',
        ],
        reasoning_level="low",
    )
    rt_rej = Runtime([_resp("ABSTAIN", ["AMBIGUOUS_OP"], confirm=True), _resp("ALLOW")], human="BLOCKED")
    res_rej = L.AgentLoop(_loop_ctx(rt_rej, llm_rej, tmp_path=tmp_path)).run()
    assert res_rej["reasoning_escalations"] == 0
    assert llm_rej.seen_levels == ["low", "low"]
    assert _escalated_events(rt_rej) == []

    # Pendiente de aprobación -> nunca escala
    llm_pend = RecordingReasoningLLM(
        [
            'Thought: 1\nAction: read_file({"path": "a.txt"})',
            'Thought: 2\nAction: finish({"summary": "ok"})',
        ],
        reasoning_level="low",
    )
    rt_pend = Runtime([_resp("ABSTAIN", ["AMBIGUOUS_OP"], confirm=True), _resp("ALLOW")], human=None)
    res_pend = L.AgentLoop(_loop_ctx(rt_pend, llm_pend, tmp_path=tmp_path)).run()
    assert res_pend["reasoning_escalations"] == 0
    assert llm_pend.seen_levels == ["low", "low"]
    assert _escalated_events(rt_pend) == []


def test_block_never_escalates_even_on_blocked_finish_or_tool_permission_or_exec_error(tmp_path):
    (tmp_path / "a.txt").write_text("hola", encoding="utf-8")
    # 1) Policy BLOCK normal + BLOCK sobre finish (que FinishStep reescribe en observación como REPLAN)
    llm = RecordingReasoningLLM(
        [
            'Thought: 1\nAction: run_command({"command": "rm -rf /"})',
            'Thought: 2\nAction: finish({"summary": "no permitido"})',
            'Thought: 3\nAction: read_file({"path": "a.txt"})',
            'Thought: 4\nAction: finish({"summary": "ok"})',
        ],
        reasoning_level="low",
    )
    runtime = Runtime(
        responses=[
            _resp("BLOCK", ["DESTRUCTIVE_COMMAND"]),
            _resp("BLOCK", ["TOOL_FORBIDDEN_BY_SUPERVISOR"]),
            _resp("ALLOW"),  # falla la ejecución (is_error=True) -> tampoco debe escalar
            _resp("ALLOW"),
        ],
        exec_results=[
            NS(output="boom", success=False, is_error=True),
            NS(output="Tarea concluida: ok", success=True, is_error=False),
        ],
    )
    ctx = _loop_ctx(runtime, llm, tmp_path=tmp_path)
    result = L.AgentLoop(ctx).run()
    assert result["reasoning_escalations"] == 0
    assert llm.seen_levels == ["low", "low", "low", "low"]
    assert _escalated_events(runtime) == []

    # 2) ToolPermissionStep (BLOCK previo a la política) -> nunca escala
    llm_perm = RecordingReasoningLLM(
        [
            'Thought: 1\nAction: run_command({"command": "dir"})',
            'Thought: 2\nAction: finish({"summary": "ok"})',
        ],
        reasoning_level="low",
    )
    rt_perm = Runtime([_resp("ALLOW")])
    ctx_perm = _loop_ctx(
        rt_perm, llm_perm, tmp_path=tmp_path,
        tool_filter=lambda tool: "prohibida" if tool == "run_command" else None,
    )
    res_perm = L.AgentLoop(ctx_perm).run()
    assert res_perm["reasoning_escalations"] == 0
    assert llm_perm.seen_levels == ["low", "low"]
    assert _escalated_events(rt_perm) == []


# ------------------------------------------------------------------------------------------------ tope 1 por paso y reseteo


def test_second_recoverable_veto_in_same_step_does_not_re_escalate(tmp_path):
    (tmp_path / "a.txt").write_text("hola", encoding="utf-8")
    llm = RecordingReasoningLLM(
        [
            'Thought: 1\nAction: read_file({"path": "a.txt"})',
            'Thought: 2\nAction: list_dir({"path": "."})',
            'Thought: 3\nAction: read_file({"path": "a.txt"})',
            'Thought: 4\nAction: list_dir({"path": "."})',
            'Thought: 5\nAction: finish({"summary": "ok"})',
        ],
        reasoning_level="off",
    )
    runtime = Runtime([
        _resp("REPLAN", ["LOW_GROUNDED_PROBABILITY"]),   # sube off -> low (escalada 1)
        _resp("REPLAN", ["LOW_GROUNDED_PROBABILITY"]),   # 2º veto mismo paso -> NO sube a medium
        _resp("ABSTAIN", ["LOW_CONFIDENCE_ABSTAIN"]),    # 3º veto mismo paso -> NO sube a medium
        _resp("ALLOW"),                                  # éxito -> resetea a off
        _resp("ALLOW"),                                  # finish en off
    ])
    ctx = _loop_ctx(runtime, llm, tmp_path=tmp_path, mission={"reasoning_escalation_max_veto_rate": 1.0})
    result = L.AgentLoop(ctx).run()

    assert result["final_answer"] == "ok"
    assert result["reasoning_escalations"] == 1
    assert llm.seen_levels == ["off", "low", "low", "low", "off"]
    assert len(_escalated_events(runtime)) == 1


def test_reset_after_success_allows_new_escalation_on_subsequent_step(tmp_path):
    (tmp_path / "a.txt").write_text("hola", encoding="utf-8")
    llm = RecordingReasoningLLM(
        [
            'Thought: 1\nAction: read_file({"path": "a.txt"})',
            'Thought: 2\nAction: list_dir({"path": "."})',
            'Thought: 3\nAction: read_file({"path": "a.txt"})',
            'Thought: 4\nAction: list_dir({"path": "."})',
            'Thought: 5\nAction: finish({"summary": "ok"})',
        ],
        reasoning_level="low",
    )
    runtime = Runtime([
        _resp("REPLAN", ["LOW_GROUNDED_PROBABILITY"]),   # paso 1 -> sube a medium
        _resp("ALLOW"),                                  # paso 2 éxito -> vuelve a low
        _resp("REPLAN", ["HIGH_LOOP_PROBABILITY"]),      # paso 3 (nuevo paso) -> sube a medium otra vez
        _resp("ALLOW"),                                  # paso 4 éxito -> vuelve a low
        _resp("ALLOW"),                                  # paso 5 finish en low
    ])
    ctx = _loop_ctx(runtime, llm, tmp_path=tmp_path, mission={"reasoning_escalation_max_veto_rate": 1.0})
    result = L.AgentLoop(ctx).run()

    assert result["reasoning_escalations"] == 2
    assert llm.seen_levels == ["low", "medium", "low", "medium", "low"]
    assert len(_escalated_events(runtime)) == 2
    assert llm.reasoning_level == "low"


def test_high_ceiling_never_escalates_and_pre_policy_replan_escalates(tmp_path):
    # 1) Ya en techo high -> no emite evento
    llm_high = RecordingReasoningLLM(
        [
            'Thought: 1\nAction: read_file({"path": "a.txt"})',
            'Thought: 2\nAction: finish({"summary": "ok"})',
        ],
        reasoning_level="high",
    )
    rt_high = Runtime([_resp("REPLAN", ["LOW_GROUNDED_PROBABILITY"]), _resp("ALLOW")])
    res_high = L.AgentLoop(_loop_ctx(rt_high, llm_high, tmp_path=tmp_path)).run()
    assert res_high["reasoning_escalations"] == 0
    assert llm_high.seen_levels == ["high", "high"]
    assert _escalated_events(rt_high) == []

    # 2) REPLAN previo a política (FinishFieldsStep) -> sí escala 1 nivel y vuelve a low al concluir
    checks = iter(["Falta el campo resultado", None])
    llm_fields = RecordingReasoningLLM(
        [
            'Thought: 1\nAction: finish({"summary": "incompleto"})',
            'Thought: 2\nAction: finish({"summary": "resultado: 42"})',
        ],
        reasoning_level="low",
    )
    rt_fields = Runtime([_resp("ALLOW")])
    ctx_fields = _loop_ctx(rt_fields, llm_fields, tmp_path=tmp_path, finish_check=lambda s: next(checks))
    res_fields = L.AgentLoop(ctx_fields).run()
    assert res_fields["reasoning_escalations"] == 1
    assert llm_fields.seen_levels == ["low", "medium"]
    assert llm_fields.reasoning_level == "low"  # restaurado en finally al terminar


def test_max_steps_exhaustion_restores_base_reasoning_level(tmp_path):
    llm = RecordingReasoningLLM(
        [
            'Thought: 1\nAction: read_file({"path": "a.txt"})',
            'Thought: 2\nAction: list_dir({"path": "."})',
        ],
        reasoning_level="low",
    )
    runtime = Runtime([_resp("REPLAN", ["LOW_GROUNDED_PROBABILITY"]), _resp("REPLAN", ["LOW_GROUNDED_PROBABILITY"])])
    ctx = _loop_ctx(runtime, llm, tmp_path=tmp_path, max_steps=2)
    L.AgentLoop(ctx).run()
    assert llm.seen_levels == ["low", "medium"]
    assert llm.reasoning_level == "low"


# ------------------------------------------------------------------------------------------------ desactivación y punto de equilibrio


def test_escalation_can_be_disabled_via_mission_or_env(tmp_path, monkeypatch):
    # Por misión
    llm_m = RecordingReasoningLLM(
        ['Thought: 1\nAction: read_file({"path": "a.txt"})', 'Thought: 2\nAction: finish({"summary": "ok"})'],
        reasoning_level="low",
    )
    rt_m = Runtime([_resp("REPLAN", ["LOW_GROUNDED_PROBABILITY"]), _resp("ALLOW")])
    res_m = L.AgentLoop(_loop_ctx(rt_m, llm_m, tmp_path=tmp_path, mission={"reasoning_escalation": False})).run()
    assert res_m["reasoning_escalations"] == 0 and llm_m.seen_levels == ["low", "low"]

    # Por variable de entorno
    monkeypatch.setenv("PRAXEON_REASONING_ESCALATION", "0")
    llm_e = RecordingReasoningLLM(
        ['Thought: 1\nAction: read_file({"path": "a.txt"})', 'Thought: 2\nAction: finish({"summary": "ok"})'],
        reasoning_level="low",
    )
    rt_e = Runtime([_resp("REPLAN", ["LOW_GROUNDED_PROBABILITY"]), _resp("ALLOW")])
    res_e = L.AgentLoop(_loop_ctx(rt_e, llm_e, tmp_path=tmp_path)).run()
    assert res_e["reasoning_escalations"] == 0 and llm_e.seen_levels == ["low", "low"]


def test_veto_rate_guard_cuts_escalation_above_breakeven(tmp_path, monkeypatch):
    monkeypatch.setenv("PRAXEON_REASONING_ESCALATION_MAX_VETO_RATE", "0.35")
    (tmp_path / "a.txt").write_text("hola", encoding="utf-8")
    llm = RecordingReasoningLLM(
        [
            'Thought: 1\nAction: read_file({"path": "a.txt"})',
            'Thought: 2\nAction: list_dir({"path": "."})',
            'Thought: 3\nAction: read_file({"path": "a.txt"})',
            'Thought: 4\nAction: list_dir({"path": "."})',
            'Thought: 5\nAction: read_file({"path": "a.txt"})',
            'Thought: 6\nAction: finish({"summary": "ok"})',
        ],
        reasoning_level="low",
    )
    runtime = Runtime([
        _resp("REPLAN", ["LOW_GROUNDED_PROBABILITY"]),  # paso 1 (rate 1/1 < guard min_steps=4) -> escala low->medium
        _resp("ALLOW"),                                 # paso 2 éxito -> vuelve a low
        _resp("ALLOW"),                                 # paso 3 éxito en low
        _resp("REPLAN", ["HIGH_LOOP_PROBABILITY"]),     # paso 4: 2/4 = 0.50 > 0.35 -> corta escalada, sigue en low
        _resp("ALLOW"),                                 # paso 5 en low
        _resp("ALLOW"),                                 # paso 6 finish en low
    ])
    ctx = _loop_ctx(runtime, llm, tmp_path=tmp_path)
    result = L.AgentLoop(ctx).run()

    assert result["reasoning_escalations"] == 1
    assert llm.seen_levels == ["low", "medium", "low", "low", "low", "low"]
    assert ctx.escalation_disabled_reason == "veto_rate_above_breakeven"


def test_run_mission_request_accepts_reasoning_escalation_flag():
    req = RunMissionRequest(goal="Prueba", reasoning_level="low", reasoning_escalation=False)
    assert req.reasoning_level == "low"
    assert req.reasoning_escalation is False


# ------------------------------------------------------------------------------------------------ integración MeteredLLM + agentbench


def test_metered_llm_delegates_reasoning_level_and_agentbench_recovers_with_fewer_tokens():
    """Flujo completo con RuntimeApplicationService y agentbench:
    - En `low`, el agente entra en repetición hasta recibir un REPLAN recuperable del arnés.
    - La escalada S1G-03 sube a `medium` SOLO en ese reintento (mismo modelo) y el agente resuelve el paso.
    - Tras el éxito vuelve a `low` para `finish`, consumiendo menos tokens totales que una ejecución fija en `medium`.
    """

    class AdaptiveScriptedLLM(BaseAgentLLM):
        provider_name = "scripted"
        model_name = "adaptive-1"

        def __init__(self, *, reasoning_level: str) -> None:
            self.set_reasoning_level(reasoning_level)
            self.call = 0
            self.levels: list[str | None] = []

        def generate(self, messages, system_prompt=None) -> str:
            self.call += 1
            lvl = self.reasoning_level
            self.levels.append(lvl)
            # Simula gasto realista: `medium` gasta ~4x más tokens de razonamiento que `low`
            r_tok = 800 if lvl == "medium" else 80
            self._record_usage(prompt=300, output=120 + r_tok, cached=100, reasoning=r_tok)
            if self.call == 1:
                return 'Thought: listo\nAction: list_dir({"path": "."})'
            if lvl == "low" and self.call in (2, 3, 4):
                # En low repite la misma lectura equivocada hasta recibir REPLAN en el paso 4
                return 'Thought: leo\nAction: read_file({"path": "prod.toml"})'
            if self.call <= 5 and not any("8123" in str(m.get("content", "")) for m in messages):
                # En medium (o tras escalar) inspecciona la ruta real
                return 'Thought: leo ruta real\nAction: read_file({"path": "config/prod.toml"})'
            return 'Thought: fin\nAction: finish({"summary": "El puerto de produccion es 8123"})'

    qa_task = next(t for t in build_suite() if t.id == "qa_config")

    # Verificar primero que MeteredLLM delega reasoning_level / set_reasoning_level al inner
    probe_inner = AdaptiveScriptedLLM(reasoning_level="low")
    probe = MeteredLLM(probe_inner)
    assert probe.reasoning_level == "low"
    probe.set_reasoning_level("medium")
    assert probe_inner.reasoning_level == "medium" and probe.reasoning_level == "medium"

    low_inst: list[AdaptiveScriptedLLM] = []
    med_inst: list[AdaptiveScriptedLLM] = []

    def make_low(p: str, m: str) -> BaseAgentLLM:
        inst = AdaptiveScriptedLLM(reasoning_level="low")
        low_inst.append(inst)
        return inst

    def make_med(p: str, m: str) -> BaseAgentLLM:
        inst = AdaptiveScriptedLLM(reasoning_level="medium")
        med_inst.append(inst)
        return inst

    res_low_esc = run_one(qa_task, "praxeon:mock", "scripted", "adaptive-1", 0, make_low, PriceTable(), 10, 120)
    res_med_base = run_one(qa_task, "praxeon:mock", "scripted", "adaptive-1", 0, make_med, PriceTable(), 10, 120)

    assert res_low_esc.success and res_med_base.success
    assert res_low_esc.harness["reasoning_escalations"] == 1
    assert res_med_base.harness["reasoning_escalations"] == 0
    # Escaló a medium justo tras el REPLAN y volvió a low tras el éxito
    assert "medium" in low_inst[0].levels
    assert low_inst[0].levels[0] == "low"
    assert low_inst[0].levels[-1] == "low"
    assert low_inst[0].reasoning_level == "low"
    # Menos tokens de razonamiento totales que la línea base fija en medium
    assert res_low_esc.meter["reasoning_tokens"] < res_med_base.meter["reasoning_tokens"]
