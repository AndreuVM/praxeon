"""Pruebas integrales de Praxis (R-084, R-085, R-086): parser temporal, almacén, scheduler, herramientas de chat, seguridad, Web Push y API REST."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
import time
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

from praxeon import workspace_store
from praxeon.domain.events import EventType, RuntimeEvent
from praxeon.praxis import (
    PraxisBusyError,
    PraxisSchedule,
    PraxisStore,
    compute_next_run,
    describe_schedule,
    evaluate_due,
    parse_cron,
)
from praxeon.runtime.approval_rules import extract_approval_signature
from praxeon.server.app import create_app
from praxeon.server.bootstrap import build_runtime_service
from praxeon.server.runtime_service.agent_loop import build_loop_system_prompt
from praxeon.server.schemas.action import ProposeActionRequest
from praxeon.server.services.remote_devices import RemoteScope
from praxeon.server.services.web_push import MobilePushNotifier
from tests.test_full_access_read_approvals import ScriptedLLM


def test_praxis_schedule_cron_interval_once_and_misfire() -> None:
    # Cron diario y laboral
    sched_daily = PraxisSchedule(kind="cron", cron="0 9 * * *", timezone="UTC")
    assert describe_schedule(sched_daily) == "Todos los días a las 09:00"
    ref = datetime(2026, 12, 2, 8, 30, tzinfo=UTC)
    nxt = compute_next_run(sched_daily, now=ref)
    assert nxt == datetime(2026, 12, 2, 9, 0, tzinfo=UTC)

    sched_wd = PraxisSchedule(kind="cron", cron="30 8 * * 1-5", timezone="UTC")
    assert describe_schedule(sched_wd) == "Lun–Vie a las 08:30"
    # Sábado 2026-12-05 -> siguiente es lunes 2026-12-07 08:30 UTC
    sat = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    assert compute_next_run(sched_wd, now=sat) == datetime(2026, 12, 7, 8, 30, tzinfo=UTC)

    # Año bisiesto 29 de febrero resuelve rápido sin bucle infinito
    parsed_leap = parse_cron("0 0 29 2 *")
    assert 29 in parsed_leap.days_of_month

    # Cron imposible o intervalo < 60s rechazados
    with pytest.raises(ValueError, match="nunca coincide"):
        parse_cron("0 0 31 2 *")
    with pytest.raises(ValueError, match="mínimo"):
        compute_next_run(PraxisSchedule(kind="interval", interval_seconds=10))

    # Intervalo y once
    sched_int = PraxisSchedule(kind="interval", interval_seconds=1800, timezone="UTC")
    assert describe_schedule(sched_int) == "Cada 30 min"
    assert compute_next_run(sched_int, now=ref) == ref + timedelta(minutes=30)

    future_iso = (ref + timedelta(hours=2)).isoformat()
    sched_once = PraxisSchedule(kind="once", run_at=future_iso, timezone="UTC")
    assert compute_next_run(sched_once, now=ref) == ref + timedelta(hours=2)
    assert compute_next_run(sched_once, now=ref, already_ran_once=True) is None


def test_praxis_store_persistence_misfire_and_interrupted_recovery(tmp_path: Path) -> None:
    db_path = tmp_path / "praxis.db"
    ws = tmp_path / "ws"
    ws.mkdir()
    now = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)

    store1 = PraxisStore(db_path=str(db_path))
    bot_skip = store1.create_bot(
        name="Bot Skip",
        prompt="Comprueba estado",
        workspace_root=str(ws),
        schedule=PraxisSchedule(kind="interval", interval_seconds=300, timezone="UTC", misfire_policy="skip"),
        now=now,
    )
    bot_run = store1.create_bot(
        name="Bot Misfire Run",
        prompt="Comprueba estado",
        workspace_root=str(ws),
        schedule=PraxisSchedule(kind="interval", interval_seconds=300, timezone="UTC", misfire_policy="run_once"),
        now=now,
    )

    # 1 hora tarde -> skip no corre, run_once sí corre como misfire
    late = now + timedelta(hours=1)
    should_skip, is_mis_skip, next_skip = evaluate_due(bot_skip, now=late)
    assert should_skip is False and is_mis_skip is True and next_skip is not None

    should_run, is_mis_run, next_run = evaluate_due(bot_run, now=late)
    assert should_run is True and is_mis_run is True and next_run is not None

    # Simular caída en mitad de una corrida y recuperación al reiniciar
    run = store1.record_run_start(bot_skip.bot_id, trigger="manual", session_id="s-crash", now=now)
    assert run.status == "running"

    store2 = PraxisStore(db_path=str(db_path))
    recovered = store2.mark_interrupted_runs_on_startup()
    assert recovered == 1
    reloaded = store2.get_bot(bot_skip.bot_id)
    assert reloaded is not None
    assert reloaded.last_run_status == "cancelled"
    runs = store2.list_runs(bot_skip.bot_id)
    assert runs[0].status == "cancelled"


def test_praxis_scheduler_runs_mission_updates_memory_and_prevents_overlap(tmp_path: Path) -> None:
    ws = tmp_path / "ws_sched"
    ws.mkdir()
    (ws / "README.md").write_text("# Demo\n", encoding="utf-8")

    service = build_runtime_service(security_profile="dev", db_dir=str(tmp_path / "db"))
    bot = service.praxis_store.create_bot(
        name="Resumen diario",
        prompt="Revisa el estado del repo y entrega un resumen.",
        workspace_root=str(ws),
        schedule=PraxisSchedule(kind="interval", interval_seconds=300, timezone="UTC"),
        llm_provider="scripted",
        supervisor="mock",
        memory_enabled=True,
        max_steps=4,
    )

    captured_prompts: list[str] = []

    def fake_create_llm(*_args: Any, **_kwargs: Any) -> Any:
        class CaptureLLM(ScriptedLLM):
            def generate(self, messages: list[dict[str, Any]], system_prompt: str | None = None) -> str:
                captured_prompts.append(str(messages[0].get("content", "")))
                return super().generate(messages, system_prompt)

        return CaptureLLM(['Thought: Todo revisado\nAction: finish({"summary": "Todo verde en corrida anterior."})'])

    with patch("praxeon.agent_llm.create_agent_llm", side_effect=fake_create_llm):
        run1 = service.praxis_scheduler.trigger_bot(bot.bot_id, trigger="manual")
        deadline = time.time() + 15
        while time.time() < deadline and service.praxis_scheduler.is_bot_running(bot.bot_id):
            time.sleep(0.1)

        after1 = service.praxis_store.get_bot(bot.bot_id)
        assert after1 is not None
        assert after1.last_run_status == "completed"
        assert after1.last_memory is not None and "Todo verde" in after1.last_memory
        assert after1.last_session_id == run1.session_id

        # Segunda ejecución inyecta la memoria de la primera corrida en el prompt
        service.praxis_scheduler.trigger_bot(bot.bot_id, trigger="manual")
        deadline = time.time() + 15
        while time.time() < deadline and service.praxis_scheduler.is_bot_running(bot.bot_id):
            time.sleep(0.1)

    assert len(captured_prompts) >= 2
    assert "Todo verde en corrida anterior." in captured_prompts[-1]

    # Comprobar exclusión de concurrencia (1 corrida simultánea por bot)
    with service.praxis_scheduler._lock:
        service.praxis_scheduler._active_bots.add(bot.bot_id)
    try:
        with pytest.raises(PraxisBusyError):
            service.praxis_scheduler.trigger_bot(bot.bot_id, trigger="manual")
    finally:
        with service.praxis_scheduler._lock:
            service.praxis_scheduler._active_bots.discard(bot.bot_id)


def test_chat_tools_require_human_confirmation_block_recursion_and_block_full_access(tmp_path: Path) -> None:
    ws = tmp_path / "ws_tools"
    ws.mkdir()
    service = build_runtime_service(security_profile="dev", db_dir=str(tmp_path / "db"))

    # Sesión normal de chat
    sid_chat = service.create_session(
        goal="Crear un bot programado",
        execution_mode="local_restricted",
        metadata={"workspace_root": str(ws)},
    )["session_id"]

    # 1. praxis_list es solo lectura -> ALLOW inmediato
    p_list = service.propose_action(
        sid_chat,
        ProposeActionRequest(tool="praxis_list", operation="list", arguments={}),
    )
    assert p_list.status == "ALLOW"
    assert p_list.capability is not None
    exec_list = service.execute_decision(p_list.decision_id, capability_token=p_list.capability)
    assert exec_list.success is True

    # 2. praxis_create exige confirmación humana obligatoria y NO es elegible para regla recordada
    p_create = service.propose_action(
        sid_chat,
        ProposeActionRequest(
            tool="praxis_create",
            operation="create",
            arguments={
                "name": "Vigía nocturno",
                "prompt": "Ejecuta pytest y resume errores",
                "schedule_kind": "cron",
                "cron": "0 9 * * *",
                "workspace_root": str(ws),
            },
        ),
    )
    assert p_create.status == "REVIEW"
    sig = extract_approval_signature("praxis_create", {"name": "Vigía nocturno"})
    assert sig.eligible is False

    # Tras confirmación humana explícita en 1 clic -> se crea el bot en PraxisStore
    conf = service.confirm_decision(p_create.decision_id, approved=True, reason="aprobado por operador")
    assert conf.status == "ALLOW" and conf.capability is not None
    exec_create = service.execute_decision(p_create.decision_id, capability_token=conf.capability)
    assert exec_create.success is True
    created = service.praxis_store.find_bot_by_name("Vigía nocturno", str(ws))
    assert created is not None
    assert created.created_by == "agent_chat"

    # 3. Un agente en chat NO puede crear bots en modo full_access
    p_fa = service.propose_action(
        sid_chat,
        ProposeActionRequest(
            tool="praxis_create",
            operation="create",
            arguments={
                "name": "Bot peligroso",
                "prompt": "Haz cambios",
                "schedule_kind": "interval",
                "interval_minutes": 10,
                "execution_mode": "full_access",
                "workspace_root": str(ws),
            },
        ),
    )
    conf_fa = service.confirm_decision(p_fa.decision_id, approved=True, reason="test")
    assert conf_fa.capability is not None
    exec_fa = service.execute_decision(p_fa.decision_id, capability_token=conf_fa.capability)
    assert exec_fa.success is False or exec_fa.is_error is True
    assert service.praxis_store.find_bot_by_name("Bot peligroso") is None

    # 4. Anti-recursión: una sesión originada por un Praxis jamás puede crear ni mutar otros bots Praxis
    sid_praxis = service.create_session(
        goal="Corrida interna de Praxis",
        execution_mode="local_restricted",
        metadata={"workspace_root": str(ws), "origin": "praxis", "praxis_bot_id": created.bot_id},
    )["session_id"]
    p_rec = service.propose_action(
        sid_praxis,
        ProposeActionRequest(
            tool="praxis_create",
            operation="create",
            arguments={"name": "Bot hijo", "prompt": "spam", "schedule_kind": "interval", "interval_minutes": 5},
        ),
    )
    assert p_rec.status == "BLOCK"
    assert "PRAXIS_RECURSION_FORBIDDEN" in p_rec.policy.reason_codes

    # Prompt de sesión normal anuncia Praxis; prompt de sesión Praxis los oculta
    normal_prompt = build_loop_system_prompt(service, {"workspace_root": str(ws)}, "hola", None, "", None)
    praxis_prompt = build_loop_system_prompt(service, {"workspace_root": str(ws), "origin": "praxis"}, "hola", None, "", None)
    assert "praxis_create(" in normal_prompt
    assert "praxis_create(" not in praxis_prompt


def test_praxis_strict_preapproved_policy_rejects_unapproved_review_without_waiting(tmp_path: Path) -> None:
    ws = tmp_path / "ws_strict"
    ws.mkdir()
    service = build_runtime_service(security_profile="dev", db_dir=str(tmp_path / "db"))
    bot = service.praxis_store.create_bot(
        name="Bot Estricto",
        prompt="Intenta hacer git push y luego termina",
        workspace_root=str(ws),
        schedule=PraxisSchedule(kind="interval", interval_seconds=300, timezone="UTC"),
        llm_provider="scripted",
        supervisor="mock",
        review_policy="strict_preapproved",
        approval_timeout_seconds=600,
        max_steps=4,
    )

    scripted = ScriptedLLM([
        'Thought: Voy a hacer push\nAction: run_command({"command": "git push origin main"})',
        'Thought: El push fue rechazado por modo estricto, termino\nAction: finish({"summary": "No pude hacer push en modo estricto."})',
    ])
    t0 = time.monotonic()
    with patch("praxeon.agent_llm.create_agent_llm", return_value=scripted):
        run = service.praxis_scheduler.trigger_bot(bot.bot_id, trigger="manual")
        deadline = time.time() + 15
        while time.time() < deadline and service.praxis_scheduler.is_bot_running(bot.bot_id):
            time.sleep(0.1)
    elapsed = time.monotonic() - t0

    # No se quedó esperando 600s de timeout humano: rechazó al instante
    assert elapsed < 10.0
    assert run.session_id is not None
    events = service.event_bus.get_all_events(run.session_id)
    assert any(
        ev.type == EventType.APPROVAL_COMPLETED and ev.payload.get("approved") is False
        for ev in events
    )


def test_praxis_web_push_respects_notify_policy(tmp_path: Path) -> None:
    service = build_runtime_service(security_profile="dev", db_dir=str(tmp_path / "db"))
    remote_svc = service.get_remote_device_service()
    st = remote_svc.start_pairing(scope=RemoteScope.CONTROLAR)
    done = remote_svc.complete_pairing(pair_id=st["pair_id"], pair_secret=st["pair_secret"], device_name="Movil")
    dev_id = done["device"]["device_id"]
    remote_svc._store.upsert_push_subscription(
        subscription_id="psub_test_praxis",
        device_id=dev_id,
        endpoint="https://fcm.googleapis.com/fcm/send/fake-token-1234567890",
        p256dh="B" + "A" * 86,
        auth="A" * 22,
        user_agent="TestMobile/1.0",
        now=datetime.now(UTC).isoformat(),
    )

    sent: list[dict[str, Any]] = []

    class FakeSender:
        def broadcast(self, payload: dict[str, Any], **_kw: Any) -> list[Any]:
            sent.append(payload)
            return []

    notifier = MobilePushNotifier(remote_svc, sender=FakeSender(), async_dispatch=False)  # type: ignore[arg-type]

    # always -> envía en completado y en fallo
    notifier.handle_event(RuntimeEvent(session_id="s1", sequence=1, type=EventType.PRAXIS_RUN_COMPLETED, payload={"bot_id": "px_1", "bot_name": "Auditor", "run_id": "r1", "summary": "OK", "notify_policy": "always"}))
    # on_error -> omite completado, envía en fallo
    notifier.handle_event(RuntimeEvent(session_id="s2", sequence=1, type=EventType.PRAXIS_RUN_COMPLETED, payload={"bot_id": "px_2", "bot_name": "SilenciosoOk", "run_id": "r2", "summary": "OK", "notify_policy": "on_error"}))
    notifier.handle_event(RuntimeEvent(session_id="s3", sequence=1, type=EventType.PRAXIS_RUN_FAILED, payload={"bot_id": "px_2", "bot_name": "SilenciosoOk", "run_id": "r3", "error": "Boom", "notify_policy": "on_error"}))
    # silent -> nunca envía
    notifier.handle_event(RuntimeEvent(session_id="s4", sequence=1, type=EventType.PRAXIS_RUN_FAILED, payload={"bot_id": "px_3", "bot_name": "Mudo", "run_id": "r4", "error": "Boom", "notify_policy": "silent"}))

    assert len(sent) == 2
    assert "Auditor" in sent[0]["title"] and sent[0]["url"].startswith("/?tab=praxis")
    assert "SilenciosoOk" in sent[1]["title"] and "Boom" in sent[1]["body"]


def test_praxis_rest_api_crud_and_remote_permissions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws_known = tmp_path / "ws_known"
    ws_other = tmp_path / "ws_other"
    ws_known.mkdir()
    ws_other.mkdir()

    monkeypatch.setattr(workspace_store, "list_recent", lambda: [{"path": str(ws_known), "name": "ws_known", "exists": True}])

    service = build_runtime_service(security_profile="dev", db_dir=str(tmp_path / "db"))
    app = create_app(profile="dev", service=service)
    client = TestClient(app)

    # 1. Crear bot local
    r_create = client.post(
        "/v1/praxis",
        json={
            "name": "Monitor CI",
            "prompt": "Revisa el estado de git y pytest",
            "workspace_root": str(ws_known),
            "schedule": {"kind": "cron", "cron": "0 9 * * 1-5", "timezone": "UTC", "misfire_policy": "skip"},
            "review_policy": "pause_and_notify",
            "memory_enabled": True,
        },
    )
    assert r_create.status_code == 201
    bot_id = r_create.json()["data"]["bot_id"]
    assert r_create.json()["data"]["schedule_label"] == "Lun–Vie a las 09:00"

    # Full Access sin confirmar -> 400
    r_fa_bad = client.post(
        "/v1/praxis",
        json={
            "name": "Sin confirmar FA",
            "prompt": "hola",
            "workspace_root": str(ws_known),
            "execution_mode": "full_access",
            "full_access_confirmed": False,
            "schedule": {"kind": "interval", "interval_seconds": 300},
        },
    )
    assert r_fa_bad.status_code == 400

    # 2. Listar, editar y pausar/reanudar
    assert len(client.get("/v1/praxis").json()["data"]) == 1
    r_patch = client.patch(f"/v1/praxis/{bot_id}", json={"review_policy": "strict_preapproved"})
    assert r_patch.status_code == 200 and r_patch.json()["data"]["review_policy"] == "strict_preapproved"

    r_pause = client.post(f"/v1/praxis/{bot_id}/toggle", json={"enabled": False})
    assert r_pause.status_code == 200 and r_pause.json()["data"]["enabled"] is False

    # 3. Permisos remotos
    remote_svc = service.get_remote_device_service()

    def _pair(scope: RemoteScope, name: str) -> str:
        st = remote_svc.start_pairing(scope=scope)
        done = remote_svc.complete_pairing(pair_id=st["pair_id"], pair_secret=st["pair_secret"], device_name=name)
        return str(done["tokens"]["access_token"])

    hdr_ver = {"Authorization": f"Bearer {_pair(RemoteScope.VER, 'MovilVer')}"}
    hdr_ctl = {"Authorization": f"Bearer {_pair(RemoteScope.CONTROLAR, 'MovilCtl')}"}

    assert client.get("/v1/praxis", headers=hdr_ver).status_code == 200
    assert client.post(f"/v1/praxis/{bot_id}/toggle", json={"enabled": True}, headers=hdr_ver).status_code == 403
    assert client.delete(f"/v1/praxis/{bot_id}", headers=hdr_ver).status_code == 403

    # `controlar` puede reactivar en workspace conocido, pero NO crear en workspace desconocido ni Full Access
    assert client.post(f"/v1/praxis/{bot_id}/toggle", json={"enabled": True}, headers=hdr_ctl).status_code == 200
    r_unknown_ws = client.post(
        "/v1/praxis",
        json={
            "name": "Escape",
            "prompt": "hola",
            "workspace_root": str(ws_other),
            "schedule": {"kind": "interval", "interval_seconds": 300},
        },
        headers=hdr_ctl,
    )
    assert r_unknown_ws.status_code == 403

    r_del = client.delete(f"/v1/praxis/{bot_id}", headers=hdr_ctl)
    assert r_del.status_code == 200 and r_del.json()["data"]["deleted"] is True
