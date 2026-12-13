"""L3 `SessionRunner` pre-turn fence, budget reservation, streaming LLM call, and atomic commit."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING

from sourdough.foundation.clock import (
    Clock,
    format_utc,
    next_utc_midnight,
    next_utc_month_start,
    utc_date_str,
    utc_month_start_str,
)
from sourdough.foundation.errors import ServiceUnavailableError, SourdoughError, ValidationError
from sourdough.foundation.ids import generate_uuidv7_str
from sourdough.foundation.ports import (
    GitProvider,
    LlmGateway,
    LlmMessage,
    LlmRequest,
    LlmResponse,
    LlmTargetResolver,
    LlmToolSchema,
    ResolvedLlmTarget,
    StreamDeltaCallback,
    ToolRegistry,
)
from sourdough.foundation.types import (
    AgentPolicy,
    CancellationToken,
    CompanyPolicy,
    LlmAdapterKind,
    canonical_json_dumps,
    is_cli_adapter_kind,
)
from sourdough.platform.sovereignty import get_company
from sourdough.runtime.context import WorkSnapshot, assemble_session_messages, resolve_pinned_main
from sourdough.runtime.runner_helpers import (
    CommittedLlmTurn,
    CompanyLifecycleSink,
    PreparedTurn,
    SessionLimits,
    SessionYield,
    infer_adapter_kind,
    make_budget_fitter,
)
from sourdough.runtime.runner_rollover import (
    fail_task_tree_budget_exhausted_in_tx,
    fail_top_level_session_in_tx,
)
from sourdough.runtime.session_budget import (
    CONTENTION_DEFERRAL_WAIT_SPEC_JSON,
    reserve_operating_budget,
    settle_operating_spend,
)
from sourdough.runtime.sessions import (
    SessionEventRecord,
    SessionRecord,
    append_session_event,
    get_session,
    list_all_session_events,
    park_session_queued,
    renew_session_lease,
    transition_session_terminal,
)
from sourdough.runtime.trigger_inputs import InputBatch, pending_inputs, record_input_delivery
from sourdough.security.audit import append_audit_event
from sourdough.security.budget import (
    BudgetReservationOutcome,
    get_budget_window,
)
from sourdough.security.gateway import ConnectorRecord, list_connectors
from sourdough.security.proposals import ProposalRecord, list_recent_taste_precedents

if TYPE_CHECKING:
    from collections.abc import Callable

    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.ports import BlobStore
    from sourdough.foundation.scrubbing import SecretScrubber, StreamingScrubber
    from sourdough.platform.db.runtime import CompanyDatabase, SqlWriteHandle
    from sourdough.runtime.runner_revalidation import SandboxDestroyer

_CANCEL_GRACE_SECONDS = 2.0
_MAX_NATIVE_SEARCH_CALLS_PER_TURN = 5
_NATIVE_SEARCH_ADAPTERS: frozenset[LlmAdapterKind] = frozenset(
    {"openai-native", "anthropic-native", "google-native"}
)


def _aborted_response(
    *, cost_micros: int = 0, input_tokens: int = 0, output_tokens: int = 0
) -> LlmResponse:
    return LlmResponse(
        text="",
        tool_calls=(),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_micros=cost_micros,
        aborted=True,
    )


def _record_monthly_exhaustion_signal_in_tx(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    trace_id: str,
    clock: Clock,
    company_sink: CompanyLifecycleSink,
) -> None:
    """Emit monthly exhaustion audit event & deduplicated open anomaly finding for founder."""
    now = clock.now_utc()
    month_str = utc_month_start_str(now)
    append_audit_event(
        tx,
        actor_type="system",
        actor_id="session_runner",
        event_name="budget.company_monthly_exhausted",
        target_ref=month_str,
        outcome="denied",
        trace_id=trace_id,
        clock=clock,
        details={"session_id": session_id, "window_date": month_str},
    )
    dedupe_key = f"critical:operating_budget.monthly_exhausted:{month_str[:7]}"
    summary = (
        "Company monthly operating budget cannot fit new LLM turns; sessions are "
        "deferred until next UTC month start or policy adjustment."
    )
    company_sink.record_open_anomaly_finding(
        tx,
        dedupe_key=dedupe_key,
        title=f"Company monthly operating budget exhausted ({month_str[:7]})",
        summary=summary,
        evidence_refs=(session_id,),
        clock=clock,
    )


def _park_running_sessions_for_deferral_in_tx(
    tx: SqlWriteHandle,
    *,
    scope_agent_id: str | None,
    defer_kind: str,
    not_before_at: str | None,
    clock: Clock,
) -> tuple[str, ...]:
    """Park ALL running sessions in scope (company-wide or per-agent) & return sandbox IDs."""
    now_iso = format_utc(clock.now_utc())
    wait_spec = canonical_json_dumps({"deferral_kind": defer_kind})
    where = (
        "status = 'running'" if scope_agent_id is None else "agent_id = ? AND status = 'running'"
    )
    sel_params: tuple[str, ...] = () if scope_agent_id is None else (scope_agent_id,)
    upd_params: tuple[str | None, ...] = (wait_spec, not_before_at, now_iso, *sel_params)
    rows = tx.fetch_bounded(
        f"SELECT session_id, sandbox_id FROM sessions WHERE {where};", sel_params, max_rows=500
    ).items
    tx.execute(
        "UPDATE sessions SET status = 'queued', lease_holder = NULL, lease_expires_at = NULL, "
        "sandbox_id = NULL, sandbox_created_at = NULL, lease_epoch = lease_epoch + 1, "
        f"wait_spec_json = ?, not_before_at = ?, updated_at = ? WHERE {where};",
        upd_params,
    )
    return tuple(str(r["sandbox_id"]) for r in rows if r["sandbox_id"] is not None)


def _classify_post_settle_exhaustion(
    tx: SqlWriteHandle,
    *,
    agent_id: str,
    window_date: str,
    company_policy: CompanyPolicy,
    agent_policy: AgentPolicy,
    clock: Clock,
) -> tuple[str, str | None, str] | None:
    """Return `(defer_kind, scope_agent_id, defer_until_utc)` for the strictest exhausted cap."""
    now = clock.now_utc()
    today_str = utc_date_str(now)
    month_str = utc_month_start_str(now)
    if company_policy.monthly_budget_micros is not None and window_date[:7] == month_str[:7]:
        comp_m = get_budget_window(
            tx, period_kind="monthly", window_date=month_str, scope_kind="operating", scope_ref=""
        )
        if comp_m.spent_micros >= company_policy.monthly_budget_micros:
            return ("company_monthly_exhausted", None, format_utc(next_utc_month_start(now)))
    if window_date == today_str:
        comp_d = get_budget_window(
            tx, period_kind="daily", window_date=today_str, scope_kind="operating", scope_ref=""
        )
        if comp_d.spent_micros >= company_policy.daily_budget_micros:
            return ("company_daily_exhausted", None, format_utc(next_utc_midnight(now)))
        if agent_policy.daily_operating_budget_micros is not None:
            agt_d = get_budget_window(
                tx,
                period_kind="daily",
                window_date=today_str,
                scope_kind="operating",
                scope_ref=agent_id,
            )
            if agt_d.spent_micros >= agent_policy.daily_operating_budget_micros:
                return ("agent_daily_exhausted", agent_id, format_utc(next_utc_midnight(now)))
    return None


def _handle_reservation_shortfall_in_tx(
    tx: SqlWriteHandle,
    *,
    ses: SessionRecord,
    lease_epoch: int,
    res: BudgetReservationOutcome,
    trace_id: str,
    clock: Clock,
    company_sink: CompanyLifecycleSink,
    scrubber: SecretScrubber | None = None,
) -> tuple[SessionYield, tuple[str, ...]]:
    """Map reservation shortfall to marked backoff, scope deferral, child fail, or root fail."""
    sandboxes: tuple[str, ...] = (ses.sandbox_id,) if ses.sandbox_id is not None else ()
    if res.kind == "contention_backoff":
        park_session_queued(
            tx,
            session_id=ses.session_id,
            expected_lease_epoch=lease_epoch,
            clock=clock,
            not_before_at=res.defer_until_utc,
        )
        tx.execute(
            "UPDATE sessions SET wait_spec_json = ? WHERE session_id = ?;",
            (CONTENTION_DEFERRAL_WAIT_SPEC_JSON, ses.session_id),
        )
        return SessionYield(
            kind="contention_backoff",
            session_id=ses.session_id,
            reason="temporary_reservation_contention",
        ), sandboxes
    if res.kind in {
        "company_daily_exhausted",
        "company_monthly_exhausted",
        "agent_daily_exhausted",
    }:
        if res.kind == "company_monthly_exhausted":
            _record_monthly_exhaustion_signal_in_tx(
                tx,
                session_id=ses.session_id,
                trace_id=trace_id,
                clock=clock,
                company_sink=company_sink,
            )
        parked_sbx = _park_running_sessions_for_deferral_in_tx(
            tx,
            scope_agent_id=ses.agent_id if res.kind == "agent_daily_exhausted" else None,
            defer_kind=res.kind,
            not_before_at=res.defer_until_utc,
            clock=clock,
        )
        return SessionYield(
            kind="budget_exhausted", session_id=ses.session_id, reason=res.kind
        ), parked_sbx
    if res.kind == "task_cap_exhausted":
        return fail_task_tree_budget_exhausted_in_tx(
            tx,
            ses=ses,
            lease_epoch=lease_epoch,
            trace_id=trace_id,
            clock=clock,
            company_sink=company_sink,
            scrubber=scrubber,
        )
    if ses.parent_session_id is not None:
        _, term_sbx = transition_session_terminal(
            tx,
            session_id=ses.session_id,
            target_status="failed",
            trace_id=trace_id,
            clock=clock,
            expected_lease_epoch=lease_epoch,
            scrubber=scrubber,
        )
        return SessionYield(kind="failed", session_id=ses.session_id, reason=res.kind), term_sbx
    return fail_top_level_session_in_tx(
        tx,
        ses=ses,
        lease_epoch=lease_epoch,
        reason=res.kind,
        trace_id=trace_id,
        clock=clock,
        company_sink=company_sink,
        scrubber=scrubber,
    )


def _check_top_level_task_owner(
    handle: SqlWriteHandle,
    *,
    ses: SessionRecord,
) -> bool:
    """Verify `tasks.owner_agent_id == sessions.agent_id` for top-level sessions."""
    if ses.parent_session_id is not None:
        return True
    row = handle.fetchone("SELECT owner_agent_id FROM tasks WHERE task_id = ?;", (ses.task_id,))
    return row is not None and str(row["owner_agent_id"]) == ses.agent_id


async def _destroy_sandboxes(
    sandbox: SandboxDestroyer | None, sandbox_ids: tuple[str, ...]
) -> None:
    if sandbox is not None:
        for sbx_id in sandbox_ids:
            await sandbox.destroy(sbx_id)


type _TurnSnapshot = tuple[
    SessionRecord,
    str,
    str,
    str,
    WorkSnapshot | None,
    tuple[SessionEventRecord, ...],
    tuple[ConnectorRecord, ...],
    tuple[ProposalRecord, ...],
    InputBatch | None,
]


def _read_turn_snapshot(
    db: CompanyDatabase, *, session_id: str, lease_epoch: int, config: RuntimeConfig
) -> SessionYield | str | _TurnSnapshot:
    """Read immutable pre-turn snapshot; return SessionYield, pause reason, or payload."""
    with db.read_conn() as ro, ro.read_snapshot():
        company = get_company(ro)
        if company.status != "active" or company.paused:
            return SessionYield(kind="paused", session_id=session_id, reason="company_paused")
        ses = get_session(ro, session_id)
        if ses.status != "running" or ses.lease_epoch != lease_epoch:
            return SessionYield(kind="paused", session_id=session_id, reason="lease_lost")
        work = None
        if ses.parent_session_id is None:
            owner_row = ro.fetchone(
                "SELECT owner_agent_id, review_branch, base_commit_sha, "
                "EXISTS(SELECT 1 FROM tasks WHERE status NOT IN ('done', 'cancelled') "
                "AND task_id != ?) AS other_work, "
                # A bounded hint. Older open findings stay available through finding_query.
                "EXISTS(SELECT 1 FROM (SELECT status FROM findings ORDER BY updated_at DESC "
                "LIMIT 32) WHERE status='open') AS recent_open "
                "FROM tasks WHERE task_id=?;",
                (ses.task_id, ses.task_id),
            )
            if owner_row is None or str(owner_row["owner_agent_id"]) != ses.agent_id:
                return "task_owner_changed"
            if (
                ses.isolation_scope == "standard"
                and not ses.fresh_context
                and owner_row["review_branch"] is None
            ):
                base = owner_row["base_commit_sha"]
                work = WorkSnapshot(
                    base_commit_sha=str(base) if base else None,
                    other_work=bool(owner_row["other_work"]),
                    recent_open_findings=bool(owner_row["recent_open"]),
                )
        agt_row = ro.fetchone(
            "SELECT slug, role_summary, model_preference, status FROM agents WHERE agent_id = ?;",
            (ses.agent_id,),
        )
        if agt_row is None or str(agt_row["status"]) != "active":
            return "agent_paused"
        return (
            ses,
            str(agt_row["slug"]),
            str(agt_row["role_summary"] or ""),
            ses.model_override or str(agt_row["model_preference"]),
            work,
            list_all_session_events(ro, session_id=session_id),
            list_connectors(ro).items,
            list_recent_taste_precedents(ro, limit=config.max_recent_proposals).items,
            pending_inputs(ro, ses),
        )


def _exceeds_live_concurrency_caps(
    tx: SqlWriteHandle,
    *,
    agent_id: str,
    company_policy: CompanyPolicy,
    agent_policy: AgentPolicy,
    now_iso: str,
) -> bool:
    c_row = tx.fetchone(
        "SELECT COUNT(*) AS c FROM sessions "
        "WHERE status = 'running' AND (lease_expires_at IS NULL OR lease_expires_at > ?);",
        (now_iso,),
    )
    if (int(c_row["c"] or 0) if c_row else 0) > company_policy.max_concurrent_sessions:
        return True
    if agent_policy.max_concurrent_sessions is None:
        return False
    a_row = tx.fetchone(
        "SELECT COUNT(*) AS c FROM sessions WHERE agent_id = ? AND status = 'running' "
        "AND (lease_expires_at IS NULL OR lease_expires_at > ?);",
        (agent_id, now_iso),
    )
    return (int(a_row["c"] or 0) if a_row else 0) > agent_policy.max_concurrent_sessions


def _park_for_pre_turn_fence(
    tx: SqlWriteHandle, *, ses: SessionRecord, lease_epoch: int, reason: str, clock: Clock
) -> tuple[SessionYield, tuple[str, ...]]:
    sbx = (ses.sandbox_id,) if ses.sandbox_id is not None else ()
    park_session_queued(
        tx, session_id=ses.session_id, expected_lease_epoch=lease_epoch, clock=clock
    )
    return SessionYield(kind="paused", session_id=ses.session_id, reason=reason), sbx


def _reserve_turn_in_tx(
    db: CompanyDatabase,
    *,
    session_id: str,
    lease_epoch: int,
    agent_slug: str,
    context_max_event_seq: int,
    incoming: InputBatch | None,
    company_ref: str | None,
    call_id: str,
    call_max: int,
    min_viable_cost: int,
    fitted_request: list[LlmRequest],
    fit_fn: Callable[[int], int | None],
    limits: SessionLimits,
    trace_id: str,
    config: RuntimeConfig,
    clock: Clock,
    company_sink: CompanyLifecycleSink,
    scrubber: SecretScrubber | None = None,
) -> tuple[PreparedTurn | SessionYield, tuple[str, ...]]:
    """Atomic Phase 3: reload live policy/concurrency fences, reserve budget, and renew lease."""
    with db.write_tx() as tx:
        live_comp = get_company(tx)
        if live_comp.status != "active" or live_comp.paused:
            return SessionYield(kind="paused", session_id=session_id, reason="company_paused"), ()
        live_ses = get_session(tx, session_id)
        if live_ses.status != "running" or live_ses.lease_epoch != lease_epoch:
            return SessionYield(kind="paused", session_id=session_id, reason="lease_lost"), ()
        live_agt = tx.fetchone(
            "SELECT status, policy_json FROM agents WHERE agent_id = ?;", (live_ses.agent_id,)
        )
        if live_agt is None or str(live_agt["status"]) != "active":
            return _park_for_pre_turn_fence(
                tx, ses=live_ses, lease_epoch=lease_epoch, reason="agent_paused", clock=clock
            )
        if not _check_top_level_task_owner(tx, ses=live_ses):
            return _park_for_pre_turn_fence(
                tx, ses=live_ses, lease_epoch=lease_epoch, reason="task_owner_changed", clock=clock
            )

        live_agent_policy = AgentPolicy.model_validate_json(str(live_agt["policy_json"]))
        now_iso = format_utc(clock.now_utc())
        if _exceeds_live_concurrency_caps(
            tx,
            agent_id=live_ses.agent_id,
            company_policy=live_comp.policy,
            agent_policy=live_agent_policy,
            now_iso=now_iso,
        ):
            return _park_for_pre_turn_fence(
                tx,
                ses=live_ses,
                lease_epoch=lease_epoch,
                reason="concurrency_cap_narrowed",
                clock=clock,
            )

        if live_ses.lease_expires_at is not None and live_ses.lease_expires_at <= now_iso:
            return SessionYield(kind="paused", session_id=session_id, reason="lease_expired"), ()
        if live_ses.lease_holder is not None and not renew_session_lease(
            tx,
            session_id=session_id,
            lease_holder=live_ses.lease_holder,
            lease_epoch=lease_epoch,
            lease_ttl_seconds=config.lease_ttl_seconds,
            clock=clock,
        ):
            return SessionYield(kind="paused", session_id=session_id, reason="lease_expired"), ()

        res = reserve_operating_budget(
            tx,
            session_id=session_id,
            task_id=live_ses.task_id,
            agent_id=live_ses.agent_id,
            call_id=call_id,
            call_max_micros=call_max,
            min_viable_micros=min_viable_cost,
            company_policy=live_comp.policy,
            agent_policy=live_agent_policy,
            default_session_cost_cap=limits.max_session_cost_micros,
            trace_id=trace_id,
            clock=clock,
            fit_call_micros=fit_fn,
        )
        if res.kind != "reserved":
            return _handle_reservation_shortfall_in_tx(
                tx,
                ses=live_ses,
                lease_epoch=lease_epoch,
                res=res,
                trace_id=trace_id,
                clock=clock,
                company_sink=company_sink,
                scrubber=scrubber,
            )
        return (
            PreparedTurn(
                session=live_ses,
                lease_epoch=lease_epoch,
                agent_slug=agent_slug,
                company_policy=live_comp.policy,
                agent_policy=live_agent_policy,
                request=fitted_request[0],
                call_id=call_id,
                window_date=res.window_date or now_iso[:10],
                turn_start_event_seq=context_max_event_seq,
                incoming=incoming,
                company_ref=company_ref,
            ),
            (),
        )


def _fail_session_on_terminal_error_in_tx(
    tx: SqlWriteHandle,
    *,
    ses: SessionRecord,
    lease_epoch: int,
    reason: str,
    trace_id: str,
    clock: Clock,
    company_sink: CompanyLifecycleSink,
    scrubber: SecretScrubber | None = None,
    blob_store: BlobStore | None = None,
    company_id: str | None = None,
    config: RuntimeConfig | None = None,
) -> tuple[SessionYield, tuple[str, ...]]:
    live = get_session(tx, ses.session_id)
    if live.status != "running" or live.lease_epoch != lease_epoch:
        return SessionYield(kind="paused", session_id=ses.session_id, reason="lease_lost"), ()
    if live.parent_session_id is not None:
        _, sandboxes = transition_session_terminal(
            tx,
            session_id=ses.session_id,
            target_status="failed",
            trace_id=trace_id,
            clock=clock,
            expected_lease_epoch=lease_epoch,
            max_child_result_bytes=config.max_child_result_bytes if config else 8192,
            max_blob_bytes=config.max_blob_bytes if config else 128 * 1024 * 1024,
            max_company_blob_bytes=(
                config.max_company_blob_bytes if config else 10 * 1024 * 1024 * 1024
            ),
            scrubber=scrubber,
            blob_store=blob_store,
            company_id=company_id,
        )
        return SessionYield(kind="failed", session_id=ses.session_id, reason=reason), sandboxes
    return fail_top_level_session_in_tx(
        tx,
        ses=live,
        lease_epoch=lease_epoch,
        reason=reason,
        trace_id=trace_id,
        clock=clock,
        company_sink=company_sink,
        scrubber=scrubber,
        blob_store=blob_store,
        company_id=company_id,
        config=config,
    )


async def _fail_turn_on_config_error(
    db: CompanyDatabase,
    *,
    ses: SessionRecord,
    lease_epoch: int,
    model: str,
    adapter_kind: str,
    exc: ValidationError,
    trace_id: str,
    clock: Clock,
    company_sink: CompanyLifecycleSink,
    sandbox: SandboxDestroyer | None,
    scrubber: SecretScrubber | None,
    blob_store: BlobStore | None,
    company_id: str,
    config: RuntimeConfig,
) -> SessionYield:
    sbx_to_drop: tuple[str, ...] = ()
    with db.write_tx() as tx:
        append_audit_event(
            tx,
            actor_type="system",
            actor_id="session_runner",
            event_name=f"llm.config.{exc.code}",
            target_ref=ses.session_id,
            outcome="failed",
            trace_id=trace_id,
            clock=clock,
            details={"model": model, "adapter_kind": adapter_kind, "code": exc.code},
        )
        fail_yield, sbx_to_drop = _fail_session_on_terminal_error_in_tx(
            tx,
            ses=ses,
            lease_epoch=lease_epoch,
            reason=exc.code,
            trace_id=trace_id,
            clock=clock,
            company_sink=company_sink,
            scrubber=scrubber,
            blob_store=blob_store,
            company_id=company_id,
            config=config,
        )
    await _destroy_sandboxes(sandbox, sbx_to_drop)
    return fail_yield


async def prepare_turn_and_reserve(
    db: CompanyDatabase,
    *,
    company_id: str,
    git: GitProvider,
    llm: LlmGateway,
    tools: ToolRegistry,
    session_id: str,
    lease_epoch: int,
    limits: SessionLimits,
    trace_id: str,
    config: RuntimeConfig,
    clock: Clock,
    company_sink: CompanyLifecycleSink,
    llm_target_resolver: LlmTargetResolver | None = None,
    llm_key_resolver: Callable[[LlmAdapterKind], str | None] | None = None,
    llm_base_url_resolver: Callable[[LlmAdapterKind], str | None] | None = None,
    sandbox: SandboxDestroyer | None = None,
    scrubber: SecretScrubber | None = None,
    blob_store: BlobStore | None = None,
) -> PreparedTurn | SessionYield:
    """Three-phase turn prep: snapshot fence -> off-lock Git context -> atomic budget reserve."""
    snap = _read_turn_snapshot(db, session_id=session_id, lease_epoch=lease_epoch, config=config)
    if isinstance(snap, SessionYield):
        return snap
    if isinstance(snap, str):
        sbx_to_drop: tuple[str, ...] = ()
        with db.write_tx() as tx:
            live_s = get_session(tx, session_id)
            if live_s.status == "running" and live_s.lease_epoch == lease_epoch:
                sbx_to_drop = (live_s.sandbox_id,) if live_s.sandbox_id is not None else ()
                park_session_queued(
                    tx, session_id=session_id, expected_lease_epoch=lease_epoch, clock=clock
                )
        await _destroy_sandboxes(sandbox, sbx_to_drop)
        return SessionYield(kind="paused", session_id=session_id, reason=snap)

    (
        ses,
        agent_slug,
        agent_role_summary,
        model,
        work,
        events,
        connectors_snap,
        props,
        incoming,
    ) = snap
    context_max_event_seq = max((ev.event_seq for ev in events), default=0)
    adapter_kind: LlmAdapterKind = infer_adapter_kind(model)

    async def _fail_cfg(exc: ValidationError) -> SessionYield:
        return await _fail_turn_on_config_error(
            db,
            ses=ses,
            lease_epoch=lease_epoch,
            model=model,
            adapter_kind=adapter_kind,
            exc=exc,
            trace_id=trace_id,
            clock=clock,
            company_sink=company_sink,
            sandbox=sandbox,
            scrubber=scrubber,
            blob_store=blob_store,
            company_id=company_id,
            config=config,
        )

    try:
        target = (
            llm_target_resolver(model)
            if llm_target_resolver is not None
            else ResolvedLlmTarget(
                adapter_kind=adapter_kind,
                api_key=llm_key_resolver(adapter_kind) if llm_key_resolver is not None else None,
                base_url=llm_base_url_resolver(adapter_kind)
                if llm_base_url_resolver is not None
                else None,
            )
        )
    except ValidationError as exc:
        return await _fail_cfg(exc)
    adapter_kind = target.adapter_kind
    company_ref = (
        resolve_pinned_main(git, company_id) if ses.isolation_scope != "workspace_blind" else None
    )
    messages = assemble_session_messages(
        pinned_main_sha=company_ref,
        max_turns=limits.max_turns,
        work=work,
        company_id=company_id,
        session=ses,
        agent_slug=agent_slug,
        agent_role_summary=agent_role_summary,
        events=events,
        git=git,
        connectors=connectors_snap,
        recent_proposals=props,
        config=config,
        now_utc_iso=format_utc(clock.now_utc()),
        active_adapter_kind=adapter_kind,
    )
    if incoming is not None:
        messages = (*messages[:-1], LlmMessage(role="user", content=incoming.text), messages[-1])
    tool_schemas = tuple(
        LlmToolSchema(name=t.name, description=t.description, input_schema=t.input_schema)
        for t in tools.for_scope(ses.isolation_scope)
    )
    enable_native_search = (
        ses.isolation_scope == "workspace_blind" and adapter_kind in _NATIVE_SEARCH_ADAPTERS
    )
    request = LlmRequest(
        model=model,
        messages=messages,
        tools=tool_schemas,
        max_output_tokens=limits.max_output_tokens,
        adapter_kind=adapter_kind,
        api_key=target.api_key,
        base_url=target.base_url,
        cli_binary=target.cli_binary,
        enable_native_web_search=enable_native_search,
        max_native_search_calls=_MAX_NATIVE_SEARCH_CALLS_PER_TURN if enable_native_search else 0,
    )
    try:
        call_max, min_viable_cost, fitted_request, fit_fn = make_budget_fitter(llm, request)
    except ValidationError as exc:
        return await _fail_cfg(exc)
    outcome, sandboxes_to_destroy = _reserve_turn_in_tx(
        db,
        session_id=session_id,
        lease_epoch=lease_epoch,
        agent_slug=agent_slug,
        context_max_event_seq=context_max_event_seq,
        incoming=incoming,
        company_ref=company_ref,
        call_id=f"llm_{generate_uuidv7_str()}",
        call_max=call_max,
        min_viable_cost=min_viable_cost,
        fitted_request=fitted_request,
        fit_fn=fit_fn,
        limits=limits,
        trace_id=trace_id,
        config=config,
        clock=clock,
        company_sink=company_sink,
        scrubber=scrubber,
    )
    await _destroy_sandboxes(sandbox, sandboxes_to_destroy)
    return outcome


async def _await_llm_or_cancel(
    llm: LlmGateway,
    *,
    request: LlmRequest,
    cancel_token: CancellationToken,
    delta_cb: StreamDeltaCallback | None,
) -> tuple[LlmResponse, bool]:
    """Await `llm.complete`, returning `(response, usage_unknown)` on forced cancel timeout."""
    llm_task = asyncio.create_task(
        llm.complete(request, cancel_token=cancel_token, on_delta=delta_cb)
    )
    cancel_task = asyncio.create_task(cancel_token.wait())
    try:
        done, _pending = await asyncio.wait(
            {llm_task, cancel_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if llm_task in done:
            cancel_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await cancel_task
            return llm_task.result(), False

        # Cooperative cancel fired: allow gateway briefly to return exact partial cost_micros!
        try:
            return await asyncio.wait_for(llm_task, timeout=_CANCEL_GRACE_SECONDS), False
        except TimeoutError:
            llm_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await llm_task
            # NEVER fabricate zero spend when usage is unknown: flag conservative settlement!
            return _aborted_response(), True
    finally:
        for task in (llm_task, cancel_task):
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task


def _extract_partial_cost_from_error(exc: SourdoughError) -> tuple[int, int, int]:
    """Read exact partial spend/tokens carried on gateway errors."""
    d = exc.details if isinstance(exc.details, dict) else {}

    def _u(key: str) -> int:
        v = d.get(key, 0)
        return max(0, v) if isinstance(v, int) and not isinstance(v, bool) else 0

    return _u("partial_cost_micros"), _u("partial_input_tokens"), _u("partial_output_tokens")


async def invoke_llm_for_turn(
    llm: LlmGateway,
    request: LlmRequest,
    *,
    cancel_token: CancellationToken,
    scrubber: SecretScrubber,
    on_stream_delta: StreamDeltaCallback | None = None,
) -> tuple[LlmResponse, SourdoughError | None]:
    """Stream model response with scrubbed deltas; preserve partial/unknown spend on abort."""
    if cancel_token.is_cancelled:
        return _aborted_response(), None
    stream_scrub: StreamingScrubber | None = None
    delta_cb: StreamDeltaCallback | None = None
    if on_stream_delta is not None:
        stream_scrub = scrubber.create_stream_scrubber()

        async def _scrubbed_delta(chunk: str) -> None:
            if clean := stream_scrub.feed(chunk):
                await on_stream_delta(clean)

        delta_cb = _scrubbed_delta

    try:
        resp, usage_unknown = await _await_llm_or_cancel(
            llm, request=request, cancel_token=cancel_token, delta_cb=delta_cb
        )
    except SourdoughError as exc:
        p_cost, p_in, p_out = _extract_partial_cost_from_error(exc)
        err_out: SourdoughError = (
            ServiceUnavailableError(
                exc.code, exc.message, details={**exc.details, "usage_unknown": True}
            )
            if exc.code
            in {
                "llm_usage_missing",
                "llm_response_too_large",
                "llm_invalid_json",
                "cli_tool_escape_blocked",
            }
            and not exc.details.get("usage_unknown")
            else exc
        )
        return _aborted_response(
            cost_micros=p_cost, input_tokens=p_in, output_tokens=p_out
        ), err_out
    else:
        missing_usage = resp.aborted and not (
            resp.input_tokens or resp.output_tokens or resp.cost_micros or resp.native_search_calls
        )
        if usage_unknown or missing_usage:
            err = ServiceUnavailableError(
                "llm_cancel_usage_unknown",
                "Aborted LLM request returned without authoritative usage.",
                details={"usage_unknown": True},
            )
            return resp, err
        return resp, None
    finally:
        if stream_scrub and on_stream_delta and (tail := stream_scrub.flush()):
            await on_stream_delta(tail)


def _reload_live_policies_in_tx(
    tx: SqlWriteHandle, prep: PreparedTurn
) -> tuple[CompanyPolicy, AgentPolicy]:
    live_comp = get_company(tx).policy
    row = tx.fetchone(
        "SELECT policy_json FROM agents WHERE agent_id = ?;", (prep.session.agent_id,)
    )
    live_agt = (
        AgentPolicy.model_validate_json(str(row["policy_json"]))
        if row is not None and row["policy_json"]
        else prep.agent_policy
    )
    return live_comp, live_agt


def _apply_scope_budget_deferral_if_exhausted(
    tx: SqlWriteHandle,
    *,
    prep: PreparedTurn,
    trace_id: str,
    clock: Clock,
    company_sink: CompanyLifecycleSink,
) -> tuple[SessionYield | None, tuple[str, ...]]:
    live_comp, live_agt = _reload_live_policies_in_tx(tx, prep)
    exhausted = _classify_post_settle_exhaustion(
        tx,
        agent_id=prep.session.agent_id,
        window_date=prep.window_date,
        company_policy=live_comp,
        agent_policy=live_agt,
        clock=clock,
    )
    if exhausted is None:
        return None, ()
    defer_kind, scope_agent_id, defer_until = exhausted
    if defer_kind == "company_monthly_exhausted":
        _record_monthly_exhaustion_signal_in_tx(
            tx,
            session_id=prep.session.session_id,
            trace_id=trace_id,
            clock=clock,
            company_sink=company_sink,
        )
    sandboxes = _park_running_sessions_for_deferral_in_tx(
        tx,
        scope_agent_id=scope_agent_id,
        defer_kind=defer_kind,
        not_before_at=defer_until,
        clock=clock,
    )
    return (
        SessionYield(
            kind="budget_exhausted", session_id=prep.session.session_id, reason=defer_kind
        ),
        sandboxes,
    )


def _apply_prose_only_guard_in_tx(
    tx: SqlWriteHandle,
    *,
    prep: PreparedTurn,
    consecutive_prose_only: int,
    trace_id: str,
    clock: Clock,
    company_sink: CompanyLifecycleSink,
    scrubber: SecretScrubber | None = None,
    blob_store: BlobStore | None = None,
    company_id: str | None = None,
    config: RuntimeConfig | None = None,
) -> tuple[CommittedLlmTurn | SessionYield, tuple[str, ...]]:
    """Enforce `harness.md` §2.4 prose-only completion guard for child vs. top-level sessions."""
    sid = prep.session.session_id
    if prep.session.parent_session_id is not None:
        unseen = tx.fetchone(
            "SELECT 1 AS hit FROM session_events "
            "WHERE session_id = ? AND event_type = 'turn_input' AND event_seq > ? LIMIT 1;",
            (sid, prep.turn_start_event_seq),
        )
        if unseen is not None:
            defer_yield, defer_sbx = _apply_scope_budget_deferral_if_exhausted(
                tx, prep=prep, trace_id=trace_id, clock=clock, company_sink=company_sink
            )
            if defer_yield is not None:
                return defer_yield, defer_sbx
            return CommittedLlmTurn(llm_event_seq=0, tool_calls=(), next_prose_count=0), ()
        _, sandboxes = transition_session_terminal(
            tx,
            session_id=sid,
            target_status="completed",
            trace_id=trace_id,
            clock=clock,
            expected_lease_epoch=prep.lease_epoch,
            max_child_result_bytes=config.max_child_result_bytes if config else 8192,
            max_blob_bytes=config.max_blob_bytes if config else 128 * 1024 * 1024,
            max_company_blob_bytes=config.max_company_blob_bytes
            if config
            else 10 * 1024 * 1024 * 1024,
            scrubber=scrubber,
            blob_store=blob_store,
            company_id=company_id,
        )
        _, defer_sbx = _apply_scope_budget_deferral_if_exhausted(
            tx, prep=prep, trace_id=trace_id, clock=clock, company_sink=company_sink
        )
        return (
            SessionYield(kind="completed", session_id=sid, reason="child_final_output"),
            sandboxes + defer_sbx,
        )

    next_count = consecutive_prose_only + 1
    if next_count >= 3:
        fail_yield, fail_sbx = fail_top_level_session_in_tx(
            tx,
            ses=prep.session,
            lease_epoch=prep.lease_epoch,
            reason="repeated_prose_only_turns",
            trace_id=trace_id,
            clock=clock,
            company_sink=company_sink,
            scrubber=scrubber,
            blob_store=blob_store,
            company_id=company_id,
            config=config,
        )
        _, defer_sbx = _apply_scope_budget_deferral_if_exhausted(
            tx, prep=prep, trace_id=trace_id, clock=clock, company_sink=company_sink
        )
        return fail_yield, fail_sbx + defer_sbx

    append_session_event(
        tx,
        session_id=sid,
        event_type="system_notice",
        provenance="internal_workspace",
        payload={
            "message": (
                "Top-level task sessions cannot finish with prose alone. "
                "Call `task_complete`, `proposal_request`, or invoke tools to continue."
            ),
        },
        clock=clock,
        expected_lease_epoch=prep.lease_epoch,
        require_running=True,
        scrubber=scrubber,
    )
    defer_yield, defer_sbx = _apply_scope_budget_deferral_if_exhausted(
        tx, prep=prep, trace_id=trace_id, clock=clock, company_sink=company_sink
    )
    if defer_yield is not None:
        return defer_yield, defer_sbx
    return CommittedLlmTurn(llm_event_seq=0, tool_calls=(), next_prose_count=next_count), ()


def _record_cli_tool_escape_signal_in_tx(
    tx: SqlWriteHandle,
    *,
    prep: PreparedTurn,
    llm_err: SourdoughError,
    trace_id: str,
    clock: Clock,
    company_sink: CompanyLifecycleSink,
    scrubber: SecretScrubber | None,
) -> None:
    raw_observed = str(llm_err.details.get("observed_event") or "")
    scrubbed = scrubber.scrub_text(raw_observed) if scrubber is not None else raw_observed
    observed = scrubbed[:200]
    append_audit_event(
        tx,
        actor_type="system",
        actor_id="session_runner",
        event_name="security.cli_tool_escape_blocked",
        target_ref=prep.session.session_id,
        outcome="denied",
        trace_id=trace_id,
        clock=clock,
        details={
            "adapter_kind": prep.request.adapter_kind,
            "model": prep.request.model,
            "call_id": prep.call_id,
            "observed_event": observed,
        },
        scrubber=scrubber,
    )
    company_sink.record_open_anomaly_finding(
        tx,
        dedupe_key=f"critical:cli_tool_escape:{prep.session.session_id}",
        title="Local CLI adapter attempted disallowed tool execution",
        summary=(
            f"Terminated '{prep.request.adapter_kind}' subprocess for session "
            f"{prep.session.session_id} after disallowed tool event "
            f"({observed or 'unknown'})."
        ),
        evidence_refs=(prep.session.session_id, prep.session.task_id),
        clock=clock,
    )


def _handle_aborted_llm_turn_in_tx(
    tx: SqlWriteHandle,
    *,
    prep: PreparedTurn,
    llm_err: SourdoughError | None,
    trace_id: str,
    clock: Clock,
    company_sink: CompanyLifecycleSink,
    scrubber: SecretScrubber | None,
    blob_store: BlobStore | None,
    company_id: str | None,
    config: RuntimeConfig | None,
) -> tuple[SessionYield, tuple[str, ...]]:
    if llm_err is not None and llm_err.code in {
        "cli_tool_escape_blocked",
        "cli_llm_adapter_not_wired",
    }:
        if llm_err.code == "cli_tool_escape_blocked":
            _record_cli_tool_escape_signal_in_tx(
                tx,
                prep=prep,
                llm_err=llm_err,
                trace_id=trace_id,
                clock=clock,
                company_sink=company_sink,
                scrubber=scrubber,
            )
        fail_yield, fail_sbx = _fail_session_on_terminal_error_in_tx(
            tx,
            ses=prep.session,
            lease_epoch=prep.lease_epoch,
            reason=llm_err.code,
            trace_id=trace_id,
            clock=clock,
            company_sink=company_sink,
            scrubber=scrubber,
            blob_store=blob_store,
            company_id=company_id,
            config=config,
        )
        _, defer_sbx = _apply_scope_budget_deferral_if_exhausted(
            tx, prep=prep, trace_id=trace_id, clock=clock, company_sink=company_sink
        )
        return fail_yield, fail_sbx + defer_sbx
    defer_yield, sandboxes = _apply_scope_budget_deferral_if_exhausted(
        tx, prep=prep, trace_id=trace_id, clock=clock, company_sink=company_sink
    )
    return (
        defer_yield
        or SessionYield(
            kind="paused", session_id=prep.session.session_id, reason="llm_stream_aborted"
        ),
        sandboxes,
    )


def _handle_unsettled_llm_turn_in_tx(
    tx: SqlWriteHandle,
    *,
    prep: PreparedTurn,
    llm_err: SourdoughError | None,
    consecutive_prose_only: int,
    trace_id: str,
    clock: Clock,
    company_sink: CompanyLifecycleSink,
    scrubber: SecretScrubber | None,
) -> CommittedLlmTurn | SessionYield:
    if llm_err is not None and llm_err.code == "cli_tool_escape_blocked":
        _record_cli_tool_escape_signal_in_tx(
            tx,
            prep=prep,
            llm_err=llm_err,
            trace_id=trace_id,
            clock=clock,
            company_sink=company_sink,
            scrubber=scrubber,
        )
        return SessionYield(
            kind="paused",
            session_id=prep.session.session_id,
            reason="cli_tool_escape_blocked",
        )
    return CommittedLlmTurn(llm_event_seq=0, tool_calls=(), next_prose_count=consecutive_prose_only)


async def commit_llm_turn(
    db: CompanyDatabase,
    *,
    prep: PreparedTurn,
    llm_resp: LlmResponse,
    elapsed_ms: int,
    consecutive_prose_only: int,
    trace_id: str,
    clock: Clock,
    company_sink: CompanyLifecycleSink,
    usage_unknown: bool = False,
    llm_err: SourdoughError | None = None,
    sandbox: SandboxDestroyer | None = None,
    scrubber: SecretScrubber | None = None,
    blob_store: BlobStore | None = None,
    company_id: str | None = None,
    config: RuntimeConfig | None = None,
) -> CommittedLlmTurn | SessionYield:
    """Single BEGIN IMMEDIATE: idempotent spend settle -> fence llm_output -> scope deferral."""
    result: CommittedLlmTurn | SessionYield
    sandboxes_to_destroy: tuple[str, ...] = ()

    with db.write_tx() as tx:
        # 1. Lease-independent idempotent spend settlement (conservative if usage_unknown!).
        settle_cost = llm_resp.cost_micros
        event_name = "spend.operating.settled"
        if usage_unknown:
            res_row = tx.fetchone(
                "SELECT active_reservation_micros FROM sessions "
                "WHERE session_id = ? AND active_reservation_call_id = ?;",
                (prep.session.session_id, prep.call_id),
            )
            reserved = int(res_row["active_reservation_micros"] or 0) if res_row is not None else 0
            settle_cost = max(settle_cost, reserved)
            event_name = "spend.cancel_usage_unknown_conservative_settle"
        settled_now = settle_operating_spend(
            tx,
            session_id=prep.session.session_id,
            agent_id=prep.session.agent_id,
            call_id=prep.call_id,
            exact_cost_micros=settle_cost,
            window_date=prep.window_date,
            trace_id=trace_id,
            clock=clock,
            event_name=event_name,
        )
        if not settled_now:
            return _handle_unsettled_llm_turn_in_tx(
                tx,
                prep=prep,
                llm_err=llm_err,
                consecutive_prose_only=consecutive_prose_only,
                trace_id=trace_id,
                clock=clock,
                company_sink=company_sink,
                scrubber=scrubber,
            )

        now_iso = format_utc(clock.now_utc())
        tx.execute(
            "UPDATE sessions SET input_tokens = input_tokens + ?, "
            "output_tokens = output_tokens + ?, active_duration_ms = active_duration_ms + ?, "
            "updated_at = ? WHERE session_id = ?;",
            (
                llm_resp.input_tokens,
                llm_resp.output_tokens,
                elapsed_ms,
                now_iso,
                prep.session.session_id,
            ),
        )
        if llm_resp.aborted:
            result, sandboxes_to_destroy = _handle_aborted_llm_turn_in_tx(
                tx,
                prep=prep,
                llm_err=llm_err,
                trace_id=trace_id,
                clock=clock,
                company_sink=company_sink,
                scrubber=scrubber,
                blob_store=blob_store,
                company_id=company_id,
                config=config,
            )
        else:
            live = get_session(tx, prep.session.session_id)
            if live.status != "running" or live.lease_epoch != prep.lease_epoch:
                _, sandboxes_to_destroy = _apply_scope_budget_deferral_if_exhausted(
                    tx, prep=prep, trace_id=trace_id, clock=clock, company_sink=company_sink
                )
                result = SessionYield(
                    kind="paused",
                    session_id=prep.session.session_id,
                    reason="lease_lost_during_llm",
                )
            else:
                calls_payload = [
                    {
                        "tool_call_id": c.tool_call_id,
                        "name": c.name,
                        "arguments": dict(c.arguments),
                    }
                    for c in llm_resp.tool_calls
                ]
                if prep.incoming is not None:
                    record_input_delivery(
                        tx,
                        session=prep.session,
                        batch=prep.incoming,
                        clock=clock,
                        scrubber=scrubber,
                    )
                ev = append_session_event(
                    tx,
                    session_id=prep.session.session_id,
                    event_type="llm_output",
                    provenance="internal_workspace",
                    payload={
                        "text": llm_resp.text,
                        "adapter_kind": prep.request.adapter_kind,
                        "cost_basis": (
                            "cli_subscription"
                            if is_cli_adapter_kind(prep.request.adapter_kind)
                            else llm_resp.cost_basis
                        ),
                        "company_ref": prep.company_ref,
                        "tool_calls": calls_payload,
                    },
                    clock=clock,
                    expected_lease_epoch=prep.lease_epoch,
                    require_running=True,
                    provider_opaque_json=llm_resp.provider_opaque_json,
                    cost_micros=llm_resp.cost_micros,
                    turn_start_event_seq=prep.turn_start_event_seq,
                    scrubber=scrubber,
                )
                tx.execute(
                    "UPDATE sessions SET turn_count = turn_count + 1, updated_at = ? "
                    "WHERE session_id = ? AND lease_epoch = ?;",
                    (now_iso, prep.session.session_id, prep.lease_epoch),
                )
                if not llm_resp.tool_calls:
                    result, sandboxes_to_destroy = _apply_prose_only_guard_in_tx(
                        tx,
                        prep=prep,
                        consecutive_prose_only=consecutive_prose_only,
                        trace_id=trace_id,
                        clock=clock,
                        company_sink=company_sink,
                        scrubber=scrubber,
                        blob_store=blob_store,
                        company_id=company_id,
                        config=config,
                    )
                else:
                    live_comp_pol, live_agt_pol = _reload_live_policies_in_tx(tx, prep)
                    if _classify_post_settle_exhaustion(
                        tx,
                        agent_id=prep.session.agent_id,
                        window_date=prep.window_date,
                        company_policy=live_comp_pol,
                        agent_policy=live_agt_pol,
                        clock=clock,
                    ):
                        for tc in llm_resp.tool_calls:
                            append_session_event(
                                tx,
                                session_id=prep.session.session_id,
                                event_type="tool_result",
                                provenance="internal_workspace",
                                payload={
                                    "tool_call_id": tc.tool_call_id,
                                    "status": "deferred_due_to_budget_deferral",
                                },
                                clock=clock,
                                expected_lease_epoch=prep.lease_epoch,
                                require_running=True,
                                scrubber=scrubber,
                            )
                        defer_y, sandboxes_to_destroy = _apply_scope_budget_deferral_if_exhausted(
                            tx,
                            prep=prep,
                            trace_id=trace_id,
                            clock=clock,
                            company_sink=company_sink,
                        )
                        result = defer_y or SessionYield(
                            kind="budget_exhausted",
                            session_id=prep.session.session_id,
                            reason="post_append_budget_deferral",
                        )
                    else:
                        result = CommittedLlmTurn(
                            llm_event_seq=ev.event_seq,
                            tool_calls=llm_resp.tool_calls,
                            next_prose_count=0,
                        )

    await _destroy_sandboxes(sandbox, sandboxes_to_destroy)
    return result
