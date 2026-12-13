"""L3 post-approval TOCTOU revalidation, blind-child fulfillment, and settlement."""

from __future__ import annotations

import urllib.parse
from typing import TYPE_CHECKING, Final, Protocol

from sourdough.foundation.clock import Clock, format_utc, utc_date_str, utc_month_start_str
from sourdough.foundation.errors import AuthorizationError, SourdoughError
from sourdough.foundation.types import (
    ActionRisk,
    AgentPolicy,
    CompanyPolicy,
    IsolationScope,
    JsonObject,
)
from sourdough.platform.sovereignty import get_company
from sourdough.runtime.runner_helpers import CompanyLifecycleSink, SessionYield
from sourdough.runtime.sessions import (
    SessionRecord,
    append_session_event,
    get_session,
    spawn_child_session_in_tx,
    validate_and_resolve_child_spawn,
    warm_resume_child_session,
)
from sourdough.security.audit import append_audit_event
from sourdough.security.budget import get_budget_window, settle_financial_spend
from sourdough.security.gateway import (
    ConnectorRecord,
    ExternalActionRecord,
    classify_external_driver_outcome,
    get_connector,
    get_external_action,
    has_unknown_financial_on_connector,
    is_browser_mcp_connector,
    resolve_browser_navigation_policy_target,
    resolve_connector_action_name,
    resolve_connector_action_risk,
    resolve_connector_destination_url,
    settle_executing_external_action,
    sum_inflight_autonomous_financial,
    validate_outbound_url_syntax,
)
from sourdough.security.policy import (
    ActionIntent,
    ActorContext,
    BudgetSnapshot,
    effective_allowed_hosts,
    evaluate_policy,
)
from sourdough.security.proposals import ProposalRecord, create_proposal

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.ports import LlmToolCall
    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.platform.db.runtime import CompanyDatabase, SqlWriteHandle


class SandboxDestroyer(Protocol):
    """Minimal post-commit sandbox teardown port satisfied by `SandboxProvider`."""

    async def destroy(self, sandbox_id: str) -> None:
        """Idempotently destroy one sandbox handle."""


_RISK_RANK: dict[ActionRisk, int] = {
    "read": 0,
    "internal_write": 1,
    "external_write": 2,
    "financial": 3,
}


def _check_connector_secrets_active_in_tx(
    tx: SqlWriteHandle,
    *,
    connector: ConnectorRecord,
) -> tuple[str, str] | None:
    """Verify explicit or connector-bound secrets remain active and unrevoked."""
    explicit_secret_id = connector.config.get("secret_id")
    if isinstance(explicit_secret_id, str) and explicit_secret_id.strip():
        row = tx.fetchone(
            "SELECT status, revoked_at, store_ref FROM secrets WHERE secret_id = ?;",
            (explicit_secret_id.strip(),),
        )
        if (
            row is None
            or str(row["status"]) != "active"
            or row["revoked_at"] is not None
            or row["store_ref"] is None
        ):
            return (
                "connector_secret_inactive",
                f"Configured secret for connector '{connector.slug}' is inactive or revoked.",
            )

    has_bound = tx.fetchone(
        "SELECT 1 AS found FROM secrets WHERE connector_id = ? LIMIT 1;",
        (connector.connector_id,),
    )
    if has_bound is not None:
        has_active = tx.fetchone(
            "SELECT 1 AS found FROM secrets "
            "WHERE connector_id = ? AND status = 'active' "
            "AND revoked_at IS NULL AND store_ref IS NOT NULL LIMIT 1;",
            (connector.connector_id,),
        )
        if has_active is None:
            return (
                "connector_secret_inactive",
                f"All secrets bound to connector '{connector.slug}' are inactive or revoked.",
            )
    return None


def _resolve_revalidation_target(
    *,
    ses: SessionRecord,
    call: LlmToolCall,
    conn: ConnectorRecord | None,
    action_name: str,
    eff_hosts: frozenset[str],
    config: RuntimeConfig,
) -> tuple[str | None, bool]:
    """Derive live `(target_host, is_open_web)` for TOCTOU policy revalidation."""
    if is_browser_mcp_connector(conn):
        return resolve_browser_navigation_policy_target(
            isolation_scope=ses.isolation_scope,
            action_name=action_name,
            arguments=call.arguments,
            effective_hosts=eff_hosts,
            config=config,
        )
    if conn is not None:
        raw_dest = resolve_connector_destination_url(conn.kind, conn.config)
        ep_host = urllib.parse.urlsplit(raw_dest).hostname if raw_dest else None
        norm_host = ep_host.lower() if ep_host else None
        if norm_host is not None and norm_host not in eff_hosts:
            raise AuthorizationError(
                "host_not_allowlisted",
                f"Connector destination host '{norm_host}' is not in live allowed_hosts.",
            )
        return norm_host, False
    if call.name == "web_fetch":
        raw_url = call.arguments.get("url")
        if isinstance(raw_url, str) and raw_url.strip():
            _, host, _, _ = validate_outbound_url_syntax(raw_url.strip(), config=config)
            return host, (host not in eff_hosts)
    return None, (call.name == "web_search")


def _build_revalidation_intent(
    *,
    ses: SessionRecord,
    ea: ExternalActionRecord,
    call: LlmToolCall,
    conn: ConnectorRecord | None,
    conn_slug: str,
    company_policy: CompanyPolicy,
    agent_policy: AgentPolicy,
    config: RuntimeConfig,
) -> ActionIntent:
    """Build live `ActionIntent` preserving the stricter of stored and live connector risks."""
    action_name = resolve_connector_action_name(call.name, call.arguments)
    effective_risk = ea.action_risk
    unclassified = False
    if conn is not None:
        live_risk, unclassified = resolve_connector_action_risk(
            tool_name=call.name,
            default_risk=ea.action_risk,
            connector=conn,
            action_name=action_name,
            arguments=call.arguments,
        )
        if _RISK_RANK[live_risk] > _RISK_RANK[effective_risk]:
            effective_risk = live_risk

    eff_hosts = effective_allowed_hosts(company_policy, agent_policy)
    target_host, is_open_web = _resolve_revalidation_target(
        ses=ses,
        call=call,
        conn=conn,
        action_name=action_name,
        eff_hosts=eff_hosts,
        config=config,
    )
    return ActionIntent(
        action_risk=effective_risk,
        tool_name=action_name,
        connector_id=ea.connector_id,
        connector_slug=conn_slug or None,
        target_host=target_host,
        amount_micros=ea.amount_micros,
        is_open_web=is_open_web,
        is_unclassified_connector_tool=unclassified,
    )


def revalidate_approved_blind_child_in_tx(
    tx: SqlWriteHandle,
    *,
    ses: SessionRecord,
    call: LlmToolCall,
    config: RuntimeConfig,
) -> tuple[str, str] | None:
    """Re-verify blind-child `session_spawn_child` / `session_message` invariants pre-execution."""
    try:
        if call.name == "session_spawn_child":
            raw_scope = call.arguments.get("isolation_scope")
            scope_arg = str(raw_scope).strip() if isinstance(raw_scope, str) else None
            validate_and_resolve_child_spawn(
                tx,
                parent_session_id=ses.session_id,
                expected_parent_lease_epoch=ses.lease_epoch,
                requested_scope_raw=scope_arg,
                max_child_depth=config.max_child_depth,
                max_children_per_session=config.max_children_per_session,
            )
        else:
            child_sid = str(call.arguments.get("child_session_id", "")).strip()
            target = get_session(tx, child_sid)
            if target.parent_session_id != ses.session_id:
                return (
                    "not_direct_child_session",
                    f"Session '{child_sid}' is not a direct child of '{ses.session_id}'.",
                )
            if target.status in {"failed", "cancelled"}:
                return (
                    "child_session_terminal",
                    f"Cannot message child session in terminal status '{target.status}'.",
                )
    except SourdoughError as exc:
        return exc.code, exc.message
    return None


def _evaluate_live_policy_for_held_action(
    tx: SqlWriteHandle,
    *,
    ses: SessionRecord,
    ea: ExternalActionRecord,
    prop: ProposalRecord,
    agent_slug: str,
    company_policy: CompanyPolicy,
    agent_policy: AgentPolicy,
    intent: ActionIntent,
    clock: Clock,
) -> tuple[str, str] | None:
    """Evaluate live company/agent policy and autonomous financial snapshots against `intent`."""
    now = clock.now_utc()
    day_str = utc_date_str(now)
    month_str = utc_month_start_str(now)
    auto_day = get_budget_window(
        tx,
        period_kind="daily",
        window_date=day_str,
        scope_kind="autonomous_financial",
        scope_ref="",
    )
    auto_month = get_budget_window(
        tx,
        period_kind="monthly",
        window_date=month_str,
        scope_kind="autonomous_financial",
        scope_ref="",
    )
    agt_day = get_budget_window(
        tx,
        period_kind="daily",
        window_date=day_str,
        scope_kind="autonomous_financial",
        scope_ref=ses.agent_id,
    )
    verdict = evaluate_policy(
        company_policy,
        agent_policy,
        ActorContext(
            agent_id=ses.agent_id,
            agent_slug=agent_slug,
            isolation_scope=ses.isolation_scope,
            task_id=ses.task_id,
        ),
        intent,
        BudgetSnapshot(
            company_daily_financial_spent_micros=auto_day.spent_micros,
            company_daily_financial_inflight_micros=sum_inflight_autonomous_financial(
                tx, window_date=day_str, period_kind="daily"
            ),
            company_monthly_financial_spent_micros=auto_month.spent_micros,
            company_monthly_financial_inflight_micros=sum_inflight_autonomous_financial(
                tx, window_date=month_str, period_kind="monthly"
            ),
            agent_daily_financial_spent_micros=agt_day.spent_micros,
            agent_daily_financial_inflight_micros=sum_inflight_autonomous_financial(
                tx, window_date=day_str, period_kind="daily", agent_id=ses.agent_id
            ),
            has_unknown_financial_on_connector=has_unknown_financial_on_connector(
                tx, connector_id=ea.connector_id
            ),
        ),
    )
    if verdict.decision == "deny":
        return (
            verdict.reason_code,
            verdict.remediation or f"Denied under live policy ({verdict.reason_code}).",
        )
    if (
        verdict.decision == "require_proposal"
        and verdict.required_role == "owner"
        and prop.required_role != "owner"
    ):
        return (
            "approval_role_insufficient",
            "Live policy now requires owner approval for this external action.",
        )
    return None


def _check_company_and_proposal_preconditions(
    tx: SqlWriteHandle,
    *,
    ea: ExternalActionRecord,
    prop: ProposalRecord | None,
) -> tuple[tuple[str, str] | None, CompanyPolicy | None]:
    """Verify active unpaused company and matching approved proposal hash."""
    company = get_company(tx)
    if company.status != "active":
        return ("company_not_active", f"Company status is '{company.status}'."), None
    if company.paused:
        return ("company_paused", "Company is paused; held external action cannot execute."), None
    if prop is None or prop.status != "approved":
        return ("proposal_not_approved", "Held external action lacks an approved proposal."), None
    if prop.payload_sha256 != ea.request_sha256:
        return (
            "proposal_payload_hash_mismatch",
            "Approved proposal payload_sha256 does not match external_actions.request_sha256.",
        ), None
    return None, company.policy


def _resolve_active_connector_in_tx(
    tx: SqlWriteHandle,
    *,
    connector_id: str | None,
) -> tuple[ConnectorRecord | None, str, tuple[str, str] | None]:
    """Load active connector and verify its secrets remain unrevoked."""
    if connector_id is None:
        return None, "", None
    conn = get_connector(tx, connector_id)
    if conn.status != "active":
        return (
            conn,
            conn.slug,
            (
                "connector_disabled",
                f"Connector '{conn.slug}' is '{conn.status}' under live policy.",
            ),
        )
    secret_denial = _check_connector_secrets_active_in_tx(tx, connector=conn)
    return conn, conn.slug, secret_denial


_CHILD_TOOL_ISOLATION_SCOPES: Final[frozenset[IsolationScope]] = frozenset(
    {"standard", "read_only", "workspace_blind"}
)


def revalidate_approved_held_action_in_tx(
    tx: SqlWriteHandle,
    *,
    ses: SessionRecord,
    ea: ExternalActionRecord,
    prop: ProposalRecord | None,
    call: LlmToolCall,
    agent_slug: str,
    clock: Clock,
    config: RuntimeConfig,
) -> tuple[tuple[str, str] | None, str]:
    """Re-verify pause, proposal hash, active connector/secret, amount, and live policy."""
    pre_denial, company_policy = _check_company_and_proposal_preconditions(tx, ea=ea, prop=prop)
    if pre_denial is not None or company_policy is None or prop is None:
        return pre_denial, ""

    agt_row = tx.fetchone(
        "SELECT status, policy_json FROM agents WHERE agent_id = ?;",
        (ses.agent_id,),
    )
    if agt_row is None or str(agt_row["status"]) != "active":
        return ("agent_inactive", "Acting agent is no longer active."), ""

    agent_policy = AgentPolicy.model_validate_json(str(agt_row["policy_json"]))
    if call.name in {"session_spawn_child", "session_message"}:
        child_denial = revalidate_approved_blind_child_in_tx(tx, ses=ses, call=call, config=config)
        if child_denial is not None:
            return child_denial, ""
        child_intent = ActionIntent(
            action_risk=ea.action_risk,
            tool_name=call.name,
            allowed_isolation_scopes=_CHILD_TOOL_ISOLATION_SCOPES,
        )
        return (
            _evaluate_live_policy_for_held_action(
                tx,
                ses=ses,
                ea=ea,
                prop=prop,
                agent_slug=agent_slug,
                company_policy=company_policy,
                agent_policy=agent_policy,
                intent=child_intent,
                clock=clock,
            ),
            "",
        )

    conn, conn_slug, conn_denial = _resolve_active_connector_in_tx(tx, connector_id=ea.connector_id)
    if conn_denial is not None:
        return conn_denial, conn_slug

    try:
        intent = _build_revalidation_intent(
            ses=ses,
            ea=ea,
            call=call,
            conn=conn,
            conn_slug=conn_slug,
            company_policy=company_policy,
            agent_policy=agent_policy,
            config=config,
        )
    except SourdoughError as exc:
        return (exc.code, exc.message), conn_slug

    if intent.action_risk == "financial" or ea.action_risk == "financial":
        if ea.action_risk != "financial":
            return (
                "action_risk_reclassified",
                "Held action was reclassified to financial since approval; re-proposal required.",
            ), conn_slug
        if ea.amount_micros is None or ea.amount_micros < 0:
            return (
                "missing_financial_amount",
                "Financial actions without non-negative amount_micros cannot promote to executing.",
            ), conn_slug

    policy_denial = _evaluate_live_policy_for_held_action(
        tx,
        ses=ses,
        ea=ea,
        prop=prop,
        agent_slug=agent_slug,
        company_policy=company_policy,
        agent_policy=agent_policy,
        intent=intent,
        clock=clock,
    )
    return policy_denial, conn_slug


def fail_held_external_action_in_tx(
    tx: SqlWriteHandle,
    *,
    ses: SessionRecord,
    ea: ExternalActionRecord,
    call: LlmToolCall,
    lease_epoch: int,
    action_status: str,
    result_status: str,
    reason_code: str,
    detail: str,
    trace_id: str,
    clock: Clock,
    scrubber: SecretScrubber | None = None,
) -> bool:
    """Transition `held` action to failed/cancelled; emit audit & `tool_result` iff CAS won."""
    now_iso = format_utc(clock.now_utc())
    updated = tx.execute(
        "UPDATE external_actions SET status = ?, updated_at = ? "
        "WHERE external_action_id = ? AND status = 'held';",
        (action_status, now_iso, ea.external_action_id),
    )
    if updated != 1:
        return False
    append_audit_event(
        tx,
        actor_type="agent",
        actor_id=ses.agent_id,
        event_name="external_action.revalidation_blocked",
        action_risk=ea.action_risk,
        target_ref=ea.external_action_id,
        outcome="denied" if action_status == "failed" else "failed",
        trace_id=trace_id,
        clock=clock,
        details={"code": reason_code, "action_status": action_status, "detail": detail},
        scrubber=scrubber,
    )
    append_session_event(
        tx,
        session_id=ses.session_id,
        event_type="tool_result",
        provenance="internal_workspace",
        payload={
            "tool_call_id": call.tool_call_id,
            "status": result_status,
            "code": reason_code,
            "message": detail,
            "external_action_id": ea.external_action_id,
        },
        clock=clock,
        expected_lease_epoch=lease_epoch,
        require_running=True,
        scrubber=scrubber,
    )
    return True


def _execute_approved_spawn_in_tx(
    tx: SqlWriteHandle,
    *,
    ses: SessionRecord,
    call: LlmToolCall,
    config: RuntimeConfig,
    clock: Clock,
    scrubber: SecretScrubber | None = None,
) -> dict[str, object]:
    """Create the approved child session inside `tx`."""
    raw_scope = call.arguments.get("isolation_scope")
    scope_arg = str(raw_scope).strip() if isinstance(raw_scope, str) else None
    prompt = str(call.arguments.get("prompt", ""))
    fresh = bool(call.arguments.get("fresh_context", False))
    raw_model = call.arguments.get("model_override")
    model_override = str(raw_model).strip() if isinstance(raw_model, str) else None
    limits_obj: dict[str, object] = {}
    max_turns_arg = call.arguments.get("max_turns")
    if isinstance(max_turns_arg, int) and not isinstance(max_turns_arg, bool):
        limits_obj["max_turns"] = max_turns_arg
    max_cost_arg = call.arguments.get("max_cost_micros")
    if isinstance(max_cost_arg, int) and not isinstance(max_cost_arg, bool):
        limits_obj["max_cost_micros"] = max_cost_arg
    if call.arguments.get("output_schema") is not None:
        limits_obj["output_schema"] = call.arguments["output_schema"]
    child = spawn_child_session_in_tx(
        tx,
        parent_session_id=ses.session_id,
        expected_parent_lease_epoch=ses.lease_epoch,
        requested_scope_raw=scope_arg,
        prompt=prompt,
        fresh_context=fresh,
        model_override=model_override,
        limits=limits_obj or None,
        max_child_depth=config.max_child_depth,
        max_children_per_session=config.max_children_per_session,
        clock=clock,
        scrubber=scrubber,
    )
    return {"child_session_id": child.session_id, "isolation_scope": child.isolation_scope}


def fulfill_approved_blind_child_action(
    db: CompanyDatabase,
    *,
    ses: SessionRecord,
    ea: ExternalActionRecord,
    call: LlmToolCall,
    lease_epoch: int,
    config: RuntimeConfig,
    clock: Clock,
    scrubber: SecretScrubber | None = None,
) -> SessionYield | None:
    """Fulfill an approved blind-child `session_spawn_child` or `session_message` action."""
    with db.write_tx() as tx:
        live_ses = get_session(tx, ses.session_id)
        if live_ses.status != "running" or live_ses.lease_epoch != lease_epoch:
            return SessionYield(
                kind="paused",
                session_id=ses.session_id,
                reason="lease_lost_before_blind_child_fulfillment",
            )
        live_ea = get_external_action(tx, ea.external_action_id)
        if live_ea.status != "executing" or live_ea.lease_epoch != lease_epoch:
            return None

        res_payload: dict[str, object]
        try:
            if call.name == "session_spawn_child":
                res_payload = _execute_approved_spawn_in_tx(
                    tx,
                    ses=live_ses,
                    call=call,
                    config=config,
                    clock=clock,
                    scrubber=scrubber,
                )
            else:
                child_sid = str(call.arguments.get("child_session_id", "")).strip()
                message = str(call.arguments.get("message", ""))
                child = warm_resume_child_session(
                    tx,
                    parent_session_id=live_ses.session_id,
                    expected_parent_lease_epoch=live_ses.lease_epoch,
                    child_session_id=child_sid,
                    message=message,
                    clock=clock,
                    scrubber=scrubber,
                )
                res_payload = {"child_session_id": child.session_id, "status": child.status}
        except SourdoughError as exc:
            settled_fail = settle_executing_external_action(
                tx,
                external_action_id=ea.external_action_id,
                dispatched_lease_epoch=lease_epoch,
                new_status="failed",
                clock=clock,
            )
            if settled_fail is not None:
                append_session_event(
                    tx,
                    session_id=ses.session_id,
                    event_type="tool_result",
                    provenance="internal_workspace",
                    payload={
                        "tool_call_id": call.tool_call_id,
                        "status": "failed",
                        "error_code": exc.code,
                        "error": exc.message,
                        "external_action_id": ea.external_action_id,
                    },
                    clock=clock,
                    expected_lease_epoch=lease_epoch,
                    require_running=True,
                    scrubber=scrubber,
                )
            return None

        settled_ok = settle_executing_external_action(
            tx,
            external_action_id=ea.external_action_id,
            dispatched_lease_epoch=lease_epoch,
            new_status="confirmed",
            clock=clock,
        )
        if settled_ok is not None:
            append_session_event(
                tx,
                session_id=ses.session_id,
                event_type="tool_result",
                provenance="internal_workspace",
                payload={
                    "tool_call_id": call.tool_call_id,
                    "status": "ok",
                    "external_action_id": ea.external_action_id,
                    **res_payload,
                },
                clock=clock,
                expected_lease_epoch=lease_epoch,
                require_running=True,
                scrubber=scrubber,
            )
    return None


async def settle_converged_external_outcome(
    db: CompanyDatabase,
    *,
    ses: SessionRecord,
    ea: ExternalActionRecord,
    call: LlmToolCall,
    lease_epoch: int,
    res: JsonObject,
    trace_id: str,
    clock: Clock,
    company_sink: CompanyLifecycleSink,
    trailing_calls: Sequence[LlmToolCall] = (),
    sandbox: SandboxDestroyer | None = None,
    scrubber: SecretScrubber | None = None,
) -> SessionYield | None:
    """Settle an external outcome lease-independently, appending `tool_result` if leased."""
    outcome = classify_external_driver_outcome(res)
    if outcome == "unknown":
        return await park_unknown_external_action(
            db,
            ses=ses,
            ea=ea,
            dispatched_lease_epoch=lease_epoch,
            reason="approved_external_action_outcome_unknown",
            trace_id=trace_id,
            clock=clock,
            company_sink=company_sink,
            trailing_calls=trailing_calls,
            sandbox=sandbox,
            scrubber=scrubber,
        )

    lease_lost = False
    with db.write_tx() as tx:
        settled = settle_executing_external_action(
            tx,
            external_action_id=ea.external_action_id,
            dispatched_lease_epoch=lease_epoch,
            new_status=outcome,
            clock=clock,
            upstream_ref=(
                str(res.get("upstream_ref"))
                if outcome == "confirmed" and res.get("upstream_ref")
                else None
            ),
        )
        if settled is not None:
            if (
                outcome == "confirmed"
                and ea.action_risk == "financial"
                and ea.amount_micros is not None
                and ea.amount_micros > 0
            ):
                settle_financial_spend(
                    tx,
                    external_action_id=ea.external_action_id,
                    agent_id=ses.agent_id,
                    amount_micros=ea.amount_micros,
                    window_date=settled.window_date,
                    is_owner_approved=(ea.proposal_id is not None),
                    trace_id=trace_id,
                    clock=clock,
                )
            append_audit_event(
                tx,
                actor_type="agent",
                actor_id=ses.agent_id,
                event_name=f"external_action.{outcome}",
                action_risk=ea.action_risk,
                target_ref=ea.external_action_id,
                outcome="succeeded" if outcome == "confirmed" else "failed",
                cost_micros=(
                    ea.amount_micros
                    if outcome == "confirmed"
                    and ea.action_risk == "financial"
                    and ea.amount_micros is not None
                    and ea.amount_micros > 0
                    else 0
                ),
                trace_id=trace_id,
                clock=clock,
                details={"upstream_ref": settled.upstream_ref, "tool_call_id": call.tool_call_id},
                scrubber=scrubber,
            )
            live_ses = get_session(tx, ses.session_id)
            if live_ses.status == "running" and live_ses.lease_epoch == lease_epoch:
                append_session_event(
                    tx,
                    session_id=ses.session_id,
                    event_type="tool_result",
                    provenance="untrusted_external",
                    payload={
                        "tool_call_id": call.tool_call_id,
                        "status": outcome,
                        "external_action_id": ea.external_action_id,
                        "result": dict(res),
                    },
                    clock=clock,
                    expected_lease_epoch=lease_epoch,
                    require_running=True,
                    scrubber=scrubber,
                )
            else:
                lease_lost = True
        else:
            live_ses = get_session(tx, ses.session_id)
            if live_ses.status != "running" or live_ses.lease_epoch != lease_epoch:
                lease_lost = True

    if lease_lost:
        return SessionYield(
            kind="paused",
            session_id=ses.session_id,
            reason="lease_lost_after_external_settlement",
        )
    return None


async def park_unknown_external_action(
    db: CompanyDatabase,
    *,
    ses: SessionRecord,
    ea: ExternalActionRecord,
    reason: str,
    trace_id: str,
    clock: Clock,
    company_sink: CompanyLifecycleSink,
    dispatched_lease_epoch: int | None = None,
    expected_running_epoch: int | None = None,
    trailing_calls: Sequence[LlmToolCall] = (),
    sandbox: SandboxDestroyer | None = None,
    scrubber: SecretScrubber | None = None,
) -> SessionYield:
    """Settle `external_actions -> unknown` lease-independently; park strictly if unknown+leased."""
    now_iso = format_utc(clock.now_utc())
    lease_check_epoch = (
        expected_running_epoch if expected_running_epoch is not None else dispatched_lease_epoch
    )
    rec_prop_id: str | None = None
    parked = False
    sandbox_to_destroy: str | None = None

    with db.write_tx() as tx:
        live = get_external_action(tx, ea.external_action_id)
        settled_unknown = False
        if live.status == "executing":
            if dispatched_lease_epoch is not None:
                settled = settle_executing_external_action(
                    tx,
                    external_action_id=live.external_action_id,
                    dispatched_lease_epoch=dispatched_lease_epoch,
                    new_status="unknown",
                    clock=clock,
                )
                settled_unknown = settled is not None
            elif lease_check_epoch is not None and live.lease_epoch < lease_check_epoch:
                settled = settle_executing_external_action(
                    tx,
                    external_action_id=live.external_action_id,
                    dispatched_lease_epoch=live.lease_epoch,
                    new_status="unknown",
                    clock=clock,
                )
                settled_unknown = settled is not None

        if settled_unknown:
            append_audit_event(
                tx,
                actor_type="system",
                actor_id="session_runner",
                event_name="external_action.unknown",
                action_risk=live.action_risk,
                target_ref=live.external_action_id,
                outcome="failed",
                trace_id=trace_id,
                clock=clock,
                details={"reason": reason},
                scrubber=scrubber,
            )

        is_authoritative_unknown = settled_unknown or (live.status == "unknown")
        live_ses = get_session(tx, ses.session_id)
        holds_lease = (
            lease_check_epoch is not None
            and live_ses.status == "running"
            and live_ses.lease_epoch == lease_check_epoch
        )
        rec_prop_id = live.reconcile_proposal_id
        if is_authoritative_unknown and holds_lease:
            if rec_prop_id is None:
                prop = create_proposal(
                    tx,
                    task_id=ses.task_id,
                    session_id=ses.session_id,
                    stop_kind="unresolvable_deadlock",
                    action_kind="deadlock_reconcile",
                    required_role="owner" if live.action_risk == "financial" else "operator",
                    summary=(
                        f"Reconcile unknown {live.action_risk} external action "
                        f"'{live.external_action_id}'."
                    ),
                    proposed_action={
                        "external_action_id": live.external_action_id,
                        "action_risk": live.action_risk,
                        "reason": reason,
                    },
                    clock=clock,
                    scrubber=scrubber,
                )
                rec_prop_id = prop.proposal_id
                tx.execute(
                    "UPDATE external_actions SET reconcile_proposal_id = ?, updated_at = ? "
                    "WHERE external_action_id = ?;",
                    (rec_prop_id, now_iso, live.external_action_id),
                )
            for trailing in trailing_calls:
                append_session_event(
                    tx,
                    session_id=ses.session_id,
                    event_type="tool_result",
                    provenance="internal_workspace",
                    payload={
                        "tool_call_id": trailing.tool_call_id,
                        "status": "deferred_due_to_proposal_yield",
                        "reason": "prior_call_parked_for_reconciliation",
                    },
                    clock=clock,
                    expected_lease_epoch=live_ses.lease_epoch,
                    require_running=True,
                    scrubber=scrubber,
                )
            sandbox_to_destroy = live_ses.sandbox_id
            tx.execute(
                "UPDATE sessions SET status = 'waiting_proposal', sandbox_id = NULL, "
                "sandbox_created_at = NULL, lease_holder = NULL, lease_expires_at = NULL, "
                "updated_at = ? WHERE session_id = ? AND lease_epoch = ?;",
                (now_iso, ses.session_id, live_ses.lease_epoch),
            )
            company_sink.mark_task_waiting_human(tx, task_id=ses.task_id, clock=clock)
            parked = True

    if sandbox is not None and sandbox_to_destroy is not None:
        await sandbox.destroy(sandbox_to_destroy)

    if not parked:
        return SessionYield(
            kind="paused",
            session_id=ses.session_id,
            proposal_id=rec_prop_id,
            reason=f"{reason}_without_active_lease",
        )
    return SessionYield(
        kind="waiting_proposal",
        session_id=ses.session_id,
        proposal_id=rec_prop_id,
        reason=reason,
    )
