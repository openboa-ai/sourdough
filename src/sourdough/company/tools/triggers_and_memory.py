"""L4 trigger scheduling/tuning, lossless trace harvesting, findings, and strategic proposals."""

from __future__ import annotations

import contextlib
import json
from datetime import timedelta
from typing import TYPE_CHECKING, cast

from sourdough.company.findings import record_finding
from sourdough.company.tools.base import (
    BaseCompanyTool,
    assert_live_session_lease,
    assert_workspace_readable,
    int_arg,
    opt_str_arg,
    str_arg,
)
from sourdough.company.triggers import (
    cancel_trigger,
    create_trigger,
    get_trigger,
    list_triggers,
    update_trigger,
)
from sourdough.foundation.clock import format_utc, parse_utc
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    SourdoughError,
    ValidationError,
)
from sourdough.foundation.ports import ToolContext, ToolOutcome
from sourdough.runtime.sessions import session_has_untrusted_external
from sourdough.security.proposals import create_proposal

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sourdough.foundation.types import FindingKind, JsonObject, JsonValue

_VALID_FINDING_KINDS: frozenset[str] = frozenset(
    {"opportunity", "risk", "assumption_challenge", "anomaly"}
)


class TriggerScheduleTimerTool(BaseCompanyTool):
    """Schedule a bounded one-shot future `timer` trigger owned by the acting agent."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Validate future RFC 3339 timestamp, active timer cap, and create one-shot timer."""
        if ctx.isolation_scope != "standard":
            raise AuthorizationError(
                "trigger_schedule_scope_denied",
                f"Isolation scope '{ctx.isolation_scope}' cannot schedule timers.",
            )
        fire_at = str_arg(arguments, "fire_at")
        title = str_arg(arguments, "title", "Scheduled follow-up")
        desc = str_arg(arguments, "description", "")
        now = self.deps.clock.now_utc()
        try:
            fire_dt = parse_utc(fire_at)
        except ValueError as exc:
            raise ValidationError(
                "invalid_timer_timestamp",
                f"Timer fire_at must be a valid RFC 3339 timestamp: {fire_at!r}",
            ) from exc
        if fire_dt < now + timedelta(seconds=self.deps.config.min_timer_delay_seconds):
            raise ValidationError(
                "timer_too_soon", "Timer fire_at is below min_timer_delay_seconds."
            )
        canonical_fire_at = format_utc(fire_dt)
        with self.deps.db.write_tx() as tx:
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            cnt_row = tx.fetchone(
                "SELECT COUNT(*) AS c FROM triggers "
                "WHERE owner_agent_id = ? AND kind = 'timer' AND status = 'active';",
                (ctx.agent_id,),
            )
            active_count = int(cnt_row["c"] or 0) if cnt_row is not None else 0
            if active_count >= self.deps.config.max_active_timers_per_agent:
                raise ConflictError("max_active_timers", "Active timer quota reached for agent.")
            timer_spec: dict[str, object] = {"title": title, "description": desc}
            if session_has_untrusted_external(tx, ctx.session_id):
                timer_spec["initial_prompt_provenance"] = "untrusted_external"
            trig = create_trigger(
                tx,
                owner_agent_id=ctx.agent_id,
                kind="timer",
                spec=timer_spec,
                next_fire_at=canonical_fire_at,
                clock=self.deps.clock,
            )
        return ToolOutcome(
            payload={"trigger_id": trig.trigger_id, "next_fire_at": trig.next_fire_at},
            provenance="internal_workspace",
        )


class TriggerListTool(BaseCompanyTool):
    """List triggers owned by the acting agent."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Return bounded page of triggers owned by the calling agent."""
        assert_workspace_readable(ctx)
        limit = max(1, min(int_arg(arguments, "limit", 100), 200))
        with self.deps.db.read_conn() as ro:
            page = list_triggers(ro, owner_agent_id=ctx.agent_id, limit=limit)
        items: list[JsonValue] = [
            {
                "trigger_id": t.trigger_id,
                "kind": t.kind,
                "status": t.status,
                "next_fire_at": t.next_fire_at,
            }
            for t in page.items
        ]
        return ToolOutcome(
            payload={"triggers": items, "coverage_complete": page.coverage_complete},
            provenance="internal_workspace",
        )


class TriggerUpdateTool(BaseCompanyTool):
    """Tune own P3 learning trigger cadence strictly inside `learning_bounds`."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Validate ownership & live lease, then update trigger pace within `learning_bounds`."""
        if ctx.isolation_scope != "standard":
            raise AuthorizationError(
                "trigger_update_scope_denied",
                f"Isolation scope '{ctx.isolation_scope}' cannot update triggers.",
            )
        tid = str_arg(arguments, "trigger_id").strip()
        if not tid:
            raise ValidationError("invalid_trigger_id", "trigger_update requires trigger_id.")
        pace = arguments.get("pace_limits")
        if pace is not None and not isinstance(pace, dict):
            raise ValidationError("invalid_pace_limits", "pace_limits must be an object.")
        with self.deps.db.write_tx() as tx:
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            cur = get_trigger(tx, tid)
            if cur.owner_agent_id != ctx.agent_id:
                raise AuthorizationError(
                    "not_trigger_owner", "Can only update own learning trigger."
                )
            updated = update_trigger(
                tx,
                trigger_id=tid,
                expected_version=cur.version,
                pace_limits=pace,
                clock=self.deps.clock,
                agent_self_update=True,
                acting_agent_id=ctx.agent_id,
            )
        return ToolOutcome(
            payload={"trigger_id": updated.trigger_id, "version": updated.version},
            provenance="internal_workspace",
        )


class TriggerCancelTool(BaseCompanyTool):
    """Cancel an agent-owned one-shot `timer` trigger."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Verify live lease & timer ownership, then cancel the trigger."""
        if ctx.isolation_scope != "standard":
            raise AuthorizationError(
                "trigger_cancel_scope_denied",
                f"Isolation scope '{ctx.isolation_scope}' cannot cancel timers.",
            )
        tid = str_arg(arguments, "trigger_id").strip()
        if not tid:
            raise ValidationError("invalid_trigger_id", "trigger_cancel requires trigger_id.")
        with self.deps.db.write_tx() as tx:
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            cur = get_trigger(tx, tid)
            if cur.owner_agent_id != ctx.agent_id or cur.kind != "timer":
                raise AuthorizationError(
                    "cannot_cancel_trigger", "Agents may only cancel own timers."
                )
            res = cancel_trigger(tx, trigger_id=tid, clock=self.deps.clock)
        return ToolOutcome(
            payload={"trigger_id": res.trigger_id, "status": res.status},
            provenance="internal_workspace",
        )


def _split_composite_cursor(raw: str | None) -> tuple[str, str] | None:
    if not raw or "|" not in raw:
        return None
    ts, eid = raw.split("|", 1)
    if not ts or not eid:
        return None
    try:
        canonical_ts = format_utc(parse_utc(ts))
    except ValueError as exc:
        raise ValidationError(
            "invalid_trace_cursor", f"Invalid composite cursor timestamp: {raw!r}"
        ) from exc
    return canonical_ts, eid


def _safe_page_watermark(
    rows: Sequence[Mapping[str, object]],
    *,
    has_more: bool,
    next_row: Mapping[str, object] | None,
    ts_key: str,
    fallback_since: str,
    until: str,
) -> str:
    """Return latest exclusive timestamp safely covered without skipping tied-timestamp rows."""
    if not has_more:
        return until
    if not rows or next_row is None:
        return fallback_since
    next_ts = str(next_row[ts_key])
    for row in reversed(rows):
        row_ts = str(row[ts_key])
        if row_ts < next_ts:
            return row_ts
    return fallback_since


class TraceQueryTool(BaseCompanyTool):
    """Lossless cursor-paginated outcome & precedent harvest (stripping raw untrusted_external)."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Query completed outcomes and resolved proposals cleanly by composite cursor."""
        assert_workspace_readable(ctx)
        raw_since = str_arg(arguments, "since", "1970-01-01T00:00:00.000000Z")
        raw_until = str_arg(arguments, "until", format_utc(self.deps.clock.now_utc()))
        try:
            since = format_utc(parse_utc(raw_since))
            until = format_utc(parse_utc(raw_until))
        except ValueError as exc:
            raise ValidationError(
                "invalid_trace_window", "since and until must be valid RFC 3339 timestamps."
            ) from exc
        limit = max(1, min(int_arg(arguments, "limit", 50), 200))
        tasks_cursor = _split_composite_cursor(opt_str_arg(arguments, "tasks_after"))
        props_cursor = _split_composite_cursor(opt_str_arg(arguments, "proposals_after"))

        with self.deps.db.read_conn() as ro:
            if tasks_cursor is not None:
                tasks_raw = ro.fetch_bounded(
                    "SELECT task_id, title, status, rollback_ref, reverted_at, revert_reason, "
                    "human_interventions_count, completed_at, updated_at FROM tasks "
                    "WHERE ((updated_at > ? OR (updated_at = ? AND task_id > ?)) "
                    "AND updated_at <= ?) ORDER BY updated_at ASC, task_id ASC;",
                    (tasks_cursor[0], tasks_cursor[0], tasks_cursor[1], until),
                    max_rows=limit + 1,
                ).items
            else:
                tasks_raw = ro.fetch_bounded(
                    "SELECT task_id, title, status, rollback_ref, reverted_at, revert_reason, "
                    "human_interventions_count, completed_at, updated_at FROM tasks "
                    "WHERE updated_at > ? AND updated_at <= ? "
                    "ORDER BY updated_at ASC, task_id ASC;",
                    (since, until),
                    max_rows=limit + 1,
                ).items
            if props_cursor is not None:
                props_raw = ro.fetch_bounded(
                    "SELECT proposal_id, stop_kind, status, summary, resolution_note, resolved_at "
                    "FROM proposals "
                    "WHERE ((resolved_at > ? OR (resolved_at = ? AND proposal_id > ?)) "
                    "AND resolved_at <= ?) ORDER BY resolved_at ASC, proposal_id ASC;",
                    (props_cursor[0], props_cursor[0], props_cursor[1], until),
                    max_rows=limit + 1,
                ).items
            else:
                props_raw = ro.fetch_bounded(
                    "SELECT proposal_id, stop_kind, status, summary, resolution_note, resolved_at "
                    "FROM proposals WHERE resolved_at > ? AND resolved_at <= ? "
                    "ORDER BY resolved_at ASC, proposal_id ASC;",
                    (since, until),
                    max_rows=limit + 1,
                ).items

        has_more_tasks = len(tasks_raw) > limit
        has_more_props = len(props_raw) > limit
        tasks = [dict(t) for t in tasks_raw[:limit]]
        props = [dict(p) for p in props_raw[:limit]]
        has_more = has_more_tasks or has_more_props
        next_tasks_after: str | None = None
        if has_more_tasks and tasks:
            last_t = tasks[-1]
            next_tasks_after = f"{last_t['updated_at']!s}|{last_t['task_id']!s}"
        next_props_after: str | None = None
        if has_more_props and props:
            last_p = props[-1]
            next_props_after = f"{last_p['resolved_at']!s}|{last_p['proposal_id']!s}"
        tasks_bound = _safe_page_watermark(
            tasks,
            has_more=has_more_tasks,
            next_row=dict(tasks_raw[limit]) if has_more_tasks else None,
            ts_key="updated_at",
            fallback_since=since,
            until=until,
        )
        props_bound = _safe_page_watermark(
            props,
            has_more=has_more_props,
            next_row=dict(props_raw[limit]) if has_more_props else None,
            ts_key="resolved_at",
            fallback_since=since,
            until=until,
        )
        harvested_until = min(tasks_bound, props_bound) if has_more else until

        self._record_learning_harvest_progress(
            ctx=ctx,
            harvested_until=harvested_until,
            harvest_complete=(not has_more),
        )

        tasks_val: list[JsonValue] = [cast("JsonValue", t) for t in tasks]
        props_val: list[JsonValue] = [cast("JsonValue", p) for p in props]
        return ToolOutcome(
            payload={
                "tasks": tasks_val,
                "proposals": props_val,
                "window_end_at": until,
                "harvested_until": harvested_until,
                "has_more": has_more,
                "has_more_tasks": has_more_tasks,
                "has_more_proposals": has_more_props,
                "next_tasks_after": next_tasks_after,
                "next_proposals_after": next_props_after,
            },
            provenance="internal_workspace",
        )

    def _record_learning_harvest_progress(
        self,
        *,
        ctx: ToolContext,
        harvested_until: str,
        harvest_complete: bool,
    ) -> None:
        with self.deps.db.write_tx() as tx:
            row = tx.fetchone(
                "SELECT learning_context_json FROM tasks WHERE task_id = ?;",
                (ctx.task_id,),
            )
            if row is None or row["learning_context_json"] is None:
                return
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            lctx = json.loads(str(row["learning_context_json"]))
            if not isinstance(lctx, dict):
                return
            window_end = str(lctx["window_end_at"]) if lctx.get("window_end_at") else None
            clamped = (
                min(harvested_until, window_end) if window_end is not None else harvested_until
            )
            prev_wm = str(lctx.get("harvested_watermark_at") or "")
            if not prev_wm or clamped > prev_wm:
                lctx["harvested_watermark_at"] = clamped
            effective_wm = str(lctx.get("harvested_watermark_at") or clamped)
            reached_window_end = window_end is None or effective_wm >= window_end
            lctx["harvest_complete"] = bool(harvest_complete and reached_window_end)
            now_iso = format_utc(self.deps.clock.now_utc())
            tx.execute(
                "UPDATE tasks SET learning_context_json = ?, updated_at = ? WHERE task_id = ?;",
                (json.dumps(lctx, sort_keys=True), now_iso, ctx.task_id),
            )


class FindingRecordTool(BaseCompanyTool):
    """Persist an evidence-backed `Finding` (opportunity, risk, assumption_challenge, anomaly)."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Validate kind, evidence refs, and live lease, then persist the finding."""
        assert_workspace_readable(ctx)
        kind_raw = str_arg(arguments, "kind", "opportunity").strip()
        if kind_raw not in _VALID_FINDING_KINDS:
            raise ValidationError(
                "invalid_finding_kind",
                f"Finding kind must be one of {sorted(_VALID_FINDING_KINDS)}; got {kind_raw!r}.",
            )
        kind = cast("FindingKind", kind_raw)
        raw_refs = arguments.get("evidence_refs")
        if raw_refs is not None and not isinstance(raw_refs, list):
            raise ValidationError("invalid_evidence_refs", "evidence_refs must be a list.")
        refs = [str(r) for r in raw_refs] if isinstance(raw_refs, list) else []
        with self.deps.db.write_tx() as tx:
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            fnd = record_finding(
                tx,
                kind=kind,
                title=str_arg(arguments, "title"),
                summary=str_arg(arguments, "summary"),
                evidence_refs=refs,
                source_session_id=ctx.session_id,
                source_task_id=ctx.task_id,
                clock=self.deps.clock,
                scrubber=self.deps.scrubber,
            )
        return ToolOutcome(
            payload={"finding_id": fnd.finding_id, "kind": fnd.kind},
            provenance="internal_workspace",
        )


class ProposalRequestTool(BaseCompanyTool):
    """Open a bounded `strategic_choice` owner Proposal strictly for Charter-level forks."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Enforce strategic_choice caps & live lease, park session idle, and destroy sandbox."""
        if ctx.isolation_scope != "standard":
            raise AuthorizationError(
                "proposal_request_scope_denied",
                f"Isolation scope '{ctx.isolation_scope}' cannot open strategic proposals.",
            )
        now_iso = format_utc(self.deps.clock.now_utc())
        cleared_sbx: str | None = None
        with self.deps.db.write_tx() as tx:
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            task_cnt = tx.fetchone(
                "SELECT COUNT(*) AS c FROM proposals "
                "WHERE task_id = ? AND action_kind = 'strategic_choice';",
                (ctx.task_id,),
            )
            if (
                task_cnt is not None
                and int(task_cnt["c"] or 0) >= self.deps.config.max_strategic_choice_per_task
            ):
                raise ConflictError(
                    "strategic_choice_limit", "Task strategic_choice limit reached."
                )
            pend_cnt = tx.fetchone(
                "SELECT COUNT(*) AS c FROM proposals "
                "WHERE status = 'pending' AND action_kind = 'strategic_choice';",
            )
            if (
                pend_cnt is not None
                and int(pend_cnt["c"] or 0)
                >= self.deps.config.max_pending_strategic_choices_per_company
            ):
                raise ConflictError(
                    "company_strategic_choice_limit", "Company strategic_choice cap reached."
                )
            prop = create_proposal(
                tx,
                task_id=ctx.task_id,
                session_id=ctx.session_id,
                stop_kind="unresolvable_deadlock",
                action_kind="strategic_choice",
                required_role="owner",
                summary=str_arg(arguments, "summary"),
                proposed_action={"options": arguments.get("options", [])},
                clock=self.deps.clock,
                scrubber=self.deps.scrubber,
            )
            row = tx.fetchone(
                "SELECT sandbox_id FROM sessions WHERE session_id = ?;", (ctx.session_id,)
            )
            cleared_sbx = (
                str(row["sandbox_id"]) if (row is not None and row["sandbox_id"]) else None
            )
            updated = tx.execute(
                "UPDATE sessions SET status = 'waiting_proposal', lease_holder = NULL, "
                "lease_expires_at = NULL, sandbox_id = NULL, sandbox_created_at = NULL, "
                "lease_epoch = lease_epoch + 1, updated_at = ? "
                "WHERE session_id = ? AND status = 'running' AND lease_epoch = ?;",
                (now_iso, ctx.session_id, ctx.lease_epoch),
            )
            if updated != 1:
                raise ConflictError(
                    "session_lease_lost",
                    f"Session '{ctx.session_id}' lost lease while requesting strategic proposal.",
                )
            tx.execute(
                "UPDATE tasks SET status = 'waiting_human', version = version + 1, updated_at = ? "
                "WHERE task_id = ?;",
                (now_iso, ctx.task_id),
            )
        if cleared_sbx is not None:
            if self.deps.active_sandboxes is not None:
                self.deps.active_sandboxes.pop(ctx.session_id, None)
            with contextlib.suppress(SourdoughError, OSError, RuntimeError):
                await self.deps.sandbox.destroy(cleared_sbx)
        return ToolOutcome(
            payload={"proposal_id": prop.proposal_id, "status": "waiting_proposal"},
            provenance="internal_workspace",
            yield_kind="proposal",
            yield_proposal_id=prop.proposal_id,
        )
