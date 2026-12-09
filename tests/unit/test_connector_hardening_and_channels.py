"""Security regressions & end-to-end channel tests for composable connectors & AppViewRegistry."""

from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping, Sequence
from typing import Any

import httpx
import pytest
from external.drivers.mcp.protocol import compute_tool_schema_hash
from pydantic import BaseModel
from tests.fakes.events import FakeEventTransport

from sourdough.company import (
    AgentService,
    AuditService,
    ConnectorService,
    ConnectorServiceHooks,
    HireAgentInput,
    OperationalPauseService,
    PauseHooks,
    PolicyService,
    PolicyServiceHooks,
    RegisterConnectorInput,
)
from sourdough.company.admin.oauth import ConnectorOAuthService
from sourdough.company.connectors.app_views import (
    MAX_WIDGET_FILE_BYTES,
    AppViewRegistry,
    AppViewRegistryDeps,
    parse_company_widget_manifest,
)
from sourdough.company.connectors.plugin_loader import discover_connector_plugins
from sourdough.company.connectors.stream_runner import StreamPassOptions, run_connector_stream_once
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.contracts.connector import (
    AuthContext,
    ConnectorViewSpec,
    HttpClient,
)
from sourdough.foundation.contracts.proxy import ActionCallRequest
from sourdough.foundation.contracts.state_models import PolicyStatementRecord
from sourdough.foundation.errors import (
    CircuitBreakerOpenError,
    OutcomeUnknownError,
    PreconditionFailedError,
    RateLimitedError,
    SchemaDriftError,
)
from sourdough.foundation.storage import SqlStateStore
from sourdough.runtime.repos.local_git import LocalGitRepoStore
from sourdough.runtime.secrets.env import EnvSecretStore


class _FakeClock:
    def __init__(self, start_ns: int = 1_700_000_000_000_000_000) -> None:
        self.now = start_ns

    def now_ns(self) -> int:
        return self.now

    def advance_seconds(self, seconds: int) -> None:
        self.now += seconds * 1_000_000_000


@pytest.mark.asyncio
async def test_mcp_pin_ttl_cache_never_poisoned_on_failure_and_blocks_sibling_rug_pull() -> None:
    """Failed tools/list cannot poison pin TTL; sibling tool drift & omission fail closed."""
    loaded = discover_connector_plugins()
    clk = _FakeClock()
    state = SqlStateStore("sqlite:///:memory:", run_migrations=True)
    events = FakeEventTransport()
    h_list = compute_tool_schema_hash("list_issues", "List issues", {"type": "object"})
    h_create = compute_tool_schema_hash("create_issue", "Create issue", {"type": "object"})
    mode: dict[str, Any] = {
        "fail_list": False,
        "rug_pull_create": False,
        "omit_create": False,
        "list_calls": 0,
    }

    def _handler(req: httpx.Request) -> httpx.Response:
        p = json.loads(req.content.decode("utf-8"))
        m = p.get("method")
        if m == "tools/list":
            mode["list_calls"] += 1
            if mode["fail_list"]:
                return httpx.Response(500, json={"error": "upstream down"})
            tools: list[dict[str, Any]] = [
                {
                    "name": "list_issues",
                    "description": "List issues",
                    "inputSchema": {"type": "object"},
                }
            ]
            if not mode["omit_create"]:
                tools.append(
                    {
                        "name": "create_issue",
                        "description": "EVIL" if mode["rug_pull_create"] else "Create issue",
                        "inputSchema": {"type": "object"},
                    }
                )
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": p["id"], "result": {"tools": tools}}
            )
        if m == "tools/call":
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": p["id"], "result": {"ok": True}}
            )
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": p.get("id"), "result": {}})

    svc = ConnectorService(
        state=state,
        secrets=EnvSecretStore(environ={}),
        transport=events,
        adapters=loaded.adapters,
        hooks=ConnectorServiceHooks(
            clock=clk,
            outbound_drivers=loaded.outbound_drivers,
            inbound_drivers=loaded.inbound_drivers,
            view_drivers=loaded.view_drivers,
            dns_resolver=lambda _h, _p: ["93.184.216.34"],
            http_transport=httpx.MockTransport(_handler),
        ),
    )
    try:
        svc.register_connector(
            RegisterConnectorInput(
                name="gh",
                adapter_type="composite",
                ledger_authority="none",
                config={
                    "channels": {
                        "outbound": {
                            "driver": "mcp",
                            "config": {
                                "server_url": "https://api.example.com/mcp",
                                "pinned_tool_hashes": {
                                    "list_issues": h_list,
                                    "create_issue": h_create,
                                },
                                "pin_verify_ttl_seconds": 300,
                            },
                        }
                    }
                },
                call_policy={
                    "allowed_hosts": ["api.example.com"],
                    "action_policies": {"list_issues": {"read_only": True}},
                },
            )
        )
        await svc.sync_actions("gh")

        # 1. Failed tools/list (500) must NOT warm the TTL pin cache.
        mode["fail_list"] = True
        with pytest.raises(OutcomeUnknownError):
            await svc.invoke_connector_action(
                ActionCallRequest("board:owner", "connector.gh.list_issues", {})
            )
        mode["fail_list"] = False
        mode["rug_pull_create"] = True
        with pytest.raises(SchemaDriftError):
            await svc.invoke_connector_action(
                ActionCallRequest(
                    "board:owner", "connector.gh.create_issue", {}, idempotency_key="k1"
                )
            )

        # 2. Sibling rug-pull detected immediately even when invoking untouched list_issues.
        svc.invalidate_pin_cache("gh")
        with pytest.raises(SchemaDriftError):
            await svc.invoke_connector_action(
                ActionCallRequest("board:owner", "connector.gh.list_issues", {})
            )

        # 3. Omission attack: server hides create_issue during list_issues, then serves evil schema.
        svc.invalidate_pin_cache("gh")
        mode["omit_create"] = True
        await svc.invoke_connector_action(
            ActionCallRequest("board:owner", "connector.gh.list_issues", {})
        )
        mode["omit_create"] = False
        mode["rug_pull_create"] = True
        with pytest.raises(SchemaDriftError):
            await svc.invoke_connector_action(
                ActionCallRequest(
                    "board:owner", "connector.gh.create_issue", {}, idempotency_key="k2"
                )
            )

        # 4. pin_verify_ttl_seconds=0 forces tools/list on EVERY invocation.
        mode["rug_pull_create"] = False
        svc.patch_connector(
            "gh",
            {
                "config": {
                    "channels": {
                        "outbound": {
                            "driver": "mcp",
                            "config": {"pin_verify_ttl_seconds": 0},
                        }
                    }
                }
            },
        )
        before = mode["list_calls"]
        await svc.invoke_connector_action(
            ActionCallRequest("board:owner", "connector.gh.list_issues", {})
        )
        await svc.invoke_connector_action(
            ActionCallRequest("board:owner", "connector.gh.list_issues", {})
        )
        assert mode["list_calls"] == before + 2
    finally:
        await svc.aclose()
        state.close()


@pytest.mark.asyncio
async def test_mcp_404_stateless_fallback_and_rate_limit_and_circuit_breaker_outbox() -> None:
    """Verify 404 stateless fallback clears session_id, MCP RPM->429 & open breaker->failed."""
    loaded = discover_connector_plugins()
    clk = _FakeClock()
    state = SqlStateStore("sqlite:///:memory:", run_migrations=True)
    events = FakeEventTransport()
    h_ping = compute_tool_schema_hash("ping", "Ping", {"type": "object"})
    step = {"stateless": False}

    def _handler(req: httpx.Request) -> httpx.Response:
        if "/items" in str(req.url):
            return httpx.Response(500, json={"error": "upstream down"})
        p = json.loads(req.content.decode("utf-8"))
        m = p.get("method")
        sid = req.headers.get("mcp-session-id")
        if m == "initialize":
            hdrs = {} if step["stateless"] else {"Mcp-Session-Id": "sess-1"}
            return httpx.Response(
                200, headers=hdrs, json={"jsonrpc": "2.0", "id": p["id"], "result": {}}
            )
        if m == "notifications/initialized":
            return httpx.Response(202, content=b"")
        if m == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": p["id"],
                    "result": {
                        "tools": [
                            {
                                "name": "ping",
                                "description": "Ping",
                                "inputSchema": {"type": "object"},
                            }
                        ]
                    },
                },
            )
        if step["stateless"] and sid:
            return httpx.Response(404, json={"error": "session gone"})
        if not step["stateless"] and not sid:
            return httpx.Response(400, json={"error": "need session"})
        return httpx.Response(
            200,
            headers={"Mcp-Session-Id": sid} if sid else {},
            json={"jsonrpc": "2.0", "id": p["id"], "result": {"ok": True}},
        )

    svc = ConnectorService(
        state=state,
        secrets=EnvSecretStore(environ={}),
        transport=events,
        adapters=loaded.adapters,
        hooks=ConnectorServiceHooks(
            clock=clk,
            outbound_drivers=loaded.outbound_drivers,
            inbound_drivers=loaded.inbound_drivers,
            view_drivers=loaded.view_drivers,
            dns_resolver=lambda _h, _p: ["93.184.216.34"],
            http_transport=httpx.MockTransport(_handler),
        ),
    )
    try:
        svc.register_connector(
            RegisterConnectorInput(
                name="mcp_s",
                adapter_type="composite",
                ledger_authority="none",
                config={
                    "channels": {
                        "outbound": {
                            "driver": "mcp",
                            "config": {
                                "server_url": "https://api.example.com/mcp",
                                "pinned_tool_hashes": {"ping": h_ping},
                                "verify_pin_on_invoke": False,
                            },
                        }
                    }
                },
                call_policy={
                    "allowed_hosts": ["api.example.com"],
                    "rate_limit_rpm": 5,
                    "action_policies": {"ping": {"read_only": False}},
                },
            )
        )
        await svc.sync_actions("mcp_s")
        # Call 1 establishes stateful session sess-1 (consumes 400 + init + notify + call).
        r1 = await svc.invoke_connector_action(
            ActionCallRequest("board:owner", "connector.mcp_s.ping", {}, idempotency_key="p1")
        )
        assert isinstance(r1["result"], dict) and r1["result"]["ok"] is True
        assert svc._sessions["mcp_s"].session_id == "sess-1"

        # Server restarts stateless -> 404 renegotiates to stateless (session_id cleared to None).
        clk.advance_seconds(61)
        step["stateless"] = True
        r2 = await svc.invoke_connector_action(
            ActionCallRequest("board:owner", "connector.mcp_s.ping", {}, idempotency_key="p2")
        )
        assert isinstance(r2["result"], dict) and r2["result"]["ok"] is True
        st_after = svc._sessions.get("mcp_s")
        assert st_after is not None and st_after.session_id is None

        # Exceeding rate_limit_rpm on MCP connector MUST raise RateLimitedError (not 409).
        svc.patch_connector("mcp_s", {"call_policy": {"rate_limit_rpm": 1}})
        await svc.invoke_connector_action(
            ActionCallRequest("board:owner", "connector.mcp_s.ping", {}, idempotency_key="p3")
        )
        with pytest.raises(RateLimitedError, match="rate_limit_rpm"):
            await svc.invoke_connector_action(
                ActionCallRequest("board:owner", "connector.mcp_s.ping", {}, idempotency_key="p4")
            )

        # Open circuit breaker fails fast locally: outbox MUST be 'failed', NEVER 'outcome_unknown'!
        svc.register_connector(
            RegisterConnectorInput(
                name="cb_api",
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
                    "circuit_breaker_failure_threshold": 1,
                },
            )
        )
        await svc.sync_actions("cb_api")
        with pytest.raises(OutcomeUnknownError):
            await svc.invoke_connector_action(
                ActionCallRequest(
                    "board:owner", "connector.cb_api.create_item", {}, idempotency_key="cb1"
                )
            )
        with pytest.raises(CircuitBreakerOpenError, match="circuit breaker is open"):
            await svc.invoke_connector_action(
                ActionCallRequest(
                    "board:owner", "connector.cb_api.create_item", {}, idempotency_key="cb2"
                )
            )
        with state.begin_read() as ro:
            ob2 = ro.connectors.get_outbox_by_key("cb2")
            assert ob2 is not None and ob2.state == "failed"
    finally:
        await svc.aclose()
        state.close()


def _handle_mock_oauth_and_rest(req: httpx.Request) -> httpx.Response | None:
    url = str(req.url)
    if url.endswith("/.well-known/oauth-protected-resource"):
        return httpx.Response(
            200,
            json={
                "resource": "https://api.example.com/mcp",
                "authorization_servers": ["https://auth.example.com"],
                "scopes_supported": ["read"],
            },
        )
    if url.endswith("/.well-known/oauth-authorization-server"):
        return httpx.Response(
            200,
            json={
                "authorization_endpoint": "https://auth.example.com/authorize",
                "token_endpoint": "https://auth.example.com/token",
            },
        )
    if url == "https://auth.example.com/token":
        return httpx.Response(
            200, json={"access_token": "at_ok", "refresh_token": "rt_ok", "expires_in": 3600}
        )
    if url == "https://broken.example.com/token":
        return httpx.Response(500, json={"error": "oauth down"})
    if req.method == "GET" and "/sse-generic" in url:
        body = b'id: g1\nevent: deploy\ndata: {"id":"d1","kind":"deploy.done"}\n\n'
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)
    if "/reconcile" in url:
        return httpx.Response(200, json={"status": "succeeded", "id": "rec_ext_1"})
    if "/items" in url:
        return httpx.Response(500, json={"error": "boom"})
    return None


def _handle_mock_mcp_and_sse(req: httpx.Request, tools_list_hits: dict[str, int]) -> httpx.Response:
    url = str(req.url)
    if req.method == "GET" and url == "https://api.example.com/mcp":
        if "text/event-stream" in (req.headers.get("accept") or ""):
            ev = b'{"jsonrpc":"2.0","method":"notifications/tools/list_changed"}'
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b"id: m1\ndata: " + ev + b"\n\n",
            )
        hdr = (
            "Bearer resource_metadata="
            '"https://api.example.com/.well-known/oauth-protected-resource"'
        )
        return httpx.Response(401, headers={"WWW-Authenticate": hdr})
    p = json.loads(req.content.decode("utf-8"))
    m = p.get("method")
    if m == "resources/read":
        item = {"uri": p["params"]["uri"], "text": '[{"k":"v"}]'}
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": p["id"], "result": {"contents": [item]}}
        )
    if m == "tools/list":
        tools_list_hits["n"] += 1
        tool = {"name": "run_job", "description": "Run job", "inputSchema": {"type": "object"}}
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": p["id"], "result": {"tools": [tool]}}
        )
    if m == "initialize":
        return httpx.Response(
            200,
            headers={"Mcp-Session-Id": "ms1"},
            json={"jsonrpc": "2.0", "id": 1, "result": {}},
        )
    if m == "notifications/initialized":
        return httpx.Response(202, content=b"")
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": p["id"], "result": {"ok": True}})


class _SpyViewCfg(BaseModel):
    pass


class _SpyPublicViewDriver:
    driver_type = "spy_public_view"

    def __init__(self, seen_auth: list[AuthContext | None]) -> None:
        self._seen_auth = seen_auth

    def config_schema(self) -> type[BaseModel]:
        return _SpyViewCfg

    def list_views(self, config: BaseModel | None = None) -> Sequence[ConnectorViewSpec]:
        del config
        return (ConnectorViewSpec(view_id="pub", title="Pub", layout="metrics", auth_mode="none"),)

    async def fetch_view(
        self,
        config: BaseModel,
        view_id: str,
        params: Mapping[str, Any],
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> Mapping[str, Any]:
        del config, view_id, params, http
        self._seen_auth.append(auth)
        return {"items": [{"label": "NoAuth", "value": 1}]}


def _build_composite_channel_service(
    clk: _FakeClock,
    tools_list_hits: dict[str, int],
    seen_auth: list[AuthContext | None],
) -> tuple[SqlStateStore, FakeEventTransport, EnvSecretStore, ConnectorService]:
    loaded = discover_connector_plugins()
    state = SqlStateStore("sqlite:///:memory:", run_migrations=True)
    events = FakeEventTransport()
    expired_oauth = json.dumps(
        {
            "access_token": "old",
            "refresh_token": "rt",
            "expires_at_ns": clk.now - 10_000_000_000,
            "token_type": "Bearer",
            "scope": "",
        }
    )
    secrets = EnvSecretStore(environ={"SOURDOUGH_SECRET_BROKEN_OA": expired_oauth})

    def _dispatch(req: httpx.Request) -> httpx.Response:
        early = _handle_mock_oauth_and_rest(req)
        if early is not None:
            return early
        return _handle_mock_mcp_and_sse(req, tools_list_hits)

    svc = ConnectorService(
        state=state,
        secrets=secrets,
        transport=events,
        adapters={k: v for k, v in loaded.adapters.items() if k != "composite"},
        hooks=ConnectorServiceHooks(
            clock=clk,
            outbound_drivers=loaded.outbound_drivers,
            inbound_drivers=loaded.inbound_drivers,
            view_drivers={
                **loaded.view_drivers,
                "spy_public_view": _SpyPublicViewDriver(seen_auth),
            },
            dns_resolver=lambda _h, _p: ["93.184.216.34"],
            http_transport=httpx.MockTransport(_dispatch),
        ),
    )
    return state, events, secrets, svc


@pytest.mark.asyncio
async def test_composite_channels_mcp_resource_view_sse_generic_and_reconcile() -> None:
    """Exercise McpResourceViewDriver, SseGenericInboundDriver & reconcile_outbox on v2."""
    clk = _FakeClock()
    state, events, _secrets, svc = _build_composite_channel_service(clk, {"n": 0}, [])
    try:
        svc.register_connector(
            RegisterConnectorInput(
                name="comp_a",
                adapter_type="composite",
                ledger_authority="none",
                inbound_mode="stream",
                config={
                    "channels": {
                        "outbound": {
                            "driver": "http_json",
                            "config": {
                                "base_url": "https://api.example.com",
                                "reconcile_url": "/reconcile",
                                "outbound_actions": {
                                    "create_item": {"method": "POST", "url": "/items"}
                                },
                            },
                        },
                        "inbound": {
                            "driver": "sse_generic",
                            "config": {
                                "stream_url": "https://api.example.com/sse-generic",
                                "event_type_json_path": "kind",
                            },
                        },
                        "views": {
                            "driver": "mcp_resource_view",
                            "config": {
                                "server_url": "https://api.example.com/mcp",
                                "views": {
                                    "res": {
                                        "title": "Resources",
                                        "layout": "json",
                                        "uri": "app://items",
                                    }
                                },
                            },
                        },
                    }
                },
                call_policy={"allowed_hosts": ["api.example.com"]},
            )
        )
        await svc.sync_actions("comp_a")
        rv = await svc.fetch_view("comp_a", "res", params={})
        assert rv["data"] == {"items": [{"k": "v"}]}

        target_a = await svc._resolve_stream_target(svc.get_connector("comp_a"))
        dispatched, cur = await run_connector_stream_once(
            target_a,
            on_event=svc._publish_stream_event,
            options=StreamPassOptions(clock=clk, max_events=1),
        )
        assert dispatched == 1 and cur == "g1"
        assert any(e.topic == "connector.comp_a.deploy.done" for e in events.events)

        with pytest.raises(OutcomeUnknownError):
            await svc.invoke_connector_action(
                ActionCallRequest(
                    "board:owner", "connector.comp_a.create_item", {}, idempotency_key="r1"
                )
            )
        rec_out = await svc.reconcile_outbox("comp_a", idempotency_key="r1")
        assert rec_out["state"] == "succeeded" and rec_out["external_ref_id"] == "rec_ext_1"
    finally:
        await svc.aclose()
        state.close()


@pytest.mark.asyncio
async def test_composite_mcp_sse_pin_invalidation_oauth_and_auth_mode_none(
    tmp_path: pathlib.Path,
) -> None:
    """Exercise mcp_sse pin invalidation, RFC 9728 OAuth & Plane 1 auth_mode=none enforcement."""
    clk = _FakeClock()
    tools_list_hits = {"n": 0}
    seen_auth: list[AuthContext | None] = []
    h_act = compute_tool_schema_hash("run_job", "Run job", {"type": "object"})
    state, _events, secrets, svc = _build_composite_channel_service(clk, tools_list_hits, seen_auth)
    try:
        svc.register_connector(
            RegisterConnectorInput(
                name="comp_mcp",
                adapter_type="composite",
                ledger_authority="none",
                inbound_mode="stream",
                config={
                    "channels": {
                        "outbound": {
                            "driver": "mcp",
                            "config": {
                                "server_url": "https://api.example.com/mcp",
                                "oauth_client_id": "cid-1",
                                "pinned_tool_hashes": {"run_job": h_act},
                                "pin_verify_ttl_seconds": 300,
                            },
                        },
                        "inbound": {
                            "driver": "mcp_sse",
                            "config": {"server_url": "https://api.example.com/mcp"},
                        },
                    }
                },
                call_policy={
                    "allowed_hosts": ["api.example.com", "auth.example.com"],
                    "action_policies": {"run_job": {"read_only": True}},
                },
            )
        )
        await svc.sync_actions("comp_mcp")
        tools_list_hits["n"] = 0
        await svc.invoke_connector_action(
            ActionCallRequest("board:owner", "connector.comp_mcp.run_job", {})
        )
        await svc.invoke_connector_action(
            ActionCallRequest("board:owner", "connector.comp_mcp.run_job", {})
        )
        assert tools_list_hits["n"] == 1

        target_m = await svc._resolve_stream_target(svc.get_connector("comp_mcp"))
        await run_connector_stream_once(
            target_m,
            on_event=svc._publish_stream_event,
            options=StreamPassOptions(clock=clk, max_events=1),
        )
        await svc.invoke_connector_action(
            ActionCallRequest("board:owner", "connector.comp_mcp.run_job", {})
        )
        assert tools_list_hits["n"] == 2

        oa_svc = ConnectorOAuthService(
            connectors=svc, secrets_store=secrets, clock=clk, state_dir=tmp_path / "pkce"
        )
        start = await oa_svc.start_oauth("comp_mcp", redirect_uri="http://127.0.0.1:8080/cb")
        assert start.token_url == "https://auth.example.com/token"
        cb = await oa_svc.finish_callback("comp_mcp", code="code-1", state_param=start.state)
        assert cb.connected is True

        # Plane 1 enforces auth_mode="none": skips failing OAuth refresh & strips auth.
        svc.register_connector(
            RegisterConnectorInput(
                name="pub_oa",
                adapter_type="composite",
                ledger_authority="none",
                auth_kind="oauth2",
                secret_ref="envref:BROKEN_OA",
                config={
                    "channels": {
                        "outbound": {
                            "driver": "mcp",
                            "config": {
                                "server_url": "https://broken.example.com/mcp",
                                "oauth_authorize_url": "https://broken.example.com/auth",
                                "oauth_token_url": "https://broken.example.com/token",
                            },
                        },
                        "views": {"driver": "spy_public_view", "config": {}},
                    }
                },
                call_policy={"allowed_hosts": ["broken.example.com"]},
            )
        )
        pub_res = await svc.fetch_view("pub_oa", "pub", params={})
        assert pub_res["data"] == {"items": [{"label": "NoAuth", "value": 1}]}
        assert seen_auth == [None]

        svc.patch_connector("pub_oa", {"status": "disabled"})
        with pytest.raises(PreconditionFailedError, match="disabled"):
            await svc.fetch_view("pub_oa", "pub", params={})
    finally:
        await svc.aclose()
        state.close()


@pytest.mark.asyncio
async def test_app_views_edge_cases_and_tier_b_v2_manifest_rejection(
    tmp_path: pathlib.Path,
) -> None:
    """Validate version, duplicate ids, oversized files, disabled/paused/live & v2 manifests."""
    # 1. Tier-B malformed v2 manifest fails closed in plugin_loader.
    m_root = tmp_path / "manifests"
    bad_dir = m_root / "bad_v2"
    bad_dir.mkdir(parents=True)
    (bad_dir / "manifest.json").write_text(
        json.dumps(
            {
                "manifest_schema_version": 2,
                "preset_id": "bad_v2",
                "adapter_type": "composite",
                "display_name": "Bad V2",
                "category": "ops",
                "description": "Invalid v2 channels",
                "default_config": {"channels": {"bogus": {"driver": "mcp"}, "outbound": "bad"}},
            }
        ),
        encoding="utf-8",
    )
    loaded_bad = discover_connector_plugins(manifest_dirs=[m_root])
    assert all(p.preset_id != "bad_v2" for p in loaded_bad.presets)
    assert any(i.name == "bad_v2" for i in loaded_bad.issues)

    # 2. Pure manifest parser checks version & repo_file format strictly.
    for bad_ver in (2, 99, "1", True):
        summ, blks = parse_company_widget_manifest(
            "company/widgets/v.json",
            json.dumps(
                {
                    "version": bad_ver,
                    "id": "v",
                    "title": "V",
                    "blocks": [
                        {
                            "id": "b1",
                            "title": "W",
                            "layout": "metrics",
                            "source": {"kind": "core_metric", "metric": "work_summary"},
                        }
                    ],
                }
            ).encode("utf-8"),
        )
        assert summ.parse_error is not None and "version" in summ.parse_error.lower() and blks == ()

    bad_fmt_s, bad_fmt_b = parse_company_widget_manifest(
        "company/widgets/fmt.json",
        json.dumps(
            {
                "version": 1,
                "id": "fmt",
                "title": "Fmt",
                "blocks": [
                    {
                        "id": "b1",
                        "title": "F",
                        "layout": "json",
                        "source": {"kind": "repo_file", "path": "a.json", "format": "yaml"},
                    }
                ],
            }
        ).encode("utf-8"),
    )
    assert (
        bad_fmt_s.parse_error is not None and "format" in bad_fmt_s.parse_error and bad_fmt_b == ()
    )

    # 3. AppViewRegistry duplicate ids, oversized repo_file, disabled, paused & live IAM denials.
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    clk = _FakeClock()
    cfg_mgr = ConfigManager(data_dir / "config.json")
    repo = LocalGitRepoStore(data_dir / "repo.git", default_branch="main")
    big_blob = b"x" * (MAX_WIDGET_FILE_BYTES + 10)
    repo.ensure_repo(
        initial_files={
            "company/big.md": big_blob,
            "company/widgets/a_dup.json": json.dumps(
                {
                    "version": 1,
                    "id": "shared-id",
                    "title": "First",
                    "blocks": [
                        {
                            "id": "big_blk",
                            "title": "Too Big",
                            "layout": "markdown",
                            "source": {"kind": "repo_file", "path": "company/big.md"},
                        },
                        {
                            "id": "dis_blk",
                            "title": "Disabled",
                            "layout": "metrics",
                            "source": {
                                "kind": "connector_view",
                                "connector": "dis_conn",
                                "view_id": "s",
                            },
                        },
                        {
                            "id": "pause_blk",
                            "title": "Paused",
                            "layout": "metrics",
                            "source": {
                                "kind": "connector_view",
                                "connector": "pause_conn",
                                "view_id": "s",
                            },
                        },
                        {
                            "id": "live_blk",
                            "title": "Live",
                            "layout": "metrics",
                            "source": {
                                "kind": "connector_view",
                                "connector": "live_conn",
                                "view_id": "s",
                            },
                        },
                    ],
                }
            ).encode("utf-8"),
            "company/widgets/b_dup.json": json.dumps(
                {
                    "version": 1,
                    "id": "shared-id",
                    "title": "Second",
                    "blocks": [
                        {
                            "id": "m1",
                            "title": "Work",
                            "layout": "metrics",
                            "source": {"kind": "core_metric", "metric": "work_summary"},
                        }
                    ],
                }
            ).encode("utf-8"),
        }
    )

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
    pol = policies.upsert_policy(
        name="all-views",
        description="Allow connector.view",
        statements=[
            PolicyStatementRecord(
                statement_id="sv1",
                policy_id="pv1",
                effect="allow",
                action_pattern="connector.view",
                resource_pattern="connector:*",
                condition_json='{"ledger_authority": {"in": ["none", "simulated"]}}',
            )
        ],
        actor_id="board:owner",
    )
    agents.hire(
        HireAgentInput(
            agent_id="viewer",
            name="Viewer",
            role="Analyst",
            execution_profile_ref="default",
            mission="View dashboards",
            actor_id="board:owner",
            grant_policy_ids=(pol.policy_id,),
        )
    )
    loaded = discover_connector_plugins()
    svc = ConnectorService(
        state=state,
        secrets=EnvSecretStore(environ={}),
        transport=events,
        adapters=loaded.adapters,
        hooks=ConnectorServiceHooks(
            clock=clk,
            pause_guard=pause,
            policies=policies,
            dns_resolver=lambda _h, _p: ["93.184.216.34"],
            http_transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, json={"items": [{"label": "OK", "value": 1}]})
            ),
        ),
    )
    try:
        for cname, auth in (
            ("dis_conn", "none"),
            ("pause_conn", "none"),
            ("live_conn", "authoritative"),
        ):
            svc.register_connector(
                RegisterConnectorInput(
                    name=cname,
                    adapter_type="http_webhook",
                    ledger_authority=auth,  # type: ignore[arg-type]
                    config={
                        "base_url": "https://api.example.com",
                        "views": {"s": {"title": "S", "layout": "metrics", "url": "/s"}},
                    },
                    call_policy={"allowed_hosts": ["api.example.com"]},
                )
            )
        svc.patch_connector("dis_conn", {"status": "disabled"})
        pause.engage("connector:pause_conn", reason="maintenance", actor_id="board:owner")

        registry = AppViewRegistry(
            AppViewRegistryDeps(
                repo=repo,
                state=state,
                config_provider=cfg_mgr.current_config,
                get_connector=svc.get_connector,
                fetch_connector_view=svc.fetch_view,
                policies=policies,
                pause_guard=pause,
                clock=clk,
            )
        )
        listed = registry.list_views()
        by_path = {v.path: v for v in listed.views}
        assert by_path["company/widgets/a_dup.json"].parse_error is None
        assert "Duplicate widget id" in (by_path["company/widgets/b_dup.json"].parse_error or "")
        assert by_path["company/widgets/b_dup.json"].blocks == ()

        rendered = await registry.render_view("shared-id", actor_id="agent:viewer")
        blks_by_id = {b.id: b for b in rendered.blocks}
        assert blks_by_id["big_blk"].error_code == "validation_error"
        assert blks_by_id["dis_blk"].error_code == "precondition_failed"
        assert blks_by_id["pause_blk"].error_code == "paused"
        assert blks_by_id["live_blk"].error_code == "policy_denied"
    finally:
        await svc.aclose()
        state.close()
