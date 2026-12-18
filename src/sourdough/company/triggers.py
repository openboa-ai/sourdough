"""`$0`-idle `Trigger` engine (`cron` via `cronsim`, `timer`, `signal`, air-gapped prechecks)."""

from __future__ import annotations

import datetime as dt
import json
import logging
import pathlib
import shutil
import tempfile
from typing import TYPE_CHECKING, Final

from cronsim import CronSim, CronSimError

from sourdough.company.runtime import (
    CompanyRuntime,
    assert_company_active,
    get_company_required,
    row_to_trigger,
    write_audit,
)
from sourdough.company.work import create_work, record_finding
from sourdough.company.workspaces import get_workspace_by_slug
from sourdough.domain.clock import format_utc
from sourdough.domain.errors import (
    ConflictError,
    ForbiddenError,
    InvariantError,
    NotFoundError,
    ValidationError,
)
from sourdough.domain.ids import new_id
from sourdough.domain.policy import validate_capability_overrides
from sourdough.domain.types import MIN_TRIGGER_INTERVAL_SECONDS
from sourdough.platform.git_cli import clone_standalone, resolve_ref_sha

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sourdough.domain.types import ActorType, TriggerKind, TriggerRecord, WorkPriority

TRIGGER_CIRCUIT_BREAKER_THRESHOLD: Final[int] = 3


def compute_next_fire_at(
    *,
    kind: TriggerKind,
    schedule_expr: str | None,
    base_time: dt.datetime,
    min_interval_seconds: int,
) -> str | None:
    """Calculate next UTC firing timestamp for `cron` or `timer` triggers."""
    if kind == "signal":
        return None
    if not schedule_expr or not schedule_expr.strip():
        raise ValidationError(
            "missing_schedule_expr", f"Trigger kind={kind!r} needs schedule_expr."
        )
    expr = schedule_expr.strip()
    if kind == "timer":
        try:
            seconds = int(expr)
        except ValueError as exc:
            raise ValidationError(
                "invalid_timer_seconds", "Timer schedule_expr must be integer seconds."
            ) from exc
        if seconds < min_interval_seconds:
            raise ValidationError(
                "trigger_interval_too_short",
                f"Timer interval {seconds}s below policy minimum {min_interval_seconds}s.",
            )
        return format_utc(base_time + dt.timedelta(seconds=seconds))
    try:
        it = CronSim(expr, base_time)
        first = next(it)
        second = next(it)
    except (CronSimError, StopIteration) as exc:
        raise ValidationError(
            "invalid_cron_expr", f"Invalid cron expression {expr!r}: {exc}"
        ) from exc
    if (second - first).total_seconds() < min_interval_seconds:
        raise ValidationError(
            "trigger_interval_too_short",
            f"Cron interval shorter than policy minimum {min_interval_seconds}s.",
        )
    return format_utc(first)


def _validate_work_template(raw: Mapping[str, object] | None) -> dict[str, object]:
    """Validate trigger `work_template` fields at creation so firing cannot crash the scheduler."""
    tpl = dict(raw or {})
    if "priority" in tpl:
        prio = tpl["priority"]
        if not isinstance(prio, int) or isinstance(prio, bool) or prio not in (1, 2, 3):
            raise ValidationError(
                "invalid_work_template",
                "work_template.priority must be integer 1, 2, or 3.",
            )
    for key in ("title", "instructions", "workspace_slug", "partition_key", "claim_key"):
        if key in tpl:
            val = tpl[key]
            if not isinstance(val, str) or not val.strip():
                raise ValidationError(
                    "invalid_work_template",
                    f"work_template.{key} must be a non-empty string.",
                )
    if "capabilities" in tpl and tpl["capabilities"] is not None:
        raw_caps = tpl["capabilities"]
        if not isinstance(raw_caps, dict):
            raise ValidationError(
                "invalid_work_template",
                "work_template.capabilities must be an object.",
            )
        tpl["capabilities"] = validate_capability_overrides(raw_caps)
    return tpl


def create_trigger(
    rt: CompanyRuntime,
    *,
    kind: TriggerKind,
    agent_id: str | None = None,
    schedule_expr: str | None = None,
    connector_slug: str | None = None,
    signal_filter: Mapping[str, object] | None = None,
    precheck_cmd: Sequence[str] | None = None,
    work_template: Mapping[str, object] | None = None,
    actor_type: ActorType = "founder",
    actor_id: str = "founder",
) -> TriggerRecord:
    """Register a `$0`-idle trigger enforcing per-agent caps and precheck policy."""
    validated_tpl = _validate_work_template(work_template)
    now = rt.now_iso()
    tid = new_id("trigger")
    with rt.db.write_tx() as tx:
        get_company_required(rt, tx=tx)
        if precheck_cmd and actor_type == "agent":
            raise ForbiddenError(
                "agent_precheck_forbidden",
                "Agents cannot register host precheck commands.",
            )
        connector_id: str | None = None
        if kind == "signal":
            if not connector_slug:
                raise ValidationError(
                    "missing_connector_slug", "Signal trigger requires connector_slug."
                )
            c_row = tx.fetchone(
                "SELECT connector_id FROM connectors WHERE slug = ?", (connector_slug,)
            )
            if c_row is None:
                raise NotFoundError(
                    "connector_not_found", f"Connector {connector_slug!r} not found."
                )
            connector_id = str(c_row["connector_id"])
        next_fire = compute_next_fire_at(
            kind=kind,
            schedule_expr=schedule_expr,
            base_time=rt.clock.now(),
            min_interval_seconds=MIN_TRIGGER_INTERVAL_SECONDS,
        )
        tx.execute(
            """
            INSERT INTO triggers (
              trigger_id, agent_id, kind, schedule_expr, connector_id, signal_filter_json,
              precheck_cmd_json, work_template_json, enabled, next_fire_at,
              consecutive_failures, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 0, ?, ?)
            """,
            (
                tid,
                agent_id,
                kind,
                schedule_expr,
                connector_id,
                json.dumps(dict(signal_filter)) if signal_filter is not None else None,
                json.dumps(list(precheck_cmd)) if precheck_cmd else None,
                json.dumps(validated_tpl),
                next_fire,
                now,
                now,
            ),
        )
        write_audit(
            rt,
            tx,
            actor_type=actor_type,
            actor_id=actor_id,
            event_type="trigger.created",
            resource_type="trigger",
            resource_id=tid,
            detail={"kind": kind, "next_fire_at": next_fire},
        )
        row = tx.fetchone("SELECT * FROM triggers WHERE trigger_id = ?", (tid,))
    if row is None:
        raise InvariantError("trigger_missing", "Inserted trigger missing.")
    return row_to_trigger(dict(row))


def update_trigger(
    rt: CompanyRuntime,
    trigger_id: str,
    *,
    enabled: bool | None = None,
) -> TriggerRecord:
    """Enable/disable a trigger (re-enabling resets `consecutive_failures`)."""
    now = rt.now_iso()
    with rt.db.write_tx() as tx:
        row = tx.fetchone("SELECT * FROM triggers WHERE trigger_id = ?", (trigger_id,))
        if row is None:
            raise NotFoundError("trigger_not_found", f"Trigger {trigger_id!r} not found.")
        trg = row_to_trigger(dict(row))
        new_en = trg.enabled if enabled is None else enabled
        fails = 0 if (enabled is True) else trg.consecutive_failures
        tx.execute(
            """
            UPDATE triggers
            SET enabled = ?, consecutive_failures = ?, updated_at = ?
            WHERE trigger_id = ?
            """,
            (1 if new_en else 0, fails, now, trigger_id),
        )
        updated = tx.fetchone("SELECT * FROM triggers WHERE trigger_id = ?", (trigger_id,))
    if updated is None:
        raise InvariantError("trigger_missing", f"Trigger {trigger_id!r} missing.")
    return row_to_trigger(dict(updated))


def list_triggers(rt: CompanyRuntime) -> tuple[TriggerRecord, ...]:
    """List all registered triggers."""
    rows = rt.db.fetchall("SELECT * FROM triggers ORDER BY created_at ASC LIMIT 200")
    return tuple(row_to_trigger(dict(r)) for r in rows)


async def evaluate_due_triggers(rt: CompanyRuntime) -> int:
    """Evaluate due `cron`/`timer` triggers with `$0` air-gapped prechecks and circuit breaker."""
    company = get_company_required(rt)
    if company.status != "active":
        return 0
    now_dt = rt.clock.now()
    now_iso = format_utc(now_dt)
    due_rows = rt.db.fetchall(
        """
        SELECT * FROM triggers
        WHERE enabled = 1 AND kind IN ('cron', 'timer')
          AND next_fire_at IS NOT NULL AND next_fire_at <= ?
        ORDER BY next_fire_at ASC LIMIT 50
        """,
        (now_iso,),
    )
    fired = 0
    for row in due_rows:
        trg = row_to_trigger(dict(row))
        try:
            if await _fire_single_trigger(
                rt, trg, now_dt=now_dt, min_interval=MIN_TRIGGER_INTERVAL_SECONDS
            ):
                fired += 1
        except Exception as exc:
            logging.getLogger(__name__).exception(
                "Trigger %s failed during evaluation; isolating failure.", trg.trigger_id
            )
            try:
                fallback_next = compute_next_fire_at(
                    kind=trg.kind,
                    schedule_expr=trg.schedule_expr,
                    base_time=now_dt,
                    min_interval_seconds=MIN_TRIGGER_INTERVAL_SECONDS,
                )
            except ValidationError, ValueError, OverflowError:
                fallback_next = None
            _record_trigger_precheck_failure(
                rt, trg, next_fire=fallback_next, detail=f"Trigger execution error: {exc}"
            )
    return fired


async def _fire_single_trigger(
    rt: CompanyRuntime,
    trg: TriggerRecord,
    *,
    now_dt: dt.datetime,
    min_interval: int,
) -> bool:
    next_fire = compute_next_fire_at(
        kind=trg.kind,
        schedule_expr=trg.schedule_expr,
        base_time=now_dt,
        min_interval_seconds=min_interval,
    )
    now_iso = format_utc(now_dt)
    if trg.precheck_cmd:
        ws = get_workspace_by_slug(rt, "company")
        rt.checks_dir.mkdir(parents=True, exist_ok=True)
        pre_dir = pathlib.Path(tempfile.mkdtemp(prefix="sd-pre-", dir=str(rt.checks_dir)))
        try:
            repo_path = pathlib.Path(ws.root_path)
            head_sha = await resolve_ref_sha(repo_path, f"refs/heads/{ws.default_branch}")
            await clone_standalone(
                repo_path, pre_dir, commit_sha=head_sha, default_branch=ws.default_branch
            )
            res = await rt.sandbox.run_airgapped_command(
                work_dir=pre_dir,
                command=trg.precheck_cmd,
                timeout_seconds=30,
            )
        finally:
            shutil.rmtree(pre_dir, ignore_errors=True)
        if res.exit_code == 1 and not res.timed_out:
            # Exit 1 = quiet `$0` skip (zero failure counter increment!)
            with rt.db.write_tx() as tx:
                tx.execute(
                    """
                    UPDATE triggers
                    SET next_fire_at = ?, last_fired_at = ?, updated_at = ?
                    WHERE trigger_id = ?
                    """,
                    (next_fire, now_iso, now_iso, trg.trigger_id),
                )
            return False
        if res.exit_code != 0 or res.timed_out:
            _record_trigger_precheck_failure(
                rt, trg, next_fire=next_fire, detail=res.stderr or "timeout"
            )
            return False

    tpl = json.loads(trg.work_template_json or "{}")
    claim_key = str(tpl.get("claim_key") or f"trg:{trg.trigger_id}")
    prio_raw = int(tpl.get("priority", 2))
    prio: WorkPriority = 1 if prio_raw == 1 else (3 if prio_raw == 3 else 2)
    raw_caps = tpl.get("capabilities")
    tpl_caps = raw_caps if isinstance(raw_caps, dict) else None
    try:
        with rt.db.write_tx() as tx:
            assert_company_active(rt, tx=tx)
            tx.execute(
                """
                UPDATE triggers
                SET next_fire_at = ?, last_fired_at = ?, consecutive_failures = 0, updated_at = ?
                WHERE trigger_id = ?
                """,
                (next_fire, now_iso, now_iso, trg.trigger_id),
            )
            create_work(
                rt,
                title=str(tpl.get("title") or f"Triggered check {trg.trigger_id}"),
                instructions=str(tpl.get("instructions") or "Run scheduled trigger check."),
                origin="trigger",
                trust_level="system",
                agent_id=trg.agent_id,
                workspace_slug=str(tpl.get("workspace_slug", "company")),
                partition_key=str(tpl.get("partition_key") or f"trg:{trg.trigger_id}"),
                priority=prio,
                claim_key=claim_key,
                capabilities=tpl_caps,
                trigger_id=trg.trigger_id,
                actor_type="system",
                actor_id="trigger_engine",
                tx=tx,
            )
    except ConflictError:
        # Active claim_key already exists -> advance schedule to avoid overdue pile-up/starvation
        with rt.db.write_tx() as tx:
            tx.execute(
                """
                UPDATE triggers
                SET next_fire_at = ?, last_fired_at = ?, updated_at = ?
                WHERE trigger_id = ?
                """,
                (next_fire, now_iso, now_iso, trg.trigger_id),
            )
        return False
    return True


def _record_trigger_precheck_failure(
    rt: CompanyRuntime,
    trg: TriggerRecord,
    *,
    next_fire: str | None,
    detail: str,
) -> None:
    now = rt.now_iso()
    next_fails = trg.consecutive_failures + 1
    tripped = next_fails >= TRIGGER_CIRCUIT_BREAKER_THRESHOLD
    with rt.db.write_tx() as tx:
        tx.execute(
            """
            UPDATE triggers
            SET consecutive_failures = ?, enabled = CASE WHEN ? THEN 0 ELSE enabled END,
                next_fire_at = ?, updated_at = ?
            WHERE trigger_id = ?
            """,
            (next_fails, 1 if tripped else 0, next_fire, now, trg.trigger_id),
        )
        if tripped:
            record_finding(
                rt,
                severity="warning",
                title=f"Trigger circuit breaker tripped: {trg.trigger_id}",
                summary=f"Precheck failed {next_fails} consecutive times: {detail[:300]}",
                evidence={"trigger_id": trg.trigger_id, "consecutive_failures": next_fails},
                dedup_key=f"trigger_circuit:{trg.trigger_id}",
                tx=tx,
            )
