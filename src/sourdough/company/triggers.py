"""L2 `$0`-idle Trigger CRUD, cron progression, precheck execution, and circuit breaker."""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from cronsim import CronSim, CronSimError

from sourdough.company import validators as v
from sourdough.company.session_ops import (
    await_uninterruptible,
    record_dedup_system_finding_tx,
    remove_path_sync,
)
from sourdough.company.tasks import coerce_task_mode, insert_task_tx
from sourdough.company.validators import (
    policy_from_mapping,
    require_row,
    validate_page_bounds,
    validate_precheck_cmd,
)
from sourdough.domain.clock import format_utc, is_canonical_utc_str, parse_utc
from sourdough.domain.errors import ConflictError, NotFoundError, SourdoughError, ValidationError
from sourdough.platform.db import DatabaseError

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Mapping, Sequence

    from sourdough.company.company import CompanyService
    from sourdough.domain.ports import SandboxProvider
    from sourdough.domain.types import ActorType, CompanyPolicy, TriggerKind
    from sourdough.platform.db import SqlTx

TRIGGER_CIRCUIT_THRESHOLD: Final[int] = 3
_PRECHECK_TIMEOUT_SECONDS: Final[int] = 30


def compute_next_cron_utc(expr: str, after_utc: datetime) -> datetime:
    """Compute the earliest strictly-future UTC timestamp matching 5-field Vixie cron `expr`."""
    clean = expr.strip()
    if not clean or len(clean) > 256 or len(clean.split()) != 5:
        raise ValidationError("invalid_schedule", f"Expected 5-field cron expression: {expr!r}")
    anchor = after_utc.astimezone(UTC).replace(second=0, microsecond=0)
    try:
        return next(CronSim(clean, anchor)).astimezone(UTC)
    except (CronSimError, StopIteration) as exc:
        raise ValidationError(
            "invalid_schedule", f"Cron expression never matches: {expr!r}"
        ) from exc


def _check_trigger_agent_capacity(
    tx: SqlTx,
    agent_id: str,
    policy: CompanyPolicy,
    actor_type: ActorType,
    pre: list[str] | None,
) -> None:
    agent = tx.fetchone("SELECT status FROM agents WHERE agent_id = ?", (agent_id,))
    if agent is None:
        raise NotFoundError("agent_not_found", f"Agent not found: {agent_id}")
    if agent["status"] != "active":
        raise ConflictError("agent_not_active", "Cannot attach trigger to inactive agent.")
    cnt = tx.fetch_int(
        "SELECT COUNT(*) FROM triggers WHERE agent_id = ? AND enabled = 1", (agent_id,)
    )
    if cnt >= policy.max_triggers_per_agent:
        raise ConflictError("trigger_limit_reached", "Agent reached max_triggers_per_agent.")
    if pre is not None and actor_type == "agent" and not policy.allow_agent_precheck_cmds:
        raise ValidationError("precheck_forbidden", "Agents cannot set precheck_cmd.")


def create_trigger(
    company: CompanyService,
    *,
    agent_id: str,
    kind: TriggerKind,
    schedule_expr: str,
    task_template: Mapping[str, object],
    next_fire_at: str,
    precheck_cmd: Sequence[str] | None = None,
    actor_type: ActorType = "founder",
    actor_id: str = "founder",
) -> dict[str, object]:
    """Create one validated `$0`-idle cron/timer trigger enforcing policy caps."""
    if kind not in v.VALID_TRIGGER_KINDS:
        raise ValidationError("invalid_trigger", f"Unsupported trigger kind: {kind!r}")
    clean_expr = schedule_expr.strip()
    if not clean_expr or not is_canonical_utc_str(next_fire_at):
        raise ValidationError("invalid_trigger", "Valid schedule_expr and UTC next_fire_at req.")
    clean_pre = validate_precheck_cmd(precheck_cmd)
    tpl_title = task_template.get("title")
    if not isinstance(tpl_title, str) or not tpl_title.strip():
        raise ValidationError("invalid_trigger", "task_template.title must be non-empty str.")
    scrubbed_tpl = v.scrub_json_value(company.scrubber, dict(task_template))
    now_dt, trigger_id = company.clock.now_utc(), company.ids.new_id("trigger")
    now = format_utc(now_dt)
    with company.db.write_tx() as tx:
        if actor_type == "agent":
            _, policy = company.require_active_company(tx)
        else:
            policy = policy_from_mapping(
                json.loads(str(company.require_company_row(tx)["policy_json"]))
            )
        if kind == "cron":
            v.validate_cron_min_interval(clean_expr, policy.min_trigger_interval_seconds)
        else:
            v.validate_timer_schedule(
                clean_expr, next_fire_at, now_dt, policy.min_trigger_interval_seconds
            )
        _check_trigger_agent_capacity(tx, agent_id, policy, actor_type, clean_pre)
        pre_json = json.dumps(clean_pre) if clean_pre is not None else None
        tpl_json = json.dumps(scrubbed_tpl, sort_keys=True)
        t_params = (
            trigger_id,
            agent_id,
            kind,
            clean_expr,
            pre_json,
            tpl_json,
            next_fire_at,
            now,
            now,
        )
        tx.execute(
            "INSERT INTO triggers (trigger_id, agent_id, kind, schedule_expr, "
            "precheck_cmd_json, task_template_json, enabled, next_fire_at, last_fired_at, "
            "consecutive_failures, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 1, ?, NULL, 0, ?, ?)",
            t_params,
        )
        company.record_audit(
            tx,
            actor_type=actor_type,
            actor_id=actor_id,
            event_type="trigger.created",
            resource_type="trigger",
            resource_id=trigger_id,
            detail={"agent_id": agent_id, "kind": kind, "schedule_expr": clean_expr},
        )
        created = tx.fetchone("SELECT * FROM triggers WHERE trigger_id = ?", (trigger_id,))
    return require_row(created, "trigger")


def list_triggers(
    company: CompanyService, *, limit: int = 100, offset: int = 0
) -> dict[str, object]:
    """List triggers ordered chronologically with bounded pagination."""
    lim, off = validate_page_bounds(limit, offset)
    with company.db.read_tx() as tx:
        rows, trunc = tx.fetch_bounded(
            "SELECT * FROM triggers ORDER BY created_at ASC, trigger_id ASC LIMIT ? OFFSET ?",
            (lim + 1, off),
            limit=lim,
        )
    return {"triggers": rows, "truncated": trunc, "limit": lim, "offset": off}


def patch_trigger(
    company: CompanyService,
    *,
    trigger_id: str,
    enabled: bool | None,
    reset_failures: bool,
) -> dict[str, object]:
    """Enable/disable a trigger or reset its circuit-breaker counter with audit logging."""
    if enabled is None and not reset_failures:
        raise ValidationError("invalid_patch", "Provide 'enabled' or 'reset_failures'.")
    now_dt = company.clock.now_utc()
    now = format_utc(now_dt)
    with company.db.write_tx() as tx:
        comp = company.require_company_row(tx)
        policy = policy_from_mapping(json.loads(str(comp["policy_json"])))
        row = tx.fetchone("SELECT * FROM triggers WHERE trigger_id = ?", (trigger_id,))
        if row is None:
            raise NotFoundError("trigger_not_found", f"Trigger not found: {trigger_id}")
        was_en = int(str(row["enabled"])) == 1
        new_en = (1 if enabled else 0) if enabled is not None else int(str(row["enabled"]))
        raw_next = row["next_fire_at"]
        next_fire: str | None = str(raw_next) if raw_next is not None else None
        if not was_en and new_en == 1:
            next_fire = _validate_trigger_reenable_tx(
                tx,
                row=row,
                next_fire=next_fire,
                now_dt=now_dt,
                max_triggers=policy.max_triggers_per_agent,
            )
        new_fails = 0 if reset_failures else int(str(row["consecutive_failures"]))
        updated = tx.returning_one(
            "UPDATE triggers SET enabled = ?, consecutive_failures = ?, next_fire_at = ?, "
            "updated_at = ? WHERE trigger_id = ? RETURNING *",
            (new_en, new_fails, next_fire, now, trigger_id),
        )
        company.record_audit(
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type="trigger.updated",
            resource_type="trigger",
            resource_id=trigger_id,
            detail={"enabled": bool(new_en), "consecutive_failures": new_fails},
        )
    return require_row(updated, "trigger")


def _validate_trigger_reenable_tx(
    tx: SqlTx,
    *,
    row: dict[str, object],
    next_fire: str | None,
    now_dt: datetime,
    max_triggers: int,
) -> str | None:
    ag = tx.fetchone("SELECT status FROM agents WHERE agent_id = ?", (str(row["agent_id"]),))
    if ag is None or str(ag["status"]) != "active":
        raise ConflictError("agent_not_active", "Cannot enable trigger for inactive agent.")
    cnt = tx.fetch_int(
        "SELECT COUNT(*) FROM triggers WHERE agent_id = ? AND enabled = 1",
        (str(row["agent_id"]),),
    )
    if cnt >= max_triggers:
        raise ConflictError("trigger_limit_reached", "Agent trigger limit reached.")
    if str(row["kind"]) == "timer":
        if next_fire is None or parse_utc(next_fire) <= now_dt:
            raise ConflictError("trigger_expired", "Cannot re-enable expired timer.")
        return next_fire
    if next_fire is None or parse_utc(next_fire) <= now_dt:
        return format_utc(compute_next_cron_utc(str(row["schedule_expr"]), now_dt))
    return next_fire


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
                except (
                    SourdoughError,
                    DatabaseError,
                    ValueError,
                    OSError,
                    json.JSONDecodeError,
                ) as exc:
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
    ) -> str | None:
        tid = str(trig["trigger_id"])
        aid = str(trig["agent_id"])
        comp = tx.fetchone("SELECT status FROM company WHERE singleton_slot = 1")
        ag = tx.fetchone("SELECT status FROM agents WHERE agent_id = ?", (aid,))
        if comp is None or comp["status"] != "active" or ag is None or ag["status"] != "active":
            return None
        cur_row = tx.fetchone(
            "SELECT enabled, next_fire_at FROM triggers WHERE trigger_id = ?", (tid,)
        )
        if (
            cur_row is None
            or int(str(cur_row["enabled"])) != 1
            or str(cur_row["next_fire_at"]) > now
        ):
            return None
        if precheck_status in {"overlap_skip", "error"}:
            tx.execute(
                "UPDATE triggers SET next_fire_at = ?, enabled = ?, updated_at = ? "
                "WHERE trigger_id = ?",
                (next_fire, new_enabled, now, tid),
            )
            if precheck_status == "error":
                record_trigger_failure_tx(
                    self._company,
                    tx,
                    trigger_id=tid,
                    reason="Precheck command timed out or errored.",
                    now=now,
                )
            return None
        open_cnt = tx.fetch_int(
            "SELECT COUNT(*) FROM tasks WHERE trigger_id = ? "
            "AND status IN ('queued','running','waiting_children','blocked_proposal')",
            (tid,),
        )
        if precheck_status == "skip" or open_cnt > 0:
            tx.execute(
                "UPDATE triggers SET next_fire_at = ?, enabled = ?, consecutive_failures = 0, "
                "updated_at = ? WHERE trigger_id = ?",
                (next_fire, new_enabled, now, tid),
            )
            return None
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
        raw_title = str(tpl.get("title", f"Trigger {tid}")).strip()
        if not raw_title:
            raise ValidationError("invalid_trigger", "Trigger task title cannot be blank.")
        task_id = self._company.ids.new_id("task")
        tx.execute(
            "UPDATE triggers SET next_fire_at = ?, last_fired_at = ?, enabled = ?, "
            "consecutive_failures = 0, updated_at = ? WHERE trigger_id = ?",
            (next_fire, now, new_enabled, now, tid),
        )
        insert_task_tx(
            tx,
            task_id=task_id,
            agent_id=aid,
            trigger_id=tid,
            mode=mode,
            priority=prio,
            depth=0,
            title=raw_title,
            instructions=str(tpl.get("instructions", "")),
            base_sha=None if mode == "blind_research" else main_sha,
            now=now,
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
        return task_id

    async def _evaluate_one(self, trig: dict[str, object], *, now_dt: datetime, now: str) -> bool:
        tid, kind = str(trig["trigger_id"]), str(trig["kind"])
        next_fire = (
            format_utc(compute_next_cron_utc(str(trig["schedule_expr"]), now_dt))
            if kind == "cron"
            else str(trig["next_fire_at"])
        )
        new_enabled = 1 if kind == "cron" else 0
        with self._company.db.read_tx() as tx:
            comp = tx.fetchone("SELECT status FROM company WHERE singleton_slot = 1")
            if comp is None or comp["status"] != "active":
                return False
            has_open = (
                tx.fetch_int(
                    "SELECT COUNT(*) FROM tasks WHERE trigger_id = ? "
                    "AND status IN ('queued','running','waiting_children','blocked_proposal')",
                    (tid,),
                )
                > 0
            )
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
            tpl = json.loads(str(trig["task_template_json"]))
            if not isinstance(tpl, dict):
                raise ValidationError(
                    "invalid_trigger", "task_template_json must be a JSON object."
                )
            if tpl.get("mode", "standard") != "blind_research":
                main_sha = await asyncio.to_thread(self._company.git_ws.main_sha)
        with self._company.db.write_tx() as tx:
            fired_task_id = self._enqueue_from_trigger_tx(
                tx,
                trig=trig,
                next_fire=next_fire,
                new_enabled=new_enabled,
                precheck_status=precheck_status,
                main_sha=main_sha,
                now=now,
            )
        if fired_task_id is not None:
            self._company.emit_event("task.created", {"task_id": fired_task_id, "trigger_id": tid})
            return True
        return False


__all__ = (
    "TRIGGER_CIRCUIT_THRESHOLD",
    "TriggerEvaluator",
    "compute_next_cron_utc",
    "create_trigger",
    "list_triggers",
    "patch_trigger",
    "record_trigger_failure_tx",
)
