"""L4 Zero-Trust external gateway tool (`web_search`, `web_fetch`, `connector_call`)."""

from __future__ import annotations

import asyncio
import contextlib
import urllib.parse
from collections.abc import Mapping
from typing import TYPE_CHECKING

import httpx

from sourdough.company.agents import get_agent
from sourdough.company.tools.base import (
    BaseCompanyTool,
    assert_live_session_lease,
    opt_str_arg,
)
from sourdough.foundation.clock import Clock, format_utc, utc_date_str, utc_month_start_str
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ServiceUnavailableError,
    SourdoughError,
    ValidationError,
)
from sourdough.foundation.ports import ToolContext, ToolOutcome
from sourdough.platform.sovereignty import get_company
from sourdough.runtime.sessions import session_has_untrusted_external
from sourdough.security.budget import get_budget_window, settle_financial_spend
from sourdough.security.gateway import (
    ConnectorRecord,
    ExternalActionRecord,
    classify_external_driver_outcome,
    derive_external_idempotency_key,
    derive_financial_amount_micros,
    get_connector_by_slug,
    has_unknown_financial_on_connector,
    is_browser_mcp_connector,
    list_connectors,
    register_external_action,
    resolve_browser_navigation_policy_target,
    resolve_connector_action_name,
    resolve_connector_action_risk,
    resolve_connector_destination_url,
    settle_executing_external_action,
    sum_inflight_autonomous_financial,
    validate_and_resolve_outbound_url,
)
from sourdough.security.policy import (
    ActionIntent,
    ActorContext,
    BudgetSnapshot,
    PolicyVerdict,
    effective_allowed_hosts,
    evaluate_policy,
)
from sourdough.security.proposals import create_proposal

if TYPE_CHECKING:
    from sourdough.foundation.types import (
        ActionRisk,
        AgentPolicy,
        JsonObject,
        JsonValue,
        MemberRole,
        StopKind,
    )
    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle


def _is_value_statically_constrained(
    key: str,
    val: object,
    op_spec: Mapping[str, object] | None,
) -> bool:
    if val is None or val == "" or val == {} or val == []:
        return True
    if op_spec is None:
        return False
    static_args = op_spec.get("static_args")
    if isinstance(static_args, Mapping) and key in static_args:
        return bool(static_args[key] == val)
    arg_enums = op_spec.get("arg_enums")
    if isinstance(arg_enums, Mapping) and isinstance(arg_enums.get(key), list):
        return val in arg_enums[key]
    return False


def _lookup_connector_op_spec(
    connector: ConnectorRecord | None,
    action_name: str,
) -> Mapping[str, object] | None:
    if connector is None:
        return None
    raw_ops = connector.config.get("operations")
    if not isinstance(raw_ops, Mapping):
        return None
    cand = raw_ops.get(action_name)
    return cand if isinstance(cand, Mapping) else None


def _has_dynamic_freeform_args(
    *,
    tool_name: str,
    connector: ConnectorRecord | None,
    action_name: str,
    arguments: JsonObject,
    target_url: str | None,
) -> bool:
    """Detect whether an outbound read carries model-controlled path/query/body/MCP payloads."""
    if tool_name in {"web_search", "web_fetch"}:
        return bool(arguments.get("query") or target_url)
    if target_url:
        return True
    op_spec = _lookup_connector_op_spec(connector, action_name)
    raw_path = arguments.get("path")
    if isinstance(raw_path, str) and raw_path.strip():
        fixed_path = op_spec.get("fixed_path") if op_spec is not None else None
        if not isinstance(fixed_path, str) or raw_path.strip() != fixed_path.strip():
            return True
    return any(
        not _is_value_statically_constrained(key, val, op_spec)
        for key, val in arguments.items()
        if key not in {"connector_slug", "action_name", "path"}
    )


def _resolve_agent_connector_rate_limit(
    agent_policy: AgentPolicy,
    *,
    conn_id: str | None,
    conn_slug: str | None,
) -> int | None:
    """Resolve monotonic minimum per-minute quota configured on `agent_policy` for a connector."""
    limits = [
        agent_policy.connector_rate_limits[key].max_calls_per_minute
        for key in (conn_id, conn_slug)
        if key is not None and key in agent_policy.connector_rate_limits
    ]
    return min(limits) if limits else None


def _build_budget_snapshot(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    agent_id: str,
    unknown_fin: bool,
    clock: Clock,
) -> BudgetSnapshot:
    now = clock.now_utc()
    day_str = utc_date_str(now)
    month_str = utc_month_start_str(now)
    c_day = get_budget_window(
        handle,
        period_kind="daily",
        window_date=day_str,
        scope_kind="autonomous_financial",
        scope_ref="",
    )
    c_mon = get_budget_window(
        handle,
        period_kind="monthly",
        window_date=month_str,
        scope_kind="autonomous_financial",
        scope_ref="",
    )
    a_day = get_budget_window(
        handle,
        period_kind="daily",
        window_date=day_str,
        scope_kind="autonomous_financial",
        scope_ref=agent_id,
    )
    return BudgetSnapshot(
        company_daily_financial_spent_micros=c_day.spent_micros,
        company_daily_financial_inflight_micros=sum_inflight_autonomous_financial(
            handle, window_date=day_str, period_kind="daily"
        ),
        company_monthly_financial_spent_micros=c_mon.spent_micros,
        company_monthly_financial_inflight_micros=sum_inflight_autonomous_financial(
            handle, window_date=month_str, period_kind="monthly"
        ),
        agent_daily_financial_spent_micros=a_day.spent_micros,
        agent_daily_financial_inflight_micros=sum_inflight_autonomous_financial(
            handle, window_date=day_str, period_kind="daily", agent_id=agent_id
        ),
        has_unknown_financial_on_connector=unknown_fin,
    )


def _external_request_payload(
    *,
    ctx: ToolContext,
    tool_name: str,
    connector_id: str | None,
    conn_slug: str | None,
    risk: ActionRisk,
    amount_micros: int | None,
    arguments: JsonObject,
) -> dict[str, object]:
    return {
        "tool_call_id": ctx.tool_call_id,
        "llm_output_event_seq": ctx.llm_output_event_seq,
        "tool_name": tool_name,
        "connector_id": connector_id,
        "connector_slug": conn_slug,
        "action_risk": risk,
        "amount_micros": amount_micros,
        "arguments": dict(arguments),
    }


def _park_session_waiting_proposal_in_tx(
    tx: SqlWriteHandle,
    *,
    ctx: ToolContext,
    now_iso: str,
    require_running_lease: bool,
) -> tuple[bool, str | None]:
    row = tx.fetchone("SELECT sandbox_id FROM sessions WHERE session_id = ?;", (ctx.session_id,))
    cleared_sbx = str(row["sandbox_id"]) if (row is not None and row["sandbox_id"]) else None
    updated = tx.execute(
        "UPDATE sessions SET status = 'waiting_proposal', lease_holder = NULL, "
        "lease_expires_at = NULL, sandbox_id = NULL, sandbox_created_at = NULL, "
        "updated_at = ? "
        "WHERE session_id = ? AND status = 'running' AND lease_epoch = ?;",
        (now_iso, ctx.session_id, ctx.lease_epoch),
    )
    if updated != 1:
        if require_running_lease:
            raise ConflictError(
                "session_lease_lost",
                f"Session '{ctx.session_id}' lost lease while parking for proposal.",
            )
        return False, None
    tx.execute(
        "UPDATE tasks SET status = 'waiting_human', version = version + 1, updated_at = ? "
        "WHERE task_id = ? AND status NOT IN ('done', 'failed', 'cancelled');",
        (now_iso, ctx.task_id),
    )
    return True, cleared_sbx


class ExternalGatewayTool(BaseCompanyTool):
    """Unified zero-trust Gateway tool for web search, fetch, connectors, and tool search."""

    async def _teardown_sandbox(self, session_id: str, sandbox_id: str | None) -> None:
        if sandbox_id is None:
            return
        if self.deps.active_sandboxes is not None:
            self.deps.active_sandboxes.pop(session_id, None)
        with contextlib.suppress(SourdoughError, OSError, RuntimeError):
            await self.deps.sandbox.destroy(sandbox_id)

    def _validate_tool_inputs(self, ctx: ToolContext, arguments: JsonObject) -> None:
        if ctx.isolation_scope not in self._scopes:
            raise AuthorizationError(
                "tool_scope_denied",
                f"Tool '{self._name}' is not permitted in scope '{ctx.isolation_scope}'.",
            )
        if self._name == "connector_call" and opt_str_arg(arguments, "connector_slug") is None:
            raise ValidationError(
                "missing_connector_slug", "connector_call requires a non-empty connector_slug."
            )
        if self._name == "web_fetch" and opt_str_arg(arguments, "url") is None:
            raise ValidationError("missing_url", "web_fetch requires a non-empty HTTPS url.")
        if self._name == "web_search" and opt_str_arg(arguments, "query") is None:
            raise ValidationError("missing_query", "web_search requires a non-empty query.")

    def _execute_tool_search(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        query = opt_str_arg(arguments, "query")
        query_low = query.lower() if query is not None else None
        with self.deps.db.read_conn() as ro:
            assert_live_session_lease(ro, ctx, clock=self.deps.clock)
            page = list_connectors(ro)
        conns = page.items
        if ctx.isolation_scope == "workspace_blind":
            conns = tuple(c for c in conns if is_browser_mcp_connector(c))
        if query_low is not None:
            conns = tuple(
                c for c in conns if query_low in c.slug.lower() or query_low in c.kind.lower()
            )
        items: list[JsonValue] = [
            {"slug": c.slug, "kind": c.kind, "status": c.status} for c in conns
        ]
        return ToolOutcome(
            payload={"connectors": items, "coverage_complete": page.coverage_complete},
            provenance="internal_workspace",
        )

    def _resolve_connector_context(
        self,
        *,
        conn_slug: str | None,
        target_host: str | None,
    ) -> tuple[ConnectorRecord | None, str | None, str | None, bool]:
        if conn_slug is None:
            return None, None, target_host, False
        with self.deps.db.read_conn() as ro:
            conn = get_connector_by_slug(ro, conn_slug)
            if conn is None or conn.status != "active":
                raise NotFoundError(
                    "connector_unavailable", f"Connector '{conn_slug}' unavailable."
                )
            conn_id = conn.connector_id
            unknown_fin = has_unknown_financial_on_connector(ro, conn_id)
        conn_host: str | None = None
        raw_ep = resolve_connector_destination_url(conn.kind, conn.config)
        if raw_ep is not None:
            ep_host = urllib.parse.urlsplit(raw_ep).hostname
            if ep_host:
                conn_host = ep_host.lower()
        if is_browser_mcp_connector(conn):
            return conn, conn_id, conn_host, unknown_fin
        if conn_host is not None:
            if target_host is not None and target_host.lower() != conn_host:
                raise AuthorizationError(
                    "connector_endpoint_mismatch",
                    "External URL host cannot differ from the connector's configured endpoint.",
                )
            return conn, conn_id, conn_host, unknown_fin
        return conn, conn_id, target_host, unknown_fin

    def _resolve_external_target_and_open_web(
        self,
        *,
        ctx: ToolContext,
        conn: ConnectorRecord | None,
        conn_host: str | None,
        action_name: str,
        arguments: JsonObject,
        eff_allowed_hosts: frozenset[str],
    ) -> tuple[str | None, bool]:
        if is_browser_mcp_connector(conn):
            host, is_open = resolve_browser_navigation_policy_target(
                isolation_scope=ctx.isolation_scope,
                action_name=action_name,
                arguments=arguments,
                effective_hosts=eff_allowed_hosts,
                config=self.deps.config,
            )
            if ctx.isolation_scope == "workspace_blind":
                return host, True
            return host, is_open
        if self._name == "web_search":
            return conn_host, True
        if self._name == "web_fetch":
            return conn_host, (conn_host not in eff_allowed_hosts)
        return conn_host, False

    def _evaluate_policy_on_handle(
        self,
        handle: SqlReadHandle | SqlWriteHandle,
        *,
        ctx: ToolContext,
        conn_id: str | None,
        intent: ActionIntent,
    ) -> tuple[PolicyVerdict, AgentPolicy]:
        company = get_company(handle)
        agent = get_agent(handle, ctx.agent_id)
        untrusted = session_has_untrusted_external(handle, ctx.session_id)
        unknown_fin = has_unknown_financial_on_connector(handle, conn_id) if conn_id else False
        snapshot = _build_budget_snapshot(
            handle, agent_id=ctx.agent_id, unknown_fin=unknown_fin, clock=self.deps.clock
        )
        verdict = evaluate_policy(
            company.policy,
            agent.policy,
            ActorContext(
                agent_id=ctx.agent_id,
                agent_slug=ctx.agent_slug,
                isolation_scope=ctx.isolation_scope,
                task_id=ctx.task_id,
                has_private_workspace_context=(ctx.isolation_scope == "standard"),
                has_ingested_untrusted_external=untrusted,
            ),
            intent,
            snapshot,
        )
        return verdict, agent.policy

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Evaluate SSRF, isolation scope, policy, rate limits, idempotency, and dispatch."""
        self._validate_tool_inputs(ctx, arguments)
        if self._name == "tool_search":
            return self._execute_tool_search(ctx, arguments)

        conn_slug = opt_str_arg(arguments, "connector_slug")
        target_url = opt_str_arg(arguments, "url")
        raw_target_host: str | None = None
        if target_url is not None and conn_slug is None:
            pinned = await asyncio.to_thread(
                validate_and_resolve_outbound_url, target_url, config=self.deps.config
            )
            raw_target_host = pinned.host

        conn, conn_id, conn_host, _ = self._resolve_connector_context(
            conn_slug=conn_slug, target_host=raw_target_host
        )
        if target_url is not None and conn is not None and not is_browser_mcp_connector(conn):
            pinned = await asyncio.to_thread(
                validate_and_resolve_outbound_url,
                target_url,
                config=self.deps.config,
                allow_loopback_http=True,
            )
            if conn_host is not None and pinned.host.lower() != conn_host:
                raise AuthorizationError(
                    "connector_endpoint_mismatch",
                    "External URL host cannot differ from the connector's configured endpoint.",
                )
            conn_host = conn_host or pinned.host.lower()

        action_name = resolve_connector_action_name(self._name, arguments)
        risk, unclassified = resolve_connector_action_risk(
            tool_name=self._name,
            default_risk=self._action_risk,
            connector=conn,
            action_name=action_name,
            arguments=arguments,
        )
        if (
            self._name == "connector_call"
            and ctx.isolation_scope == "workspace_blind"
            and (not is_browser_mcp_connector(conn) or risk != "read")
        ):
            raise AuthorizationError(
                "workspace_blind_connector_denied",
                "workspace_blind sessions may only invoke read-only Isolated Browser connectors.",
            )

        with self.deps.db.read_conn() as ro:
            assert_live_session_lease(ro, ctx, clock=self.deps.clock)
            company = get_company(ro)
            agent = get_agent(ro, ctx.agent_id)
            eff_allowed_hosts = effective_allowed_hosts(company.policy, agent.policy)
            target_host, is_open_web = self._resolve_external_target_and_open_web(
                ctx=ctx,
                conn=conn,
                conn_host=conn_host,
                action_name=action_name,
                arguments=arguments,
                eff_allowed_hosts=eff_allowed_hosts,
            )
            amount_micros = (
                derive_financial_amount_micros(connector=conn, arguments=arguments)
                if risk == "financial"
                else None
            )
            intent = ActionIntent(
                action_risk=risk,
                tool_name=action_name,
                connector_id=conn_id,
                connector_slug=conn_slug,
                target_host=target_host,
                amount_micros=amount_micros,
                is_open_web=is_open_web,
                is_unclassified_connector_tool=unclassified,
                has_dynamic_freeform_args=_has_dynamic_freeform_args(
                    tool_name=self._name,
                    connector=conn,
                    action_name=action_name,
                    arguments=arguments,
                    target_url=target_url,
                ),
                allowed_isolation_scopes=self._scopes,
            )
            verdict, agent_policy = self._evaluate_policy_on_handle(
                ro, ctx=ctx, conn_id=conn_id, intent=intent
            )

        if verdict.decision == "deny":
            raise AuthorizationError(
                verdict.reason_code, verdict.remediation or verdict.reason_code
            )
        if verdict.decision == "require_proposal":
            return await self._hold_external_action_proposal(
                ctx=ctx,
                connector_id=conn_id,
                conn_slug=conn_slug,
                risk=risk,
                amount_micros=amount_micros,
                arguments=arguments,
                verdict_stop=verdict.stop_kind or "irreversible_external",
                verdict_role=verdict.required_role or "operator",
            )

        agent_rpm_limit = _resolve_agent_connector_rate_limit(
            agent_policy, conn_id=conn_id, conn_slug=conn_slug
        )
        if agent_rpm_limit is not None:
            self.deps.traffic_guard.check_agent_rate_limit(
                agent_id=ctx.agent_id,
                connector_key=conn_id or conn_slug or self._name,
                max_per_minute=agent_rpm_limit,
            )

        return await self._dispatch_allowed_external(
            ctx=ctx,
            conn=conn,
            conn_id=conn_id,
            conn_slug=conn_slug or "",
            risk=risk,
            amount_micros=amount_micros,
            intent=intent,
            arguments=arguments,
        )

    def _replay_existing_action_outcome(self, ea: ExternalActionRecord) -> ToolOutcome | None:
        if ea.status == "confirmed":
            return ToolOutcome(
                payload={
                    "status": "confirmed",
                    "external_action_id": ea.external_action_id,
                    "upstream_ref": ea.upstream_ref,
                    "replayed": True,
                },
                provenance="untrusted_external",
            )
        if ea.status in {"failed", "cancelled"}:
            return ToolOutcome(
                payload={
                    "status": ea.status,
                    "external_action_id": ea.external_action_id,
                    "replayed": True,
                },
                provenance="untrusted_external",
                status="error",
            )
        if ea.status == "held" and ea.proposal_id is not None:
            return ToolOutcome(
                payload={
                    "status": "held",
                    "proposal_id": ea.proposal_id,
                    "external_action_id": ea.external_action_id,
                },
                provenance="internal_workspace",
                status="already_persisted",
                yield_kind="proposal",
                yield_proposal_id=ea.proposal_id,
            )
        if ea.status == "unknown" and ea.reconcile_proposal_id is not None:
            return ToolOutcome(
                payload={
                    "status": "unknown",
                    "external_action_id": ea.external_action_id,
                    "proposal_id": ea.reconcile_proposal_id,
                },
                provenance="internal_workspace",
                status="already_persisted",
                yield_kind="proposal",
                yield_proposal_id=ea.reconcile_proposal_id,
            )
        return None

    async def _dispatch_allowed_external(
        self,
        *,
        ctx: ToolContext,
        conn: ConnectorRecord | None,
        conn_id: str | None,
        conn_slug: str,
        risk: ActionRisk,
        amount_micros: int | None,
        intent: ActionIntent,
        arguments: JsonObject,
    ) -> ToolOutcome:
        executor = self.deps.external_executor
        if executor is None:
            raise ServiceUnavailableError(
                "external_executor_unconfigured",
                f"External executor is not configured for '{self._name}'.",
                remediation=(
                    "Configure CompanyToolDependencies.external_executor before dispatching "
                    "external calls."
                ),
            )
        ea_id: str | None = None
        if risk in {"external_write", "financial"}:
            prep_outcome, ea_id = await self._register_executing_action(
                ctx=ctx,
                conn_id=conn_id,
                conn_slug=conn_slug,
                risk=risk,
                amount_micros=amount_micros,
                intent=intent,
                arguments=arguments,
            )
            if prep_outcome is not None:
                return prep_outcome

        dispatch_args: JsonObject = (
            {
                **arguments,
                "__authorized_connector_id": conn.connector_id,
                "__authorized_connector_version": conn.version,
            }
            if conn is not None
            else arguments
        )
        try:
            res = await executor(ctx, self._name, conn_slug, dispatch_args)
        except (SourdoughError, httpx.HTTPError, OSError, RuntimeError) as exc:
            if (
                ea_id is not None
                and isinstance(exc, ConflictError)
                and exc.code == "connector_config_changed"
            ):
                with self.deps.db.write_tx() as tx:
                    settle_executing_external_action(
                        tx,
                        external_action_id=ea_id,
                        dispatched_lease_epoch=ctx.lease_epoch,
                        new_status="failed",
                        clock=self.deps.clock,
                    )
                raise
            if ea_id is not None:
                return await self._park_unknown_external_outcome(
                    ctx=ctx,
                    ea_id=ea_id,
                    risk=risk,
                    detail=self.deps.scrubber.scrub_text(str(exc))[:512],
                )
            raise

        if ea_id is not None:
            return await self._settle_dispatched_external_outcome(
                ctx=ctx,
                ea_id=ea_id,
                risk=risk,
                amount_micros=amount_micros,
                res=res,
            )
        return ToolOutcome(payload=res, provenance="untrusted_external")

    async def _register_executing_action(
        self,
        *,
        ctx: ToolContext,
        conn_id: str | None,
        conn_slug: str,
        risk: ActionRisk,
        amount_micros: int | None,
        intent: ActionIntent,
        arguments: JsonObject,
    ) -> tuple[ToolOutcome | None, str | None]:
        idem_key = derive_external_idempotency_key(
            company_id=self.deps.company_id,
            session_id=ctx.session_id,
            llm_output_event_seq=ctx.llm_output_event_seq,
            tool_call_id=ctx.tool_call_id,
        )
        hold_stop: StopKind | None = None
        hold_role: MemberRole | None = None
        existing_ambiguous_id: str | None = None
        with self.deps.db.write_tx() as tx:
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            verdict, _ = self._evaluate_policy_on_handle(
                tx, ctx=ctx, conn_id=conn_id, intent=intent
            )
            if verdict.decision == "deny":
                raise AuthorizationError(
                    verdict.reason_code, verdict.remediation or verdict.reason_code
                )
            if verdict.decision == "require_proposal":
                hold_stop = verdict.stop_kind or "irreversible_external"
                hold_role = verdict.required_role or "operator"
            else:
                ea, created_new = register_external_action(
                    tx,
                    session_id=ctx.session_id,
                    connector_id=conn_id,
                    lease_epoch=ctx.lease_epoch,
                    action_risk=risk,
                    idempotency_key=idem_key,
                    request_payload=_external_request_payload(
                        ctx=ctx,
                        tool_name=self._name,
                        connector_id=conn_id,
                        conn_slug=conn_slug or None,
                        risk=risk,
                        amount_micros=amount_micros,
                        arguments=arguments,
                    ),
                    status="executing",
                    clock=self.deps.clock,
                    amount_micros=amount_micros,
                    scrubber=self.deps.scrubber,
                )
                if created_new:
                    return None, ea.external_action_id
                replayed = self._replay_existing_action_outcome(ea)
                if replayed is not None:
                    return replayed, None
                existing_ambiguous_id = ea.external_action_id

        if hold_stop is not None and hold_role is not None:
            outcome = await self._hold_external_action_proposal(
                ctx=ctx,
                connector_id=conn_id,
                conn_slug=conn_slug or None,
                risk=risk,
                amount_micros=amount_micros,
                arguments=arguments,
                verdict_stop=hold_stop,
                verdict_role=hold_role,
            )
            return outcome, None

        if existing_ambiguous_id is not None:
            outcome = await self._park_unknown_external_outcome(
                ctx=ctx,
                ea_id=existing_ambiguous_id,
                risk=risk,
                detail=(
                    "Prior external dispatch attempt has ambiguous outcome; "
                    "manual reconcile required."
                ),
            )
            return outcome, None
        return None, None

    async def _park_unknown_external_outcome(
        self,
        *,
        ctx: ToolContext,
        ea_id: str,
        risk: ActionRisk,
        detail: str,
    ) -> ToolOutcome:
        now_iso = format_utc(self.deps.clock.now_utc())
        cleared_sbx: str | None = None
        rec_prop_id: str | None = None
        with self.deps.db.write_tx() as tx:
            settled = settle_executing_external_action(
                tx,
                external_action_id=ea_id,
                dispatched_lease_epoch=ctx.lease_epoch,
                new_status="unknown",
                clock=self.deps.clock,
            )
            if settled is None:
                return ToolOutcome(
                    payload={"status": "stale_lease_ignored", "external_action_id": ea_id},
                    provenance="internal_workspace",
                    status="already_persisted",
                )
            parked, cleared_sbx = _park_session_waiting_proposal_in_tx(
                tx, ctx=ctx, now_iso=now_iso, require_running_lease=False
            )
            if parked:
                rec_prop = create_proposal(
                    tx,
                    task_id=ctx.task_id,
                    session_id=ctx.session_id,
                    stop_kind="unresolvable_deadlock",
                    action_kind="deadlock_reconcile",
                    required_role="owner" if risk == "financial" else "operator",
                    summary=f"Reconcile unknown {risk} external action '{ea_id}' after error.",
                    proposed_action={
                        "external_action_id": ea_id,
                        "action_risk": risk,
                        "error": detail,
                    },
                    clock=self.deps.clock,
                    scrubber=self.deps.scrubber,
                )
                rec_prop_id = rec_prop.proposal_id
                tx.execute(
                    "UPDATE external_actions SET reconcile_proposal_id = ?, updated_at = ? "
                    "WHERE external_action_id = ?;",
                    (rec_prop_id, now_iso, ea_id),
                )
        await self._teardown_sandbox(ctx.session_id, cleared_sbx)
        if rec_prop_id is None:
            return ToolOutcome(
                payload={
                    "status": "unknown",
                    "external_action_id": ea_id,
                    "lease_lost": True,
                },
                provenance="internal_workspace",
                status="already_persisted",
            )
        return ToolOutcome(
            payload={
                "status": "unknown",
                "external_action_id": ea_id,
                "proposal_id": rec_prop_id,
            },
            provenance="internal_workspace",
            status="already_persisted",
            yield_kind="proposal",
            yield_proposal_id=rec_prop_id,
        )

    async def _settle_dispatched_external_outcome(
        self,
        *,
        ctx: ToolContext,
        ea_id: str,
        risk: ActionRisk,
        amount_micros: int | None,
        res: JsonObject,
    ) -> ToolOutcome:
        outcome = classify_external_driver_outcome(res)
        if outcome == "unknown":
            status_code = res.get("status_code")
            return await self._park_unknown_external_outcome(
                ctx=ctx,
                ea_id=ea_id,
                risk=risk,
                detail=f"Ambiguous external driver outcome (status_code={status_code!r})",
            )
        if outcome == "failed":
            with self.deps.db.write_tx() as tx:
                settle_executing_external_action(
                    tx,
                    external_action_id=ea_id,
                    dispatched_lease_epoch=ctx.lease_epoch,
                    new_status="failed",
                    clock=self.deps.clock,
                )
            return ToolOutcome(
                payload={"status": "failed", "external_action_id": ea_id, "result": dict(res)},
                provenance="untrusted_external",
                status="error",
            )
        with self.deps.db.write_tx() as tx:
            settled = settle_executing_external_action(
                tx,
                external_action_id=ea_id,
                dispatched_lease_epoch=ctx.lease_epoch,
                new_status="confirmed",
                clock=self.deps.clock,
                upstream_ref=str(res.get("upstream_ref")) if res.get("upstream_ref") else None,
            )
            if (
                settled is not None
                and risk == "financial"
                and amount_micros is not None
                and amount_micros > 0
            ):
                settle_financial_spend(
                    tx,
                    external_action_id=ea_id,
                    agent_id=ctx.agent_id,
                    amount_micros=amount_micros,
                    window_date=settled.window_date,
                    is_owner_approved=False,
                    trace_id=ctx.trace_id,
                    clock=self.deps.clock,
                )
        return ToolOutcome(payload=res, provenance="untrusted_external")

    async def _hold_external_action_proposal(
        self,
        *,
        ctx: ToolContext,
        connector_id: str | None,
        conn_slug: str | None,
        risk: ActionRisk,
        amount_micros: int | None,
        arguments: JsonObject,
        verdict_stop: StopKind,
        verdict_role: MemberRole,
    ) -> ToolOutcome:
        now_iso = format_utc(self.deps.clock.now_utc())
        idem_key = derive_external_idempotency_key(
            company_id=self.deps.company_id,
            session_id=ctx.session_id,
            llm_output_event_seq=ctx.llm_output_event_seq,
            tool_call_id=ctx.tool_call_id,
        )
        req_payload = _external_request_payload(
            ctx=ctx,
            tool_name=self._name,
            connector_id=connector_id,
            conn_slug=conn_slug,
            risk=risk,
            amount_micros=amount_micros,
            arguments=arguments,
        )
        cleared_sbx: str | None = None
        with self.deps.db.write_tx() as tx:
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            ea, created_new = register_external_action(
                tx,
                session_id=ctx.session_id,
                connector_id=connector_id,
                lease_epoch=ctx.lease_epoch,
                action_risk=risk,
                idempotency_key=idem_key,
                request_payload=req_payload,
                status="held",
                clock=self.deps.clock,
                amount_micros=amount_micros,
                scrubber=self.deps.scrubber,
            )
            if not created_new and ea.proposal_id is not None:
                prop_id = ea.proposal_id
            else:
                prop = create_proposal(
                    tx,
                    task_id=ctx.task_id,
                    session_id=ctx.session_id,
                    stop_kind=verdict_stop,
                    action_kind="external_action",
                    required_role=verdict_role,
                    summary=f"Approve {risk} call via {self._name}",
                    proposed_action={
                        "tool_name": self._name,
                        "connector_id": connector_id,
                        "connector_slug": conn_slug,
                        "action_risk": risk,
                        "amount_micros": amount_micros,
                        "arguments": dict(arguments),
                    },
                    payload_sha256_override=ea.request_sha256,
                    clock=self.deps.clock,
                    scrubber=self.deps.scrubber,
                )
                prop_id = prop.proposal_id
                tx.execute(
                    "UPDATE external_actions SET proposal_id = ?, updated_at = ? "
                    "WHERE external_action_id = ?;",
                    (prop_id, now_iso, ea.external_action_id),
                )
            _, cleared_sbx = _park_session_waiting_proposal_in_tx(
                tx, ctx=ctx, now_iso=now_iso, require_running_lease=True
            )
        await self._teardown_sandbox(ctx.session_id, cleared_sbx)
        return ToolOutcome(
            payload={
                "status": "held",
                "proposal_id": prop_id,
                "external_action_id": ea.external_action_id,
            },
            provenance="internal_workspace",
            status="already_persisted",
            yield_kind="proposal",
            yield_proposal_id=prop_id,
        )
