"""L3 durable `Session` leasing, terminal cascades, child spawning, warm resume, & wait barriers."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Final

from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    PayloadTooLargeError,
    ValidationError,
)
from sourdough.foundation.types import (
    IsolationScope,
    JsonObject,
    JsonValue,
    Provenance,
    SessionStatus,
    canonical_json_dumps,
)
from sourdough.runtime.continuity_store import list_verified_child_exports
from sourdough.runtime.session_budget import conservatively_settle_session_reservation
from sourdough.runtime.session_store import (
    SessionEventRecord as SessionEventRecord,
)
from sourdough.runtime.session_store import (
    SessionRecord as SessionRecord,
)
from sourdough.runtime.session_store import (
    append_session_event as append_session_event,
)
from sourdough.runtime.session_store import (
    create_session as create_session,
)
from sourdough.runtime.session_store import (
    get_session as get_session,
)
from sourdough.runtime.session_store import (
    list_all_session_events as list_all_session_events,
)
from sourdough.runtime.session_store import (
    list_session_events as list_session_events,
)
from sourdough.runtime.session_store import (
    list_sessions as list_sessions,
)
from sourdough.runtime.session_store import (
    session_has_untrusted_external as session_has_untrusted_external,
)
from sourdough.runtime.session_store import (
    task_has_untrusted_external as task_has_untrusted_external,
)
from sourdough.runtime.task_results import inspect_child_task
from sourdough.security.gateway_egress import project_workspace_blind_output

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sourdough.foundation.ports import BlobStore
    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle

_TERMINAL_SESSION_STATUSES: Final[frozenset[str]] = frozenset({"completed", "failed", "cancelled"})
_DESCENDANT_SCAN_CAP: Final[int] = 200
_EXPIRED_WAIT_SWEEP_CAP: Final[int] = 500
_DEFAULT_MAX_BLOB_BYTES: Final[int] = 128 * 1024 * 1024
_DEFAULT_MAX_COMPANY_BLOB_BYTES: Final[int] = 10 * 1024 * 1024 * 1024
_JSON_OBJECT_ADAPTER: Final[TypeAdapter[dict[str, JsonValue]]] = TypeAdapter(dict[str, JsonValue])
_JSON_VALUE_ADAPTER: Final[TypeAdapter[JsonValue]] = TypeAdapter(JsonValue)


def _parse_json_object(raw: object) -> dict[str, JsonValue] | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return _JSON_OBJECT_ADAPTER.validate_json(text)
    except PydanticValidationError:
        return None


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def claim_next_runnable_session(
    tx: SqlWriteHandle,
    *,
    worker_id: str,
    lease_ttl_seconds: int,
    max_concurrent_sessions: int,
    clock: Clock,
) -> SessionRecord | None:
    """Exclusively claim next runnable/expired session (`priority_lane ASC, depth DESC`)."""
    comp_row = tx.fetchone("SELECT status, paused FROM company WHERE singleton = 1;")
    if comp_row is None or str(comp_row["status"]) != "active" or int(comp_row["paused"] or 0) == 1:
        return None

    now = clock.now_utc()
    now_iso = format_utc(now)
    lease_exp_iso = format_utc(now + timedelta(seconds=lease_ttl_seconds))

    active_row = tx.fetchone(
        "SELECT COUNT(*) AS c FROM sessions "
        "WHERE status = 'running' AND (lease_expires_at IS NULL OR lease_expires_at > ?);",
        (now_iso,),
    )
    active_count = int(active_row["c"] or 0) if active_row is not None else 0
    if active_count >= max_concurrent_sessions:
        return None

    # The agent capacity predicate must run before LIMIT so a saturated agent cannot
    # hide other work. Selection and the fenced update share the same writer transaction.
    row = tx.fetchone(
        "SELECT s.session_id, s.lease_epoch, s.status FROM sessions s "
        "JOIN agents a ON a.agent_id = s.agent_id "
        "WHERE a.status = 'active' AND ("
        "  (s.status = 'queued' AND (s.not_before_at IS NULL OR s.not_before_at <= ?)) "
        "  OR (s.status = 'running' AND s.lease_expires_at IS NOT NULL AND s.lease_expires_at <= ?)"
        ") AND ("
        "  json_type(a.policy_json, '$.max_concurrent_sessions') IS NOT 'integer' "
        "  OR CAST(json_extract(a.policy_json, '$.max_concurrent_sessions') AS INTEGER) <= 0 "
        "  OR ("
        "    SELECT COUNT(*) FROM sessions r "
        "    WHERE r.agent_id = s.agent_id AND r.status = 'running' "
        "    AND (r.lease_expires_at IS NULL OR r.lease_expires_at > ?)"
        "  ) < CAST(json_extract(a.policy_json, '$.max_concurrent_sessions') AS INTEGER)"
        ") "
        "ORDER BY s.priority_lane ASC, s.depth DESC, s.created_at ASC, s.session_id ASC LIMIT 1;",
        (now_iso, now_iso, now_iso),
    )
    if row is None:
        return None
    sid = str(row["session_id"])
    # An expired worker may still be mutating its sandbox. Detach it for orphan reaping.
    claimed = tx.execute(
        "UPDATE sessions SET status = 'running', lease_holder = ?, "
        "lease_epoch = lease_epoch + 1, lease_expires_at = ?, not_before_at = NULL, "
        "sandbox_id = CASE WHEN status = 'queued' THEN sandbox_id END, "
        "sandbox_created_at = CASE WHEN status = 'queued' THEN sandbox_created_at END, "
        "updated_at = ? WHERE session_id = ? AND status = ? AND lease_epoch = ?;",
        (worker_id, lease_exp_iso, now_iso, sid, row["status"], row["lease_epoch"]),
    )
    return get_session(tx, sid) if claimed == 1 else None


def renew_session_lease(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    lease_holder: str,
    lease_epoch: int,
    lease_ttl_seconds: int,
    clock: Clock,
) -> bool:
    """Renew `lease_expires_at` strictly while `(running, holder, epoch)` holds & is unexpired."""
    now = clock.now_utc()
    now_iso = format_utc(now)
    exp_iso = format_utc(now + timedelta(seconds=lease_ttl_seconds))
    updated = tx.execute(
        "UPDATE sessions SET lease_expires_at = ?, updated_at = ? "
        "WHERE session_id = ? AND status = 'running' "
        "AND lease_holder = ? AND lease_epoch = ? "
        "AND (lease_expires_at IS NULL OR lease_expires_at > ?);",
        (exp_iso, now_iso, session_id, lease_holder, lease_epoch, now_iso),
    )
    return updated == 1


def park_session_queued(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    expected_lease_epoch: int,
    clock: Clock,
    not_before_at: str | None = None,
) -> bool:
    """Park a `running` session back to `queued` clearing sandbox & bumping `lease_epoch + 1`."""
    now_iso = format_utc(clock.now_utc())
    updated = tx.execute(
        "UPDATE sessions SET status = 'queued', lease_holder = NULL, lease_expires_at = NULL, "
        "sandbox_id = NULL, sandbox_created_at = NULL, lease_epoch = lease_epoch + 1, "
        "not_before_at = ?, updated_at = ? "
        "WHERE session_id = ? AND status = 'running' AND lease_epoch = ?;",
        (not_before_at, now_iso, session_id, expected_lease_epoch),
    )
    return updated == 1


def _cancel_session_pending_controls(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    now_iso: str,
) -> None:
    tx.execute(
        "UPDATE external_actions SET status = 'cancelled', updated_at = ? "
        "WHERE session_id = ? AND status = 'held';",
        (now_iso, session_id),
    )
    tx.execute(
        "UPDATE proposals SET status = 'cancelled', resolved_at = ? "
        "WHERE session_id = ? AND status = 'pending';",
        (now_iso, session_id),
    )


def transition_session_terminal(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    target_status: SessionStatus,
    trace_id: str,
    clock: Clock,
    expected_lease_epoch: int | None = None,
    max_child_result_bytes: int = 8192,
    max_blob_bytes: int = _DEFAULT_MAX_BLOB_BYTES,
    max_company_blob_bytes: int = _DEFAULT_MAX_COMPANY_BLOB_BYTES,
    scrubber: SecretScrubber | None = None,
    blob_store: BlobStore | None = None,
    company_id: str | None = None,
    pre_spilled_blobs: Mapping[str, str] | None = None,
) -> tuple[SessionRecord, tuple[str, ...]]:
    """Transition a session to `completed | failed | cancelled`, cascading active children."""
    if target_status not in _TERMINAL_SESSION_STATUSES:
        raise ValidationError(
            "invalid_terminal_status", f"Status '{target_status}' is not terminal."
        )
    current = get_session(tx, session_id)
    now_iso = format_utc(clock.now_utc())
    if expected_lease_epoch is not None:
        if current.status != "running" or current.lease_epoch != expected_lease_epoch:
            raise ConflictError(
                "session_lease_lost",
                f"Session '{session_id}' is not running at lease_epoch={expected_lease_epoch}.",
            )
    elif current.status in _TERMINAL_SESSION_STATUSES:
        return current, ()

    sandbox_ids: list[str] = []
    if current.sandbox_id is not None:
        sandbox_ids.append(current.sandbox_id)

    if expected_lease_epoch is not None:
        updated = tx.execute(
            "UPDATE sessions SET status = ?, lease_holder = NULL, lease_expires_at = NULL, "
            "sandbox_id = NULL, sandbox_created_at = NULL, lease_epoch = lease_epoch + 1, "
            "wait_spec_json = NULL, wait_expires_at = NULL, not_before_at = NULL, "
            "ended_at = ?, updated_at = ? "
            "WHERE session_id = ? AND status = 'running' AND lease_epoch = ?;",
            (target_status, now_iso, now_iso, session_id, expected_lease_epoch),
        )
        if updated != 1:
            raise ConflictError("session_lease_lost", f"Session '{session_id}' lease mismatch.")
    else:
        tx.execute(
            "UPDATE sessions SET status = ?, lease_holder = NULL, lease_expires_at = NULL, "
            "sandbox_id = NULL, sandbox_created_at = NULL, lease_epoch = lease_epoch + 1, "
            "wait_spec_json = NULL, wait_expires_at = NULL, not_before_at = NULL, "
            "ended_at = ?, updated_at = ? WHERE session_id = ?;",
            (target_status, now_iso, now_iso, session_id),
        )

    conservatively_settle_session_reservation(
        tx,
        session_id=session_id,
        agent_id=current.agent_id,
        trace_id=trace_id,
        clock=clock,
    )

    # Unconditional descendant cascade cancellation (sessions.md §1).
    sandbox_ids.extend(
        _cascade_cancel_descendants(
            tx,
            parent_session_id=session_id,
            trace_id=trace_id,
            clock=clock,
        ),
    )
    if target_status in {"cancelled", "failed"}:
        _cancel_session_pending_controls(tx, session_id=session_id, now_iso=now_iso)

    # Atomically wake waiting parent session if this child satisfied its `session_wait` barrier.
    if current.parent_session_id is not None:
        evaluate_waiting_session(
            tx,
            session_id=current.parent_session_id,
            clock=clock,
            max_child_result_bytes=max_child_result_bytes,
            max_blob_bytes=max_blob_bytes,
            max_company_blob_bytes=max_company_blob_bytes,
            scrubber=scrubber,
            blob_store=blob_store,
            company_id=company_id,
            pre_spilled_blobs=pre_spilled_blobs,
        )
    return get_session(tx, session_id), tuple(sandbox_ids)


def _cascade_cancel_descendants(
    tx: SqlWriteHandle,
    *,
    parent_session_id: str,
    trace_id: str,
    clock: Clock,
) -> list[str]:
    sandboxes: list[str] = []
    now_iso = format_utc(clock.now_utc())
    rows = tx.fetch_bounded(
        "SELECT session_id, agent_id, sandbox_id FROM sessions "
        "WHERE parent_session_id = ? "
        "AND status IN ('queued', 'running', 'waiting_proposal', 'waiting_async');",
        (parent_session_id,),
        max_rows=_DESCENDANT_SCAN_CAP,
    ).items
    for row in rows:
        cid = str(row["session_id"])
        if row["sandbox_id"] is not None:
            sandboxes.append(str(row["sandbox_id"]))
        conservatively_settle_session_reservation(
            tx,
            session_id=cid,
            agent_id=str(row["agent_id"]),
            trace_id=trace_id,
            clock=clock,
        )
        tx.execute(
            "UPDATE sessions SET status = 'cancelled', lease_holder = NULL, "
            "lease_expires_at = NULL, sandbox_id = NULL, sandbox_created_at = NULL, "
            "lease_epoch = lease_epoch + 1, wait_spec_json = NULL, wait_expires_at = NULL, "
            "not_before_at = NULL, ended_at = ?, updated_at = ? WHERE session_id = ?;",
            (now_iso, now_iso, cid),
        )
        _cancel_session_pending_controls(tx, session_id=cid, now_iso=now_iso)
        sandboxes.extend(
            _cascade_cancel_descendants(tx, parent_session_id=cid, trace_id=trace_id, clock=clock),
        )
    return sandboxes


def validate_and_resolve_child_spawn(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    parent_session_id: str,
    expected_parent_lease_epoch: int,
    requested_scope_raw: str | None,
    max_child_depth: int,
    max_children_per_session: int,
) -> tuple[SessionRecord, IsolationScope]:
    """Validate running parent lease, isolation monotonicity, depth, and fan-out caps."""
    parent = get_session(handle, parent_session_id)
    if parent.status != "running":
        raise ConflictError(
            "parent_session_not_running",
            f"Parent session '{parent_session_id}' is not running ('{parent.status}').",
        )
    if parent.lease_epoch != expected_parent_lease_epoch:
        raise ConflictError(
            "session_lease_lost",
            f"Parent session '{parent_session_id}' lease epoch mismatch.",
        )
    if parent.isolation_scope == "workspace_blind":
        if requested_scope_raw is not None and requested_scope_raw != "workspace_blind":
            raise AuthorizationError(
                "monotonic_isolation_violation",
                "A 'workspace_blind' session may only spawn 'workspace_blind' children.",
            )
        scope: IsolationScope = "workspace_blind"
    else:
        if requested_scope_raw == "standard":
            raise AuthorizationError(
                "monotonic_isolation_violation",
                "Child sessions cannot run in 'standard' isolation scope.",
            )
        if requested_scope_raw not in {None, "read_only", "workspace_blind"}:
            raise ValidationError(
                "invalid_child_isolation_scope",
                f"Unsupported child isolation_scope: {requested_scope_raw!r}",
            )
        scope = "workspace_blind" if requested_scope_raw == "workspace_blind" else "read_only"

    if parent.depth + 1 > max_child_depth:
        raise ValidationError("max_child_depth", "Maximum child session depth reached.")
    cnt_row = handle.fetchone(
        "SELECT COUNT(*) AS c FROM sessions WHERE parent_session_id = ?;",
        (parent.session_id,),
    )
    if cnt_row is not None and int(cnt_row["c"] or 0) >= max_children_per_session:
        raise ConflictError("max_children_per_session", "Child session fan-out cap reached.")
    return parent, scope


def spawn_child_session_in_tx(
    tx: SqlWriteHandle,
    *,
    parent_session_id: str,
    expected_parent_lease_epoch: int,
    requested_scope_raw: str | None,
    prompt: str,
    fresh_context: bool,
    model_override: str | None,
    limits: Mapping[str, object] | None,
    max_child_depth: int,
    max_children_per_session: int,
    clock: Clock,
    workspace_sha: str | None = None,
    scrubber: SecretScrubber | None = None,
) -> SessionRecord:
    """Create validated child session and seed initial prompt preserving `read_only` taint."""
    parent, scope = validate_and_resolve_child_spawn(
        tx,
        parent_session_id=parent_session_id,
        expected_parent_lease_epoch=expected_parent_lease_epoch,
        requested_scope_raw=requested_scope_raw,
        max_child_depth=max_child_depth,
        max_children_per_session=max_children_per_session,
    )
    child = create_session(
        tx,
        task_id=parent.task_id,
        agent_id=parent.agent_id,
        priority_lane=parent.priority_lane,
        isolation_scope=scope,
        parent_session_id=parent.session_id,
        depth=parent.depth + 1,
        fresh_context=fresh_context,
        model_override=model_override,
        limits=limits or None,
        clock=clock,
    )
    prompt_prov: Provenance = (
        "untrusted_external"
        if scope == "read_only" and session_has_untrusted_external(tx, parent.session_id)
        else "internal_workspace"
    )
    append_session_event(
        tx,
        session_id=child.session_id,
        event_type="turn_input",
        provenance=prompt_prov,
        payload={"text": prompt},
        clock=clock,
        workspace_sha=workspace_sha,
        scrubber=scrubber,
    )
    return child


def warm_resume_child_session(
    tx: SqlWriteHandle,
    *,
    parent_session_id: str,
    expected_parent_lease_epoch: int,
    child_session_id: str,
    message: str,
    clock: Clock,
    workspace_sha: str | None = None,
    scrubber: SecretScrubber | None = None,
) -> SessionRecord:
    """Deliver `session_message` from a running parent to a direct child, warming or waking it."""
    parent = get_session(tx, parent_session_id)
    if parent.status != "running":
        raise ConflictError(
            "parent_session_not_running",
            f"Parent session '{parent_session_id}' is not running ('{parent.status}').",
        )
    if parent.lease_epoch != expected_parent_lease_epoch:
        raise ConflictError(
            "session_lease_lost",
            f"Parent session '{parent_session_id}' lease epoch mismatch.",
        )
    child = get_session(tx, child_session_id)
    if child.parent_session_id != parent_session_id:
        raise ValidationError(
            "not_direct_child_session",
            f"Session '{child_session_id}' is not a direct child of '{parent_session_id}'.",
        )
    if child.status in {"failed", "cancelled", "waiting_proposal"}:
        raise ConflictError(
            "child_session_unavailable",
            f"Cannot message child session in status '{child.status}'.",
        )
    now_iso = format_utc(clock.now_utc())
    if child.status == "waiting_async" and child.wait_spec_json is not None:
        spec = _parse_json_object(child.wait_spec_json)
        wait_call_id = str(spec.get("wait_tool_call_id") or "") if spec is not None else ""
        if wait_call_id:
            append_session_event(
                tx,
                session_id=child_session_id,
                event_type="tool_result",
                provenance="internal_workspace",
                payload={"tool_call_id": wait_call_id, "status": "interrupted_by_parent_steer"},
                clock=clock,
                scrubber=scrubber,
            )
    msg_prov: Provenance = (
        "untrusted_external"
        if child.isolation_scope == "read_only"
        and session_has_untrusted_external(tx, parent_session_id)
        else "internal_workspace"
    )
    append_session_event(
        tx,
        session_id=child_session_id,
        event_type="turn_input",
        provenance=msg_prov,
        payload={"text": message, "from_parent_session_id": parent_session_id},
        clock=clock,
        workspace_sha=workspace_sha,
        scrubber=scrubber,
    )
    if child.status in {"completed", "waiting_async"}:
        tx.execute(
            "UPDATE sessions SET status = 'queued', ended_at = NULL, "
            "wait_spec_json = NULL, wait_expires_at = NULL, updated_at = ? "
            "WHERE session_id = ?;",
            (now_iso, child_session_id),
        )
    return get_session(tx, child_session_id)


def evaluate_waiting_session(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    clock: Clock,
    max_child_result_bytes: int = 8192,
    max_blob_bytes: int = _DEFAULT_MAX_BLOB_BYTES,
    max_company_blob_bytes: int = _DEFAULT_MAX_COMPANY_BLOB_BYTES,
    scrubber: SecretScrubber | None = None,
    blob_store: BlobStore | None = None,
    company_id: str | None = None,
    pre_spilled_blobs: Mapping[str, str] | None = None,
) -> bool:
    """Evaluate a `waiting_async` barrier; wake to `queued` with `tool_result` if ready."""
    ses = get_session(tx, session_id)
    if ses.status != "waiting_async" or ses.wait_spec_json is None:
        return False
    spec = _parse_json_object(ses.wait_spec_json)
    if spec is None:
        return False
    now_iso = format_utc(clock.now_utc())
    mode = str(spec.get("mode") or "all")
    raw_sids = spec.get("child_session_ids")
    raw_tids = spec.get("child_task_ids")
    child_sids = [str(s) for s in raw_sids] if isinstance(raw_sids, list) else []
    child_tids = [str(t) for t in raw_tids] if isinstance(raw_tids, list) else []
    raw_until = spec.get("until_at")
    until_at = str(raw_until) if isinstance(raw_until, str) and raw_until else None

    # Check readiness first without materializing or spilling blobs until the barrier will wake!
    _probe_targets, ready_flags, _probe_prov = inspect_wait_targets(
        tx,
        waiting_session=ses,
        child_session_ids=child_sids,
        child_task_ids=child_tids,
        max_child_result_bytes=max_child_result_bytes,
        now_utc_iso=now_iso,
        materialize_outputs=False,
    )
    until_ready = until_at is not None and until_at <= now_iso
    timed_out = ses.wait_expires_at is not None and ses.wait_expires_at <= now_iso

    all_flags = list(ready_flags)
    if until_at is not None:
        all_flags.append(until_ready)
    is_satisfied = (any(all_flags) if mode == "any" else all(all_flags)) if all_flags else timed_out
    if not is_satisfied and not timed_out:
        return False

    targets, _ready_flags2, result_provenance = inspect_wait_targets(
        tx,
        waiting_session=ses,
        child_session_ids=child_sids,
        child_task_ids=child_tids,
        max_child_result_bytes=max_child_result_bytes,
        max_blob_bytes=max_blob_bytes,
        max_company_blob_bytes=max_company_blob_bytes,
        now_utc_iso=now_iso,
        scrubber=scrubber,
        blob_store=blob_store,
        company_id=company_id,
        pre_spilled_blobs=pre_spilled_blobs,
        materialize_outputs=True,
    )
    wait_call_id = str(spec.get("wait_tool_call_id") or "")
    status_label = "ready" if is_satisfied else "timed_out"
    append_session_event(
        tx,
        session_id=session_id,
        event_type="tool_result",
        provenance=result_provenance,
        payload={"tool_call_id": wait_call_id, "status": status_label, "targets": targets},
        clock=clock,
        scrubber=scrubber,
    )
    tx.execute(
        "UPDATE sessions SET status = 'queued', wait_spec_json = NULL, "
        "wait_expires_at = NULL, updated_at = ? WHERE session_id = ? AND status = 'waiting_async';",
        (now_iso, session_id),
    )
    return True


def _extract_blind_output_schema(limits_json: str | None) -> JsonObject | None:
    parsed = _parse_json_object(limits_json)
    if parsed is None:
        return None
    schema = parsed.get("output_schema")
    return schema if isinstance(schema, dict) else None


def _build_spilled_child_preview(
    full_text: str,
    *,
    content_type: str,
    provenance: Provenance,
    max_child_result_bytes: int,
    max_blob_bytes: int,
    max_company_blob_bytes: int,
    now_utc_iso: str,
    existing_blob_id: str | None,
    blob_store: BlobStore | None,
    company_id: str | None,
) -> dict[str, JsonValue]:
    full_bytes = full_text.encode("utf-8")
    blob_id = existing_blob_id
    spill_error = None
    if blob_id is None and blob_store is not None and company_id is not None:
        try:
            meta = blob_store.put(
                company_id,
                full_bytes,
                tier="ephemeral",
                content_type=content_type,
                provenance=provenance,
                created_at=now_utc_iso,
                max_blob_bytes=max_blob_bytes,
                max_company_blob_bytes=max_company_blob_bytes,
            )
            blob_id = meta.blob_id
        except PayloadTooLargeError as exc:
            # A full store must not undo a decision or prevent an unrelated task settling.
            if exc.code not in {"blob_too_large", "blob_quota_exceeded"}:
                raise
            spill_error = exc.code
    shell: dict[str, JsonValue] = {
        "truncated": True,
        "blob_id": blob_id,
        "total_bytes": len(full_bytes),
        "preview": "",
    }
    if spill_error is not None:
        shell["spill_error"] = spill_error
    overhead = len(canonical_json_dumps(shell).encode("utf-8"))
    preview_budget = max(0, max_child_result_bytes - overhead)
    while preview_budget >= 0:
        shell["preview"] = _truncate_utf8_bytes(full_text, preview_budget)
        if len(canonical_json_dumps(shell).encode("utf-8")) <= max_child_result_bytes:
            break
        if preview_budget == 0:
            break
        preview_budget = max(0, preview_budget - max(16, preview_budget // 4))
    return shell


def _project_schema_child_output(
    raw_text: str,
    *,
    limits_json: str | None,
    provenance: Provenance,
    max_child_result_bytes: int,
    max_blob_bytes: int,
    max_company_blob_bytes: int,
    now_utc_iso: str,
    existing_blob_id: str | None,
    scrubber: SecretScrubber | None = None,
    blob_store: BlobStore | None = None,
    company_id: str | None = None,
) -> JsonValue:
    """Validate and project structured child output, bounding oversized payloads and errors."""
    schema = _extract_blind_output_schema(limits_json)
    parsed_raw: object = raw_text
    stripped = raw_text.strip()
    if stripped.startswith(("{", "[")):
        try:
            parsed_raw = _JSON_VALUE_ADAPTER.validate_json(stripped)
        except PydanticValidationError:
            parsed_raw = raw_text
    try:
        projected: JsonValue = project_workspace_blind_output(
            parsed_raw,
            output_schema=schema,
            scrubber=scrubber,
        )
    except ValidationError as exc:
        err_msg = scrubber.scrub_text(exc.message) if scrubber is not None else exc.message
        projected = {"projection_error": exc.code, "message": err_msg}
    encoded = canonical_json_dumps(projected)
    if len(encoded.encode("utf-8")) > max_child_result_bytes:
        return _build_spilled_child_preview(
            encoded,
            content_type="application/json",
            provenance=provenance,
            max_child_result_bytes=max_child_result_bytes,
            max_blob_bytes=max_blob_bytes,
            max_company_blob_bytes=max_company_blob_bytes,
            now_utc_iso=now_utc_iso,
            existing_blob_id=existing_blob_id,
            blob_store=blob_store,
            company_id=company_id,
        )
    return projected


def _format_child_session_output(
    *,
    scope: str,
    raw_text: str,
    limits_json: str | None,
    target_prov: Provenance,
    max_child_result_bytes: int,
    max_blob_bytes: int,
    max_company_blob_bytes: int,
    now_utc_iso: str,
    existing_blob_id: str | None,
    scrubber: SecretScrubber | None,
    blob_store: BlobStore | None,
    company_id: str | None,
) -> JsonValue:
    if scope == "workspace_blind" or (
        scope == "read_only" and _extract_blind_output_schema(limits_json) is not None
    ):
        return _project_schema_child_output(
            raw_text,
            limits_json=limits_json,
            provenance="untrusted_external" if scope == "workspace_blind" else target_prov,
            max_child_result_bytes=max_child_result_bytes,
            max_blob_bytes=max_blob_bytes,
            max_company_blob_bytes=max_company_blob_bytes,
            now_utc_iso=now_utc_iso,
            existing_blob_id=existing_blob_id,
            scrubber=scrubber,
            blob_store=blob_store,
            company_id=company_id,
        )
    cleaned = scrubber.scrub_text(raw_text) if scrubber is not None else raw_text
    if len(canonical_json_dumps(cleaned).encode("utf-8")) > max_child_result_bytes:
        return _build_spilled_child_preview(
            cleaned,
            content_type="text/plain; charset=utf-8",
            provenance=target_prov,
            max_child_result_bytes=max_child_result_bytes,
            max_blob_bytes=max_blob_bytes,
            max_company_blob_bytes=max_company_blob_bytes,
            now_utc_iso=now_utc_iso,
            existing_blob_id=existing_blob_id,
            blob_store=blob_store,
            company_id=company_id,
        )
    return cleaned


def child_workspace_exports(
    tx: SqlReadHandle | SqlWriteHandle,
    *,
    parent: SessionRecord,
    child_session_id: str,
) -> list[dict[str, JsonValue]]:
    """Return the complete last export batch only if its issuing turn saw the latest child input."""
    collected: list[dict[str, JsonValue]] = []
    after_path: str | None = None
    while True:
        page = list_verified_child_exports(
            tx,
            parent_session_id=parent.session_id,
            task_id=parent.task_id,
            agent_id=parent.agent_id,
            child_session_id=child_session_id,
            after_path=after_path,
        )
        collected.extend(page.items)
        if not page.has_more or not page.items:
            return collected
        after_path = str(page.items[-1]["path"])


def inspect_wait_targets(
    tx: SqlReadHandle | SqlWriteHandle,
    *,
    waiting_session: SessionRecord,
    child_session_ids: Sequence[str],
    child_task_ids: Sequence[str],
    max_child_result_bytes: int = 8192,
    max_blob_bytes: int = _DEFAULT_MAX_BLOB_BYTES,
    max_company_blob_bytes: int = _DEFAULT_MAX_COMPANY_BLOB_BYTES,
    now_utc_iso: str = "1970-01-01T00:00:00.000000Z",
    scrubber: SecretScrubber | None = None,
    blob_store: BlobStore | None = None,
    company_id: str | None = None,
    pre_spilled_blobs: Mapping[str, str] | None = None,
    materialize_outputs: bool = True,
) -> tuple[list[dict[str, JsonValue]], list[bool], Provenance]:
    """Inspect owned direct children, enforcing barrier ownership, scope, and BlobStore spill."""
    if child_task_ids and waiting_session.isolation_scope != "standard":
        raise AuthorizationError(
            "child_task_wait_forbidden",
            "Only 'standard' isolation sessions may wait on child tasks.",
        )
    targets: list[dict[str, JsonValue]] = []
    flags: list[bool] = []
    has_untrusted = False
    for csid in child_session_ids:
        row = tx.fetchone(
            "SELECT parent_session_id, status, isolation_scope, limits_json "
            "FROM sessions WHERE session_id = ?;",
            (csid,),
        )
        if row is None or str(row["parent_session_id"] or "") != waiting_session.session_id:
            raise AuthorizationError(
                "not_direct_child_session",
                f"Session '{csid}' is not a direct child of '{waiting_session.session_id}'.",
            )
        st = str(row["status"])
        scope = str(row["isolation_scope"])
        limits_json = str(row["limits_json"]) if row["limits_json"] is not None else None
        ready = st in _TERMINAL_SESSION_STATUSES
        child_untrusted = scope == "workspace_blind" or (
            tx.fetchone(
                "SELECT 1 AS hit FROM session_events "
                "WHERE session_id = ? AND provenance = 'untrusted_external' LIMIT 1;",
                (csid,),
            )
            is not None
        )
        target_prov: Provenance = "untrusted_external" if child_untrusted else "internal_workspace"
        output_val: JsonValue = ""
        if ready and materialize_outputs:
            raw_text, ev_blob_ref = _latest_assistant_output(tx, csid)
            pre_blob = pre_spilled_blobs.get(csid) if pre_spilled_blobs is not None else None
            output_val = _format_child_session_output(
                scope=scope,
                raw_text=raw_text,
                limits_json=limits_json,
                target_prov=target_prov,
                max_child_result_bytes=max_child_result_bytes,
                max_blob_bytes=max_blob_bytes,
                max_company_blob_bytes=max_company_blob_bytes,
                now_utc_iso=now_utc_iso,
                existing_blob_id=pre_blob or ev_blob_ref,
                scrubber=scrubber,
                blob_store=blob_store,
                company_id=company_id,
            )
            if child_untrusted:
                has_untrusted = True
        session_target: dict[str, JsonValue] = {
            "kind": "session",
            "id": csid,
            "target_status": st,
            "isolation_scope": scope,
            "provenance": target_prov,
            "ready": ready,
            "output": output_val,
        }
        if materialize_outputs and st in {"completed", "failed"} and scope == "read_only":
            exports = child_workspace_exports(tx, parent=waiting_session, child_session_id=csid)
            if exports:
                session_target.update(exports=exports, partial=st == "failed")
        targets.append(session_target)
        flags.append(ready)
    for ctid in child_task_ids:
        target = inspect_child_task(
            tx,
            parent_task_id=waiting_session.task_id,
            task_id=ctid,
            materialize=materialize_outputs,
            single=len(child_task_ids) == 1,
            max_bytes=max_child_result_bytes,
        )
        if target.get("merge_receipt") is not None and task_has_untrusted_external(tx, ctid):
            has_untrusted = True
        targets.append(target)
        flags.append(bool(target["ready"]))
    result_prov: Provenance = "untrusted_external" if has_untrusted else "internal_workspace"
    return targets, flags, result_prov


def _latest_assistant_output(
    handle: SqlReadHandle | SqlWriteHandle,
    session_id: str,
) -> tuple[str, str | None]:
    row = handle.fetchone(
        "SELECT payload_json, blob_ref FROM session_events "
        "WHERE session_id = ? AND event_type = 'llm_output' "
        "ORDER BY event_seq DESC LIMIT 1;",
        (session_id,),
    )
    if row is None:
        return "", None
    parsed = _parse_json_object(row["payload_json"])
    text = str(parsed.get("text") or "") if parsed is not None else ""
    blob_ref = str(row["blob_ref"]) if row["blob_ref"] is not None else None
    return text, blob_ref


def sweep_expired_waiting_sessions(
    tx: SqlWriteHandle,
    *,
    clock: Clock,
    max_child_result_bytes: int = 8192,
    max_blob_bytes: int = _DEFAULT_MAX_BLOB_BYTES,
    max_company_blob_bytes: int = _DEFAULT_MAX_COMPANY_BLOB_BYTES,
    scrubber: SecretScrubber | None = None,
    blob_store: BlobStore | None = None,
    company_id: str | None = None,
) -> int:
    """Wake all `waiting_async` sessions whose `wait_expires_at <= now()` while unpaused."""
    comp_row = tx.fetchone("SELECT paused FROM company WHERE singleton = 1;")
    if comp_row is not None and int(comp_row["paused"] or 0) == 1:
        return 0
    now_iso = format_utc(clock.now_utc())
    rows = tx.fetch_bounded(
        "SELECT session_id FROM sessions "
        "WHERE status = 'waiting_async' AND wait_expires_at IS NOT NULL AND wait_expires_at <= ?;",
        (now_iso,),
        max_rows=_EXPIRED_WAIT_SWEEP_CAP,
    ).items
    woken = 0
    for row in rows:
        if evaluate_waiting_session(
            tx,
            session_id=str(row["session_id"]),
            clock=clock,
            max_child_result_bytes=max_child_result_bytes,
            max_blob_bytes=max_blob_bytes,
            max_company_blob_bytes=max_company_blob_bytes,
            scrubber=scrubber,
            blob_store=blob_store,
            company_id=company_id,
        ):
            woken += 1
    return woken
