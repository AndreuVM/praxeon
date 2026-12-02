"""Almacén SQLite persistente de bots Praxis y su historial de ejecuciones (praxeon/praxis/store.py)."""

from __future__ import annotations

from datetime import UTC, datetime
import os
import secrets
import sqlite3
from typing import Any

from praxeon.praxis.models import (
    DEFAULT_APPROVAL_TIMEOUT_SECONDS,
    MAX_APPROVAL_TIMEOUT_SECONDS,
    MAX_BOTS_PER_SERVER,
    MAX_SUMMARY_CHARS,
    MIN_APPROVAL_TIMEOUT_SECONDS,
    MisfirePolicy,
    NotifyPolicy,
    PraxisBot,
    PraxisRun,
    PraxisSchedule,
    ReviewPolicy,
    RunStatus,
    TriggerKind,
)
from praxeon.praxis.schedule import compute_next_run, validate_schedule
from praxeon.sqlite_base import SqliteStore


def _norm_ws(path: str | None) -> str:
    raw = (path or "").strip()
    if not raw:
        return ""
    return os.path.normcase(os.path.realpath(raw))


def _clamp_timeout(value: int | None) -> int:
    if value is None:
        return DEFAULT_APPROVAL_TIMEOUT_SECONDS
    return max(MIN_APPROVAL_TIMEOUT_SECONDS, min(MAX_APPROVAL_TIMEOUT_SECONDS, int(value)))


def _trim_summary(text: str | None) -> str | None:
    if text is None:
        return None
    clean = str(text).strip()
    if not clean:
        return None
    return clean[:MAX_SUMMARY_CHARS]


class PraxisStore(SqliteStore):
    """Persistencia thread-safe de bots Praxis (`praxis_bots`) e historial de corridas (`praxis_runs`)."""

    DEFAULT_DB_NAME = "praxis.db"
    ROW_FACTORY = sqlite3.Row

    MIGRATIONS = (
        (
            """
            CREATE TABLE IF NOT EXISTS praxis_bots (
                bot_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                prompt TEXT NOT NULL,
                workspace_root TEXT NOT NULL,
                schedule_kind TEXT NOT NULL,
                schedule_cron TEXT,
                schedule_interval_seconds INTEGER,
                schedule_run_at TEXT,
                schedule_timezone TEXT NOT NULL DEFAULT 'local',
                misfire_policy TEXT NOT NULL DEFAULT 'skip',
                enabled INTEGER NOT NULL DEFAULT 1,
                llm_provider TEXT NOT NULL DEFAULT 'agy',
                llm_model TEXT,
                reasoning_level TEXT,
                supervisor TEXT NOT NULL DEFAULT 'laya',
                execution_mode TEXT NOT NULL DEFAULT 'local_restricted',
                max_steps INTEGER NOT NULL DEFAULT 20,
                review_policy TEXT NOT NULL DEFAULT 'pause_and_notify',
                approval_timeout_seconds INTEGER NOT NULL DEFAULT 1800,
                memory_enabled INTEGER NOT NULL DEFAULT 1,
                last_memory TEXT,
                notify_policy TEXT NOT NULL DEFAULT 'always',
                workflow_id TEXT,
                created_by TEXT NOT NULL DEFAULT 'human_operator',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                next_run_at TEXT,
                last_run_at TEXT,
                last_run_status TEXT,
                last_run_summary TEXT,
                last_session_id TEXT,
                run_count INTEGER NOT NULL DEFAULT 0
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_praxis_bots_due ON praxis_bots (enabled, next_run_at)",
            """
            CREATE TABLE IF NOT EXISTS praxis_runs (
                run_id TEXT PRIMARY KEY,
                bot_id TEXT NOT NULL,
                session_id TEXT,
                trigger_kind TEXT NOT NULL DEFAULT 'schedule',
                status TEXT NOT NULL DEFAULT 'running',
                started_at TEXT NOT NULL,
                finished_at TEXT,
                summary TEXT,
                error TEXT,
                steps_count INTEGER NOT NULL DEFAULT 0,
                cost_usd REAL,
                FOREIGN KEY (bot_id) REFERENCES praxis_bots(bot_id) ON DELETE CASCADE
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_praxis_runs_bot ON praxis_runs (bot_id, started_at DESC)",
        ),
    )

    @staticmethod
    def _row_to_bot(row: Any) -> PraxisBot:
        misfire_raw = str(row["misfire_policy"] or "skip")
        misfire: MisfirePolicy = "run_once" if misfire_raw == "run_once" else "skip"
        review_raw = str(row["review_policy"] or "pause_and_notify")
        review: ReviewPolicy = "strict_preapproved" if review_raw == "strict_preapproved" else "pause_and_notify"
        notify_raw = str(row["notify_policy"] or "always")
        notify: NotifyPolicy = (
            "on_error" if notify_raw == "on_error" else ("silent" if notify_raw == "silent" else "always")
        )
        schedule = PraxisSchedule(
            kind=row["schedule_kind"],
            cron=row["schedule_cron"],
            interval_seconds=row["schedule_interval_seconds"],
            run_at=row["schedule_run_at"],
            timezone=str(row["schedule_timezone"] or "local"),
            misfire_policy=misfire,
        )
        return PraxisBot(
            bot_id=str(row["bot_id"]),
            name=str(row["name"]),
            description=str(row["description"] or ""),
            prompt=str(row["prompt"]),
            workspace_root=str(row["workspace_root"]),
            schedule=schedule,
            enabled=bool(row["enabled"]),
            llm_provider=str(row["llm_provider"] or "agy"),
            llm_model=row["llm_model"],
            reasoning_level=row["reasoning_level"],
            supervisor=str(row["supervisor"] or "laya"),
            execution_mode=str(row["execution_mode"] or "local_restricted"),
            max_steps=int(row["max_steps"] or 20),
            review_policy=review,
            approval_timeout_seconds=int(row["approval_timeout_seconds"] or DEFAULT_APPROVAL_TIMEOUT_SECONDS),
            memory_enabled=bool(row["memory_enabled"]),
            last_memory=row["last_memory"],
            notify_policy=notify,
            workflow_id=row["workflow_id"],
            created_by=str(row["created_by"] or "human_operator"),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            next_run_at=row["next_run_at"],
            last_run_at=row["last_run_at"],
            last_run_status=row["last_run_status"],
            last_run_summary=row["last_run_summary"],
            last_session_id=row["last_session_id"],
            run_count=int(row["run_count"] or 0),
        )

    @staticmethod
    def _row_to_run(row: Any) -> PraxisRun:
        return PraxisRun(
            run_id=str(row["run_id"]),
            bot_id=str(row["bot_id"]),
            session_id=row["session_id"],
            trigger=row["trigger_kind"],
            status=row["status"],
            started_at=str(row["started_at"]),
            finished_at=row["finished_at"],
            summary=row["summary"],
            error=row["error"],
            steps_count=int(row["steps_count"] or 0),
            cost_usd=(float(row["cost_usd"]) if row["cost_usd"] is not None else None),
        )

    def create_bot(
        self,
        *,
        name: str,
        prompt: str,
        workspace_root: str,
        schedule: PraxisSchedule,
        description: str = "",
        enabled: bool = True,
        llm_provider: str = "agy",
        llm_model: str | None = None,
        reasoning_level: str | None = None,
        supervisor: str = "laya",
        execution_mode: str = "local_restricted",
        max_steps: int = 20,
        review_policy: ReviewPolicy = "pause_and_notify",
        approval_timeout_seconds: int = DEFAULT_APPROVAL_TIMEOUT_SECONDS,
        memory_enabled: bool = True,
        notify_policy: NotifyPolicy = "always",
        workflow_id: str | None = None,
        created_by: str = "human_operator",
        now: datetime | None = None,
    ) -> PraxisBot:
        clean_name = (name or "").strip()
        clean_prompt = (prompt or "").strip()
        clean_ws = (workspace_root or "").strip()
        if not clean_name:
            raise ValueError("El nombre del bot Praxis es obligatorio.")
        if not clean_prompt:
            raise ValueError("El prompt / tarea del bot Praxis es obligatorio.")
        if not clean_ws:
            raise ValueError("El workspace del bot Praxis es obligatorio.")
        validate_schedule(schedule)

        if review_policy not in ("pause_and_notify", "strict_preapproved"):
            raise ValueError(f"Política REVIEW inválida: {review_policy!r}")
        if notify_policy not in ("always", "on_error", "silent"):
            raise ValueError(f"Política de notificación inválida: {notify_policy!r}")
        mode = (execution_mode or "local_restricted").strip().lower()
        if mode not in ("local_restricted", "container", "full_access"):
            raise ValueError(f"Modo de ejecución inválido: {execution_mode!r}")

        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        now_iso = ref_now.isoformat()
        next_dt = compute_next_run(schedule, now=ref_now) if enabled else None
        next_iso = next_dt.isoformat() if next_dt is not None else None
        bot_id = f"px_{secrets.token_hex(5)}"
        timeout_clamped = _clamp_timeout(approval_timeout_seconds)
        steps_clamped = max(1, min(100, int(max_steps or 20)))

        with self._lock:
            conn = self._get_connection()
            try:
                count = int(conn.execute("SELECT COUNT(*) FROM praxis_bots").fetchone()[0])
                if count >= MAX_BOTS_PER_SERVER:
                    raise ValueError(f"Se alcanzó el límite máximo de {MAX_BOTS_PER_SERVER} bots Praxis.")
                with conn:
                    conn.execute(
                        """
                        INSERT INTO praxis_bots (
                            bot_id, name, description, prompt, workspace_root,
                            schedule_kind, schedule_cron, schedule_interval_seconds, schedule_run_at,
                            schedule_timezone, misfire_policy, enabled,
                            llm_provider, llm_model, reasoning_level, supervisor, execution_mode,
                            max_steps, review_policy, approval_timeout_seconds,
                            memory_enabled, last_memory, notify_policy, workflow_id,
                            created_by, created_at, updated_at, next_run_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            bot_id, clean_name, (description or "").strip(), clean_prompt, clean_ws,
                            schedule.kind, schedule.cron, schedule.interval_seconds, schedule.run_at,
                            schedule.timezone, schedule.misfire_policy, 1 if enabled else 0,
                            (llm_provider or "agy").strip().lower(),
                            (llm_model or "").strip() or None,
                            (reasoning_level or "").strip().lower() or None,
                            (supervisor or "laya").strip().lower(),
                            mode,
                            steps_clamped, review_policy, timeout_clamped,
                            1 if memory_enabled else 0, notify_policy, (workflow_id or "").strip() or None,
                            (created_by or "human_operator").strip(), now_iso, now_iso, next_iso,
                        ),
                    )
                row = conn.execute("SELECT * FROM praxis_bots WHERE bot_id = ?", (bot_id,)).fetchone()
                return self._row_to_bot(row)
            finally:
                self._close_conn(conn)

    def get_bot(self, bot_id: str) -> PraxisBot | None:
        clean = (bot_id or "").strip()
        if not clean:
            return None
        with self._lock:
            conn = self._get_connection()
            try:
                row = conn.execute("SELECT * FROM praxis_bots WHERE bot_id = ?", (clean,)).fetchone()
                return self._row_to_bot(row) if row is not None else None
            finally:
                self._close_conn(conn)

    def find_bot_by_name(self, name: str, workspace_root: str | None = None) -> PraxisBot | None:
        target = (name or "").strip().lower()
        if not target:
            return None
        ws_norm = _norm_ws(workspace_root)
        for bot in self.list_bots():
            if bot.name.strip().lower() == target:
                if not ws_norm or _norm_ws(bot.workspace_root) == ws_norm:
                    return bot
        return None

    def list_bots(
        self,
        *,
        workspace_root: str | None = None,
        enabled: bool | None = None,
    ) -> list[PraxisBot]:
        ws_norm = _norm_ws(workspace_root)
        with self._lock:
            conn = self._get_connection()
            try:
                if enabled is None:
                    rows = conn.execute("SELECT * FROM praxis_bots ORDER BY created_at DESC").fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM praxis_bots WHERE enabled = ? ORDER BY created_at DESC",
                        (1 if enabled else 0,),
                    ).fetchall()
                bots = [self._row_to_bot(r) for r in rows]
            finally:
                self._close_conn(conn)
        if ws_norm:
            bots = [b for b in bots if _norm_ws(b.workspace_root) == ws_norm]
        return bots

    def update_bot(
        self,
        bot_id: str,
        patch: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> PraxisBot | None:
        existing = self.get_bot(bot_id)
        if existing is None:
            return None

        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        now_iso = ref_now.isoformat()

        name = str(patch["name"]).strip() if "name" in patch and patch["name"] is not None else existing.name
        description = str(patch["description"]).strip() if "description" in patch and patch["description"] is not None else existing.description
        prompt = str(patch["prompt"]).strip() if "prompt" in patch and patch["prompt"] is not None else existing.prompt
        workspace_root = str(patch["workspace_root"]).strip() if "workspace_root" in patch and patch["workspace_root"] is not None else existing.workspace_root
        if not name or not prompt or not workspace_root:
            raise ValueError("`name`, `prompt` y `workspace_root` no pueden quedar vacíos.")

        schedule = existing.schedule
        schedule_changed = False
        if "schedule" in patch and patch["schedule"] is not None:
            raw_sched = patch["schedule"]
            schedule = raw_sched if isinstance(raw_sched, PraxisSchedule) else PraxisSchedule.from_dict(raw_sched)
            validate_schedule(schedule)
            schedule_changed = True

        enabled = bool(patch["enabled"]) if "enabled" in patch and patch["enabled"] is not None else existing.enabled
        llm_provider = (
            str(patch["llm_provider"]).strip().lower()
            if "llm_provider" in patch and patch["llm_provider"] is not None
            else existing.llm_provider
        )
        llm_model = (
            (str(patch["llm_model"]).strip() or None)
            if "llm_model" in patch
            else existing.llm_model
        )
        reasoning_level = (
            (str(patch["reasoning_level"]).strip().lower() or None)
            if "reasoning_level" in patch
            else existing.reasoning_level
        )
        supervisor = (
            str(patch["supervisor"]).strip().lower()
            if "supervisor" in patch and patch["supervisor"] is not None
            else existing.supervisor
        )
        execution_mode = (
            str(patch["execution_mode"]).strip().lower()
            if "execution_mode" in patch and patch["execution_mode"] is not None
            else existing.execution_mode
        )
        if execution_mode not in ("local_restricted", "container", "full_access"):
            raise ValueError(f"Modo de ejecución inválido: {execution_mode!r}")

        max_steps = max(1, min(100, int(patch["max_steps"]))) if "max_steps" in patch and patch["max_steps"] is not None else existing.max_steps
        review_raw = str(patch["review_policy"]).strip().lower() if "review_policy" in patch and patch["review_policy"] is not None else existing.review_policy
        if review_raw not in ("pause_and_notify", "strict_preapproved"):
            raise ValueError(f"Política REVIEW inválida: {review_raw!r}")
        review_policy: ReviewPolicy = review_raw  # type: ignore[assignment]

        approval_timeout = (
            _clamp_timeout(int(patch["approval_timeout_seconds"]))
            if "approval_timeout_seconds" in patch and patch["approval_timeout_seconds"] is not None
            else existing.approval_timeout_seconds
        )
        memory_enabled = bool(patch["memory_enabled"]) if "memory_enabled" in patch and patch["memory_enabled"] is not None else existing.memory_enabled
        last_memory = None if patch.get("clear_memory") else existing.last_memory

        notify_raw = str(patch["notify_policy"]).strip().lower() if "notify_policy" in patch and patch["notify_policy"] is not None else existing.notify_policy
        if notify_raw not in ("always", "on_error", "silent"):
            raise ValueError(f"Política de notificación inválida: {notify_raw!r}")
        notify_policy: NotifyPolicy = notify_raw  # type: ignore[assignment]
        workflow_id = (str(patch["workflow_id"]).strip() or None) if "workflow_id" in patch else existing.workflow_id

        # Recalcular next_run_at si cambió la programación o se reactivó el bot
        if not enabled:
            next_run_at = None
        elif schedule_changed or not existing.enabled or existing.next_run_at is None:
            nxt = compute_next_run(schedule, now=ref_now)
            next_run_at = nxt.isoformat() if nxt is not None else None
        else:
            next_run_at = existing.next_run_at

        with self._lock:
            conn = self._get_connection()
            try:
                with conn:
                    conn.execute(
                        """
                        UPDATE praxis_bots SET
                            name = ?, description = ?, prompt = ?, workspace_root = ?,
                            schedule_kind = ?, schedule_cron = ?, schedule_interval_seconds = ?,
                            schedule_run_at = ?, schedule_timezone = ?, misfire_policy = ?,
                            enabled = ?, llm_provider = ?, llm_model = ?, reasoning_level = ?,
                            supervisor = ?, execution_mode = ?, max_steps = ?,
                            review_policy = ?, approval_timeout_seconds = ?,
                            memory_enabled = ?, last_memory = ?, notify_policy = ?,
                            workflow_id = ?, updated_at = ?, next_run_at = ?
                        WHERE bot_id = ?
                        """,
                        (
                            name, description, prompt, workspace_root,
                            schedule.kind, schedule.cron, schedule.interval_seconds,
                            schedule.run_at, schedule.timezone, schedule.misfire_policy,
                            1 if enabled else 0, llm_provider, llm_model, reasoning_level,
                            supervisor, execution_mode, max_steps,
                            review_policy, approval_timeout,
                            1 if memory_enabled else 0, last_memory, notify_policy,
                            workflow_id, now_iso, next_run_at,
                            existing.bot_id,
                        ),
                    )
                row = conn.execute("SELECT * FROM praxis_bots WHERE bot_id = ?", (existing.bot_id,)).fetchone()
                return self._row_to_bot(row) if row is not None else None
            finally:
                self._close_conn(conn)

    def advance_next_run(
        self,
        bot_id: str,
        *,
        next_run_at: str | None,
        disable_after_once: bool = False,
        now: datetime | None = None,
    ) -> None:
        now_iso = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self._lock:
            conn = self._get_connection()
            try:
                with conn:
                    if disable_after_once:
                        conn.execute(
                            "UPDATE praxis_bots SET next_run_at = NULL, enabled = 0, updated_at = ? WHERE bot_id = ?",
                            (now_iso, bot_id),
                        )
                    else:
                        conn.execute(
                            "UPDATE praxis_bots SET next_run_at = ?, updated_at = ? WHERE bot_id = ?",
                            (next_run_at, now_iso, bot_id),
                        )
            finally:
                self._close_conn(conn)

    def delete_bot(self, bot_id: str) -> bool:
        clean = (bot_id or "").strip()
        if not clean:
            return False
        with self._lock:
            conn = self._get_connection()
            try:
                with conn:
                    conn.execute("DELETE FROM praxis_runs WHERE bot_id = ?", (clean,))
                    cur = conn.execute("DELETE FROM praxis_bots WHERE bot_id = ?", (clean,))
                    return cur.rowcount > 0
            finally:
                self._close_conn(conn)

    def record_run_start(
        self,
        bot_id: str,
        *,
        trigger: TriggerKind = "schedule",
        session_id: str | None = None,
        now: datetime | None = None,
    ) -> PraxisRun:
        now_iso = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        run_id = f"pxr_{secrets.token_hex(5)}"
        with self._lock:
            conn = self._get_connection()
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO praxis_runs (
                            run_id, bot_id, session_id, trigger_kind, status, started_at, steps_count
                        ) VALUES (?, ?, ?, ?, 'running', ?, 0)
                        """,
                        (run_id, bot_id, session_id, trigger, now_iso),
                    )
                    conn.execute(
                        """
                        UPDATE praxis_bots
                        SET last_run_at = ?, last_run_status = 'running', last_session_id = ?,
                            run_count = run_count + 1, updated_at = ?
                        WHERE bot_id = ?
                        """,
                        (now_iso, session_id, now_iso, bot_id),
                    )
                row = conn.execute("SELECT * FROM praxis_runs WHERE run_id = ?", (run_id,)).fetchone()
                return self._row_to_run(row)
            finally:
                self._close_conn(conn)

    def attach_run_session(self, run_id: str, bot_id: str, session_id: str) -> None:
        with self._lock:
            conn = self._get_connection()
            try:
                with conn:
                    conn.execute("UPDATE praxis_runs SET session_id = ? WHERE run_id = ?", (session_id, run_id))
                    conn.execute("UPDATE praxis_bots SET last_session_id = ? WHERE bot_id = ?", (session_id, bot_id))
            finally:
                self._close_conn(conn)

    def record_run_finish(
        self,
        run_id: str,
        *,
        status: RunStatus,
        summary: str | None = None,
        error: str | None = None,
        steps_count: int = 0,
        cost_usd: float | None = None,
        update_memory: bool = True,
        now: datetime | None = None,
    ) -> PraxisRun | None:
        now_iso = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        clean_summary = _trim_summary(summary)
        clean_error = _trim_summary(error)
        with self._lock:
            conn = self._get_connection()
            try:
                existing = conn.execute("SELECT * FROM praxis_runs WHERE run_id = ?", (run_id,)).fetchone()
                if existing is None:
                    return None
                bot_id = str(existing["bot_id"])
                bot_row = conn.execute("SELECT memory_enabled, last_memory FROM praxis_bots WHERE bot_id = ?", (bot_id,)).fetchone()
                next_memory = bot_row["last_memory"] if bot_row is not None else None
                if update_memory and bot_row is not None and bool(bot_row["memory_enabled"]) and status == "completed" and clean_summary:
                    next_memory = clean_summary

                with conn:
                    conn.execute(
                        """
                        UPDATE praxis_runs
                        SET status = ?, finished_at = ?, summary = ?, error = ?, steps_count = ?, cost_usd = ?
                        WHERE run_id = ?
                        """,
                        (status, now_iso, clean_summary, clean_error, max(0, int(steps_count)), cost_usd, run_id),
                    )
                    conn.execute(
                        """
                        UPDATE praxis_bots
                        SET last_run_status = ?, last_run_summary = ?, last_memory = ?, updated_at = ?
                        WHERE bot_id = ?
                        """,
                        (status, clean_summary or clean_error, next_memory, now_iso, bot_id),
                    )
                row = conn.execute("SELECT * FROM praxis_runs WHERE run_id = ?", (run_id,)).fetchone()
                return self._row_to_run(row) if row is not None else None
            finally:
                self._close_conn(conn)

    def list_runs(self, bot_id: str, *, limit: int = 30) -> list[PraxisRun]:
        cap = max(1, min(200, int(limit)))
        with self._lock:
            conn = self._get_connection()
            try:
                rows = conn.execute(
                    "SELECT * FROM praxis_runs WHERE bot_id = ? ORDER BY started_at DESC LIMIT ?",
                    (bot_id, cap),
                ).fetchall()
                return [self._row_to_run(r) for r in rows]
            finally:
                self._close_conn(conn)

    def list_recent_runs(self, *, limit: int = 30) -> list[PraxisRun]:
        cap = max(1, min(200, int(limit)))
        with self._lock:
            conn = self._get_connection()
            try:
                rows = conn.execute(
                    "SELECT * FROM praxis_runs ORDER BY started_at DESC LIMIT ?",
                    (cap,),
                ).fetchall()
                return [self._row_to_run(r) for r in rows]
            finally:
                self._close_conn(conn)

    def mark_interrupted_runs_on_startup(self) -> int:
        """Cierra limpiamente corridas que quedaron en estado 'running' si el servidor se reinició bruscamente."""
        now_iso = datetime.now(UTC).isoformat()
        with self._lock:
            conn = self._get_connection()
            try:
                with conn:
                    cur = conn.execute(
                        """
                        UPDATE praxis_runs
                        SET status = 'cancelled', finished_at = ?, error = 'Interrumpido por reinicio del servidor.'
                        WHERE status = 'running'
                        """,
                        (now_iso,),
                    )
                    conn.execute(
                        """
                        UPDATE praxis_bots
                        SET last_run_status = 'cancelled', updated_at = ?
                        WHERE last_run_status = 'running'
                        """,
                        (now_iso,),
                    )
                    return max(0, int(cur.rowcount or 0))
            finally:
                self._close_conn(conn)
