"""4 Irreducible Human Stops (`proposals`), `payload_sha256` CAS, Taste Anchor auto-mirror."""

from __future__ import annotations

import hashlib
import json
import pathlib
from typing import TYPE_CHECKING, Literal

from sourdough.company.memory import mirror_founder_resolution_note
from sourdough.company.outbound import execute_external_call
from sourdough.company.runtime import (
    CompanyRuntime,
    assert_company_active,
    get_company_required,
    release_financial_window,
    row_to_changeset,
    row_to_connector,
    row_to_external_action,
    row_to_proposal,
    write_audit,
)
from sourdough.company.verification_gate import (
    _extract_expected_update_seq,
    land_changeset_three_step,
    run_standing_checks_on_commit,
)
from sourdough.company.work import (
    append_work_update_tx,
    cancel_work_cascade,
    wake_dependent_works_tx,
)
from sourdough.company.workspaces import get_workspace_by_id
from sourdough.domain.errors import (
    ConflictError,
    InvariantError,
    NotFoundError,
    PausedError,
    SourdoughError,
    ValidationError,
)
from sourdough.platform.git_cli import resolve_ref_sha

if TYPE_CHECKING:
    from sourdough.domain.types import ExternalActionRecord, ProposalRecord
    from sourdough.platform.db import WriteTransaction

ResolutionAction = Literal["approve", "steer", "reject", "reconcile"]
ReconcileOutcome = Literal["succeeded", "failed"]


def list_proposals(
    rt: CompanyRuntime, *, status: str | None = None, limit: int = 100
) -> tuple[ProposalRecord, ...]:
    """List proposals optionally filtered by `status`."""
    bounded = max(1, min(limit, 500))
    if status is not None:
        rows = rt.db.fetchall(
            "SELECT * FROM proposals WHERE status = ? ORDER BY created_at DESC LIMIT ?",
            (status, bounded),
        )
    else:
        rows = rt.db.fetchall(
            "SELECT * FROM proposals ORDER BY created_at DESC LIMIT ?", (bounded,)
        )
    return tuple(row_to_proposal(dict(r)) for r in rows)


def _validate_proposal_action(
    prop: ProposalRecord,
    action: ResolutionAction,
    reconcile_outcome: ReconcileOutcome | None,
    *,
    ext_action_status: str | None,
) -> None:
    if prop.action_kind == "external_action" and ext_action_status == "unknown":
        if action != "reconcile" or reconcile_outcome not in {"succeeded", "failed"}:
            raise ValidationError(
                "invalid_action",
                "Unknown action needs action='reconcile' with outcome='succeeded'|'failed'.",
            )
        return
    if action == "reconcile":
        raise ValidationError(
            "invalid_action", "reconcile is valid only for unknown external actions."
        )


async def resolve_proposal(
    rt: CompanyRuntime,
    *,
    proposal_id: str,
    action: ResolutionAction,
    expected_payload_sha256: str,
    resolution_note: str = "",
    reconcile_outcome: ReconcileOutcome | None = None,
) -> ProposalRecord:
    """Resolve one pending `Proposal` pinned by `payload_sha256` and auto-mirror founder note."""
    now = rt.now_iso()
    clean_note = rt.scrubber.scrub_text(resolution_note.strip())

    # Phase 1: Atomic CAS check and status transition
    with rt.db.write_tx() as tx:
        p_row = tx.fetchone("SELECT * FROM proposals WHERE proposal_id = ?", (proposal_id,))
        if p_row is None:
            raise NotFoundError("proposal_not_found", f"Proposal {proposal_id!r} not found.")
        prop = row_to_proposal(dict(p_row))
        if prop.status != "pending":
            raise ConflictError("proposal_already_resolved", f"Proposal is already {prop.status}.")
        if prop.payload_sha256 != expected_payload_sha256:
            raise ConflictError(
                "stale_payload_sha256",
                "Proposal payload_sha256 mismatch; re-read proposal before resolving.",
            )
        ext_status: str | None = None
        if prop.external_action_id is not None:
            ea_row = tx.fetchone(
                "SELECT status FROM external_actions WHERE external_action_id = ?",
                (prop.external_action_id,),
            )
            ext_status = str(ea_row["status"]) if ea_row is not None else None
        _validate_proposal_action(prop, action, reconcile_outcome, ext_action_status=ext_status)
        if action in {"approve", "steer"}:
            assert_company_active(rt, tx=tx)

        status_map: dict[ResolutionAction, str] = {
            "approve": "approved",
            "steer": "steered",
            "reject": "rejected",
            "reconcile": "reconciled",
        }
        needs_fulfill = action == "approve" and prop.action_kind in {
            "gated_changeset",
            "external_action",
        }
        fulfill_state = "pending" if needs_fulfill else "completed"
        cur = tx.execute(
            """
            UPDATE proposals
            SET status = ?, resolution_note = ?, fulfillment_status = ?, resolved_at = ?
            WHERE proposal_id = ? AND status = 'pending'
            """,
            (status_map[action], clean_note or None, fulfill_state, now, proposal_id),
        )
        if cur.rowcount == 0:
            raise ConflictError("proposal_race", "Proposal was resolved concurrently.")
        ext_work_completed = _maybe_settle_external_audit_proposal_tx(
            rt, tx, prop=prop, action=action, now=now
        )
        write_audit(
            rt,
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type="proposal.resolved",
            resource_type="proposal",
            resource_id=proposal_id,
            detail={"action": action, "action_kind": prop.action_kind},
        )
        resolved_row = tx.fetchone("SELECT * FROM proposals WHERE proposal_id = ?", (proposal_id,))

    if resolved_row is None:
        raise InvariantError("proposal_missing", f"Proposal {proposal_id!r} missing.")
    resolved = row_to_proposal(dict(resolved_row))
    if ext_work_completed and resolved.work_id is not None:
        rt.events.publish("work.completed", now, {"work_id": resolved.work_id})

    # Phase 2: Execute deterministic fulfillment FIRST (so company.git base_main_sha matches)
    final = await _apply_resolution_effect(
        rt, resolved, action=action, note=clean_note, reconcile_outcome=reconcile_outcome
    )

    # Mirror non-empty founder judgment into Company Memory Taste Anchors AFTER fulfillment
    if clean_note:
        await mirror_founder_resolution_note(
            rt,
            proposal_id=proposal_id,
            title=resolved.title,
            action=action,
            resolution_note=clean_note,
        )
    rt.events.publish(
        "proposal.resolved", rt.now_iso(), {"proposal_id": proposal_id, "status": final.status}
    )
    rt.signal_wakeup()
    return final


async def _apply_resolution_effect(
    rt: CompanyRuntime,
    prop: ProposalRecord,
    *,
    action: ResolutionAction,
    note: str,
    reconcile_outcome: ReconcileOutcome | None,
) -> ProposalRecord:
    if prop.action_kind == "decision":
        await _settle_decision(rt, prop, action=action, note=note)
    elif prop.action_kind == "gated_changeset":
        await _settle_gated_changeset(rt, prop, action=action, note=note)
    elif prop.action_kind == "external_action":
        await _settle_external_action_proposal(
            rt, prop, action=action, note=note, reconcile_outcome=reconcile_outcome
        )
    row = rt.db.fetchone("SELECT * FROM proposals WHERE proposal_id = ?", (prop.proposal_id,))
    if row is None:
        raise InvariantError("proposal_missing", f"Proposal {prop.proposal_id!r} missing.")
    return row_to_proposal(dict(row))


def _parse_external_audit_completion_payload(payload_json: str) -> int | None:
    try:
        parsed = json.loads(payload_json)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict) or parsed.get("kind") != "external_audit_completion":
        return None
    raw_seq = parsed.get("expected_update_seq")
    if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq >= 0:
        return raw_seq
    return None


def _maybe_settle_external_audit_proposal_tx(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    prop: ProposalRecord,
    action: ResolutionAction,
    now: str,
) -> bool:
    if action != "approve" or prop.action_kind != "decision" or prop.work_id is None:
        return False
    expected_seq = _parse_external_audit_completion_payload(prop.payload_json)
    if expected_seq is None:
        return False
    w_row = tx.fetchone(
        "SELECT status, latest_update_seq FROM work WHERE work_id = ?", (prop.work_id,)
    )
    has_other_pending = (
        tx.fetchone(
            """
            SELECT 1 FROM proposals
            WHERE work_id = ? AND status = 'pending' AND proposal_id != ? LIMIT 1
            """,
            (prop.work_id, prop.proposal_id),
        )
        is not None
    )
    if (
        w_row is not None
        and str(w_row["status"]) == "blocked"
        and int(w_row["latest_update_seq"]) == expected_seq
        and not has_other_pending
    ):
        cur = tx.execute(
            """
            UPDATE work
            SET status = 'done', lease_until = NULL, wip_ref = NULL,
                company_wip_ref = NULL, completed_at = ?, updated_at = ?
            WHERE work_id = ? AND status = 'blocked' AND latest_update_seq = ?
            """,
            (now, now, prop.work_id, expected_seq),
        )
        if cur.rowcount > 0:
            tx.execute(
                """
                UPDATE findings SET status = 'dismissed', updated_at = ?
                WHERE work_id = ? AND outcome = 'changes_requested' AND status = 'open'
                """,
                (now, prop.work_id),
            )
            wake_dependent_works_tx(
                rt, tx, finished_work_ids=(prop.work_id,), terminal_status="done"
            )
            write_audit(
                rt,
                tx,
                actor_type="founder",
                actor_id="founder",
                event_type="work.external_proposal_approved",
                resource_type="work",
                resource_id=prop.work_id,
                detail={"proposal_id": prop.proposal_id},
            )
            return True
    tx.execute(
        "UPDATE proposals SET fulfillment_status = 'failed' WHERE proposal_id = ?",
        (prop.proposal_id,),
    )
    if w_row is not None and str(w_row["status"]) == "blocked" and not has_other_pending:
        latest_seq = int(w_row["latest_update_seq"])
        append_work_update_tx(
            rt,
            tx,
            work_id=prop.work_id,
            actor_type="system",
            actor_id="proposals",
            kind="proposal_stale_seq",
            note=(
                f"Approved external-completion proposal {prop.proposal_id} had stale "
                f"update seq ({expected_seq} != {latest_seq}); re-queued."
            ),
            requeue_if_waiting_or_blocked=True,
        )
    return False


async def _settle_decision(
    rt: CompanyRuntime, prop: ProposalRecord, *, action: ResolutionAction, note: str
) -> None:
    if prop.work_id is None:
        return
    if (
        action == "approve"
        and _parse_external_audit_completion_payload(prop.payload_json) is not None
    ):
        return
    if action == "reject":
        await cancel_work_cascade(rt, work_id=prop.work_id, reason=note or "Decision rejected.")
        return
    with rt.db.write_tx() as tx:
        append_work_update_tx(
            rt,
            tx,
            work_id=prop.work_id,
            actor_type="founder",
            actor_id="founder",
            kind=f"decision_{action}",
            note=note or f"Founder {action}d decision.",
            requeue_if_waiting_or_blocked=True,
        )


def _complete_gated_changeset_proposal(
    rt: CompanyRuntime,
    prop: ProposalRecord,
    changeset_id: str,
    *,
    close_work_done: bool,
) -> None:
    with rt.db.write_tx() as tx:
        tx.execute(
            "UPDATE proposals SET fulfillment_status = 'completed' WHERE proposal_id = ?",
            (prop.proposal_id,),
        )
        if not close_work_done and prop.work_id:
            append_work_update_tx(
                rt,
                tx,
                work_id=prop.work_id,
                actor_type="founder",
                actor_id="founder",
                kind="checkpoint_merged",
                note=f"Approved checkpoint {changeset_id} merged; resume remaining work.",
                requeue_if_waiting_or_blocked=True,
            )
    if not close_work_done:
        rt.signal_wakeup()


def _preserve_changeset_wip_tx(
    tx: WriteTransaction, *, work_id: str, changeset_id: str, now: str
) -> None:
    """Restore rejected gated candidate into `wip_ref` or `company_wip_ref` before rework."""
    c_row = tx.fetchone(
        "SELECT workspace_id FROM changesets WHERE changeset_id = ?", (changeset_id,)
    )
    if c_row is None:
        return
    w_row = tx.fetchone("SELECT workspace_id FROM work WHERE work_id = ?", (work_id,))
    wip_col = (
        "wip_ref"
        if (w_row is not None and str(w_row["workspace_id"]) == str(c_row["workspace_id"]))
        else "company_wip_ref"
    )
    tx.execute(
        f"UPDATE work SET {wip_col} = ?, updated_at = ? WHERE work_id = ?",
        (f"refs/changesets/{changeset_id}", now, work_id),
    )


def _mark_gated_proposal_failed(
    rt: CompanyRuntime,
    prop: ProposalRecord,
    changeset_id: str,
    *,
    kind: str,
    reason: str,
) -> None:
    now = rt.now_iso()
    with rt.db.write_tx() as tx:
        tx.execute(
            "UPDATE proposals SET fulfillment_status = 'failed' WHERE proposal_id = ?",
            (prop.proposal_id,),
        )
        tx.execute(
            "UPDATE changesets SET status = 'rejected', updated_at = ? WHERE changeset_id = ?",
            (now, changeset_id),
        )
        if prop.work_id:
            _preserve_changeset_wip_tx(tx, work_id=prop.work_id, changeset_id=changeset_id, now=now)
            append_work_update_tx(
                rt,
                tx,
                work_id=prop.work_id,
                actor_type="system",
                actor_id="proposals",
                kind=kind,
                note=reason,
                requeue_if_waiting_or_blocked=True,
            )
    rt.signal_wakeup()


async def _settle_gated_changeset(
    rt: CompanyRuntime, prop: ProposalRecord, *, action: ResolutionAction, note: str
) -> None:
    now = rt.now_iso()
    if prop.changeset_id is None:
        return
    if action == "reject":
        with rt.db.write_tx() as tx:
            tx.execute(
                "UPDATE changesets SET status = 'rejected', updated_at = ? WHERE changeset_id = ?",
                (now, prop.changeset_id),
            )
        if prop.work_id:
            await cancel_work_cascade(
                rt, work_id=prop.work_id, reason=note or "Changeset rejected."
            )
        return
    if action == "steer":
        with rt.db.write_tx() as tx:
            tx.execute(
                "UPDATE changesets SET status = 'rejected', updated_at = ? WHERE changeset_id = ?",
                (now, prop.changeset_id),
            )
            if prop.work_id:
                _preserve_changeset_wip_tx(
                    tx, work_id=prop.work_id, changeset_id=prop.changeset_id, now=now
                )
                append_work_update_tx(
                    rt,
                    tx,
                    work_id=prop.work_id,
                    actor_type="founder",
                    actor_id="founder",
                    kind="proposal_steered",
                    note=note or "Founder steered changeset.",
                    requeue_if_waiting_or_blocked=True,
                )
        rt.signal_wakeup()
        return

    c_row = rt.db.fetchone("SELECT * FROM changesets WHERE changeset_id = ?", (prop.changeset_id,))
    if c_row is None:
        raise NotFoundError("changeset_not_found", f"Changeset {prop.changeset_id!r} missing.")
    chg = row_to_changeset(dict(c_row))
    ws = get_workspace_by_id(rt, chg.workspace_id)
    current_head = await resolve_ref_sha(
        pathlib.Path(ws.root_path), f"refs/heads/{ws.default_branch}"
    )
    payload = json.loads(prop.payload_json or "{}")
    stale = prop.base_main_sha is not None and current_head != prop.base_main_sha
    checks_ok, _ = (
        (False, [])
        if stale
        else await run_standing_checks_on_commit(
            rt, ws, commit_sha=chg.checked_sha, target_branch_sha=current_head
        )
    )
    if stale or not checks_ok:
        reason = (
            "Base main advanced since proposal was created; rebase and submit a new proposal."
            if stale
            else "Standing checks failed during proposal fulfillment."
        )
        _mark_gated_proposal_failed(
            rt, prop, chg.changeset_id, kind="proposal_fulfillment_failed", reason=reason
        )
        return

    close_work_done = payload.get("action", "complete") == "complete"
    expected_seq = _extract_expected_update_seq(chg.check_receipt_json)
    try:
        await land_changeset_three_step(
            rt,
            changeset_id=chg.changeset_id,
            expected_update_seq=expected_seq,
            expected_branch_sha=prop.base_main_sha,
            audited_by="founder_approved",
            close_work_done=close_work_done,
        )
        _complete_gated_changeset_proposal(
            rt, prop, chg.changeset_id, close_work_done=close_work_done
        )
    except PausedError:
        raise
    except ConflictError as exc:
        _mark_gated_proposal_failed(
            rt, prop, chg.changeset_id, kind="proposal_merge_conflict", reason=exc.message
        )


async def _dispatch_approved_external_action(
    rt: CompanyRuntime,
    prop: ProposalRecord,
    ea: ExternalActionRecord,
    now: str,
) -> None:
    c_row = rt.db.fetchone("SELECT * FROM connectors WHERE connector_id = ?", (ea.connector_id,))
    if c_row is None:
        raise NotFoundError("connector_not_found", f"Connector {ea.connector_id!r} missing.")
    conn = row_to_connector(dict(c_row))
    req = json.loads(ea.request_json or "{}")
    with rt.db.write_tx() as tx:
        tx.execute(
            """
            UPDATE external_actions SET status = 'cancelled', updated_at = ?
            WHERE external_action_id = ?
            """,
            (now, ea.external_action_id),
        )
    try:
        dispatched = await execute_external_call(
            rt,
            work_id=ea.work_id,
            run_id=ea.run_id,
            agent_id=ea.agent_id,
            connector_slug=conn.slug,
            client_call_id=f"approved:{prop.proposal_id}",
            method=ea.method,
            path=ea.path,
            body=req.get("body"),
            amount_micros=ea.amount_micros,
            is_mcp_tool=(conn.kind == "mcp"),
            mcp_arguments=req.get("mcp_arguments"),
            founder_override=True,
        )
    except SourdoughError as exc:
        with rt.db.write_tx() as tx:
            tx.execute(
                "UPDATE proposals SET fulfillment_status = 'failed' WHERE proposal_id = ?",
                (prop.proposal_id,),
            )
            if prop.work_id:
                append_work_update_tx(
                    rt,
                    tx,
                    work_id=prop.work_id,
                    actor_type="system",
                    actor_id="proposals",
                    kind="action_approval_failed",
                    note=f"Approved action dispatch failed: {exc.message}",
                    requeue_if_waiting_or_blocked=True,
                )
        raise
    with rt.db.write_tx() as tx:
        tx.execute(
            "UPDATE proposals SET fulfillment_status = 'completed' WHERE proposal_id = ?",
            (prop.proposal_id,),
        )
        if prop.work_id and dispatched.status in {"succeeded", "failed", "reconciled"}:
            disp_note = (
                f"Approved action dispatched: status={dispatched.status} "
                f"({dispatched.external_action_id})."
            )
            append_work_update_tx(
                rt,
                tx,
                work_id=prop.work_id,
                actor_type="founder",
                actor_id="founder",
                kind="action_approved_dispatched",
                note=disp_note,
                requeue_if_waiting_or_blocked=True,
            )


async def _settle_external_action_proposal(
    rt: CompanyRuntime,
    prop: ProposalRecord,
    *,
    action: ResolutionAction,
    note: str,
    reconcile_outcome: ReconcileOutcome | None,
) -> None:
    now = rt.now_iso()
    if prop.external_action_id is None:
        return
    ea_row = rt.db.fetchone(
        "SELECT * FROM external_actions WHERE external_action_id = ?", (prop.external_action_id,)
    )
    if ea_row is None:
        return
    ea = row_to_external_action(dict(ea_row))

    if action == "reconcile":
        with rt.db.write_tx() as tx:
            live_row = tx.fetchone(
                "SELECT * FROM external_actions WHERE external_action_id = ?",
                (prop.external_action_id,),
            )
            if live_row is None:
                return
            live_ea = row_to_external_action(dict(live_row))
            if live_ea.status != "unknown":
                return
            company = get_company_required(rt, tx=tx)
            if (
                reconcile_outcome == "failed"
                and live_ea.budget_reserved
                and live_ea.budget_window_key
                and live_ea.amount_micros
            ):
                release_financial_window(
                    rt,
                    tx,
                    scope_ref=company.company_id,
                    window_key=live_ea.budget_window_key,
                    amount_micros=live_ea.amount_micros,
                )
            tx.execute(
                """
                UPDATE external_actions
                SET status = 'reconciled',
                    budget_reserved = CASE WHEN ? = 'failed' THEN 0 ELSE budget_reserved END,
                    updated_at = ?
                WHERE external_action_id = ? AND status = 'unknown'
                """,
                (reconcile_outcome, now, live_ea.external_action_id),
            )
            if prop.work_id:
                rec_note = (
                    f"Action {live_ea.external_action_id} reconciled as {reconcile_outcome}. {note}"
                ).strip()
                append_work_update_tx(
                    rt,
                    tx,
                    work_id=prop.work_id,
                    actor_type="founder",
                    actor_id="founder",
                    kind="action_reconciled",
                    note=rec_note,
                    requeue_if_waiting_or_blocked=True,
                )
        return

    if action in {"reject", "steer"}:
        with rt.db.write_tx() as tx:
            tx.execute(
                """
                UPDATE external_actions SET status = 'cancelled', updated_at = ?
                WHERE external_action_id = ?
                """,
                (now, ea.external_action_id),
            )
            if prop.work_id:
                append_work_update_tx(
                    rt,
                    tx,
                    work_id=prop.work_id,
                    actor_type="founder",
                    actor_id="founder",
                    kind=f"action_{action}",
                    note=note or f"Held action {action}ed by founder.",
                    requeue_if_waiting_or_blocked=True,
                )
        return

    await _dispatch_approved_external_action(rt, prop, ea, now)


def _inspect_pending_fulfillment_tx(
    tx: WriteTransaction, prop: ProposalRecord
) -> Literal["completed", "awaiting_reconcile", "failed"]:
    if prop.action_kind == "gated_changeset" and prop.changeset_id:
        c_row = tx.fetchone(
            "SELECT status FROM changesets WHERE changeset_id = ?", (prop.changeset_id,)
        )
        if c_row is not None and str(c_row["status"]) == "merged":
            return "completed"
        return "failed"
    if prop.action_kind == "external_action" and prop.external_action_id:
        ea_row = tx.fetchone(
            "SELECT work_id, connector_id FROM external_actions WHERE external_action_id = ?",
            (prop.external_action_id,),
        )
        if ea_row is not None:
            idem_raw = (
                f"{ea_row['work_id']}:{ea_row['connector_id']}:approved:{prop.proposal_id}"
            ).encode()
            idem_key = hashlib.sha256(idem_raw).hexdigest()
            disp_row = tx.fetchone(
                "SELECT status FROM external_actions WHERE idempotency_key = ?", (idem_key,)
            )
            if disp_row is not None:
                disp_status = str(disp_row["status"])
                if disp_status in {"succeeded", "reconciled"}:
                    return "completed"
                if disp_status == "unknown":
                    return "awaiting_reconcile"
    return "failed"


async def settle_pending_fulfillments(rt: CompanyRuntime) -> int:
    """Crash recovery (`start == recover`): converge landed/succeeded vs unfinished proposals."""
    rows = rt.db.fetchall(
        "SELECT * FROM proposals WHERE status = 'approved' AND fulfillment_status = 'pending'"
    )
    settled = 0
    for row in rows:
        prop = row_to_proposal(dict(row))
        with rt.db.write_tx() as tx:
            verdict = _inspect_pending_fulfillment_tx(tx, prop)
            if verdict == "awaiting_reconcile":
                continue
            if verdict == "completed":
                tx.execute(
                    "UPDATE proposals SET fulfillment_status = 'completed' WHERE proposal_id = ?",
                    (prop.proposal_id,),
                )
            else:
                tx.execute(
                    "UPDATE proposals SET fulfillment_status = 'failed' WHERE proposal_id = ?",
                    (prop.proposal_id,),
                )
                now = rt.now_iso()
                if prop.action_kind == "gated_changeset" and prop.changeset_id:
                    tx.execute(
                        """
                        UPDATE changesets SET status = 'rejected', updated_at = ?
                        WHERE changeset_id = ? AND status != 'merged'
                        """,
                        (now, prop.changeset_id),
                    )
                    if prop.work_id:
                        _preserve_changeset_wip_tx(
                            tx, work_id=prop.work_id, changeset_id=prop.changeset_id, now=now
                        )
                if prop.work_id:
                    rec_note = (
                        f"Proposal {prop.proposal_id} interrupted during fulfillment; "
                        "inspect and resubmit."
                    )
                    append_work_update_tx(
                        rt,
                        tx,
                        work_id=prop.work_id,
                        actor_type="system",
                        actor_id="recovery",
                        kind="proposal_recovery",
                        note=rec_note,
                        requeue_if_waiting_or_blocked=True,
                    )
        settled += 1
    return settled
