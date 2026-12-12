"""L4 trigger scheduling/tuning, lossless trace harvesting, findings, and strategic proposals."""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass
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
from sourdough.foundation.clock import Clock, format_utc, parse_utc
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    SourdoughError,
    ValidationError,
)
from sourdough.foundation.ports import ToolContext, ToolOutcome
from sourdough.runtime.sessions import append_session_event, session_has_untrusted_external
from sourdough.security.proposals import create_proposal

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.foundation.types import FindingKind, JsonObject, JsonValue
    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle

_VALID_FINDING_KINDS: frozenset[str] = frozenset(
    {"opportunity", "risk", "assumption_challenge", "anomaly"}
)
_VALID_FORK_KINDS: frozenset[str] = frozenset({"charter_conflict", "irreversible_commitment"})
_EPOCH_START_ISO = "1970-01-01T00:00:00.000000Z"


def _find_persisted_tool_result_in_tx(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    tool_call_id: str,
    tool_name: str,
) -> dict[str, JsonValue] | None:
    row = tx.fetchone(
        "SELECT payload_json FROM session_events "
        "WHERE session_id = ? AND event_type = 'tool_result' "
        "AND json_extract(payload_json, '$.tool_call_id') = ? "
        "AND json_extract(payload_json, '$.tool_name') = ? "
        "ORDER BY event_seq DESC LIMIT 1;",
        (session_id, tool_call_id, tool_name),
    )
    if row is None:
        return None
    parsed = json.loads(str(row["payload_json"]))
    if isinstance(parsed, dict) and isinstance(parsed.get("result"), dict):
        return cast("dict[str, JsonValue]", parsed["result"])
    return None


def _persist_tool_result_in_tx(
    tx: SqlWriteHandle,
    *,
    ctx: ToolContext,
    tool_name: str,
    result_payload: Mapping[str, JsonValue],
    clock: Clock,
    scrubber: SecretScrubber,
    require_running: bool = True,
) -> None:
    append_session_event(
        tx,
        session_id=ctx.session_id,
        event_type="tool_result",
        provenance="internal_workspace",
        payload={
            "tool_call_id": ctx.tool_call_id,
            "tool_name": tool_name,
            "status": "ok",
            "result": dict(result_payload),
        },
        clock=clock,
        expected_lease_epoch=ctx.lease_epoch,
        require_running=require_running,
        scrubber=scrubber,
    )


class TriggerScheduleTimerTool(BaseCompanyTool):
    """Schedule a bounded one-shot future `timer` trigger owned by the acting agent."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Validate timestamp and agent/session quotas, then atomically create timer + result."""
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
            existing = _find_persisted_tool_result_in_tx(
                tx,
                session_id=ctx.session_id,
                tool_call_id=ctx.tool_call_id,
                tool_name=self._name,
            )
            if existing is not None:
                return ToolOutcome(
                    payload=existing,
                    provenance="internal_workspace",
                    status="already_persisted",
                )
            cnt_row = tx.fetchone(
                "SELECT COUNT(*) AS c FROM triggers "
                "WHERE owner_agent_id = ? AND kind = 'timer' AND status = 'active';",
                (ctx.agent_id,),
            )
            active_count = int(cnt_row["c"] or 0) if cnt_row is not None else 0
            if active_count >= self.deps.config.max_active_timers_per_agent:
                raise ConflictError("max_active_timers", "Active timer quota reached for agent.")
            ses_cnt_row = tx.fetchone(
                "SELECT COUNT(*) AS c FROM triggers "
                "WHERE kind = 'timer' "
                "AND json_extract(spec_json, '$.scheduled_by_session_id') = ?;",
                (ctx.session_id,),
            )
            session_count = int(ses_cnt_row["c"] or 0) if ses_cnt_row is not None else 0
            if session_count >= self.deps.config.max_timers_scheduled_per_session:
                raise ConflictError(
                    "max_session_timers",
                    "Per-session timer scheduling quota reached.",
                )
            timer_spec: dict[str, object] = {
                "title": title,
                "description": desc,
                "scheduled_by_session_id": ctx.session_id,
            }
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
            payload: dict[str, JsonValue] = {
                "trigger_id": trig.trigger_id,
                "next_fire_at": trig.next_fire_at,
            }
            _persist_tool_result_in_tx(
                tx,
                ctx=ctx,
                tool_name=self._name,
                result_payload=payload,
                clock=self.deps.clock,
                scrubber=self.deps.scrubber,
            )
        return ToolOutcome(
            payload=payload,
            provenance="internal_workspace",
            status="already_persisted",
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
    if raw is None:
        return None
    if "|" not in raw:
        raise ValidationError("invalid_trace_cursor", f"Malformed composite cursor: {raw!r}")
    ts, eid = raw.split("|", 1)
    if not ts or not eid:
        raise ValidationError("invalid_trace_cursor", f"Malformed composite cursor: {raw!r}")
    try:
        canonical_ts = format_utc(parse_utc(ts))
    except ValueError as exc:
        raise ValidationError(
            "invalid_trace_cursor", f"Invalid composite cursor timestamp: {raw!r}"
        ) from exc
    return canonical_ts, eid


def _split_steering_cursor(raw: str | None) -> tuple[str, str, int] | None:
    if raw is None:
        return None
    parts = raw.split("|")
    if len(parts) != 3 or not parts[0] or not parts[1]:
        raise ValidationError("invalid_trace_cursor", f"Malformed steering cursor: {raw!r}")
    try:
        canonical_ts = format_utc(parse_utc(parts[0]))
        seq = int(parts[2])
    except ValueError as exc:
        raise ValidationError(
            "invalid_trace_cursor", f"Invalid steering cursor fields: {raw!r}"
        ) from exc
    return canonical_ts, parts[1], seq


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


@dataclass(frozen=True, slots=True)
class _TraceSlice:
    rows: list[dict[str, object]]
    has_more: bool
    next_cursor: str | None
    watermark: str


def _build_slice(
    raw_rows: Sequence[Mapping[str, object]],
    *,
    limit: int,
    ts_key: str,
    cursor_fn: object,
    fallback_since: str,
    until: str,
) -> _TraceSlice:
    has_more = len(raw_rows) > limit
    rows = [dict(r) for r in raw_rows[:limit]]
    next_cursor: str | None = None
    if has_more and rows and callable(cursor_fn):
        next_cursor = str(cursor_fn(rows[-1]))
    wm = _safe_page_watermark(
        rows,
        has_more=has_more,
        next_row=dict(raw_rows[limit]) if has_more else None,
        ts_key=ts_key,
        fallback_since=fallback_since,
        until=until,
    )
    return _TraceSlice(rows=rows, has_more=has_more, next_cursor=next_cursor, watermark=wm)


def _fetch_two_key_source(
    ro: SqlReadHandle,
    *,
    select_from: str,
    extra_where: str,
    extra_params: tuple[str, ...],
    ts_col: str,
    id_col: str,
    cursor: tuple[str, str] | None,
    since: str,
    until: str,
    limit: int,
) -> Sequence[Mapping[str, object]]:
    prefix = f"{extra_where} AND " if extra_where else ""
    if cursor is not None:
        return ro.fetch_bounded(
            f"{select_from} WHERE {prefix}"
            f"(({ts_col} > ? OR ({ts_col} = ? AND {id_col} > ?)) AND {ts_col} <= ?) "
            f"ORDER BY {ts_col} ASC, {id_col} ASC;",
            (*extra_params, cursor[0], cursor[0], cursor[1], until),
            max_rows=limit + 1,
        ).items
    return ro.fetch_bounded(
        f"{select_from} WHERE {prefix}{ts_col} > ? AND {ts_col} <= ? "
        f"ORDER BY {ts_col} ASC, {id_col} ASC;",
        (*extra_params, since, until),
        max_rows=limit + 1,
    ).items


def _fetch_steering_source(
    ro: SqlReadHandle,
    *,
    agent_id: str,
    cursor: tuple[str, str, int] | None,
    since: str,
    until: str,
    limit: int,
) -> Sequence[Mapping[str, object]]:
    base = (
        "SELECT se.session_id, se.event_seq, se.payload_json, se.created_at "
        "FROM session_events se JOIN sessions s ON s.session_id = se.session_id "
        "WHERE s.agent_id = ? AND se.event_type = 'turn_input' "
        "AND se.provenance = 'human_judgment' "
    )
    if cursor is not None:
        return ro.fetch_bounded(
            f"{base}AND ((se.created_at > ? OR (se.created_at = ? AND "
            "(se.session_id > ? OR (se.session_id = ? AND se.event_seq > ?)))) "
            "AND se.created_at <= ?) "
            "ORDER BY se.created_at ASC, se.session_id ASC, se.event_seq ASC;",
            (agent_id, cursor[0], cursor[0], cursor[1], cursor[1], cursor[2], until),
            max_rows=limit + 1,
        ).items
    return ro.fetch_bounded(
        f"{base}AND se.created_at > ? AND se.created_at <= ? "
        "ORDER BY se.created_at ASC, se.session_id ASC, se.event_seq ASC;",
        (agent_id, since, until),
        max_rows=limit + 1,
    ).items


class TraceQueryTool(BaseCompanyTool):
    """Lossless cursor-paginated outcome & precedent harvest across all 5 learning sources."""

    def _query_all_sources(
        self,
        *,
        ctx: ToolContext,
        since: str,
        until: str,
        limit: int,
        cursors: Mapping[str, str | None],
    ) -> dict[str, _TraceSlice]:
        tasks_c = _split_composite_cursor(cursors["tasks"])
        props_c = _split_composite_cursor(cursors["proposals"])
        ea_c = _split_composite_cursor(cursors["external_actions"])
        fnd_c = _split_composite_cursor(cursors["findings"])
        steer_c = _split_steering_cursor(cursors["steering_notes"])

        with self.deps.db.read_conn() as ro:
            tasks_raw = _fetch_two_key_source(
                ro,
                select_from=(
                    "SELECT task_id, title, status, rollback_ref, reverted_at, revert_reason, "
                    "human_interventions_count, completed_at, updated_at FROM tasks"
                ),
                extra_where="",
                extra_params=(),
                ts_col="updated_at",
                id_col="task_id",
                cursor=tasks_c,
                since=since,
                until=until,
                limit=limit,
            )
            props_raw = _fetch_two_key_source(
                ro,
                select_from=(
                    "SELECT proposal_id, stop_kind, status, summary, resolution_note, "
                    "resolved_at FROM proposals"
                ),
                extra_where="",
                extra_params=(),
                ts_col="resolved_at",
                id_col="proposal_id",
                cursor=props_c,
                since=since,
                until=until,
                limit=limit,
            )
            ea_raw = _fetch_two_key_source(
                ro,
                select_from=(
                    "SELECT ea.external_action_id, ea.action_risk, ea.status, ea.upstream_ref, "
                    "ea.reconciled_at FROM external_actions ea "
                    "JOIN sessions s ON s.session_id = ea.session_id"
                ),
                extra_where="s.agent_id = ?",
                extra_params=(ctx.agent_id,),
                ts_col="ea.reconciled_at",
                id_col="ea.external_action_id",
                cursor=ea_c,
                since=since,
                until=until,
                limit=limit,
            )
            fnd_raw = _fetch_two_key_source(
                ro,
                select_from=(
                    "SELECT finding_id, kind, title, status, resolution_note, resolved_at "
                    "FROM findings"
                ),
                extra_where="",
                extra_params=(),
                ts_col="resolved_at",
                id_col="finding_id",
                cursor=fnd_c,
                since=since,
                until=until,
                limit=limit,
            )
            steer_raw = _fetch_steering_source(
                ro,
                agent_id=ctx.agent_id,
                cursor=steer_c,
                since=since,
                until=until,
                limit=limit,
            )

        return {
            "tasks": _build_slice(
                tasks_raw,
                limit=limit,
                ts_key="updated_at",
                cursor_fn=lambda r: f"{r['updated_at']!s}|{r['task_id']!s}",
                fallback_since=tasks_c[0] if tasks_c else since,
                until=until,
            ),
            "proposals": _build_slice(
                props_raw,
                limit=limit,
                ts_key="resolved_at",
                cursor_fn=lambda r: f"{r['resolved_at']!s}|{r['proposal_id']!s}",
                fallback_since=props_c[0] if props_c else since,
                until=until,
            ),
            "external_actions": _build_slice(
                ea_raw,
                limit=limit,
                ts_key="reconciled_at",
                cursor_fn=lambda r: f"{r['reconciled_at']!s}|{r['external_action_id']!s}",
                fallback_since=ea_c[0] if ea_c else since,
                until=until,
            ),
            "findings": _build_slice(
                fnd_raw,
                limit=limit,
                ts_key="resolved_at",
                cursor_fn=lambda r: f"{r['resolved_at']!s}|{r['finding_id']!s}",
                fallback_since=fnd_c[0] if fnd_c else since,
                until=until,
            ),
            "steering_notes": _build_slice(
                steer_raw,
                limit=limit,
                ts_key="created_at",
                cursor_fn=lambda r: f"{r['created_at']!s}|{r['session_id']!s}|{r['event_seq']!s}",
                fallback_since=steer_c[0] if steer_c else since,
                until=until,
            ),
        }

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Query all 5 outcome sources cleanly by composite cursor with contiguous tracking."""
        assert_workspace_readable(ctx)
        raw_since = str_arg(arguments, "since", _EPOCH_START_ISO)
        raw_until = str_arg(arguments, "until", format_utc(self.deps.clock.now_utc()))
        try:
            since = format_utc(parse_utc(raw_since))
            until = format_utc(parse_utc(raw_until))
        except ValueError as exc:
            raise ValidationError(
                "invalid_trace_window", "since and until must be valid RFC 3339 timestamps."
            ) from exc
        if until < since:
            raise ValidationError(
                "invalid_trace_window",
                "until must be greater than or equal to since.",
            )
        limit = max(1, min(int_arg(arguments, "limit", 50), 200))
        cursors: dict[str, str | None] = {
            "tasks": opt_str_arg(arguments, "tasks_after"),
            "proposals": opt_str_arg(arguments, "proposals_after"),
            "external_actions": opt_str_arg(arguments, "external_actions_after"),
            "findings": opt_str_arg(arguments, "findings_after"),
            "steering_notes": opt_str_arg(arguments, "steering_after"),
        }
        slices = self._query_all_sources(
            ctx=ctx, since=since, until=until, limit=limit, cursors=cursors
        )
        has_more = any(s.has_more for s in slices.values())
        harvested_until = min(s.watermark for s in slices.values()) if has_more else until
        next_cursors = {k: s.next_cursor for k, s in slices.items() if s.next_cursor is not None}

        self._record_learning_harvest_progress(
            ctx=ctx,
            since=since,
            cursors=cursors,
            next_cursors=next_cursors,
            harvested_until=harvested_until,
            harvest_complete=(not has_more),
        )

        return ToolOutcome(
            payload={
                "tasks": [cast("JsonValue", r) for r in slices["tasks"].rows],
                "proposals": [cast("JsonValue", r) for r in slices["proposals"].rows],
                "external_actions": [cast("JsonValue", r) for r in slices["external_actions"].rows],
                "findings": [cast("JsonValue", r) for r in slices["findings"].rows],
                "steering_notes": [cast("JsonValue", r) for r in slices["steering_notes"].rows],
                "window_end_at": until,
                "harvested_until": harvested_until,
                "has_more": has_more,
                "has_more_tasks": slices["tasks"].has_more,
                "has_more_proposals": slices["proposals"].has_more,
                "has_more_external_actions": slices["external_actions"].has_more,
                "has_more_findings": slices["findings"].has_more,
                "has_more_steering_notes": slices["steering_notes"].has_more,
                "next_tasks_after": slices["tasks"].next_cursor,
                "next_proposals_after": slices["proposals"].next_cursor,
                "next_external_actions_after": slices["external_actions"].next_cursor,
                "next_findings_after": slices["findings"].next_cursor,
                "next_steering_after": slices["steering_notes"].next_cursor,
            },
            provenance="internal_workspace",
        )

    def _is_contiguous_harvest(
        self,
        *,
        since: str,
        baseline_wm: str,
        cursors: Mapping[str, str | None],
        expected_cursors: Mapping[str, object],
    ) -> bool:
        for src, raw_cursor in cursors.items():
            if raw_cursor is None:
                if since > baseline_wm:
                    return False
                continue
            expected = expected_cursors.get(src)
            if isinstance(expected, str) and raw_cursor == expected:
                continue
            cursor_ts = raw_cursor.split("|", 1)[0]
            if cursor_ts > baseline_wm:
                return False
        return True

    def _record_learning_harvest_progress(
        self,
        *,
        ctx: ToolContext,
        since: str,
        cursors: Mapping[str, str | None],
        next_cursors: Mapping[str, str],
        harvested_until: str,
        harvest_complete: bool,
    ) -> None:
        with self.deps.db.write_tx() as tx:
            row = tx.fetchone(
                "SELECT trigger_id, learning_context_json FROM tasks WHERE task_id = ?;",
                (ctx.task_id,),
            )
            if row is None or row["learning_context_json"] is None:
                return
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            lctx = json.loads(str(row["learning_context_json"]))
            if not isinstance(lctx, dict):
                return
            prev_wm = str(lctx.get("harvested_watermark_at") or "")
            trigger_wm = _EPOCH_START_ISO
            if row["trigger_id"]:
                trig = get_trigger(tx, str(row["trigger_id"]))
                raw_wm = trig.spec.get("watermark_at")
                if isinstance(raw_wm, str) and raw_wm:
                    trigger_wm = raw_wm
            baseline_wm = prev_wm or trigger_wm
            raw_expected = lctx.get("next_cursors")
            expected_cursors = raw_expected if isinstance(raw_expected, dict) else {}
            if not self._is_contiguous_harvest(
                since=since,
                baseline_wm=baseline_wm,
                cursors=cursors,
                expected_cursors=expected_cursors,
            ):
                return
            window_end = str(lctx["window_end_at"]) if lctx.get("window_end_at") else None
            clamped = (
                min(harvested_until, window_end) if window_end is not None else harvested_until
            )
            if not prev_wm or clamped > prev_wm:
                lctx["harvested_watermark_at"] = clamped
            lctx["next_cursors"] = dict(next_cursors)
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
        """Validate kind & evidence refs, then atomically persist finding + tool_result."""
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
            existing = _find_persisted_tool_result_in_tx(
                tx,
                session_id=ctx.session_id,
                tool_call_id=ctx.tool_call_id,
                tool_name=self._name,
            )
            if existing is not None:
                return ToolOutcome(
                    payload=existing,
                    provenance="internal_workspace",
                    status="already_persisted",
                )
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
            payload: dict[str, JsonValue] = {"finding_id": fnd.finding_id, "kind": fnd.kind}
            _persist_tool_result_in_tx(
                tx,
                ctx=ctx,
                tool_name=self._name,
                result_payload=payload,
                clock=self.deps.clock,
                scrubber=self.deps.scrubber,
            )
        return ToolOutcome(
            payload=payload,
            provenance="internal_workspace",
            status="already_persisted",
        )


def _validate_strategic_fork_args(
    arguments: JsonObject,
) -> tuple[str, str, list[str], str, list[str]]:
    summary = str_arg(arguments, "summary").strip()
    if not summary:
        raise ValidationError("invalid_proposal_summary", "proposal_request requires summary.")
    fork_kind = str_arg(arguments, "fork_kind").strip()
    if fork_kind not in _VALID_FORK_KINDS:
        raise ValidationError(
            "invalid_fork_kind",
            f"proposal_request fork_kind must be one of {sorted(_VALID_FORK_KINDS)}.",
        )
    raw_options = arguments.get("options")
    if not isinstance(raw_options, list):
        raise ValidationError(
            "invalid_proposal_options",
            "proposal_request requires at least 2 distinct non-empty string options.",
        )
    options = [opt.strip() for opt in raw_options if isinstance(opt, str) and opt.strip()]
    if len(options) != len(raw_options) or len(set(options)) < 2:
        raise ValidationError(
            "invalid_proposal_options",
            "proposal_request requires at least 2 distinct non-empty string options.",
        )
    recommended = str_arg(arguments, "recommended_option").strip()
    if not recommended or recommended not in options:
        raise ValidationError(
            "invalid_recommended_option",
            "recommended_option must be a non-empty string matching one of options.",
        )
    raw_refs = arguments.get("evidence_refs")
    if not isinstance(raw_refs, list) or not raw_refs:
        raise ValidationError(
            "invalid_evidence_refs",
            "proposal_request requires non-empty evidence_refs.",
        )
    refs = [ref.strip() for ref in raw_refs if isinstance(ref, str) and ref.strip()]
    if len(refs) != len(raw_refs) or not refs:
        raise ValidationError(
            "invalid_evidence_refs",
            "proposal_request evidence_refs must be non-empty strings.",
        )
    return summary, fork_kind, options, recommended, refs


class ProposalRequestTool(BaseCompanyTool):
    """Open a bounded `strategic_choice` owner Proposal strictly for Charter-level forks."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Validate fork payload, enforce caps & lease, park session idle, and drop sandbox."""
        if ctx.isolation_scope != "standard":
            raise AuthorizationError(
                "proposal_request_scope_denied",
                f"Isolation scope '{ctx.isolation_scope}' cannot open strategic proposals.",
            )
        summary, fork_kind, options, recommended, refs = _validate_strategic_fork_args(arguments)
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
                summary=summary,
                proposed_action={
                    "fork_kind": fork_kind,
                    "options": options,
                    "recommended_option": recommended,
                    "evidence_refs": refs,
                },
                clock=self.deps.clock,
                scrubber=self.deps.scrubber,
            )
            row = tx.fetchone(
                "SELECT sandbox_id FROM sessions WHERE session_id = ?;", (ctx.session_id,)
            )
            cleared_sbx = (
                str(row["sandbox_id"]) if (row is not None and row["sandbox_id"]) else None
            )
            payload: dict[str, JsonValue] = {
                "proposal_id": prop.proposal_id,
                "status": "waiting_proposal",
            }
            _persist_tool_result_in_tx(
                tx,
                ctx=ctx,
                tool_name=self._name,
                result_payload=payload,
                clock=self.deps.clock,
                scrubber=self.deps.scrubber,
            )
            updated = tx.execute(
                "UPDATE sessions SET status = 'waiting_proposal', lease_holder = NULL, "
                "lease_expires_at = NULL, sandbox_id = NULL, sandbox_created_at = NULL, "
                "updated_at = ? "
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
            payload=payload,
            provenance="internal_workspace",
            status="already_persisted",
            yield_kind="proposal",
            yield_proposal_id=prop.proposal_id,
        )
