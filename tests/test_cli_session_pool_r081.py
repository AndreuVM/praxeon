"""Pruebas unitarias y de integración de Fase 1 (R-081 · RQ-010):
`CliSessionPool`, `chat_id` en backend, entrega incremental con `fake_claude` y `fake_agy`,
desactivación con `PRAXEON_CLI_POOL_MAX=0`, `FileCoordinator.forget_session` y cierre de `own_llms`.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import time
from typing import Any

from fastapi.testclient import TestClient
import pytest

from praxeon.agent_llm import AgyCLILLM, ClaudeCLILLM
from praxeon.runtime.cli_pool import CliPoolKey, CliSessionPool, build_cli_pool_key
from praxeon.server.app import create_app
from praxeon.server.dependencies import RuntimeApplicationService, set_runtime_service


class _FakeLLM:
    """Stub determinista de cliente CLI para pruebas unitarias puras del pool."""

    stateful_session = True

    def __init__(self, name: str = "cli") -> None:
        self.name = name
        self.alive = True
        self.aborted = False
        self.closed = False
        self.tainted = False
        self.warm_prepared = 0

    def has_alive_session(self) -> bool:
        return self.alive and not self.aborted and not self.closed

    def is_tainted(self) -> bool:
        return self.tainted or self.aborted

    def prepare_warm_mission(self) -> bool:
        if not self.has_alive_session() or self.is_tainted():
            return False
        self.warm_prepared += 1
        return True

    def abort(self) -> None:
        self.aborted = True
        self.tainted = True
        self.alive = False

    def end_session(self) -> None:
        self.closed = True
        self.alive = False


def _key(ws: Path, **overrides: Any) -> CliPoolKey:
    params: dict[str, Any] = {
        "provider": "agy",
        "model": "gemini-3.8-flash-medium",
        "base_reasoning_level": "medium",
        "workspace_root": str(ws),
        "agy_tools": (),
        "system_prompt": "PROMPT_BASE",
        "workflow_id": None,
    }
    params.update(overrides)
    return build_cli_pool_key(**params)


def test_pool_hit_and_miss_on_every_key_field(tmp_path: Path) -> None:
    """Cada campo de CliPoolKey invalida y cierra el proceso anterior (con foco en FE-015/FE-016 `agy_tools`)."""
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()

    pool = CliSessionPool(max_size=4, ttl_seconds=600.0)
    try:
        base_k = _key(ws1, agy_tools=["web_search", "read_files"])
        # Orden distinto de agy_tools produce exactamente la misma clave
        reordered_k = _key(ws1, agy_tools=["read_files", "web_search"])
        assert base_k == reordered_k

        created: list[_FakeLLM] = []

        def _factory() -> _FakeLLM:
            inst = _FakeLLM(f"llm-{len(created) + 1}")
            created.append(inst)
            return inst

        # 1. Cold start -> release -> hit con misma clave (herramientas reordenadas)
        l1 = pool.acquire(chat_id="chat-1", key=base_k, factory=_factory)
        assert l1.reused is False and l1.pooled is True
        assert pool.release(l1, keep=True) is True

        l2 = pool.acquire(chat_id="chat-1", key=reordered_k, factory=_factory)
        assert l2.reused is True and l2.llm is l1.llm
        assert pool.release(l2, keep=True) is True

        # 2. Cada cambio de campo de CliPoolKey provoca miss y cierra el proceso anterior
        mutations = [
            ("provider", {"provider": "claude_cli"}),
            ("model", {"model": "gemini-4-carbon-low"}),
            ("base_reasoning_level", {"base_reasoning_level": "high"}),
            ("workspace_root", {"workspace_root": str(ws2)}),
            ("agy_tools_removed", {"agy_tools": ["web_search"]}),
            ("agy_tools_added", {"agy_tools": ["web_search", "read_files", "write_files"]}),
            ("agy_tools_cleared", {"agy_tools": []}),
            ("system_prompt", {"system_prompt": "PROMPT_CON_NUEVO_MCP"}),
        ]
        prev_llm = l2.llm
        for label, delta in mutations:
            merged = {"agy_tools": ["web_search", "read_files"], **delta}
            mutated_key = _key(ws1, **merged)
            lease = pool.acquire(chat_id="chat-1", key=mutated_key, factory=_factory)
            assert lease.reused is False, f"Debió hacer miss al cambiar {label}"
            assert lease.miss_reason == "config_changed", f"Motivo esperado config_changed en {label}"
            assert prev_llm.closed is True, f"Debió cerrar proceso previo al cambiar {label}"
            assert lease.llm is not prev_llm
            prev_llm = lease.llm
            assert pool.release(lease, keep=True) is True

        # 3. Workflow jamás reutiliza ni entra al pool
        wf_lease = pool.acquire(chat_id="chat-1", key=_key(ws1, workflow_id="wf-1"), factory=_factory)
        assert wf_lease.reused is False and wf_lease.pooled is False and wf_lease.miss_reason == "workflow_excluded"
        assert pool.release(wf_lease, keep=True) is False
        assert wf_lease.llm.closed is True

        # 4. Sin chat_id nunca entra al pool ni reutiliza
        anon_lease = pool.acquire(chat_id=None, key=base_k, factory=_factory)
        assert anon_lease.reused is False and anon_lease.pooled is False and anon_lease.miss_reason == "no_chat_id"
        assert pool.release(anon_lease, keep=True) is False
        assert anon_lease.llm.closed is True
    finally:
        pool.close_all()


def test_pool_lru_eviction_only_idle_and_busy_isolation(tmp_path: Path) -> None:
    """LRU expulsa solo ociosos; misiones simultáneas sobre el mismo chat o con pool lleno no se pisan."""
    ws = tmp_path / "ws"
    ws.mkdir()
    now_box = [1000.0]
    pool = CliSessionPool(max_size=2, ttl_seconds=600.0, clock=lambda: now_box[0])
    k = _key(ws)
    try:
        # chat-A y chat-B ocupan las 2 plazas; chat-A queda ocioso primero, chat-B sigue leased (activo)
        la = pool.acquire(chat_id="chat-A", key=k, factory=lambda: _FakeLLM("A"))
        lb = pool.acquire(chat_id="chat-B", key=k, factory=lambda: _FakeLLM("B"))
        pool.release(la, keep=True)  # A ocioso, B activo

        # Misión simultánea para chat-B (ya leased) -> efímera aislada, no toca B
        lb_concurrent = pool.acquire(chat_id="chat-B", key=k, factory=lambda: _FakeLLM("B2"))
        assert lb_concurrent.pooled is False and lb_concurrent.reused is False
        assert lb_concurrent.miss_reason == "chat_busy"
        assert lb.llm.closed is False
        pool.release(lb_concurrent, keep=True)
        assert lb_concurrent.llm.closed is True
        assert lb.llm.closed is False

        # Llega chat-C -> expulsa a chat-A (ocioso LRU), jamás a chat-B (activo)
        lc = pool.acquire(chat_id="chat-C", key=k, factory=lambda: _FakeLLM("C"))
        assert lc.pooled is True and la.llm.closed is True and lb.llm.closed is False

        # Ahora B y C están ambos activos (leased): llega chat-D -> abre efímero sin matar ni B ni C
        ld = pool.acquire(chat_id="chat-D", key=k, factory=lambda: _FakeLLM("D"))
        assert ld.pooled is False and ld.miss_reason == "pool_full_all_leased"
        assert lb.llm.closed is False and lc.llm.closed is False
        pool.release(ld, keep=True)
        assert ld.llm.closed is True

        # Liberar B y C y verificar expiración TTL
        pool.release(lb, keep=True)
        pool.release(lc, keep=True)
        now_box[0] += 601.0
        assert pool.sweep_expired() == 2
        assert lb.llm.closed is True and lc.llm.closed is True
        assert pool.stats()["total"] == 0
        assert pool.stats()["metrics"]["ttl_expired"] == 2
        assert pool.stats()["metrics"]["lru_evicted"] == 1
    finally:
        pool.close_all()


def test_pool_disabled_and_abort_discard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Con PRAXEON_CLI_POOL_MAX=0 se desactiva el pool; un proceso abortado nunca vuelve al pool."""
    ws = tmp_path / "ws"
    ws.mkdir()
    k = _key(ws)

    # 1. Desactivación global vía env
    monkeypatch.setenv("PRAXEON_CLI_POOL_MAX", "0")
    disabled_pool = CliSessionPool()
    l_dis = disabled_pool.acquire(chat_id="chat-0", key=k, factory=lambda: _FakeLLM("off"))
    assert l_dis.pooled is False and l_dis.miss_reason == "pool_disabled"
    assert disabled_pool.release(l_dis, keep=True) is False
    assert l_dis.llm.closed is True

    # 2. Abort / taint descarta sin devolver
    monkeypatch.setenv("PRAXEON_CLI_POOL_MAX", "4")
    pool = CliSessionPool()
    try:
        la = pool.acquire(chat_id="chat-abort", key=k, factory=lambda: _FakeLLM("abort"))
        la.llm.abort()
        assert pool.release(la, keep=True) is False
        assert la.llm.closed is True
        assert pool.stats()["total"] == 0
        assert pool.stats()["metrics"]["aborted"] >= 1
    finally:
        pool.close_all()


# ------------------------------------------------------------------ Integración con CLIs simuladas reales (subprocesos)

FAKE_CLAUDE_SCRIPT = r'''
import json, os, sys
args = sys.argv[1:]
sp = ""
if "--system-prompt-file" in args:
    sp = open(args[args.index("--system-prompt-file") + 1], encoding="utf-8").read()
log = os.environ["FAKE_POOL_CLAUDE_LOG"]
n = 0
for line in sys.stdin:
    msg = json.loads(line)["message"]["content"]
    n += 1
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"pid": os.getpid(), "n": n, "msg": msg, "system": sp}) + "\n")
    if "Tarea:" in msg:
        answer = 'Thought: Inspecciono el directorio del workspace.\nAction: list_dir({"path": "."})'
    else:
        answer = f'Thought: Ya tengo evidencia, cierro turno {n}.\nAction: finish({{"summary": "ok turno {n} pid={os.getpid()}"}})'
    print(json.dumps({
        "type": "result",
        "is_error": False,
        "result": answer,
        "permission_denials": [],
        "usage": {"input_tokens": 100 * n, "output_tokens": 20, "cache_read_input_tokens": 50},
        "total_cost_usd": 0.001 * n,
    }), flush=True)
'''

FAKE_AGY_SCRIPT = r'''
import json, os, sys
args = sys.argv[1:]
log = os.environ["FAKE_POOL_AGY_LOG"]
n = 0
def emit(obj):
    print(json.dumps(obj), flush=True)
emit({"event": "init", "conversation_id": "conv-pool", "init": {"cwd": os.getcwd(), "tools": []}})
for line in sys.stdin:
    msg = json.loads(line)["message"]["content"]
    n += 1
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"pid": os.getpid(), "n": n, "msg": msg, "args": args}) + "\n")
    if "Tarea:" in msg:
        answer = 'Thought: Inspecciono el directorio con agy.\nAction: list_dir({"path": "."})'
    else:
        answer = f'Thought: Cierro misión agy en turno {n}.\nAction: finish({{"summary": "agy ok {n} pid={os.getpid()}"}})'
    emit({
        "event": "result",
        "result": {
            "conversation_id": "conv-pool",
            "status": "SUCCESS",
            "response": answer,
            "num_turns": n,
            "usage": {"input_tokens": 200 * n, "output_tokens": 15, "cache_read_tokens": 100},
        },
    })
'''


def _make_fake_exe(tmp_path: Path, name: str, script_code: str) -> str:
    script = tmp_path / f"{name}.py"
    script.write_text(script_code, encoding="utf-8")
    if sys.platform == "win32":
        exe = tmp_path / f"{name}.cmd"
        exe.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        exe = tmp_path / name
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        exe.chmod(0o755)
    return str(exe)


def _wait_mission_done(service: RuntimeApplicationService, sid: str, timeout: float = 15.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        summary = service.get_session_summary(sid)
        if summary and str(summary.get("status", "")).lower() in ("completed", "failed", "intervened"):
            # Esperar a que termine también el hilo worker (release del pool)
            thread = service._mission_threads.get(sid)
            if thread is None or not thread.is_alive():
                return summary
        time.sleep(0.05)
    raise TimeoutError(f"Misión {sid} no terminó en {timeout}s")


@pytest.mark.parametrize("provider", ["claude_cli", "agy"])
def test_integration_consecutive_missions_reuse_same_cli_pid_and_send_delta_only(
    provider: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dos misiones consecutivas con el mismo chat_id crean s-1 y s-2 distintos, conservan el PID y omiten chat_history."""
    ws = tmp_path / f"ws_{provider}"
    ws.mkdir()
    cache = tmp_path / f"cache_{provider}"

    log_path = tmp_path / f"{provider}_log.jsonl"
    if provider == "claude_cli":
        exe = _make_fake_exe(tmp_path, "fake_claude", FAKE_CLAUDE_SCRIPT)
        monkeypatch.setenv("FAKE_POOL_CLAUDE_LOG", str(log_path))
    else:
        exe = _make_fake_exe(tmp_path, "fake_agy", FAKE_AGY_SCRIPT)
        monkeypatch.setenv("FAKE_POOL_AGY_LOG", str(log_path))
        monkeypatch.setenv("PRAXEON_AGY_ISOLATE", "0")

    monkeypatch.setenv("PRAXEON_CACHE_DIR", str(cache))
    monkeypatch.setenv("PRAXEON_CLI_POOL_MAX", "4")
    monkeypatch.setenv("PRAXEON_API_KEY", "test-r081-key-1234567890")
    monkeypatch.setenv("PRAXEON_REQUIRE_AUTH", "1")

    import praxeon.agent_llm as llm_mod

    orig_create = llm_mod.create_agent_llm

    def _patched_create(**kwargs: Any) -> Any:
        prov = str(kwargs.get("provider") or "").lower()
        if prov in ("claude_cli", "claude-cli"):
            return ClaudeCLILLM(
                model=kwargs.get("model") or "sonnet",
                executable=exe,
                timeout=30.0,
                reasoning_level=kwargs.get("reasoning_level"),
            )
        if prov in ("agy", "antigravity"):
            return AgyCLILLM(
                model=kwargs.get("model") or "gemini-3.8-flash-medium",
                executable=exe,
                timeout=30.0,
                tools=kwargs.get("agy_tools"),
                workspace_root=kwargs.get("workspace_root"),
                reasoning_level=kwargs.get("reasoning_level"),
            )
        return orig_create(**kwargs)

    monkeypatch.setattr(llm_mod, "create_agent_llm", _patched_create)

    service = RuntimeApplicationService(db_dir=str(cache))
    set_runtime_service(service)
    app = create_app(service=service)
    headers = {"X-API-Key": "test-r081-key-1234567890"}

    try:
        with TestClient(app) as client:
            # Misión 1 (arranque en frío)
            r1 = client.post(
                "/v1/sessions/run",
                headers=headers,
                json={
                    "goal": "Primer objetivo de prueba",
                    "chat_id": "chat-hilo-estable",
                    "llm_provider": provider,
                    "workspace_root": str(ws),
                    "execution_mode": "local_restricted",
                    "max_steps": 3,
                    "step_delay_ms": 10,
                },
            )
            assert r1.status_code == 201, r1.text
            d1 = r1.json()["data"]
            sid1 = d1["session_id"]
            assert d1["chat_id"] == "chat-hilo-estable"
            _wait_mission_done(service, sid1)

            # Verificar que el snapshot también expone chat_id
            snap1 = client.get(f"/v1/sessions/{sid1}", headers=headers)
            assert snap1.status_code == 200
            assert snap1.json()["data"]["chat_id"] == "chat-hilo-estable"

            # Misión 2 sobre el MISMO chat_id (con chat_history pasado por el cliente que debe omitirse al reusar caliente)
            r2 = client.post(
                "/v1/sessions/run",
                headers=headers,
                json={
                    "goal": "Segundo objetivo incremental",
                    "chat_id": "chat-hilo-estable",
                    "llm_provider": provider,
                    "workspace_root": str(ws),
                    "execution_mode": "local_restricted",
                    "max_steps": 3,
                    "step_delay_ms": 10,
                    "chat_history": [
                        {"role": "user", "content": "MARCADOR_HISTORIAL_ANTIGUO_NO_REENVIAR"},
                        {"role": "assistant", "content": "Respuesta vieja"},
                    ],
                },
            )
            assert r2.status_code == 201, r2.text
            d2 = r2.json()["data"]
            sid2 = d2["session_id"]
            assert sid2 != sid1
            assert d2["chat_id"] == "chat-hilo-estable"
            _wait_mission_done(service, sid2)

            recs = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
            # Misión 1 (2 turnos: list_dir + finish) y Misión 2 (2 turnos: list_dir + finish) en el MISMO subproceso
            assert len(recs) == 4
            assert len({r["pid"] for r in recs}) == 1
            assert [r["n"] for r in recs] == [1, 2, 3, 4]
            # Turno 1 de la Misión 2 (recs[2]) envía solo el delta (sin chat_history ni instrucciones del sistema)
            assert "Segundo objetivo incremental" in recs[2]["msg"]
            assert "MARCADOR_HISTORIAL_ANTIGUO_NO_REENVIAR" not in recs[2]["msg"]
            assert "<instrucciones_del_sistema>" not in recs[2]["msg"]

            # Misión 3 con PRAXEON_CLI_POOL_MAX=0 -> vuelve a abrir proceso nuevo y lo cierra al terminar
            monkeypatch.setenv("PRAXEON_CLI_POOL_MAX", "0")
            r3 = client.post(
                "/v1/sessions/run",
                headers=headers,
                json={
                    "goal": "Tercer objetivo con pool apagado",
                    "chat_id": "chat-hilo-estable",
                    "llm_provider": provider,
                    "workspace_root": str(ws),
                    "execution_mode": "local_restricted",
                    "max_steps": 3,
                    "step_delay_ms": 10,
                    "chat_history": [
                        {"role": "user", "content": "MARCADOR_SI_EN_FRIO"},
                    ],
                },
            )
            assert r3.status_code == 201, r3.text
            sid3 = r3.json()["data"]["session_id"]
            _wait_mission_done(service, sid3)

            recs_after = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
            assert len(recs_after) == 6
            assert recs_after[4]["pid"] != recs_after[3]["pid"]
            assert recs_after[4]["n"] == 1
            assert "MARCADOR_SI_EN_FRIO" in recs_after[4]["msg"]
    finally:
        service.cli_pool.close_all()
        set_runtime_service(None)


def test_file_coordinator_forget_session_and_workflow_own_llms_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verifica higiene: forget_session al acabar misión/borrar sesión y cierre garantizado de own_llms en workflows."""
    ws = tmp_path / "ws_hyg"
    ws.mkdir()
    sample = ws / "hola.txt"
    sample.write_text("contenido", encoding="utf-8")
    cache = tmp_path / "cache_hyg"

    service = RuntimeApplicationService(db_dir=str(cache))
    try:
        fc = service.executor.file_coordinator
        assert fc is not None

        # 1. FileCoordinator.forget_session al borrar sesión
        with fc.guard("read_file", {"path": "hola.txt"}, "s-hyg-del", str(ws)):
            pass
        assert any(k[0] == "s-hyg-del" for k in fc._seen)
        service.create_session(goal="test", session_id="s-hyg-del", workspace_root=str(ws))
        service.delete_session("s-hyg-del")
        assert not any(k[0] == "s-hyg-del" for k in fc._seen)

        # 2. FileCoordinator.forget_session al finalizar una misión
        meta = service.start_mission(
            goal="mision rapida",
            session_id="s-hyg-run",
            llm_provider="simulator",
            workspace_root=str(ws),
            max_steps=1,
            step_delay_ms=10,
        )
        with fc.guard("read_file", {"path": "hola.txt"}, meta["session_id"], str(ws)):
            pass
        _wait_mission_done(service, meta["session_id"])
        assert not any(k[0] == meta["session_id"] for k in fc._seen)

        # 3. _run_workflow_mission cierra own_llms en finally incluso si driver.run() lanza
        closed_own: list[str] = []

        class _OwnLLM:
            def end_session(self) -> None:
                closed_own.append("closed")

        class _FakeAgent:
            agent_id = "ag_custom"

            class model:
                provider = "agy"
                model_name = "custom-model-wf"
                reasoning_level = "high"

        class _FakeWorkflow:
            workflow_id = "wf-clean"
            metadata = {"active": True}

        import praxeon.agent_llm as llm_mod
        import praxeon.workflows.mission_driver as driver_mod

        monkeypatch.setattr(service.workflow_editor_service, "get_workflow", lambda _wid: _FakeWorkflow())
        monkeypatch.setattr(llm_mod, "create_agent_llm", lambda **_kw: _OwnLLM())

        class _BoomDriver:
            def __init__(self, **kw: Any) -> None:
                self._llm_for_agent = kw["llm_for_agent"]

            def run(self) -> bool:
                self._llm_for_agent(_FakeAgent())
                raise RuntimeError("fallo simulado del workflow")

        monkeypatch.setattr(driver_mod, "WorkflowMissionDriver", _BoomDriver)

        ok = service._run_workflow_mission(
            {
                "session_id": "s-wf-1",
                "workflow_id": "wf-clean",
                "goal": "probar cierre own_llms",
                "workspace_root": str(ws),
                "llm_provider": "claude_cli",
            },
            base_llm=object(),
            session_mode="local_restricted",
        )
        assert ok is False
        assert closed_own == ["closed"]
    finally:
        service.cli_pool.close_all()
