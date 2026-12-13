"""L4 coordinated off-lock `Task` cascade cancellation with landed-merge convergence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Final, Literal

from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from sourdough.company.merge_checks import (
    find_merge_commit_complete,
    load_approved_merge_receipt,
    resolve_learning_watermark,
)
from sourdough.company.task_publication import settle_publication_inputs
from sourdough.company.task_steer import steer_task as steer_task
from sourdough.company.tasks import (
    TaskRecord,
    WaitOutput,
    get_task,
    wake_parent_sessions_waiting_on_task,
)
from sourdough.company.triggers import check_and_trip_circuit_breaker
from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.errors import ConflictError, SourdoughError
from sourdough.foundation.types import JsonValue, MergeReceipt, canonical_json_dumps
from sourdough.runtime.sessions import transition_session_terminal
from sourdough.security.audit import append_audit_event
from sourdough.security.proposals import cancel_pending_proposals_for_task, get_proposal

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from sourdough.foundation.ports import GitProvider
    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.platform.db.runtime import CompanyDatabase, SqlReadHandle, SqlWriteHandle

_JSON_OBJECT_ADAPTER: Final[TypeAdapter[dict[str, JsonValue]]] = TypeAdapter(dict[str, JsonValue])
_CANCEL_FENCE_TTL_SECONDS: Final[int] = 60
_MAX_COORDINATED_CANCEL_RETRIES: Final[int] = 3
_MAX_GIT_HEAD_RESCAN_ATTEMPTS: Final[int] = 3
_PAGE_BATCH_SIZE: Final[int] = 200


@dataclass(frozen=True, slots=True)
class TaskMergeProbeTarget:
    """Off-lock Git reconciliation candidate for one task."""

    task_id: str
    base_commit_sha: str
    approved_proposals: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class LandedMergeProbe:
    """Authoritative off-lock Git scan outcome for one task."""

    task_id: str
    landed_sha: str | None
    matched_proposal_id: str | None = None
    probed_proposal_ids: frozenset[str] = frozenset()


def _parse_json_object(raw: object) -> dict[str, JsonValue] | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return _JSON_OBJECT_ADAPTER.validate_json(raw)
    except PydanticValidationError:
        return None


def _list_approved_gated_merge_proposals(
    handle: SqlReadHandle | SqlWriteHandle,
    task: TaskRecord,
) -> tuple[tuple[str, str], ...]:
    """Paginate ALL approved `gated_merge` proposals for `task` with pending fulfillments first."""
    collected: list[tuple[int, str, int, str, str]] = []
    last_rowid = 0
    while True:
        rows = handle.fetch_bounded(
            "SELECT rowid, proposal_id, fulfillment_status, resolved_at, proposed_action_json "
            "FROM proposals WHERE task_id = ? AND action_kind = 'gated_merge' "
            "AND status = 'approved' AND rowid > ? ORDER BY rowid ASC LIMIT ?;",
            (task.task_id, last_rowid, _PAGE_BATCH_SIZE + 1),
            max_rows=_PAGE_BATCH_SIZE,
        ).items
        if not rows:
            break
        for row in rows:
            rid = int(row["rowid"] or 0)
            last_rowid = rid
            pid = str(row["proposal_id"])
            pending_rank = 0 if str(row["fulfillment_status"]) == "pending" else 1
            resolved_at = str(row["resolved_at"] or "")
            action = _parse_json_object(row["proposed_action_json"])
            raw_base = action.get("base_main_sha") if action is not None else None
            base_sha = raw_base if isinstance(raw_base, str) and raw_base else task.base_commit_sha
            collected.append((pending_rank, resolved_at, rid, pid, base_sha))
        if len(rows) < _PAGE_BATCH_SIZE:
            break
    pending_items = [c for c in collected if c[0] == 0]
    other_items = [c for c in collected if c[0] != 0]
    pending_items.sort(key=lambda item: (item[1], item[2]), reverse=True)
    other_items.sort(key=lambda item: (item[1], item[2]), reverse=True)
    return tuple((c[3], c[4]) for c in (*pending_items, *other_items))


def _list_child_task_ids_for_cancel(
    handle: SqlReadHandle | SqlWriteHandle,
    parent_task_id: str,
) -> list[str]:
    out: list[str] = []
    last_rowid = 0
    while True:
        rows = handle.fetch_bounded(
            "SELECT rowid, task_id FROM tasks WHERE parent_task_id = ? "
            "AND rowid > ? ORDER BY rowid ASC LIMIT ?;",
            (parent_task_id, last_rowid, _PAGE_BATCH_SIZE + 1),
            max_rows=_PAGE_BATCH_SIZE,
        ).items
        if not rows:
            break
        for row in rows:
            last_rowid = int(row["rowid"] or 0)
            out.append(str(row["task_id"]))
        if len(rows) < _PAGE_BATCH_SIZE:
            break
    return out


def _collect_cancel_subtree_tasks(
    handle: SqlReadHandle | SqlWriteHandle,
    root_task_id: str,
) -> list[TaskRecord]:
    root = get_task(handle, root_task_id)
    if root.status == "done":
        return []
    result: list[TaskRecord] = []
    queue: list[TaskRecord] = [root]
    seen: set[str] = {root.task_id}
    while queue:
        cur = queue.pop(0)
        result.append(cur)
        for child_id in _list_child_task_ids_for_cancel(handle, cur.task_id):
            if child_id in seen:
                continue
            seen.add(child_id)
            queue.append(get_task(handle, child_id))
    return result


def collect_cancel_merge_targets(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    task_id: str,
) -> tuple[TaskMergeProbeTarget, ...]:
    """Collect all subtree merge-reconciliation candidates (including unconfirmed cancelled)."""
    targets: list[TaskMergeProbeTarget] = []
    for task in _collect_cancel_subtree_tasks(handle, task_id):
        if task.status == "done" or (task.status == "cancelled" and task.rollback_ref is not None):
            continue
        approved = _list_approved_gated_merge_proposals(handle, task)
        targets.append(
            TaskMergeProbeTarget(
                task_id=task.task_id,
                base_commit_sha=task.base_commit_sha,
                approved_proposals=approved,
            )
        )
    return tuple(targets)


def _probe_single_target(
    git: GitProvider,
    *,
    company_id: str,
    target: TaskMergeProbeTarget,
) -> LandedMergeProbe:
    probed_ids = frozenset(pid for pid, _ in target.approved_proposals)
    direct_sha = find_merge_commit_complete(git, company_id, target.task_id, target.base_commit_sha)
    if direct_sha is not None:
        return LandedMergeProbe(
            task_id=target.task_id,
            landed_sha=direct_sha,
            matched_proposal_id=None,
            probed_proposal_ids=probed_ids,
        )
    for pid, base_sha in target.approved_proposals:
        prop_sha = find_merge_commit_complete(git, company_id, pid, base_sha)
        if prop_sha is not None:
            return LandedMergeProbe(
                task_id=target.task_id,
                landed_sha=prop_sha,
                matched_proposal_id=pid,
                probed_proposal_ids=probed_ids,
            )
    return LandedMergeProbe(
        task_id=target.task_id,
        landed_sha=None,
        matched_proposal_id=None,
        probed_proposal_ids=probed_ids,
    )


def probe_landed_merges(
    git: GitProvider,
    *,
    company_id: str,
    targets: Sequence[TaskMergeProbeTarget],
) -> dict[str, LandedMergeProbe]:
    """Scan `main` outside SQLite locks, failing closed if `main` keeps moving across rescans."""
    if not targets:
        return {}
    for _ in range(_MAX_GIT_HEAD_RESCAN_ATTEMPTS):
        head_before = git.head_sha(company_id, "main")
        probes = {
            target.task_id: _probe_single_target(git, company_id=company_id, target=target)
            for target in targets
        }
        head_after = git.head_sha(company_id, "main")
        if head_after == head_before:
            return probes
    raise ConflictError(
        "merge_reconciliation_required",
        "main branch advanced during all cancellation merge-reconciliation probe attempts.",
    )


def _load_persisted_merge_gate_receipt(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    task_id: str,
    merge_id: str,
    expected_diff_digest: str | None = None,
) -> MergeReceipt | None:
    """Recover the latest pre-merge `merge_gate_receipt` event bound to `merge_id`."""
    cursor_rowid: int | None = None
    while True:
        if cursor_rowid is None:
            rows = handle.fetch_bounded(
                "SELECT e.rowid, e.payload_json FROM session_events e "
                "JOIN sessions s ON s.session_id = e.session_id "
                "WHERE s.task_id = ? AND e.event_type = 'merge_gate_receipt' "
                "ORDER BY e.rowid DESC LIMIT ?;",
                (task_id, _PAGE_BATCH_SIZE + 1),
                max_rows=_PAGE_BATCH_SIZE,
            ).items
        else:
            rows = handle.fetch_bounded(
                "SELECT e.rowid, e.payload_json FROM session_events e "
                "JOIN sessions s ON s.session_id = e.session_id "
                "WHERE s.task_id = ? AND e.event_type = 'merge_gate_receipt' AND e.rowid < ? "
                "ORDER BY e.rowid DESC LIMIT ?;",
                (task_id, cursor_rowid, _PAGE_BATCH_SIZE + 1),
                max_rows=_PAGE_BATCH_SIZE,
            ).items
        if not rows:
            return None
        for row in rows:
            cursor_rowid = int(row["rowid"] or 0)
            payload = _parse_json_object(row["payload_json"])
            if payload is None or str(payload.get("merge_id") or "") != merge_id:
                continue
            raw_receipt = payload.get("receipt")
            if not isinstance(raw_receipt, dict):
                continue
            try:
                parsed = MergeReceipt.model_validate(raw_receipt)
            except PydanticValidationError:
                continue
            if (
                expected_diff_digest is not None
                and parsed.diff_digest_sha256 != expected_diff_digest
            ):
                continue
            return parsed
        if len(rows) < _PAGE_BATCH_SIZE:
            return None


def _resolve_recovered_merge_receipt(
    tx: SqlReadHandle | SqlWriteHandle,
    *,
    task: TaskRecord,
    landed_sha: str,
    matched_proposal_id: str | None,
) -> MergeReceipt:
    if matched_proposal_id is not None:
        prop = get_proposal(tx, matched_proposal_id)
        action = _parse_json_object(prop.proposed_action_json)
        if action is not None and isinstance(action.get("merge_receipt"), dict):
            return load_approved_merge_receipt(prop, task).model_copy(
                update={"commit_sha": landed_sha}
            )
        persisted = _load_persisted_merge_gate_receipt(
            tx, task_id=task.task_id, merge_id=matched_proposal_id
        )
        if persisted is not None:
            return persisted.model_copy(update={"commit_sha": landed_sha})
        raw_digest = action.get("diff_digest_sha256") if action is not None else None
        expected_digest = raw_digest if isinstance(raw_digest, str) else None
        if expected_digest is not None:
            task_event_rec = _load_persisted_merge_gate_receipt(
                tx,
                task_id=task.task_id,
                merge_id=task.task_id,
                expected_diff_digest=expected_digest,
            )
            if task_event_rec is not None:
                return task_event_rec.model_copy(update={"commit_sha": landed_sha})
        return load_approved_merge_receipt(prop, task).model_copy(update={"commit_sha": landed_sha})

    persisted_direct = _load_persisted_merge_gate_receipt(
        tx, task_id=task.task_id, merge_id=task.task_id
    )
    if persisted_direct is not None:
        return persisted_direct.model_copy(update={"commit_sha": landed_sha})
    if task.merge_receipt_json:
        return MergeReceipt.model_validate_json(task.merge_receipt_json).model_copy(
            update={"commit_sha": landed_sha}
        )
    return MergeReceipt(
        checks_executed=0, checks_passed=0, commit_sha=landed_sha, coverage_complete=False
    )


def _task_has_uncertain_merge_state(
    tx: SqlWriteHandle,
    *,
    task: TaskRecord,
    approved_proposal_ids: frozenset[str],
) -> bool:
    if task.merge_receipt_json is not None or bool(approved_proposal_ids):
        return True
    pending_fulfillment = tx.fetchone(
        "SELECT 1 AS hit FROM proposals WHERE task_id = ? AND fulfillment_status = 'pending' "
        "LIMIT 1;",
        (task.task_id,),
    )
    if pending_fulfillment is not None:
        return True
    receipt_ev = tx.fetchone(
        "SELECT 1 AS hit FROM session_events e "
        "JOIN sessions s ON s.session_id = e.session_id "
        "WHERE s.task_id = ? AND e.event_type = 'merge_gate_receipt' LIMIT 1;",
        (task.task_id,),
    )
    return receipt_ev is not None


def _cancel_held_external_actions_for_task(
    tx: SqlWriteHandle,
    *,
    task_id: str,
    now_iso: str,
) -> None:
    tx.execute(
        "UPDATE external_actions SET status = 'cancelled', updated_at = ? "
        "WHERE status = 'held' AND session_id IN ("
        "SELECT session_id FROM sessions WHERE task_id = ?"
        ");",
        (now_iso, task_id),
    )


def _terminate_active_sessions_for_task_in_tx(
    tx: SqlWriteHandle,
    *,
    task_id: str,
    target_status: Literal["completed", "cancelled"],
    trace_id: str,
    clock: Clock,
    scrubber: SecretScrubber | None,
) -> list[str]:
    sandboxes: list[str] = []
    while True:
        ses_page = tx.fetch_bounded(
            "SELECT session_id FROM sessions WHERE task_id = ? "
            "AND status IN ('queued', 'running', 'waiting_proposal', 'waiting_async');",
            (task_id,),
            max_rows=_PAGE_BATCH_SIZE,
        )
        if not ses_page.items:
            break
        for row in ses_page.items:
            _, sbx = transition_session_terminal(
                tx,
                session_id=str(row["session_id"]),
                target_status=target_status,
                trace_id=trace_id,
                clock=clock,
                scrubber=scrubber,
            )
            sandboxes.extend(sbx)
    return sandboxes


def _advance_trigger_on_task_done(
    tx: SqlWriteHandle,
    *,
    task: TaskRecord,
    now_iso: str,
) -> None:
    """Reset trigger failures/coalescing and advance learning watermark on task completion."""
    if task.trigger_id is None:
        return
    tx.execute(
        "UPDATE triggers SET consecutive_failures = 0, coalesced_since = NULL, "
        "version = version + 1, updated_at = ? WHERE trigger_id = ?;",
        (now_iso, task.trigger_id),
    )
    if not task.learning_context_json:
        return
    lctx = _parse_json_object(task.learning_context_json)
    trig_row = tx.fetchone(
        "SELECT spec_json FROM triggers WHERE trigger_id = ?;",
        (task.trigger_id,),
    )
    if trig_row is None or lctx is None:
        return
    spec = _parse_json_object(trig_row["spec_json"])
    if spec is None:
        return
    new_wm = resolve_learning_watermark(spec=spec, lctx=lctx)
    if new_wm is not None:
        spec["watermark_at"] = new_wm
    launch_model = lctx.get("launch_model_preference")
    if isinstance(launch_model, str) and launch_model:
        spec["last_seen_model_preference"] = launch_model
    spec["consecutive_deferred_days"] = 0
    tx.execute(
        "UPDATE triggers SET spec_json = ?, version = version + 1, updated_at = ? "
        "WHERE trigger_id = ?;",
        (canonical_json_dumps(spec), now_iso, task.trigger_id),
    )


def record_task_completion_in_tx(
    tx: SqlWriteHandle,
    *,
    task: TaskRecord,
    receipt: MergeReceipt,
    now_iso: str,
    clock: Clock,
    wait_output: WaitOutput | None,
    scrubber: SecretScrubber | None,
) -> None:
    """Commit one verified outcome and advance its dependents in the same transaction."""
    if (
        task.status == "done" or task.rollback_ref is not None
    ) and task.rollback_ref != receipt.commit_sha:
        raise ConflictError(
            "merge_reconciliation_required",
            f"Task '{task.task_id}' already records a different commit.",
        )
    tx.execute(
        "UPDATE tasks SET status = 'done', rollback_ref = ?, merge_receipt_json = ?, "
        "completed_at = COALESCE(completed_at, ?), version = version + 1, updated_at = ? "
        "WHERE task_id = ?;",
        (receipt.commit_sha, receipt.model_dump_json(), now_iso, now_iso, task.task_id),
    )
    _advance_trigger_on_task_done(tx, task=task, now_iso=now_iso)
    if task.parent_task_id is not None:
        wake_parent_sessions_waiting_on_task(
            tx,
            parent_task_id=task.parent_task_id,
            clock=clock,
            wait_output=wait_output,
            scrubber=scrubber,
        )


def _record_trigger_on_task_cancelled(
    tx: SqlWriteHandle,
    *,
    task: TaskRecord,
    clock: Clock,
    now_iso: str,
) -> None:
    if task.trigger_id is None:
        return
    trig_row = tx.fetchone(
        "SELECT spec_json FROM triggers WHERE trigger_id = ?;",
        (task.trigger_id,),
    )
    if trig_row is None:
        return
    spec = _parse_json_object(trig_row["spec_json"]) or {}
    is_learning = spec.get("task_template") == "learning" or task.learning_context_json is not None
    if is_learning:
        tx.execute(
            "UPDATE triggers SET consecutive_failures = consecutive_failures + 1, "
            "coalesced_since = NULL, version = version + 1, updated_at = ? "
            "WHERE trigger_id = ?;",
            (now_iso, task.trigger_id),
        )
        check_and_trip_circuit_breaker(tx, trigger_id=task.trigger_id, clock=clock)
    else:
        tx.execute(
            "UPDATE triggers SET coalesced_since = NULL, version = version + 1, updated_at = ? "
            "WHERE trigger_id = ?;",
            (now_iso, task.trigger_id),
        )


def _converge_landed_merge_before_cancel(
    tx: SqlWriteHandle,
    *,
    task: TaskRecord,
    landed_sha: str,
    matched_proposal_id: str | None,
    actor_type: str,
    actor_id: str,
    device_id: str | None,
    trace_id: str,
    clock: Clock,
    branches_to_delete: list[str] | None,
    wait_output: WaitOutput | None = None,
    scrubber: SecretScrubber | None = None,
) -> tuple[TaskRecord, tuple[str, ...]]:
    now_iso = format_utc(clock.now_utc())
    receipt = _resolve_recovered_merge_receipt(
        tx, task=task, landed_sha=landed_sha, matched_proposal_id=matched_proposal_id
    )
    sandboxes = _terminate_active_sessions_for_task_in_tx(
        tx,
        task_id=task.task_id,
        target_status="completed",
        trace_id=trace_id,
        clock=clock,
        scrubber=scrubber,
    )
    if matched_proposal_id is not None:
        tx.execute(
            "UPDATE proposals SET fulfillment_status = 'completed', "
            "fulfillment_lease_holder = NULL, fulfillment_lease_expires_at = NULL, "
            "fulfillment_lease_epoch = fulfillment_lease_epoch + 1 "
            "WHERE proposal_id = ?;",
            (matched_proposal_id,),
        )
    tx.execute(
        "UPDATE proposals SET fulfillment_status = 'cancelled', "
        "fulfillment_lease_holder = NULL, fulfillment_lease_expires_at = NULL, "
        "fulfillment_lease_epoch = fulfillment_lease_epoch + 1 "
        "WHERE task_id = ? AND fulfillment_status = 'pending';",
        (task.task_id,),
    )
    cancel_pending_proposals_for_task(tx, task_id=task.task_id, clock=clock)
    _cancel_held_external_actions_for_task(tx, task_id=task.task_id, now_iso=now_iso)
    record_task_completion_in_tx(
        tx,
        task=task,
        receipt=receipt,
        now_iso=now_iso,
        clock=clock,
        wait_output=wait_output,
        scrubber=scrubber,
    )
    if matched_proposal_id is None:
        settle_publication_inputs(
            tx,
            task=task,
            commit_sha=landed_sha,
            now_iso=now_iso,
            trace_id=trace_id,
            clock=clock,
            scrubber=scrubber,
            cancelled=True,
        )
    append_audit_event(
        tx,
        actor_type=actor_type,
        actor_id=actor_id,
        device_id=device_id,
        event_name="task.merge.converged_on_cancel",
        target_ref=task.task_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
        details={"commit_sha": landed_sha, "proposal_id": matched_proposal_id or ""},
    )
    if branches_to_delete is not None:
        branches_to_delete.append(task.git_branch)
    return get_task(tx, task.task_id), tuple(sandboxes)


def _resolve_verified_probe_in_tx(
    tx: SqlWriteHandle,
    *,
    task: TaskRecord,
    landed_merge_probes: Mapping[str, LandedMergeProbe] | None,
) -> LandedMergeProbe | None:
    approved_ids = frozenset(pid for pid, _ in _list_approved_gated_merge_proposals(tx, task))
    probe = landed_merge_probes.get(task.task_id) if landed_merge_probes is not None else None
    if probe is None:
        if landed_merge_probes is not None or _task_has_uncertain_merge_state(
            tx, task=task, approved_proposal_ids=approved_ids
        ):
            raise ConflictError(
                "merge_reconciliation_required",
                f"Task '{task.task_id}' requires authoritative off-lock Git merge probes "
                "before cancellation.",
            )
        return None
    if approved_ids - probe.probed_proposal_ids:
        raise ConflictError(
            "merge_reconciliation_required",
            f"Task '{task.task_id}' gained new approved gated_merge proposals after probing.",
        )
    return probe


def cancel_task_cascade(
    tx: SqlWriteHandle,
    *,
    task_id: str,
    actor_type: str,
    actor_id: str,
    trace_id: str,
    clock: Clock,
    device_id: str | None = None,
    landed_merge_probes: Mapping[str, LandedMergeProbe] | None = None,
    branches_to_delete: list[str] | None = None,
    wait_output: WaitOutput | None = None,
    scrubber: SecretScrubber | None = None,
    _is_root: bool = True,
) -> tuple[TaskRecord, tuple[str, ...]]:
    """Pure-SQLite cascade cancel or landed-merge convergence using precomputed Git probes."""
    current = get_task(tx, task_id)
    if _is_root and current.status == "done":
        return current, ()

    now_iso = format_utc(clock.now_utc())
    sandboxes: list[str] = []

    for child_id in _list_child_task_ids_for_cancel(tx, task_id):
        _, child_sbx = cancel_task_cascade(
            tx,
            task_id=child_id,
            actor_type=actor_type,
            actor_id=actor_id,
            trace_id=trace_id,
            clock=clock,
            device_id=device_id,
            landed_merge_probes=landed_merge_probes,
            branches_to_delete=branches_to_delete,
            wait_output=wait_output,
            scrubber=scrubber,
            _is_root=False,
        )
        sandboxes.extend(child_sbx)

    if current.status == "done":
        return current, tuple(sandboxes)

    probe = _resolve_verified_probe_in_tx(tx, task=current, landed_merge_probes=landed_merge_probes)
    if probe is not None and probe.landed_sha is not None:
        converged, conv_sbx = _converge_landed_merge_before_cancel(
            tx,
            task=current,
            landed_sha=probe.landed_sha,
            matched_proposal_id=probe.matched_proposal_id,
            actor_type=actor_type,
            actor_id=actor_id,
            device_id=device_id,
            trace_id=trace_id,
            clock=clock,
            branches_to_delete=branches_to_delete,
            wait_output=wait_output,
            scrubber=scrubber,
        )
        sandboxes.extend(conv_sbx)
        return converged, tuple(sandboxes)

    if current.status == "cancelled":
        return current, tuple(sandboxes)

    sandboxes.extend(
        _terminate_active_sessions_for_task_in_tx(
            tx,
            task_id=task_id,
            target_status="cancelled",
            trace_id=trace_id,
            clock=clock,
            scrubber=scrubber,
        )
    )
    cancel_pending_proposals_for_task(tx, task_id=task_id, clock=clock)
    _cancel_held_external_actions_for_task(tx, task_id=task_id, now_iso=now_iso)
    tx.execute(
        "UPDATE proposals SET fulfillment_status = 'cancelled', "
        "fulfillment_lease_holder = NULL, fulfillment_lease_expires_at = NULL, "
        "fulfillment_lease_epoch = fulfillment_lease_epoch + 1 "
        "WHERE task_id = ? AND fulfillment_status = 'pending';",
        (task_id,),
    )
    tx.execute(
        "UPDATE tasks SET status = 'cancelled', completed_at = ?, "
        "version = version + 1, updated_at = ? WHERE task_id = ?;",
        (now_iso, now_iso, task_id),
    )
    _record_trigger_on_task_cancelled(tx, task=current, clock=clock, now_iso=now_iso)
    if current.parent_task_id is not None:
        wake_parent_sessions_waiting_on_task(
            tx,
            parent_task_id=current.parent_task_id,
            clock=clock,
            wait_output=wait_output,
            scrubber=scrubber,
        )
    append_audit_event(
        tx,
        actor_type=actor_type,
        actor_id=actor_id,
        device_id=device_id,
        event_name="task.cancelled",
        target_ref=task_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
    )
    return get_task(tx, task_id), tuple(sandboxes)


def _fence_subtree_for_cancel_in_tx(
    tx: SqlWriteHandle,
    *,
    tasks: Sequence[TaskRecord],
    fence_holder: str,
    now_iso: str,
    fence_until_iso: str,
) -> list[str]:
    fenced_sandboxes: list[str] = []
    for task in tasks:
        if task.status in {"done", "cancelled"}:
            continue
        last_rowid = 0
        while True:
            sbx_rows = tx.fetch_bounded(
                "SELECT rowid, sandbox_id FROM sessions "
                "WHERE task_id = ? AND sandbox_id IS NOT NULL "
                "AND status = 'running' AND rowid > ? ORDER BY rowid ASC LIMIT ?;",
                (task.task_id, last_rowid, _PAGE_BATCH_SIZE + 1),
                max_rows=_PAGE_BATCH_SIZE,
            ).items
            if not sbx_rows:
                break
            for row in sbx_rows:
                last_rowid = int(row["rowid"] or last_rowid)
                if row["sandbox_id"] is not None:
                    fenced_sandboxes.append(str(row["sandbox_id"]))
            if len(sbx_rows) < _PAGE_BATCH_SIZE:
                break
        tx.execute(
            "UPDATE sessions SET lease_epoch = lease_epoch + 1, "
            "not_before_at = CASE WHEN not_before_at IS NOT NULL AND not_before_at > ? "
            "THEN not_before_at ELSE ? END, updated_at = ? "
            "WHERE task_id = ? AND status IN ('queued', 'waiting_async', 'waiting_proposal');",
            (fence_until_iso, fence_until_iso, now_iso, task.task_id),
        )
        tx.execute(
            "UPDATE sessions SET status = 'queued', lease_holder = NULL, lease_expires_at = NULL, "
            "sandbox_id = NULL, sandbox_created_at = NULL, lease_epoch = lease_epoch + 1, "
            "not_before_at = CASE WHEN not_before_at IS NOT NULL AND not_before_at > ? "
            "THEN not_before_at ELSE ? END, updated_at = ? "
            "WHERE task_id = ? AND status = 'running';",
            (fence_until_iso, fence_until_iso, now_iso, task.task_id),
        )
        tx.execute(
            "UPDATE proposals SET fulfillment_lease_holder = ?, fulfillment_lease_expires_at = ?, "
            "fulfillment_lease_epoch = fulfillment_lease_epoch + 1 "
            "WHERE task_id = ? AND fulfillment_status = 'pending';",
            (fence_holder, fence_until_iso, task.task_id),
        )
    return fenced_sandboxes


def _release_cancel_fence_in_tx(tx: SqlWriteHandle, *, fence_holder: str) -> None:
    tx.execute(
        "UPDATE proposals SET fulfillment_lease_holder = NULL, "
        "fulfillment_lease_expires_at = NULL WHERE fulfillment_lease_holder = ?;",
        (fence_holder,),
    )


def _snapshot_subtree_session_epochs_in_tx(
    tx: SqlWriteHandle, *, tasks: Sequence[TaskRecord]
) -> dict[str, int]:
    epochs: dict[str, int] = {}
    for task in tasks:
        last_rowid = 0
        while True:
            rows = tx.fetch_bounded(
                "SELECT rowid, session_id, lease_epoch FROM sessions "
                "WHERE task_id = ? AND rowid > ? ORDER BY rowid ASC LIMIT ?;",
                (task.task_id, last_rowid, _PAGE_BATCH_SIZE + 1),
                max_rows=_PAGE_BATCH_SIZE,
            ).items
            if not rows:
                break
            for row in rows:
                last_rowid = int(row["rowid"] or last_rowid)
                epochs[str(row["session_id"])] = int(row["lease_epoch"] or 0)
            if len(rows) < _PAGE_BATCH_SIZE:
                break
    return epochs


def _assert_cancel_fence_intact_in_tx(
    tx: SqlWriteHandle,
    *,
    task_id: str,
    fenced_epochs: Mapping[str, int],
    fence_holder: str,
    fence_until_iso: str,
    clock: Clock,
) -> None:
    if format_utc(clock.now_utc()) >= fence_until_iso:
        raise ConflictError(
            "merge_reconciliation_required",
            "Cancellation fence expired during Git probing; retry reconciliation.",
        )
    live_subtree = _collect_cancel_subtree_tasks(tx, task_id)
    if _snapshot_subtree_session_epochs_in_tx(tx, tasks=live_subtree) != dict(fenced_epochs):
        raise ConflictError(
            "merge_reconciliation_required",
            "Task subtree sessions changed while probing Git; retry cancellation reconciliation.",
        )
    for task in live_subtree:
        if task.status in {"done", "cancelled"}:
            continue
        stolen = tx.fetchone(
            "SELECT 1 FROM proposals WHERE task_id = ? AND fulfillment_status = 'pending' "
            "AND (fulfillment_lease_holder IS NULL OR fulfillment_lease_holder != ?) LIMIT 1;",
            (task.task_id, fence_holder),
        )
        if stolen is not None:
            raise ConflictError(
                "merge_reconciliation_required",
                "Pending fulfillment lease changed during cancellation probe; retry.",
            )


def _probe_merges_or_release_fence(
    db: CompanyDatabase,
    *,
    company_id: str,
    git: GitProvider,
    targets: Sequence[TaskMergeProbeTarget],
    fence_holder: str,
    fenced_sandboxes: Sequence[str],
) -> dict[str, LandedMergeProbe]:
    try:
        return probe_landed_merges(git, company_id=company_id, targets=targets)
    except SourdoughError as exc:
        with db.write_tx() as cleanup_tx:
            _release_cancel_fence_in_tx(cleanup_tx, fence_holder=fence_holder)
        if fenced_sandboxes:
            exc.details["sandboxes_to_destroy"] = list(dict.fromkeys(fenced_sandboxes))
        raise
    except Exception as exc:
        with db.write_tx() as cleanup_tx:
            _release_cancel_fence_in_tx(cleanup_tx, fence_holder=fence_holder)
        if fenced_sandboxes:
            raise ConflictError(
                "cancel_probe_failed",
                f"Cancellation Git probe failed after fencing sandboxes: {exc}",
                details={"sandboxes_to_destroy": list(dict.fromkeys(fenced_sandboxes))},
            ) from exc
        raise


def cancel_task_coordinated(
    db: CompanyDatabase,
    *,
    company_id: str,
    git: GitProvider,
    task_id: str,
    actor_type: str,
    actor_id: str,
    trace_id: str,
    clock: Clock,
    device_id: str | None = None,
    branches_to_delete: list[str] | None = None,
    sandboxes_to_destroy: list[str] | None = None,
    wait_output: WaitOutput | None = None,
    scrubber: SecretScrubber | None = None,
    caller_lease_check: Callable[[SqlWriteHandle], None] | None = None,
) -> tuple[TaskRecord, tuple[str, ...]]:
    """Three-phase cancel: fence writers -> off-lock Git probe -> atomic converge/cancel."""
    fenced_sandboxes: list[str] = []
    for attempt in range(_MAX_COORDINATED_CANCEL_RETRIES):
        fence_holder = f"cancel_fence:{trace_id}:{attempt}"
        now = clock.now_utc()
        now_iso = format_utc(now)
        fence_until_iso = format_utc(now + timedelta(seconds=_CANCEL_FENCE_TTL_SECONDS))
        with db.write_tx() as tx:
            if caller_lease_check is not None:
                caller_lease_check(tx)
            root = get_task(tx, task_id)
            if root.status == "done":
                combined = tuple(dict.fromkeys(fenced_sandboxes))
                return root, combined
            subtree = _collect_cancel_subtree_tasks(tx, task_id)
            newly_fenced = _fence_subtree_for_cancel_in_tx(
                tx,
                tasks=subtree,
                fence_holder=fence_holder,
                now_iso=now_iso,
                fence_until_iso=fence_until_iso,
            )
            fenced_sandboxes.extend(newly_fenced)
            if sandboxes_to_destroy is not None:
                sandboxes_to_destroy.extend(newly_fenced)
            fenced_epochs = _snapshot_subtree_session_epochs_in_tx(tx, tasks=subtree)
            targets = collect_cancel_merge_targets(tx, task_id=task_id)

        probes = _probe_merges_or_release_fence(
            db,
            company_id=company_id,
            git=git,
            targets=targets,
            fence_holder=fence_holder,
            fenced_sandboxes=fenced_sandboxes,
        )

        try:
            with db.write_tx() as tx:
                if caller_lease_check is not None:
                    caller_lease_check(tx)
                _assert_cancel_fence_intact_in_tx(
                    tx,
                    task_id=task_id,
                    fenced_epochs=fenced_epochs,
                    fence_holder=fence_holder,
                    fence_until_iso=fence_until_iso,
                    clock=clock,
                )
                result, phase3_sbx = cancel_task_cascade(
                    tx,
                    task_id=task_id,
                    actor_type=actor_type,
                    actor_id=actor_id,
                    trace_id=trace_id,
                    clock=clock,
                    device_id=device_id,
                    landed_merge_probes=probes,
                    branches_to_delete=branches_to_delete,
                    wait_output=wait_output,
                    scrubber=scrubber,
                )
                if sandboxes_to_destroy is not None:
                    sandboxes_to_destroy.extend(phase3_sbx)
                combined = tuple(dict.fromkeys((*fenced_sandboxes, *phase3_sbx)))
                return result, combined
        except ConflictError as exc:
            if exc.code == "merge_reconciliation_required" and (
                attempt + 1 < _MAX_COORDINATED_CANCEL_RETRIES
            ):
                continue
            with db.write_tx() as cleanup_tx:
                _release_cancel_fence_in_tx(cleanup_tx, fence_holder=fence_holder)
            if fenced_sandboxes:
                exc.details["sandboxes_to_destroy"] = list(dict.fromkeys(fenced_sandboxes))
            raise
    raise ConflictError(
        "merge_reconciliation_required",
        f"Task '{task_id}' changed concurrently during cancellation reconciliation.",
        details={"sandboxes_to_destroy": list(dict.fromkeys(fenced_sandboxes))}
        if fenced_sandboxes
        else None,
    )
