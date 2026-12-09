"""Unit & acceptance tests for 3-channel composable connectors, MCP fixes, Pace Caps & AppViews."""

from __future__ import annotations

import hashlib
import hmac
import json
import pathlib
from typing import Any

import httpx
import pytest
from external.drivers.mcp import McpOutboundDriver
from starlette.testclient import TestClient
from tests.fakes.events import FakeEventTransport

from sourdough.company import (
    ActionGateway,
    AgentService,
    AuditService,
    BootstrapDeps,
    ConnectorService,
    ConnectorServiceHooks,
    CoreCatalogDeps,
    HireAgentInput,
    LedgerService,
    OperationalPauseService,
    PauseHooks,
    PolicyService,
    PolicyServiceHooks,
    RegisterConnectorInput,
    TimerScheduler,
    WorkBoardService,
    build_core_action_catalog,
)
from sourdough.company.admin.handler import AdminHandlerDeps, CompanyAdminHandler
from sourdough.company.admin.operations import AdminProductionDeps, CompanyAdminProductionOps
from sourdough.company.connectors.app_views import (
    clamp_widget_refresh_seconds,
    parse_company_widget_manifest,
)
from sourdough.company.connectors.http_client import PinnedSsrfHttpClient, SsrfPolicy
from sourdough.company.connectors.plugin_loader import discover_connector_plugins
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.contracts.connector import NormalizedInboundEvent
from sourdough.foundation.contracts.proxy import ActionCallRequest
from sourdough.foundation.contracts.repos import RepoWriteRequest
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    PolicyStatementRecord,
    ShiftRecord,
    WorkItemRecord,
)
from sourdough.foundation.errors import (
    ExternalTransportError,
    OutcomeUnknownError,
    RateLimitedError,
)
from sourdough.foundation.storage import SqlStateStore
from sourdough.runtime.proxy.admin import AdminIngressDeps
from sourdough.runtime.proxy.server import create_admin_ingress_app
from sourdough.runtime.repos.local_git import LocalGitRepoStore
from sourdough.runtime.secrets.env import EnvSecretStore

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


class _FakeClock:
    def __init__(self, start_ns: int = 1_700_000_000_000_000_000) -> None:
        self.now = start_ns

    def now_ns(self) -> int:
        return self.now

    def advance_seconds(self, seconds: int) -> None:
        self.now += seconds * 1_000_000_000


def _mock_mcp_rpc(
    req: httpx.Request,
    state_box: dict[str, Any],
    page_1_tools: list[dict[str, Any]],
    page_2_tools: list[dict[str, Any]],
) -> httpx.Response:
    payload = json.loads(req.content.decode("utf-8"))
    method = payload.get("method")
    if method == "initialize":
        state_box["init_calls"] += 1
        sid = f"sess-{state_box['init_calls']}"
        state_box["active_session"] = sid
        return httpx.Response(
            200,
            headers={"Mcp-Session-Id": sid},
            json={"jsonrpc": "2.0", "id": payload.get("id"), "result": {}},
        )
    if method == "notifications/initialized":
        return httpx.Response(202, content=b"")
    if method == "tools/list":
        if state_box.get("require_session") and not req.headers.get("mcp-session-id"):
            return httpx.Response(400, json={"error": "missing Mcp-Session-Id"})
        state_box["tools_list_calls"] += 1
        cursor = (payload.get("params") or {}).get("cursor")
        res = (
            {"tools": page_1_tools, "nextCursor": "p2"}
            if cursor is None
            else {"tools": page_2_tools}
        )
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": res})
    if method != "tools/call":
        return httpx.Response(400, json={"error": "unexpected"})
    if state_box["expire_once"] and req.headers.get("mcp-session-id") == "sess-1":
        state_box["expire_once"] = False
        return httpx.Response(404, json={"error": "session expired"})
    if state_box.get("require_session") and not req.headers.get("mcp-session-id"):
        return httpx.Response(400, json={"error": "missing Mcp-Session-Id"})
    params = payload["params"]
    t_name = params["name"]
    t_args = params.get("arguments") or {}
    state_box["tool_calls"].append(
        {"name": t_name, "args": dict(t_args), "sid": req.headers.get("mcp-session-id")}
    )
    if t_name == "reconcile_issue":
        res_obj: dict[str, Any] = (
            {"structuredContent": {"status": "succeeded", "id": "gh_iss_99"}}
            if state_box["reconcile_mode"] == "structured"
            else {
                "content": [
                    {"type": "text", "text": json.dumps({"status": "failed", "error": "rejected"})}
                ]
            }
        )
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": res_obj})
    return httpx.Response(
        200,
        headers={"Mcp-Session-Id": state_box["active_session"]},
        json={
            "jsonrpc": "2.0",
            "id": payload["id"],
            "result": {"structuredContent": {"ok": True, "id": "gh_iss_1", "tool": t_name}},
        },
    )


def _build_github_mock_upstream(state_box: dict[str, Any]) -> httpx.MockTransport:
    page_1_tools = [
        {
            "name": "list_issues",
            "description": "List repository issues",
            "inputSchema": {"type": "object", "properties": {"repo": {"type": "string"}}},
            "annotations": {"readOnlyHint": True},
        },
        {
            "name": "create_issue",
            "description": "Create an issue",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                },
            },
        },
    ]
    page_2_tools = [
        {
            "name": "delete_repo",
            "description": "Dangerous unpinned tool",
            "inputSchema": {"type": "object", "properties": {"repo": {"type": "string"}}},
        }
    ]

    def _mock_upstream(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api.github.com":
            if req.url.path == "/issues":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "number": 101,
                            "title": "Composable 3-Channel SPI",
                            "repository": {"full_name": "openboa/sourdough"},
                            "user": {"login": "alice"},
                            "state": "open",
                            "updated_at": "2026-12-08T10:00:00Z",
                        }
                    ],
                )
            assert req.url.path == "/user/repos"
            return httpx.Response(
                200,
                json=[
                    {
                        "full_name": "openboa/sourdough",
                        "default_branch": "main",
                        "open_issues_count": 3,
                        "visibility": "public",
                        "updated_at": "2026-12-08T10:00:00Z",
                    }
                ],
            )
        return _mock_mcp_rpc(req, state_box, page_1_tools, page_2_tools)

    return httpx.MockTransport(_mock_upstream)


async def _assert_github_reconcile_webhook_and_view(
    svc: ConnectorService,
    events: FakeEventTransport,
    state_box: dict[str, Any],
    clk: _FakeClock,
) -> None:
    out_drv = McpOutboundDriver()
    rec_cfg = out_drv.config_schema().model_validate(
        {
            "server_url": "https://api.githubcopilot.com/mcp/",
            "reconcile_action": "reconcile_issue",
            "pinned_tool_hashes": {"reconcile_issue": "deadbeef"},
            "verify_pin_on_invoke": False,
        }
    )
    http = svc.build_http_client("github")
    state_box["reconcile_mode"] = "structured"
    assert (await out_drv.reconcile(rec_cfg, "idem-x", http=http, auth=None)).kind == (
        "confirmed_succeeded"
    )
    state_box["reconcile_mode"] = "text_json"
    assert (await out_drv.reconcile(rec_cfg, "idem-y", http=http, auth=None)).kind == (
        "confirmed_failed"
    )

    wh_body = json.dumps({"type": "ignored_type", "action": "opened", "id": "pr_101"}).encode()
    wh_sig = "sha256=" + hmac.new(b"wh_testsecret", wh_body, hashlib.sha256).hexdigest()
    wh_res = await svc.handle_webhook(
        "github",
        headers={"x-hub-signature-256": wh_sig, "x-github-event": "pull_request"},
        raw_body=wh_body,
        received_at_ns=clk.now_ns(),
    )
    assert wh_res.accepted_events == 1
    assert any(e.topic == "connector.github.pull_request" for e in events.events)

    # Both default GitHub preset views render directly from Board without required parameters.
    issues_view = await svc.fetch_view("github", "open_issues", params={})
    assert issues_view["layout"] == "table"
    issues_data = issues_view["data"]
    assert isinstance(issues_data, dict) and isinstance(issues_data["rows"], list)
    first_issue = issues_data["rows"][0]
    assert isinstance(first_issue, dict)
    assert first_issue["author"] == "alice"
    assert first_issue["repository"] == "openboa/sourdough"
    repos_view = await svc.fetch_view("github", "repositories", params={})
    assert repos_view["layout"] == "table"
    repos_data = repos_view["data"]
    assert isinstance(repos_data, dict) and isinstance(repos_data["rows"], list)
    first_repo = repos_data["rows"][0]
    assert isinstance(first_repo, dict)
    assert first_repo["full_name"] == "openboa/sourdough"


@pytest.mark.asyncio
async def test_unified_github_v2_preset_mcp_fixes_webhooks_and_rest_views() -> None:
    """Oracle 1: One github v2 connector runs subset-pinned MCP, webhooks, and REST views."""
    connectors_dir = REPO_ROOT / "external" / "connectors"
    assert sorted(p.name for p in connectors_dir.iterdir() if (p / "manifest.json").is_file()) == [
        "github",
        "http_webhook",
        "mcp",
    ]
    loaded = discover_connector_plugins()
    assert not loaded.issues
    assert {"mcp", "http_json"} <= set(loaded.outbound_drivers)
    assert {"webhook", "sse_generic", "mcp_sse"} <= set(loaded.inbound_drivers)
    assert {"http_view", "mcp_resource_view"} <= set(loaded.view_drivers)
    gh_preset = next(p for p in loaded.presets if p.preset_id == "github")
    assert gh_preset.adapter_type == "composite"

    state_box: dict[str, Any] = {
        "init_calls": 0,
        "tools_list_calls": 0,
        "tool_calls": [],
        "active_session": "sess-1",
        "expire_once": False,
        "reconcile_mode": "structured",
    }
    clk = _FakeClock()
    state = SqlStateStore("sqlite:///:memory:", run_migrations=True)
    secrets = EnvSecretStore(
        environ={
            "SOURDOUGH_SECRET_GH_TOK": "ghp_testtoken",
            "SOURDOUGH_SECRET_GH_WH": "wh_testsecret",
        }
    )
    events = FakeEventTransport()
    svc = ConnectorService(
        state=state,
        secrets=secrets,
        transport=events,
        adapters=loaded.adapters,
        hooks=ConnectorServiceHooks(
            clock=clk,
            presets=loaded.presets,
            outbound_drivers=loaded.outbound_drivers,
            inbound_drivers=loaded.inbound_drivers,
            view_drivers=loaded.view_drivers,
            dns_resolver=lambda _h, _p: ["93.184.216.34"],
            http_transport=_build_github_mock_upstream(state_box),
        ),
    )
    try:
        gh_cfg = json.loads(json.dumps(gh_preset.default_config))
        gh_cfg["channels"]["outbound"]["config"]["reconcile_action"] = "reconcile_issue"
        gh_cfg["channels"]["outbound"]["config"]["pin_verify_ttl_seconds"] = 300
        svc.register_connector(
            RegisterConnectorInput(
                name="github",
                adapter_type="composite",
                ledger_authority="none",
                config=gh_cfg,
                auth_kind="bearer",
                inbound_mode="webhook",
                secret_ref="envref:GH_TOK",
                webhook_secret_ref="envref:GH_WH",
                call_policy={
                    **gh_preset.default_call_policy,
                    "action_policies": {"list_issues": {"read_only": True}},
                },
                preset_id="github",
            )
        )
        preview = await svc.sync_actions_with_pins("github", preview=True)
        pin_map = {str(p["name"]): str(p["sha256"]) for p in preview.pending_pins}
        assert set(pin_map) == {"list_issues", "create_issue", "delete_repo"}
        subset = {"list_issues": pin_map["list_issues"], "create_issue": pin_map["create_issue"]}
        assert (
            await svc.sync_actions_with_pins("github", approve=True, expected_pins=subset)
        ).approved
        assert {a.name for a in await svc.sync_actions("github")} == {"list_issues", "create_issue"}

        state_box["require_session"] = True
        state_box["init_calls"] = 0
        state_box["tools_list_calls"] = 0
        r1 = await svc.invoke_connector_action(
            ActionCallRequest(
                "board:owner", "connector.github.create_issue", {"title": "1"}, idempotency_key="i1"
            )
        )
        r1_res = r1["result"]
        assert isinstance(r1_res, dict) and isinstance(r1_res["structuredContent"], dict)
        assert r1_res["structuredContent"]["ok"] is True
        assert state_box["init_calls"] == 1 and state_box["tools_list_calls"] == 2
        assert state_box["tool_calls"][-1]["args"]["idempotency_key"] == "i1"

        r2 = await svc.invoke_connector_action(
            ActionCallRequest(
                "board:owner", "connector.github.create_issue", {"title": "2"}, idempotency_key="i2"
            )
        )
        r2_res = r2["result"]
        assert isinstance(r2_res, dict) and isinstance(r2_res["structuredContent"], dict)
        assert r2_res["structuredContent"]["ok"] is True
        assert state_box["init_calls"] == 1 and state_box["tools_list_calls"] == 2
        assert state_box["tool_calls"][-1]["args"]["idempotency_key"] == "i2"

        state_box["expire_once"] = True
        await svc.invoke_connector_action(
            ActionCallRequest("board:owner", "connector.github.list_issues", {"repo": "sourdough"})
        )
        assert state_box["init_calls"] == 2 and state_box["tool_calls"][-1]["sid"] == "sess-2"

        await svc._publish_stream_event(
            svc.get_connector("github"),
            NormalizedInboundEvent(
                event_type="mcp.notifications.tools.list_changed",
                dedupe_key="n1",
                resource_ref="connector:github",
                payload={},
                occurred_at_ns=clk.now_ns(),
            ),
        )
        await svc.invoke_connector_action(
            ActionCallRequest("board:owner", "connector.github.list_issues", {"repo": "sourdough"})
        )
        assert state_box["tools_list_calls"] == 4

        await _assert_github_reconcile_webhook_and_view(svc, events, state_box, clk)
    finally:
        await svc.aclose()
        state.close()


@pytest.mark.asyncio
async def test_mcp_cursor_cycle_guard_fails_closed() -> None:
    """MCP tools/list pagination detects repeated nextCursor cycles and fails closed."""

    def _cyclic(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": 1, "result": {"tools": [], "nextCursor": "loop-cursor"}},
        )

    drv = McpOutboundDriver()
    cfg = drv.config_schema().model_validate({"server_url": "https://api.example.com/mcp"})
    http = PinnedSsrfHttpClient(
        SsrfPolicy(allowed_hosts=("api.example.com",)),
        resolver=lambda _h, _p: ["93.184.216.34"],
        transport=httpx.MockTransport(_cyclic),
    )
    try:
        with pytest.raises(ExternalTransportError, match="pagination cycle"):
            await drv.preview_tools(cfg, http=http, auth=None)
    finally:
        await http.aclose()


@pytest.mark.asyncio
async def test_outbox_pace_caps_and_pool_eviction_on_patch_delete() -> None:
    """Enforce outbox max_per_window & max_open_pending pace caps + client eviction on patch."""
    loaded = discover_connector_plugins()
    clk = _FakeClock()
    state = SqlStateStore("sqlite:///:memory:", run_migrations=True)
    secrets = EnvSecretStore(environ={})
    events = FakeEventTransport()
    upstream_hits = {"count": 0, "fail_500": False}

    def _handler(_req: httpx.Request) -> httpx.Response:
        upstream_hits["count"] += 1
        if upstream_hits["fail_500"]:
            return httpx.Response(500, json={"error": "boom"})
        return httpx.Response(200, json={"id": f"ext_{upstream_hits['count']}"})

    svc = ConnectorService(
        state=state,
        secrets=secrets,
        transport=events,
        adapters=loaded.adapters,
        hooks=ConnectorServiceHooks(
            clock=clk,
            dns_resolver=lambda _h, _p: ["93.184.216.34"],
            http_transport=httpx.MockTransport(_handler),
        ),
    )
    try:
        svc.register_connector(
            RegisterConnectorInput(
                name="paced_api",
                adapter_type="http_webhook",
                ledger_authority="none",
                config={
                    "base_url": "https://api.example.com",
                    "outbound_actions": {
                        "create_item": {"method": "POST", "url": "/items", "read_only": False}
                    },
                },
                call_policy={
                    "allowed_hosts": ["api.example.com"],
                    "pace_caps": {"max_per_window": 2, "window_seconds": 60, "max_open_pending": 1},
                },
            )
        )
        await svc.sync_actions("paced_api")
        first_client = svc.build_http_client("paced_api")
        assert (
            await svc.invoke_connector_action(
                ActionCallRequest(
                    "board:owner", "connector.paced_api.create_item", {"n": 1}, idempotency_key="k1"
                )
            )
        )["external_ref_id"] == "ext_1"
        assert (
            await svc.invoke_connector_action(
                ActionCallRequest(
                    "board:owner", "connector.paced_api.create_item", {"n": 2}, idempotency_key="k2"
                )
            )
        )["external_ref_id"] == "ext_2"

        with pytest.raises(RateLimitedError, match="max_per_window"):
            await svc.invoke_connector_action(
                ActionCallRequest(
                    "board:owner", "connector.paced_api.create_item", {"n": 3}, idempotency_key="k3"
                )
            )
        assert upstream_hits["count"] == 2

        replay = await svc.invoke_connector_action(
            ActionCallRequest(
                "board:owner", "connector.paced_api.create_item", {"n": 1}, idempotency_key="k1"
            )
        )
        assert replay["idempotent_replay"] is True
        assert upstream_hits["count"] == 2

        # Next window: 500 -> outcome_unknown -> triggers max_open_pending=1 before dispatch.
        clk.advance_seconds(61)
        upstream_hits["fail_500"] = True
        with pytest.raises(OutcomeUnknownError):
            await svc.invoke_connector_action(
                ActionCallRequest(
                    "board:owner", "connector.paced_api.create_item", {"n": 4}, idempotency_key="k4"
                )
            )
        calls_after_unknown = upstream_hits["count"]
        with pytest.raises(RateLimitedError, match="max_open_pending"):
            await svc.invoke_connector_action(
                ActionCallRequest(
                    "board:owner", "connector.paced_api.create_item", {"n": 5}, idempotency_key="k5"
                )
            )
        assert upstream_hits["count"] == calls_after_unknown

        svc.patch_connector("paced_api", {"call_policy": {"rate_limit_rpm": 50}})
        assert svc.build_http_client("paced_api") is not first_client

        svc.register_connector(
            RegisterConnectorInput(
                name="ephemeral_api",
                adapter_type="http_webhook",
                ledger_authority="none",
                config={"base_url": "https://api.example.com"},
            )
        )
        _ = svc.build_http_client("ephemeral_api")
        assert svc.delete_connector("ephemeral_api") is True
    finally:
        await svc.aclose()
        state.close()


def _seed_trunk_widget_repo(repo: LocalGitRepoStore) -> None:
    repo.ensure_repo(
        initial_files={
            "CHARTER.md": b"# Charter\n",
            "company/brief.md": b"# Daily Brief\nAll systems nominal.",
            "company/data/items.json": json.dumps([{"id": 1, "name": "Alpha"}]).encode("utf-8"),
            "company/widgets/ops.json": json.dumps(
                {
                    "version": 1,
                    "id": "ops-overview",
                    "title": "Ops Overview",
                    "description": "Unified company telemetry",
                    "refresh_seconds": 2,
                    "blocks": [
                        {
                            "id": "ext_kpis",
                            "title": "External KPIs",
                            "layout": "metrics",
                            "source": {
                                "kind": "connector_view",
                                "connector": "demo_svc",
                                "view_id": "summary",
                            },
                        },
                        {
                            "id": "items_arr",
                            "title": "Items Array",
                            "layout": "json",
                            "source": {"kind": "repo_file", "path": "company/data/items.json"},
                        },
                        {
                            "id": "brief_md",
                            "title": "Daily Brief",
                            "layout": "markdown",
                            "source": {"kind": "repo_file", "path": "company/brief.md"},
                        },
                        {
                            "id": "m_scorecard",
                            "title": "Scorecard",
                            "layout": "metrics",
                            "source": {"kind": "core_metric", "metric": "scorecard"},
                        },
                        {
                            "id": "m_budget",
                            "title": "Budget",
                            "layout": "metrics",
                            "source": {"kind": "core_metric", "metric": "budget_status"},
                        },
                        {
                            "id": "m_work",
                            "title": "Work",
                            "layout": "metrics",
                            "source": {"kind": "core_metric", "metric": "work_summary"},
                        },
                        {
                            "id": "m_ready",
                            "title": "Readiness",
                            "layout": "metrics",
                            "source": {"kind": "core_metric", "metric": "readiness_summary"},
                        },
                    ],
                }
            ).encode("utf-8"),
            "company/widgets/broken.json": b"{invalid-json",
            "company/widgets/disallowed_metric.json": json.dumps(
                {
                    "id": "bad-metric",
                    "title": "Bad Metric",
                    "refresh_seconds": 99999,
                    "blocks": [
                        {
                            "id": "b1",
                            "title": "Forbidden",
                            "layout": "json",
                            "source": {"kind": "core_metric", "metric": "secret_dump"},
                        }
                    ],
                }
            ).encode("utf-8"),
        }
    )


def _hire_view_test_agents(policies: PolicyService, agents: AgentService) -> None:
    pol_view_only = policies.upsert_policy(
        name="views-only",
        description="Can call view.* without connector.view",
        statements=[
            PolicyStatementRecord(
                statement_id="s1",
                policy_id="p1",
                effect="allow",
                action_pattern="view.*",
                resource_pattern="*",
                condition_json="{}",
            )
        ],
        actor_id="board:owner",
    )
    pol_view_and_conn = policies.upsert_policy(
        name="views-and-conn",
        description="Can view demo_svc",
        statements=[
            PolicyStatementRecord(
                statement_id="s2",
                policy_id="p2",
                effect="allow",
                action_pattern="view.*",
                resource_pattern="*",
                condition_json="{}",
            ),
            PolicyStatementRecord(
                statement_id="s3",
                policy_id="p2",
                effect="allow",
                action_pattern="connector.view",
                resource_pattern="connector:demo_svc",
                condition_json="{}",
            ),
        ],
        actor_id="board:owner",
    )
    agents.hire(
        HireAgentInput(
            agent_id="restricted",
            name="Restricted",
            role="Analyst",
            execution_profile_ref="default",
            mission="Read views only",
            actor_id="board:owner",
            grant_policy_ids=(pol_view_only.policy_id,),
        )
    )
    agents.hire(
        HireAgentInput(
            agent_id="authorized",
            name="Authorized",
            role="Operator",
            execution_profile_ref="default",
            mission="Read views and demo_svc",
            actor_id="board:owner",
            grant_policy_ids=(pol_view_and_conn.policy_id,),
        )
    )


def _build_app_views_test_stack(
    tmp_path: pathlib.Path,
    clk: _FakeClock,
    view_fetch_hits: dict[str, int],
) -> tuple[SqlStateStore, LocalGitRepoStore, ConnectorService, ActionGateway, Any]:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg_mgr = ConfigManager(data_dir / "config.json")
    cfg_mgr.patch({"repo": {"default_branch": "trunk"}}, base_hash=cfg_mgr.get().base_hash)
    repo = LocalGitRepoStore(data_dir / "repo.git", default_branch="trunk")
    _seed_trunk_widget_repo(repo)

    state = SqlStateStore("sqlite:///:memory:", run_migrations=True)
    events = FakeEventTransport()
    audit = AuditService(state, clock=clk)
    pause = OperationalPauseService(
        state_path=data_dir / "state" / "pause.json", hooks=PauseHooks(clock=clk)
    )
    policies = PolicyService(
        state=state,
        config_provider=cfg_mgr.current_config,
        hooks=PolicyServiceHooks(audit=audit, clock=clk),
    )
    agents = AgentService(state=state, config_provider=cfg_mgr.current_config)
    work_board = WorkBoardService(state=state, transport=events)
    timers = TimerScheduler(state=state, transport=events, pause_guard=pause)
    ledger = LedgerService(state=state, config_provider=cfg_mgr.current_config)

    def _view_upstream(_req: httpx.Request) -> httpx.Response:
        view_fetch_hits["count"] += 1
        return httpx.Response(200, json={"items": [{"label": "Queue", "value": 7}]})

    loaded = discover_connector_plugins()
    connectors = ConnectorService(
        state=state,
        secrets=EnvSecretStore(environ={}),
        transport=events,
        adapters=loaded.adapters,
        hooks=ConnectorServiceHooks(
            audit=audit,
            clock=clk,
            pause_guard=pause,
            policies=policies,
            repo=repo,
            config_provider=cfg_mgr.current_config,
            budget_status_provider=lambda: {"daily_spend_usd": 1.25, "paused": False},
            dns_resolver=lambda _h, _p: ["93.184.216.34"],
            http_transport=httpx.MockTransport(_view_upstream),
        ),
    )
    connectors.register_connector(
        RegisterConnectorInput(
            name="demo_svc",
            adapter_type="http_webhook",
            ledger_authority="none",
            config={
                "base_url": "https://api.example.com",
                "views": {"summary": {"title": "Summary", "layout": "metrics", "url": "/summary"}},
            },
            call_policy={"allowed_hosts": ["api.example.com"]},
        )
    )
    _hire_view_test_agents(policies, agents)
    catalog = build_core_action_catalog(
        CoreCatalogDeps(
            state=state,
            config_provider=cfg_mgr.current_config,
            repo=repo,
            pause=pause,
            policies=policies,
            agents=agents,
            work_board=work_board,
            timers=timers,
            ledger=ledger,
            transport=events,
        )
    )
    gateway = ActionGateway(
        catalog=catalog, policies=policies, pause=pause, connector_bridge=connectors
    )
    admin_handler = CompanyAdminHandler(
        AdminHandlerDeps(
            config_mgr=cfg_mgr,
            state=state,
            repo=repo,
            pause=pause,
            connectors=connectors,
            bootstrap_deps=BootstrapDeps(
                state=state,
                repo=repo,
                policies=policies,
                agents=agents,
                work_board=work_board,
                timers=timers,
                audit=audit,
                config_provider=cfg_mgr.current_config,
                clock=clk,
            ),
            transport=events,
            audit=audit,
            clock=clk,
        )
    )
    admin_prod = CompanyAdminProductionOps(
        AdminProductionDeps(
            state=state,
            repo=repo,
            config_mgr=cfg_mgr,
            pause=pause,
            work_board=work_board,
            connectors=connectors,
            transport=events,
            audit=audit,
            budget_status_provider=lambda: {"daily_spend_usd": 1.25, "paused": False},
            clock=clk,
        )
    )
    app = create_admin_ingress_app(
        AdminIngressDeps(
            admin=admin_handler,
            admin_ops=admin_handler,
            admin_prod=admin_prod,
            connector_admin=admin_handler,
            dispatcher=gateway,
            webhook_ingress=connectors,
        )
    )
    return state, repo, connectors, gateway, app


@pytest.mark.asyncio
async def test_plane1_app_view_registry_default_branch_iam_metrics_and_admin_endpoints(
    tmp_path: pathlib.Path,
) -> None:
    """Plane 1 AppViewRegistry uses default_branch, enforces IAM & serves /v1/admin/views."""
    assert not (REPO_ROOT / "apps" / "client" / "src" / "connectors" / "repoWidgets.ts").exists()
    assert clamp_widget_refresh_seconds(1) == 5
    assert clamp_widget_refresh_seconds(99_999) == 3600
    assert clamp_widget_refresh_seconds(0) is None
    assert clamp_widget_refresh_seconds(True) is None
    bad_summary, bad_blocks = parse_company_widget_manifest("company/widgets/bad.json", b"{bad")
    assert bad_summary.parse_error is not None and bad_blocks == ()

    clk = _FakeClock()
    view_fetch_hits = {"count": 0}
    state, repo, connectors, gateway, app = _build_app_views_test_stack(
        tmp_path, clk, view_fetch_hits
    )
    try:
        listed = (
            await gateway.call_action(ActionCallRequest("agent:restricted", "view.list", {}))
        ).data
        assert listed["branch"] == "trunk"
        by_id = {v["id"]: v for v in listed["views"]}
        assert by_id["ops-overview"]["refresh_seconds"] == 5
        assert by_id["broken"]["parse_error"] is not None
        assert by_id["bad-metric"]["refresh_seconds"] == 3600
        assert "secret_dump" in (by_id["bad-metric"]["parse_error"] or "")

        denied = (
            await gateway.call_action(
                ActionCallRequest("agent:restricted", "view.render", {"view_id": "ops-overview"})
            )
        ).data
        assert denied["trust"] == "untrusted_external" and denied["sources"] == [
            "connector:demo_svc"
        ]
        blocks = {b["id"]: b for b in denied["result"]["blocks"]}
        assert (
            blocks["ext_kpis"]["error_code"] == "policy_denied"
            and blocks["ext_kpis"]["data"] is None
        )
        assert view_fetch_hits["count"] == 0
        assert blocks["items_arr"]["data"] == {"items": [{"id": 1, "name": "Alpha"}]}
        assert "All systems nominal" in blocks["brief_md"]["data"]["markdown"]
        assert blocks["m_scorecard"]["data"]["scope"] == "company"
        assert blocks["m_budget"]["data"]["daily_spend_usd"] == 1.25
        assert (
            blocks["m_work"]["data"]["total"] == 0
            and blocks["m_ready"]["data"]["mode"] == "baseline"
        )

        ok = (
            await gateway.call_action(
                ActionCallRequest("agent:authorized", "view.render", {"view_id": "ops-overview"})
            )
        ).data
        assert ok["trust"] == "untrusted_external" and ok["truncated"] is False
        assert {b["id"]: b for b in ok["result"]["blocks"]}["ext_kpis"]["data"] == {
            "items": [{"label": "Queue", "value": 7}]
        }
        assert view_fetch_hits["count"] == 1

        with TestClient(app) as client:
            assert client.get("/v1/admin/views").json()["branch"] == "trunk"
            board_render = client.get("/v1/admin/views/ops-overview/render")
            assert board_render.status_code == 200
            # Board endpoint returns clean unframed DTO directly.
            assert "blocks" in board_render.json() and "trust" not in board_render.json()
            assert view_fetch_hits["count"] == 1
            assert client.get("/v1/admin/views/ops-overview/render?refresh=true").status_code == 200
            assert view_fetch_hits["count"] == 2
            repo.write_file(
                RepoWriteRequest(
                    path="company/widgets/traversal.json",
                    content=json.dumps(
                        {
                            "id": "trav",
                            "title": "Traversal",
                            "blocks": [
                                {
                                    "id": "b1",
                                    "title": "Bad",
                                    "layout": "json",
                                    "source": {"kind": "repo_file", "path": "../secrets.json"},
                                }
                            ],
                        }
                    ).encode("utf-8"),
                    message="add traversal widget",
                    branch="trunk",
                )
            )
            trav = next(
                v for v in client.get("/v1/admin/views").json()["views"] if v["id"] == "trav"
            )
            assert trav["parse_error"] is not None and trav["blocks"] == []
            for bad_fmt in ({"nested": 1}, ["json"]):
                bad_summary, bad_blocks = parse_company_widget_manifest(
                    "company/widgets/bad_fmt.json",
                    json.dumps(
                        {
                            "id": "bad-fmt",
                            "blocks": [
                                {
                                    "id": "b1",
                                    "layout": "json",
                                    "source": {
                                        "kind": "repo_file",
                                        "path": "company/brief.md",
                                        "format": bad_fmt,
                                    },
                                }
                            ],
                        }
                    ).encode("utf-8"),
                )
                assert bad_summary.parse_error is not None and bad_blocks == ()
    finally:
        await connectors.aclose()
        state.close()


@pytest.mark.asyncio
async def test_core_metric_scorecard_and_nested_budget_snapshot_projection(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """scorecard/budget/work_summary metrics & resource-scoped view.render discovery work."""
    from sourdough.company.connectors import app_views as app_views_mod
    from sourdough.company.connectors.app_views import AppViewRegistry, AppViewRegistryDeps
    from sourdough.company.connectors.discovery import build_connector_action_candidates
    from sourdough.company.governance import (
        ActionCandidate,
        BindPolicyInput,
        PolicyService,
        PolicyServiceHooks,
    )
    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.errors import NotFoundError

    clk = _FakeClock()
    state = SqlStateStore.from_data_dir(tmp_path / "state")
    repo = LocalGitRepoStore(tmp_path / "repo.git", default_branch="main")
    repo.ensure_repo(
        initial_files={
            "company/widgets/metrics.json": json.dumps(
                {
                    "version": 1,
                    "id": "company-metrics",
                    "title": "Company Metrics",
                    "blocks": [
                        {
                            "id": "sc",
                            "title": "Scorecard",
                            "layout": "metrics",
                            "source": {"kind": "core_metric", "metric": "scorecard"},
                        },
                        {
                            "id": "bg",
                            "title": "Budgets",
                            "layout": "metrics",
                            "source": {"kind": "core_metric", "metric": "budget_status"},
                        },
                        {
                            "id": "wk",
                            "title": "Work",
                            "layout": "metrics",
                            "source": {"kind": "core_metric", "metric": "work_summary"},
                        },
                    ],
                }
            ).encode("utf-8"),
        }
    )
    now = clk.now_ns()
    with state.begin_write() as uow:
        uow.agents.insert(
            AgentRecord(
                agent_id="worker",
                name="Worker",
                role="Engineer",
                agent_dir="agents/worker",
                mission="Ship",
                adapter="acp",
                provider="openai_codex",
                execution_profile_ref="default",
                fencing_token=1,
                status="active",
                created_at_ns=now,
            )
        )
        uow.scheduler.insert_shift(ShiftRecord("sh-1", "worker", 1, "{}", "running", now - 1000))
        uow.scheduler.finish_shift("sh-1", status="succeeded", finished_at_ns=now - 500)
        uow.collab.create_work_item(
            WorkItemRecord(
                work_id="wk-1",
                title="Done task",
                description="d",
                kind="work",
                status="done",
                priority=2,
                version=1,
                links_json="[]",
                created_by="board:owner",
                assignee_id="worker",
                created_at_ns=now - 1000,
                updated_at_ns=now - 500,
                completed_at_ns=now - 500,
            )
        )
        uow.commit()

    def _missing_conn(name: str) -> Any:
        raise NotFoundError(name)

    async def _no_fetch(*_args: object, **_kwargs: object) -> dict[str, Any]:
        return {}

    registry = AppViewRegistry(
        AppViewRegistryDeps(
            repo=repo,
            state=state,
            config_provider=RuntimeConfig,
            get_connector=_missing_conn,
            fetch_connector_view=_no_fetch,
            budget_status_provider=lambda: {
                "enabled": True,
                "day_start_ns": 100,
                "resets_at_ns": 200,
                "company": {
                    "usd_used_minor": 12_500_000,
                    "usd_limit_minor": 50_000_000,
                    "tokens_used": 42_000,
                    "tokens_limit": 200_000,
                },
                "by_agent": [{"agent_id": "worker"}],
            },
            clock=clk,
        )
    )
    try:
        rendered = await registry.render_view("company-metrics", actor_id="board:owner")
        by_id = {b.id: b.data for b in rendered.blocks}
        sc_items = {it["label"]: it["value"] for it in by_id["sc"]["items"]}  # type: ignore[index]
        assert sc_items["Total Shifts"] == 1 and sc_items["Work Completed"] == 1
        bg_items = {it["label"]: it["value"] for it in by_id["bg"]["items"]}  # type: ignore[index]
        assert bg_items["USD Used (Minor)"] == 12_500_000
        assert bg_items["USD Limit (Minor)"] == 50_000_000
        assert bg_items["Tokens Used"] == 42_000 and bg_items["Tokens Limit"] == 200_000
        assert bg_items["Active Agents"] == 1
        assert by_id["wk"]["coverage"]["status"] == "complete"  # type: ignore[index]

        # Hitting _WORK_SUMMARY_QUERY_LIMIT marks coverage partial and labels Total Work sampled.
        monkeypatch.setattr(app_views_mod, "_WORK_SUMMARY_QUERY_LIMIT", 1)
        sampled = await registry.render_view("company-metrics", actor_id="board:owner")
        wk_data = {b.id: b.data for b in sampled.blocks}["wk"]
        assert wk_data is not None and wk_data["coverage"]["status"] == "partial"
        wk_items = {it["label"]: it["value"] for it in wk_data["items"]}
        assert wk_items["Total Work (Sampled)"] == 1 and wk_items["Coverage"] == "partial"

        # Narrow resource_pattern='view:ops' grant still discovers view.render during partial eval.
        policies = PolicyService(
            state=state, config_provider=RuntimeConfig, hooks=PolicyServiceHooks(clock=clk)
        )
        pol = policies.upsert_policy(
            name="view-ops-only",
            description="Only view:ops",
            statements=[
                PolicyStatementRecord(
                    statement_id="s-ops",
                    policy_id="p-ops",
                    effect="allow",
                    action_pattern="view.render",
                    resource_pattern="view:ops",
                    condition_json="{}",
                )
            ],
            actor_id="board:owner",
        )
        policies.bind_policy(
            BindPolicyInput(
                subject_id="agent:worker",
                policy_id=pol.policy_id,
                binding_kind="grant",
                resource_scope="view:ops",
                actor_id="board:owner",
            )
        )
        cands = build_connector_action_candidates(
            (), hydrate_actions=lambda _r: (), app_views_enabled=True
        )
        vr_desc, vr_res, vr_ctx = next(c for c in cands if c[0].name == "view.render")
        assert vr_res is None
        allowed = policies.filter_authorized_candidates(
            "agent:worker",
            [ActionCandidate(action=vr_desc.name, resource=vr_res, context=vr_ctx)],
        )
        assert [c.action for c in allowed] == ["view.render"]
    finally:
        state.close()
