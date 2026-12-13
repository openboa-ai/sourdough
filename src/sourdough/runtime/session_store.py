"""L3 durable `sessions` & append-only `session_events` storage primitives."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt
from pydantic import ValidationError as PydanticValidationError

from sourdough.foundation.clock import Clock, format_utc, normalize_utc_str
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from sourdough.foundation.ids import new_id
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import (
    CoverageResult,
    IsolationScope,
    PriorityLane,
    Provenance,
    SessionEventType,
    SessionStatus,
)
from sourdough.runtime.continuity_store import (
    is_sandbox_export_call,
    retire_session_exports,
    settle_task_publication_for_call,
)
from sourdough.security.audit import serialize_scrubbed_json

SessionInputKind = Literal["direct", "trigger_batch", "carried_forward", "assignment_edit"]

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from sourdough.foundation.ids import EntityKind
    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle


@dataclass(frozen=True, slots=True)
class SessionRecord:
    """Authoritative row from SQLite `sessions`."""

    session_id: str
    task_id: str
    agent_id: str
    parent_session_id: str | None
    priority_lane: PriorityLane
    depth: int
    isolation_scope: IsolationScope
    fresh_context: bool
    model_override: str | None
    limits_json: str | None
    status: SessionStatus
    wait_spec_json: str | None
    wait_expires_at: str | None
    not_before_at: str | None
    sandbox_id: str | None
    sandbox_created_at: str | None
    lease_holder: str | None
    lease_epoch: int
    lease_expires_at: str | None
    last_event_seq: int
    turn_count: int
    active_duration_ms: int
    input_tokens: int
    output_tokens: int
    cost_micros: int
    active_reservation_micros: int
    active_reservation_window_date: str | None
    active_reservation_call_id: str | None
    created_at: str
    updated_at: str
    ended_at: str | None


@dataclass(frozen=True, slots=True)
class SessionEventRecord:
    """One immutable row from append-only `session_events`."""

    session_id: str
    event_seq: int
    event_type: SessionEventType
    provenance: Provenance
    payload_json: str
    provider_opaque_json: str | None
    blob_ref: str | None
    cost_micros: int
    created_at: str
    input_kind: SessionInputKind | None = None
    turn_start_event_seq: int | None = None
    workspace_sha: str | None = None


class _SessionLimitsCodec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    max_turns: StrictInt | None = Field(default=None, ge=1)
    max_cost_micros: StrictInt | None = Field(default=None, ge=0)
    max_duration_ms: StrictInt | None = Field(default=None, ge=1)
    output_schema: dict[str, object] | None = None


def _encode_session_limits(limits: Mapping[str, object] | None) -> str | None:
    if limits is None:
        return None
    try:
        validated = _SessionLimitsCodec.model_validate(dict(limits))
    except PydanticValidationError as exc:
        raise ValidationError(
            "invalid_session_limits",
            "Session limits contain unsupported or invalid values.",
        ) from exc
    return validated.model_dump_json(exclude_none=True)


def create_session(
    tx: SqlWriteHandle,
    *,
    task_id: str,
    agent_id: str,
    priority_lane: PriorityLane,
    isolation_scope: IsolationScope = "standard",
    parent_session_id: str | None = None,
    depth: int = 0,
    fresh_context: bool = False,
    model_override: str | None = None,
    limits: Mapping[str, object] | None = None,
    not_before_at: str | None = None,
    clock: Clock,
    id_generator: Callable[[EntityKind], str] = new_id,
) -> SessionRecord:
    """Enqueue a new durable `Session` row inside `tx`."""
    if parent_session_id is not None:
        if isolation_scope == "standard":
            raise ValidationError(
                "invalid_child_isolation_scope",
                "Child sessions must run in 'read_only' or 'workspace_blind' isolation scope.",
            )
        parent_row = tx.fetchone(
            "SELECT task_id, priority_lane, isolation_scope, depth "
            "FROM sessions WHERE session_id = ?;",
            (parent_session_id,),
        )
        if parent_row is None:
            raise NotFoundError(
                "parent_session_not_found",
                f"Parent session '{parent_session_id}' not found.",
            )
        if str(parent_row["task_id"]) != task_id:
            raise ValidationError(
                "child_task_mismatch",
                "Child session must inherit its parent session's task_id.",
            )
        if int(parent_row["priority_lane"] or 0) != priority_lane:
            raise ValidationError(
                "child_priority_mismatch",
                "Child session must inherit its parent session's priority_lane.",
            )
        if depth != int(parent_row["depth"] or 0) + 1:
            raise ValidationError(
                "child_depth_mismatch",
                "Child session depth must equal parent depth + 1.",
            )
        if (
            str(parent_row["isolation_scope"]) == "workspace_blind"
            and isolation_scope != "workspace_blind"
        ):
            raise AuthorizationError(
                "monotonic_isolation_violation",
                "A 'workspace_blind' session may only spawn 'workspace_blind' child sessions.",
            )
    session_id = id_generator("session")
    now_iso = format_utc(clock.now_utc())
    limits_json = _encode_session_limits(limits)
    norm_not_before: str | None = None
    if not_before_at is not None:
        try:
            norm_not_before = normalize_utc_str(not_before_at)
        except ValueError as exc:
            raise ValidationError(
                "invalid_timestamp", "not_before_at must be a valid RFC 3339 timestamp."
            ) from exc
    tx.execute(
        "INSERT INTO sessions ("
        "session_id, task_id, agent_id, parent_session_id, priority_lane, depth, "
        "isolation_scope, fresh_context, model_override, limits_json, status, not_before_at, "
        "created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?);",
        (
            session_id,
            task_id,
            agent_id,
            parent_session_id,
            priority_lane,
            depth,
            isolation_scope,
            1 if fresh_context else 0,
            model_override,
            limits_json,
            norm_not_before,
            now_iso,
            now_iso,
        ),
    )
    return get_session(tx, session_id)


def get_session(handle: SqlReadHandle | SqlWriteHandle, session_id: str) -> SessionRecord:
    """Fetch a `Session` by ID."""
    row = handle.fetchone("SELECT * FROM sessions WHERE session_id = ?;", (session_id,))
    if row is None:
        raise NotFoundError("session_not_found", f"Session '{session_id}' not found.")
    return _row_to_session(row)


def list_sessions(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    task_id: str | None = None,
    status: SessionStatus | None = None,
    limit: int = 100,
) -> CoverageResult[SessionRecord]:
    """List sessions newest-first with optional filters and honest coverage reporting."""
    clauses: list[str] = []
    params: list[str | int] = []
    if task_id is not None:
        clauses.append("task_id = ?")
        params.append(task_id)
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    bounded = max(1, min(limit, 500))
    page = handle.fetch_bounded(
        f"SELECT * FROM sessions {where}ORDER BY created_at DESC, session_id DESC;",
        tuple(params),
        max_rows=bounded,
    )
    return CoverageResult(
        items=tuple(_row_to_session(r) for r in page.items),
        has_more=page.has_more,
        coverage_complete=page.coverage_complete,
    )


def _bump_session_event_seq(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    now_iso: str,
    expected_lease_epoch: int | None,
    require_running: bool,
) -> int:
    if expected_lease_epoch is not None and require_running:
        updated = tx.execute(
            "UPDATE sessions SET last_event_seq = last_event_seq + 1, updated_at = ? "
            "WHERE session_id = ? AND status = 'running' AND lease_epoch = ?;",
            (now_iso, session_id, expected_lease_epoch),
        )
        if updated != 1:
            raise ConflictError(
                "session_lease_lost",
                f"Session '{session_id}' lease epoch {expected_lease_epoch} is no longer active.",
            )
    elif expected_lease_epoch is not None:
        updated = tx.execute(
            "UPDATE sessions SET last_event_seq = last_event_seq + 1, updated_at = ? "
            "WHERE session_id = ? AND lease_epoch = ?;",
            (now_iso, session_id, expected_lease_epoch),
        )
        if updated != 1:
            raise ConflictError("session_lease_lost", f"Session '{session_id}' lease mismatch.")
    elif require_running:
        updated = tx.execute(
            "UPDATE sessions SET last_event_seq = last_event_seq + 1, updated_at = ? "
            "WHERE session_id = ? AND status = 'running';",
            (now_iso, session_id),
        )
        if updated != 1:
            raise ConflictError(
                "session_not_running", f"Session '{session_id}' is not currently running."
            )
    else:
        updated = tx.execute(
            "UPDATE sessions SET last_event_seq = last_event_seq + 1, updated_at = ? "
            "WHERE session_id = ?;",
            (now_iso, session_id),
        )
        if updated != 1:
            raise NotFoundError("session_not_found", f"Session '{session_id}' not found.")

    seq_row = tx.fetchone(
        "SELECT last_event_seq FROM sessions WHERE session_id = ?;", (session_id,)
    )
    return int(seq_row["last_event_seq"] or 1) if seq_row is not None else 1


def _llm_requests_sandbox_export(payload: Mapping[str, object]) -> bool:
    raw_calls = payload.get("tool_calls")
    if not isinstance(raw_calls, (list, tuple)):
        return False
    for call in raw_calls:
        if not isinstance(call, dict):
            continue
        name = call.get("name")
        args = call.get("arguments")
        if isinstance(name, str) and isinstance(args, dict) and is_sandbox_export_call(name, args):
            return True
    return False


def append_session_event(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    event_type: SessionEventType,
    provenance: Provenance,
    payload: Mapping[str, object],
    clock: Clock,
    expected_lease_epoch: int | None = None,
    require_running: bool = False,
    provider_opaque_json: str | None = None,
    blob_ref: str | None = None,
    cost_micros: int = 0,
    input_kind: SessionInputKind | None = None,
    turn_start_event_seq: int | None = None,
    workspace_sha: str | None = None,
    scrubber: SecretScrubber | None = None,
) -> SessionEventRecord:
    """Atomically bump `sessions.last_event_seq` and append one scrubbed event."""
    if isinstance(cost_micros, bool) or cost_micros < 0:
        raise ValidationError(
            "invalid_event_cost", "Session event cost_micros must be a non-negative integer."
        )
    resolved_input_kind: SessionInputKind | None = (
        (input_kind or "direct") if event_type == "turn_input" else input_kind
    )
    now_iso = format_utc(clock.now_utc())
    event_seq = _bump_session_event_seq(
        tx,
        session_id=session_id,
        now_iso=now_iso,
        expected_lease_epoch=expected_lease_epoch,
        require_running=require_running,
    )
    active_scrubber = scrubber or SecretScrubber()
    scrubbed_json = serialize_scrubbed_json(
        payload,
        scrubber=active_scrubber,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    tx.execute(
        "INSERT INTO session_events ("
        "session_id, event_seq, event_type, provenance, payload_json, "
        "provider_opaque_json, blob_ref, cost_micros, created_at, "
        "input_kind, turn_start_event_seq, workspace_sha"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
        (
            session_id,
            event_seq,
            event_type,
            provenance,
            scrubbed_json,
            provider_opaque_json,
            blob_ref,
            cost_micros,
            now_iso,
            resolved_input_kind,
            turn_start_event_seq,
            workspace_sha,
        ),
    )
    if event_type == "llm_output":
        settle_task_publication_for_call(tx, session_id=session_id)
        if _llm_requests_sandbox_export(payload):
            retire_session_exports(tx, session_id=session_id)
    elif event_type == "tool_result":
        raw_call_id = payload.get("tool_call_id")
        if isinstance(raw_call_id, str) and raw_call_id:
            settle_task_publication_for_call(tx, session_id=session_id, tool_call_id=raw_call_id)
    return SessionEventRecord(
        session_id=session_id,
        event_seq=event_seq,
        event_type=event_type,
        provenance=provenance,
        payload_json=scrubbed_json,
        provider_opaque_json=provider_opaque_json,
        blob_ref=blob_ref,
        cost_micros=cost_micros,
        created_at=now_iso,
        input_kind=resolved_input_kind,
        turn_start_event_seq=turn_start_event_seq,
        workspace_sha=workspace_sha,
    )


def list_session_events(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    session_id: str,
    after_seq: int = 0,
    limit: int = 500,
) -> CoverageResult[SessionEventRecord]:
    """List append-only `session_events` in ascending `event_seq` order with honest coverage."""
    bounded = max(1, min(limit, 2000))
    page = handle.fetch_bounded(
        "SELECT * FROM session_events WHERE session_id = ? AND event_seq > ? "
        "ORDER BY event_seq ASC;",
        (session_id, after_seq),
        max_rows=bounded,
    )
    return CoverageResult(
        items=tuple(_row_to_event(r) for r in page.items),
        has_more=page.has_more,
        coverage_complete=page.coverage_complete,
    )


def list_all_session_events(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    session_id: str,
    page_size: int = 500,
) -> tuple[SessionEventRecord, ...]:
    """Paginate through every durable event for `session_id` in strict ascending sequence."""
    out: list[SessionEventRecord] = []
    after_seq = 0
    step = max(1, min(page_size, 2000))
    while True:
        page = list_session_events(
            handle,
            session_id=session_id,
            after_seq=after_seq,
            limit=step,
        )
        if not page.items:
            break
        out.extend(page.items)
        if not page.has_more:
            break
        after_seq = page.items[-1].event_seq
    return tuple(out)


def session_has_untrusted_external(
    handle: SqlReadHandle | SqlWriteHandle,
    session_id: str,
) -> bool:
    """Return True iff `session_id` has ingested any `untrusted_external` event."""
    hit = handle.fetchone(
        "SELECT 1 AS h FROM session_events "
        "WHERE session_id = ? AND provenance = 'untrusted_external' LIMIT 1;",
        (session_id,),
    )
    return hit is not None


def task_has_untrusted_external(
    handle: SqlReadHandle | SqlWriteHandle,
    task_id: str,
) -> bool:
    """Return True iff any session belonging to `task_id` has ingested `untrusted_external`."""
    return any_task_has_untrusted_external(handle, (task_id,))


def any_task_has_untrusted_external(
    handle: SqlReadHandle | SqlWriteHandle,
    task_ids: tuple[str, ...],
) -> bool:
    """Check the provenance of one bounded page without a query per title."""
    if not task_ids:
        return False
    placeholders = ",".join("?" for _ in task_ids)
    hit = handle.fetchone(
        "SELECT 1 AS h FROM session_events se "
        "JOIN sessions s ON s.session_id = se.session_id "
        f"WHERE s.task_id IN ({placeholders}) AND se.provenance = 'untrusted_external' LIMIT 1;",
        task_ids,
    )
    return hit is not None


def _parse_isolation_scope(raw: str) -> IsolationScope:
    if raw == "read_only":
        return "read_only"
    if raw == "workspace_blind":
        return "workspace_blind"
    return "standard"


def _parse_session_status(raw: str) -> SessionStatus:
    if raw == "running":
        return "running"
    if raw == "waiting_proposal":
        return "waiting_proposal"
    if raw == "waiting_async":
        return "waiting_async"
    if raw == "completed":
        return "completed"
    if raw == "failed":
        return "failed"
    if raw == "cancelled":
        return "cancelled"
    return "queued"


_EVENT_TYPE_MAP: Mapping[str, SessionEventType] = MappingProxyType(
    {
        "turn_input": "turn_input",
        "llm_output": "llm_output",
        "tool_result": "tool_result",
        "compaction": "compaction",
        "proposal_resolution": "proposal_resolution",
        "merge_gate_receipt": "merge_gate_receipt",
        "review_attestation": "review_attestation",
        "skill_loaded": "skill_loaded",
        "finding": "finding",
        "system_notice": "system_notice",
    }
)


def _parse_event_type(raw: str) -> SessionEventType:
    return _EVENT_TYPE_MAP.get(raw, "turn_input")


def _parse_provenance(raw: str) -> Provenance:
    if raw == "trusted_charter":
        return "trusted_charter"
    if raw == "human_judgment":
        return "human_judgment"
    if raw == "untrusted_external":
        return "untrusted_external"
    return "internal_workspace"


def _row_to_session(row: Mapping[str, str | int | float | bytes | None]) -> SessionRecord:
    lane_raw = int(row["priority_lane"] or 2)
    lane: PriorityLane = 1 if lane_raw == 1 else (3 if lane_raw == 3 else 2)
    return SessionRecord(
        session_id=str(row["session_id"]),
        task_id=str(row["task_id"]),
        agent_id=str(row["agent_id"]),
        parent_session_id=(
            str(row["parent_session_id"]) if row["parent_session_id"] is not None else None
        ),
        priority_lane=lane,
        depth=int(row["depth"] or 0),
        isolation_scope=_parse_isolation_scope(str(row["isolation_scope"])),
        fresh_context=bool(row["fresh_context"]),
        model_override=str(row["model_override"]) if row["model_override"] is not None else None,
        limits_json=str(row["limits_json"]) if row["limits_json"] is not None else None,
        status=_parse_session_status(str(row["status"])),
        wait_spec_json=str(row["wait_spec_json"]) if row["wait_spec_json"] is not None else None,
        wait_expires_at=(
            str(row["wait_expires_at"]) if row["wait_expires_at"] is not None else None
        ),
        not_before_at=str(row["not_before_at"]) if row["not_before_at"] is not None else None,
        sandbox_id=str(row["sandbox_id"]) if row["sandbox_id"] is not None else None,
        sandbox_created_at=(
            str(row["sandbox_created_at"]) if row["sandbox_created_at"] is not None else None
        ),
        lease_holder=str(row["lease_holder"]) if row["lease_holder"] is not None else None,
        lease_epoch=int(row["lease_epoch"] or 0),
        lease_expires_at=(
            str(row["lease_expires_at"]) if row["lease_expires_at"] is not None else None
        ),
        last_event_seq=int(row["last_event_seq"] or 0),
        turn_count=int(row["turn_count"] or 0),
        active_duration_ms=int(row["active_duration_ms"] or 0),
        input_tokens=int(row["input_tokens"] or 0),
        output_tokens=int(row["output_tokens"] or 0),
        cost_micros=int(row["cost_micros"] or 0),
        active_reservation_micros=int(row["active_reservation_micros"] or 0),
        active_reservation_window_date=(
            str(row["active_reservation_window_date"])
            if row["active_reservation_window_date"] is not None
            else None
        ),
        active_reservation_call_id=(
            str(row["active_reservation_call_id"])
            if row["active_reservation_call_id"] is not None
            else None
        ),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        ended_at=str(row["ended_at"]) if row["ended_at"] is not None else None,
    )


_INPUT_KIND_MAP: Mapping[str, SessionInputKind] = MappingProxyType(
    {
        "direct": "direct",
        "trigger_batch": "trigger_batch",
        "carried_forward": "carried_forward",
        "assignment_edit": "assignment_edit",
    }
)


def _row_to_event(row: Mapping[str, str | int | float | bytes | None]) -> SessionEventRecord:
    raw_kind = row.get("input_kind")
    raw_turn_seq = row.get("turn_start_event_seq")
    raw_ws_sha = row.get("workspace_sha")
    return SessionEventRecord(
        session_id=str(row["session_id"]),
        event_seq=int(row["event_seq"] or 1),
        event_type=_parse_event_type(str(row["event_type"])),
        provenance=_parse_provenance(str(row["provenance"])),
        payload_json=str(row["payload_json"]),
        provider_opaque_json=(
            str(row["provider_opaque_json"]) if row["provider_opaque_json"] is not None else None
        ),
        blob_ref=str(row["blob_ref"]) if row["blob_ref"] is not None else None,
        cost_micros=int(row["cost_micros"] or 0),
        created_at=str(row["created_at"]),
        input_kind=_INPUT_KIND_MAP.get(str(raw_kind)) if raw_kind is not None else None,
        turn_start_event_seq=int(raw_turn_seq) if raw_turn_seq is not None else None,
        workspace_sha=str(raw_ws_sha) if raw_ws_sha is not None else None,
    )
