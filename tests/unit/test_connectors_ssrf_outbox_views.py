"""Tests for SSRF resolve-and-pin HttpClient, ConnectorService Outbox, Webhooks & View Cache."""

from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping, Sequence
from typing import Any

import httpx
import pytest
from external.drivers.http_webhook import HttpWebhookAdapter
from external.drivers.mcp import McpConnectorAdapter, compute_tool_schema_hash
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
    ExternalTransportError,
    OutcomeUnknownError,
    PolicyDeniedError,
    PreconditionFailedError,
    SchemaDriftError,
    ValidationFailedError,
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
                ledger_authority="simulated",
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
                ledger_authority="simulated",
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

    def oauth_config(self, config: BaseModel | None = None) -> OAuthConfig | None:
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

    def list_views(self, config: BaseModel | None = None) -> Sequence[ConnectorViewSpec]:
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
        svc.register_connector(
            RegisterConnectorInput("demo", "view_demo", {}, ledger_authority="simulated")
        )
        view = await svc.fetch_view("demo", "summary", params={})
        assert view["layout"] == "metrics"
        view_data = view["data"]
        assert isinstance(view_data, dict)
        view_items = view_data["items"]
        assert isinstance(view_items, list) and isinstance(view_items[0], dict)
        assert view_items[0]["value"] == 42
    finally:
        state.close()


async def test_wave2_ssrf_http_client_normalizes_timeout_and_transport_errors() -> None:
    """REQ-REF-07: PinnedSsrfHttpClient normalizes TimeoutException & ConnectError."""
    policy = SsrfPolicy(allowed_hosts=("api.vendor.test",))
    c_to = PinnedSsrfHttpClient(
        policy,
        resolver=lambda _h, _p: ["93.184.216.34"],
        transport=httpx.MockTransport(lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("slow"))),
    )
    with pytest.raises(TimeoutError):
        await c_to.request("POST", "https://api.vendor.test/charge")

    c_net = PinnedSsrfHttpClient(
        policy,
        resolver=lambda _h, _p: ["93.184.216.34"],
        transport=httpx.MockTransport(lambda req: (_ for _ in ()).throw(httpx.ConnectError("rst"))),
    )
    with pytest.raises(ExternalTransportError):
        await c_net.request("POST", "https://api.vendor.test/charge")


async def test_wave2_outbox_unknown_terminal_guard_and_strict_policy(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-REF-07: Transport/JSON errors -> outcome_unknown; terminal guard; strict call_policy."""
    mode = {"behavior": "connect_err"}

    def _flaky_vendor(req: httpx.Request) -> httpx.Response:
        if mode["behavior"] == "connect_err":
            raise httpx.ConnectError("connection reset mid-flight")
        if mode["behavior"] == "bad_json":
            return httpx.Response(200, content=b"{not-valid-json")
        return httpx.Response(200, json={"id": "ok-1"})

    state = SqlStateStore.from_data_dir(tmp_path / "w2db")
    svc = ConnectorService(
        state=state,
        secrets=EnvSecretStore(prefix="W2_", environ={}),
        transport=FakeEventTransport(),
        adapters={"http_webhook": HttpWebhookAdapter()},
        hooks=ConnectorServiceHooks(
            dns_resolver=lambda _h, _p: ["93.184.216.34"],
            http_transport=httpx.MockTransport(_flaky_vendor),
        ),
    )
    try:
        for bad_pol in ({"allowed_host": ["x"]}, {"allow_http": "false"}):
            with pytest.raises(ValidationFailedError):
                svc.register_connector(
                    RegisterConnectorInput(
                        "bad", "http_webhook", {}, ledger_authority="simulated", call_policy=bad_pol
                    )
                )

        svc.register_connector(
            RegisterConnectorInput(
                name="pay",
                adapter_type="http_webhook",
                ledger_authority="simulated",
                config={
                    "outbound_actions": {
                        "charge": {"url": "https://api.vendor.test/charge", "method": "POST"}
                    }
                },
                call_policy={"allowed_hosts": ["api.vendor.test"]},
            )
        )
        await svc.sync_actions("pay")

        for key, beh in (("ik-net", "connect_err"), ("ik-json", "bad_json")):
            mode["behavior"] = beh
            with pytest.raises(OutcomeUnknownError):
                await svc.invoke_connector_action(
                    ActionCallRequest("agent:ceo", "connector.pay.charge", {}, idempotency_key=key)
                )
            with state.begin_read() as ro:
                ob = ro.connectors.get_outbox_by_key(key)
                assert ob is not None and ob.state == "outcome_unknown"

        mode["behavior"] = "ok"
        res = await svc.invoke_connector_action(
            ActionCallRequest("agent:ceo", "connector.pay.charge", {}, idempotency_key="ik-ok")
        )
        ob_id = str(res["outbox_id"])
        with state.begin_write() as uow:
            uow.connectors.update_outbox_state(
                ob_id, state="failed", updated_at_ns=999, error_code="x"
            )
            uow.commit()
        with state.begin_read() as ro:
            ob_ok = ro.connectors.get_outbox(ob_id)
            assert ob_ok is not None and ob_ok.state == "succeeded"

        assert "pay" in svc._cached_actions
        patched = svc.patch_connector("pay", {"status": "disabled"})
        assert patched.status == "disabled" and "pay" not in svc._cached_actions
    finally:
        state.close()


async def test_wave2_patch_connector_atomic_reject_and_view_cache_invalidation(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-REF-07: Invalid patch rolls back atomically; valid patch invalidates view cache."""
    calls = {"n": 0}

    class _CountingViewAdapter(_DemoViewAdapter):
        adapter_type = "view_cnt"

        async def fetch_view(
            self,
            config: BaseModel,
            view_id: str,
            params: Mapping[str, Any],
            *,
            http: HttpClient,
            auth: AuthContext | None,
        ) -> Mapping[str, Any]:
            calls["n"] += 1
            return {"items": [{"label": "Cash", "value": calls["n"]}]}

    state = SqlStateStore.from_data_dir(tmp_path / "patchdb")
    svc = ConnectorService(
        state=state,
        secrets=EnvSecretStore(prefix="P_", environ={}),
        transport=FakeEventTransport(),
        adapters={"view_cnt": _CountingViewAdapter(), "http_webhook": HttpWebhookAdapter()},
    )
    try:
        svc.register_connector(
            RegisterConnectorInput("demo", "view_cnt", {}, ledger_authority="none", call_policy={})
        )
        first = await svc.fetch_view("demo", "summary", params={})
        first_data = first["data"]
        assert isinstance(first_data, dict) and isinstance(first_data["items"], list)
        assert isinstance(first_data["items"][0], dict) and first_data["items"][0]["value"] == 1

        # Invalid patches (bad call_policy, unknown key, invalid status) MUST NOT mutate DB.
        for bad_patch in (
            {"ledger_authority": "authoritative", "call_policy": {"allow_http": "false"}},
            {"unknown_field": 123},
            {"status": ""},
        ):
            with pytest.raises(ValidationFailedError):
                svc.patch_connector("demo", bad_patch)
        assert svc.get_connector("demo").ledger_authority == "none"
        assert svc.get_connector("demo").status == "active"

        # Valid patch invalidates cached views so next fetch_view hits upstream again.
        svc.patch_connector("demo", {"ledger_authority": "simulated"})
        second = await svc.fetch_view("demo", "summary", params={})
        second_data = second["data"]
        assert isinstance(second_data, dict) and isinstance(second_data["items"], list)
        assert isinstance(second_data["items"][0], dict) and second_data["items"][0]["value"] == 2
    finally:
        state.close()


async def test_wave2_outbox_separates_schema_drift_precondition_and_unexpected_errors(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-REF-07: Only SchemaDriftError marks schema_drift; unexpected errors fail closed."""
    exc_box: dict[str, Exception] = {}

    class _ErrAdapter(_DemoViewAdapter):
        adapter_type = "err_demo"

        async def list_actions(
            self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
        ) -> Sequence[ConnectorActionSpec]:
            return (
                ConnectorActionSpec(name="act", summary="test", input_schema={"type": "object"}),
            )

        async def invoke(
            self,
            config: BaseModel,
            request: ActionInvokeRequest,
            *,
            http: HttpClient,
            auth: AuthContext | None,
        ) -> InvokeOutcome:
            raise exc_box["exc"]

    state = SqlStateStore.from_data_dir(tmp_path / "errdb")
    transport = FakeEventTransport()
    svc = ConnectorService(
        state=state,
        secrets=EnvSecretStore(prefix="E_", environ={}),
        transport=transport,
        adapters={"err_demo": _ErrAdapter()},
    )
    try:
        svc.register_connector(
            RegisterConnectorInput("demo", "err_demo", {}, ledger_authority="simulated")
        )
        await svc.sync_actions("demo")

        exc_box["exc"] = PreconditionFailedError("upstream locked")
        with pytest.raises(PreconditionFailedError):
            await svc.invoke_connector_action(
                ActionCallRequest("agent:ceo", "connector.demo.act", {}, idempotency_key="ik-pre")
            )
        with state.begin_read() as ro:
            ob_pre = ro.connectors.get_outbox_by_key("ik-pre")
            assert ob_pre is not None and ob_pre.state == "failed"
            assert ob_pre.error_code == "precondition_failed"
        assert not any(ev.topic == "connector.demo.schema_drift" for ev in transport.events)

        exc_box["exc"] = SchemaDriftError("pin mismatch")
        with pytest.raises(SchemaDriftError):
            await svc.invoke_connector_action(
                ActionCallRequest("agent:ceo", "connector.demo.act", {}, idempotency_key="ik-drift")
            )
        with state.begin_read() as ro:
            ob_drift = ro.connectors.get_outbox_by_key("ik-drift")
            assert ob_drift is not None and ob_drift.state == "failed"
            assert ob_drift.error_code == "schema_drift"
        assert any(ev.topic == "connector.demo.schema_drift" for ev in transport.events)

        exc_box["exc"] = RuntimeError("unexpected decoder crash")
        with pytest.raises(OutcomeUnknownError):
            await svc.invoke_connector_action(
                ActionCallRequest("agent:ceo", "connector.demo.act", {}, idempotency_key="ik-crash")
            )
        with state.begin_read() as ro:
            ob_crash = ro.connectors.get_outbox_by_key("ik-crash")
            assert ob_crash is not None and ob_crash.state == "outcome_unknown"
        assert any(ev.topic == "connector.demo.outcome_unknown" for ev in transport.events)
    finally:
        state.close()


async def test_wave2_outbox_blocks_inflight_reconcile_and_handles_rejected_finalize(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-REF-07: In-flight reconcile rejected (409); rejected finalize fails closed (504)."""
    import asyncio

    started_ev = asyncio.Event()
    release_ev = asyncio.Event()
    race_mark_failed = {"on": False}

    class _SlowAdapter(_DemoViewAdapter):
        adapter_type = "slow_demo"

        async def list_actions(
            self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
        ) -> Sequence[ConnectorActionSpec]:
            return (
                ConnectorActionSpec(name="pay", summary="pay", input_schema={"type": "object"}),
            )

        async def invoke(
            self,
            config: BaseModel,
            request: ActionInvokeRequest,
            *,
            http: HttpClient,
            auth: AuthContext | None,
        ) -> InvokeOutcome:
            started_ev.set()
            await release_ev.wait()
            if race_mark_failed["on"]:
                with state.begin_write() as uow:
                    ob = uow.connectors.get_outbox_by_key(request.idempotency_key or "")
                    assert ob is not None
                    uow.connectors.update_outbox_state(
                        ob.outbox_id, state="failed", updated_at_ns=999, error_code="raced"
                    )
                    uow.commit()
            return InvokeSucceeded(data={"ok": True}, external_ref_id="ext-99")

    state = SqlStateStore.from_data_dir(tmp_path / "inflightdb")
    svc = ConnectorService(
        state=state,
        secrets=EnvSecretStore(prefix="I_", environ={}),
        transport=FakeEventTransport(),
        adapters={"slow_demo": _SlowAdapter()},
    )
    try:
        svc.register_connector(
            RegisterConnectorInput("demo", "slow_demo", {}, ledger_authority="simulated")
        )
        await svc.sync_actions("demo")

        task = asyncio.create_task(
            svc.invoke_connector_action(
                ActionCallRequest("agent:ceo", "connector.demo.pay", {}, idempotency_key="ik-live")
            )
        )
        await started_ev.wait()
        with pytest.raises(PreconditionFailedError, match="in flight"):
            await svc.reconcile_outbox("demo", idempotency_key="ik-live")

        race_mark_failed["on"] = True
        release_ev.set()
        with pytest.raises(OutcomeUnknownError, match="already finalized"):
            await task
    finally:
        state.close()
