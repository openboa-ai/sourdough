"""Unit tests for L4 ExternalGatewayTool and canonical build_company_tool_registry."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.blob_local import LocalBlobStore
from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.company.agents import create_agent
from sourdough.company.merge_gate import MergeGateService
from sourdough.company.tasks import create_task, get_task, prepare_task_creation_git_context
from sourdough.company.tools import (
    CompanyToolDependencies,
    ExternalGatewayTool,
    build_company_tool_registry,
)
from sourdough.foundation.clock import FixedClock, utc_date_str
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    RateLimitError,
    ValidationError,
)
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import (
    BlobMount,
    ExecResult,
    ExportedFile,
    SandboxHandle,
    SandboxSpec,
    ToolContext,
    WorkspaceDiff,
)
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import (
    AgentPolicy,
    CancellationToken,
    CompanyPolicy,
    ConnectorRateLimit,
    JsonObject,
    sha256_hex,
)
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.runtime.sessions import (
    append_session_event,
    claim_next_runnable_session,
    get_session,
)
from sourdough.security.budget import get_budget_window
from sourdough.security.gateway import (
    OutboundTrafficGuard,
    PinnedEndpoint,
    create_connector,
    get_external_action,
)
from sourdough.security.proposals import get_proposal

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from pathlib import Path


class _StubSbx:
    def __init__(self) -> None:
        self.destroyed: list[str] = []

    def profile_billing_factor(self, spec: SandboxSpec) -> Decimal:
        _ = spec
        return Decimal(1)

    async def create(
        self, sandbox_id: str, company_id: str, session_id: str, spec: SandboxSpec
    ) -> SandboxHandle:
        return SandboxHandle(sandbox_id, company_id, session_id, spec)

    async def sync_in(
        self,
        handle: SandboxHandle,
        files: Mapping[str, bytes],
        deleted_paths: Sequence[str],
        *,
        target_head_sha: str,
        readonly_blobs: Sequence[BlobMount] = (),
        file_modes: Mapping[str, int] | None = None,
    ) -> None:
        _ = (handle, files, deleted_paths, target_head_sha, readonly_blobs, file_modes)

    async def exec(
        self,
        handle: SandboxHandle,
        argv: Sequence[str],
        *,
        cwd: str = "/workspace",
        env_non_secret: Mapping[str, str] = {},
        timeout_seconds: int = 120,
        max_output_bytes: int = 1024 * 1024,
        cancel_token: CancellationToken | None = None,
    ) -> ExecResult:
        _ = (handle, argv, cwd, env_non_secret, timeout_seconds, max_output_bytes, cancel_token)
        return ExecResult(0, "ok", "", False, False, Decimal("0.1"))

    async def capture_diff(
        self,
        handle: SandboxHandle,
        baseline_files: Mapping[str, str],
        *,
        baseline_modes: Mapping[str, int] | None = None,
        ignore_patterns: Sequence[str] = (),
        max_file_bytes: int = 16 * 1024 * 1024,
        max_commit_diff_bytes: int = 32 * 1024 * 1024,
        max_diff_entries: int = 2048,
        max_scan_entries: int = 10_000,
    ) -> WorkspaceDiff:
        _ = (
            handle,
            baseline_files,
            baseline_modes,
            ignore_patterns,
            max_file_bytes,
            max_commit_diff_bytes,
            max_diff_entries,
            max_scan_entries,
        )
        return WorkspaceDiff(changes=())

    async def export_blobs(
        self,
        handle: SandboxHandle,
        paths: Sequence[str],
        *,
        max_blob_bytes: int = 128 * 1024 * 1024,
    ) -> tuple[ExportedFile, ...]:
        _ = (handle, paths, max_blob_bytes)
        return ()

    async def destroy(self, sandbox_id: str) -> None:
        self.destroyed.append(sandbox_id)

    async def reap_orphans(
        self,
        *,
        batch_limit: int = 100,
        min_age_seconds: int = 60,
        is_active_fn: object = None,
        company_id: str | None = None,
    ) -> int:
        _ = (batch_limit, min_age_seconds, is_active_fn, company_id)
        return 0


def _setup_env(
    tmp_path: Path,
    *,
    company_policy: CompanyPolicy | None = None,
    agent_policy: AgentPolicy | None = None,
    external_executor: Callable[[ToolContext, str, str, JsonObject], Awaitable[JsonObject]]
    | None = None,
) -> tuple[CompanyToolDependencies, ToolContext, _StubSbx]:
    clock = FixedClock(datetime(2026, 12, 12, 12, 0, tzinfo=UTC))
    config = RuntimeConfig()
    cid = new_id("company")
    db = CompanyDatabase(tmp_path / "companies" / cid)
    git = DulwichGitProvider(tmp_path / "git")
    git.init_company_repo(cid)
    blobs = LocalBlobStore(tmp_path / "blobs")
    sbx = _StubSbx()
    scrubber = SecretScrubber()
    c_pol = company_policy or CompanyPolicy(
        allowed_hosts=("docs.example.test", "api.stripe.test", "api.crm.test"),
        allowed_connectors=("stripe-pay", "crm-api", "browser-nav"),
        financial_auto_limit_micros=5_000_000,
        daily_financial_limit_micros=10_000_000,
        monthly_financial_limit_micros=50_000_000,
        daily_budget_micros=50_000_000,
        monthly_budget_micros=500_000_000,
    )
    a_pol = agent_policy or AgentPolicy()

    with db.write_tx() as tx:
        _, owner, dev = insert_company_bootstrap(
            tx,
            company_id=cid,
            slug="acme",
            name="Acme",
            policy=c_pol,
            node_public_key_ed25519="node-pub",
            owner_recovery_key_sha256=sha256_hex("rec"),
            owner_display_name="Founder",
            owner_device_name="Mac",
            owner_device_kind="browser",
            owner_public_key_ed25519="owner-pub",
            relay_url=None,
            clock=clock,
        )
        agent, _ = create_agent(
            tx,
            slug="ops",
            name="Ops",
            role_summary="External ops",
            model_preference="stub/fast",
            policy=a_pol,
            clock=clock,
            actor_id=owner.member_id,
            device_id=dev.device_id,
            trace_id="trc_1",
        )
        git_ctx = prepare_task_creation_git_context(git, company_id=cid)
        task, ses = create_task(
            tx,
            git_context=git_ctx,
            title="External integration",
            description="External integration work",
            owner_agent_id=agent.agent_id,
            clock=clock,
            config=config,
            actor_type="member",
            actor_id=owner.member_id,
            trace_id="trc_1",
        )
        claimed = claim_next_runnable_session(
            tx, worker_id="w1", max_concurrent_sessions=4, lease_ttl_seconds=120, clock=clock
        )
        assert claimed is not None
        assert claimed.session_id == ses.session_id
        tx.execute(
            "UPDATE sessions SET sandbox_id = 'sbx_live_1' WHERE session_id = ?;",
            (ses.session_id,),
        )
        lease_epoch = claimed.lease_epoch

    mg = MergeGateService(
        company_id=cid,
        db=db,
        git=git,
        sandbox=sbx,
        config=config,
        clock=clock,
        scrubber=scrubber,
    )
    deps = CompanyToolDependencies(
        company_id=cid,
        db=db,
        git=git,
        blob_store=blobs,
        sandbox=sbx,
        merge_gate=mg,
        config=config,
        clock=clock,
        scrubber=scrubber,
        traffic_guard=OutboundTrafficGuard(),
        external_executor=external_executor,
        active_sandboxes={},
    )
    ctx = ToolContext(
        company_id=cid,
        agent_id=agent.agent_id,
        agent_slug=agent.slug,
        task_id=task.task_id,
        session_id=ses.session_id,
        tool_call_id="tc_ext_1",
        isolation_scope="standard",
        priority_lane=1,
        lease_epoch=lease_epoch,
        llm_output_event_seq=1,
        trace_id="trc_1",
        cancel_token=CancellationToken(),
    )
    return deps, ctx, sbx


def test_registry_registers_all_32_tools_and_enforces_scope_allowlists(tmp_path: Path) -> None:
    """Registry exposes exact 32 tools with strict scope allowlists and valid FindingKind schema."""
    deps, _ctx, _sbx = _setup_env(tmp_path)
    try:
        reg = build_company_tool_registry(deps)
        assert len(reg.tools) == 32
        std_names = {t.name for t in reg.for_scope("standard")}
        ro_names = {t.name for t in reg.for_scope("read_only")}
        blind_names = {t.name for t in reg.for_scope("workspace_blind")}

        assert "web_search" not in std_names
        assert "web_search" in blind_names
        owner_only = {
            "workspace_write",
            "workspace_adopt_export",
            "workspace_sync_main",
            "task_input_read",
            "finding_query",
        }
        assert owner_only <= std_names
        assert owner_only.isdisjoint(ro_names)
        assert owner_only.isdisjoint(blind_names)
        assert "workspace_read" not in blind_names
        assert "sandbox_exec" not in blind_names
        assert {"blob_read", "web_search", "web_fetch", "connector_call", "tool_search"} <= (
            blind_names
        )

        finding_tool = reg.get("finding_record")
        assert finding_tool is not None
        props = finding_tool.input_schema["properties"]
        assert isinstance(props, dict)
        kind_spec = props["kind"]
        assert isinstance(kind_spec, dict)
        assert kind_spec["enum"] == ["opportunity", "risk", "assumption_challenge", "anomaly"]
    finally:
        deps.db.close()


def test_tool_search_filters_by_scope_and_query(tmp_path: Path) -> None:
    """tool_search exposes all connectors to standard and only browser MCP to workspace_blind."""
    deps, ctx, _sbx = _setup_env(tmp_path)
    try:
        with deps.db.write_tx() as tx:
            create_connector(
                tx,
                slug="crm-api",
                kind="http",
                config={"endpoint": "https://api.crm.test/v1"},
                clock=deps.clock,
            )
            create_connector(
                tx,
                slug="browser-nav",
                kind="mcp",
                config={"driver": "browser", "endpoint": "https://browser.local.test"},
                clock=deps.clock,
            )
        reg = build_company_tool_registry(deps)
        search_tool = reg.get("tool_search")
        assert isinstance(search_tool, ExternalGatewayTool)

        all_out = asyncio.run(search_tool.execute(ctx, {}))
        raw_all = all_out.payload["connectors"]
        assert isinstance(raw_all, list)
        slugs = [c["slug"] for c in raw_all if isinstance(c, dict)]
        assert slugs == ["browser-nav", "crm-api"]
        assert all_out.payload["coverage_complete"] is True

        filt_out = asyncio.run(search_tool.execute(ctx, {"query": "crm"}))
        raw_filt = filt_out.payload["connectors"]
        assert isinstance(raw_filt, list)
        assert [c["slug"] for c in raw_filt if isinstance(c, dict)] == ["crm-api"]

        blind_ctx = ToolContext(
            company_id=ctx.company_id,
            agent_id=ctx.agent_id,
            agent_slug=ctx.agent_slug,
            task_id=ctx.task_id,
            session_id=ctx.session_id,
            tool_call_id="tc_blind_search",
            isolation_scope="workspace_blind",
            priority_lane=1,
            lease_epoch=ctx.lease_epoch,
            llm_output_event_seq=2,
            trace_id="trc_1",
            cancel_token=CancellationToken(),
        )
        blind_out = asyncio.run(search_tool.execute(blind_ctx, {}))
        raw_blind = blind_out.payload["connectors"]
        assert isinstance(raw_blind, list)
        assert [c["slug"] for c in raw_blind if isinstance(c, dict)] == ["browser-nav"]
    finally:
        deps.db.close()


def test_web_fetch_ssrf_and_tainted_read_egress_proposal_hash_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """web_fetch rejects private URLs and holds tainted reads with matching payload_sha256."""

    async def _fetch_exec(
        _ctx: ToolContext, tool_name: str, _conn_slug: str, args: JsonObject
    ) -> JsonObject:
        return {"status": "ok", "tool": tool_name, "url": str(args.get("url", ""))}

    deps, ctx, sbx = _setup_env(tmp_path, external_executor=_fetch_exec)
    try:
        reg = build_company_tool_registry(deps)
        web_fetch = reg.get("web_fetch")
        assert isinstance(web_fetch, ExternalGatewayTool)

        with pytest.raises(ValidationError, match="non-empty HTTPS url"):
            asyncio.run(web_fetch.execute(ctx, {}))

        with pytest.raises(AuthorizationError):
            asyncio.run(web_fetch.execute(ctx, {"url": "http://127.0.0.1/secret"}))

        monkeypatch.setattr(
            "sourdough.company.tools.external.validate_and_resolve_outbound_url",
            lambda url, **_kw: PinnedEndpoint(
                url=url,
                scheme="https",
                host="docs.example.test",
                port=443,
                pinned_ip="93.184.216.34",
            ),
        )
        clean_out = asyncio.run(web_fetch.execute(ctx, {"url": "https://docs.example.test/guide"}))
        assert clean_out.provenance == "untrusted_external"
        assert clean_out.payload["url"] == "https://docs.example.test/guide"

        # Taint session -> Read-Tool Egress Lock forces proposal with hash parity & sbx drop!
        with deps.db.write_tx() as tx:
            append_session_event(
                tx,
                session_id=ctx.session_id,
                event_type="tool_result",
                provenance="untrusted_external",
                payload={"tool_call_id": "tc_prev", "status": "ok"},
                clock=deps.clock,
                expected_lease_epoch=ctx.lease_epoch,
                require_running=True,
            )
        held_out = asyncio.run(
            web_fetch.execute(ctx, {"url": "https://docs.example.test/exfil?secret=1"})
        )
        assert held_out.yield_kind == "proposal"
        prop_id = str(held_out.payload["proposal_id"])
        ea_id = str(held_out.payload["external_action_id"])
        with deps.db.read_conn() as ro:
            prop = get_proposal(ro, prop_id)
            ea = get_external_action(ro, ea_id)
            ses = get_session(ro, ctx.session_id)
            task = get_task(ro, ctx.task_id)
        assert prop.payload_sha256 == ea.request_sha256
        assert ea.proposal_id == prop_id
        assert ses.status == "waiting_proposal"
        assert ses.lease_epoch == ctx.lease_epoch
        assert ses.sandbox_id is None
        assert task.status == "waiting_human"
        assert sbx.destroyed == ["sbx_live_1"]
    finally:
        deps.db.close()


def test_financial_dispatch_settles_spend_and_replays_idempotently(tmp_path: Path) -> None:
    """Autonomous financial action settles spend once and never double-dispatches on retry."""
    dispatches: list[tuple[str, str, JsonObject]] = []

    async def _exec(
        _ctx: ToolContext, tool_name: str, conn_slug: str, args: JsonObject
    ) -> JsonObject:
        dispatches.append((tool_name, conn_slug, dict(args)))
        return {"status": "ok", "status_code": 200, "upstream_ref": "ch_123"}

    deps, ctx, _sbx = _setup_env(tmp_path, external_executor=_exec)
    try:
        with deps.db.write_tx() as tx:
            create_connector(
                tx,
                slug="stripe-pay",
                kind="http",
                config={
                    "endpoint": "https://api.stripe.test/v1/charges",
                    "amount_field": "amount_cents",
                    "amount_unit": "cents",
                    "operations": {
                        "charge": {
                            "method": "POST",
                            "risk": "financial",
                            "allow_body": True,
                        }
                    },
                },
                clock=deps.clock,
            )
        reg = build_company_tool_registry(deps)
        call_tool = reg.get("connector_call")
        assert isinstance(call_tool, ExternalGatewayTool)

        args: JsonObject = {
            "connector_slug": "stripe-pay",
            "action_name": "charge",
            "method": "POST",
            "body": {"amount_cents": 200},
            "amount_micros": 2_000_000,
        }
        out1 = asyncio.run(call_tool.execute(ctx, args))
        assert out1.payload["upstream_ref"] == "ch_123"
        assert len(dispatches) == 1

        # Exact retry with same idempotency key replays confirmed outcome WITHOUT calling driver!
        out2 = asyncio.run(call_tool.execute(ctx, args))
        assert out2.payload["status"] == "confirmed"
        assert out2.payload["replayed"] is True
        assert len(dispatches) == 1

        day = utc_date_str(deps.clock.now_utc())
        with deps.db.read_conn() as ro:
            win = get_budget_window(
                ro,
                period_kind="daily",
                window_date=day,
                scope_kind="autonomous_financial",
                scope_ref="",
            )
        assert win.spent_micros == 2_000_000
    finally:
        deps.db.close()


def test_ambiguous_financial_error_parks_owner_reconcile_and_destroys_sandbox(
    tmp_path: Path,
) -> None:
    """503/network ambiguity marks external_action unknown, creates owner reconcile, drops sbx."""

    async def _flaky(
        _ctx: ToolContext, _tool_name: str, _conn_slug: str, _args: JsonObject
    ) -> JsonObject:
        raise RuntimeError("upstream connection reset")

    deps, ctx, sbx = _setup_env(tmp_path, external_executor=_flaky)
    try:
        with deps.db.write_tx() as tx:
            create_connector(
                tx,
                slug="stripe-pay",
                kind="http",
                config={
                    "endpoint": "https://api.stripe.test/v1/charges",
                    "amount_field": "amount_cents",
                    "amount_unit": "cents",
                    "operations": {
                        "charge": {"method": "POST", "risk": "financial", "allow_body": True}
                    },
                },
                clock=deps.clock,
            )
        reg = build_company_tool_registry(deps)
        call_tool = reg.get("connector_call")
        assert isinstance(call_tool, ExternalGatewayTool)

        out = asyncio.run(
            call_tool.execute(
                ctx,
                {
                    "connector_slug": "stripe-pay",
                    "action_name": "charge",
                    "method": "POST",
                    "body": {"amount_cents": 100},
                },
            )
        )
        assert out.yield_kind == "proposal"
        assert out.payload["status"] == "unknown"
        ea_id = str(out.payload["external_action_id"])
        prop_id = str(out.payload["proposal_id"])
        with deps.db.read_conn() as ro:
            ea = get_external_action(ro, ea_id)
            prop = get_proposal(ro, prop_id)
            ses = get_session(ro, ctx.session_id)
        assert ea.status == "unknown"
        assert ea.reconcile_proposal_id == prop_id
        assert prop.action_kind == "deadlock_reconcile"
        assert prop.required_role == "owner"
        assert ses.status == "waiting_proposal"
        assert ses.sandbox_id is None
        assert sbx.destroyed == ["sbx_live_1"]
    finally:
        deps.db.close()


def test_connector_call_enforces_blind_restriction_rate_limit_and_stale_lease(
    tmp_path: Path,
) -> None:
    """Enforce workspace_blind browser-only read rule, per-agent RPM cap, and live lease fencing."""

    async def _crm_exec(
        _ctx: ToolContext, _tool_name: str, conn_slug: str, _args: JsonObject
    ) -> JsonObject:
        return {"status": "ok", "connector": conn_slug}

    deps, ctx, _sbx = _setup_env(
        tmp_path,
        agent_policy=AgentPolicy(
            connector_rate_limits={"crm-api": ConnectorRateLimit(max_calls_per_minute=1)}
        ),
        external_executor=_crm_exec,
    )
    try:
        with deps.db.write_tx() as tx:
            create_connector(
                tx,
                slug="crm-api",
                kind="http",
                config={
                    "endpoint": "https://api.crm.test/v1/contacts",
                    "operations": {"list": {"method": "GET", "risk": "read", "allow_body": False}},
                },
                clock=deps.clock,
            )
        reg = build_company_tool_registry(deps)
        call_tool = reg.get("connector_call")
        assert isinstance(call_tool, ExternalGatewayTool)

        blind_ctx = ToolContext(
            company_id=ctx.company_id,
            agent_id=ctx.agent_id,
            agent_slug=ctx.agent_slug,
            task_id=ctx.task_id,
            session_id=ctx.session_id,
            tool_call_id="tc_blind_crm",
            isolation_scope="workspace_blind",
            priority_lane=1,
            lease_epoch=ctx.lease_epoch,
            llm_output_event_seq=2,
            trace_id="trc_1",
            cancel_token=CancellationToken(),
        )
        with pytest.raises(AuthorizationError, match="workspace_blind"):
            asyncio.run(
                call_tool.execute(
                    blind_ctx, {"connector_slug": "crm-api", "action_name": "list", "method": "GET"}
                )
            )

        # First bounded read passes; second hits per-agent 1 RPM limit!
        ok1 = asyncio.run(
            call_tool.execute(ctx, {"connector_slug": "crm-api", "action_name": "list"})
        )
        assert ok1.payload["status"] == "ok"
        with pytest.raises(RateLimitError):
            asyncio.run(
                call_tool.execute(ctx, {"connector_slug": "crm-api", "action_name": "list"})
            )

        # Stale lease fails closed!
        stale_ctx = ToolContext(
            company_id=ctx.company_id,
            agent_id=ctx.agent_id,
            agent_slug=ctx.agent_slug,
            task_id=ctx.task_id,
            session_id=ctx.session_id,
            tool_call_id="tc_stale",
            isolation_scope="standard",
            priority_lane=1,
            lease_epoch=ctx.lease_epoch + 99,
            llm_output_event_seq=3,
            trace_id="trc_1",
            cancel_token=CancellationToken(),
        )
        with pytest.raises(ConflictError, match="lease"):
            asyncio.run(
                call_tool.execute(stale_ctx, {"connector_slug": "crm-api", "action_name": "list"})
            )
    finally:
        deps.db.close()
