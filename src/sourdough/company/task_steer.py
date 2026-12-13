"""L4 canonical human `Task` steering (`steer_task`): async interrupt, headroom, & stranded heal."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from sourdough.company.agents import get_agent
from sourdough.company.tasks import (
    TaskRecord,
    WaitOutput,
    ensure_no_unresolved_task_blockers,
    get_task,
)
from sourdough.foundation.clock import Clock, format_utc, utc_date_str, utc_month_start_str
from sourdough.foundation.errors import ConflictError, ValidationError
from sourdough.foundation.types import JsonValue
from sourdough.platform.sovereignty import get_company
from sourdough.runtime.sessions import (
    SessionRecord,
    append_session_event,
    create_session,
    get_session,
    inspect_wait_targets,
    task_has_untrusted_external,
    transition_session_terminal,
)
from sourdough.security.audit import append_audit_event
from sourdough.security.budget import get_budget_window

if TYPE_CHECKING:
    from sourdough.foundation.ports import BlobStore
    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.foundation.types import AgentPolicy, CompanyPolicy, Provenance
    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle

_JSON_OBJECT_ADAPTER: Final[TypeAdapter[dict[str, JsonValue]]] = TypeAdapter(dict[str, JsonValue])


def _parse_json_object(raw: object) -> dict[str, JsonValue] | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return _JSON_OBJECT_ADAPTER.validate_json(raw)
    except PydanticValidationError:
        return None


def _is_budget_deferred_wait_spec(raw_wait_spec: object) -> bool:
    parsed = _parse_json_object(raw_wait_spec)
    return parsed is not None and isinstance(parsed.get("deferral_kind"), str)


def _has_operating_budget_headroom(
    tx: SqlReadHandle | SqlWriteHandle,
    *,
    company_policy: CompanyPolicy,
    agent_id: str,
    agent_policy: AgentPolicy,
    clock: Clock,
) -> bool:
    now = clock.now_utc()
    day_str = utc_date_str(now)
    comp_daily = get_budget_window(
        tx,
        period_kind="daily",
        window_date=day_str,
        scope_kind="operating",
        scope_ref="",
    )
    if comp_daily.spent_micros >= company_policy.daily_budget_micros:
        return False
    if company_policy.monthly_budget_micros is not None:
        comp_monthly = get_budget_window(
            tx,
            period_kind="monthly",
            window_date=utc_month_start_str(now),
            scope_kind="operating",
            scope_ref="",
        )
        if comp_monthly.spent_micros >= company_policy.monthly_budget_micros:
            return False
    if agent_policy.daily_operating_budget_micros is not None:
        agent_daily = get_budget_window(
            tx,
            period_kind="daily",
            window_date=day_str,
            scope_kind="operating",
            scope_ref=agent_id,
        )
        if agent_daily.spent_micros >= agent_policy.daily_operating_budget_micros:
            return False
    return True


def wake_for_input(
    tx: SqlWriteHandle,
    *,
    ses: SessionRecord,
    clock: Clock,
    scrubber: SecretScrubber | None,
    output: WaitOutput,
) -> None:
    """A change to the work can wake an ordinary wait, preserving its lane and limits."""
    if ses.status == "waiting_async":
        _interrupt_async_wait(
            tx,
            ses=ses,
            has_headroom=False,
            now_iso=format_utc(clock.now_utc()),
            clock=clock,
            scrubber=scrubber,
            max_child_result_bytes=output.config.max_child_result_bytes,
            blob_store=output.blob_store,
            company_id=output.company_id,
            max_blob_bytes=output.config.max_blob_bytes,
            max_company_blob_bytes=output.config.max_company_blob_bytes,
            incoming_event=True,
        )


def _interrupt_async_wait(
    tx: SqlWriteHandle,
    *,
    ses: SessionRecord,
    has_headroom: bool,
    now_iso: str,
    clock: Clock,
    scrubber: SecretScrubber | None,
    max_child_result_bytes: int,
    blob_store: BlobStore | None,
    company_id: str | None,
    max_blob_bytes: int = 128 * 1024 * 1024,
    max_company_blob_bytes: int = 10 * 1024 * 1024 * 1024,
    incoming_event: bool = False,
) -> None:
    """Release a parked wait without promoting incoming data to human steering."""
    spec = _parse_json_object(ses.wait_spec_json)
    wait_call_id = str(spec.get("wait_tool_call_id") or "") if spec is not None else ""
    if wait_call_id and spec is not None:
        raw_sids = spec.get("child_session_ids")
        raw_tids = spec.get("child_task_ids")
        child_sids = [str(s) for s in raw_sids] if isinstance(raw_sids, list) else []
        child_tids = [str(t) for t in raw_tids] if isinstance(raw_tids, list) else []
        targets, _flags, result_prov = inspect_wait_targets(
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
        )
        append_session_event(
            tx,
            session_id=ses.session_id,
            event_type="tool_result",
            provenance=result_prov,
            payload={
                "tool_call_id": wait_call_id,
                "status": "interrupted_by_input"
                if incoming_event
                else "interrupted_by_human_steer",
                "targets": targets,
            },
            clock=clock,
            scrubber=scrubber,
        )
    preserve_delay = incoming_event or (
        not has_headroom and ses.not_before_at is not None and ses.not_before_at > now_iso
    )
    tx.execute(
        "UPDATE sessions SET status='queued',priority_lane=?,wait_spec_json=NULL,"
        "wait_expires_at=NULL,not_before_at=?,updated_at=? WHERE session_id=?;",
        (
            ses.priority_lane if incoming_event else 1,
            ses.not_before_at if preserve_delay else None,
            now_iso,
            ses.session_id,
        ),
    )


def _steer_existing_session_in_tx(
    tx: SqlWriteHandle,
    *,
    ses: SessionRecord,
    has_headroom: bool,
    clean_msg: str,
    member_id: str,
    now_iso: str,
    clock: Clock,
    scrubber: SecretScrubber | None,
    max_child_result_bytes: int,
    blob_store: BlobStore | None,
    company_id: str | None,
) -> None:
    if ses.status == "waiting_async":
        _interrupt_async_wait(
            tx,
            ses=ses,
            has_headroom=has_headroom,
            now_iso=now_iso,
            clock=clock,
            scrubber=scrubber,
            max_child_result_bytes=max_child_result_bytes,
            blob_store=blob_store,
            company_id=company_id,
        )
    elif _is_budget_deferred_wait_spec(ses.wait_spec_json) or (
        not has_headroom and ses.not_before_at is not None and ses.not_before_at > now_iso
    ):
        tx.execute(
            "UPDATE sessions SET priority_lane = 1, updated_at = ? WHERE session_id = ?;",
            (now_iso, ses.session_id),
        )
    else:
        tx.execute(
            "UPDATE sessions SET priority_lane = 1, not_before_at = NULL, updated_at = ? "
            "WHERE session_id = ?;",
            (now_iso, ses.session_id),
        )
    append_session_event(
        tx,
        session_id=ses.session_id,
        event_type="turn_input",
        provenance="human_judgment",
        payload={"text": clean_msg, "steered_by_member_id": member_id},
        clock=clock,
        scrubber=scrubber,
    )


def _reconcile_stranded_waiting_proposal_session(
    tx: SqlWriteHandle,
    *,
    ses: SessionRecord,
    trace_id: str,
    clock: Clock,
    scrubber: SecretScrubber | None,
) -> tuple[str, ...]:
    held_approved = tx.fetchone(
        "SELECT 1 AS hit FROM external_actions ea "
        "JOIN proposals p ON p.proposal_id = ea.proposal_id "
        "WHERE ea.session_id = ? AND ea.status = 'held' AND p.status = 'approved' LIMIT 1;",
        (ses.session_id,),
    )
    if held_approved is not None:
        raise ConflictError(
            "stranded_waiting_proposal_session",
            f"Session '{ses.session_id}' is parked in waiting_proposal with an approved held "
            "external action; resolve or dispatch before steering.",
        )
    _, sandboxes = transition_session_terminal(
        tx,
        session_id=ses.session_id,
        target_status="cancelled",
        trace_id=trace_id,
        clock=clock,
        scrubber=scrubber,
    )
    return sandboxes


def _create_steered_session_in_tx(
    tx: SqlWriteHandle,
    *,
    task: TaskRecord,
    clean_msg: str,
    member_id: str,
    clock: Clock,
    scrubber: SecretScrubber | None,
) -> str:
    has_untrusted = task_has_untrusted_external(tx, task.task_id)
    new_ses = create_session(
        tx,
        task_id=task.task_id,
        agent_id=task.owner_agent_id,
        priority_lane=1,
        isolation_scope="standard",
        clock=clock,
    )
    sid = new_ses.session_id
    carry_prov: Provenance = "untrusted_external" if has_untrusted else "internal_workspace"
    append_session_event(
        tx,
        session_id=sid,
        event_type="compaction",
        provenance=carry_prov,
        payload={
            "kind": "task_steer_carryover",
            "task_id": task.task_id,
            "task_title": task.title[:512],
            "task_description": task.description[:4096],
            "acceptance_criteria": (task.acceptance_criteria or "")[:2048],
            "git_branch": task.git_branch,
            "review_branch": task.review_branch,
        },
        clock=clock,
        scrubber=scrubber,
    )
    append_session_event(
        tx,
        session_id=sid,
        event_type="turn_input",
        provenance="human_judgment",
        payload={"text": clean_msg, "steered_by_member_id": member_id},
        clock=clock,
        scrubber=scrubber,
    )
    return sid


def steer_task(
    tx: SqlWriteHandle,
    *,
    task_id: str,
    message: str,
    member_id: str,
    device_id: str | None,
    trace_id: str,
    clock: Clock,
    scrubber: SecretScrubber | None = None,
    max_child_result_bytes: int = 8192,
    blob_store: BlobStore | None = None,
    company_id: str | None = None,
    sandboxes_to_destroy: list[str] | None = None,
) -> tuple[TaskRecord, str]:
    """Canonical human steer: fail closed on blockers/inactive owner, wake async or blocked."""
    clean_msg = message.strip()
    if not clean_msg:
        raise ValidationError("empty_steer_message", "Steer message must not be empty.")
    company = get_company(tx)
    if company.status != "active" or company.paused:
        raise ConflictError("company_paused", "Cannot steer execution while company is paused.")
    task = get_task(tx, task_id)
    if task.status in {"done", "cancelled"}:
        raise ConflictError("task_terminal", f"Task '{task_id}' is already '{task.status}'.")
    owner_agent = get_agent(tx, task.owner_agent_id)
    if owner_agent.status != "active":
        raise ConflictError(
            "agent_paused_or_retired",
            f"Task owner agent '{owner_agent.slug}' is '{owner_agent.status}'.",
        )
    ensure_no_unresolved_task_blockers(tx, task_id)

    now_iso = format_utc(clock.now_utc())
    has_headroom = _has_operating_budget_headroom(
        tx,
        company_policy=company.policy,
        agent_id=owner_agent.agent_id,
        agent_policy=owner_agent.policy,
        clock=clock,
    )
    active_row = tx.fetchone(
        "SELECT session_id, status FROM sessions "
        "WHERE task_id = ? AND parent_session_id IS NULL "
        "AND status IN ('queued', 'running', 'waiting_async', 'waiting_proposal') LIMIT 1;",
        (task_id,),
    )
    if active_row is not None and str(active_row["status"]) == "waiting_proposal":
        cancelled_sbx = _reconcile_stranded_waiting_proposal_session(
            tx,
            ses=get_session(tx, str(active_row["session_id"])),
            trace_id=trace_id,
            clock=clock,
            scrubber=scrubber,
        )
        if sandboxes_to_destroy is not None and cancelled_sbx:
            sandboxes_to_destroy.extend(cancelled_sbx)
        active_row = None

    if active_row is not None:
        ses = get_session(tx, str(active_row["session_id"]))
        sid = ses.session_id
        _steer_existing_session_in_tx(
            tx,
            ses=ses,
            has_headroom=has_headroom,
            clean_msg=clean_msg,
            member_id=member_id,
            now_iso=now_iso,
            clock=clock,
            scrubber=scrubber,
            max_child_result_bytes=max_child_result_bytes,
            blob_store=blob_store,
            company_id=company_id,
        )
    else:
        sid = _create_steered_session_in_tx(
            tx,
            task=task,
            clean_msg=clean_msg,
            member_id=member_id,
            clock=clock,
            scrubber=scrubber,
        )

    tx.execute(
        "UPDATE tasks SET status = 'running', "
        "human_interventions_count = human_interventions_count + 1, "
        "version = version + 1, updated_at = ? WHERE task_id = ?;",
        (now_iso, task_id),
    )
    append_audit_event(
        tx,
        actor_type="member",
        actor_id=member_id,
        device_id=device_id,
        event_name="task.steered",
        target_ref=task_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
        details={"session_id": sid},
    )
    return get_task(tx, task_id), sid
