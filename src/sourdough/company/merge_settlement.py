"""L4 lease-independent merge settlement, conflict/deadlock escalation, `[Undo]`, and restore."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final

from pydantic import ValidationError as PydanticValidationError

from sourdough.company.findings import record_finding
from sourdough.company.merge_checks import (
    MergeGateOutcome,
    find_merge_commit_complete,
    load_approved_merge_receipt,
)
from sourdough.company.task_control import (
    _cancel_held_external_actions_for_task,
    _load_persisted_merge_gate_receipt,
    _terminate_active_sessions_for_task_in_tx,
    record_task_completion_in_tx,
)
from sourdough.company.task_publication import settle_publication_inputs
from sourdough.company.tasks import (
    TaskRecord,
    WaitOutput,
    assignment_digest,
    get_task,
    require_settled_dependents,
    wake_parent_sessions_waiting_on_task,
)
from sourdough.company.triggers import check_and_trip_circuit_breaker
from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    StepUpRequiredError,
    ValidationError,
)
from sourdough.foundation.types import (
    AgentPolicy,
    CompanyPolicy,
    MemberRole,
    MergeReceipt,
    Provenance,
)
from sourdough.platform.sovereignty import get_company
from sourdough.runtime.sessions import (
    append_session_event,
    create_session,
    get_session,
    task_has_untrusted_external,
    transition_session_terminal,
)
from sourdough.runtime.trigger_inputs import assert_inputs_current
from sourdough.security.audit import append_audit_event
from sourdough.security.idempotency import insert_idempotency_key_once
from sourdough.security.policy import classify_workspace_path
from sourdough.security.proposals import (
    ProposalRecord,
    cancel_pending_proposals_for_task,
    create_proposal,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.ports import GitDiffResult, GitProvider
    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.platform.db.runtime import CompanyDatabase, SqlWriteHandle

_MAX_UNDO_CAS_RETRIES: Final[int] = 3
_MAX_LATER_TASK_IDS: Final[int] = 50
_MAX_FIRST_PARENT_SCAN: Final[int] = 200
_RESTORE_AUDIT_IDEMPOTENCY_TTL_SECONDS: Final[int] = 86_400 * 30


def _session_has_tool_result_for_call(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    tool_call_id: str,
) -> bool:
    row = tx.fetchone(
        "SELECT 1 AS hit FROM session_events "
        "WHERE session_id = ? AND event_type = 'tool_result' "
        "AND event_seq > COALESCE((SELECT MAX(event_seq) FROM session_events "
        "WHERE session_id = ? AND event_type = 'llm_output'), 0) "
        "AND json_extract(payload_json, '$.tool_call_id') = ? LIMIT 1;",
        (session_id, session_id, tool_call_id),
    )
    return row is not None


def _validate_updated_receipt(
    base_receipt: MergeReceipt,
    updates: dict[str, object],
) -> MergeReceipt:
    merged = {**base_receipt.model_dump(mode="python"), **updates}
    try:
        return MergeReceipt.model_validate(merged)
    except PydanticValidationError as exc:
        raise ValidationError(
            "invalid_merge_receipt",
            f"Updated MergeReceipt failed invariant validation: {exc.errors()[0]['msg']}",
        ) from exc


def _increment_learning_trigger_failure_in_tx(
    tx: SqlWriteHandle,
    *,
    task: TaskRecord,
    clock: Clock,
    now_iso: str,
) -> None:
    if task.trigger_id is None:
        return
    tx.execute(
        "UPDATE triggers SET consecutive_failures = consecutive_failures + 1, "
        "coalesced_since = NULL, version = version + 1, updated_at = ? "
        "WHERE trigger_id = ?;",
        (now_iso, task.trigger_id),
    )
    check_and_trip_circuit_breaker(tx, trigger_id=task.trigger_id, clock=clock)


def handle_merge_conflict_in_tx(
    tx: SqlWriteHandle,
    *,
    task_id: str,
    session_id: str,
    lease_epoch: int,
    conflicting_paths: Sequence[str],
    tool_call_id: str | None = None,
    config: RuntimeConfig,
    trace_id: str,
    clock: Clock,
    wait_output: WaitOutput | None = None,
    scrubber: SecretScrubber | None = None,
) -> tuple[MergeGateOutcome, tuple[str, ...]]:
    """Record rebase conflict under live session lease; auto-cancel P3 or open deadlock_retry."""
    ses = get_session(tx, session_id)
    if ses.status != "running" or ses.lease_epoch != lease_epoch:
        raise ConflictError(
            "session_lease_lost",
            f"Session '{session_id}' lost lease before recording merge conflict.",
        )
    task = get_task(tx, task_id)
    if task.status in {"done", "cancelled"}:
        raise ConflictError("task_terminal", f"Task '{task_id}' is already '{task.status}'.")

    now_iso = format_utc(clock.now_utc())
    next_attempts = task.merge_rebase_attempts + 1
    tx.execute(
        "UPDATE tasks SET merge_rebase_attempts = ?, version = version + 1, updated_at = ? "
        "WHERE task_id = ?;",
        (next_attempts, now_iso, task.task_id),
    )
    if next_attempts < config.max_merge_rebase_attempts:
        return (
            MergeGateOutcome(
                status="merge_conflict",
                details={"conflicting_paths": list(conflicting_paths)},
            ),
            (),
        )

    if tool_call_id is not None:
        append_session_event(
            tx,
            session_id=session_id,
            event_type="tool_result",
            provenance="internal_workspace",
            payload={
                "tool_call_id": tool_call_id,
                "tool_name": "task_complete",
                "status": "error",
                "result": {
                    "status": "merge_conflict",
                    "conflicting_paths": list(conflicting_paths),
                },
            },
            clock=clock,
            expected_lease_epoch=lease_epoch,
            require_running=True,
            scrubber=scrubber,
        )
    _, sandboxes = transition_session_terminal(
        tx,
        session_id=session_id,
        target_status="failed",
        trace_id=trace_id,
        clock=clock,
        expected_lease_epoch=lease_epoch,
        scrubber=scrubber,
    )
    if task.priority_lane == 3:
        tx.execute(
            "UPDATE tasks SET status = 'cancelled', completed_at = ?, "
            "version = version + 1, updated_at = ? WHERE task_id = ?;",
            (now_iso, now_iso, task.task_id),
        )
        _increment_learning_trigger_failure_in_tx(tx, task=task, clock=clock, now_iso=now_iso)
        if task.parent_task_id is not None:
            wake_parent_sessions_waiting_on_task(
                tx,
                parent_task_id=task.parent_task_id,
                clock=clock,
                wait_output=wait_output,
                scrubber=scrubber,
            )
        append_audit_event(
            tx,
            actor_type="system",
            actor_id="merge_gate",
            event_name="task.p3_rebase_exhausted",
            target_ref=task.task_id,
            outcome="failed",
            trace_id=trace_id,
            clock=clock,
            details={"conflicting_paths": list(conflicting_paths)},
        )
        return (
            MergeGateOutcome(
                status="merge_conflict",
                details={"p3_auto_cancelled": True, "paths": list(conflicting_paths)},
            ),
            sandboxes,
        )

    tx.execute(
        "UPDATE tasks SET status = 'waiting_human', version = version + 1, updated_at = ? "
        "WHERE task_id = ?;",
        (now_iso, task.task_id),
    )
    prop = create_proposal(
        tx,
        task_id=task.task_id,
        session_id=session_id,
        stop_kind="unresolvable_deadlock",
        action_kind="deadlock_retry",
        required_role="operator",
        summary=(f"Merge conflicts persisted on '{task.title}': {', '.join(conflicting_paths)}"),
        proposed_action={"conflicting_paths": list(conflicting_paths)},
        clock=clock,
        scrubber=scrubber,
    )
    return (
        MergeGateOutcome(
            status="gated_proposal",
            proposal_id=prop.proposal_id,
            details={"conflicting_paths": list(conflicting_paths)},
        ),
        sandboxes,
    )


def escalate_gated_merge_proposal_in_tx(
    tx: SqlWriteHandle,
    *,
    task: TaskRecord,
    session_id: str,
    lease_epoch: int,
    base_main_sha: str,
    head_commit_sha: str,
    diff: GitDiffResult,
    receipt: MergeReceipt,
    summary: str,
    trace_id: str,
    clock: Clock,
    tool_call_id: str | None = None,
    scrubber: SecretScrubber | None = None,
) -> tuple[str, tuple[str, ...]]:
    """Atomically persist receipt, open owner `gated_merge` proposal, and complete session."""
    now_iso = format_utc(clock.now_utc())
    receipt_payload = json.loads(receipt.model_dump_json())
    append_session_event(
        tx,
        session_id=session_id,
        event_type="merge_gate_receipt",
        provenance="internal_workspace",
        payload={"merge_id": task.task_id, "receipt": receipt_payload},
        clock=clock,
        expected_lease_epoch=lease_epoch,
        require_running=True,
    )
    prop = create_proposal(
        tx,
        task_id=task.task_id,
        session_id=session_id,
        stop_kind="authority_expansion",
        action_kind="gated_merge",
        required_role="owner",
        summary=summary,
        proposed_action={
            "branch": task.git_branch,
            "assignment_sha256": assignment_digest(task),
            "base_main_sha": base_main_sha,
            "head_commit_sha": head_commit_sha,
            "diff_digest_sha256": diff.diff_digest_sha256,
            "changed_paths": list(diff.changed_paths),
            "merge_receipt": receipt_payload,
        },
        clock=clock,
        scrubber=scrubber,
    )
    if tool_call_id is not None:
        append_session_event(
            tx,
            session_id=session_id,
            event_type="tool_result",
            provenance="internal_workspace",
            payload={
                "tool_call_id": tool_call_id,
                "tool_name": "task_complete",
                "status": "ok",
                "result": {"status": "gated_proposal", "proposal_id": prop.proposal_id},
            },
            clock=clock,
            expected_lease_epoch=lease_epoch,
            require_running=True,
            scrubber=scrubber,
        )
    _, sandboxes = transition_session_terminal(
        tx,
        session_id=session_id,
        target_status="completed",
        trace_id=trace_id,
        clock=clock,
        expected_lease_epoch=lease_epoch,
        scrubber=scrubber,
    )
    tx.execute(
        "UPDATE tasks SET status = 'waiting_human', merge_receipt_json = ?, "
        "version = version + 1, updated_at = ? WHERE task_id = ?;",
        (receipt.model_dump_json(), now_iso, task.task_id),
    )
    return prop.proposal_id, sandboxes


def _append_task_complete_tool_result_once(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    tool_call_id: str | None,
    commit_sha: str | None,
    clock: Clock,
    scrubber: SecretScrubber | None,
    expected_lease_epoch: int | None,
) -> None:
    if tool_call_id is None or _session_has_tool_result_for_call(
        tx, session_id=session_id, tool_call_id=tool_call_id
    ):
        return
    append_session_event(
        tx,
        session_id=session_id,
        event_type="tool_result",
        provenance="internal_workspace",
        payload={
            "tool_call_id": tool_call_id,
            "tool_name": "task_complete",
            "status": "ok",
            "result": {
                "status": "merged" if commit_sha is not None else "zero_diff",
                "commit_sha": commit_sha,
            },
        },
        clock=clock,
        expected_lease_epoch=expected_lease_epoch,
        require_running=(expected_lease_epoch is not None),
        scrubber=scrubber,
    )


def _retire_task_sessions_on_landed_merge_in_tx(
    tx: SqlWriteHandle,
    *,
    task_id: str,
    trace_id: str,
    clock: Clock,
    now_iso: str,
    scrubber: SecretScrubber | None,
) -> tuple[str, ...]:
    sandboxes = _terminate_active_sessions_for_task_in_tx(
        tx,
        task_id=task_id,
        target_status="completed",
        trace_id=trace_id,
        clock=clock,
        scrubber=scrubber,
    )
    cancel_pending_proposals_for_task(tx, task_id=task_id, clock=clock)
    _cancel_held_external_actions_for_task(tx, task_id=task_id, now_iso=now_iso)
    return tuple(dict.fromkeys(sandboxes))


def commit_task_done_lease_independent(
    db: CompanyDatabase,
    *,
    task: TaskRecord,
    session_id: str,
    agent_id: str,
    commit_sha: str | None,
    receipt: MergeReceipt,
    trace_id: str,
    clock: Clock,
    recovered: bool = False,
    expected_lease_epoch: int | None = None,
    tool_call_id: str | None = None,
    scrubber: SecretScrubber | None = None,
    wait_output: WaitOutput | None = None,
) -> tuple[TaskRecord, tuple[str, ...]]:
    """Commit landed merge lease-independently; fence new zero-diff completions by live lease."""
    bound_receipt = _validate_updated_receipt(receipt, {"commit_sha": commit_sha})
    with db.write_tx() as tx:
        now_iso = format_utc(clock.now_utc())
        live_task = get_task(tx, task.task_id)
        if live_task.status == "done" and live_task.rollback_ref == commit_sha:
            sandboxes = (
                _retire_task_sessions_on_landed_merge_in_tx(
                    tx,
                    task_id=task.task_id,
                    trace_id=trace_id,
                    clock=clock,
                    now_iso=now_iso,
                    scrubber=scrubber,
                )
                if commit_sha is not None
                else ()
            )
            return live_task, sandboxes

        if commit_sha is None:
            company = get_company(tx)
            if company.status != "active" or company.paused:
                raise ConflictError("company_paused", "Company paused before zero-diff completion.")
            if live_task.status in {"done", "cancelled"}:
                raise ConflictError(
                    "task_terminal",
                    f"Task '{task.task_id}' is already '{live_task.status}'.",
                )
            if expected_lease_epoch is None:
                raise ConflictError(
                    "session_lease_required",
                    "Zero-diff task completion requires a live expected_lease_epoch.",
                )
            ses = get_session(tx, session_id)
            if (
                ses.status != "running"
                or ses.lease_epoch != expected_lease_epoch
                or ses.lease_expires_at is None
                or ses.lease_expires_at <= now_iso
            ):
                raise ConflictError(
                    "session_lease_lost",
                    f"Session '{session_id}' lost lease before zero-diff completion.",
                )
            assert_inputs_current(tx, live_task.task_id)
            require_settled_dependents(tx, live_task.task_id)
            _append_task_complete_tool_result_once(
                tx,
                session_id=session_id,
                tool_call_id=tool_call_id,
                commit_sha=None,
                clock=clock,
                scrubber=scrubber,
                expected_lease_epoch=expected_lease_epoch,
            )
            _, sandboxes = transition_session_terminal(
                tx,
                session_id=session_id,
                target_status="completed",
                trace_id=trace_id,
                clock=clock,
                expected_lease_epoch=expected_lease_epoch,
                scrubber=scrubber,
                blob_store=wait_output.blob_store if wait_output else None,
                company_id=wait_output.company_id if wait_output else None,
            )
        else:
            _append_task_complete_tool_result_once(
                tx,
                session_id=session_id,
                tool_call_id=tool_call_id,
                commit_sha=commit_sha,
                clock=clock,
                scrubber=scrubber,
                expected_lease_epoch=None,
            )
            settle_publication_inputs(
                tx,
                task=live_task,
                commit_sha=commit_sha,
                now_iso=now_iso,
                trace_id=trace_id,
                clock=clock,
                scrubber=scrubber,
            )
            sandboxes = _retire_task_sessions_on_landed_merge_in_tx(
                tx,
                task_id=task.task_id,
                trace_id=trace_id,
                clock=clock,
                now_iso=now_iso,
                scrubber=scrubber,
            )

        record_task_completion_in_tx(
            tx,
            task=live_task,
            receipt=bound_receipt,
            now_iso=now_iso,
            clock=clock,
            wait_output=wait_output,
            scrubber=scrubber,
        )
        append_audit_event(
            tx,
            actor_type="system" if recovered else "agent",
            actor_id="session_runner" if recovered else agent_id,
            event_name="task.merge.converged" if recovered else "task.completed",
            target_ref=task.task_id,
            outcome="succeeded",
            trace_id=trace_id,
            clock=clock,
            details={"commit_sha": commit_sha, "session_id": session_id}
            if recovered
            else {
                "rollback_ref": commit_sha,
                "checks_executed": bound_receipt.checks_executed,
                "checks_passed": bound_receipt.checks_passed,
            },
        )
        return get_task(tx, task.task_id), sandboxes


def complete_gated_merge_db(
    db: CompanyDatabase,
    *,
    prop: ProposalRecord,
    task: TaskRecord,
    commit_sha: str,
    trace_id: str,
    clock: Clock,
    checks_executed: int | None = None,
    checks_passed: int | None = None,
    scrubber: SecretScrubber | None = None,
    wait_output: WaitOutput | None = None,
) -> tuple[TaskRecord, tuple[str, ...]]:
    """Lease-independently finalize a landed `gated_merge`, returning retired sandbox IDs."""
    now_iso = format_utc(clock.now_utc())
    with db.write_tx() as tx:
        live_task = get_task(tx, task.task_id)
        persisted = _load_persisted_merge_gate_receipt(
            tx, task_id=task.task_id, merge_id=prop.proposal_id
        )
        base_receipt = persisted or load_approved_merge_receipt(prop, live_task)
        updates: dict[str, object] = {"commit_sha": commit_sha}
        if checks_executed is not None or checks_passed is not None:
            if checks_executed is None or checks_passed is None:
                raise ValidationError(
                    "invalid_merge_receipt",
                    "checks_executed and checks_passed must both be provided together.",
                )
            updates["checks_executed"] = checks_executed
            updates["checks_passed"] = checks_passed
            updates["coverage_complete"] = True
        receipt = _validate_updated_receipt(base_receipt, updates)

        sandboxes = _retire_task_sessions_on_landed_merge_in_tx(
            tx,
            task_id=task.task_id,
            trace_id=trace_id,
            clock=clock,
            now_iso=now_iso,
            scrubber=scrubber,
        )
        tx.execute(
            "UPDATE proposals SET fulfillment_status = 'completed', "
            "fulfillment_lease_holder = NULL, fulfillment_lease_expires_at = NULL, "
            "fulfillment_lease_epoch = fulfillment_lease_epoch + 1 "
            "WHERE proposal_id = ? AND fulfillment_status IS NOT 'completed';",
            (prop.proposal_id,),
        )
        if live_task.status == "done" and live_task.rollback_ref == commit_sha:
            return live_task, sandboxes
        record_task_completion_in_tx(
            tx,
            task=live_task,
            receipt=receipt,
            now_iso=now_iso,
            clock=clock,
            wait_output=wait_output,
            scrubber=scrubber,
        )
        append_audit_event(
            tx,
            actor_type="system",
            actor_id="merge_gate",
            event_name="proposal.gated_merge.fulfilled",
            target_ref=prop.proposal_id,
            outcome="succeeded",
            trace_id=trace_id,
            clock=clock,
            details={"task_id": task.task_id, "commit_sha": commit_sha},
        )
        return get_task(tx, task.task_id), sandboxes


def fail_gated_merge_deadlock_in_tx(
    tx: SqlWriteHandle,
    *,
    prop: ProposalRecord,
    task: TaskRecord,
    lease_epoch: int,
    error_msg: str,
    clock: Clock,
    scrubber: SecretScrubber | None = None,
) -> bool:
    """Under live `fulfillment_lease_epoch`, fail fulfillment and open owner deadlock_retry."""
    updated = tx.execute(
        "UPDATE proposals SET fulfillment_status = 'failed', fulfillment_error = ?, "
        "fulfillment_lease_holder = NULL, fulfillment_lease_expires_at = NULL, "
        "fulfillment_lease_epoch = fulfillment_lease_epoch + 1 "
        "WHERE proposal_id = ? AND fulfillment_status = 'pending' "
        "AND fulfillment_lease_epoch = ?;",
        (error_msg, prop.proposal_id, lease_epoch),
    )
    if updated != 1:
        return False
    create_proposal(
        tx,
        task_id=task.task_id,
        session_id=prop.session_id,
        stop_kind="unresolvable_deadlock",
        action_kind="deadlock_retry",
        required_role="owner",
        summary=f"Gated merge failed for '{task.title}': {error_msg}",
        proposed_action={"proposal_id": prop.proposal_id, "error": error_msg},
        clock=clock,
        scrubber=scrubber,
    )
    record_finding(
        tx,
        kind="anomaly",
        title=f"Gated merge fulfillment failed for {task.task_id}",
        summary=error_msg,
        evidence_refs=(prop.proposal_id, task.task_id),
        dedupe_key=f"critical:gated_merge_failed:{prop.proposal_id}",
        clock=clock,
        source_task_id=task.task_id,
        scrubber=scrubber,
    )
    return True


def handle_stale_gated_merge(
    db: CompanyDatabase,
    *,
    prop: ProposalRecord,
    task_id: str,
    lease_epoch: int,
    config: RuntimeConfig,
    trace_id: str,
    clock: Clock,
    scrubber: SecretScrubber | None = None,
    assignment_changed: bool = False,
) -> bool:
    """Return stale work to the owner. Only Git conflicts consume rebase attempts."""
    now_iso = format_utc(clock.now_utc())
    with db.write_tx() as tx:
        live_task = get_task(tx, task_id)
        if live_task.status != "waiting_human":
            return False
        reason = "proposal_stale_assignment" if assignment_changed else "proposal_stale_base"
        next_attempts = live_task.merge_rebase_attempts + int(not assignment_changed)
        if not assignment_changed and next_attempts >= config.max_merge_rebase_attempts:
            return fail_gated_merge_deadlock_in_tx(
                tx,
                prop=prop,
                task=live_task,
                lease_epoch=lease_epoch,
                error_msg="proposal_stale_base retries exhausted",
                clock=clock,
                scrubber=scrubber,
            )
        updated = tx.execute(
            "UPDATE proposals SET fulfillment_status = 'failed', "
            "fulfillment_error = ?, "
            "fulfillment_lease_holder = NULL, fulfillment_lease_expires_at = NULL, "
            "fulfillment_lease_epoch = fulfillment_lease_epoch + 1 "
            "WHERE proposal_id = ? AND fulfillment_status = 'pending' "
            "AND fulfillment_lease_epoch = ?;",
            (reason, prop.proposal_id, lease_epoch),
        )
        if updated != 1:
            return False
        tx.execute(
            "UPDATE tasks SET status = 'running', merge_rebase_attempts = ?, "
            "version = version + 1, updated_at = ? WHERE task_id = ?;",
            (next_attempts, now_iso, live_task.task_id),
        )
        rebase_prov: Provenance = (
            "untrusted_external"
            if task_has_untrusted_external(tx, live_task.task_id)
            else "internal_workspace"
        )
        new_ses = create_session(
            tx,
            task_id=live_task.task_id,
            agent_id=live_task.owner_agent_id,
            priority_lane=1,
            isolation_scope="standard",
            clock=clock,
        )
        append_session_event(
            tx,
            session_id=new_ses.session_id,
            event_type="turn_input",
            provenance=rebase_prov,
            payload={
                "text": (
                    "Assignment or dependencies changed after submission. "
                    f"Review task_query(task_id='{task_id}') and its dependent tasks."
                    if assignment_changed
                    else f"Approved gated merge {prop.proposal_id} encountered overlapping main "
                    "changes (`proposal_stale_base`). Rebase and re-submit `task_complete`."
                ),
            },
            clock=clock,
            scrubber=scrubber,
        )
        append_audit_event(
            tx,
            actor_type="system",
            actor_id="merge_gate",
            event_name="proposal.gated_merge.stale_assignment"
            if assignment_changed
            else "proposal.gated_merge.stale_base",
            target_ref=prop.proposal_id,
            outcome="failed",
            trace_id=trace_id,
            clock=clock,
        )
        return True


def _is_governance_path_for_undo(
    *,
    normalized_path: str,
    is_delete: bool,
    company_policy: CompanyPolicy,
) -> bool:
    low = normalized_path.lower()
    acting_slug = "_system_undo_"
    if low.startswith("agents/"):
        parts = low.split("/")
        if len(parts) >= 2 and parts[1]:
            acting_slug = parts[1]
    gate = classify_workspace_path(
        normalized_path=normalized_path,
        acting_agent_slug=acting_slug,
        company_policy=company_policy,
        agent_policy=AgentPolicy(),
        is_delete=is_delete,
    )
    return gate in {"owner_proposal", "hard_denied"}


def _assert_undo_authorization(
    *,
    diff: GitDiffResult,
    company_policy: CompanyPolicy,
    caller_role: MemberRole,
    caller_step_up_verified: bool,
) -> None:
    touches_governance = any(
        _is_governance_path_for_undo(
            normalized_path=entry.path,
            is_delete=(entry.status == "deleted"),
            company_policy=company_policy,
        )
        for entry in diff.entries
    )
    if touches_governance:
        if caller_role != "owner":
            raise AuthorizationError(
                "governance_undo_owner_only",
                "Reverting a commit touching governance/security paths requires 'owner' role.",
            )
        if not caller_step_up_verified:
            raise StepUpRequiredError(
                "Reverting governance/security paths requires verifiable owner step-up."
            )
    elif caller_role == "viewer":
        raise AuthorizationError("viewer_cannot_undo", "Viewers cannot undo tasks.")


def _find_later_merged_task_ids_from_git(
    db: CompanyDatabase,
    *,
    company_id: str,
    git: GitProvider,
    task: TaskRecord,
    main_sha: str,
    rollback_ref: str,
) -> tuple[list[str], bool]:
    """Derive intervening merged task IDs in authoritative first-parent Git order with coverage."""
    intervening_rev: list[str] = []
    cur: str | None = main_sha
    reached_target = False
    for _ in range(_MAX_FIRST_PARENT_SCAN):
        if cur is None:
            break
        if cur == rollback_ref:
            reached_target = True
            break
        intervening_rev.append(cur)
        cur = git.head_sha(company_id, f"{cur}^1")
    if not intervening_rev:
        return [], reached_target

    intervening_shas = list(reversed(intervening_rev))
    placeholders = ",".join("?" for _ in intervening_shas)
    with db.read_conn() as ro:
        rows = ro.fetch_bounded(
            f"SELECT task_id, rollback_ref FROM tasks "
            f"WHERE rollback_ref IN ({placeholders}) AND task_id <> ?;",
            (*intervening_shas, task.task_id),
            max_rows=_MAX_FIRST_PARENT_SCAN,
        ).items
    by_sha: dict[str, list[str]] = {}
    for row in rows:
        sha = str(row["rollback_ref"])
        by_sha.setdefault(sha, []).append(str(row["task_id"]))
    ordered: list[str] = []
    for sha in intervening_shas:
        ordered.extend(by_sha.get(sha, ()))
    truncated = len(ordered) > _MAX_LATER_TASK_IDS
    return ordered[:_MAX_LATER_TASK_IDS], (reached_target and not truncated)


def _revert_commit_with_cas(
    db: CompanyDatabase,
    *,
    company_id: str,
    git: GitProvider,
    task: TaskRecord,
    rollback_ref: str,
    undo_merge_id: str,
    member_id: str,
    reason: str | None,
) -> str:
    for attempt in range(_MAX_UNDO_CAS_RETRIES):
        main_sha = git.head_sha(company_id, "main")
        if main_sha is None:
            raise ConflictError("workspace_uninitialized", "main branch is missing.")
        existing = find_merge_commit_complete(git, company_id, undo_merge_id, rollback_ref)
        if existing is not None:
            return existing
        try:
            return git.revert_commit(
                company_id,
                rollback_ref,
                main_sha,
                author_name=f"Member {member_id}",
                author_email="member@sourdough.local",
                message=f"Revert task {task.task_id}: {reason or task.title}\n",
                merge_id=undo_merge_id,
            )
        except ConflictError as exc:
            if exc.code == "undo_merge_conflict":
                later_ids, complete = _find_later_merged_task_ids_from_git(
                    db,
                    company_id=company_id,
                    git=git,
                    task=task,
                    main_sha=main_sha,
                    rollback_ref=rollback_ref,
                )
                details = dict(exc.details or {})
                details["later_task_ids"] = later_ids
                details["later_task_ids_complete"] = complete
                raise ConflictError(exc.code, exc.message, details=details) from exc
            if exc.code == "git_cas_conflict" and attempt + 1 < _MAX_UNDO_CAS_RETRIES:
                continue
            raise
    raise ConflictError("git_cas_conflict", "Unable to land revert commit after CAS retries.")


def undo_task_merge(
    db: CompanyDatabase,
    *,
    company_id: str,
    git: GitProvider,
    task_id: str,
    caller_role: MemberRole,
    caller_step_up_verified: bool,
    member_id: str,
    device_id: str | None,
    reason: str | None,
    trace_id: str,
    clock: Clock,
) -> TaskRecord:
    """Authorization-checked, crash-idempotent 1-click `[Undo]` via non-destructive CAS revert."""
    with db.read_conn() as ro:
        task = get_task(ro, task_id)
        company = get_company(ro)
    if task.reverted_at is not None:
        return task
    if task.rollback_ref is None:
        raise ConflictError(
            "no_workspace_commit_to_revert",
            f"Task '{task_id}' has no workspace merge commit to revert.",
        )

    parent_sha = git.head_sha(company_id, f"{task.rollback_ref}^1") or task.base_commit_sha
    diff = git.diff(company_id, parent_sha, task.rollback_ref)
    _assert_undo_authorization(
        diff=diff,
        company_policy=company.policy,
        caller_role=caller_role,
        caller_step_up_verified=caller_step_up_verified,
    )
    revert_sha = _revert_commit_with_cas(
        db,
        company_id=company_id,
        git=git,
        task=task,
        rollback_ref=task.rollback_ref,
        undo_merge_id=f"undo:{task_id}",
        member_id=member_id,
        reason=reason,
    )

    now_iso = format_utc(clock.now_utc())
    with db.write_tx() as tx:
        updated = tx.execute(
            "UPDATE tasks SET reverted_at = ?, revert_commit_sha = ?, revert_reason = ?, "
            "version = version + 1, updated_at = ? WHERE task_id = ? AND reverted_at IS NULL;",
            (now_iso, revert_sha, reason, now_iso, task_id),
        )
        if updated == 1:
            append_audit_event(
                tx,
                actor_type="member",
                actor_id=member_id,
                device_id=device_id,
                event_name="task.undone",
                target_ref=task_id,
                outcome="succeeded",
                trace_id=trace_id,
                clock=clock,
                details={"revert_commit_sha": revert_sha, "reason": reason or ""},
            )
        return get_task(tx, task_id)


def restore_workspace_tree(
    db: CompanyDatabase,
    *,
    company_id: str,
    git: GitProvider,
    target_commit_sha: str,
    expected_main_sha: str,
    caller_role: MemberRole,
    caller_step_up_verified: bool,
    member_id: str,
    device_id: str | None,
    reason: str,
    trace_id: str,
    clock: Clock,
) -> str:
    """`owner`-only step-up non-force CAS restore, crash-recoverable across audit failures."""
    if caller_role != "owner":
        raise AuthorizationError(
            "workspace_restore_owner_only",
            "Restoring workspace tree requires 'owner' role.",
        )
    if not caller_step_up_verified:
        raise StepUpRequiredError("Restoring workspace tree requires verifiable owner step-up.")
    clean_reason = reason.strip()
    if not clean_reason:
        raise ValidationError("restore_reason_required", "Workspace restore requires a reason.")

    restore_merge_id = f"restore:{expected_main_sha}:{target_commit_sha}"
    existing_sha = find_merge_commit_complete(git, company_id, restore_merge_id, expected_main_sha)
    if existing_sha is not None:
        new_sha = existing_sha
    else:
        new_sha = git.restore_tree(
            company_id,
            target_commit_sha,
            expected_main_sha,
            author_name=f"Owner {member_id}",
            author_email="owner@sourdough.local",
            message=f"Restore workspace tree to {target_commit_sha}: {clean_reason}\n",
            merge_id=restore_merge_id,
        )

    with db.write_tx() as tx:
        recorded_now = insert_idempotency_key_once(
            tx,
            scope_kind="api",
            dedupe_key=f"workspace_restore:{restore_merge_id}:{new_sha}",
            ttl_seconds=_RESTORE_AUDIT_IDEMPOTENCY_TTL_SECONDS,
            clock=clock,
        )
        if recorded_now:
            append_audit_event(
                tx,
                actor_type="member",
                actor_id=member_id,
                device_id=device_id,
                event_name="workspace.restored",
                target_ref=target_commit_sha,
                outcome="succeeded",
                trace_id=trace_id,
                clock=clock,
                details={"new_main_sha": new_sha, "reason": clean_reason},
            )
    return new_sha
