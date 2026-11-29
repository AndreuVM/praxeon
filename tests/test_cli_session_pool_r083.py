"""Pruebas de Fase 3 (R-083 · RQ-010):
- Aislamiento de `mission_caps` en `agy_hook.py` al reutilizar un proceso `agy` caliente.
- Blindaje de `S1G-03` en procesos CLI con `--effort` fijo (sin mutar la entrada base del pool ni perder deltas `S1G-04`).
- Rotación por ventana de contexto (`PRAXEON_CLI_POOL_MAX_TURNS` y `PRAXEON_CLI_POOL_MAX_PROMPT_TOKENS`).
- Observabilidad completa del pool (métricas JSON, Prometheus y logs estructurados).
- Prueba opt-in con la CLI real de `agy` (`PRAXEON_TEST_REAL_AGY=1`).
"""

from __future__ import annotations

import io
import json
import logging
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace as NS
from typing import Any

from fastapi.testclient import TestClient
import pytest

from praxeon import agy_hook
from praxeon.agent_llm import AgyCLILLM, ClaudeCLILLM
from praxeon.domain.events import EventType
from praxeon.runtime.cli_pool import CliSessionPool, build_cli_pool_key
from praxeon.server.app import create_app
from praxeon.server.bootstrap import build_runtime_service
from praxeon.server.runtime_service import agent_loop as L


def _write_fake_agy_wrapper(
    tmp_path: Path,
    *,
    name: str = "fake_agy",
    log_path: Path | None = None,
    input_tokens_per_turn: int = 500,
    output_tokens_per_turn: int = 100,
    first_turn_action: str = 'list_dir({"path": "."})',
) -> Path:
    """Crea una CLI falsa de `agy` (protocolo stream-json NDJSON) con reporte acumulado de tokens y log de turnos."""
    script = tmp_path / f"{name}.py"
    log_lit = json.dumps(str(log_path)) if log_path is not None else "None"
    code = f"""
import json, os, sys
log_path = {log_lit}
pid = os.getpid()
sys.stdout.write(json.dumps({{"event": "init", "conversation_id": f"conv-{{pid}}"}}) + "\\n")
sys.stdout.flush()
turn = 0
cum_in = 0
cum_out = 0
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    turn += 1
    msg = json.loads(raw)
    content = str((msg.get("message") or {{}}).get("content") or "")
    if log_path:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({{"pid": pid, "turn": turn, "content": content}}) + "\\n")
    cum_in += {int(input_tokens_per_turn)}
    cum_out += {int(output_tokens_per_turn)}
    if "Tarea:" in content or "REPLAN" in content or "veto" in content.lower():
        reply = 'Thought: Voy a inspeccionar el directorio.\\nAction: {first_turn_action}'
    else:
        summary_json = json.dumps({{"summary": f"Hecho en pid={{pid}} turno={{turn}}"}})
        reply = f'Thought: Evidencia recogida en pid={{pid}} turno={{turn}}.\\nAction: finish({{summary_json}})'
    out = {{
        "event": "result",
        "result": {{
            "status": "SUCCESS",
            "response": reply,
            "usage": {{
                "input_tokens": cum_in,
                "output_tokens": cum_out,
                "cache_read_tokens": 0,
                "thinking_tokens": 20 * turn,
            }},
        }},
    }}
    sys.stdout.write(json.dumps(out) + "\\n")
    sys.stdout.flush()
"""
    script.write_text(code, encoding="utf-8")
    if os.name == "nt":
        wrapper = tmp_path / f"{name}.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        wrapper = tmp_path / f"{name}.sh"
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
    return wrapper


def _wait_mission(service: Any, sid: str, timeout: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snap = service.get_session_snapshot(sid)
        if snap and str(snap.get("status", "")).lower() in ("completed", "failed", "stopped"):
            return snap
        time.sleep(0.05)
    raise TimeoutError(f"Misión {sid} no finalizó en {timeout}s")


# ================================================================================================
# 1. Aislamiento de mission_caps en agy_hook.py entre dos misiones en el mismo proceso agy
# ================================================================================================


def test_agy_hook_mission_caps_resets_between_warm_missions_same_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Al reutilizar el mismo proceso `agy`, `prepare_warm_mission` trunca `hook_events.jsonl` y reinicia `events_offset` y `turn`."""
    monkeypatch.setenv("PRAXEON_AGY_ISOLATE", "0")
    fake_agy = _write_fake_agy_wrapper(tmp_path, name="fake_agy_caps", input_tokens_per_turn=600, output_tokens_per_turn=120)

    llm = AgyCLILLM(
        model="gemini-3.8-flash-medium",
        executable=str(fake_agy),
        timeout=15.0,
        tools=("web_search",),
        workspace_root=str(tmp_path),
    )
    try:
        # Misión 1: arranca el subproceso agy y crea state_dir + agy_policy.json
        r1 = llm.generate([{"role": "user", "content": "Tarea: primera búsqueda"}], system_prompt="SYS")
        assert "list_dir" in r1
        pid1 = llm.active_pid()
        assert pid1 is not None
        assert llm.last_usage is not None
        assert llm.last_usage["prompt_tokens"] == 600
        assert llm.last_usage["output_tokens"] == 120

        session = next(iter(llm._sessions.values()))
        assert session.state_dir is not None
        state_dir = Path(session.state_dir)
        policy_path = state_dir / "agy_policy.json"

        # Ajustar mission_caps=2 en la política de este state_dir para probar el límite con rapidez
        policy_data = json.loads(policy_path.read_text(encoding="utf-8"))
        policy_data["caps"] = {"search_web": 5}
        policy_data["mission_caps"] = {"search_web": 2}
        policy_path.write_text(json.dumps(policy_data), encoding="utf-8")

        def _invoke_hook(query: str, conv_id: str = "conv-1") -> int:
            payload = json.dumps({"conversationId": conv_id, "toolCall": {"name": "search_web", "args": {"query": query}}})
            monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
            monkeypatch.setattr(sys, "stdout", io.StringIO())
            monkeypatch.setattr(sys, "stderr", io.StringIO())
            return agy_hook.main(["agy_hook.py", str(policy_path), str(state_dir)])

        # Misión 1: las 2 primeras llamadas pasan; la 3.ª golpea mission_caps=2
        assert _invoke_hook("consulta 1") == 0
        assert _invoke_hook("consulta 2") == 0
        assert _invoke_hook("consulta 3") == 2

        # Guardar un artefacto ya visto y una conversación para verificar que se preservan entre misiones
        session.seen_artifacts = {"img-mision-1.png"}  # type: ignore[attr-defined]
        (state_dir / "defined_subagents.txt").write_text("helper_one\n", encoding="utf-8")

        # Recolectar actividad de misión 1 (avanza events_offset > 0)
        llm._collect_activity(session)
        assert session.events_offset > 0
        act1 = llm.take_activity()
        assert len(act1["tools"]) == 2
        assert act1["denied"] == 1

        # Preparar Misión 2 sobre el MISMO subproceso caliente
        assert llm.prepare_warm_mission() is True
        assert llm.active_pid() == pid1
        assert session.turn == 0
        assert session.events_offset == 0
        assert (state_dir / "hook_events.jsonl").read_text(encoding="utf-8") == ""
        assert (state_dir / "turn").read_text(encoding="utf-8") == "0"
        assert llm.take_activity() == {"tools": [], "denied": 0, "images": []}
        # Se conservan artefactos ya emitidos, convs y subagentes definidos del proceso vivo
        assert getattr(session, "seen_artifacts", set()) == {"img-mision-1.png"}
        assert "conv-1" in (state_dir / "convs.txt").read_text(encoding="utf-8")
        assert "helper_one" in (state_dir / "defined_subagents.txt").read_text(encoding="utf-8")

        # Misión 2: el turno delta corre en el MISMO PID y los deltas S1G-04 miden SOLO Misión 2
        r2 = llm.generate([{"role": "user", "content": "Tarea: segunda búsqueda"}], system_prompt="SYS")
        assert "list_dir" in r2
        assert llm.active_pid() == pid1
        assert llm.last_usage is not None
        assert llm.last_usage["prompt_tokens"] == 600   # delta, no 1200 acumulado
        assert llm.last_usage["output_tokens"] == 120    # delta, no 240 acumulado

        # mission_caps arranca fresco desde 0 en Misión 2: 2 llamadas permitidas y 3.ª bloqueada
        assert _invoke_hook("consulta m2-1") == 0
        assert _invoke_hook("consulta m2-2") == 0
        assert _invoke_hook("consulta m2-3") == 2
    finally:
        llm.end_session()


# ================================================================================================
# 2. Blindaje S1G-03 en procesos CLI con --effort fijo en _open()
# ================================================================================================


class _MinimalBus:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def emit(self, **kw: Any) -> None:
        self.events.append(kw)


class _MinimalRuntime:
    def __init__(self, responses: list[Any]) -> None:
        self.event_bus = _MinimalBus()
        self.state_store = NS(save_mission=lambda m: None)
        self.context_manager = NS(
            assemble_mission_prompt=lambda **kw: [
                {"role": "user", "content": kw.get("goal", "")},
                *[{"role": "user", "content": f"Observación: {r.get('observation', '')}"} for r in kw.get("step_records", [])],
            ],
            record_actual_tokens=lambda **kw: None,
        )
        self._lock = threading.Lock()
        self._sessions_meta: dict[str, dict[str, Any]] = {"s1": {}}
        self.responses = list(responses)

    def propose_action(self, session_id: str, proposal: Any) -> Any:
        return self.responses.pop(0)

    def execute_decision(self, decision_id: str) -> Any:
        return NS(output="README.md", success=True, is_error=False)

    def confirm_decision(self, **kw: Any) -> Any:
        return NS(status="ALLOW")

    def _await_human_decision(self, decision_id: str, mission: dict[str, Any]) -> str:
        return "ALLOW"

    def _may_auto_confirm(self, tool: str) -> bool:
        return True


def test_s1g03_does_not_mutate_fixed_effort_cli_or_pollute_pool_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ante un veto recuperable (REPLAN), AgentLoop no muta un CLI con `--effort` fijo ni contamina la entrada base del pool."""
    monkeypatch.setenv("PRAXEON_AGY_ISOLATE", "0")
    monkeypatch.setattr(L.time, "sleep", lambda s: None)
    fake_agy = _write_fake_agy_wrapper(tmp_path, name="fake_agy_s1g03", input_tokens_per_turn=750, output_tokens_per_turn=90)

    pool = CliSessionPool(max_size=2, ttl_seconds=600.0)
    try:
        key = build_cli_pool_key(
            provider="agy",
            model="gemini-3.8-flash-medium",
            base_reasoning_level="low",
            workspace_root=str(tmp_path),
            agy_tools=(),
            system_prompt="SYS",
        )
        # Antes de _open(), set_reasoning_level funciona con normalidad
        pre_llm = AgyCLILLM(model="gemini-3.8-flash-medium", executable=str(fake_agy), timeout=15.0, reasoning_level="low")
        assert pre_llm.supports_runtime_reasoning_change is False
        pre_llm.set_reasoning_level("medium")
        assert pre_llm.reasoning_level == "medium"
        pre_llm.set_reasoning_level("low")
        assert pre_llm.reasoning_level == "low"

        lease1 = pool.acquire(chat_id="c-s1g03", key=key, factory=lambda: pre_llm)
        assert lease1.reused is False

        runtime = _MinimalRuntime([
            NS(status="REPLAN", decision_id="d1", policy=NS(reason_codes=["LOW_GROUNDED_PROBABILITY"], requires_confirmation=False)),
            NS(status="ALLOW", decision_id="d2", policy=NS(reason_codes=[], requires_confirmation=False)),
            NS(status="ALLOW", decision_id="d3", policy=NS(reason_codes=[], requires_confirmation=False)),
        ])
        ctx = L.LoopContext(
            runtime=runtime,
            mission={"session_id": "s1", "workspace_root": str(tmp_path)},
            agent_llm=lease1.llm,
            goal="Tarea: inspecciona",
            max_steps=5,
            delay_sec=0.0,
            provider_name="agy",
            session_mode="local_restricted",
            system_prompt="SYS",
            id_prefix="",
            root_id="root_s1",
            owns_session=True,
            anchor_id="root_s1",
        )
        res = L.AgentLoop(ctx).run()

        pid_after_loop = lease1.llm.active_pid()
        assert pid_after_loop is not None
        assert res["reasoning_escalations"] == 0
        assert ctx.escalation_disabled_reason == "fixed_effort_cli"
        assert lease1.llm.reasoning_level == "low"
        assert len(lease1.llm._sessions) == 1  # jamás abrió un segundo subproceso escalado
        assert [e for e in runtime.event_bus.events if e.get("event_type") == EventType.REASONING_ESCALATED] == []
        # Deltas S1G-04 intactos (750 por turno, no 1500 acumulado)
        assert res["last_prompt_tokens"] == 750

        # Incluso una llamada manual a set_reasoning_level sobre el proceso vivo no muta el nivel base
        lease1.llm.set_reasoning_level("high")
        assert lease1.llm.reasoning_level == "low"

        assert pool.release(lease1, keep=True, turns_delta=res["steps_used"], last_prompt_tokens=res["last_prompt_tokens"]) is True

        # Misión 2 con la misma CliPoolKey base hace pool_hit sobre el MISMO PID
        lease2 = pool.acquire(chat_id="c-s1g03", key=key, factory=lambda: pytest.fail("No debió abrir otro proceso"))
        assert lease2.reused is True
        assert lease2.llm.active_pid() == pid_after_loop
        pool.release(lease2, keep=True)
    finally:
        pool.close_all()


# ================================================================================================
# 3. Rotación por ventana de contexto: PRAXEON_CLI_POOL_MAX_TURNS y PRAXEON_CLI_POOL_MAX_PROMPT_TOKENS
# ================================================================================================


def test_context_rotation_by_max_turns_restarts_cold_with_chat_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Al superar PRAXEON_CLI_POOL_MAX_TURNS al cierre de una misión, el pool cierra el proceso y la siguiente arranca limpia con chat_history."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "readme.txt").write_text("hola", encoding="utf-8")
    log_file = tmp_path / "agy_turns.jsonl"
    fake_agy = _write_fake_agy_wrapper(tmp_path, name="fake_agy_turns", log_path=log_file, input_tokens_per_turn=400)

    monkeypatch.setenv("PRAXEON_AGY_ISOLATE", "0")
    monkeypatch.setenv("PRAXEON_CLI_POOL_MAX", "4")
    monkeypatch.setenv("PRAXEON_CLI_POOL_MAX_TURNS", "3")
    monkeypatch.setenv("PRAXEON_CLI_POOL_MAX_PROMPT_TOKENS", "0")

    import praxeon.agent_llm as agent_llm_mod

    orig_agy = agent_llm_mod.AgyCLILLM

    def _patched_agy(*args: Any, **kwargs: Any) -> Any:
        kwargs["executable"] = str(fake_agy)
        return orig_agy(*args, **kwargs)

    monkeypatch.setattr(agent_llm_mod, "AgyCLILLM", _patched_agy)

    service = build_runtime_service(security_profile="dev", db_dir=str(tmp_path / "db"))
    try:
        # Misión 1 (2 turnos < max_turns=3): queda caliente en el pool
        m1 = service.start_mission(
            goal="primera tarea",
            chat_id="c-rot-turns",
            workspace_root=str(ws),
            llm_provider="agy",
            llm_model="gemini-3.8-flash-medium",
            supervisor="laya",
            max_steps=4,
            step_delay_ms=0,
        )
        _wait_mission(service, m1["session_id"])
        assert service.cli_pool.stats()["idle"] == 1
        assert service.cli_pool.stats()["recycle_reasons"]["context_rotated"] == 0

        # Misión 2 (2 turnos -> acumulado 4 >= max_turns=3): reutiliza PID1 y al terminar rota (context_rotated=1)
        m2 = service.start_mission(
            goal="segunda tarea",
            chat_id="c-rot-turns",
            workspace_root=str(ws),
            llm_provider="agy",
            llm_model="gemini-3.8-flash-medium",
            supervisor="laya",
            max_steps=4,
            step_delay_ms=0,
            chat_history=[{"role": "user", "content": "HISTORIAL_M1"}],
        )
        _wait_mission(service, m2["session_id"])
        st2 = service.cli_pool.stats()
        assert st2["metrics"]["pool_hit"] == 1
        assert st2["recycle_reasons"]["context_rotated"] == 1
        assert st2["total"] == 0  # proceso cerrado tras rotar

        # Misión 3 (mismo chat_id): arranca en frío con NUEVO PID y recibe chat_history completo
        m3 = service.start_mission(
            goal="tercera tarea",
            chat_id="c-rot-turns",
            workspace_root=str(ws),
            llm_provider="agy",
            llm_model="gemini-3.8-flash-medium",
            supervisor="laya",
            max_steps=4,
            step_delay_ms=0,
            chat_history=[{"role": "user", "content": "HISTORIAL_DESPUES_DE_ROTACION"}],
        )
        _wait_mission(service, m3["session_id"])

        entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        # Misión 1 (turnos 0,1) y Misión 2 (turnos 2,3) comparten PID1; Misión 3 (turnos 4,5) tiene PID2 != PID1
        m1_entries = [e for e in entries if "primera tarea" in e["content"]]
        m2_entries = [e for e in entries if "segunda tarea" in e["content"]]
        m3_entries = [e for e in entries if "tercera tarea" in e["content"]]
        assert len(m1_entries) == 1 and len(m2_entries) == 1 and len(m3_entries) == 1
        assert m1_entries[0]["pid"] == m2_entries[0]["pid"]
        assert "HISTORIAL_M1" not in m2_entries[0]["content"]
        assert m3_entries[0]["pid"] != m1_entries[0]["pid"]
        assert "HISTORIAL_DESPUES_DE_ROTACION" in m3_entries[0]["content"]
        assert "<instrucciones_del_sistema>" in m3_entries[0]["content"]
    finally:
        service.cli_pool.close_all()


def test_context_rotation_by_max_prompt_tokens_restarts_cold_with_chat_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Si el último `prompt_tokens` real de `last_usage` supera PRAXEON_CLI_POOL_MAX_PROMPT_TOKENS, rota al cerrar la misión."""
    ws = tmp_path / "ws_tok"
    ws.mkdir()
    (ws / "a.txt").write_text("x", encoding="utf-8")
    log_file = tmp_path / "agy_tokens.jsonl"
    # Cada turno reporta 15_000 prompt_tokens reales -> supera el límite de 12_000
    fake_agy = _write_fake_agy_wrapper(tmp_path, name="fake_agy_tok", log_path=log_file, input_tokens_per_turn=15000)

    monkeypatch.setenv("PRAXEON_AGY_ISOLATE", "0")
    monkeypatch.setenv("PRAXEON_CLI_POOL_MAX", "4")
    monkeypatch.setenv("PRAXEON_CLI_POOL_MAX_TURNS", "40")
    monkeypatch.setenv("PRAXEON_CLI_POOL_MAX_PROMPT_TOKENS", "12000")

    import praxeon.agent_llm as agent_llm_mod

    orig_agy = agent_llm_mod.AgyCLILLM

    def _patched_agy(*args: Any, **kwargs: Any) -> Any:
        kwargs["executable"] = str(fake_agy)
        return orig_agy(*args, **kwargs)

    monkeypatch.setattr(agent_llm_mod, "AgyCLILLM", _patched_agy)

    service = build_runtime_service(security_profile="dev", db_dir=str(tmp_path / "db"))
    try:
        m1 = service.start_mission(
            goal="mision grande",
            chat_id="c-rot-tok",
            workspace_root=str(ws),
            llm_provider="agy",
            llm_model="gemini-3.8-flash-medium",
            supervisor="laya",
            max_steps=4,
            step_delay_ms=0,
        )
        _wait_mission(service, m1["session_id"])
        st1 = service.cli_pool.stats()
        assert st1["recycle_reasons"]["context_rotated"] == 1
        assert st1["total"] == 0

        m2 = service.start_mission(
            goal="mision siguiente",
            chat_id="c-rot-tok",
            workspace_root=str(ws),
            llm_provider="agy",
            llm_model="gemini-3.8-flash-medium",
            supervisor="laya",
            max_steps=4,
            step_delay_ms=0,
            chat_history=[{"role": "user", "content": "RESUMEN_PREVIO_TOKENS"}],
        )
        _wait_mission(service, m2["session_id"])

        entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        m1_e = [e for e in entries if "mision grande" in e["content"]][0]
        m2_e = [e for e in entries if "mision siguiente" in e["content"]][0]
        assert m1_e["pid"] != m2_e["pid"]
        assert "RESUMEN_PREVIO_TOKENS" in m2_e["content"]
    finally:
        service.cli_pool.close_all()


# ================================================================================================
# 4. Observabilidad del pool: métricas JSON, Prometheus y logs estructurados
# ================================================================================================


class _StubCli:
    def __init__(self) -> None:
        self.alive = True
        self.tainted = False
        self.closed = 0

    def has_alive_session(self) -> bool:
        return self.alive

    def is_tainted(self) -> bool:
        return self.tainted

    def end_session(self) -> None:
        self.closed += 1
        self.alive = False


def test_cli_pool_observability_metrics_prometheus_and_logs(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Verifica contadores, logs estructurados, /v1/metrics JSON y /v1/metrics/prometheus para hits, misses y motivos de reciclaje."""
    now = [1000.0]
    pool = CliSessionPool(max_size=2, ttl_seconds=60.0, max_turns=2, clock=lambda: now[0])
    service = build_runtime_service(security_profile="dev", db_dir=str(tmp_path), cli_pool=pool)
    app = create_app(profile="dev", service=service)
    client = TestClient(app)

    k1 = build_cli_pool_key(provider="agy", model="m1", workspace_root=str(tmp_path), agy_tools=(), system_prompt="S1")
    k2 = build_cli_pool_key(provider="agy", model="m2", workspace_root=str(tmp_path), agy_tools=(), system_prompt="S1")

    try:
        with caplog.at_level(logging.INFO, logger="praxeon.runtime.cli_pool"):
            # 1. pool_miss + pool_hit
            l1 = pool.acquire(chat_id="c1", key=k1, factory=_StubCli)
            pool.release(l1, keep=True, turns_delta=1)
            l1_hit = pool.acquire(chat_id="c1", key=k1, factory=_StubCli)
            assert l1_hit.reused is True
            pool.release(l1_hit, keep=True, turns_delta=0)

            # 2. config_changed
            l1_chg = pool.acquire(chat_id="c1", key=k2, factory=_StubCli)
            assert l1_chg.miss_reason == "config_changed"
            pool.release(l1_chg, keep=True, turns_delta=1)

            # 3. lru_evicted (max_size=2: c1, c2 -> llega c3 y expulsa c1)
            l2 = pool.acquire(chat_id="c2", key=k1, factory=_StubCli)
            pool.release(l2, keep=True, turns_delta=1)
            l3 = pool.acquire(chat_id="c3", key=k1, factory=_StubCli)
            pool.release(l3, keep=True, turns_delta=2)  # turns_delta=2 >= max_turns=2 -> context_rotated!

            # 4. aborted
            l4 = pool.acquire(chat_id="c4", key=k1, factory=_StubCli)
            pool.release(l4, keep=False, reason="aborted")

            # 5. ttl_expired (c2 caduca al avanzar el reloj)
            now[0] += 120.0
            assert pool.sweep_expired() == 1

            # 6. explicit_close
            l5 = pool.acquire(chat_id="c5", key=k1, factory=_StubCli)
            pool.release(l5, keep=True, turns_delta=1)
            assert pool.evict_chat("c5") is True

            # Dejar 1 entrada ociosa para comprobar gauge idle=1
            l6 = pool.acquire(chat_id="c6", key=k1, factory=_StubCli)
            pool.release(l6, keep=True, turns_delta=1)

        stats = pool.stats()
        assert stats["metrics"]["pool_hit"] == 1
        assert stats["metrics"]["pool_miss"] >= 6
        assert stats["recycle_reasons"] == {
            "config_changed": 1,
            "ttl_expired": 1,
            "lru_evicted": 1,
            "context_rotated": 1,
            "aborted": 1,
            "dead_or_aborted": 0,
            "explicit_close": 1,
        }
        assert stats["idle"] == 1
        assert stats["active"] == 0

        # Logs estructurados contienen pool_hit, pool_miss y todos los motivos de reciclaje
        log_text = "\n".join(rec.getMessage() for rec in caplog.records)
        for marker in (
            "pool_hit",
            "pool_miss",
            "motivo=config_changed",
            "motivo=lru_evicted",
            "motivo=context_rotated",
            "motivo=aborted",
            "motivo=ttl_expired",
            "motivo=explicit_close",
        ):
            assert marker in log_text, f"Falta marcador '{marker}' en los logs del pool"

        # Endpoint JSON /v1/metrics incluye el bloque cli_pool completo
        r_json = client.get("/v1/metrics")
        assert r_json.status_code == 200
        cli_json = r_json.json()["data"]["cli_pool"]
        assert cli_json["metrics"]["pool_hit"] == 1
        assert cli_json["recycle_reasons"]["context_rotated"] == 1
        assert cli_json["idle"] == 1

        # Endpoint Prometheus /v1/metrics/prometheus expone counters y gauges del pool
        r_prom = client.get("/v1/metrics/prometheus")
        assert r_prom.status_code == 200
        prom = r_prom.text
        assert 'praxeon_cli_pool_requests_total{result="hit"} 1' in prom
        assert 'praxeon_cli_pool_recycles_total{reason="config_changed"} 1' in prom
        assert 'praxeon_cli_pool_recycles_total{reason="ttl_expired"} 1' in prom
        assert 'praxeon_cli_pool_recycles_total{reason="lru_evicted"} 1' in prom
        assert 'praxeon_cli_pool_recycles_total{reason="context_rotated"} 1' in prom
        assert 'praxeon_cli_pool_recycles_total{reason="aborted"} 1' in prom
        assert 'praxeon_cli_pool_recycles_total{reason="explicit_close"} 1' in prom
        assert 'praxeon_cli_pool_entries{state="idle"} 1' in prom
        assert 'praxeon_cli_pool_entries{state="active"} 0' in prom
    finally:
        pool.close_all()


# ================================================================================================
# 5. Prueba opt-in con la CLI real de `agy` (PRAXEON_TEST_REAL_AGY=1)
# ================================================================================================


@pytest.mark.skipif(
    os.getenv("PRAXEON_TEST_REAL_AGY") != "1",
    reason="Prueba opt-in con agy real: ejecutar con PRAXEON_TEST_REAL_AGY=1.",
)
def test_real_agy_warm_reuse_and_agy_tools_invalidation(tmp_path: Path) -> None:
    """Con `agy` real: el 2.º prompt del mismo chat reutiliza el mismo PID sin arranque en frío y cambiar `agy_tools` abre un proceso nuevo."""
    ws = tmp_path / "real_ws"
    ws.mkdir()
    (ws / "nota.txt").write_text("praxeon-real-agy-test\n", encoding="utf-8")

    pool = CliSessionPool(max_size=2, ttl_seconds=600.0)
    try:
        k_plain = build_cli_pool_key(
            provider="agy",
            model="gemini-3.8-flash-medium",
            base_reasoning_level=None,
            workspace_root=str(ws),
            agy_tools=(),
            system_prompt="Responde en una sola frase corta.",
        )
        k_web = build_cli_pool_key(
            provider="agy",
            model="gemini-3.8-flash-medium",
            base_reasoning_level=None,
            workspace_root=str(ws),
            agy_tools=("web_search",),
            system_prompt="Responde en una sola frase corta.",
        )

        # Prompt 1: arranque en frío
        t0 = time.monotonic()
        l1 = pool.acquire(
            chat_id="c-real-agy",
            key=k_plain,
            factory=lambda: AgyCLILLM(model="gemini-3.8-flash-medium", workspace_root=str(ws)),
        )
        assert l1.reused is False
        out1 = l1.llm.generate([{"role": "user", "content": "Di solo: OK1"}], system_prompt="Responde en una sola frase corta.")
        cold_s = time.monotonic() - t0
        pid1 = l1.llm.active_pid()
        assert out1 and pid1 is not None
        assert pool.release(l1, keep=True, turns_delta=1) is True

        # Prompt 2: reutilización caliente en el MISMO PID (evita el arranque en frío)
        t1 = time.monotonic()
        l2 = pool.acquire(
            chat_id="c-real-agy",
            key=k_plain,
            factory=lambda: pytest.fail("No debió abrir otro proceso agy para la misma CliPoolKey"),
        )
        assert l2.reused is True
        assert l2.llm.prepare_warm_mission() is True
        out2 = l2.llm.generate([{"role": "user", "content": "Di solo: OK2"}], system_prompt="Responde en una sola frase corta.")
        warm_s = time.monotonic() - t1
        pid2 = l2.llm.active_pid()
        assert out2 and pid2 == pid1
        assert warm_s < max(cold_s, 15.0)
        assert pool.release(l2, keep=True, turns_delta=1) is True

        # Prompt 3: activar `agy_tools=("web_search",)` invalida obligatoriamente y arranca un PID distinto
        l3 = pool.acquire(
            chat_id="c-real-agy",
            key=k_web,
            factory=lambda: AgyCLILLM(model="gemini-3.8-flash-medium", tools=("web_search",), workspace_root=str(ws)),
        )
        assert l3.reused is False and l3.miss_reason == "config_changed"
        out3 = l3.llm.generate([{"role": "user", "content": "Di solo: OK3"}], system_prompt="Responde en una sola frase corta.")
        pid3 = l3.llm.active_pid()
        assert out3 and pid3 is not None and pid3 != pid1
        pool.release(l3, keep=True, turns_delta=1)
    finally:
        pool.close_all()
