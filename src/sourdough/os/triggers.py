"""L2 `$0`-idle Trigger evaluation, cron progression, budget helpers, and child-task wakeups."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Final

from sourdough.kernel.clock import format_utc
from sourdough.kernel.errors import InvariantError, SourdoughError, ValidationError
from sourdough.os.session_ops import (
    await_uninterruptible,
    record_dedup_system_finding_tx,
    remove_path_sync,
)
from sourdough.os.validators import (
    cron_matches_date,
    parse_cron_field,
    validate_precheck_cmd,
)

if TYPE_CHECKING:
    import pathlib

    from sourdough.boundary.db import SqlTx
    from sourdough.kernel.ports import SandboxProvider
    from sourdough.kernel.types import HarnessKind, TaskMode
    from sourdough.os.company import CompanyService

TRIGGER_CIRCUIT_THRESHOLD: Final[int] = 3
_PRECHECK_TIMEOUT_SECONDS: Final[int] = 30
_MAX_CRON_SEARCH_DAYS: Final[int] = 10_600


def has_required_finding_tx(
    tx: SqlTx, *, task_id: str, agent_id: str, mode: TaskMode, target_sha: str | None
) -> dict[str, object] | None:
    """Return qualifying non-dismissed agent finding for `review` / `blind_research` completion."""
    if mode == "review" and not target_sha:
        return None
    cursor: tuple[str, str] | None = None
    while True:
        if cursor is None:
            rows, trunc = tx.fetch_bounded(
                "SELECT finding_id, created_at, title, evidence_json FROM findings "
                "WHERE task_id = ? AND agent_id = ? AND status != 'dismissed' "
                "ORDER BY created_at DESC, finding_id DESC",
                (task_id, agent_id),
                limit=100,
            )
        else:
            rows, trunc = tx.fetch_bounded(
                "SELECT finding_id, created_at, title, evidence_json FROM findings "
                "WHERE task_id = ? AND agent_id = ? AND status != 'dismissed' "
                "AND (created_at < ? OR (created_at = ? AND finding_id < ?)) "
                "ORDER BY created_at DESC, finding_id DESC",
                (task_id, agent_id, cursor[0], cursor[0], cursor[1]),
                limit=100,
            )
        if mode != "review":
            return rows[0] if rows else None
        for row in rows:
            cursor = (str(row["created_at"]), str(row["finding_id"]))
            with contextlib.suppress(json.JSONDecodeError, TypeError):
                ev = json.loads(str(row["evidence_json"]))
                if (
                    isinstance(ev, dict)
                    and ev.get("reviewed_sha") == target_sha
                    and ev.get("outcome") in {"approved", "changes_requested"}
                ):
                    return {
                        "finding_id": row["finding_id"],
                        "outcome": ev["outcome"],
                        "reviewed_sha": ev["reviewed_sha"],
                    }
        if not rows or not trunc:
            return None


def wake_ready_parents(company: CompanyService, now: str) -> int:
    """Keyset-paginated wakeup of all `waiting_children` parents with zero open children."""
    with company.db.read_tx() as rtx:
        if rtx.fetchone("SELECT 1 FROM tasks WHERE status = 'waiting_children' LIMIT 1") is None:
            return 0
    woken, cursor = 0, ""
    while True:
        with company.db.write_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                "SELECT task_id FROM tasks WHERE status = 'waiting_children' "
                "AND task_id > ? AND NOT EXISTS ("
                "  SELECT 1 FROM tasks c WHERE c.parent_task_id = tasks.task_id "
                "  AND c.status IN ('queued','running','waiting_children','blocked_proposal')"
                ") ORDER BY task_id ASC",
                (cursor,),
                limit=200,
            )
            for row in rows:
                tid = str(row["task_id"])
                cursor = tid
                cur = tx.execute(
                    "UPDATE tasks SET status = 'queued', updated_at = ? "
                    "WHERE task_id = ? AND status = 'waiting_children'",
                    (now, tid),
                )
                woken += cur.rowcount
        if not rows or not trunc:
            return woken


def recover_orphaned_running_tasks(company: CompanyService, now: str) -> int:
    """Requeue any task stranded in `running` without an active running session row."""
    requeued, cursor = 0, ""
    while True:
        with company.db.write_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                "SELECT task_id FROM tasks WHERE status = 'running' AND task_id > ? "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM sessions s WHERE s.task_id = tasks.task_id "
                "  AND s.status = 'running'"
                ") ORDER BY task_id ASC",
                (cursor,),
                limit=500,
            )
            for row in rows:
                tid = str(row["task_id"])
                cursor = tid
                nxt = "waiting_children" if count_open_children_tx(tx, tid) > 0 else "queued"
                cur = tx.execute(
                    "UPDATE tasks SET status = ?, updated_at = ? "
                    "WHERE task_id = ? AND status = 'running'",
                    (nxt, now, tid),
                )
                requeued += cur.rowcount
        if not rows or not trunc:
            return requeued


def compute_next_cron_utc(expr: str, after_utc: datetime) -> datetime:
    """Compute the earliest strictly-future UTC timestamp matching 5-field Vixie cron `expr`."""
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValidationError("invalid_schedule", f"Expected 5-field cron expression: {expr!r}")
    minutes = parse_cron_field(parts[0], 0, 59)
    hours = parse_cron_field(parts[1], 0, 23)
    doms = frozenset(parse_cron_field(parts[2], 1, 31))
    months = frozenset(parse_cron_field(parts[3], 1, 12))
    dows = frozenset(parse_cron_field(parts[4], 0, 7, wrap_sunday=True))
    dom_restricted, dow_restricted = parts[2] != "*", parts[4] != "*"
    cursor = after_utc.astimezone(UTC).replace(second=0, microsecond=0) + timedelta(minutes=1)
    start_date = cursor.date()
    start_slot = cursor.hour * 60 + cursor.minute
    day_slots = tuple(h * 60 + m for h in hours for m in minutes)
    for offset in range(_MAX_CRON_SEARCH_DAYS):
        cand_date = date.fromordinal(start_date.toordinal() + offset)
        if not cron_matches_date(
            cand_date,
            doms=doms,
            months=months,
            dows=dows,
            dom_restricted=dom_restricted,
            dow_restricted=dow_restricted,
        ):
            continue
        min_slot = start_slot if offset == 0 else 0
        for slot in day_slots:
            if slot >= min_slot:
                return datetime(
                    cand_date.year,
                    cand_date.month,
                    cand_date.day,
                    slot // 60,
                    slot % 60,
                    tzinfo=UTC,
                )
    raise ValidationError("invalid_schedule", f"Cron expression never matches: {expr!r}")


def coerce_task_mode(raw: object) -> TaskMode:
    """Strictly narrow persisted task mode into `TaskMode` (fail closed on corruption)."""
    if raw == "standard":
        return "standard"
    if raw == "review":
        return "review"
    if raw == "blind_research":
        return "blind_research"
    raise InvariantError("invalid_persisted_mode", f"Unexpected task mode: {raw!r}")


def coerce_harness_kind(raw: object) -> HarnessKind:
    """Strictly narrow persisted agent harness into `HarnessKind` (fail closed on corruption)."""
    if raw == "codex":
        return "codex"
    if raw == "claude":
        return "claude"
    if raw == "gemini":
        return "gemini"
    if raw == "scripted":
        return "scripted"
    raise InvariantError("invalid_persisted_harness", f"Unexpected agent harness: {raw!r}")


def count_open_children_tx(tx: SqlTx, task_id: str) -> int:
    """Count non-terminal child tasks belonging to `task_id`."""
    row = tx.fetchone(
        "SELECT COUNT(*) AS c FROM tasks WHERE parent_task_id = ? "
        "AND status IN ('queued','running','waiting_children','blocked_proposal')",
        (task_id,),
    )
    return int(str(row["c"])) if row is not None else 0


def record_trigger_failure_tx(
    company: CompanyService, tx: SqlTx, *, trigger_id: str, reason: str, now: str
) -> None:
    """Increment trigger consecutive failures and trip the circuit breaker at threshold."""
    row = tx.fetchone(
        "SELECT consecutive_failures FROM triggers WHERE trigger_id = ?", (trigger_id,)
    )
    if row is None:
        return
    fails = int(str(row["consecutive_failures"])) + 1
    disable = 1 if fails >= TRIGGER_CIRCUIT_THRESHOLD else 0
    tx.execute(
        "UPDATE triggers SET consecutive_failures = ?, enabled = CASE WHEN ? = 1 THEN 0 "
        "ELSE enabled END, updated_at = ? WHERE trigger_id = ?",
        (fails, disable, now, trigger_id),
    )
    if disable:
        safe_reason = company.scrubber.scrub_text(reason)
        record_dedup_system_finding_tx(
            company,
            tx,
            dedup_key=f"trigger_circuit:{trigger_id}",
            severity="warning",
            title=f"Trigger {trigger_id} circuit breaker tripped",
            summary=f"Disabled after {fails} consecutive failures: {safe_reason}",
            now=now,
        )


class TriggerEvaluator:
    """`$0`-idle cron/timer trigger evaluator with overlap skip and air-gapped pre-checks."""

    def __init__(self, *, company: CompanyService, sandbox: SandboxProvider) -> None:
        """Bind `CompanyService` and air-gapped `SandboxProvider`."""
        self._company = company
        self._sandbox = sandbox
        self._lock = threading.RLock()
        self._active_prechecks: set[asyncio.Task[str]] = set()

    async def cancel_all_prechecks(self) -> None:
        """Cancel and await all running air-gapped precheck subprocesses (`0ms` Pause)."""
        with self._lock:
            tasks = list(self._active_prechecks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_precheck_inner(self, trigger_id: str, precheck_cmd: list[str]) -> str:
        snap_id = f"precheck-{trigger_id}-{self._company.ids.new_id('session')[-8:]}"
        snap_dir: pathlib.Path | None = None
        try:
            head_sha = await asyncio.to_thread(self._company.git_ws.main_sha)
            clone_task = asyncio.create_task(
                asyncio.to_thread(
                    self._company.git_ws.prepare_worker_clone,
                    snap_id,
                    mode="review",
                    ref_sha=head_sha,
                )
            )
            cancelled = False
            while not clone_task.done():
                try:
                    await asyncio.shield(clone_task)
                except asyncio.CancelledError:
                    cancelled = True
            try:
                snap_dir = clone_task.result()
            except SourdoughError, OSError:
                if cancelled:
                    raise asyncio.CancelledError from None
                return "error"
            if cancelled:
                raise asyncio.CancelledError
            res = await self._sandbox.run_airgapped_command(
                work_dir=snap_dir,
                command=precheck_cmd,
                timeout_seconds=_PRECHECK_TIMEOUT_SECONDS,
            )
        except SourdoughError, OSError:
            return "error"
        else:
            if res.timed_out:
                return "error"
            return "ok" if res.exit_code == 0 else "skip"
        finally:
            if snap_dir is not None:
                rm_task = asyncio.create_task(asyncio.to_thread(remove_path_sync, snap_dir))
                await await_uninterruptible(rm_task)

    async def _run_precheck(self, trigger_id: str, precheck_cmd: list[str]) -> str:
        task = asyncio.create_task(self._run_precheck_inner(trigger_id, precheck_cmd))
        with self._lock:
            self._active_prechecks.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            cur = asyncio.current_task()
            if cur is None or cur.cancelling() == 0:
                return "cancelled"
            raise
        finally:
            with self._lock:
                self._active_prechecks.discard(task)

    async def tick(self) -> int:
        """Evaluate all due triggers across keyset pages for active agents when company active."""
        now_dt = self._company.clock.now_utc()
        now = format_utc(now_dt)
        fired = 0
        cursor_fire = ""
        cursor_id = ""
        while True:
            with self._company.db.read_tx() as tx:
                comp = tx.fetchone("SELECT status FROM company WHERE singleton_slot = 1")
                if comp is None or comp["status"] != "active":
                    return fired
                due, trunc = tx.fetch_bounded(
                    "SELECT t.* FROM triggers t JOIN agents a ON a.agent_id = t.agent_id "
                    "WHERE t.enabled = 1 AND a.status = 'active' AND t.next_fire_at <= ? "
                    "AND (t.next_fire_at > ? OR (t.next_fire_at = ? AND t.trigger_id > ?)) "
                    "ORDER BY t.next_fire_at ASC, t.trigger_id ASC",
                    (now, cursor_fire, cursor_fire, cursor_id),
                    limit=50,
                )
            if not due:
                return fired
            for trig in due:
                with self._company.db.read_tx() as tx:
                    comp_now = tx.fetchone("SELECT status FROM company WHERE singleton_slot = 1")
                    if comp_now is None or comp_now["status"] != "active":
                        return fired
                cursor_fire = str(trig["next_fire_at"])
                cursor_id = str(trig["trigger_id"])
                try:
                    if await self._evaluate_one(trig, now_dt=now_dt, now=now):
                        fired += 1
                except (SourdoughError, ValueError, OSError, json.JSONDecodeError) as exc:
                    self._record_corrupt_trigger_failure(cursor_id, str(exc), now)
            if not trunc:
                return fired

    def _record_corrupt_trigger_failure(self, trigger_id: str, detail: str, now: str) -> None:
        safe = self._company.scrubber.scrub_text(detail)[:200]
        with self._company.db.write_tx() as tx:
            record_trigger_failure_tx(
                self._company,
                tx,
                trigger_id=trigger_id,
                reason=f"Invalid trigger configuration: {safe}",
                now=now,
            )

    def _enqueue_from_trigger_tx(
        self,
        tx: SqlTx,
        *,
        trig: dict[str, object],
        next_fire: str,
        new_enabled: int,
        precheck_status: str,
        main_sha: str | None,
        now: str,
    ) -> bool:
        tid = str(trig["trigger_id"])
        aid = str(trig["agent_id"])
        comp = tx.fetchone("SELECT status FROM company WHERE singleton_slot = 1")
        ag = tx.fetchone("SELECT status FROM agents WHERE agent_id = ?", (aid,))
        if comp is None or comp["status"] != "active" or ag is None or ag["status"] != "active":
            return False
        cur_row = tx.fetchone(
            "SELECT enabled, next_fire_at FROM triggers WHERE trigger_id = ?", (tid,)
        )
        if (
            cur_row is None
            or int(str(cur_row["enabled"])) != 1
            or str(cur_row["next_fire_at"]) > now
        ):
            return False
        if precheck_status == "overlap_skip":
            tx.execute(
                "UPDATE triggers SET next_fire_at = ?, enabled = ?, updated_at = ? "
                "WHERE trigger_id = ?",
                (next_fire, new_enabled, now, tid),
            )
            return False
        if precheck_status == "error":
            tx.execute(
                "UPDATE triggers SET next_fire_at = ?, enabled = ?, updated_at = ? "
                "WHERE trigger_id = ?",
                (next_fire, new_enabled, now, tid),
            )
            record_trigger_failure_tx(
                self._company,
                tx,
                trigger_id=tid,
                reason="Precheck command timed out or errored.",
                now=now,
            )
            return False
        open_row = tx.fetchone(
            "SELECT COUNT(*) AS c FROM tasks WHERE trigger_id = ? "
            "AND status IN ('queued','running','waiting_children','blocked_proposal')",
            (tid,),
        )
        if precheck_status == "skip" or (open_row is not None and int(str(open_row["c"])) > 0):
            tx.execute(
                "UPDATE triggers SET next_fire_at = ?, enabled = ?, consecutive_failures = 0, "
                "updated_at = ? WHERE trigger_id = ?",
                (next_fire, new_enabled, now, tid),
            )
            return False
        tpl = json.loads(str(trig["task_template_json"]))
        if not isinstance(tpl, dict):
            raise ValidationError("invalid_trigger", "task_template_json must be a JSON object.")
        raw_mode = tpl.get("mode", "standard")
        if raw_mode == "review":
            raise ValidationError("invalid_trigger", "Triggers cannot enqueue review mode tasks.")
        mode = coerce_task_mode(raw_mode)
        prio_raw = tpl.get("priority", 3)
        prio = (
            prio_raw
            if (
                isinstance(prio_raw, int)
                and not isinstance(prio_raw, bool)
                and prio_raw in {1, 2, 3}
            )
            else 3
        )
        task_id = self._company.ids.new_id("task")
        tx.execute(
            "UPDATE triggers SET next_fire_at = ?, last_fired_at = ?, enabled = ?, "
            "consecutive_failures = 0, updated_at = ? WHERE trigger_id = ?",
            (next_fire, now, new_enabled, now, tid),
        )
        tx.execute(
            "INSERT INTO tasks (task_id, agent_id, trigger_id, mode, priority, depth, "
            "title, instructions, base_sha, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, 'queued', ?, ?)",
            (
                task_id,
                aid,
                tid,
                mode,
                prio,
                str(tpl.get("title", f"Trigger {tid}")),
                str(tpl.get("instructions", "")),
                main_sha,
                now,
                now,
            ),
        )
        self._company.record_audit(
            tx,
            actor_type="system",
            actor_id="scheduler",
            event_type="trigger.fired",
            resource_type="trigger",
            resource_id=tid,
            detail={"task_id": task_id},
        )
        return True

    async def _evaluate_one(self, trig: dict[str, object], *, now_dt: datetime, now: str) -> bool:
        tid, kind = str(trig["trigger_id"]), str(trig["kind"])
        next_fire = (
            format_utc(compute_next_cron_utc(str(trig["schedule_expr"]), now_dt))
            if kind == "cron"
            else str(trig["next_fire_at"])
        )
        new_enabled = 1 if kind == "cron" else 0
        # Skip precheck completely if an open task already exists for this trigger.
        with self._company.db.read_tx() as tx:
            comp = tx.fetchone("SELECT status FROM company WHERE singleton_slot = 1")
            if comp is None or comp["status"] != "active":
                return False
            open_row = tx.fetchone(
                "SELECT COUNT(*) AS c FROM tasks WHERE trigger_id = ? "
                "AND status IN ('queued','running','waiting_children','blocked_proposal')",
                (tid,),
            )
            has_open = open_row is not None and int(str(open_row["c"])) > 0
        precheck_status = "overlap_skip" if has_open else "ok"
        if not has_open:
            precheck_raw = trig.get("precheck_cmd_json")
            if isinstance(precheck_raw, str) and precheck_raw:
                cmd = validate_precheck_cmd(json.loads(precheck_raw))
                if cmd:
                    precheck_status = await self._run_precheck(tid, cmd)
                    if precheck_status == "cancelled":
                        return False
        main_sha: str | None = None
        if precheck_status == "ok":
            main_sha = await asyncio.to_thread(self._company.git_ws.main_sha)
        with self._company.db.write_tx() as tx:
            return self._enqueue_from_trigger_tx(
                tx,
                trig=trig,
                next_fire=next_fire,
                new_enabled=new_enabled,
                precheck_status=precheck_status,
                main_sha=main_sha,
                now=now,
            )


__all__ = (
    "TRIGGER_CIRCUIT_THRESHOLD",
    "TriggerEvaluator",
    "coerce_harness_kind",
    "coerce_task_mode",
    "compute_next_cron_utc",
    "count_open_children_tx",
    "has_required_finding_tx",
    "record_trigger_failure_tx",
    "recover_orphaned_running_tasks",
    "wake_ready_parents",
)
