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
from sourdough.foundation.clock import format_utc, parse_utc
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
    from collections.abc import Callable, Mapping, Sequence

    from sourdough.company.tools.base import CompanyToolDependencies
    from sourdough.foundation.types import FindingKind, JsonObject, JsonValue
    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle

_VALID_FINDING_KINDS = frozenset({"opportunity", "risk", "assumption_challenge", "anomaly"})
_VALID_STOP_KINDS = frozenset(
    {"financial_spend", "irreversible_external", "authority_expansion", "unresolvable_deadlock"}
)
_VALID_FORK_KINDS = frozenset({"charter_conflict", "irreversible_commitment"})
_EPOCH_START_ISO = "1970-01-01T00:00:00.000000Z"
_TRACE_SOURCE_ALIASES: dict[str, str] = {
    **dict.fromkeys(("task", "tasks"), "tasks"),
    **dict.fromkeys(("proposal", "proposals"), "proposals"),
    **dict.fromkeys(("external_action", "external_actions"), "external_actions"),
    **dict.fromkeys(("finding", "findings"), "findings"),
    **dict.fromkeys(("steering", "steering_note", "steering_notes"), "steering_notes"),
}
_CURSOR_PARAM_KEYS: dict[str, str] = {
    "tasks": "tasks_after",
    "proposals": "proposals_after",
    "external_actions": "external_actions_after",
    "findings": "findings_after",
    "steering_notes": "steering_after",
}
_TWO_KEY_SPECS: tuple[tuple[str, str, tuple[str, ...], str, str, str], ...] = (
    (
        "tasks",
        (
            "SELECT t.task_id, t.title, t.status, t.rollback_ref, t.reverted_at, t.revert_reason, "
            "t.human_interventions_count, t.completed_at, t.updated_at, "
            "COALESCE(t.reverted_at, t.completed_at) AS outcome_at "
            "FROM tasks t LEFT JOIN triggers tr ON tr.trigger_id = t.trigger_id"
        ),
        ("t.title", "t.revert_reason"),
        "COALESCE(t.reverted_at, t.completed_at)",
        "outcome_at",
        "t.task_id",
    ),
    (
        "proposals",
        (
            "SELECT proposal_id, stop_kind, status, summary, resolution_note, "
            "resolved_at FROM proposals"
        ),
        ("summary", "resolution_note"),
        "resolved_at",
        "resolved_at",
        "proposal_id",
    ),
    (
        "external_actions",
        (
            "SELECT ea.external_action_id, ea.action_risk, ea.status, ea.upstream_ref, "
            "ea.reconciled_at FROM external_actions ea "
            "JOIN sessions s ON s.session_id = ea.session_id"
        ),
        ("ea.action_risk", "ea.status", "ea.upstream_ref"),
        "ea.reconciled_at",
        "reconciled_at",
        "ea.external_action_id",
    ),
    (
        "findings",
        "SELECT finding_id, kind, title, status, resolution_note, resolved_at FROM findings",
        ("title", "resolution_note"),
        "resolved_at",
        "resolved_at",
        "finding_id",
    ),
)


def _require_standard_scope(ctx: ToolContext, code: str, action: str) -> None:
    if ctx.isolation_scope != "standard":
        raise AuthorizationError(code, f"Isolation scope '{ctx.isolation_scope}' cannot {action}.")


def _count_rows(tx: SqlWriteHandle, sql: str, params: tuple[str, ...] = ()) -> int:
    row = tx.fetchone(sql, params)
    return int(row["c"] or 0) if row is not None else 0


def _escape_sql_like(needle: str) -> str:
    return "%" + needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


@dataclass(frozen=True, slots=True)
class _TraceFilters:
    source: str | None = None
    finding_kind: str | None = None
    proposal_stop_kind: str | None = None
    has_resolution_note: bool | None = None
    query_like: str | None = None

    @property
    def is_active(self) -> bool:
        return self.has_resolution_note is not None or any(
            (self.source, self.finding_kind, self.proposal_stop_kind, self.query_like)
        )

    def includes_source(self, name: str) -> bool:
        if self.source is not None and self.source != name:
            return False
        if self.finding_kind is not None and name != "findings":
            return False
        if self.proposal_stop_kind is not None and name != "proposals":
            return False
        return not (self.has_resolution_note is not None and name not in {"proposals", "findings"})


def _parse_trace_filters(arguments: JsonObject) -> _TraceFilters:
    raw_kind = opt_str_arg(arguments, "kind")
    src = f_kind = p_stop = None
    if raw_kind is not None:
        if raw_kind in _TRACE_SOURCE_ALIASES:
            src = _TRACE_SOURCE_ALIASES[raw_kind]
        elif raw_kind in _VALID_FINDING_KINDS:
            f_kind = raw_kind
        elif raw_kind in _VALID_STOP_KINDS:
            p_stop = raw_kind
        else:
            raise ValidationError(
                "invalid_trace_kind", f"Unsupported trace_query kind: {raw_kind!r}"
            )
    raw_note = arguments.get("has_resolution_note")
    if raw_note is not None and not isinstance(raw_note, bool):
        raise ValidationError("invalid_has_resolution_note", "has_resolution_note must be bool.")
    raw_q = opt_str_arg(arguments, "query")
    return _TraceFilters(
        source=src,
        finding_kind=f_kind,
        proposal_stop_kind=p_stop,
        has_resolution_note=raw_note,
        query_like=_escape_sql_like(raw_q.lower()) if raw_q is not None else None,
    )


def _find_persisted_outcome_in_tx(
    tx: SqlWriteHandle, *, ctx: ToolContext, tool_name: str
) -> ToolOutcome | None:
    row = tx.fetchone(
        "SELECT payload_json FROM session_events "
        "WHERE session_id = ? AND event_type = 'tool_result' "
        "AND json_extract(payload_json, '$.tool_call_id') = ? "
        "AND json_extract(payload_json, '$.tool_name') = ? "
        "ORDER BY event_seq DESC LIMIT 1;",
        (ctx.session_id, ctx.tool_call_id, tool_name),
    )
    if row is None:
        return None
    parsed = json.loads(str(row["payload_json"]))
    if isinstance(parsed, dict) and isinstance(parsed.get("result"), dict):
        return ToolOutcome(
            payload=cast("dict[str, JsonValue]", parsed["result"]),
            provenance="internal_workspace",
            status="already_persisted",
        )
    return None


def _prepare_tool_result_event(
    deps: CompanyToolDependencies,
    *,
    ctx: ToolContext,
    tool_name: str,
    result_payload: Mapping[str, JsonValue],
) -> tuple[dict[str, JsonValue], str | None]:
    ev: dict[str, JsonValue] = {
        "tool_call_id": ctx.tool_call_id,
        "tool_name": tool_name,
        "status": "ok",
        "result": dict(result_payload),
    }
    encoded = deps.scrubber.scrub_text(json.dumps(ev, sort_keys=True)).encode("utf-8")
    if len(encoded) <= deps.config.max_inline_tool_result_bytes:
        return ev, None
    meta = deps.blob_store.put(
        deps.company_id,
        encoded,
        tier="ephemeral",
        content_type="application/json",
        provenance="internal_workspace",
        created_at=format_utc(deps.clock.now_utc()),
        max_blob_bytes=deps.config.max_blob_bytes,
        max_company_blob_bytes=deps.config.max_company_blob_bytes,
    )
    return (
        {
            "tool_call_id": ctx.tool_call_id,
            "tool_name": tool_name,
            "status": "ok",
            "truncated_preview": encoded[:1024].decode("utf-8", errors="ignore"),
            "blob_ref": meta.blob_id,
        },
        meta.blob_id,
    )


def _persist_tool_result_in_tx(
    tx: SqlWriteHandle,
    deps: CompanyToolDependencies,
    *,
    ctx: ToolContext,
    tool_name: str,
    result_payload: Mapping[str, JsonValue],
    pre_built_event: tuple[dict[str, JsonValue], str | None] | None = None,
) -> None:
    payload, blob_ref = pre_built_event or (
        {
            "tool_call_id": ctx.tool_call_id,
            "tool_name": tool_name,
            "status": "ok",
            "result": dict(result_payload),
        },
        None,
    )
    append_session_event(
        tx,
        session_id=ctx.session_id,
        event_type="tool_result",
        provenance="internal_workspace",
        payload=payload,
        clock=deps.clock,
        expected_lease_epoch=ctx.lease_epoch,
        require_running=True,
        blob_ref=blob_ref,
        scrubber=deps.scrubber,
    )


def _run_atomic_tool(
    deps: CompanyToolDependencies,
    *,
    ctx: ToolContext,
    tool_name: str,
    mutate: Callable[[SqlWriteHandle], dict[str, JsonValue]],
) -> ToolOutcome:
    with deps.db.write_tx() as tx:
        assert_live_session_lease(tx, ctx, clock=deps.clock)
        replayed = _find_persisted_outcome_in_tx(tx, ctx=ctx, tool_name=tool_name)
        if replayed is not None:
            return replayed
        payload = mutate(tx)
        _persist_tool_result_in_tx(tx, deps, ctx=ctx, tool_name=tool_name, result_payload=payload)
    return ToolOutcome(payload=payload, provenance="internal_workspace", status="already_persisted")


class TriggerScheduleTimerTool(BaseCompanyTool):
    """Schedule a bounded one-shot future `timer` trigger owned by the acting agent."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Validate timestamp and agent/session quotas, then atomically create timer + result."""
        _require_standard_scope(ctx, "trigger_schedule_scope_denied", "schedule timers")
        fire_at = str_arg(arguments, "fire_at")
        title = self.deps.scrubber.scrub_text(str_arg(arguments, "title", "Scheduled follow-up"))
        desc = self.deps.scrubber.scrub_text(str_arg(arguments, "description", ""))
        now = self.deps.clock.now_utc()
        try:
            fire_dt = parse_utc(fire_at)
        except ValueError as exc:
            raise ValidationError(
                "invalid_timer_timestamp", f"Timer fire_at must be valid RFC 3339: {fire_at!r}"
            ) from exc
        if fire_dt < now + timedelta(seconds=self.deps.config.min_timer_delay_seconds):
            raise ValidationError(
                "timer_too_soon", "Timer fire_at is below min_timer_delay_seconds."
            )
        canonical_fire_at = format_utc(fire_dt)

        def _mutate(tx: SqlWriteHandle) -> dict[str, JsonValue]:
            active_cnt = _count_rows(
                tx,
                "SELECT COUNT(*) AS c FROM triggers "
                "WHERE owner_agent_id = ? AND kind = 'timer' AND status = 'active';",
                (ctx.agent_id,),
            )
            if active_cnt >= self.deps.config.max_active_timers_per_agent:
                raise ConflictError("max_active_timers", "Active timer quota reached for agent.")
            ses_cnt = _count_rows(
                tx,
                "SELECT COUNT(*) AS c FROM triggers WHERE kind = 'timer' "
                "AND json_extract(spec_json, '$.scheduled_by_session_id') = ?;",
                (ctx.session_id,),
            )
            if ses_cnt >= self.deps.config.max_timers_scheduled_per_session:
                raise ConflictError("max_session_timers", "Per-session timer quota reached.")
            spec: dict[str, object] = {
                "title": title,
                "description": desc,
                "scheduled_by_session_id": ctx.session_id,
            }
            if session_has_untrusted_external(tx, ctx.session_id):
                spec["initial_prompt_provenance"] = "untrusted_external"
            trig = create_trigger(
                tx,
                owner_agent_id=ctx.agent_id,
                kind="timer",
                spec=spec,
                next_fire_at=canonical_fire_at,
                clock=self.deps.clock,
            )
            return {"trigger_id": trig.trigger_id, "next_fire_at": trig.next_fire_at}

        return _run_atomic_tool(self.deps, ctx=ctx, tool_name=self._name, mutate=_mutate)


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
        """Validate ownership & live lease, then atomically update trigger pace + result."""
        _require_standard_scope(ctx, "trigger_update_scope_denied", "update triggers")
        tid = str_arg(arguments, "trigger_id").strip()
        if not tid:
            raise ValidationError("invalid_trigger_id", "trigger_update requires trigger_id.")
        pace = arguments.get("pace_limits")
        if pace is not None and not isinstance(pace, dict):
            raise ValidationError("invalid_pace_limits", "pace_limits must be an object.")

        def _mutate(tx: SqlWriteHandle) -> dict[str, JsonValue]:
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
            return {"trigger_id": updated.trigger_id, "version": updated.version}

        return _run_atomic_tool(self.deps, ctx=ctx, tool_name=self._name, mutate=_mutate)


class TriggerCancelTool(BaseCompanyTool):
    """Cancel an agent-owned one-shot `timer` trigger."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Verify live lease & timer ownership, then atomically cancel timer + persist result."""
        _require_standard_scope(ctx, "trigger_cancel_scope_denied", "cancel timers")
        tid = str_arg(arguments, "trigger_id").strip()
        if not tid:
            raise ValidationError("invalid_trigger_id", "trigger_cancel requires trigger_id.")

        def _mutate(tx: SqlWriteHandle) -> dict[str, JsonValue]:
            cur = get_trigger(tx, tid)
            if cur.owner_agent_id != ctx.agent_id or cur.kind != "timer":
                raise AuthorizationError(
                    "cannot_cancel_trigger", "Agents may only cancel own timers."
                )
            res = cancel_trigger(tx, trigger_id=tid, clock=self.deps.clock)
            return {"trigger_id": res.trigger_id, "status": res.status}

        return _run_atomic_tool(self.deps, ctx=ctx, tool_name=self._name, mutate=_mutate)


def _parse_done_cursor(raw: str | None) -> str | None:
    if raw is None or not raw.startswith("done|"):
        return None
    ts = raw[5:]
    try:
        return format_utc(parse_utc(ts))
    except ValueError as exc:
        raise ValidationError("invalid_trace_cursor", f"Invalid done cursor: {raw!r}") from exc


def _split_composite_cursor(raw: str | None) -> tuple[str, str] | None:
    if raw is None:
        return None
    ts, sep, eid = raw.partition("|")
    if not sep or not ts or not eid:
        raise ValidationError("invalid_trace_cursor", f"Malformed composite cursor: {raw!r}")
    try:
        return format_utc(parse_utc(ts)), eid
    except ValueError as exc:
        raise ValidationError("invalid_trace_cursor", f"Invalid cursor timestamp: {raw!r}") from exc


def _split_steering_cursor(raw: str | None) -> tuple[str, str, int] | None:
    if raw is None:
        return None
    parts = raw.split("|")
    if len(parts) != 3 or not parts[0] or not parts[1]:
        raise ValidationError("invalid_trace_cursor", f"Malformed steering cursor: {raw!r}")
    try:
        return format_utc(parse_utc(parts[0])), parts[1], int(parts[2])
    except ValueError as exc:
        raise ValidationError("invalid_trace_cursor", f"Invalid steering cursor: {raw!r}") from exc


@dataclass(frozen=True, slots=True)
class _TraceSlice:
    rows: list[dict[str, object]]
    has_more: bool
    next_cursor: str | None
    watermark: str | None


def _empty_slice(until: str) -> _TraceSlice:
    return _TraceSlice(rows=[], has_more=False, next_cursor=None, watermark=until)


def _build_slice(
    raw_rows: Sequence[Mapping[str, object]],
    *,
    limit: int,
    ts_key: str,
    cursor_keys: tuple[str, ...],
    until: str,
) -> _TraceSlice:
    has_more = len(raw_rows) > limit
    rows = [dict(r) for r in raw_rows[:limit]]
    next_cursor = "|".join(str(rows[-1][k]) for k in cursor_keys) if (has_more and rows) else None
    wm: str | None = until if not has_more else None
    if has_more and rows:
        next_ts = str(raw_rows[limit][ts_key])
        wm = next((str(r[ts_key]) for r in reversed(rows) if str(r[ts_key]) < next_ts), None)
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
        win = f"(({ts_col} > ? OR ({ts_col} = ? AND {id_col} > ?)) AND {ts_col} <= ?)"
        params = (*extra_params, cursor[0], cursor[0], cursor[1], until)
    else:
        win = f"{ts_col} > ? AND {ts_col} <= ?"
        params = (*extra_params, since, until)
    sql = f"{select_from} WHERE {prefix}{win} ORDER BY {ts_col} ASC, {id_col} ASC;"
    return ro.fetch_bounded(sql, params, max_rows=limit + 1).items


def _fetch_steering_source(
    ro: SqlReadHandle,
    *,
    agent_id: str,
    cursor: tuple[str, str, int] | None,
    since: str,
    until: str,
    limit: int,
    query_like: str | None = None,
) -> Sequence[Mapping[str, object]]:
    base = (
        "SELECT se.session_id, se.event_seq, se.payload_json, se.created_at "
        "FROM session_events se JOIN sessions s ON s.session_id = se.session_id "
        "WHERE s.agent_id = ? AND se.event_type = 'turn_input' "
        "AND se.provenance = 'human_judgment' "
    )
    extra_sql = "AND lower(se.payload_json) LIKE ? ESCAPE '\\' " if query_like is not None else ""
    extra_p: tuple[str, ...] = (query_like,) if query_like is not None else ()
    if cursor is not None:
        win = (
            "AND ((se.created_at > ? OR (se.created_at = ? AND "
            "(se.session_id > ? OR (se.session_id = ? AND se.event_seq > ?)))) "
            "AND se.created_at <= ?) "
        )
        params: tuple[str | int, ...] = (
            agent_id,
            *extra_p,
            cursor[0],
            cursor[0],
            cursor[1],
            cursor[1],
            cursor[2],
            until,
        )
    else:
        win = "AND se.created_at > ? AND se.created_at <= ? "
        params = (agent_id, *extra_p, since, until)
    sql = f"{base}{extra_sql}{win}ORDER BY se.created_at ASC, se.session_id ASC, se.event_seq ASC;"
    return ro.fetch_bounded(sql, params, max_rows=limit + 1).items


def _build_filter_clause(
    *,
    base_clauses: list[str],
    base_params: list[str],
    query_cols: Sequence[str],
    query_like: str | None,
) -> tuple[str, tuple[str, ...]]:
    clauses, params = list(base_clauses), list(base_params)
    if query_like is not None and query_cols:
        likes = " OR ".join(f"lower(COALESCE({c}, '')) LIKE ? ESCAPE '\\'" for c in query_cols)
        clauses.append(f"({likes})")
        params.extend([query_like] * len(query_cols))
    return " AND ".join(clauses), tuple(params)


_TASK_OUTCOME_WHERE = (
    "t.owner_agent_id = ? AND (t.completed_at IS NOT NULL OR t.reverted_at IS NOT NULL) "
    "AND (t.reverted_at IS NOT NULL OR (t.learning_context_json IS NULL "
    "AND (tr.trigger_id IS NULL OR tr.owner_agent_id <> ? "
    "OR json_extract(tr.spec_json, '$.task_template') IS NOT 'learning')))"
)


class TraceQueryTool(BaseCompanyTool):
    """Lossless cursor-paginated outcome & precedent harvest across all 5 learning sources."""

    def _extra_filters_for(
        self, name: str, *, agent_id: str, filters: _TraceFilters
    ) -> tuple[list[str], list[str]]:
        if name == "tasks":
            return [_TASK_OUTCOME_WHERE], [agent_id, agent_id]
        if name == "external_actions":
            return ["s.agent_id = ?"], [agent_id]
        clauses: list[str] = []
        params: list[str] = []
        if name == "proposals" and filters.proposal_stop_kind:
            clauses, params = ["stop_kind = ?"], [filters.proposal_stop_kind]
        elif name == "findings" and filters.finding_kind:
            clauses, params = ["kind = ?"], [filters.finding_kind]
        if name in {"proposals", "findings"}:
            if filters.has_resolution_note is True:
                clauses.append("resolution_note IS NOT NULL AND length(trim(resolution_note)) > 0")
            elif filters.has_resolution_note is False:
                clauses.append("(resolution_note IS NULL OR length(trim(resolution_note)) = 0)")
        return clauses, params

    def _query_all_sources(
        self,
        *,
        ctx: ToolContext,
        since: str,
        until: str,
        limit: int,
        cursors: Mapping[str, str | None],
        filters: _TraceFilters,
    ) -> dict[str, _TraceSlice]:
        slices: dict[str, _TraceSlice] = {}
        with self.deps.db.read_conn() as ro:
            for name, select_from, q_cols, ts_col, ts_k, id_col in _TWO_KEY_SPECS:
                done_ts = _parse_done_cursor(cursors[name])
                if not filters.includes_source(name) or (done_ts is not None and done_ts >= until):
                    slices[name] = _empty_slice(until)
                    continue
                cur = None if done_ts is not None else _split_composite_cursor(cursors[name])
                base_c, base_p = self._extra_filters_for(
                    name, agent_id=ctx.agent_id, filters=filters
                )
                where, params = _build_filter_clause(
                    base_clauses=base_c,
                    base_params=base_p,
                    query_cols=q_cols,
                    query_like=filters.query_like,
                )
                raw = _fetch_two_key_source(
                    ro,
                    select_from=select_from,
                    extra_where=where,
                    extra_params=params,
                    ts_col=ts_col,
                    id_col=id_col,
                    cursor=cur,
                    since=done_ts or since,
                    until=until,
                    limit=limit,
                )
                id_k = id_col.split(".")[-1]
                slices[name] = _build_slice(
                    raw, limit=limit, ts_key=ts_k, cursor_keys=(ts_k, id_k), until=until
                )
            st_done = _parse_done_cursor(cursors["steering_notes"])
            if not filters.includes_source("steering_notes") or (
                st_done is not None and st_done >= until
            ):
                slices["steering_notes"] = _empty_slice(until)
            else:
                steer_raw = _fetch_steering_source(
                    ro,
                    agent_id=ctx.agent_id,
                    cursor=None
                    if st_done is not None
                    else _split_steering_cursor(cursors["steering_notes"]),
                    since=st_done or since,
                    until=until,
                    limit=limit,
                    query_like=filters.query_like,
                )
                slices["steering_notes"] = _build_slice(
                    steer_raw,
                    limit=limit,
                    ts_key="created_at",
                    cursor_keys=("created_at", "session_id", "event_seq"),
                    until=until,
                )
        return slices

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Query all 5 outcome sources cleanly by composite cursor with contiguous tracking."""
        assert_workspace_readable(ctx)
        raw_since = str_arg(arguments, "since", _EPOCH_START_ISO)
        raw_until = str_arg(arguments, "until", format_utc(self.deps.clock.now_utc()))
        try:
            since, until = format_utc(parse_utc(raw_since)), format_utc(parse_utc(raw_until))
        except ValueError as exc:
            raise ValidationError(
                "invalid_trace_window", "since and until must be valid RFC 3339 timestamps."
            ) from exc
        if until < since:
            raise ValidationError(
                "invalid_trace_window", "until must be greater than or equal to since."
            )
        limit = max(1, min(int_arg(arguments, "limit", 50), 200))
        filters = _parse_trace_filters(arguments)
        cursors = {k: opt_str_arg(arguments, a) for k, a in _CURSOR_PARAM_KEYS.items()}
        slices = self._query_all_sources(
            ctx=ctx, since=since, until=until, limit=limit, cursors=cursors, filters=filters
        )
        has_more = any(s.has_more for s in slices.values())
        wms = [s.watermark for s in slices.values()]
        min_wm = min(w for w in wms if w is not None) if all(w is not None for w in wms) else None
        advance_wm = None if filters.is_active else (min_wm if has_more else until)
        done_marker = f"done|{until}"
        next_cursors = (
            {k: s.next_cursor or done_marker for k, s in slices.items()} if has_more else {}
        )
        result_payload: dict[str, JsonValue] = {
            **{k: [cast("JsonValue", r) for r in s.rows] for k, s in slices.items()},
            "window_end_at": until,
            "harvested_until": advance_wm,
            "has_more": has_more,
            **{f"has_more_{k}": s.has_more for k, s in slices.items()},
            **{f"next_{a}": next_cursors.get(k) for k, a in _CURSOR_PARAM_KEYS.items()},
        }
        persisted = (
            False
            if filters.is_active
            else self._record_learning_harvest_progress(
                ctx=ctx,
                since=since,
                cursors=cursors,
                next_cursors=next_cursors,
                harvested_until=advance_wm,
                harvest_complete=(not has_more),
                result_payload=result_payload,
            )
        )
        return ToolOutcome(
            payload=result_payload,
            provenance="internal_workspace",
            status="already_persisted" if persisted else "ok",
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
            elif expected_cursors.get(src) == raw_cursor:
                continue
            else:
                done_ts = _parse_done_cursor(raw_cursor)
                ts_part = done_ts if done_ts is not None else raw_cursor.split("|", 1)[0]
                if ts_part > baseline_wm:
                    return False
        return True

    def _load_eligible_learning_ctx(
        self,
        handle: SqlReadHandle | SqlWriteHandle,
        *,
        task_id: str,
        since: str,
        cursors: Mapping[str, str | None],
    ) -> dict[str, object] | None:
        row = handle.fetchone(
            "SELECT trigger_id, learning_context_json FROM tasks WHERE task_id = ?;",
            (task_id,),
        )
        if row is None or row["learning_context_json"] is None:
            return None
        lctx = json.loads(str(row["learning_context_json"]))
        if not isinstance(lctx, dict):
            return None
        prev_wm = str(lctx.get("harvested_watermark_at") or "")
        trigger_wm = _EPOCH_START_ISO
        if row["trigger_id"]:
            raw_wm = get_trigger(handle, str(row["trigger_id"])).spec.get("watermark_at")
            if isinstance(raw_wm, str) and raw_wm:
                trigger_wm = raw_wm
        raw_exp = lctx.get("next_cursors")
        if not self._is_contiguous_harvest(
            since=since,
            baseline_wm=prev_wm or trigger_wm,
            cursors=cursors,
            expected_cursors=raw_exp if isinstance(raw_exp, dict) else {},
        ):
            return None
        return lctx

    def _record_learning_harvest_progress(
        self,
        *,
        ctx: ToolContext,
        since: str,
        cursors: Mapping[str, str | None],
        next_cursors: Mapping[str, str],
        harvested_until: str | None,
        harvest_complete: bool,
        result_payload: Mapping[str, JsonValue],
    ) -> bool:
        with self.deps.db.read_conn() as ro:
            if (
                self._load_eligible_learning_ctx(
                    ro, task_id=ctx.task_id, since=since, cursors=cursors
                )
                is None
            ):
                return False
        pre_built = _prepare_tool_result_event(
            self.deps, ctx=ctx, tool_name=self._name, result_payload=result_payload
        )
        with self.deps.db.write_tx() as tx:
            lctx = self._load_eligible_learning_ctx(
                tx, task_id=ctx.task_id, since=since, cursors=cursors
            )
            if lctx is None:
                return False
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            prev_wm = str(lctx.get("harvested_watermark_at") or "")
            window_end = str(lctx["window_end_at"]) if lctx.get("window_end_at") else None
            if harvested_until is not None:
                clamped = min(harvested_until, window_end) if window_end else harvested_until
                if not prev_wm or clamped > prev_wm:
                    lctx["harvested_watermark_at"] = clamped
            lctx["next_cursors"] = dict(next_cursors)
            effective_wm = str(lctx.get("harvested_watermark_at") or "")
            reached = window_end is None or (bool(effective_wm) and effective_wm >= window_end)
            lctx["harvest_complete"] = bool(harvest_complete and reached)
            tx.execute(
                "UPDATE tasks SET learning_context_json = ?, updated_at = ? WHERE task_id = ?;",
                (
                    json.dumps(lctx, sort_keys=True),
                    format_utc(self.deps.clock.now_utc()),
                    ctx.task_id,
                ),
            )
            _persist_tool_result_in_tx(
                tx,
                self.deps,
                ctx=ctx,
                tool_name=self._name,
                result_payload=result_payload,
                pre_built_event=pre_built,
            )
            return True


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

        def _mutate(tx: SqlWriteHandle) -> dict[str, JsonValue]:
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
            return {"finding_id": fnd.finding_id, "kind": fnd.kind}

        return _run_atomic_tool(self.deps, ctx=ctx, tool_name=self._name, mutate=_mutate)


def _nonempty_str_list(arguments: JsonObject, key: str) -> list[str] | None:
    raw = arguments.get(key)
    if not isinstance(raw, list):
        return None
    items = [v.strip() for v in raw if isinstance(v, str) and v.strip()]
    return items if len(items) == len(raw) else None


def _validate_strategic_fork_args(
    arguments: JsonObject,
) -> tuple[str, str, list[str], str, list[str]]:
    summary = str_arg(arguments, "summary").strip()
    if not summary:
        raise ValidationError("invalid_proposal_summary", "proposal_request requires summary.")
    fork_kind = str_arg(arguments, "fork_kind").strip()
    if fork_kind not in _VALID_FORK_KINDS:
        raise ValidationError(
            "invalid_fork_kind", f"fork_kind must be one of {sorted(_VALID_FORK_KINDS)}."
        )
    opts = _nonempty_str_list(arguments, "options")
    if opts is None or len(set(opts)) < 2:
        raise ValidationError(
            "invalid_proposal_options",
            "proposal_request requires at least 2 distinct non-empty string options.",
        )
    rec = str_arg(arguments, "recommended_option").strip()
    if not rec or rec not in opts:
        raise ValidationError(
            "invalid_recommended_option", "recommended_option must match one of options."
        )
    refs = _nonempty_str_list(arguments, "evidence_refs")
    if not refs:
        raise ValidationError(
            "invalid_evidence_refs", "proposal_request requires non-empty string evidence_refs."
        )
    return summary, fork_kind, opts, rec, refs


class ProposalRequestTool(BaseCompanyTool):
    """Open a bounded `strategic_choice` owner Proposal strictly for Charter-level forks."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Validate fork payload, enforce caps & lease, park session idle, and drop sandbox."""
        _require_standard_scope(ctx, "proposal_request_scope_denied", "open strategic proposals")
        summary, fork_kind, options, recommended, refs = _validate_strategic_fork_args(arguments)
        now_iso = format_utc(self.deps.clock.now_utc())
        cleared_sbx: str | None = None
        with self.deps.db.write_tx() as tx:
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            task_cnt = _count_rows(
                tx,
                "SELECT COUNT(*) AS c FROM proposals "
                "WHERE task_id = ? AND action_kind = 'strategic_choice';",
                (ctx.task_id,),
            )
            if task_cnt >= self.deps.config.max_strategic_choice_per_task:
                raise ConflictError(
                    "strategic_choice_limit", "Task strategic_choice limit reached."
                )
            pend_cnt = _count_rows(
                tx,
                "SELECT COUNT(*) AS c FROM proposals "
                "WHERE status = 'pending' AND action_kind = 'strategic_choice';",
            )
            if pend_cnt >= self.deps.config.max_pending_strategic_choices_per_company:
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
                tx, self.deps, ctx=ctx, tool_name=self._name, result_payload=payload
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
