"""L3 crash-safe `start == recover` convergence of unpaired tool calls and external actions."""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx

from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.errors import SourdoughError
from sourdough.foundation.ports import LlmToolCall, ToolContext
from sourdough.runtime.continuity_store import retire_exports_if_export_call
from sourdough.runtime.runner_helpers import (
    ApprovedExternalDispatcher,
    CompanyLifecycleSink,
    SessionYield,
    TaskCompletionRecovery,
    find_unpaired_tool_calls,
    parse_runner_json_object,
)
from sourdough.runtime.runner_revalidation import (
    SandboxDestroyer,
    fail_held_external_action_in_tx,
    fulfill_approved_blind_child_action,
    park_unknown_external_action,
    revalidate_approved_held_action_in_tx,
    settle_converged_external_outcome,
)
from sourdough.runtime.sessions import (
    SessionRecord,
    append_session_event,
    get_session,
    list_all_session_events,
)
from sourdough.runtime.trigger_inputs import has_unseen_steer
from sourdough.security.gateway import (
    ExternalActionRecord,
    derive_external_idempotency_key,
    get_external_action,
)
from sourdough.security.proposals import ProposalRecord, get_proposal

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.ports import GitProvider
    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.foundation.types import CancellationToken, JsonObject
    from sourdough.platform.db.runtime import CompanyDatabase

_MAX_EA_FALLBACK_ROWS = 256


def find_external_action_for_call(
    db: CompanyDatabase,
    *,
    company_id: str,
    session_id: str,
    llm_output_event_seq: int,
    tool_call_id: str,
) -> ExternalActionRecord | None:
    """Look up `external_actions` strictly bound to `(llm_output_event_seq, tool_call_id)`."""
    idem_key = derive_external_idempotency_key(
        company_id=company_id,
        session_id=session_id,
        llm_output_event_seq=llm_output_event_seq,
        tool_call_id=tool_call_id,
    )
    with db.read_conn() as ro:
        by_key = ro.fetchone(
            "SELECT external_action_id FROM external_actions WHERE idempotency_key = ?;",
            (idem_key,),
        )
        if by_key is not None:
            return get_external_action(ro, str(by_key["external_action_id"]))

        page = ro.fetch_bounded(
            "SELECT external_action_id, request_payload_json FROM external_actions "
            "WHERE session_id = ? ORDER BY created_at DESC LIMIT ?;",
            (session_id, _MAX_EA_FALLBACK_ROWS + 1),
            max_rows=_MAX_EA_FALLBACK_ROWS,
        )
        for row in page.items:
            raw = row["request_payload_json"]
            if not isinstance(raw, str):
                continue
            parsed = parse_runner_json_object(raw)
            if (
                parsed is not None
                and parsed.get("tool_call_id") == tool_call_id
                and parsed.get("llm_output_event_seq") == llm_output_event_seq
            ):
                return get_external_action(ro, str(row["external_action_id"]))
    return None


def _extract_approved_dispatch_arguments(ea: ExternalActionRecord) -> JsonObject | None:
    """Extract authoritative persisted dispatch arguments covered by `ea.request_sha256`."""
    parsed = parse_runner_json_object(ea.request_payload_json)
    if parsed is None:
        return None
    nested = parsed.get("arguments")
    if isinstance(nested, dict):
        return nested
    return parsed


async def _repark_pending_proposal_session(
    db: CompanyDatabase,
    *,
    ses: SessionRecord,
    lease_epoch: int,
    proposal_id: str | None,
    trailing_calls: Sequence[LlmToolCall],
    clock: Clock,
    company_sink: CompanyLifecycleSink,
    sandbox: SandboxDestroyer | None = None,
    scrubber: SecretScrubber | None = None,
) -> SessionYield | None:
    """Atomically recheck proposal is pending before returning session to `waiting_proposal`."""
    now_iso = format_utc(clock.now_utc())
    sandbox_to_destroy: str | None = None
    parked = False
    with db.write_tx() as tx:
        if proposal_id is not None and get_proposal(tx, proposal_id).status != "pending":
            return None
        live = get_session(tx, ses.session_id)
        if live.status == "running" and live.lease_epoch == lease_epoch:
            for trailing in trailing_calls:
                retire_exports_if_export_call(
                    tx,
                    session_id=ses.session_id,
                    tool_name=trailing.name,
                    arguments=trailing.arguments,
                )
                append_session_event(
                    tx,
                    session_id=ses.session_id,
                    event_type="tool_result",
                    provenance="internal_workspace",
                    payload={
                        "tool_call_id": trailing.tool_call_id,
                        "status": "deferred_due_to_proposal_yield",
                        "reason": "prior_held_proposal_still_pending",
                    },
                    clock=clock,
                    expected_lease_epoch=lease_epoch,
                    require_running=True,
                    scrubber=scrubber,
                )
            sandbox_to_destroy = live.sandbox_id
            tx.execute(
                "UPDATE sessions SET status = 'waiting_proposal', sandbox_id = NULL, "
                "sandbox_created_at = NULL, lease_holder = NULL, lease_expires_at = NULL, "
                "updated_at = ? WHERE session_id = ? AND status = 'running' AND lease_epoch = ?;",
                (now_iso, ses.session_id, lease_epoch),
            )
            company_sink.mark_task_waiting_human(tx, task_id=ses.task_id, clock=clock)
            parked = True
    if sandbox is not None and sandbox_to_destroy is not None:
        await sandbox.destroy(sandbox_to_destroy)
    if not parked:
        return SessionYield(kind="paused", session_id=ses.session_id, reason="lease_lost")
    return SessionYield(
        kind="waiting_proposal",
        session_id=ses.session_id,
        proposal_id=proposal_id,
        reason="external_action_proposal_pending",
    )


def _claim_approved_held_action_in_tx(
    db: CompanyDatabase,
    *,
    ses: SessionRecord,
    agent_slug: str,
    last_llm_seq: int,
    lease_epoch: int,
    call: LlmToolCall,
    ea: ExternalActionRecord,
    trace_id: str,
    config: RuntimeConfig,
    clock: Clock,
    scrubber: SecretScrubber | None = None,
) -> tuple[str, str | None, str]:
    """Verify running lease & live policy in one tx, then atomically claim `held -> executing`."""
    with db.write_tx() as tx:
        live_ses = get_session(tx, ses.session_id)
        if live_ses.status != "running" or live_ses.lease_epoch != lease_epoch:
            return "lease_lost", None, ""
        prop: ProposalRecord | None = None
        prop_status = "pending"
        if ea.proposal_id is not None:
            prop = get_proposal(tx, ea.proposal_id)
            prop_status = prop.status
        if prop_status == "pending":
            return "pending", ea.proposal_id, ""
        # Approval records the original decision. A later instruction invalidates
        # the unexecuted attempt, leaving the Agent to judge the new input.
        superseded = prop_status == "approved" and has_unseen_steer(
            tx, ses.session_id, last_llm_seq
        )
        if prop_status != "approved" or superseded:
            fail_held_external_action_in_tx(
                tx,
                ses=live_ses,
                ea=ea,
                call=call,
                lease_epoch=lease_epoch,
                action_status="cancelled",
                result_status="interrupted_by_input" if superseded else prop_status,
                reason_code="session_input_pending" if superseded else "proposal_not_approved",
                detail=(
                    "New input arrived before execution. Reconsider the action."
                    if superseded
                    else f"Proposal ended with status '{prop_status}'."
                ),
                trace_id=trace_id,
                clock=clock,
                scrubber=scrubber,
            )
            return "done", None, ""

        policy_denial, conn_slug = revalidate_approved_held_action_in_tx(
            tx,
            ses=live_ses,
            ea=ea,
            prop=prop,
            call=call,
            agent_slug=agent_slug,
            clock=clock,
            config=config,
        )
        if policy_denial is not None:
            code, detail = policy_denial
            fail_held_external_action_in_tx(
                tx,
                ses=live_ses,
                ea=ea,
                call=call,
                lease_epoch=lease_epoch,
                action_status="failed",
                result_status="failed",
                reason_code=code,
                detail=detail,
                trace_id=trace_id,
                clock=clock,
                scrubber=scrubber,
            )
            return "done", None, ""

        now_iso = format_utc(clock.now_utc())
        claimed = tx.execute(
            "UPDATE external_actions SET status = 'executing', lease_epoch = ?, updated_at = ? "
            "WHERE external_action_id = ? AND status = 'held';",
            (lease_epoch, now_iso, ea.external_action_id),
        )
        if claimed != 1:
            return "done", None, ""
        return "dispatch", None, conn_slug


def _resolve_external_dispatch_preconditions(
    db: CompanyDatabase,
    *,
    ses: SessionRecord,
    ea: ExternalActionRecord,
    call: LlmToolCall,
    lease_epoch: int,
    trace_id: str,
    clock: Clock,
    external_dispatcher: ApprovedExternalDispatcher | None,
    scrubber: SecretScrubber | None,
) -> tuple[JsonObject | None, SessionYield | None]:
    if external_dispatcher is None:
        return None, SessionYield(
            kind="paused",
            session_id=ses.session_id,
            reason="missing_external_dispatcher",
        )
    dispatch_args = _extract_approved_dispatch_arguments(ea)
    if dispatch_args is None:
        with db.write_tx() as tx:
            live_ses = get_session(tx, ses.session_id)
            if live_ses.status == "running" and live_ses.lease_epoch == lease_epoch:
                fail_held_external_action_in_tx(
                    tx,
                    ses=live_ses,
                    ea=ea,
                    call=call,
                    lease_epoch=lease_epoch,
                    action_status="failed",
                    result_status="failed",
                    reason_code="missing_approved_payload",
                    detail="Approved external action lacks persisted request_payload_json.",
                    trace_id=trace_id,
                    clock=clock,
                    scrubber=scrubber,
                )
        return None, None
    return dispatch_args, None


async def _claim_or_repark_held_action(
    db: CompanyDatabase,
    *,
    ses: SessionRecord,
    agent_slug: str,
    last_llm_seq: int,
    lease_epoch: int,
    call: LlmToolCall,
    trailing_calls: Sequence[LlmToolCall],
    ea: ExternalActionRecord,
    trace_id: str,
    config: RuntimeConfig,
    clock: Clock,
    company_sink: CompanyLifecycleSink,
    sandbox: SandboxDestroyer | None,
    scrubber: SecretScrubber | None,
) -> tuple[str, str, SessionYield | None]:
    for _ in range(2):
        decision, pending_prop_id, conn_slug = _claim_approved_held_action_in_tx(
            db,
            ses=ses,
            agent_slug=agent_slug,
            last_llm_seq=last_llm_seq,
            lease_epoch=lease_epoch,
            call=call,
            ea=ea,
            trace_id=trace_id,
            config=config,
            clock=clock,
            scrubber=scrubber,
        )
        if decision == "lease_lost":
            return (
                "stop",
                "",
                SessionYield(
                    kind="paused", session_id=ses.session_id, reason="lease_lost_before_claim"
                ),
            )
        if decision == "done":
            return "stop", "", None
        if decision == "pending":
            reparked = await _repark_pending_proposal_session(
                db,
                ses=ses,
                lease_epoch=lease_epoch,
                proposal_id=pending_prop_id,
                trailing_calls=trailing_calls,
                clock=clock,
                company_sink=company_sink,
                sandbox=sandbox,
                scrubber=scrubber,
            )
            if reparked is not None:
                return "stop", "", reparked
            continue
        return "dispatch", conn_slug, None
    return (
        "stop",
        "",
        SessionYield(kind="paused", session_id=ses.session_id, reason="proposal_state_raced"),
    )


async def _converge_held_external_action(
    db: CompanyDatabase,
    *,
    company_id: str,
    ses: SessionRecord,
    agent_slug: str,
    lease_epoch: int,
    last_llm_seq: int,
    call: LlmToolCall,
    trailing_calls: Sequence[LlmToolCall],
    ea: ExternalActionRecord,
    trace_id: str,
    cancel_token: CancellationToken,
    config: RuntimeConfig,
    clock: Clock,
    company_sink: CompanyLifecycleSink,
    external_dispatcher: ApprovedExternalDispatcher | None = None,
    sandbox: SandboxDestroyer | None = None,
    scrubber: SecretScrubber | None = None,
) -> SessionYield | None:
    """Re-validate an approved `held` action, claim `held -> executing`, dispatch, and settle."""
    is_blind_child_call = call.name in {"session_spawn_child", "session_message"}
    dispatch_args: JsonObject | None = None
    if not is_blind_child_call:
        dispatch_args, early_yield = _resolve_external_dispatch_preconditions(
            db,
            ses=ses,
            ea=ea,
            call=call,
            lease_epoch=lease_epoch,
            trace_id=trace_id,
            clock=clock,
            external_dispatcher=external_dispatcher,
            scrubber=scrubber,
        )
        if early_yield is not None or dispatch_args is None:
            return early_yield

    claim_state, conn_slug, claim_yield = await _claim_or_repark_held_action(
        db,
        ses=ses,
        agent_slug=agent_slug,
        last_llm_seq=last_llm_seq,
        lease_epoch=lease_epoch,
        call=call,
        trailing_calls=trailing_calls,
        ea=ea,
        trace_id=trace_id,
        config=config,
        clock=clock,
        company_sink=company_sink,
        sandbox=sandbox,
        scrubber=scrubber,
    )
    if claim_state != "dispatch":
        return claim_yield

    if is_blind_child_call:
        return fulfill_approved_blind_child_action(
            db,
            ses=ses,
            ea=ea,
            call=call,
            lease_epoch=lease_epoch,
            config=config,
            clock=clock,
            scrubber=scrubber,
        )

    if external_dispatcher is None or dispatch_args is None:
        return SessionYield(
            kind="paused",
            session_id=ses.session_id,
            reason="missing_external_dispatcher",
        )
    ctx = ToolContext(
        company_id=company_id,
        task_id=ses.task_id,
        session_id=ses.session_id,
        agent_id=ses.agent_id,
        agent_slug=agent_slug,
        isolation_scope=ses.isolation_scope,
        priority_lane=ses.priority_lane,
        lease_epoch=lease_epoch,
        llm_output_event_seq=last_llm_seq,
        tool_call_id=call.tool_call_id,
        trace_id=trace_id,
        cancel_token=cancel_token,
    )
    try:
        res = await external_dispatcher(ctx, call.name, conn_slug, dispatch_args)
    except SourdoughError, httpx.HTTPError, OSError, RuntimeError, TimeoutError:
        return await park_unknown_external_action(
            db,
            ses=ses,
            ea=ea,
            dispatched_lease_epoch=lease_epoch,
            expected_running_epoch=lease_epoch,
            reason="approved_external_action_dispatch_unknown",
            trace_id=trace_id,
            clock=clock,
            company_sink=company_sink,
            trailing_calls=trailing_calls,
            sandbox=sandbox,
            scrubber=scrubber,
        )

    return await settle_converged_external_outcome(
        db,
        ses=ses,
        ea=ea,
        call=call,
        lease_epoch=lease_epoch,
        res=res,
        trace_id=trace_id,
        clock=clock,
        company_sink=company_sink,
        trailing_calls=trailing_calls,
        sandbox=sandbox,
        scrubber=scrubber,
    )


async def _reconcile_single_missing_call(
    db: CompanyDatabase,
    *,
    company_id: str,
    ses: SessionRecord,
    agent_slug: str,
    lease_epoch: int,
    last_llm_seq: int,
    call: LlmToolCall,
    trailing_calls: Sequence[LlmToolCall],
    live_head: str | None,
    trace_id: str,
    cancel_token: CancellationToken,
    config: RuntimeConfig,
    clock: Clock,
    company_sink: CompanyLifecycleSink,
    external_dispatcher: ApprovedExternalDispatcher | None = None,
    sandbox: SandboxDestroyer | None = None,
    scrubber: SecretScrubber | None = None,
) -> SessionYield | None:
    """Reconcile one unpaired tool call deterministically without blind retries."""
    ea = find_external_action_for_call(
        db,
        company_id=company_id,
        session_id=ses.session_id,
        llm_output_event_seq=last_llm_seq,
        tool_call_id=call.tool_call_id,
    )
    if ea is not None:
        if ea.status in {"confirmed", "failed", "cancelled"}:
            with db.write_tx() as tx:
                append_session_event(
                    tx,
                    session_id=ses.session_id,
                    event_type="tool_result",
                    provenance="untrusted_external",
                    payload={
                        "tool_call_id": call.tool_call_id,
                        "status": ea.status,
                        "external_action_id": ea.external_action_id,
                        "upstream_ref": ea.upstream_ref,
                    },
                    clock=clock,
                    expected_lease_epoch=lease_epoch,
                    require_running=True,
                    scrubber=scrubber,
                )
            return None
        if ea.status == "held":
            return await _converge_held_external_action(
                db,
                company_id=company_id,
                ses=ses,
                agent_slug=agent_slug,
                lease_epoch=lease_epoch,
                last_llm_seq=last_llm_seq,
                call=call,
                trailing_calls=trailing_calls,
                ea=ea,
                trace_id=trace_id,
                cancel_token=cancel_token,
                config=config,
                clock=clock,
                company_sink=company_sink,
                external_dispatcher=external_dispatcher,
                sandbox=sandbox,
                scrubber=scrubber,
            )
        return await park_unknown_external_action(
            db,
            ses=ses,
            ea=ea,
            expected_running_epoch=lease_epoch,
            reason="external_action_unknown_on_recovery",
            trace_id=trace_id,
            clock=clock,
            company_sink=company_sink,
            trailing_calls=trailing_calls,
            sandbox=sandbox,
            scrubber=scrubber,
        )

    with db.write_tx() as tx:
        retire_exports_if_export_call(
            tx,
            session_id=ses.session_id,
            tool_name=call.name,
            arguments=call.arguments,
        )
        append_session_event(
            tx,
            session_id=ses.session_id,
            event_type="tool_result",
            provenance="internal_workspace",
            payload={
                "tool_call_id": call.tool_call_id,
                "status": "interrupted",
                "current_branch_head_sha": live_head,
            },
            clock=clock,
            expected_lease_epoch=lease_epoch,
            require_running=True,
            scrubber=scrubber,
        )
    return None


def _is_cancelled(token: CancellationToken) -> bool:
    return bool(token.is_cancelled)


async def converge_interrupted_tool_calls(
    db: CompanyDatabase,
    *,
    recover_task_completion: TaskCompletionRecovery,
    company_sink: CompanyLifecycleSink,
    git: GitProvider,
    company_id: str,
    session_id: str,
    lease_epoch: int,
    trace_id: str,
    cancel_token: CancellationToken,
    config: RuntimeConfig,
    clock: Clock,
    external_dispatcher: ApprovedExternalDispatcher | None = None,
    sandbox: SandboxDestroyer | None = None,
    scrubber: SecretScrubber | None = None,
) -> SessionYield | None:
    """Uniform `start == recover`: converge landed merges, approved holds, and unknown I/O."""
    if _is_cancelled(cancel_token):
        return SessionYield(kind="paused", session_id=session_id, reason="cancelled_before_recover")
    with db.read_conn() as ro:
        ses = get_session(ro, session_id)
        if ses.status != "running" or ses.lease_epoch != lease_epoch:
            return None
        events = list_all_session_events(ro, session_id=session_id)
        missing = find_unpaired_tool_calls(events)
        if not missing:
            return None
        last_llm_seq = max(
            (ev.event_seq for ev in events if ev.event_type == "llm_output"), default=0
        )
        task_row = ro.fetchone(
            "SELECT git_branch, base_commit_sha FROM tasks WHERE task_id = ?;",
            (ses.task_id,),
        )
        agt_row = ro.fetchone(
            "SELECT slug FROM agents WHERE agent_id = ?;",
            (ses.agent_id,),
        )
        branch_name = str(task_row["git_branch"]) if task_row is not None else "main"
        base_sha = str(task_row["base_commit_sha"]) if task_row is not None else None
        agent_slug = str(agt_row["slug"]) if agt_row is not None else "agent"

    live_head = git.head_sha(company_id, branch_name) or base_sha
    for idx, call in enumerate(missing):
        if _is_cancelled(cancel_token):
            return SessionYield(kind="paused", session_id=session_id, reason="cancelled")
        if (
            call.name == "task_complete"
            and ses.parent_session_id is None
            and ses.isolation_scope == "standard"
            and await recover_task_completion(ses, call.tool_call_id, trace_id)
        ):
            return SessionYield(
                kind="completed", session_id=session_id, reason="converged_landed_merge"
            )
        yielded = await _reconcile_single_missing_call(
            db,
            company_id=company_id,
            ses=ses,
            agent_slug=agent_slug,
            lease_epoch=lease_epoch,
            last_llm_seq=last_llm_seq,
            call=call,
            trailing_calls=missing[idx + 1 :],
            live_head=live_head,
            trace_id=trace_id,
            cancel_token=cancel_token,
            config=config,
            clock=clock,
            company_sink=company_sink,
            external_dispatcher=external_dispatcher,
            sandbox=sandbox,
            scrubber=scrubber,
        )
        if yielded is not None:
            return yielded
    return None
