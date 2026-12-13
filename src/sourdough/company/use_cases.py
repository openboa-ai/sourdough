"""L4 coordinated use cases: Proposal resolution, Reconcile, Pause/Resume, Export, and Delete."""

from __future__ import annotations

import contextlib
import dataclasses
import json
from datetime import timedelta
from typing import TYPE_CHECKING

from sourdough.company.export_bundle import (
    export_company_bundle as export_company_bundle,
)
from sourdough.company.export_bundle import (
    export_company_bundle_to_file as export_company_bundle_to_file,
)
from sourdough.company.export_bundle import (
    purge_deleted_company_storage as purge_deleted_company_storage,
)
from sourdough.company.task_control import (
    _CANCEL_FENCE_TTL_SECONDS,
    _MAX_COORDINATED_CANCEL_RETRIES,
    LandedMergeProbe,
    TaskMergeProbeTarget,
    _assert_cancel_fence_intact_in_tx,
    _collect_cancel_subtree_tasks,
    _fence_subtree_for_cancel_in_tx,
    _probe_merges_or_release_fence,
    _release_cancel_fence_in_tx,
    _snapshot_subtree_session_epochs_in_tx,
    cancel_task_cascade,
    collect_cancel_merge_targets,
)
from sourdough.company.tasks import TaskRecord, WaitOutput, block_task, get_task
from sourdough.company.triggers import compute_next_cron_fire_for_trigger, get_trigger
from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.errors import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    NotFoundError,
    SourdoughError,
    StepUpRequiredError,
    ValidationError,
)
from sourdough.platform.sovereignty import (
    CompanyRecord,
    get_company,
    get_member,
    mark_company_deleted_and_revoke_all,
    set_company_paused,
)
from sourdough.runtime.sessions import (
    append_session_event,
    create_session,
    get_session,
    list_all_session_events,
    task_has_untrusted_external,
    transition_session_terminal,
)
from sourdough.security.audit import append_audit_event
from sourdough.security.budget import settle_financial_spend
from sourdough.security.gateway import ExternalActionRecord, get_external_action
from sourdough.security.proposals import (
    ProposalRecord,
    get_proposal,
    transition_proposal_human_decision,
    transition_proposal_reconciled,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from sourdough.foundation.ports import GitProvider, SandboxProvider
    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.foundation.types import Provenance
    from sourdough.platform.db.runtime import CompanyDatabase, SqlWriteHandle
    from sourdough.security.auth import AuthenticatedCaller

_DELETE_SESSION_BATCH = 200


def _refresh_authenticated_caller_in_tx(
    tx: SqlWriteHandle, caller: AuthenticatedCaller
) -> AuthenticatedCaller:
    """Reload live member & device state inside the mutation transaction before authorizing."""
    try:
        live_member = get_member(tx, caller.member.member_id)
    except NotFoundError as exc:
        raise AuthenticationError(
            "device_revoked", "Authenticated member or device is no longer active."
        ) from exc
    dev = tx.fetchone(
        "SELECT revoked_at FROM member_devices WHERE device_id = ?;",
        (caller.device.device_id,),
    )
    if live_member.status != "active" or dev is None or dev["revoked_at"] is not None:
        raise AuthenticationError(
            "device_revoked", "Authenticated member or device is no longer active."
        )
    keep_step_up = caller.step_up_verified and live_member.role == "owner"
    return dataclasses.replace(
        caller,
        member=live_member,
        step_up_verified=keep_step_up,
        step_up_envelope_json=caller.step_up_envelope_json if keep_step_up else None,
    )


def resolve_proposal_use_case(
    tx: SqlWriteHandle,
    *,
    proposal_id: str,
    decision: str,  # approved | steered | rejected
    expected_payload_sha256: str,
    caller: AuthenticatedCaller,
    signature_ed25519: str,
    signed_envelope_json: str,
    resolution_note: str | None,
    cancel_task: bool,
    trace_id: str,
    clock: Clock,
    wait_output: WaitOutput | None = None,
    scrubber: SecretScrubber | None = None,
    landed_merge_probes: Mapping[str, LandedMergeProbe] | None = None,
    branches_to_delete: list[str] | None = None,
    sandboxes_to_destroy: list[str] | None = None,
) -> ProposalRecord:
    """Coordinate Proposal CAS + step-up check + Pause rules + Task/Session wakeup in one Tx."""
    caller = _refresh_authenticated_caller_in_tx(tx, caller)
    company = get_company(tx)
    if company.paused and decision in {"approved", "steered"}:
        raise ConflictError(
            "company_paused",
            "Only 'rejected' (containment) is allowed while company is paused.",
        )

    prop = get_proposal(tx, proposal_id)
    needs_stepup = decision == "approved" and (
        (
            prop.required_role == "owner"
            and prop.stop_kind in {"financial_threshold", "authority_expansion"}
        )
        or prop.action_kind == "strategic_choice"
    )
    if needs_stepup and not caller.step_up_verified:
        raise StepUpRequiredError(
            f"Approving {prop.stop_kind}/{prop.action_kind} requires verifiable owner step-up.",
        )

    resolved = transition_proposal_human_decision(
        tx,
        proposal_id=proposal_id,
        decision=decision,
        expected_payload_sha256=expected_payload_sha256,
        caller_role=caller.member.role,
        member_id=caller.member.member_id,
        device_id=caller.device.device_id,
        signed_envelope_json=signed_envelope_json,
        signature_ed25519=signature_ed25519,
        resolution_note=resolution_note,
        clock=clock,
        scrubber=scrubber,
    )
    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "UPDATE tasks SET human_interventions_count = human_interventions_count + 1, "
        "version = version + 1, updated_at = ? WHERE task_id = ?;",
        (now_iso, resolved.task_id),
    )

    _apply_proposal_downstream_effects(
        tx,
        prop=resolved,
        decision=decision,
        resolution_note=resolution_note,
        cancel_task=cancel_task,
        caller=caller,
        trace_id=trace_id,
        clock=clock,
        wait_output=wait_output,
        scrubber=scrubber,
        landed_merge_probes=landed_merge_probes,
        branches_to_delete=branches_to_delete,
        sandboxes_to_destroy=sandboxes_to_destroy,
    )
    append_audit_event(
        tx,
        actor_type="member",
        actor_id=caller.member.member_id,
        device_id=caller.device.device_id,
        event_name=f"proposal.{decision}",
        target_ref=proposal_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
        details={"action_kind": resolved.action_kind, "stop_kind": resolved.stop_kind},
    )
    return resolved


def _validate_rejection_preconditions(
    prop: ProposalRecord,
    *,
    expected_payload_sha256: str,
    caller: AuthenticatedCaller,
    now_iso: str,
) -> None:
    if prop.action_kind == "deadlock_reconcile":
        raise ValidationError(
            "deadlock_requires_reconcile", "Use /external-actions/{id}/reconcile."
        )
    if prop.required_role == "owner" and caller.member.role != "owner":
        raise AuthorizationError(
            "owner_role_required", f"Proposal '{prop.proposal_id}' requires owner."
        )
    if caller.member.role == "viewer":
        raise AuthorizationError("viewer_cannot_resolve", "Viewers cannot resolve proposals.")
    if prop.status != "pending" or prop.consumed_at is not None:
        raise ConflictError(
            "proposal_already_resolved", f"Proposal '{prop.proposal_id}' is '{prop.status}'."
        )
    if prop.payload_sha256 != expected_payload_sha256.lower():
        raise ConflictError("proposal_payload_mismatch", "payload_sha256 mismatch.")
    if prop.expires_at <= now_iso:
        raise ConflictError("proposal_expired", f"Proposal '{prop.proposal_id}' has expired.")


def _fence_proposal_cancel_in_tx(
    tx: SqlWriteHandle,
    *,
    proposal_id: str,
    expected_payload_sha256: str,
    caller: AuthenticatedCaller,
    cancel_task: bool,
    fence_holder: str,
    now_iso: str,
    fence_until_iso: str,
    sandboxes_to_destroy: list[str],
) -> tuple[str | None, dict[str, int], tuple[TaskMergeProbeTarget, ...]]:
    caller = _refresh_authenticated_caller_in_tx(tx, caller)
    prop = get_proposal(tx, proposal_id)
    _validate_rejection_preconditions(
        prop, expected_payload_sha256=expected_payload_sha256, caller=caller, now_iso=now_iso
    )
    will_cancel = prop.action_kind == "deadlock_retry" or cancel_task
    if not will_cancel:
        return None, {}, ()
    root = get_task(tx, prop.task_id)
    if root.status == "done":
        return None, {}, ()
    subtree = _collect_cancel_subtree_tasks(tx, prop.task_id)
    newly_fenced = _fence_subtree_for_cancel_in_tx(
        tx,
        tasks=subtree,
        fence_holder=fence_holder,
        now_iso=now_iso,
        fence_until_iso=fence_until_iso,
    )
    sandboxes_to_destroy.extend(newly_fenced)
    fenced_epochs = _snapshot_subtree_session_epochs_in_tx(tx, tasks=subtree)
    targets = collect_cancel_merge_targets(tx, task_id=prop.task_id)
    return prop.task_id, fenced_epochs, targets


def _resolve_rejected_proposal_fenced(
    db: CompanyDatabase,
    *,
    company_id: str,
    git: GitProvider,
    proposal_id: str,
    expected_payload_sha256: str,
    caller: AuthenticatedCaller,
    signature_ed25519: str,
    signed_envelope_json: str,
    resolution_note: str | None,
    cancel_task: bool,
    trace_id: str,
    clock: Clock,
    wait_output: WaitOutput | None = None,
    scrubber: SecretScrubber | None,
    branches_to_delete: list[str],
    sandboxes_to_destroy: list[str],
) -> ProposalRecord:
    for attempt in range(_MAX_COORDINATED_CANCEL_RETRIES):
        fence_holder = f"proposal_cancel_fence:{trace_id}:{attempt}"
        now = clock.now_utc()
        now_iso = format_utc(now)
        fence_until_iso = format_utc(now + timedelta(seconds=_CANCEL_FENCE_TTL_SECONDS))
        with db.write_tx() as tx:
            fenced_task_id, fenced_epochs, targets = _fence_proposal_cancel_in_tx(
                tx,
                proposal_id=proposal_id,
                expected_payload_sha256=expected_payload_sha256,
                caller=caller,
                cancel_task=cancel_task,
                fence_holder=fence_holder,
                now_iso=now_iso,
                fence_until_iso=fence_until_iso,
                sandboxes_to_destroy=sandboxes_to_destroy,
            )
        probes = (
            _probe_merges_or_release_fence(
                db,
                company_id=company_id,
                git=git,
                targets=targets,
                fence_holder=fence_holder,
                fenced_sandboxes=sandboxes_to_destroy,
            )
            if fenced_task_id is not None
            else None
        )
        try:
            with db.write_tx() as tx:
                if fenced_task_id is not None:
                    _assert_cancel_fence_intact_in_tx(
                        tx,
                        task_id=fenced_task_id,
                        fenced_epochs=fenced_epochs,
                        fence_holder=fence_holder,
                        fence_until_iso=fence_until_iso,
                        clock=clock,
                    )
                return resolve_proposal_use_case(
                    tx,
                    proposal_id=proposal_id,
                    decision="rejected",
                    expected_payload_sha256=expected_payload_sha256,
                    caller=caller,
                    signature_ed25519=signature_ed25519,
                    signed_envelope_json=signed_envelope_json,
                    resolution_note=resolution_note,
                    cancel_task=cancel_task,
                    trace_id=trace_id,
                    clock=clock,
                    wait_output=wait_output,
                    scrubber=scrubber,
                    landed_merge_probes=probes,
                    branches_to_delete=branches_to_delete,
                    sandboxes_to_destroy=sandboxes_to_destroy,
                )
        except ConflictError as exc:
            if fenced_task_id is not None:
                with db.write_tx() as cleanup_tx:
                    _release_cancel_fence_in_tx(cleanup_tx, fence_holder=fence_holder)
            if exc.code == "merge_reconciliation_required" and (
                attempt + 1 < _MAX_COORDINATED_CANCEL_RETRIES
            ):
                continue
            raise
        except Exception:
            if fenced_task_id is not None:
                with db.write_tx() as cleanup_tx:
                    _release_cancel_fence_in_tx(cleanup_tx, fence_holder=fence_holder)
            raise
    raise ConflictError(
        "merge_reconciliation_required",
        f"Proposal '{proposal_id}' task subtree changed concurrently during cancellation.",
    )


async def resolve_proposal_coordinated(
    db: CompanyDatabase,
    *,
    company_id: str,
    git: GitProvider,
    proposal_id: str,
    decision: str,
    expected_payload_sha256: str,
    caller: AuthenticatedCaller,
    signature_ed25519: str,
    signed_envelope_json: str,
    resolution_note: str | None,
    cancel_task: bool,
    trace_id: str,
    clock: Clock,
    wait_output: WaitOutput | None = None,
    scrubber: SecretScrubber | None = None,
    sandbox: SandboxProvider | None = None,
) -> ProposalRecord:
    """Resolve a proposal with three-phase fenced cancel probes and guaranteed sandbox cleanup."""
    branches_to_delete: list[str] = []
    sandboxes_to_destroy: list[str] = []
    try:
        if decision == "rejected":
            resolved = _resolve_rejected_proposal_fenced(
                db,
                company_id=company_id,
                git=git,
                proposal_id=proposal_id,
                expected_payload_sha256=expected_payload_sha256,
                caller=caller,
                signature_ed25519=signature_ed25519,
                signed_envelope_json=signed_envelope_json,
                resolution_note=resolution_note,
                cancel_task=cancel_task,
                trace_id=trace_id,
                clock=clock,
                wait_output=wait_output,
                scrubber=scrubber,
                branches_to_delete=branches_to_delete,
                sandboxes_to_destroy=sandboxes_to_destroy,
            )
        else:
            with db.write_tx() as tx:
                resolved = resolve_proposal_use_case(
                    tx,
                    proposal_id=proposal_id,
                    decision=decision,
                    expected_payload_sha256=expected_payload_sha256,
                    caller=caller,
                    signature_ed25519=signature_ed25519,
                    signed_envelope_json=signed_envelope_json,
                    resolution_note=resolution_note,
                    cancel_task=cancel_task,
                    trace_id=trace_id,
                    clock=clock,
                    wait_output=wait_output,
                    scrubber=scrubber,
                    branches_to_delete=branches_to_delete,
                    sandboxes_to_destroy=sandboxes_to_destroy,
                )
    finally:
        for branch in dict.fromkeys(branches_to_delete):
            with contextlib.suppress(SourdoughError, OSError, RuntimeError):
                git.delete_branch(company_id, branch)
        if sandbox is not None:
            for sbx_id in dict.fromkeys(sandboxes_to_destroy):
                with contextlib.suppress(SourdoughError, OSError, RuntimeError):
                    await sandbox.destroy(sbx_id)
    return resolved


def _seed_revision_session_handoff(
    tx: SqlWriteHandle,
    *,
    task: TaskRecord,
    prior_session_id: str,
    new_session_id: str,
    prop: ProposalRecord,
    resolution_note: str | None,
    clock: Clock,
    scrubber: SecretScrubber | None,
) -> None:
    """Seed a fresh revision session with the task objective, acceptance criteria, and progress."""
    prior_events = list_all_session_events(tx, session_id=prior_session_id)
    steering_notes: list[str] = []
    progress_notes: list[str] = []
    for ev in prior_events:
        try:
            parsed = json.loads(ev.payload_json)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        if ev.event_type == "proposal_resolution":
            note = str(parsed.get("note") or parsed.get("resolution_note") or "").strip()
            if note:
                steering_notes.append(note[:512])
        elif ev.event_type == "llm_output":
            txt = str(parsed.get("text") or "").strip()
            if txt:
                progress_notes.append(txt[:512])
    has_untrusted = any(
        ev.provenance == "untrusted_external" for ev in prior_events
    ) or task_has_untrusted_external(tx, task.task_id)
    handoff_provenance: Provenance = "untrusted_external" if has_untrusted else "internal_workspace"
    handoff = {
        "kind": "revision_handoff",
        "task_id": task.task_id,
        "task_title": task.title,
        "task_description": task.description[:4096],
        "acceptance_criteria": (
            task.acceptance_criteria[:2048] if task.acceptance_criteria else None
        ),
        "git_branch": task.git_branch,
        "previous_session_id": prior_session_id,
        "proposal_id": prop.proposal_id,
        "proposal_summary": prop.summary[:512],
        "steering_notes": steering_notes[-5:],
        "recent_progress": progress_notes[-3:],
    }
    append_session_event(
        tx,
        session_id=new_session_id,
        event_type="compaction",
        provenance=handoff_provenance,
        payload=handoff,
        clock=clock,
        scrubber=scrubber,
    )
    append_session_event(
        tx,
        session_id=new_session_id,
        event_type="proposal_resolution",
        provenance="human_judgment",
        payload={
            "proposal_id": prop.proposal_id,
            "decision": "steered",
            "note": resolution_note or "",
        },
        clock=clock,
        scrubber=scrubber,
    )


def _apply_proposal_downstream_effects(
    tx: SqlWriteHandle,
    *,
    prop: ProposalRecord,
    decision: str,
    resolution_note: str | None,
    cancel_task: bool,
    caller: AuthenticatedCaller,
    trace_id: str,
    clock: Clock,
    wait_output: WaitOutput | None = None,
    scrubber: SecretScrubber | None,
    landed_merge_probes: Mapping[str, LandedMergeProbe] | None = None,
    branches_to_delete: list[str] | None = None,
    sandboxes_to_destroy: list[str] | None = None,
) -> None:
    now_iso = format_utc(clock.now_utc())

    def _cancel_root() -> None:
        _, cancelled_sbx = cancel_task_cascade(
            tx,
            task_id=prop.task_id,
            actor_type="member",
            actor_id=caller.member.member_id,
            device_id=caller.device.device_id,
            trace_id=trace_id,
            clock=clock,
            landed_merge_probes=landed_merge_probes,
            branches_to_delete=branches_to_delete,
            wait_output=wait_output,
            scrubber=scrubber,
        )
        if sandboxes_to_destroy is not None:
            sandboxes_to_destroy.extend(cancelled_sbx)

    if prop.action_kind in {"gated_merge", "deadlock_retry"}:
        if prop.action_kind == "gated_merge" and decision == "approved":
            return
        if decision == "steered":
            tx.execute(
                "UPDATE tasks SET status = 'running', merge_rebase_attempts = 0, "
                "version = version + 1, updated_at = ? WHERE task_id = ?;",
                (now_iso, prop.task_id),
            )
            task = get_task(tx, prop.task_id)
            ses = create_session(
                tx,
                task_id=task.task_id,
                agent_id=task.owner_agent_id,
                priority_lane=1,
                isolation_scope="standard",
                clock=clock,
            )
            _seed_revision_session_handoff(
                tx,
                task=task,
                prior_session_id=prop.session_id,
                new_session_id=ses.session_id,
                prop=prop,
                resolution_note=resolution_note,
                clock=clock,
                scrubber=scrubber,
            )
            return
        if prop.action_kind == "deadlock_retry" or cancel_task:
            _cancel_root()
        else:
            block_task(
                tx,
                cause="proposal_closed",
                task_id=prop.task_id,
                clock=clock,
                wait_output=wait_output,
                scrubber=scrubber,
            )
        return

    # Mid-session stops (`external_action` | `strategic_choice`):
    _apply_mid_session_proposal_resolution(
        tx,
        prop,
        decision,
        resolution_note,
        now_iso,
        clock,
        scrubber,
        _cancel_root,
        cancel_task=cancel_task,
    )


def _apply_mid_session_proposal_resolution(
    tx: SqlWriteHandle,
    prop: ProposalRecord,
    decision: str,
    resolution_note: str | None,
    now_iso: str,
    clock: Clock,
    scrubber: SecretScrubber | None,
    cancel_root: Callable[[], None],
    *,
    cancel_task: bool,
) -> None:
    if decision in {"steered", "rejected"}:
        tx.execute(
            "UPDATE external_actions SET status = 'cancelled', updated_at = ? "
            "WHERE proposal_id = ? AND status = 'held';",
            (now_iso, prop.proposal_id),
        )
    append_session_event(
        tx,
        session_id=prop.session_id,
        event_type="proposal_resolution",
        provenance="human_judgment",
        payload={
            "proposal_id": prop.proposal_id,
            "decision": decision,
            "resolution_note": resolution_note or "",
        },
        clock=clock,
        scrubber=scrubber,
    )
    ses = get_session(tx, prop.session_id)
    if ses.status == "waiting_proposal":
        tx.execute(
            "UPDATE sessions SET status = 'queued', priority_lane = 1, updated_at = ? "
            "WHERE session_id = ? AND status = 'waiting_proposal';",
            (now_iso, prop.session_id),
        )
    if cancel_task and decision == "rejected":
        cancel_root()
    else:
        tx.execute(
            "UPDATE tasks SET status = 'running', version = version + 1, updated_at = ? "
            "WHERE task_id = ? AND status = 'waiting_human';",
            (now_iso, prop.task_id),
        )


def _authorize_reconciliation(ea: ExternalActionRecord, caller: AuthenticatedCaller) -> None:
    if ea.action_risk == "financial":
        if caller.member.role != "owner":
            raise AuthorizationError(
                "owner_required", "Financial reconciliation requires owner role."
            )
        if not caller.step_up_verified:
            raise StepUpRequiredError("Financial reconciliation requires verifiable owner step-up.")
    elif caller.member.role == "viewer":
        raise AuthorizationError(
            "viewer_cannot_reconcile", "Viewers cannot reconcile external actions."
        )


def _extract_tool_call_id(request_payload_json: str | None) -> str:
    if not request_payload_json:
        return ""
    try:
        parsed = json.loads(request_payload_json)
    except json.JSONDecodeError:
        return ""
    if isinstance(parsed, dict) and isinstance(parsed.get("tool_call_id"), str):
        return str(parsed["tool_call_id"])
    return ""


def reconcile_external_action_use_case(
    tx: SqlWriteHandle,
    *,
    external_action_id: str,
    manual_outcome: str,  # confirmed | failed
    upstream_ref: str | None,
    evidence_note: str | None,
    caller: AuthenticatedCaller,
    signature_ed25519: str,
    signed_envelope_json: str,
    trace_id: str,
    clock: Clock,
    scrubber: SecretScrubber | None = None,
) -> ExternalActionRecord:
    """Reconcile an `unknown` External Action (permitted while paused; step-up if financial)."""
    if manual_outcome not in {"confirmed", "failed"}:
        raise ValidationError(
            "invalid_reconcile_outcome", "manual_outcome must be confirmed or failed."
        )
    ea = get_external_action(tx, external_action_id)
    if ea.status != "unknown":
        raise ConflictError(
            "external_action_not_unknown",
            f"External action '{external_action_id}' is '{ea.status}', not 'unknown'.",
        )
    _authorize_reconciliation(ea, caller)

    now_iso = format_utc(clock.now_utc())
    updated = tx.execute(
        "UPDATE external_actions SET status = ?, upstream_ref = COALESCE(?, upstream_ref), "
        "reconciled_at = ?, updated_at = ? WHERE external_action_id = ? AND status = 'unknown';",
        (manual_outcome, upstream_ref, now_iso, now_iso, external_action_id),
    )
    if updated != 1:
        raise ConflictError(
            "external_action_not_unknown",
            f"External action '{external_action_id}' was already reconciled concurrently.",
        )
    ses = get_session(tx, ea.session_id)
    tx.execute(
        "UPDATE tasks SET human_interventions_count = human_interventions_count + 1, "
        "version = version + 1, updated_at = ? WHERE task_id = ?;",
        (now_iso, ses.task_id),
    )
    if (
        manual_outcome == "confirmed"
        and ea.action_risk == "financial"
        and ea.amount_micros is not None
    ):
        settle_financial_spend(
            tx,
            external_action_id=ea.external_action_id,
            agent_id=ses.agent_id,
            amount_micros=ea.amount_micros,
            window_date=ea.window_date,
            is_owner_approved=(ea.proposal_id is not None),
            trace_id=trace_id,
            clock=clock,
        )

    if ea.reconcile_proposal_id is not None:
        rec_prop = get_proposal(tx, ea.reconcile_proposal_id)
        if rec_prop.status == "pending":
            transition_proposal_reconciled(
                tx,
                proposal_id=rec_prop.proposal_id,
                member_id=caller.member.member_id,
                device_id=caller.device.device_id,
                signed_envelope_json=signed_envelope_json,
                signature_ed25519=signature_ed25519,
                resolution_note=evidence_note,
                clock=clock,
                scrubber=scrubber,
            )
            tool_call_id = _extract_tool_call_id(ea.request_payload_json)
            result_payload: dict[str, object] = {
                "external_action_id": ea.external_action_id,
                "status": manual_outcome,
                "upstream_ref": upstream_ref,
                "evidence_note": evidence_note or "",
            }
            if tool_call_id:
                result_payload["tool_call_id"] = tool_call_id
            append_session_event(
                tx,
                session_id=ea.session_id,
                event_type="tool_result",
                provenance="human_judgment",
                payload=result_payload,
                clock=clock,
                scrubber=scrubber,
            )
            if ses.status == "waiting_proposal":
                tx.execute(
                    "UPDATE sessions SET status = 'queued', priority_lane = 1, updated_at = ? "
                    "WHERE session_id = ? AND status = 'waiting_proposal';",
                    (now_iso, ea.session_id),
                )
            tx.execute(
                "UPDATE tasks SET status = 'running', version = version + 1, updated_at = ? "
                "WHERE task_id = ? AND status = 'waiting_human';",
                (now_iso, ses.task_id),
            )

    append_audit_event(
        tx,
        actor_type="member",
        actor_id=caller.member.member_id,
        device_id=caller.device.device_id,
        event_name="external_action.reconciled",
        action_risk=ea.action_risk,
        target_ref=external_action_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
        details={"manual_outcome": manual_outcome, "upstream_ref": upstream_ref or ""},
    )
    return get_external_action(tx, external_action_id)


def pause_company_use_case(
    tx: SqlWriteHandle,
    *,
    caller: AuthenticatedCaller,
    reason: str,
    trace_id: str,
    clock: Clock,
    extra_sandbox_ids: Sequence[str] = (),
) -> tuple[CompanyRecord, tuple[str, ...]]:
    """Instant (`0ms`) emergency kill switch: pause company, park sessions, clear merge leases."""
    if caller.member.role == "viewer":
        raise AuthorizationError("viewer_cannot_pause", "Viewers cannot pause the company.")
    now_iso = format_utc(clock.now_utc())
    sbx_ids: list[str] = []
    cursor_sid = ""
    while True:
        page = tx.fetch_bounded(
            "SELECT session_id, sandbox_id FROM sessions "
            "WHERE status = 'running' AND sandbox_id IS NOT NULL AND session_id > ? "
            "ORDER BY session_id ASC;",
            (cursor_sid,),
            max_rows=_DELETE_SESSION_BATCH,
        )
        for row in page.items:
            cursor_sid = str(row["session_id"])
            if row["sandbox_id"]:
                sbx_ids.append(str(row["sandbox_id"]))
        if not page.has_more:
            break
    sandboxes = tuple(dict.fromkeys([*sbx_ids, *extra_sandbox_ids]))
    updated = set_company_paused(tx, paused=True, clock=clock)
    tx.execute(
        "UPDATE sessions SET status = 'queued', lease_holder = NULL, lease_expires_at = NULL, "
        "sandbox_id = NULL, sandbox_created_at = NULL, lease_epoch = lease_epoch + 1, "
        "updated_at = ? WHERE status = 'running';",
        (now_iso,),
    )
    tx.execute(
        "UPDATE proposals SET fulfillment_lease_holder = NULL, "
        "fulfillment_lease_expires_at = NULL, "
        "fulfillment_lease_epoch = fulfillment_lease_epoch + 1 "
        "WHERE fulfillment_status = 'pending';",
    )
    append_audit_event(
        tx,
        actor_type="member",
        actor_id=caller.member.member_id,
        device_id=caller.device.device_id,
        event_name="company.paused",
        target_ref=updated.company_id,
        outcome="paused",
        trace_id=trace_id,
        clock=clock,
        details={"reason": reason},
    )
    return updated, sandboxes


def resume_company_use_case(
    tx: SqlWriteHandle,
    *,
    caller: AuthenticatedCaller,
    reason: str,
    trace_id: str,
    clock: Clock,
) -> CompanyRecord:
    """`owner`-only step-up verified resumption advancing past-due `cron` triggers past `now()`."""
    if caller.member.role != "owner":
        raise AuthorizationError("owner_required", "Only an owner can resume a paused company.")
    if not caller.step_up_verified:
        raise StepUpRequiredError("Resuming a paused company requires verifiable owner step-up.")
    if not reason.strip():
        raise ValidationError(
            "resume_reason_required", "An explicit confirmation reason is required."
        )
    now = clock.now_utc()
    now_iso = format_utc(now)
    updated = set_company_paused(tx, paused=False, clock=clock)
    last_rowid = 0
    while True:
        page = tx.fetch_bounded(
            "SELECT rowid, trigger_id FROM triggers "
            "WHERE kind = 'cron' AND status = 'active' "
            "AND next_fire_at IS NOT NULL AND next_fire_at <= ? "
            "AND rowid > ? ORDER BY rowid ASC LIMIT ?;",
            (now_iso, last_rowid, _DELETE_SESSION_BATCH + 1),
            max_rows=_DELETE_SESSION_BATCH,
        )
        if not page.items:
            break
        for row in page.items:
            last_rowid = int(row["rowid"] or last_rowid)
            trig = get_trigger(tx, str(row["trigger_id"]))
            next_fire = compute_next_cron_fire_for_trigger(trig, now)
            tx.execute(
                "UPDATE triggers SET next_fire_at = ?, updated_at = ? WHERE trigger_id = ?;",
                (next_fire, now_iso, trig.trigger_id),
            )
        if not page.has_more:
            break
    append_audit_event(
        tx,
        actor_type="member",
        actor_id=caller.member.member_id,
        device_id=caller.device.device_id,
        event_name="company.resumed",
        target_ref=updated.company_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
        details={"reason": reason.strip()},
    )
    return updated


def delete_company_use_case(
    tx: SqlWriteHandle,
    *,
    caller: AuthenticatedCaller,
    confirm_slug: str,
    trace_id: str,
    clock: Clock,
    sandboxes_to_destroy: list[str] | None = None,
) -> CompanyRecord:
    """Delete company (`owner` + step-up + slug match; blocked 409 on executing/unknown actions)."""
    if caller.member.role != "owner":
        raise AuthorizationError("owner_required", "Only an owner may delete a company.")
    if not caller.step_up_verified:
        raise StepUpRequiredError("Company deletion requires verifiable owner step-up.")
    company = get_company(tx)
    if confirm_slug != company.slug:
        raise ValidationError(
            "confirm_slug_mismatch",
            "X-Confirm-Company-Slug header must exactly match company slug.",
        )
    unresolved = tx.fetchone(
        "SELECT 1 AS hit FROM external_actions WHERE status IN ('executing', 'unknown') LIMIT 1;",
    )
    if unresolved is not None:
        raise ConflictError(
            "active_external_actions_unresolved",
            "Reconcile executing or unknown external actions before deleting the company.",
        )

    while True:
        page = tx.fetch_bounded(
            "SELECT session_id FROM sessions "
            "WHERE status IN ('queued', 'running', 'waiting_proposal', 'waiting_async') "
            "ORDER BY session_id ASC;",
            max_rows=_DELETE_SESSION_BATCH,
        )
        if not page.items:
            break
        for row in page.items:
            _, sbx_ids = transition_session_terminal(
                tx,
                session_id=str(row["session_id"]),
                target_status="cancelled",
                trace_id=trace_id,
                clock=clock,
            )
            if sandboxes_to_destroy is not None:
                sandboxes_to_destroy.extend(sbx_ids)
    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "UPDATE triggers SET status = 'cancelled', next_fire_at = NULL, "
        "version = version + 1, updated_at = ? WHERE status NOT IN ('cancelled', 'fired');",
        (now_iso,),
    )
    tx.execute(
        "UPDATE proposals SET status = 'cancelled', resolved_at = ? WHERE status = 'pending';",
        (now_iso,),
    )
    tx.execute(
        "UPDATE proposals SET fulfillment_status = 'cancelled', "
        "fulfillment_lease_holder = NULL, fulfillment_lease_expires_at = NULL, "
        "fulfillment_lease_epoch = fulfillment_lease_epoch + 1 "
        "WHERE fulfillment_status = 'pending';",
    )
    tx.execute(
        "UPDATE external_actions SET status = 'cancelled', updated_at = ? WHERE status = 'held';",
        (now_iso,),
    )
    deleted = mark_company_deleted_and_revoke_all(tx, clock=clock)
    append_audit_event(
        tx,
        actor_type="member",
        actor_id=caller.member.member_id,
        device_id=caller.device.device_id,
        event_name="company.deleted",
        target_ref=deleted.company_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
    )
    return deleted
