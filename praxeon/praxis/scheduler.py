"""Planificador y lanzador en segundo plano de bots Praxis (praxeon/praxis/scheduler.py)."""

from __future__ import annotations

from datetime import UTC, datetime
import logging
import threading
import time
from typing import Any

from praxeon.domain.events import EventType, RuntimeEvent
from praxeon.praxis.models import PraxisBot, PraxisRun, RunStatus, TriggerKind
from praxeon.praxis.schedule import evaluate_due
from praxeon.praxis.store import PraxisStore

logger = logging.getLogger("praxeon.praxis.scheduler")


class PraxisBusyError(RuntimeError):
    """El bot Praxis ya tiene una ejecución activa (límite de 1 corrida simultánea por bot)."""


class PraxisScheduler:
    """Supervisa periódicamente los bots Praxis activos y lanza sus misiones bajo el runtime de PRAXEON."""

    def __init__(
        self,
        store: PraxisStore,
        *,
        runtime: Any | None = None,
        interval_seconds: float = 5.0,
    ) -> None:
        self.store = store
        self._runtime = runtime
        self.interval_seconds = max(0.05, float(interval_seconds))
        self._lock = threading.RLock()
        self._active_bots: set[str] = set()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def bind_runtime(self, runtime: Any) -> None:
        """Vincula el `RuntimeApplicationService` tras construir la raíz de composición."""
        with self._lock:
            self._runtime = runtime

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def is_bot_running(self, bot_id: str) -> bool:
        with self._lock:
            return bot_id in self._active_bots

    def active_bot_ids(self) -> set[str]:
        with self._lock:
            return set(self._active_bots)

    def start(self) -> None:
        with self._lock:
            if self.is_running():
                return
            self.store.mark_interrupted_runs_on_startup()
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="praxeon-praxis-scheduler",
                daemon=True,
            )
            self._thread.start()
            logger.info("PraxisScheduler iniciado (intervalo=%.1fs).", self.interval_seconds)

    def stop(self, timeout: float = 2.0) -> None:
        with self._lock:
            self._stop_event.set()
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        with self._lock:
            self._thread = None
        logger.info("PraxisScheduler detenido.")

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception:  # noqa: BLE001 - un fallo puntual jamás debe matar el scheduler
                logger.warning("Error en ciclo de evaluación de PraxisScheduler", exc_info=True)
            self._stop_event.wait(self.interval_seconds)

    def poll_once(self, now: datetime | None = None) -> dict[str, Any]:
        """Evalúa todos los bots activos y dispara los vencidos (o salta misfires según política)."""
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        report: dict[str, Any] = {
            "checked": 0,
            "triggered": [],
            "skipped_misfire": [],
            "skipped_busy": [],
            "errors": [],
        }

        bots = self.store.list_bots(enabled=True)
        for bot in bots:
            report["checked"] += 1
            should_run, is_misfire, next_after = evaluate_due(bot, now=ref_now)
            if not should_run and not is_misfire:
                continue

            next_iso = next_after.isoformat() if next_after is not None else None
            disable_once = bot.schedule.kind == "once"

            if not should_run and is_misfire:
                self.store.advance_next_run(bot.bot_id, next_run_at=next_iso, disable_after_once=disable_once, now=ref_now)
                report["skipped_misfire"].append(bot.bot_id)
                continue

            if self.is_bot_running(bot.bot_id):
                # No solapar: avanzar la agenda para el siguiente ciclo normal
                self.store.advance_next_run(bot.bot_id, next_run_at=next_iso, disable_after_once=False, now=ref_now)
                report["skipped_busy"].append(bot.bot_id)
                continue

            # Actualizar agenda ANTES de lanzar para evitar dobles disparos
            self.store.advance_next_run(bot.bot_id, next_run_at=next_iso, disable_after_once=disable_once, now=ref_now)
            trigger_kind: TriggerKind = "misfire" if is_misfire else "schedule"
            try:
                run = self.trigger_bot(bot.bot_id, trigger=trigger_kind, now=ref_now)
                report["triggered"].append({"bot_id": bot.bot_id, "run_id": run.run_id, "session_id": run.session_id})
            except Exception as exc:  # noqa: BLE001 - registrar y seguir con el resto de bots
                logger.warning("Error disparando Praxis %s (%s): %s", bot.bot_id, bot.name, exc)
                report["errors"].append({"bot_id": bot.bot_id, "error": str(exc)})

        return report

    def _emit_praxis_event(
        self,
        event_type: EventType,
        *,
        session_id: str,
        payload: dict[str, Any],
    ) -> None:
        runtime = self._runtime
        bus = getattr(runtime, "event_bus", None) if runtime is not None else None
        if bus is None:
            return
        try:
            seq = 1
            store = getattr(bus, "store", None)
            if store is not None and hasattr(store, "get_next_sequence"):
                seq = int(store.get_next_sequence(session_id))
            bus.publish(
                RuntimeEvent(
                    session_id=session_id,
                    sequence=seq,
                    type=event_type,
                    payload=payload,
                )
            )
        except Exception:  # noqa: BLE001 - telemetría best-effort
            logger.debug("No se pudo publicar evento Praxis %s", event_type, exc_info=True)

    @staticmethod
    def _build_memory_context(bot: PraxisBot) -> str | None:
        if not bot.memory_enabled or not bot.last_memory:
            return None
        when = bot.last_run_at or "ejecución anterior"
        return (
            f"[Memoria de la última ejecución del bot Praxis «{bot.name}» ({when}) — úsala para evitar trabajo duplicado]:\n"
            f"{bot.last_memory}"
        )

    def trigger_bot(
        self,
        bot_id: str,
        *,
        trigger: TriggerKind = "manual",
        now: datetime | None = None,
    ) -> PraxisRun:
        """Lanza una ejecución gobernada del bot Praxis y vigila su finalización en segundo plano."""
        runtime = self._runtime
        if runtime is None:
            raise RuntimeError("PraxisScheduler no tiene un runtime vinculado.")

        bot = self.store.get_bot(bot_id)
        if bot is None:
            raise ValueError(f"Bot Praxis '{bot_id}' no encontrado.")

        with self._lock:
            if bot.bot_id in self._active_bots:
                raise PraxisBusyError(f"El bot Praxis «{bot.name}» ya está ejecutándose.")
            self._active_bots.add(bot.bot_id)

        run = self.store.record_run_start(bot.bot_id, trigger=trigger, now=now)
        try:
            memory_ctx = self._build_memory_context(bot)
            mission_meta: dict[str, Any] = {
                "origin": "praxis",
                "praxis_bot_id": bot.bot_id,
                "praxis_bot_name": bot.name,
                "praxis_run_id": run.run_id,
                "praxis_trigger": trigger,
                "review_policy": bot.review_policy,
                "approval_timeout_seconds": bot.approval_timeout_seconds,
                "full_access_authorized_by_operator": (bot.execution_mode == "full_access"),
            }
            mission_info = runtime.start_mission(
                goal=bot.prompt,
                agent_name=f"Praxis:{bot.name}",
                execution_mode=bot.execution_mode,
                workspace_root=bot.workspace_root,
                llm_provider=bot.llm_provider,
                llm_model=bot.llm_model,
                reasoning_level=bot.reasoning_level,
                supervisor=bot.supervisor,
                max_steps=bot.max_steps,
                workflow_id=bot.workflow_id,
                prompt_context=memory_ctx,
                metadata=mission_meta,
            )
            sid = str(mission_info.get("session_id") or "")
            if sid:
                self.store.attach_run_session(run.run_id, bot.bot_id, sid)
                run.session_id = sid
                # Inyectar `review_policy` y `approval_timeout_seconds` también en el dict vivo de la misión
                with runtime._lock:
                    live_mission = runtime._running_missions.get(sid)
                    if isinstance(live_mission, dict):
                        live_mission["review_policy"] = bot.review_policy
                        live_mission["approval_timeout_seconds"] = bot.approval_timeout_seconds
                        live_mission["origin"] = "praxis"
                        live_mission["praxis_bot_id"] = bot.bot_id

                self._emit_praxis_event(
                    EventType.PRAXIS_RUN_STARTED,
                    session_id=sid,
                    payload={
                        "bot_id": bot.bot_id,
                        "bot_name": bot.name,
                        "run_id": run.run_id,
                        "trigger": trigger,
                        "review_policy": bot.review_policy,
                        "notify_policy": bot.notify_policy,
                    },
                )

            watcher = threading.Thread(
                target=self._watch_run,
                args=(bot, run, sid),
                name=f"praxeon-praxis-watch-{run.run_id}",
                daemon=True,
            )
            watcher.start()
            return run
        except Exception as exc:
            self.store.record_run_finish(run.run_id, status="failed", error=str(exc), update_memory=False)
            with self._lock:
                self._active_bots.discard(bot.bot_id)
            raise

    def _watch_run(self, bot: PraxisBot, run: PraxisRun, session_id: str) -> None:
        runtime = self._runtime
        try:
            thread: threading.Thread | None = None
            if runtime is not None and session_id:
                with runtime._lock:
                    thread = runtime._mission_threads.get(session_id)
            if thread is not None:
                thread.join()

            status: RunStatus = "completed"
            summary: str | None = None
            error: str | None = None
            steps_count = 0
            cost_usd: float | None = None

            if runtime is not None and session_id:
                # Extraer resultado real de la sesión y su resumen de coste/pasos
                try:
                    detail = runtime.get_session_detail(session_id)
                    sess_status = str(detail.get("status") or "").lower()
                    summary = detail.get("final_answer") or detail.get("summary")
                    steps_count = int(detail.get("step_count") or len(detail.get("steps") or []))
                    if "error" in sess_status or "fail" in sess_status:
                        status = "failed"
                        error = summary or f"Sesión finalizada en estado {detail.get('status')}"
                    elif "stop" in sess_status or "cancel" in sess_status:
                        status = "cancelled"
                except Exception:  # noqa: BLE001 - fallback al state_store / eventos
                    logger.debug("No se pudo leer detalle de sesión %s tras finalizar Praxis", session_id, exc_info=True)

                # Leer eventos de cierre si no hubo resumen en get_session_detail
                if not summary and getattr(runtime, "event_bus", None) is not None and getattr(runtime.event_bus, "store", None) is not None:
                    try:
                        events = runtime.event_bus.store.get_events(session_id)
                        for ev in reversed(events):
                            ev_type = ev.type.value if hasattr(ev.type, "value") else str(ev.type)
                            if ev_type == EventType.SESSION_COMPLETED.value:
                                p = ev.payload or {}
                                summary = str(p.get("final_answer") or p.get("summary") or "").strip() or None
                                if p.get("error"):
                                    status = "failed"
                                    error = str(p.get("error"))
                                break
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("Fallback de eventos de cierre Praxis falló: %s", exc)

                # Coste acumulado si ContextManager lo registró
                cm = getattr(runtime, "context_manager", None)
                if cm is not None and hasattr(cm, "get_reasoning_summary"):
                    try:
                        rs = cm.get_reasoning_summary(session_id)
                        if isinstance(rs, dict) and rs.get("total_cost_usd") is not None:
                            cost_usd = float(rs["total_cost_usd"])
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("No se pudo leer coste acumulado de sesión %s: %s", session_id, exc)

            self.store.record_run_finish(
                run.run_id,
                status=status,
                summary=summary,
                error=error,
                steps_count=steps_count,
                cost_usd=cost_usd,
                update_memory=True,
            )

            ev_type = EventType.PRAXIS_RUN_COMPLETED if status == "completed" else EventType.PRAXIS_RUN_FAILED
            self._emit_praxis_event(
                ev_type,
                session_id=session_id or f"praxis-{bot.bot_id}",
                payload={
                    "bot_id": bot.bot_id,
                    "bot_name": bot.name,
                    "run_id": run.run_id,
                    "session_id": session_id,
                    "status": status,
                    "summary": (summary or "")[:400],
                    "error": (error or "")[:300],
                    "steps_count": steps_count,
                    "cost_usd": cost_usd,
                    "notify_policy": bot.notify_policy,
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Fallo vigilando corrida Praxis %s: %s", run.run_id, exc, exc_info=True)
            self.store.record_run_finish(run.run_id, status="failed", error=str(exc), update_memory=False)
        finally:
            with self._lock:
                self._active_bots.discard(bot.bot_id)
                # Dar una pequeña pausa no bloqueante si el bot era muy rápido
            time.sleep(0)
