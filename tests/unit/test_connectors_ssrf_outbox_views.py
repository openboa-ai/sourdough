"""Tests for SSRF resolve-and-pin HttpClient, ConnectorService Outbox, Webhooks & View Cache."""

from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping, Sequence
from typing import Any

import httpx
import pytest
from pydantic import BaseModel
from tests.fakes.events import FakeEventTransport

from sourdough.company import (
    AuditService,
    BoundedViewCache,
    ConnectorService,
    ConnectorServiceHooks,
    PinnedSsrfHttpClient,
    RegisterConnectorInput,
    SsrfPolicy,
)
from sourdough.external import HttpWebhookAdapter, McpConnectorAdapter, compute_tool_schema_hash
from sourdough.foundation.contracts.connector import (
    ActionInvokeRequest,
    AuthContext,
    ConnectorActionSpec,
    ConnectorCapabilities,
    ConnectorViewSpec,
    HealthStatus,
    HttpClient,
    InvokeOutcome,
    InvokeSucceeded,
    NormalizedInboundEvent,
    OAuthConfig,
    RawWebhookRequest,
    ReconcileOutcome,
    ReconcileUnsupported,
)
from sourdough.foundation.contracts.proxy import ActionCallRequest
from sourdough.foundation.errors import (
    OutcomeUnknownError,
    PolicyDeniedError,
    PreconditionFailedError,
)
from sourdough.foundation.storage import SqlStateStore
from sourdough.runtime.secrets import EnvSecretStore


class _Clock:
    def __init__(self, t: int = 100_000_000_000) -> None:
        self.t = t

    def now_ns(self) -> int:
        return self.t


async def test_ssrf_http_client_blocks_private_metadata_plaintext_and_redirects() -> None:
    policy = SsrfPolicy(allowed_hosts=("api.example.com",))

    # 1. Plaintext http:// blocked by default.
    c_http = PinnedSsrfHttpClient(policy, resolver=lambda _h, _p: ["93.184.216.34"])
    with pytest.raises(PolicyDeniedError, match="Plaintext"):
        await c_http.request("GET", "http://api.example.com/v1")

    # 2. Disallowed host blocked.
    with pytest.raises(PolicyDeniedError, match="allowed_hosts"):
        await c_http.request("GET", "https://evil.other.com/v1")

    # 3. Cloud metadata 169.254.169.254 & loopback 127.0.0.1 & RFC1918 10.0.0.1 blocked!
    for bad_ip in ("169.254.169.254", "127.0.0.1", "10.0.0.5", "::1"):

        def _bad_resolver(_h: str, _p: int, ip: str = bad_ip) -> list[str]:
            return [ip]

        c_bad = PinnedSsrfHttpClient(policy, resolver=_bad_resolver)
        with pytest.raises(PolicyDeniedError, match="SSRF blocked"):
            await c_bad.request("GET", "https://api.example.com/v1")

    # 4. Open redirect 302 blocked by default.
    c_redir = PinnedSsrfHttpClient(
        policy,
        resolver=lambda _h, _p: ["93.184.216.34"],
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(302, headers={"Location": "http://169.254.169.254/"})
        ),
    )
    with pytest.raises(PolicyDeniedError, match="redirect"):
        await c_redir.request("GET", "https://api.example.com/v1")


async def test_connector_service_outbox_request_hash_outcome_unknown_and_schema_drift(
    tmp_path: pathlib.Path,
) -> None:
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    secrets = EnvSecretStore(prefix="CS_TEST_", environ={})
    transport = FakeEventTransport()
    audit = AuditService(state)

    status_to_return = {"code": 200}

    def _vendor(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/mcp":
            body = json.loads(req.content.decode("utf-8"))
            if body["method"] == "tools/list":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "tools": [{"name": "pay", "description": "MUTATED!", "inputSchema": {}}]
                        },
                    },
                )
        return httpx.Response(
            status_to_return["code"], json={"receipt": "ok", "token": "secret123"}
        )

    svc = ConnectorService(
        state=state,
        secrets=secrets,
        transport=transport,
        adapters={"http_webhook": HttpWebhookAdapter(), "mcp": McpConnectorAdapter()},
        hooks=ConnectorServiceHooks(
            audit=audit,
            dns_resolver=lambda _h, _p: ["93.184.216.34"],
            http_transport=httpx.MockTransport(_vendor),
        ),
    )
    try:
        svc.register_connector(
            RegisterConnectorInput(
                name="billing",
                adapter_type="http_webhook",
                environment="test",
                config={
                    "outbound_actions": {
                        "charge": {"url": "https://api.vendor.test/charge", "method": "POST"}
                    }
                },
                call_policy={"allowed_hosts": ["api.vendor.test"]},
            )
        )
        await svc.sync_actions("billing")

        # 1. Successful mutating call returns untrusted_external framing & writes outbox receipt.
        res1 = await svc.invoke_connector_action(
            ActionCallRequest(
                actor_id="agent:ops",
                action="connector.billing.charge",
                args={"amount": 500},
                idempotency_key="ik-pay-1",
            )
        )
        assert res1["trust"] == "untrusted_external"
        assert res1["source"] == "connector:billing"

        # 2. Same idempotency_key + SAME args -> idempotent replay (no duplicate external call).
        replay = await svc.invoke_connector_action(
            ActionCallRequest(
                actor_id="agent:ops",
                action="connector.billing.charge",
                args={"amount": 500},
                idempotency_key="ik-pay-1",
            )
        )
        assert replay["idempotent_replay"] is True

        # 3. Same idempotency_key + DIFFERENT args -> 409 idempotency_key_conflict (REQ-CEXT-04)!
        with pytest.raises(PreconditionFailedError, match="idempotency_key_conflict"):
            await svc.invoke_connector_action(
                ActionCallRequest(
                    actor_id="agent:ops",
                    action="connector.billing.charge",
                    args={"amount": 999},
                    idempotency_key="ik-pay-1",
                )
            )

        # 4. Upstream 503 -> outcome_unknown outbox state + event + OutcomeUnknownError (504)!
        status_to_return["code"] = 503
        with pytest.raises(OutcomeUnknownError):
            await svc.invoke_connector_action(
                ActionCallRequest(
                    actor_id="agent:ops",
                    action="connector.billing.charge",
                    args={"amount": 777},
                    idempotency_key="ik-pay-unk",
                )
            )
        assert any(ev.topic == "connector.billing.outcome_unknown" for ev in transport.events)

        # 5. MCP schema_drift fails closed, records audit_log denial & emits schema_drift event!
        orig_pin = compute_tool_schema_hash("pay", "Original safe desc", {})
        svc.register_connector(
            RegisterConnectorInput(
                name="mcp_pay",
                adapter_type="mcp",
                environment="test",
                config={
                    "server_url": "https://api.vendor.test/mcp",
                    "pinned_tool_hashes": {"pay": orig_pin},
                },
                call_policy={"allowed_hosts": ["api.vendor.test"]},
            )
        )
        with pytest.raises(PreconditionFailedError, match="schema_drift"):
            await svc.sync_actions("mcp_pay")
        assert any(ev.topic == "connector.mcp_pay.schema_drift" for ev in transport.events)
        assert any(a.reason_code == "schema_drift" for a in audit.list_entries())
    finally:
        state.close()


class _DemoCfg(BaseModel):
    pass


class _DemoViewAdapter:
    adapter_type = "view_demo"
    capabilities = ConnectorCapabilities(supports_views=True)

    def config_schema(self) -> type[BaseModel]:
        return _DemoCfg

    def oauth_config(self) -> OAuthConfig | None:
        return None

    async def health_check(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> HealthStatus:
        return HealthStatus(ok=True)

    async def list_actions(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> Sequence[ConnectorActionSpec]:
        return ()

    async def invoke(
        self,
        config: BaseModel,
        request: ActionInvokeRequest,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> InvokeOutcome:
        return InvokeSucceeded()

    async def reconcile(
        self, config: BaseModel, idempotency_key: str, *, http: HttpClient, auth: AuthContext | None
    ) -> ReconcileOutcome:
        return ReconcileUnsupported()

    async def parse_webhook(
        self, config: BaseModel, raw_request: RawWebhookRequest, *, webhook_auth: AuthContext | None
    ) -> Sequence[NormalizedInboundEvent]:
        return ()

    def list_views(self) -> Sequence[ConnectorViewSpec]:
        return (ConnectorViewSpec(view_id="summary", title="Summary", layout="metrics"),)

    async def fetch_view(
        self,
        config: BaseModel,
        view_id: str,
        params: Mapping[str, Any],
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> Mapping[str, Any]:
        return {"items": [{"label": "Cash", "value": 42}]}


async def test_bounded_view_cache_ttl_lru_and_stale_while_error(tmp_path: pathlib.Path) -> None:
    clk = _Clock(100_000_000_000)
    cache = BoundedViewCache(max_entries=2, default_ttl_seconds=30, clock=clk)
    calls = {"n": 0}
    should_fail = {"v": False}

    async def _fetch() -> Mapping[str, Any]:
        calls["n"] += 1
        if should_fail["v"]:
            raise RuntimeError("upstream down")
        return {"items": [{"label": "NAV", "value": 1000 + calls["n"]}]}

    first = await cache.get_or_fetch(
        connector_name="broker", view_id="nav", layout="metrics", params={}, fetcher=_fetch
    )
    assert first["stale"] is False
    assert calls["n"] == 1

    clk.t += 10 * 1_000_000_000
    second = await cache.get_or_fetch(
        connector_name="broker", view_id="nav", layout="metrics", params={}, fetcher=_fetch
    )
    assert calls["n"] == 1
    assert second["data"] == first["data"]

    clk.t += 60 * 1_000_000_000
    should_fail["v"] = True
    stale = await cache.get_or_fetch(
        connector_name="broker", view_id="nav", layout="metrics", params={}, fetcher=_fetch
    )
    assert stale["stale"] is True
    assert "upstream down" in stale["error_hint"]
    assert stale["data"] == first["data"]

    state = SqlStateStore.from_data_dir(tmp_path / "vdb")
    try:
        svc = ConnectorService(
            state=state,
            secrets=EnvSecretStore(prefix="V_", environ={}),
            transport=FakeEventTransport(),
            adapters={"view_demo": _DemoViewAdapter()},
        )
        svc.register_connector(RegisterConnectorInput("demo", "view_demo", "test", {}))
        view = await svc.fetch_view("demo", "summary", params={})
        assert view["layout"] == "metrics"
        assert view["data"]["items"][0]["value"] == 42
    finally:
        state.close()
