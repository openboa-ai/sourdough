"""L3 `SessionRunner` ceiling guards, shift-change rollover, and top-level failure escalation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Final

from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.ids import new_id
from sourdough.foundation.types import Provenance, canonical_json_dumps
from sourdough.platform.sovereignty import get_company
from sourdough.runtime.runner_helpers import (
    SessionLimits,
    SessionYield,
    count_active_children,
    effective_session_max_turns,
    iter_turn_events,
    parse_runner_json_object,
)
from sourdough.runtime.sessions import (
    SessionRecord,
    append_session_event,
    create_session,
    evaluate_waiting_session,
    get_session,
    list_all_session_events,
    park_session_queued,
    transition_session_terminal,
)
from sourdough.security.budget import CONTENTION_DEFERRAL_WAIT_SPEC_JSON
from sourdough.security.proposals import create_proposal

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.ports import BlobStore, GitProvider, SandboxProvider
    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.foundation.types import JsonValue
    from sourdough.platform.db.runtime import CompanyDatabase, SqlWriteHandle

_AFFIRMATIVE_TOOL_PROGRESS_STATUSES: Final[frozenset[str]] = frozenset(
    {"ok", "succeeded", "completed", "confirmed", "ready"}
)
_DEFAULT_TRIGGER_BREAKER_THRESHOLD: Final[int] = 5
_CONTENTION_BACKOFF_SECONDS: Final[int] = 5
_MAX_HANDOFF_PENDING_INPUTS: Final = 1000


def _effective_session_max_cost_micros(ses: SessionRecord, default_max: int) -> int:
    parsed = parse_runner_json_object(ses.limits_json)
    if parsed is None:
        return default_max
    raw = parsed.get("max_cost_micros")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return min(default_max, raw)
    return default_max


def _effective_session_max_duration_ms(ses: SessionRecord, default_wall_clock_seconds: int) -> int:
    default_ms = max(0, default_wall_clock_seconds * 1000)
    parsed = parse_runner_json_object(ses.limits_json)
    if parsed is None:
        return default_ms
    raw = parsed.get("max_duration_ms")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return min(default_ms, raw)
    return default_ms


def _task_tree_spend_breakdown(tx: SqlWriteHandle, task_id: str) -> tuple[int, int]:
    """Return `(settled_micros, reserved_micros)` summed across all sessions of a task."""
    spend_row = tx.fetchone(
        "SELECT COALESCE(SUM(cost_micros), 0) AS settled, "
        "COALESCE(SUM(active_reservation_micros), 0) AS reserved "
        "FROM sessions WHERE task_id = ?;",
        (task_id,),
    )
    if spend_row is None:
        return 0, 0
    return int(spend_row["settled"] or 0), int(spend_row["reserved"] or 0)


def _session_start_head_sha(
    tx: SqlWriteHandle,
    *,
    task_id: str,
    events: tuple[object, ...] | list[object],
) -> str | None:
    """Return the Git head SHA at the start of THIS session (handoff head or task base)."""
    for ev in events:
        if getattr(ev, "event_type", None) != "compaction":
            continue
        parsed = parse_runner_json_object(getattr(ev, "payload_json", None))
        if parsed is not None and parsed.get("kind") == "shift_handoff":
            handoff_sha = parsed.get("head_commit_sha")
            if isinstance(handoff_sha, str) and handoff_sha:
                return handoff_sha
    task_row = tx.fetchone("SELECT base_commit_sha FROM tasks WHERE task_id = ?;", (task_id,))
    return str(task_row["base_commit_sha"]) if task_row is not None else None


def _is_affirmative_tool_progress(parsed: Mapping[str, JsonValue]) -> bool:
    if parsed.get("error") or parsed.get("is_error") is True:
        return False
    status = parsed.get("status")
    if isinstance(status, str):
        return status.strip().lower() in _AFFIRMATIVE_TOOL_PROGRESS_STATUSES
    return parsed.get("ok") is True


def _has_verified_forward_progress(
    tx: SqlWriteHandle,
    *,
    ses: SessionRecord,
    head_sha: str | None,
) -> bool:
    """Return True iff THIS session produced a new branch commit or affirmative tool progress."""
    events = list_all_session_events(tx, session_id=ses.session_id)
    start_head_sha = _session_start_head_sha(tx, task_id=ses.task_id, events=list(events))
    if head_sha is not None and start_head_sha is not None and head_sha != start_head_sha:
        return True
    for ev in events:
        if ev.event_type != "tool_result":
            continue
        parsed = parse_runner_json_object(ev.payload_json)
        if parsed is not None and _is_affirmative_tool_progress(parsed):
            return True
    return False


def can_perform_shift_rollover(
    tx: SqlWriteHandle,
    *,
    ses: SessionRecord,
    head_sha: str | None,
    config: RuntimeConfig,
) -> bool:
    """Verify rollover cap, shared task-tree budget headroom, and deterministic forward progress."""
    row = tx.fetchone(
        "SELECT COUNT(*) AS c FROM sessions "
        "WHERE task_id = ? AND parent_session_id IS NULL AND status = 'completed';",
        (ses.task_id,),
    )
    prior_rollovers = int(row["c"] or 0) if row is not None else 0
    if prior_rollovers >= config.max_rollovers_per_task:
        return False

    company = get_company(tx)
    settled_micros, reserved_micros = _task_tree_spend_breakdown(tx, ses.task_id)
    if settled_micros + reserved_micros >= company.policy.max_task_cost_micros:
        return False

    return _has_verified_forward_progress(tx, ses=ses, head_sha=head_sha)


def _merge_prior_handoff_lists(
    parsed: Mapping[str, JsonValue],
    steering_notes: list[str],
    blob_refs: list[str],
    child_results: list[dict[str, object]],
) -> None:
    raw_steer = parsed.get("steering_notes")
    if isinstance(raw_steer, list):
        steering_notes.extend(str(s)[:512] for s in raw_steer if str(s).strip())
    raw_blobs = parsed.get("blob_refs")
    if isinstance(raw_blobs, list):
        for b in raw_blobs:
            bs = str(b).strip()
            if bs and bs not in blob_refs:
                blob_refs.append(bs)
    raw_children = parsed.get("child_results")
    if isinstance(raw_children, list):
        child_results.extend(dict(item) for item in raw_children if isinstance(item, dict))


def _summarize_wait_target(
    target: Mapping[str, JsonValue],
    blob_refs: list[str],
) -> dict[str, object]:
    output = target.get("output")
    blob_id: str | None = None
    preview_raw = ""
    if isinstance(output, dict):
        raw_bid = output.get("blob_id")
        if isinstance(raw_bid, str) and raw_bid.strip():
            blob_id = raw_bid.strip()
            if blob_id not in blob_refs:
                blob_refs.append(blob_id)
        raw_preview = output.get("preview")
        preview_raw = (
            raw_preview.strip()
            if isinstance(raw_preview, str) and raw_preview.strip()
            else canonical_json_dumps(output)
        )
    elif output is not None:
        preview_raw = str(output).strip()
    entry: dict[str, object] = {
        "kind": str(target.get("kind") or ""),
        "id": str(target.get("id") or ""),
        "target_status": str(target.get("target_status") or ""),
        "ready": bool(target.get("ready")),
    }
    if blob_id is not None:
        entry["blob_id"] = blob_id
    if preview_raw:
        entry["output_preview"] = preview_raw[:512]
    exports = target.get("exports")
    if isinstance(exports, list) and exports:
        entry["export_blob_ids"] = [
            item["blob_id"]
            for item in exports[:10]
            if isinstance(item, dict) and isinstance(item.get("blob_id"), str)
        ]
        entry["exports_truncated"] = len(exports) > 10
        entry["partial"] = bool(target.get("partial"))
    rollback_ref = target.get("rollback_ref")
    if isinstance(rollback_ref, str) and rollback_ref.strip():
        entry["rollback_ref"] = rollback_ref.strip()
    return entry


def _collect_wait_targets(
    parsed: Mapping[str, JsonValue],
    child_results: list[dict[str, object]],
    blob_refs: list[str],
) -> None:
    # Immediate waits use the ordered tool envelope, deferred wakes store targets directly.
    result = parsed.get("result")
    if (
        parsed.get("tool_name") == "session_wait"
        and parsed.get("status") in ("ok", "interrupted_by_input")
        and isinstance(result, dict)
    ):
        parsed = result
    raw_targets = parsed.get("targets")
    if not isinstance(raw_targets, list):
        return
    child_results.extend(
        _summarize_wait_target(target, blob_refs)
        for target in raw_targets
        if isinstance(target, dict)
    )


def _collect_open_work(
    tx: SqlWriteHandle,
    *,
    ses: SessionRecord,
) -> tuple[list[dict[str, str]], bool, bool, bool]:
    prop_page = tx.fetch_bounded(
        "SELECT proposal_id, action_kind, status FROM proposals "
        "WHERE task_id = ? AND status = 'pending' ORDER BY created_at ASC;",
        (ses.task_id,),
        max_rows=20,
    )
    ea_page = tx.fetch_bounded(
        "SELECT ea.external_action_id, ea.action_risk, ea.status "
        "FROM external_actions ea "
        "JOIN sessions s ON ea.session_id = s.session_id "
        "WHERE s.task_id = ? AND ea.status IN ('held', 'executing', 'unknown') "
        "ORDER BY ea.created_at ASC;",
        (ses.task_id,),
        max_rows=20,
    )
    items = [
        {
            "kind": "proposal",
            "id": str(r["proposal_id"]),
            "action_kind": str(r["action_kind"]),
            "status": str(r["status"]),
        }
        for r in prop_page.items
    ] + [
        {
            "kind": "external_action",
            "id": str(r["external_action_id"]),
            "action_risk": str(r["action_risk"]),
            "status": str(r["status"]),
        }
        for r in ea_page.items
    ]
    coverage_complete = prop_page.coverage_complete and ea_page.coverage_complete
    return items, coverage_complete, prop_page.has_more, ea_page.has_more


@dataclass(frozen=True, slots=True)
class HandoffContext:
    """Progress summaries and the exact inputs no response has seen yet."""

    steering_notes: list[str]
    progress_notes: list[str]
    blob_refs: list[str]
    child_results: list[dict[str, object]]
    open_work: list[dict[str, str]]
    open_work_complete: bool
    has_more_proposals: bool
    has_more_external_actions: bool
    pending_inputs: list[tuple[Provenance, dict[str, JsonValue]]]

    @property
    def overflow(self) -> bool:
        """Whether a complete transfer would exceed the input carryover bound."""
        return len(self.pending_inputs) > _MAX_HANDOFF_PENDING_INPUTS


def collect_handoff_context(tx: SqlWriteHandle, *, ses: SessionRecord) -> HandoffContext:
    """Use the same turn order for context reconstruction and both forms of handoff."""
    pending_inputs: list[tuple[Provenance, dict[str, JsonValue]]] = []
    prior_events = list_all_session_events(tx, session_id=ses.session_id)
    steering_notes: list[str] = []
    progress_notes: list[str] = []
    blob_refs: list[str] = []
    child_results: list[dict[str, object]] = []
    for ev, parsed in iter_turn_events(prior_events):
        if ev.event_type == "turn_input" and ev.input_kind != "trigger_batch":
            pending_inputs.append((ev.provenance, parsed))
        if ev.blob_ref and ev.blob_ref not in blob_refs:
            blob_refs.append(ev.blob_ref)
        if ev.event_type == "compaction" and parsed.get("kind") == "shift_handoff":
            _merge_prior_handoff_lists(parsed, steering_notes, blob_refs, child_results)
        elif ev.event_type == "tool_result":
            _collect_wait_targets(parsed, child_results, blob_refs)
        elif ev.event_type == "proposal_resolution" or (
            ev.event_type == "turn_input" and ev.provenance == "human_judgment"
        ):
            note = str(parsed.get("text") or parsed.get("resolution_note") or "").strip()
            if note:
                steering_notes.append(note[:512])
        elif ev.event_type == "llm_output":
            pending_inputs.clear()
            txt = str(parsed.get("text") or "").strip()
            if txt:
                progress_notes.append(txt[:512])
    open_work, open_work_complete, has_more_props, has_more_eas = _collect_open_work(tx, ses=ses)
    return HandoffContext(
        steering_notes[-5:],
        progress_notes[-3:],
        blob_refs[-10:],
        child_results[-10:],
        open_work,
        open_work_complete,
        has_more_props,
        has_more_eas,
        pending_inputs,
    )


def perform_shift_rollover_in_tx(
    tx: SqlWriteHandle,
    *,
    context: HandoffContext,
    ses: SessionRecord,
    lease_epoch: int,
    branch: str,
    head_sha: str | None,
    trace_id: str,
    clock: Clock,
    scrubber: SecretScrubber | None = None,
    blob_store: BlobStore | None = None,
    company_id: str | None = None,
    config: RuntimeConfig | None = None,
) -> tuple[SessionRecord, tuple[str, ...]]:
    """Persist `shift_handoff` compaction, complete old session, and queue continuation session."""
    task_row = tx.fetchone(
        "SELECT title, description, acceptance_criteria FROM tasks WHERE task_id = ?;",
        (ses.task_id,),
    )
    task_title = str(task_row["title"]) if task_row is not None else ""
    task_desc = str(task_row["description"] or "") if task_row is not None else ""
    criteria = (
        str(task_row["acceptance_criteria"])
        if task_row is not None and task_row["acceptance_criteria"] is not None
        else None
    )
    handoff: dict[str, object] = {
        "kind": "shift_handoff",
        "task_id": ses.task_id,
        "task_title": task_title,
        "task_description": task_desc[:4096],
        "acceptance_criteria": criteria[:2048] if criteria else None,
        "steering_notes": context.steering_notes,
        "recent_progress": context.progress_notes,
        "blob_refs": context.blob_refs,
        "child_results": context.child_results,
        "open_work": context.open_work,
        "open_work_coverage_complete": context.open_work_complete,
        "open_work_has_more_proposals": context.has_more_proposals,
        "open_work_has_more_external_actions": context.has_more_external_actions,
        "open_work_truncated_note": (
            "Open work list was truncated at 20 items per kind; query task/session state "
            "for remaining pending proposals or external actions."
            if not context.open_work_complete
            else None
        ),
        "git_branch": branch,
        "head_commit_sha": head_sha,
        "previous_session_id": ses.session_id,
        "turns_completed": ses.turn_count,
    }
    append_session_event(
        tx,
        session_id=ses.session_id,
        event_type="compaction",
        provenance="internal_workspace",
        payload=handoff,
        clock=clock,
        expected_lease_epoch=lease_epoch,
        require_running=True,
        scrubber=scrubber,
    )
    _, sandboxes_to_destroy = _terminate_session_with_bounds(
        tx,
        session_id=ses.session_id,
        target_status="completed",
        trace_id=trace_id,
        clock=clock,
        expected_lease_epoch=lease_epoch,
        scrubber=scrubber,
        blob_store=blob_store,
        company_id=company_id,
        config=config,
    )
    untrusted_hit = tx.fetchone(
        "SELECT 1 AS h FROM session_events "
        "WHERE session_id = ? AND provenance = 'untrusted_external' LIMIT 1;",
        (ses.session_id,),
    )
    handoff_provenance: Provenance = (
        "untrusted_external" if untrusted_hit is not None else "internal_workspace"
    )
    cont = create_session(
        tx,
        task_id=ses.task_id,
        agent_id=ses.agent_id,
        priority_lane=ses.priority_lane,
        isolation_scope="standard",
        clock=clock,
    )
    append_session_event(
        tx,
        session_id=cont.session_id,
        event_type="compaction",
        provenance=handoff_provenance,
        payload=handoff,
        clock=clock,
        scrubber=scrubber,
    )
    for provenance, payload in context.pending_inputs:
        append_session_event(
            tx,
            session_id=cont.session_id,
            event_type="turn_input",
            provenance=provenance,
            payload=payload,
            clock=clock,
            input_kind="carried_forward",
            scrubber=scrubber,
        )
    return cont, sandboxes_to_destroy


def _increment_and_maybe_trip_trigger_breaker(
    tx: SqlWriteHandle,
    *,
    trigger_id: str,
    now_iso: str,
    max_failures: int = _DEFAULT_TRIGGER_BREAKER_THRESHOLD,
) -> None:
    """Increment `consecutive_failures` and atomically trip circuit breaker + anomaly finding."""
    tx.execute(
        "UPDATE triggers SET consecutive_failures = consecutive_failures + 1, "
        "updated_at = ? WHERE trigger_id = ?;",
        (now_iso, trigger_id),
    )
    row = tx.fetchone(
        "SELECT status, consecutive_failures FROM triggers WHERE trigger_id = ?;",
        (trigger_id,),
    )
    if row is None or str(row["status"]) != "active":
        return
    failures = int(row["consecutive_failures"] or 0)
    if failures < max_failures:
        return
    reason = f"circuit_breaker:{failures}_failures"
    tx.execute(
        "UPDATE triggers SET status = 'paused', paused_reason = ?, "
        "version = version + 1, updated_at = ? WHERE trigger_id = ?;",
        (reason, now_iso, trigger_id),
    )
    dedupe_key = f"trigger_circuit_breaker:{trigger_id}"
    existing = tx.fetchone(
        "SELECT finding_id FROM findings WHERE dedupe_key = ? AND status = 'open' LIMIT 1;",
        (dedupe_key,),
    )
    if existing is None:
        summary = (
            f"Trigger '{trigger_id}' paused automatically after "
            f"{failures} consecutive failures ({reason})."
        )
        tx.execute(
            "INSERT INTO findings ("
            "finding_id, kind, dedupe_key, title, summary, evidence_refs_json, "
            "status, created_at, updated_at"
            ") VALUES (?, 'anomaly', ?, ?, ?, ?, 'open', ?, ?);",
            (
                new_id("finding"),
                dedupe_key,
                f"Trigger circuit breaker tripped ({trigger_id})",
                summary,
                canonical_json_dumps([trigger_id]),
                now_iso,
                now_iso,
            ),
        )


def _find_active_root_session(tx: SqlWriteHandle, task_id: str) -> SessionRecord | None:
    row = tx.fetchone(
        "SELECT session_id FROM sessions "
        "WHERE task_id = ? AND parent_session_id IS NULL "
        "AND status IN ('queued', 'running', 'waiting_proposal', 'waiting_async') "
        "LIMIT 1;",
        (task_id,),
    )
    return get_session(tx, str(row["session_id"])) if row is not None else None


def _terminate_session_with_bounds(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    target_status: str,
    trace_id: str,
    clock: Clock,
    expected_lease_epoch: int | None,
    scrubber: SecretScrubber | None = None,
    blob_store: BlobStore | None = None,
    company_id: str | None = None,
    config: RuntimeConfig | None = None,
) -> tuple[SessionRecord, tuple[str, ...]]:
    """Invoke `transition_session_terminal` threading configured blob and child-result bounds."""
    if config is not None:
        return transition_session_terminal(
            tx,
            session_id=session_id,
            target_status="completed" if target_status == "completed" else "failed",
            trace_id=trace_id,
            clock=clock,
            expected_lease_epoch=expected_lease_epoch,
            max_child_result_bytes=config.max_child_result_bytes,
            max_blob_bytes=config.max_blob_bytes,
            max_company_blob_bytes=config.max_company_blob_bytes,
            scrubber=scrubber,
            blob_store=blob_store,
            company_id=company_id,
        )
    return transition_session_terminal(
        tx,
        session_id=session_id,
        target_status="completed" if target_status == "completed" else "failed",
        trace_id=trace_id,
        clock=clock,
        expected_lease_epoch=expected_lease_epoch,
        scrubber=scrubber,
        blob_store=blob_store,
        company_id=company_id,
    )


def _wake_waiting_parent_task_sessions(
    tx: SqlWriteHandle,
    *,
    parent_task_id: str,
    clock: Clock,
    scrubber: SecretScrubber | None = None,
    blob_store: BlobStore | None = None,
    company_id: str | None = None,
    config: RuntimeConfig | None = None,
) -> None:
    """Re-evaluate `waiting_async` sessions of a parent task after a child task terminates."""
    page = tx.fetch_bounded(
        "SELECT session_id FROM sessions "
        "WHERE task_id = ? AND status = 'waiting_async' ORDER BY session_id ASC;",
        (parent_task_id,),
        max_rows=64,
    )
    for row in page.items:
        sid = str(row["session_id"])
        if config is not None:
            evaluate_waiting_session(
                tx,
                session_id=sid,
                clock=clock,
                max_child_result_bytes=config.max_child_result_bytes,
                max_blob_bytes=config.max_blob_bytes,
                max_company_blob_bytes=config.max_company_blob_bytes,
                scrubber=scrubber,
                blob_store=blob_store,
                company_id=company_id,
            )
        else:
            evaluate_waiting_session(
                tx,
                session_id=sid,
                clock=clock,
                scrubber=scrubber,
                blob_store=blob_store,
                company_id=company_id,
            )


def fail_top_level_session_in_tx(
    tx: SqlWriteHandle,
    *,
    ses: SessionRecord,
    lease_epoch: int | None,
    reason: str,
    trace_id: str,
    clock: Clock,
    scrubber: SecretScrubber | None = None,
    blob_store: BlobStore | None = None,
    company_id: str | None = None,
    config: RuntimeConfig | None = None,
) -> tuple[SessionYield, tuple[str, ...]]:
    """Auto-cancel P3 learning tasks cleanly or escalate non-P3 tasks to `deadlock_retry`."""
    now_iso = format_utc(clock.now_utc())
    task_row = tx.fetchone(
        "SELECT priority_lane, trigger_id, title, parent_task_id FROM tasks WHERE task_id = ?;",
        (ses.task_id,),
    )
    task_lane = int(task_row["priority_lane"] or 2) if task_row is not None else 2
    trigger_id = str(task_row["trigger_id"]) if (task_row and task_row["trigger_id"]) else None
    task_title = str(task_row["title"]) if task_row is not None else ses.task_id
    parent_task_id = (
        str(task_row["parent_task_id"]) if (task_row and task_row["parent_task_id"]) else None
    )

    # Lock ordering top-down: triggers -> tasks -> sessions.
    if trigger_id is not None:
        _increment_and_maybe_trip_trigger_breaker(tx, trigger_id=trigger_id, now_iso=now_iso)

    if task_lane == 3:
        tx.execute(
            "UPDATE tasks SET status = 'cancelled', completed_at = ?, "
            "version = version + 1, updated_at = ? WHERE task_id = ?;",
            (now_iso, now_iso, ses.task_id),
        )
        _, sandboxes = _terminate_session_with_bounds(
            tx,
            session_id=ses.session_id,
            target_status="failed",
            trace_id=trace_id,
            clock=clock,
            expected_lease_epoch=lease_epoch,
            scrubber=scrubber,
            blob_store=blob_store,
            company_id=company_id,
            config=config,
        )
        if parent_task_id is not None:
            _wake_waiting_parent_task_sessions(
                tx,
                parent_task_id=parent_task_id,
                clock=clock,
                scrubber=scrubber,
                blob_store=blob_store,
                company_id=company_id,
                config=config,
            )
        return (
            SessionYield(kind="failed", session_id=ses.session_id, reason="p3_auto_cancelled"),
            sandboxes,
        )

    tx.execute(
        "UPDATE tasks SET status = 'waiting_human', version = version + 1, updated_at = ? "
        "WHERE task_id = ?;",
        (now_iso, ses.task_id),
    )
    _, sandboxes = _terminate_session_with_bounds(
        tx,
        session_id=ses.session_id,
        target_status="failed",
        trace_id=trace_id,
        clock=clock,
        expected_lease_epoch=lease_epoch,
        scrubber=scrubber,
        blob_store=blob_store,
        company_id=company_id,
        config=config,
    )
    prop = create_proposal(
        tx,
        task_id=ses.task_id,
        session_id=ses.session_id,
        stop_kind="unresolvable_deadlock",
        action_kind="deadlock_retry",
        required_role="operator",
        summary=f"Task '{task_title}' hit {reason}; steer or cancel.",
        proposed_action={"task_id": ses.task_id, "reason": reason},
        clock=clock,
        scrubber=scrubber,
    )
    return (
        SessionYield(
            kind="waiting_proposal",
            session_id=ses.session_id,
            proposal_id=prop.proposal_id,
            reason=reason,
        ),
        sandboxes,
    )


def fail_task_tree_budget_exhausted_in_tx(
    tx: SqlWriteHandle,
    *,
    ses: SessionRecord,
    lease_epoch: int,
    trace_id: str,
    clock: Clock,
    scrubber: SecretScrubber | None = None,
    blob_store: BlobStore | None = None,
    company_id: str | None = None,
    config: RuntimeConfig | None = None,
) -> tuple[SessionYield, tuple[str, ...]]:
    """Fail the active root session (cascading all descendants) on shared task-tree exhaustion."""
    if ses.parent_session_id is None:
        return fail_top_level_session_in_tx(
            tx,
            ses=ses,
            lease_epoch=lease_epoch,
            reason="task_budget_exhausted",
            trace_id=trace_id,
            clock=clock,
            scrubber=scrubber,
            blob_store=blob_store,
            company_id=company_id,
            config=config,
        )
    root = _find_active_root_session(tx, ses.task_id)
    if root is not None:
        return fail_top_level_session_in_tx(
            tx,
            ses=root,
            lease_epoch=None,
            reason="task_budget_exhausted",
            trace_id=trace_id,
            clock=clock,
            scrubber=scrubber,
            blob_store=blob_store,
            company_id=company_id,
            config=config,
        )
    _, sandboxes = _terminate_session_with_bounds(
        tx,
        session_id=ses.session_id,
        target_status="failed",
        trace_id=trace_id,
        clock=clock,
        expected_lease_epoch=lease_epoch,
        scrubber=scrubber,
        blob_store=blob_store,
        company_id=company_id,
        config=config,
    )
    return SessionYield(
        kind="failed", session_id=ses.session_id, reason="task_budget_exhausted"
    ), sandboxes


async def check_ceilings_or_rollover(
    *,
    company_id: str,
    db: CompanyDatabase,
    git: GitProvider,
    sandbox: SandboxProvider,
    config: RuntimeConfig,
    clock: Clock,
    session_id: str,
    lease_epoch: int,
    limits: SessionLimits,
    grace_turns_used: int,
    had_thrash: bool,
    trace_id: str,
    scrubber: SecretScrubber | None = None,
    blob_store: BlobStore | None = None,
) -> SessionYield | None:
    """Enforce task-tree/session cost, turn/wall/thrash ceilings, grace turns, or rollover."""
    with db.read_conn() as ro:
        snap = get_session(ro, session_id)
        task_row = ro.fetchone("SELECT git_branch FROM tasks WHERE task_id = ?;", (snap.task_id,))
        branch_for_rollover = str(task_row["git_branch"]) if task_row is not None else "main"
    rollover_head_sha = git.head_sha(company_id, branch_for_rollover)

    sandboxes_to_destroy: tuple[str, ...] = ()
    outcome: SessionYield | None = None
    with db.write_tx() as tx:
        ses = get_session(tx, session_id)
        if ses.status != "running" or ses.lease_epoch != lease_epoch:
            return SessionYield(kind="paused", session_id=session_id, reason="lease_lost")
        company = get_company(tx)
        settled_task_micros, reserved_task_micros = _task_tree_spend_breakdown(tx, ses.task_id)
        if settled_task_micros >= company.policy.max_task_cost_micros:
            outcome, sandboxes_to_destroy = fail_task_tree_budget_exhausted_in_tx(
                tx,
                ses=ses,
                lease_epoch=lease_epoch,
                trace_id=trace_id,
                clock=clock,
                scrubber=scrubber,
                blob_store=blob_store,
                company_id=company_id,
                config=config,
            )
        elif settled_task_micros + reserved_task_micros >= company.policy.max_task_cost_micros:
            defer_until = format_utc(
                clock.now_utc() + timedelta(seconds=_CONTENTION_BACKOFF_SECONDS)
            )
            park_session_queued(
                tx,
                session_id=ses.session_id,
                expected_lease_epoch=lease_epoch,
                clock=clock,
                not_before_at=defer_until,
            )
            tx.execute(
                "UPDATE sessions SET wait_spec_json = ? WHERE session_id = ?;",
                (CONTENTION_DEFERRAL_WAIT_SPEC_JSON, ses.session_id),
            )
            sandboxes_to_destroy = (ses.sandbox_id,) if ses.sandbox_id is not None else ()
            outcome = SessionYield(
                kind="contention_backoff",
                session_id=session_id,
                reason="temporary_reservation_contention",
            )
        else:
            eff_max_cost = _effective_session_max_cost_micros(ses, limits.max_session_cost_micros)
            over_cost = (ses.cost_micros + ses.active_reservation_micros) >= eff_max_cost
            eff_max_turns = effective_session_max_turns(ses, limits.max_turns)
            over_turns = ses.turn_count >= eff_max_turns
            eff_max_duration_ms = _effective_session_max_duration_ms(
                ses, limits.max_wall_clock_seconds
            )
            over_wall = ses.active_duration_ms >= eff_max_duration_ms
            if not (over_cost or over_turns or over_wall or had_thrash):
                return None

            if ses.parent_session_id is not None:
                _, sandboxes_to_destroy = _terminate_session_with_bounds(
                    tx,
                    session_id=session_id,
                    target_status="failed",
                    trace_id=trace_id,
                    clock=clock,
                    expected_lease_epoch=lease_epoch,
                    scrubber=scrubber,
                    blob_store=blob_store,
                    company_id=company_id,
                    config=config,
                )
                reason = "child_cost_ceiling" if over_cost else "child_ceiling"
                outcome = SessionYield(kind="failed", session_id=session_id, reason=reason)
            elif (
                not over_cost
                and not had_thrash
                and can_perform_shift_rollover(
                    tx, ses=ses, head_sha=rollover_head_sha, config=config
                )
            ):
                active_children = count_active_children(tx, session_id)
                context = collect_handoff_context(tx, ses=ses) if active_children == 0 else None
                if active_children > 0 and grace_turns_used < 2:
                    append_session_event(
                        tx,
                        session_id=session_id,
                        event_type="system_notice",
                        provenance="internal_workspace",
                        payload={
                            "message": (
                                f"Turn ceiling reached with {active_children} active children; "
                                "call `session_wait` now so children settle before rollover."
                            ),
                        },
                        clock=clock,
                        expected_lease_epoch=lease_epoch,
                        require_running=True,
                        scrubber=scrubber,
                    )
                    outcome = SessionYield(
                        kind="paused", session_id=session_id, reason="grace_turn_granted"
                    )
                elif context is not None and not context.overflow:
                    cont, sandboxes_to_destroy = perform_shift_rollover_in_tx(
                        tx,
                        context=context,
                        ses=ses,
                        lease_epoch=lease_epoch,
                        branch=branch_for_rollover,
                        head_sha=rollover_head_sha,
                        trace_id=trace_id,
                        clock=clock,
                        scrubber=scrubber,
                        blob_store=blob_store,
                        company_id=company_id,
                        config=config,
                    )
                    outcome = SessionYield(
                        kind="rolled_over",
                        session_id=session_id,
                        continuation_session_id=cont.session_id,
                        reason="shift_change_rollover",
                    )
                else:
                    outcome, sandboxes_to_destroy = fail_top_level_session_in_tx(
                        tx,
                        ses=ses,
                        lease_epoch=lease_epoch,
                        reason="handoff_pending_inputs_overflow"
                        if context
                        else "ceiling_exhausted",
                        trace_id=trace_id,
                        clock=clock,
                        scrubber=scrubber,
                        blob_store=blob_store,
                        company_id=company_id,
                        config=config,
                    )
            else:
                reason = (
                    "session_cost_exhausted"
                    if over_cost
                    else ("thrash_detected" if had_thrash else "ceiling_exhausted")
                )
                outcome, sandboxes_to_destroy = fail_top_level_session_in_tx(
                    tx,
                    ses=ses,
                    lease_epoch=lease_epoch,
                    reason=reason,
                    trace_id=trace_id,
                    clock=clock,
                    scrubber=scrubber,
                    blob_store=blob_store,
                    company_id=company_id,
                    config=config,
                )

    for sbx in sandboxes_to_destroy:
        await sandbox.destroy(sbx)
    return outcome
