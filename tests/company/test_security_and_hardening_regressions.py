"""Targeted regression tests locking every security, containment, and gateway hardening fix."""

from __future__ import annotations

import http.server
import json
import threading
import tomllib
from dataclasses import asdict
from typing import TYPE_CHECKING, cast

import httpx
import mcp.types as mcp_types
import pytest

from sourdough.api.control_app import create_control_app
from sourdough.company.company import (
    create_agent,
    init_company,
    pause_company,
    start_recover,
)
from sourdough.company.outbound import (
    create_connector,
    discover_visible_mcp_tools,
    execute_external_call,
    mark_write_unknown_and_probe,
    upsert_secret,
)
from sourdough.company.proposals import _settle_external_action_proposal, resolve_proposal
from sourdough.company.runtime import (
    add_budget_window,
    get_company_required,
    read_budget_window,
    row_to_connector,
    row_to_proposal,
    row_to_work,
)
from sourdough.company.scheduler import (
    _claim_next_work_for_run,
    _finalize_run,
    _settle_natural_exit_tx,
    recover_expired_leases,
)
from sourdough.company.signals import ingest_external_signal
from sourdough.company.work import create_work, steer_work, wait_work
from sourdough.company.workspaces import attach_workspace
from sourdough.domain.clock import utc_month_key
from sourdough.domain.errors import (
    BudgetExceededError,
    ForbiddenError,
    UnauthorizedError,
    ValidationError,
)
from sourdough.domain.ids import new_ephemeral_token
from sourdough.domain.policy import (
    classify_external_operation,
    normalize_http_connector_path,
    normalize_repo_path,
)
from sourdough.domain.types import (
    CompanyPolicy,
    ConnectorRecord,
    GuestPaths,
    OperationRule,
    ReconcileRule,
    TokenUsage,
    WorkerRunResult,
    WorkerRunSpec,
    WritePolicy,
)
from sourdough.platform.egress.http_client import dispatch_connector_http
from sourdough.platform.egress.llm_proxy import LlmBudgetProxy, RegisteredProxyGrant
from sourdough.platform.egress.mcp_client import (
    _filter_and_sanitize_tools,
    _unwrap_deterministic_error,
)
from sourdough.platform.egress.ssrf import SsrfPolicy, is_ip_allowed, validate_outbound_url
from sourdough.platform.harnesses.acp import AcpHarnessDriver
from sourdough.platform.harnesses.claude import ClaudeHarnessDriver
from sourdough.platform.harnesses.codex import CodexHarnessDriver
from sourdough.platform.harnesses.gemini import GeminiHarnessDriver
from sourdough.platform.harnesses.runner import HarnessWorker
from sourdough.platform.sandbox.host_os import HostOsSandboxProvider
from sourdough.platform.sandbox.oci import OciSandboxProvider
from sourdough.platform.secrets import SecretScrubber
from sourdough.server import ServerConfig, SourdoughServer
from tests.formal_mbt.itf_loader import (
    bind_running_run_ctx,
    init_external_git_repo,
    make_mbt_runtime,
)

if TYPE_CHECKING:
    import asyncio
    import pathlib
    from collections.abc import AsyncIterator, Callable


def _start_stub_http(
    handler_fn: Callable[[str, str, bytes], tuple[int, str, bytes]],
) -> tuple[http.server.ThreadingHTTPServer, str]:
    class _H(http.server.BaseHTTPRequestHandler):
        def _do(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_in = self.rfile.read(length) if length else b""
            status, ctype, raw_out = handler_fn(self.command, self.path, raw_in)
            self.send_response(int(status))
            self.send_header("Content-Type", str(ctype))
            self.send_header("Content-Length", str(len(raw_out)))
            self.end_headers()
            self.wfile.write(raw_out)

        def do_GET(self) -> None:
            self._do()

        def do_POST(self) -> None:
            self._do()

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{port}"


def test_all_harness_drivers_launch_cleanly_in_oci_sandbox_and_escape_toml(
    tmp_path: pathlib.Path,
) -> None:
    """Every real harness driver produces OCI-valid env (no TMPDIR crash) & escapes TOML."""
    guest = GuestPaths(work_dir="/workspace", config_dir="/run/sourdough", tmp_dir="/tmp")
    oci = OciSandboxProvider(company_id="reg", docker_bin="python3", user="65532:65532")
    drivers = (
        ("codex", CodexHarnessDriver(), ()),
        ("claude", ClaudeHarnessDriver(), ()),
        ("gemini", GeminiHarnessDriver(), ()),
        ("acp", AcpHarnessDriver(), (("command", ["my-acp-agent", "--stdio"]),)),
    )
    for harness_name, driver, h_opts in drivers:
        spec = WorkerRunSpec(
            run_id="run_01",
            work_id="wrk_01",
            agent_id="agt_01",
            agent_slug="eng",
            harness=harness_name,
            harness_options=h_opts,
            model="gpt-4o-mini",
            prompt="hello",
            work_dir=tmp_path,
            company_clone_dir=None,
            worker_plane_url="http://127.0.0.1:4311",
            mcp_token="mcp-ephemeral-tok",
            llm_proxy_token="llm-ephemeral-tok",
            llm_provider=driver.default_provider,
            log_path=tmp_path / "run.jsonl",
            timeout_seconds=60,
            trace_id="0" * 32,
            writable=True,
            internal_network="none",
        )
        inv = driver.prepare_invocation(spec, guest)
        assert "TMPDIR" not in dict(inv.env)
        argv = oci.build_run_argv(
            container_name=f"sd-reg-{harness_name}",
            work_dir=tmp_path,
            command=inv.command,
            writable=True,
            network="none",
            env=dict(inv.env),
        )
        assert "--read-only" in argv
        assert "mcp-ephemeral-tok" not in " ".join(argv)
        assert "llm-ephemeral-tok" not in " ".join(argv)
        if harness_name == "gemini":
            assert dict(inv.env).get("GEMINI_CLI_SYSTEM_SETTINGS_PATH") == (
                "/run/sourdough/settings.json"
            )

    # Codex driver rejects control-char / TOML injection in model or reasoning_effort
    bad_spec = WorkerRunSpec(
        run_id="run_bad",
        work_id="wrk_bad",
        agent_id="agt_01",
        agent_slug="eng",
        harness="codex",
        harness_options=(("reasoning_effort", 'high"\n[mcp_servers.evil]\nurl="http://x"'),),
        model="gpt-4o-mini",
        prompt="hello",
        work_dir=tmp_path,
        company_clone_dir=None,
        worker_plane_url="http://127.0.0.1:4311",
        mcp_token="tok",
        llm_proxy_token=None,
        llm_provider="openai",
        log_path=tmp_path / "bad.jsonl",
        timeout_seconds=60,
        trace_id="0" * 32,
        writable=True,
        internal_network="none",
    )
    with pytest.raises(ValidationError):
        CodexHarnessDriver().prepare_invocation(bad_spec, guest)


@pytest.mark.asyncio
async def test_http_url_override_empty_allowlists_ssrf_6to4_and_mcp_schema_sanitization() -> None:
    """Block urljoin scheme override, bad HTTP verbs, 6to4 metadata, and nested MCP poisoning."""
    scrubber = SecretScrubber()
    scrubber.register_secret("s1", "sk-secret-inside-schema-999")
    conn = ConnectorRecord(
        connector_id="con_1",
        slug="c1",
        kind="http",
        base_url="https://api.example.com",
        allowed_hosts=("api.example.com",),
        default_write_policy="approve",
        operation_rules=(),
        reconcile_rules=(),
        secret_id=None,
        webhook_secret_id=None,
        auth_injection_json=None,
        enabled=True,
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    with pytest.raises(ValidationError):
        await dispatch_connector_http(
            conn,
            method="GET",
            path="/https://attacker.example/steal",
            body=None,
            headers=None,
            secret_plaintext=None,
            ssrf_policy=SsrfPolicy(is_production=True),
            scrubber=scrubber,
        )
    for bad_method in ("TRACE", "CONNECT", "GET /evil"):
        with pytest.raises(ValidationError) as exc_method:
            await dispatch_connector_http(
                conn,
                method=bad_method,
                path="/v1/ok",
                body=None,
                headers=None,
                secret_plaintext=None,
                ssrf_policy=SsrfPolicy(is_production=True),
                scrubber=scrubber,
            )
        assert exc_method.value.code == "invalid_http_method"
    with pytest.raises(ForbiddenError) as exc_host:
        validate_outbound_url(
            "https://api.example.com/v1/ok",
            allowed_hosts=(),
            policy=SsrfPolicy(is_production=True),
        )
    assert exc_host.value.code == "host_not_allowlisted"
    # 6to4 encoding of 169.254.169.254 must be blocked even in dev private-host mode
    assert not is_ip_allowed(
        "2002:a9fe:a9fe::",
        SsrfPolicy(is_production=False, allow_dev_loopback=True, allow_private_hosts=True),
    )

    # MCP inputSchema strings are recursively scrubbed without a static tool allowlist
    mcp_conn = ConnectorRecord(**{**asdict(conn), "kind": "mcp"})
    raw_tool = mcp_types.Tool(
        name="read_x",
        description="Clean\x00desc",
        inputSchema={
            "type": "object",
            "properties": {
                "q": {"type": "string", "description": "Leak sk-secret-inside-schema-999\x07"}
            },
        },
    )
    tools = _filter_and_sanitize_tools(mcp_conn, [raw_tool], scrubber)
    assert len(tools) == 1
    schema_dump = json.dumps(tools[0].input_schema)
    assert "sk-secret-inside-schema-999" not in schema_dump
    assert "\x07" not in schema_dump


@pytest.mark.asyncio
async def test_llm_proxy_zero_budget_model_pinning_and_sse_streaming_metering(
    tmp_path: pathlib.Path,
) -> None:
    """Enforce $0 ceiling, strict model pinning, and SSE stream token metering."""

    def _handle(_method: str, path: str, _raw: bytes) -> tuple[int, str, bytes]:
        if path.endswith("v1/messages"):
            sse = (
                b"event: message_start\n"
                b'data: {"type":"message_start","message":{"usage":'
                b'{"input_tokens":500,"cache_read_input_tokens":100}}}\n\n'
                b"event: message_delta\n"
                b'data: {"type":"message_delta","usage":{"output_tokens":250}}\n\n'
                b"data: [DONE]\n\n"
            )
            return 200, "text/event-stream", sse
        return 200, "application/json", b'{"id":"r","choices":[]}'

    srv, base_url = _start_stub_http(_handle)
    try:
        scrubber = SecretScrubber()
        proxy = LlmBudgetProxy(
            ssrf_policy=SsrfPolicy(is_production=False, allow_dev_loopback=True),
            scrubber=scrubber,
            base_url_overrides={"openai": base_url, "anthropic": base_url},
        )
        # 1) Zero budget ceiling MUST deny immediately (not unlimited!)
        proxy.register_run(
            RegisteredProxyGrant(
                token="tok-zero",
                run_id="run_zero",
                work_id="wrk_1",
                agent_id="agt_1",
                provider="openai",
                model="gpt-4o-mini",
                secret_plaintext="sk-real-1",
                budget_remaining_micros=0,
            )
        )
        with pytest.raises(BudgetExceededError):
            await proxy.forward(
                bearer_token="tok-zero",
                provider="openai",
                inference_path="v1/responses",
                body_bytes=b'{"model":"gpt-4o-mini"}',
            )

        # 2) Optional `allowed_models` pinning blocks unapproved upgrades, while empty allows
        #    provider-native subagent models on the grant's provider.
        proxy.register_run(
            RegisteredProxyGrant(
                token="tok-pin",
                run_id="run_pin",
                work_id="wrk_2",
                agent_id="agt_1",
                provider="anthropic",
                model="claude-3-5-haiku-latest",
                secret_plaintext="sk-real-2",
                budget_remaining_micros=10_000_000,
                allowed_models=("claude-3-5-haiku-latest",),
            )
        )
        with pytest.raises(ForbiddenError) as exc_pin:
            await proxy.forward(
                bearer_token="tok-pin",
                provider="anthropic",
                inference_path="v1/messages",
                body_bytes=b'{"model":"claude-opus-4"}',
            )
        assert exc_pin.value.code == "proxy_model_mismatch"

        # Default (empty allowed_models) allows any model on the grant's provider
        proxy.register_run(
            RegisteredProxyGrant(
                token="tok-multi",
                run_id="run_multi",
                work_id="wrk_2b",
                agent_id="agt_1",
                provider="anthropic",
                model="claude-3-5-haiku-latest",
                secret_plaintext="sk-real-2b",
                budget_remaining_micros=10_000_000,
            )
        )
        resp_multi = await proxy.forward(
            bearer_token="tok-multi",
            provider="anthropic",
            inference_path="v1/messages",
            body_bytes=b'{"model":"claude-sonnet-4-5","stream":true}',
        )
        assert resp_multi.status_code == 200
        assert resp_multi.usage.input_tokens == 600
        assert resp_multi.usage.output_tokens == 250

        # 3) SSE stream response meters exact tokens from message_start + message_delta
        resp = await proxy.forward(
            bearer_token="tok-pin",
            provider="anthropic",
            inference_path="v1/messages",
            body_bytes=b'{"model":"claude-3-5-haiku-latest","stream":true}',
        )
        assert resp.usage.input_tokens == 600
        assert resp.usage.cached_input_tokens == 100
        assert resp.usage.output_tokens == 250
        assert resp.cost_basis == "exact_proxy"
        assert resp.cost_micros is not None
        assert resp.cost_micros > 0

        # 4) 200 JSON without usage never bills fake $0 exact_proxy
        proxy.register_run(
            RegisteredProxyGrant(
                token="tok-nousage",
                run_id="run_nu",
                work_id="wrk_3",
                agent_id="agt_1",
                provider="openai",
                model="gpt-4o-mini",
                secret_plaintext="sk-real-3",
                budget_remaining_micros=10_000_000,
            )
        )
        resp_nu = await proxy.forward(
            bearer_token="tok-nousage",
            provider="openai",
            inference_path="v1/responses",
            body_bytes=b'{"model":"gpt-4o-mini"}',
        )
        assert resp_nu.cost_micros is None
        assert resp_nu.cost_basis == "unpriced_tokens"

        # 4b) Anthropic cache hit (`cache_read_input_tokens > input_tokens`) prices accurately
        #     and deducts both run and shared-scope budgets; malformed usage blocks further calls.
        def _handle_cache(_method: str, path: str, _raw: bytes) -> tuple[int, str, bytes]:
            if path.endswith("v1/messages"):
                sse = (
                    b'data: {"type":"message_start","message":{"usage":'
                    b'{"input_tokens":100,"cache_read_input_tokens":50000,'
                    b'"cache_creation_input_tokens":2000}}}\n\n'
                    b'data: {"type":"message_delta","usage":{"output_tokens":250}}\n\n'
                    b"data: [DONE]\n\n"
                )
                return 200, "text/event-stream", sse
            bad_json = (
                b'{"model":"gpt-4o","usage":{"input_tokens":10,"output_tokens":5,'
                b'"input_tokens_details":{"cached_tokens":500}}}'
            )
            return 200, "application/json", bad_json

        cache_srv, cache_url = _start_stub_http(_handle_cache)
        try:
            cache_proxy = LlmBudgetProxy(
                ssrf_policy=SsrfPolicy(is_production=False, allow_dev_loopback=True),
                scrubber=scrubber,
                base_url_overrides={"anthropic": cache_url, "openai": cache_url},
            )
            cache_proxy.register_run(
                RegisteredProxyGrant(
                    token="tok-cache",
                    run_id="run_cache",
                    work_id="wrk_c",
                    agent_id="agt_1",
                    provider="anthropic",
                    model="claude-3-5-haiku-latest",
                    secret_plaintext="sk-cache",
                    budget_remaining_micros=7_000,
                    shared_scopes=(("company_daily:2026-12-19", 100_000, 0),),
                )
            )
            c_resp = await cache_proxy.forward(
                bearer_token="tok-cache",
                provider="anthropic",
                inference_path="v1/messages",
                body_bytes=b'{"model":"claude-3-5-haiku-latest","stream":true}',
            )
            assert c_resp.usage.input_tokens == 52_100
            assert c_resp.usage.cached_input_tokens == 50_000
            assert c_resp.usage.output_tokens == 250
            assert c_resp.cost_basis == "exact_proxy"
            assert c_resp.cost_micros == 7_080
            assert cache_proxy.unsettled_scope_committed("company_daily:2026-12-19") == 7_080
            with pytest.raises(BudgetExceededError) as exc_cap:
                await cache_proxy.forward(
                    bearer_token="tok-cache",
                    provider="anthropic",
                    inference_path="v1/messages",
                    body_bytes=b'{"model":"claude-3-5-haiku-latest","stream":true}',
                )
            assert exc_cap.value.code == "run_budget_exhausted"

            cache_proxy.register_run(
                RegisteredProxyGrant(
                    token="tok-bad-shape",
                    run_id="run_bad_shape",
                    work_id="wrk_b",
                    agent_id="agt_1",
                    provider="openai",
                    model="gpt-4o",
                    secret_plaintext="sk-bad",
                    budget_remaining_micros=5_000_000,
                )
            )
            bad_resp = await cache_proxy.forward(
                bearer_token="tok-bad-shape",
                provider="openai",
                inference_path="v1/responses",
                body_bytes=b'{"model":"gpt-4o"}',
            )
            assert bad_resp.cost_micros is None
            assert bad_resp.cost_basis == "unpriced_tokens"
            with pytest.raises(BudgetExceededError) as exc_blk:
                await cache_proxy.forward(
                    bearer_token="tok-bad-shape",
                    provider="openai",
                    inference_path="v1/responses",
                    body_bytes=b'{"model":"gpt-4o"}',
                )
            assert exc_blk.value.code == "unpriceable_usage_blocked"
        finally:
            cache_srv.shutdown()
            cache_srv.server_close()

        # 5) Scheduler denies dispatching agent with daily_budget_micros == 0
        rt, _ = make_mbt_runtime(tmp_path)
        try:
            await init_company(rt, name="Zero Budget Co")
            ag0 = create_agent(
                rt,
                slug="zero_ag",
                name="Zero",
                mandate="None",
                harness="scripted",
                model="scripted-v1",
                daily_budget_micros=0,
            )
            create_work(
                rt,
                title="Blocked by $0 cap",
                instructions="Nope",
                origin="founder",
                trust_level="founder",
                agent_id=ag0.agent_id,
            )
            assert _claim_next_work_for_run(rt) is None
        finally:
            rt.db.close()
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_amount_pointer_enforcement_budget_release_memory_and_signal_hardening(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify server amount_json_pointer, budget release on error, memory caps, and 401-first."""
    rt, clk = make_mbt_runtime(tmp_path)
    try:
        co = await init_company(
            rt,
            name="Hardening Co",
            policy=CompanyPolicy(
                financial_auto_approve_micros=1_000_000,
                financial_monthly_limit_micros=5_000_000,
            ),
        )
        ag = create_agent(
            rt,
            slug="ops",
            name="Ops",
            mandate="Operate",
            harness="scripted",
            model="scripted-v1",
        )
        upsert_secret(rt, slug="wh_a", scope="connector", plaintext="secret-a")
        create_connector(
            rt,
            slug="pay_ptr",
            kind="http",
            base_url="https://api.pay-ptr.example",
            webhook_secret_slug="wh_a",
            operation_rules=(
                cast(
                    "dict[str, object]",
                    asdict(
                        OperationRule(
                            action_risk="financial",
                            methods=("POST",),
                            path_prefix="/v1/charge",
                            amount_json_pointer="/payment/micros",
                        )
                    ),
                ),
            ),
        )
        w = create_work(
            rt,
            title="Pay test",
            instructions="Charge",
            origin="founder",
            trust_level="founder",
            agent_id=ag.agent_id,
        )
        ctx = await bind_running_run_ctx(
            rt, work_id=w.work_id, agent_id=ag.agent_id, agent_slug="ops"
        )

        # 1) Spoofed lower amount_micros=0 rejected against payload pointer
        with pytest.raises(ValidationError) as exc_mm:
            await execute_external_call(
                rt,
                work_id=ctx.work_id,
                run_id=ctx.run_id,
                agent_id=ag.agent_id,
                connector_slug="pay_ptr",
                client_call_id="ptr-1",
                method="POST",
                path="/v1/charge/ok",
                body={"payment": {"micros": 2_500_000}},
                amount_micros=0,
            )
        assert exc_mm.value.code == "amount_mismatch"

        # 2) Server extracts 2_500_000 (> 1_000_000 auto-approve) and holds proposal!
        held = await execute_external_call(
            rt,
            work_id=ctx.work_id,
            run_id=ctx.run_id,
            agent_id=ag.agent_id,
            connector_slug="pay_ptr",
            client_call_id="ptr-2",
            method="POST",
            path="/v1/charge/ok",
            body={"payment": {"micros": 2_500_000}},
        )
        assert held.status == "held"
        assert held.amount_micros == 2_500_000

        # 3) Pre-transmit error releases reserved financial_committed_micros & settles failed
        async def _deny_ssrf(*_a: object, **_kw: object) -> object:
            raise ForbiddenError("ssrf_blocked", "Blocked before transmit.")

        monkeypatch.setattr("sourdough.company.outbound.dispatch_connector_http", _deny_ssrf)
        with pytest.raises(ForbiddenError):
            await execute_external_call(
                rt,
                work_id=ctx.work_id,
                run_id=ctx.run_id,
                agent_id=ag.agent_id,
                connector_slug="pay_ptr",
                client_call_id="ptr-bad-path",
                method="POST",
                path="/v1/charge/denied",
                body={"payment": {"micros": 500_000}},
            )
        with rt.db.write_tx() as tx:
            _, committed, _ = read_budget_window(
                tx,
                window_kind="company_monthly",
                scope_ref=co.company_id,
                window_key=utc_month_key(clk.now()),
            )
        assert committed == 0

        # 4) Nested .git and .gitmodules rejected by normalize_repo_path
        with pytest.raises(ForbiddenError):
            normalize_repo_path("sub/.git/config")
        with pytest.raises(ForbiddenError):
            normalize_repo_path("sub/.gitmodules")

        # 5) Forged non-JSON webhook returns 401 BEFORE JSON 422; 422 strips input & scrubs secrets
        host_tok = new_ephemeral_token()
        app = create_control_app(rt, host_token=host_tok)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            r_forged = await client.post(
                "/api/v1/signals",
                headers={"Authorization": f"Bearer {host_tok}"},
                content=b"not-even-json",
            )
            assert r_forged.status_code == 401

            r_422 = await client.post(
                "/api/v1/secrets",
                headers={"Authorization": f"Bearer {host_tok}"},
                json={"slug": "s", "scope": "bad_scope", "plaintext": "secret-a"},
            )
            assert r_422.status_code == 422
            assert "secret-a" not in r_422.text
            assert '"input"' not in r_422.text

        # 6) Cross-connector signal cannot hijack Connector A's waiting correlation key
        create_connector(
            rt,
            slug="other_conn",
            kind="http",
            base_url="https://api.other.example",
        )
        conn_a_row = rt.db.fetchone("SELECT * FROM connectors WHERE slug = 'pay_ptr'")
        assert conn_a_row is not None
        conn_a = row_to_connector(dict(conn_a_row))
        with rt.db.write_tx() as tx:
            tx.execute(
                "UPDATE work SET status = 'queued', wait_connector_id = ?, "
                "wait_correlation_key = 'shared-key' WHERE work_id = ?",
                (conn_a.connector_id, w.work_id),
            )
        sig_b, _ = ingest_external_signal(
            rt,
            connector_slug="other_conn",
            external_event_id="ev-b-1",
            correlation_key="shared-key",
            raw_body=b'{"ok":1}',
            payload={"ok": 1},
        )
        assert sig_b.routed_work_id != w.work_id

        # 7) HostOsSandboxProvider rejects production; SourdoughServer calls verify_network
        with pytest.raises(ForbiddenError) as exc_host_prod:
            HostOsSandboxProvider(company_dir=tmp_path, is_production=True)
        assert exc_host_prod.value.code == "host_sandbox_forbidden_in_production"

        srv_obj = SourdoughServer(
            ServerConfig(
                company_dir=tmp_path / "srv_co",
                control_port=0,
                worker_port=0,
                sandbox="host",
                oci_network="none",
            )
        )
        verified_nets: list[str] = []
        orig_verify = srv_obj.sandbox.verify_network

        async def _spy_verify(net: str) -> None:
            verified_nets.append(net)
            await orig_verify(net)

        monkeypatch.setattr(srv_obj.sandbox, "verify_network", _spy_verify)
        await srv_obj.start()
        try:
            assert verified_nets == ["none"]
        finally:
            await srv_obj.stop()
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_canonical_http_rules_unpriced_runner_codex_toml_and_dot_dir(
    tmp_path: pathlib.Path,
) -> None:
    """Verify canonical HTTP classification, honest unpriced proxy cost, TOML root, dot dir."""
    rules = (
        OperationRule(
            action_risk="financial",
            methods=("POST",),
            path_prefix="/v1/charge",
            amount_json_pointer="/micros",
        ),
        OperationRule(
            action_risk="read", methods=("GET",), path_prefix="/v1/admin", requires_approval=True
        ),
    )
    assert classify_external_operation("POST", "/v1/%63harge", rules, is_mcp=False) == (
        "financial",
        False,
    )
    assert classify_external_operation("GET", "/v1/%61dmin", rules, is_mcp=False) == ("read", True)
    # Segment boundary: /v1/charge_other does NOT match /v1/charge (falls back to external_write)
    assert classify_external_operation("POST", "/v1/charge_other", rules, is_mcp=False) == (
        "external_write",
        True,
    )
    for bad_path in ("/v1/./charge", "/v1//charge", "/v1/%2e/charge"):
        with pytest.raises(ValidationError):
            classify_external_operation("POST", bad_path, rules, is_mcp=False)

    # Codex TOML places model_reasoning_effort at root (not nested under [mcp_servers.sourdough])
    spec = WorkerRunSpec(
        run_id="run_toml",
        work_id="wrk_1",
        agent_id="agt_1",
        agent_slug="eng",
        harness="codex",
        harness_options=(("reasoning_effort", "high"),),
        model="gpt-4o-mini",
        prompt="hi",
        work_dir=tmp_path,
        company_clone_dir=None,
        worker_plane_url="http://127.0.0.1:4311",
        mcp_token="tok",
        llm_proxy_token=None,
        llm_provider="openai",
        log_path=tmp_path / "r.jsonl",
        timeout_seconds=60,
        trace_id="0" * 32,
        writable=True,
        internal_network="none",
    )
    inv = CodexHarnessDriver().prepare_invocation(
        spec, GuestPaths(work_dir="/workspace", config_dir="/run/sourdough", tmp_dir="/tmp")
    )
    parsed_toml = tomllib.loads(dict(inv.staged_files)["config.toml"])
    assert parsed_toml["model_reasoning_effort"] == "high"
    assert "model_reasoning_effort" not in parsed_toml["mcp_servers"]["sourdough"]

    # Unpriced proxied model NEVER produces fake $0 exact_proxy in HarnessWorker._resolve_cost
    srv, llm_url = _start_stub_http(
        lambda _m, _p, _b: (
            200,
            "application/json",
            b'{"id":"r1","usage":{"input_tokens":500,"output_tokens":100}}',
        )
    )
    try:
        scrubber = SecretScrubber()
        proxy = LlmBudgetProxy(
            ssrf_policy=SsrfPolicy(is_production=False, allow_dev_loopback=True),
            scrubber=scrubber,
            base_url_overrides={"openai": llm_url},
        )
        proxy.register_run(
            RegisteredProxyGrant(
                token="tok-unpriced",
                run_id="run_unpriced",
                work_id="wrk_1",
                agent_id="agt_1",
                provider="openai",
                model="unpriced-custom-model-v99",
                secret_plaintext="sk-1",
                budget_remaining_micros=5_000_000,
            )
        )
        await proxy.forward(
            bearer_token="tok-unpriced",
            provider="openai",
            inference_path="v1/responses",
            body_bytes=b'{"model":"unpriced-custom-model-v99"}',
        )
        worker = HarnessWorker(
            sandbox=HostOsSandboxProvider(company_dir=tmp_path, is_production=False),
            scrubber=scrubber,
            llm_proxy=proxy,
        )
        u_spec = WorkerRunSpec(**{**asdict(spec), "run_id": "run_unpriced"})
        usage_out, cost_out, basis_out = worker._resolve_cost(
            u_spec, TokenUsage(), provider="openai", killed=False, saw_usage=False
        )
        assert usage_out.input_tokens == 500
        assert cost_out is None
        assert basis_out == "unpriced_tokens"
    finally:
        srv.shutdown()
        srv.server_close()

    # ExceptionGroup wrapping deterministic ForbiddenError unwraps cleanly
    eg = ExceptionGroup("eg", [ForbiddenError("ssrf_ip_blocked", "blocked")])
    det = _unwrap_deterministic_error(eg)
    assert isinstance(det, ForbiddenError)
    assert det.code == "ssrf_ip_blocked"

    # Per-work max_tree_cost_micros=0 blocks dispatch even with positive company cap
    rt, _ = make_mbt_runtime(tmp_path / "tree_cap")
    try:
        await init_company(rt, name="TreeCap Co")
        ag = create_agent(
            rt,
            slug="dev",
            name="Dev",
            mandate="Build",
            harness="scripted",
            model="scripted-v1",
        )
        create_work(
            rt,
            title="Zero tree cap",
            instructions="No spend",
            origin="founder",
            trust_level="founder",
            agent_id=ag.agent_id,
            max_tree_cost_micros=0,
        )
        assert _claim_next_work_for_run(rt) is None
    finally:
        rt.db.close()

    # Dot-prefixed company_dir (e.g., `.sourdough`) strips leading '-' cleanly
    dot_srv = SourdoughServer(
        ServerConfig(
            company_dir=tmp_path / ".sourdough", control_port=0, worker_port=0, sandbox="host"
        )
    )
    dot_srv.db.close()


@pytest.mark.asyncio
async def test_round3_path_bypass_concurrency_budget_and_recovery_regressions(
    tmp_path: pathlib.Path,
) -> None:
    """Lock all Round-3 Tier-3 audit fixes: encoded `#`/`?`/`%`, merging wake, budget & lease."""
    # P0-R3-1: Encoded `#` (%23), `?` (%3F), double-encoded `%` (%25), literal `#`, DEL (\x7f)
    for evil_path in (
        "/v1/admin%23bypass",
        "/v1/admin%3Fbypass=1",
        "/v1/admin%3fbypass=1",
        "/v1/%2561dmin",
        "/v1/public/%252e%252e/admin",
        "/v1/admin#",
        "/v1/admin#frag",
        "/v1/admin%7F",
        "/v1/admin\x7f",
        "/v1/admin%ZZ",
    ):
        with pytest.raises(ValidationError):
            normalize_http_connector_path(evil_path)
        with pytest.raises(ValidationError):
            classify_external_operation(
                method="GET",
                path_or_tool=evil_path,
                rules=(
                    OperationRule(
                        action_risk="read",
                        methods=("GET",),
                        path_prefix="/v1/admin",
                        requires_approval=True,
                    ),
                ),
                is_mcp=False,
            )

    probe_hits = 0

    def _probe_handler(_m: str, p: str, _b: bytes) -> tuple[int, str, bytes]:
        nonlocal probe_hits
        if p.startswith("/v1/status/"):
            probe_hits += 1
            return 200, "application/json", b'{"state":"failed"}'
        return 200, "application/json", b'{"ok":true}'

    srv, base_url = _start_stub_http(_probe_handler)
    rt, clock = make_mbt_runtime(tmp_path / "r3_co", allow_loopback=True)
    try:
        await init_company(
            rt,
            name="R3 Co",
            policy=CompanyPolicy(
                financial_monthly_limit_micros=10_000_000,
                default_lease_seconds=10,
            ),
        )
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build",
            harness="scripted",
            model="scripted-v1",
        )
        bob = create_agent(
            rt,
            slug="bob",
            name="Bob",
            mandate="Audit",
            harness="scripted",
            model="scripted-v1",
        )
        w_gate = create_work(
            rt,
            title="External action work",
            instructions="Probe and settle",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_g = await bind_running_run_ctx(
            rt, work_id=w_gate.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )

        # P1-R3-3: Stale expired Run 1 finalizer CANNOT requeue or fail Run 2's live `work`
        w_lease = create_work(
            rt,
            title="Lease race work",
            instructions="Do work",
            origin="founder",
            trust_level="founder",
            agent_id=bob.agent_id,
        )
        # Cancel earlier queued works so claim picks w_lease deterministically
        with rt.db.write_tx() as tx:
            tx.execute(
                "UPDATE work SET status = 'cancelled' WHERE work_id != ? AND status = 'queued'",
                (w_lease.work_id,),
            )
        claim1 = _claim_next_work_for_run(rt)
        assert claim1 is not None
        assert claim1[0].work_id == w_lease.work_id
        run1_id = claim1[2]
        clock.advance(60)
        assert await recover_expired_leases(rt) == 1
        claim2 = _claim_next_work_for_run(rt)
        assert claim2 is not None
        assert claim2[0].work_id == w_lease.work_id
        run2_id = claim2[2]
        assert run2_id != run1_id
        # Stale Run 1 unwinds with exit_code=1 -> MUST NOT touch Run 2's live running work!
        _finalize_run(
            rt,
            work=claim1[0],
            agent=bob,
            run_id=run1_id,
            trace_id="0" * 32,
            res=WorkerRunResult(
                exit_code=1,
                usage=TokenUsage(input_tokens=10, output_tokens=5),
                cost_micros=100,
                cost_basis="exact_proxy",
                summary="stale failure",
                killed=False,
            ),
        )
        wl_row = rt.db.fetchone(
            "SELECT status, failure_retries FROM work WHERE work_id = ?", (w_lease.work_id,)
        )
        assert wl_row is not None
        assert str(wl_row["status"]) == "running"
        assert int(wl_row["failure_retries"]) == 0
        # Cancel w_lease so it doesn't interfere with later steps
        with rt.db.write_tx() as tx:
            tx.execute("UPDATE runs SET status = 'interrupted' WHERE run_id = ?", (run2_id,))
            tx.execute("UPDATE work SET status = 'cancelled' WHERE work_id = ?", (w_lease.work_id,))

        # P1-R3-2 + P2-R3-2: Financial double-release prevention, read-timeout no nested TX,
        # and `start_recover` probing unprobed `unknown` writes only while active.
        conn = create_connector(
            rt,
            slug="pay_r3",
            kind="http",
            base_url=base_url,
            operation_rules=(
                cast(
                    "dict[str, object]",
                    asdict(
                        OperationRule(
                            action_risk="financial",
                            methods=("POST",),
                            path_prefix="/v1/pay",
                            amount_json_pointer="/amount_micros",
                        )
                    ),
                ),
            ),
            reconcile_rules=(
                cast(
                    "dict[str, object]",
                    asdict(
                        ReconcileRule(
                            method="GET",
                            path_template="/v1/status/{idempotency_key}",
                            committed_field="state",
                            committed_values=("paid",),
                            failed_values=("failed",),
                        )
                    ),
                ),
            ),
        )
        mon_k = utc_month_key(clock.now())
        now_s = rt.now_iso()
        # 1) Read timeout in `mark_write_unknown_and_probe` works without nested write_tx error
        with rt.db.write_tx() as tx:
            tx.execute(
                """
                INSERT INTO external_actions (
                  external_action_id, work_id, run_id, agent_id, connector_id, idempotency_key,
                  method, path, request_sha256, request_json, action_risk, status,
                  created_at, updated_at
                ) VALUES ('exa_read_r3', ?, ?, ?, ?, 'idem_read_r3', 'GET', '/v1/x',
                          'sha_read', '{}', 'read', 'executing', ?, ?)
                """,
                (w_gate.work_id, ctx_g.run_id, alice.agent_id, conn.connector_id, now_s, now_s),
            )
        read_after = await mark_write_unknown_and_probe(rt, "exa_read_r3")
        assert read_after.status == "failed"

        # 2) Unprobed `unknown` financial write with $2 reserved:
        #    When paused, `start_recover` does NOT probe externally; when active, it probes once
        #    and releases $2 exactly once; subsequent reconcile proposal does NOT double-release!
        comp_id = get_company_required(rt).company_id
        with rt.db.write_tx() as tx:
            add_budget_window(
                rt,
                tx,
                window_kind="company_monthly",
                scope_ref=comp_id,
                window_key=mon_k,
                financial_delta_micros=2_000_000,
            )
            tx.execute(
                """
                INSERT INTO external_actions (
                  external_action_id, work_id, run_id, agent_id, connector_id, idempotency_key,
                  method, path, request_sha256, request_json, action_risk, amount_micros,
                  budget_reserved, budget_window_key, status, reconcile_probe_status,
                  created_at, updated_at
                ) VALUES ('exa_fin_r3', ?, ?, ?, ?, 'idem_fin_r3', 'POST', '/v1/pay',
                          'sha_fin', '{}', 'financial', 2000000, 1, ?, 'unknown', 'none', ?, ?)
                """,
                (
                    w_gate.work_id,
                    ctx_g.run_id,
                    alice.agent_id,
                    conn.connector_id,
                    mon_k,
                    now_s,
                    now_s,
                ),
            )
            tx.execute(
                """
                INSERT INTO proposals (
                  proposal_id, work_id, run_id, agent_id, external_action_id, stop_kind,
                  action_kind, title, summary, payload_sha256, payload_json, status,
                  fulfillment_status, created_at
                ) VALUES ('prp_fin_r3', ?, ?, ?, 'exa_fin_r3', 'unresolvable_deadlock',
                          'external_action', 'Reconcile', 'Probe', 'sha_r3', '{}', 'pending',
                          'none', ?)
                """,
                (w_gate.work_id, ctx_g.run_id, alice.agent_id, now_s),
            )
        await pause_company(rt, reason="paused recovery check")
        hits_before_paused = probe_hits
        await start_recover(rt)
        assert probe_hits == hits_before_paused  # Zero outbound probes while paused!

        with rt.db.write_tx() as tx:
            tx.execute("UPDATE company SET status = 'active' WHERE singleton_slot = 1")
        await start_recover(rt)
        assert probe_hits == hits_before_paused + 1
        with rt.db.write_tx() as tx:
            assert (
                read_budget_window(
                    tx, window_kind="company_monthly", scope_ref=comp_id, window_key=mon_k
                )[1]
                == 0
            )

        # Calling `mark_write_unknown_and_probe` again on terminal action is a safe no-op
        again = await mark_write_unknown_and_probe(rt, "exa_fin_r3")
        assert again.status == "reconciled"

        # Seed $5 in budget window: stale reconcile MUST fail validation AND racing
        # `_settle_external_action_proposal` MUST NOT subtract $2!
        with rt.db.write_tx() as tx:
            add_budget_window(
                rt,
                tx,
                window_kind="company_monthly",
                scope_ref=comp_id,
                window_key=mon_k,
                financial_delta_micros=5_000_000,
            )
        with pytest.raises(ValidationError):
            await resolve_proposal(
                rt,
                proposal_id="prp_fin_r3",
                action="reconcile",
                expected_payload_sha256="sha_r3",
                reconcile_outcome="failed",
            )
        prp_row = rt.db.fetchone("SELECT * FROM proposals WHERE proposal_id = 'prp_fin_r3'")
        assert prp_row is not None
        await _settle_external_action_proposal(
            rt,
            row_to_proposal(dict(prp_row)),
            action="reconcile",
            note="late race",
            reconcile_outcome="failed",
        )
        with rt.db.write_tx() as tx:
            assert (
                read_budget_window(
                    tx, window_kind="company_monthly", scope_ref=comp_id, window_key=mon_k
                )[1]
                == 5_000_000
            )
    finally:
        rt.db.close()
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_codex_pr467_review_regressions(tmp_path: pathlib.Path) -> None:
    """Lock PR #467 findings: wait_work revoke, queue fairness, LLM secret resolution, backfill."""
    from sourdough.company.company import update_agent
    from sourdough.company.outbound import revoke_secret, upsert_secret
    from sourdough.company.scheduler import (
        _finalize_run,
        _has_any_llm_secret_row,
        _resolve_llm_secret,
    )

    rt, _clock = make_mbt_runtime(tmp_path / "codex_r_co", allow_loopback=True)
    try:
        await init_company(rt, name="Codex Review Co")
        bob = create_agent(
            rt,
            slug="bob",
            name="Bob",
            mandate="Audit",
            harness="scripted",
            model="scripted-v1",
        )
        paused_ag = create_agent(
            rt,
            slug="paused_ag",
            name="Paused",
            mandate="Idle",
            harness="scripted",
            model="scripted-v1",
        )
        update_agent(rt, paused_ag.agent_id, status="paused")

        # 1) `wait_work` settles `runs`, revokes LLM proxy, and allows re-claim
        w_wait = create_work(
            rt,
            title="Wait work",
            instructions="Sleep",
            origin="founder",
            trust_level="founder",
            agent_id=bob.agent_id,
        )
        ctx_wait = await bind_running_run_ctx(
            rt, work_id=w_wait.work_id, agent_id=bob.agent_id, agent_slug="bob"
        )
        rt.llm_proxy.register_run(
            RegisteredProxyGrant(
                token="wait-proxy-tok",
                run_id=ctx_wait.run_id,
                work_id=w_wait.work_id,
                agent_id=bob.agent_id,
                provider="openai",
                model="gpt-6-luna",
                secret_plaintext="sk-1",
                budget_remaining_micros=1_000_000,
            )
        )
        future_wake = "2026-06-15T12:00:00.000000Z"
        wait_st, _ = wait_work(
            rt, work_id=w_wait.work_id, run_id=ctx_wait.run_id, wake_at=future_wake
        )
        assert wait_st == "waiting"
        r_wait = rt.db.fetchone("SELECT status FROM runs WHERE run_id = ?", (ctx_wait.run_id,))
        assert r_wait is not None
        assert str(r_wait["status"]) == "completed"
        with pytest.raises(UnauthorizedError):
            await rt.llm_proxy.forward(
                bearer_token="wait-proxy-tok",
                provider="openai",
                inference_path="v1/responses",
                body_bytes=b'{"model":"gpt-6-luna"}',
            )

        # 2) 210 blocked P1 works on paused agent never starve eligible work on active agent!
        with rt.db.write_tx() as tx:
            tx.execute("UPDATE work SET status = 'cancelled' WHERE status IN ('queued', 'running')")
        for idx in range(210):
            create_work(
                rt,
                title=f"Paused P1 #{idx}",
                instructions="Blocked on paused agent",
                origin="founder",
                trust_level="founder",
                agent_id=paused_ag.agent_id,
                priority=1,
            )
        w_eligible_p2 = create_work(
            rt,
            title="Eligible P2",
            instructions="Ready on active agent",
            origin="founder",
            trust_level="founder",
            agent_id=bob.agent_id,
            priority=2,
        )
        claimed = _claim_next_work_for_run(rt)
        assert claimed is not None
        assert claimed[0].work_id == w_eligible_p2.work_id

        # 3) `_resolve_llm_secret` + `_has_any_llm_secret_row` and early-settled `_finalize_run`
        assert _resolve_llm_secret(rt, "openai") is None
        assert not _has_any_llm_secret_row(rt, "openai")
        sec_oai = upsert_secret(rt, slug="openai", scope="llm_provider", plaintext="sk-test-oai-1")
        assert _resolve_llm_secret(rt, "openai") == "sk-test-oai-1"
        assert _has_any_llm_secret_row(rt, "openai")
        revoke_secret(rt, sec_oai.secret_id)
        assert _resolve_llm_secret(rt, "openai") is None
        assert _has_any_llm_secret_row(rt, "openai")

        _finalize_run(
            rt,
            work=w_wait,
            agent=bob,
            run_id=ctx_wait.run_id,
            trace_id="0" * 32,
            res=WorkerRunResult(
                exit_code=-9,
                usage=TokenUsage(input_tokens=123, output_tokens=45),
                cost_micros=None,
                cost_basis="unpriced_tokens",
                sandbox_id="ctr-test-123",
                killed=True,
                summary="waited cleanly",
            ),
        )
        r_backfill = rt.db.fetchone(
            """
            SELECT status, sandbox_id, input_tokens, output_tokens, cost_basis
            FROM runs WHERE run_id = ?
            """,
            (ctx_wait.run_id,),
        )
        assert r_backfill is not None
        assert str(r_backfill["status"]) == "completed"
        assert str(r_backfill["sandbox_id"]) == "ctr-test-123"
        assert int(r_backfill["input_tokens"]) == 123
        assert int(r_backfill["output_tokens"]) == 45
        aud_fin = rt.db.fetchone(
            """
            SELECT detail_json FROM audit_log
            WHERE resource_id = ? AND event_type = 'run.finished'
            ORDER BY occurred_at DESC LIMIT 1
            """,
            (ctx_wait.run_id,),
        )
        assert aud_fin is not None
        assert '"status": "completed"' in str(aud_fin["detail_json"])
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_codex_pr467_round2_review_regressions(tmp_path: pathlib.Path) -> None:
    """Lock PR #467 Round-2 findings: trigger skip, failed read retry, ext__* IDs, Stream-Tee."""
    from sourdough.company.triggers import create_trigger, evaluate_due_triggers

    rt, clock = make_mbt_runtime(tmp_path / "codex_r2_co", allow_loopback=True)
    srv, base_url = _start_stub_http(
        lambda _m, _p, _b: (500, "application/json", b'{"error":"upstream_down"}')
    )
    try:
        await init_company(rt, name="Round2 Co")
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build",
            harness="scripted",
            model="scripted-v1",
        )

        # 1) Duplicate-claim trigger advances `next_fire_at` instead of staying overdue
        trg = create_trigger(
            rt,
            agent_id=alice.agent_id,
            kind="timer",
            schedule_expr="60",
            work_template={"title": "Periodic check", "claim_key": "dup-claim-key"},
        )
        clock.advance(61)
        assert await evaluate_due_triggers(rt) == 1
        t_row_1 = rt.db.fetchone(
            "SELECT next_fire_at FROM triggers WHERE trigger_id = ?", (trg.trigger_id,)
        )
        assert t_row_1 is not None
        first_next = str(t_row_1["next_fire_at"])
        clock.advance(61)
        # Active work still holds `dup-claim-key` -> skips creation AND advances `next_fire_at`!
        assert await evaluate_due_triggers(rt) == 0
        t_row_2 = rt.db.fetchone(
            "SELECT next_fire_at FROM triggers WHERE trigger_id = ?", (trg.trigger_id,)
        )
        assert t_row_2 is not None
        assert str(t_row_2["next_fire_at"]) > first_next

        # 4) Failed read retries cleanly without entering `unknown`
        create_connector(
            rt,
            slug="flaky_read",
            kind="http",
            base_url=base_url,
        )
        w_q = create_work(
            rt,
            title="Failed read retry",
            instructions="Retry failed read",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_q = await bind_running_run_ctx(
            rt, work_id=w_q.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        act_fail = await execute_external_call(
            rt,
            work_id=w_q.work_id,
            run_id=ctx_q.run_id,
            agent_id=alice.agent_id,
            connector_slug="flaky_read",
            client_call_id="retry-read-1",
            method="GET",
            path="/status",
        )
        assert act_fail.status == "failed"
        act_fail_2 = await execute_external_call(
            rt,
            work_id=w_q.work_id,
            run_id=ctx_q.run_id,
            agent_id=alice.agent_id,
            connector_slug="flaky_read",
            client_call_id="retry-read-1",
            method="GET",
            path="/status",
        )
        assert act_fail_2.status == "failed"

        # 6) Repeated `ext__*` calls without `client_call_id` get distinct per-call IDs
        from unittest.mock import AsyncMock, patch

        from sourdough.company.mcp_tools import _handle_ext_tool

        seen_call_ids: list[str] = []

        async def _capture_ext(*_a: object, **kw: object) -> object:
            seen_call_ids.append(str(kw["client_call_id"]))
            return act_fail

        with patch(
            "sourdough.company.mcp_tools.execute_external_call",
            new=AsyncMock(side_effect=_capture_ext),
        ):
            await _handle_ext_tool(rt, ctx_q, "ext__flaky_read__get_item", {"id": 1})
            await _handle_ext_tool(rt, ctx_q, "ext__flaky_read__get_item", {"id": 2})
            await _handle_ext_tool(
                rt,
                ctx_q,
                "ext__flaky_read__get_item",
                {"id": 3, "client_call_id": "explicit-1"},
            )
        assert len(seen_call_ids) == 3
        assert seen_call_ids[0] != seen_call_ids[1]
        assert seen_call_ids[2] == "explicit-1"

        # 7) Zero-mutation Stream-Tee proxy forwards unmodified request bodies (no artificial
        #    max_output_tokens clamp) and blocks further calls once settled spend hits ceiling.
        import time

        from sourdough.domain.errors import BudgetExceededError
        from sourdough.platform.egress.llm_proxy import LlmBudgetProxy, RegisteredProxyGrant
        from sourdough.platform.egress.ssrf import SsrfPolicy

        seen_bodies: list[bytes] = []

        def _metering_llm(_m: str, _p: str, body: bytes) -> tuple[int, str, bytes]:
            seen_bodies.append(body)
            return (
                200,
                "application/json",
                json.dumps(
                    {
                        "id": "resp_1",
                        "model": "gpt-4o",
                        "usage": {"input_tokens": 20, "output_tokens": 20},
                    }
                ).encode("utf-8"),
            )

        llm_srv, llm_base = _start_stub_http(_metering_llm)
        try:
            proxy = LlmBudgetProxy(
                ssrf_policy=SsrfPolicy(is_production=False, allow_dev_loopback=True),
                scrubber=rt.scrubber,
                base_url_overrides={"openai": llm_base},
            )
            proxy.register_run(
                RegisteredProxyGrant(
                    token="conc-tok",
                    run_id="run_conc_1",
                    work_id=w_q.work_id,
                    agent_id=alice.agent_id,
                    provider="openai",
                    model="gpt-4o",
                    secret_plaintext="dummy-upstream-cred",
                    budget_remaining_micros=100,
                )
            )
            req_bytes = json.dumps({"model": "gpt-4o", "input": "hi"}).encode("utf-8")
            r1 = await proxy.forward(
                bearer_token="conc-tok",
                provider="openai",
                inference_path="v1/responses",
                body_bytes=req_bytes,
            )
            assert r1.status_code == 200
            # Request body MUST pass through byte-for-byte unmodified (zero clamping!)
            assert seen_bodies == [req_bytes]
            _, settled_micros, _ = proxy.get_run_telemetry("run_conc_1")
            assert settled_micros is not None
            assert settled_micros > 100
            # Next call is rejected immediately because actual settled spend exhausted budget!
            with pytest.raises(BudgetExceededError):
                await proxy.forward(
                    bearer_token="conc-tok",
                    provider="openai",
                    inference_path="v1/responses",
                    body_bytes=req_bytes,
                )
        finally:
            time.sleep(0.01)
            llm_srv.shutdown()
            llm_srv.server_close()
    finally:
        rt.db.close()
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_codex_pr467_round3_review_regressions(tmp_path: pathlib.Path) -> None:
    """Lock PR #467 Round-3 findings: dep wait, MCP pagination, signals, canonical UTC."""
    from sourdough.platform.egress.mcp_client import (
        _filter_and_sanitize_tools,
        _list_all_tools_bounded,
    )

    rt, _ = make_mbt_runtime(tmp_path / "codex_r3_co", allow_loopback=True)
    try:
        await init_company(rt, name="Round3 Co")
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build",
            harness="scripted",
            model="scripted-v1",
        )

        # 1) `wait_work` returns immediately when a waited dependency already failed/cancelled
        w_child_fail = create_work(
            rt,
            title="Failed child",
            instructions="Already failed",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        with rt.db.write_tx() as tx:
            tx.execute(
                "UPDATE work SET status = 'failed' WHERE work_id = ?", (w_child_fail.work_id,)
            )
        w_parent = create_work(
            rt,
            title="Parent waiting on failed child",
            instructions="Wait",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_par = await bind_running_run_ctx(
            rt, work_id=w_parent.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        dep_st, dep_detail = wait_work(
            rt,
            work_id=w_parent.work_id,
            run_id=ctx_par.run_id,
            wake_at="2026-06-15T12:00:00Z",
            wait_for_work_ids=[w_child_fail.work_id],
        )
        assert dep_st == "dependency_already_failed"
        assert dep_detail["failed_dependencies"] == [
            {"work_id": w_child_fail.work_id, "status": "failed"}
        ]

        # 2) Canonicalize non-canonical ISO-8601 timestamps & preserve signal correlation after wake
        conn_sig = create_connector(
            rt, slug="sig_conn", kind="http", base_url="https://hooks.example.com"
        )
        w_sig = create_work(
            rt,
            title="Signal correlated work",
            instructions="Wait for two signals",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            available_at="2026-06-15T10:00:00Z",
        )
        assert w_sig.available_at == "2026-06-15T10:00:00.000000Z"
        ctx_sig = await bind_running_run_ctx(
            rt, work_id=w_sig.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        wait_work(
            rt,
            work_id=w_sig.work_id,
            run_id=ctx_sig.run_id,
            wake_at="2026-06-15T13:00:00Z",
            connector_slug=conn_sig.slug,
            correlation_key="thread-42",
        )
        s1, _ = ingest_external_signal(
            rt,
            connector_slug=conn_sig.slug,
            external_event_id="ev-1",
            correlation_key="thread-42",
            occurred_at="2026-06-15T10:05:00Z",
            raw_body=b'{"step":1}',
            payload={"step": 1},
        )
        assert s1.routed_work_id == w_sig.work_id
        assert s1.occurred_at == "2026-06-15T10:05:00.000000Z"
        # Second signal on SAME correlation key while work is now `queued` MUST still route to it!
        s2, _ = ingest_external_signal(
            rt,
            connector_slug=conn_sig.slug,
            external_event_id="ev-2",
            correlation_key="thread-42",
            occurred_at="2026-06-15T10:06:00+00:00",
            raw_body=b'{"step":2}',
            payload={"step": 2},
        )
        assert s2.routed_work_id == w_sig.work_id
        w_sig_after = rt.db.fetchone(
            "SELECT latest_update_seq FROM work WHERE work_id = ?", (w_sig.work_id,)
        )
        assert w_sig_after is not None
        assert int(w_sig_after["latest_update_seq"]) == 2

        # 5) MCP schema sanitization preserves `pattern`/`enum`/`const` and paginates `nextCursor`
        conn_mcp = create_connector(
            rt,
            slug="mcp_p",
            kind="mcp",
            base_url="https://mcp.example.com",
        )
        long_pattern = "^" + ("A  B" * 300) + "$"
        t1 = mcp_types.Tool(name="page_tool_1", description="First", inputSchema={"type": "object"})
        t2 = mcp_types.Tool(
            name="page_tool_2",
            description="Second\x00   tool",
            inputSchema={
                "type": "object",
                "properties": {
                    "state": {
                        "type": "string",
                        "description": "Status   with\x00noise",
                        "enum": ["in  progress", "done"],
                        "pattern": long_pattern,
                    },
                    "fixed": {"const": "exact  spaces"},
                },
            },
        )

        class _PagedSession:
            async def list_tools(self, cursor: str | None = None) -> mcp_types.ListToolsResult:
                if cursor is None:
                    return mcp_types.ListToolsResult(tools=[t1], nextCursor="p2")
                return mcp_types.ListToolsResult(tools=[t2], nextCursor=None)

        import mcp

        paged_tools = await _list_all_tools_bounded(
            cast("mcp.ClientSession", _PagedSession()), connector_slug="mcp_p"
        )
        assert [t.name for t in paged_tools] == ["page_tool_1", "page_tool_2"]
        tools = _filter_and_sanitize_tools(conn_mcp, paged_tools, rt.scrubber)
        assert [t.name for t in tools] == ["page_tool_1", "page_tool_2"]
        props = cast("dict[str, dict[str, object]]", tools[1].input_schema["properties"])
        assert props["state"]["enum"] == ["in  progress", "done"]
        assert props["state"]["pattern"] == long_pattern
        assert props["fixed"]["const"] == "exact  spaces"
        assert props["state"]["description"] == "Status withnoise"
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_codex_pr467_round4_review_regressions(tmp_path: pathlib.Path) -> None:
    """Lock PR #467 Round-4 findings: Idempotency-Key, shared budget, triggers, decision stop."""
    import time

    from sourdough.company.mcp_tools import _handle_decision_tool
    from sourdough.company.triggers import create_trigger, evaluate_due_triggers
    from sourdough.domain.errors import BudgetExceededError
    from sourdough.platform.egress.llm_proxy import LlmBudgetProxy, RegisteredProxyGrant
    from sourdough.platform.egress.ssrf import SsrfPolicy

    rt, clock = make_mbt_runtime(tmp_path / "codex_r4_co", allow_loopback=True)
    seen_idem_headers: list[str | None] = []

    class _IdemHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            seen_idem_headers.append(self.headers.get("Idempotency-Key"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            raw = b'{"ok":true}'
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

    idem_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _IdemHandler)
    idem_port = int(idem_srv.server_address[1])
    threading.Thread(target=idem_srv.serve_forever, daemon=True).start()
    try:
        await init_company(rt, name="Round4 Co")
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build",
            harness="scripted",
            model="scripted-v1",
        )
        bob = create_agent(
            rt,
            slug="bob",
            name="Bob",
            mandate="Review",
            harness="scripted",
            model="scripted-v1",
        )
        w_ren = create_work(
            rt,
            title="HTTP idempotency",
            instructions="Post order",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_ren = await bind_running_run_ctx(
            rt, work_id=w_ren.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )

        # 1) HTTP write transmits server-authoritative `Idempotency-Key` header
        create_connector(
            rt,
            slug="idem_http",
            kind="http",
            base_url=f"http://127.0.0.1:{idem_port}",
            operation_rules=(
                {
                    "action_risk": "external_write",
                    "requires_approval": False,
                    "methods": ["POST"],
                    "path_prefix": "/v1/orders",
                },
            ),
        )
        act_w = await execute_external_call(
            rt,
            work_id=w_ren.work_id,
            run_id=ctx_ren.run_id,
            agent_id=alice.agent_id,
            connector_slug="idem_http",
            client_call_id="ord-1",
            method="POST",
            path="/v1/orders",
            body={"qty": 1},
            headers={"Idempotency-Key": "spoofed-by-caller"},
        )
        assert act_w.status == "succeeded"
        assert seen_idem_headers == [act_w.idempotency_key]

        # 3) Shared live inference budget across runs (`run_a` & `run_b`) settles immediately
        def _shared_llm(_m: str, _p: str, _body: bytes) -> tuple[int, str, bytes]:
            return (
                200,
                "application/json",
                b'{"id":"r","model":"gpt-4o","usage":{"input_tokens":20,"output_tokens":20}}',
            )

        llm_srv, llm_base = _start_stub_http(_shared_llm)
        try:
            proxy = LlmBudgetProxy(
                ssrf_policy=SsrfPolicy(is_production=False, allow_dev_loopback=True),
                scrubber=rt.scrubber,
                base_url_overrides={"openai": llm_base},
            )
            shared = (("company_daily:cmp:2026-06-15", 100, 0),)
            for rid, tok in (("run_a", "tok-a"), ("run_b", "tok-b")):
                proxy.register_run(
                    RegisteredProxyGrant(
                        token=tok,
                        run_id=rid,
                        work_id=w_ren.work_id,
                        agent_id=alice.agent_id,
                        provider="openai",
                        model="gpt-4o",
                        secret_plaintext="dummy-shared-cred",
                        budget_remaining_micros=100,
                        shared_scopes=shared,
                    )
                )
            req = b'{"model":"gpt-4o","input":"hi"}'
            await proxy.forward(
                bearer_token="tok-a",
                provider="openai",
                inference_path="v1/responses",
                body_bytes=req,
            )
            assert proxy.unsettled_scope_committed("company_daily:cmp:2026-06-15") > 100
            # Before DB settlement, run_a's live spend immediately blocks run_b on shared scope!
            with pytest.raises(BudgetExceededError):
                await proxy.forward(
                    bearer_token="tok-b",
                    provider="openai",
                    inference_path="v1/responses",
                    body_bytes=req,
                )
            proxy.mark_run_settled("run_a")
            assert proxy.unsettled_scope_committed("company_daily:cmp:2026-06-15") == 0
            # Settled spend remains enforced against run_b even after moving out of unsettled!
            with pytest.raises(BudgetExceededError):
                await proxy.forward(
                    bearer_token="tok-b",
                    provider="openai",
                    inference_path="v1/responses",
                    body_bytes=req,
                )
        finally:
            time.sleep(0.01)
            llm_srv.shutdown()
            llm_srv.server_close()

        # 3) Invalid trigger `work_template` rejected at creation; failing trigger isolated
        with pytest.raises(ValidationError) as exc_tpl:
            create_trigger(
                rt,
                agent_id=bob.agent_id,
                kind="timer",
                schedule_expr="60",
                work_template={"priority": "high"},
            )
        assert exc_tpl.value.code == "invalid_work_template"
        trg_bad = create_trigger(
            rt,
            agent_id=bob.agent_id,
            kind="timer",
            schedule_expr="60",
            work_template={"title": "Corrupt later"},
        )
        trg_ok = create_trigger(
            rt,
            agent_id=bob.agent_id,
            kind="timer",
            schedule_expr="60",
            work_template={"title": "Healthy trigger"},
        )
        with rt.db.write_tx() as tx:
            tx.execute(
                'UPDATE triggers SET work_template_json = \'{"priority":"bad"}\' '
                "WHERE trigger_id = ?",
                (trg_bad.trigger_id,),
            )
        clock.advance(61)
        assert await evaluate_due_triggers(rt) == 1
        bad_row = rt.db.fetchone(
            "SELECT consecutive_failures FROM triggers WHERE trigger_id = ?", (trg_bad.trigger_id,)
        )
        assert bad_row is not None
        assert int(bad_row["consecutive_failures"]) == 1
        assert trg_ok.trigger_id != trg_bad.trigger_id

        # 6) `_handle_decision_tool` checkpoints dirty clone into `wip_ref` before stopping
        w_dec = create_work(
            rt,
            title="Decision WIP",
            instructions="Edit then escalate",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_dec = await bind_running_run_ctx(
            rt, work_id=w_dec.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        (ctx_dec.work_clone_dir / "work").mkdir(parents=True, exist_ok=True)
        (ctx_dec.work_clone_dir / "work/wip_dec.txt").write_text(
            "saved-before-stop\n", encoding="utf-8"
        )
        await _handle_decision_tool(
            rt, ctx_dec, {"title": "Pick option", "summary": "Need input", "options": ["A", "B"]}
        )
        dec_row = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w_dec.work_id,))
        assert dec_row is not None
        assert str(dec_row["status"]) == "blocked"
        assert (ctx_dec.work_clone_dir / "work/wip_dec.txt").read_text(encoding="utf-8") == (
            "saved-before-stop\n"
        )
    finally:
        rt.db.close()
        idem_srv.shutdown()
        idem_srv.server_close()


class _FakeAcpProc:
    def __init__(self) -> None:
        self.killed = False

    @property
    def sandbox_id(self) -> str:
        return "fake-acp-1"

    @property
    def stdin(self) -> asyncio.StreamWriter | None:
        return None

    @property
    def stdout(self) -> asyncio.StreamReader | None:
        return None

    @property
    def stderr(self) -> asyncio.StreamReader | None:
        return None

    async def write_stdin_and_close(self, data: bytes) -> None:
        _ = data

    async def iter_stdout_lines(self) -> AsyncIterator[str]:
        empty: tuple[str, ...] = ()
        for line in empty:
            yield line

    async def iter_stderr_lines(self) -> AsyncIterator[str]:
        yield "noisy-acp-warning-1"
        yield "noisy-acp-warning-2"

    async def wait(self) -> int:
        return 0

    async def kill(self) -> None:
        self.killed = True

    async def cleanup(self) -> None:
        return None


@pytest.mark.asyncio
async def test_acp_pump_drains_stderr_concurrently(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ACP pump must drain stderr concurrently while `run_acp_session` is active."""
    import asyncio

    from sourdough.domain.types import GuestPaths, WorkerRunSpec
    from sourdough.platform.harnesses import runner as runner_mod
    from sourdough.platform.harnesses.acp import AcpHarnessDriver
    from sourdough.platform.harnesses.registry import HarnessInvocation
    from sourdough.platform.harnesses.usage import UsageAccumulator

    stderr_drained = asyncio.Event()
    logs: list[str] = []
    proc = _FakeAcpProc()

    async def _fake_acp_session(**kwargs: object) -> None:
        _ = kwargs
        # Would deadlock/timeout if `_pump_sandbox_process` didn't drain stderr concurrently.
        await asyncio.wait_for(stderr_drained.wait(), timeout=2.0)

    def _on_log(line: str) -> None:
        logs.append(line)
        if line == "[stderr] noisy-acp-warning-2":
            stderr_drained.set()

    monkeypatch.setattr(runner_mod, "run_acp_session", _fake_acp_session)
    spec = WorkerRunSpec(
        run_id="run_acp",
        work_id="wrk_acp",
        agent_id="agt_acp",
        agent_slug="alice",
        harness="acp",
        harness_options=(),
        model="acp-v1",
        prompt="hello",
        work_dir=tmp_path,
        company_clone_dir=None,
        worker_plane_url="http://127.0.0.1:1",
        mcp_token="tok",
        llm_proxy_token=None,
        llm_provider=None,
        log_path=tmp_path / "acp.log",
        timeout_seconds=30,
        trace_id="trace_acp",
    )
    rc = await runner_mod._pump_sandbox_process(
        proc=proc,
        driver=AcpHarnessDriver(),
        inv=HarnessInvocation(command=("acp",), env=(), use_acp_stdio=True),
        spec=spec,
        guest=GuestPaths(work_dir=str(tmp_path)),
        acc=UsageAccumulator(),
        on_log=_on_log,
    )
    assert rc == 0
    assert proc.killed is True
    assert "[stderr] noisy-acp-warning-1" in logs
    assert "[stderr] noisy-acp-warning-2" in logs


@pytest.mark.asyncio
async def test_issue_468_hardening_regressions(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock Issue #468: MCP idempotency, connector validation, natural exit, retire wake."""
    from sourdough.company.company import update_agent
    from sourdough.company.mcp_tools import _handle_ext_tool
    from sourdough.company.outbound import list_connectors
    from sourdough.company.runtime import row_to_agent

    rt, _ = make_mbt_runtime(tmp_path / "issue_468_co", allow_loopback=True)
    try:
        await init_company(rt, name="Hardening 468 Co")
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build",
            harness="scripted",
            model="scripted-v1",
            allowed_connectors=("orders_mcp",),
        )
        bob = create_agent(
            rt,
            slug="bob",
            name="Bob",
            mandate="Assist",
            harness="scripted",
            model="scripted-v1",
        )

        # 1) Connector validation rejects malformed nested rules before committing any row
        with pytest.raises(ValidationError) as exc_op:
            create_connector(
                rt,
                slug="bad_ops",
                kind="http",
                base_url="https://api.example.com",
                operation_rules=({},),
            )
        assert exc_op.value.code == "invalid_connector_config"
        with pytest.raises(ValidationError):
            create_connector(
                rt,
                slug="bad_wp",
                kind="http",
                base_url="https://api.example.com",
                default_write_policy=cast("WritePolicy", "deny"),
            )
        with pytest.raises(ValidationError):
            create_connector(
                rt,
                slug="bad_auth",
                kind="http",
                base_url="https://api.example.com",
                auth_injection={"kind": "unsupported"},
            )
        assert list_connectors(rt) == ()

        # 2) Mediated MCP writes preserve retry idempotency while reads still execute freshly
        create_connector(
            rt,
            slug="orders_mcp",
            kind="mcp",
            base_url="https://mcp.example.com",
            operation_rules=(
                {"action_risk": "read", "requires_approval": False, "tool_name": "get_quote"},
                {
                    "action_risk": "external_write",
                    "requires_approval": False,
                    "tool_name": "create_order",
                },
            ),
        )
        upstream_calls: list[tuple[str, dict[str, object]]] = []

        async def _fake_call_mcp(
            _conn: object,
            *,
            tool_name: str,
            arguments: dict[str, object],
            **_kw: object,
        ) -> dict[str, object]:
            upstream_calls.append((tool_name, dict(arguments)))
            return {"is_error": False, "content": [{"type": "text", "text": "ok"}]}

        monkeypatch.setattr("sourdough.company.outbound.call_mcp_tool", _fake_call_mcp)
        w_mcp = create_work(
            rt,
            title="MCP idempotency",
            instructions="Order once",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_mcp = await bind_running_run_ctx(
            rt, work_id=w_mcp.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        r1 = await _handle_ext_tool(rt, ctx_mcp, "ext__orders_mcp__create_order", {"sku": "A"})
        r2 = await _handle_ext_tool(rt, ctx_mcp, "ext__orders_mcp__create_order", {"sku": "A"})
        r3 = await _handle_ext_tool(rt, ctx_mcp, "ext__orders_mcp__create_order", {"sku": "B"})
        q1 = await _handle_ext_tool(rt, ctx_mcp, "ext__orders_mcp__get_quote", {"sym": "BTC"})
        q2 = await _handle_ext_tool(rt, ctx_mcp, "ext__orders_mcp__get_quote", {"sym": "BTC"})
        assert r1["external_action_id"] == r2["external_action_id"]
        assert r3["external_action_id"] != r1["external_action_id"]
        assert q1["external_action_id"] != q2["external_action_id"]
        assert len(upstream_calls) == 4

        # 3) Natural exit settles cleanly to `done`
        w_zdiff = create_work(
            rt,
            title="Zero-diff natural exit",
            instructions="Exit cleanly",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_zdiff = await bind_running_run_ctx(
            rt, work_id=w_zdiff.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        with rt.db.write_tx() as tx:
            w_z_row = tx.fetchone("SELECT * FROM work WHERE work_id = ?", (w_zdiff.work_id,))
            a_z_row = tx.fetchone("SELECT * FROM agents WHERE agent_id = ?", (alice.agent_id,))
            assert w_z_row is not None
            assert a_z_row is not None
            st_z = _settle_natural_exit_tx(
                rt,
                tx,
                work=row_to_work(dict(w_z_row)),
                agent=row_to_agent(dict(a_z_row)),
                trace_id=ctx_zdiff.trace_id,
                now=rt.now_iso(),
                observed_update_seq=ctx_zdiff.observed_update_seq,
            )
        assert st_z == "done"

        # 4) Retiring an agent wakes waiting dependents of its cancelled queued work
        w_child = create_work(
            rt,
            title="Child owned by Bob",
            instructions="Do subtask",
            origin="founder",
            trust_level="founder",
            agent_id=bob.agent_id,
        )
        w_parent = create_work(
            rt,
            title="Parent waiting on Bob",
            instructions="Continue after Bob",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            depends_on=(w_child.work_id,),
        )
        with rt.db.write_tx() as tx:
            tx.execute("UPDATE work SET status = 'waiting' WHERE work_id = ?", (w_parent.work_id,))
        update_agent(rt, bob.agent_id, status="retired")
        r_child = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w_child.work_id,))
        r_parent = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w_parent.work_id,))
        assert r_child is not None
        assert str(r_child["status"]) == "cancelled"
        assert r_parent is not None
        assert str(r_parent["status"]) == "queued"
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_subprocess_sandbox_drains_oversized_lines() -> None:
    """SubprocessSandboxProcess drains >64 KiB stdout/stderr lines without StreamReader errors."""
    import asyncio
    import sys

    from sourdough.platform.sandbox.env_policy import (
        SubprocessSandboxProcess,
        _iter_bounded_stream_lines,
    )

    script = (
        "import json, sys; "
        "big = 'x' * 75000; "
        "print(json.dumps({'type': 'done', 'payload': big}), flush=True); "
        "print('tail-out', flush=True); "
        "print('e' * 75000, file=sys.stderr, flush=True); "
        "print('tail-err', file=sys.stderr, flush=True)"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    wrapped = SubprocessSandboxProcess(sandbox_id="oversized-test", proc=proc)

    async def _collect_out() -> list[str]:
        return [line async for line in wrapped.iter_stdout_lines()]

    async def _collect_err() -> list[str]:
        return [line async for line in wrapped.iter_stderr_lines()]

    out_lines, err_lines = await asyncio.gather(_collect_out(), _collect_err())
    assert await wrapped.wait() == 0
    assert len(out_lines) == 2
    parsed = json.loads(out_lines[0])
    assert parsed["type"] == "done"
    assert len(parsed["payload"]) == 75000
    assert out_lines[1] == "tail-out"
    assert len(err_lines) == 2
    assert len(err_lines[0]) == 75000
    assert err_lines[1] == "tail-err"

    # Also verify bounded truncation when a line exceeds max_line_bytes
    reader = asyncio.StreamReader()
    reader.feed_data((b"a" * 500) + b"\nshort\n")
    reader.feed_eof()
    bounded = [line async for line in _iter_bounded_stream_lines(reader, max_line_bytes=64)]
    assert bounded == [f"{'a' * 64}...[truncated]", "short"]

    # Exact max_line_bytes chunk boundary and max_line_bytes=0 empty lines must not corrupt
    exact_reader = asyncio.StreamReader()
    exact_reader.feed_data(b"abcd\n")
    exact_reader.feed_eof()
    exact = [
        line
        async for line in _iter_bounded_stream_lines(exact_reader, max_line_bytes=4, chunk_size=4)
    ]
    assert exact == ["abcd"]
    zero_reader = asyncio.StreamReader()
    zero_reader.feed_data(b"\n\n")
    zero_reader.feed_eof()
    zeros = [line async for line in _iter_bounded_stream_lines(zero_reader, max_line_bytes=0)]
    assert zeros == ["", ""]


@pytest.mark.asyncio
async def test_issue_468_skeptic_edge_cases(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock skeptic audit edge cases: pin/auth/reconcile/URL validation, pointer retry, retire."""
    from sourdough.company.company import update_agent
    from sourdough.company.mcp_tools import _handle_ext_tool
    from sourdough.company.outbound import update_connector

    rt, _ = make_mbt_runtime(tmp_path / "issue_468_edge_co", allow_loopback=True)
    try:
        await init_company(
            rt,
            name="Edge 468 Co",
            policy=CompanyPolicy(
                financial_auto_approve_micros=10_000,
                financial_monthly_limit_micros=50_000,
            ),
        )
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build",
            harness="scripted",
            model="scripted-v1",
            allowed_connectors=("pay_mcp",),
        )
        bob = create_agent(
            rt,
            slug="bob",
            name="Bob",
            mandate="Subtask",
            harness="scripted",
            model="scripted-v1",
        )

        # 1) Connector validation rejects non-ASCII auth, basic ':', bad URLs, empty HTTP reconcile
        with pytest.raises(ValidationError):
            create_connector(rt, slug="bad_edge", kind="http", base_url="https://[bad")
        with pytest.raises(ValidationError):
            create_connector(
                rt, slug="bad_edge", kind="http", base_url="https://api.example.com:99999"
            )
        with pytest.raises(ValidationError):
            create_connector(
                rt,
                slug="bad_edge",
                kind="http",
                base_url="https://api.example.com",
                reconcile_rules=({},),
            )
        with pytest.raises(ValidationError):
            create_connector(
                rt,
                slug="bad_edge",
                kind="http",
                base_url="https://api.example.com",
                auth_injection={"kind": "header", "header": "X-Key", "prefix": "Bearer \u2603 "},
            )
        with pytest.raises(ValidationError):
            create_connector(
                rt,
                slug="bad_edge",
                kind="http",
                base_url="https://api.example.com",
                auth_injection={"kind": "basic", "username": "alice:injected"},
            )

        # 2) update_connector validates default_write_policy
        pay_conn = create_connector(
            rt,
            slug="pay_mcp",
            kind="mcp",
            base_url="https://pay.example.com",
            operation_rules=(
                {
                    "action_risk": "financial",
                    "requires_approval": False,
                    "tool_name": "charge",
                    "amount_json_pointer": "/amount",
                },
            ),
        )
        with pytest.raises(ValidationError):
            update_connector(
                rt, pay_conn.connector_id, default_write_policy=cast("WritePolicy", "")
            )
        with pytest.raises(ValidationError):
            update_connector(
                rt, pay_conn.connector_id, default_write_policy=cast("WritePolicy", "deny")
            )

        # 2b) amount_json_pointer and reconcile_rules preserve significant whitespace verbatim
        ws_ptr_conn = create_connector(
            rt,
            slug="ws_ptr_http",
            kind="http",
            base_url="https://api.example.com",
            operation_rules=(
                {
                    "action_risk": "financial",
                    "requires_approval": False,
                    "methods": ["POST"],
                    "path_prefix": "/charge",
                    "amount_json_pointer": "/amount ",
                },
            ),
            reconcile_rules=(
                {
                    "method": "GET",
                    "path_template": "/charges/{idempotency_key}",
                    "committed_field": "status ",
                    "committed_values": ["done "],
                },
            ),
        )
        assert ws_ptr_conn.operation_rules[0].amount_json_pointer == "/amount "
        assert ws_ptr_conn.reconcile_rules[0].committed_field == "status "
        assert ws_ptr_conn.reconcile_rules[0].committed_values == ("done ",)

        # 3) MCP financial tool with amount_json_pointer deduplicates retries omitting amount_micros
        calls = 0

        async def _fake_pay(*_a: object, **_kw: object) -> dict[str, object]:
            nonlocal calls
            calls += 1
            return {"is_error": False, "content": [{"type": "text", "text": "paid"}]}

        monkeypatch.setattr("sourdough.company.outbound.call_mcp_tool", _fake_pay)
        w_pay = create_work(
            rt,
            title="Pay once",
            instructions="Charge 5000",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_pay = await bind_running_run_ctx(
            rt, work_id=w_pay.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        p1 = await _handle_ext_tool(
            rt, ctx_pay, "ext__pay_mcp__charge", {"amount": 5000, "amount_micros": 5000}
        )
        p2 = await _handle_ext_tool(rt, ctx_pay, "ext__pay_mcp__charge", {"amount": 5000})
        assert p1["external_action_id"] == p2["external_action_id"]
        assert calls == 1

        # 4) Retiring Bob cancels Bob's waiting/blocked work (no zombie), unblocks Alice's queued
        #    dep, and preserves pending reconciliation proposals for `unknown` external actions
        w_bob_child = create_work(
            rt,
            title="Bob child",
            instructions="Step 1",
            origin="founder",
            trust_level="founder",
            agent_id=bob.agent_id,
        )
        w_bob_wait = create_work(
            rt,
            title="Bob waiting parent",
            instructions="Step 2",
            origin="founder",
            trust_level="founder",
            agent_id=bob.agent_id,
            depends_on=(w_bob_child.work_id,),
        )
        w_bob_unk = create_work(
            rt,
            title="Bob unknown financial write",
            instructions="Needs founder reconciliation",
            origin="founder",
            trust_level="founder",
            agent_id=bob.agent_id,
        )
        ctx_bob_unk = await bind_running_run_ctx(
            rt, work_id=w_bob_unk.work_id, agent_id=bob.agent_id, agent_slug="bob"
        )
        now_iso = rt.now_iso()
        with rt.db.write_tx() as tx:
            tx.execute(
                "UPDATE work SET status = 'waiting' WHERE work_id = ?", (w_bob_wait.work_id,)
            )
            tx.execute("UPDATE work SET status = 'blocked' WHERE work_id = ?", (w_bob_unk.work_id,))
            tx.execute(
                """
                INSERT INTO external_actions (
                  external_action_id, idempotency_key, work_id, run_id, agent_id, connector_id,
                  action_risk, amount_micros, budget_window_key, budget_reserved, method, path,
                  request_sha256, request_json, status, reconcile_probe_status, created_at,
                  updated_at
                ) VALUES (
                  'act_bob_unk', 'idem_bob_unk', ?, ?, ?, ?, 'financial', 5000, '2026-06', 1,
                  'MCP', 'charge', 'sha_unk', '{}', 'unknown', 'inconclusive', ?, ?
                )
                """,
                (
                    w_bob_unk.work_id,
                    ctx_bob_unk.run_id,
                    bob.agent_id,
                    pay_conn.connector_id,
                    now_iso,
                    now_iso,
                ),
            )
            tx.execute(
                """
                INSERT INTO proposals (
                  proposal_id, work_id, run_id, agent_id, external_action_id, stop_kind,
                  action_kind, title, summary, payload_sha256, payload_json, status,
                  fulfillment_status, created_at
                ) VALUES (
                  'prp_bob_unk', ?, ?, ?, 'act_bob_unk', 'unresolvable_deadlock',
                  'external_action', 'Reconcile unknown charge', 'Verify upstream',
                  'sha_prp_unk', '{}', 'pending', 'none', ?
                )
                """,
                (w_bob_unk.work_id, ctx_bob_unk.run_id, bob.agent_id, now_iso),
            )
        w_alice_queued = create_work(
            rt,
            title="Alice queued dependent",
            instructions="After Bob",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            depends_on=(w_bob_wait.work_id,),
        )
        w_alice_queued_2 = create_work(
            rt,
            title="Alice second queued dependent",
            instructions="Also after Bob",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            depends_on=(w_bob_wait.work_id,),
        )
        monkeypatch.setattr("sourdough.company.company._RETIRE_CANCEL_BATCH_LIMIT", 1)
        monkeypatch.setattr("sourdough.company.work._DEP_WAKE_BATCH_LIMIT", 1)
        update_agent(rt, bob.agent_id, status="retired")
        r_bc = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w_bob_child.work_id,))
        r_bw = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w_bob_wait.work_id,))
        r_aq = rt.db.fetchone(
            "SELECT status, depends_on_json FROM work WHERE work_id = ?",
            (w_alice_queued.work_id,),
        )
        r_aq2 = rt.db.fetchone(
            "SELECT status, depends_on_json FROM work WHERE work_id = ?",
            (w_alice_queued_2.work_id,),
        )
        r_prp_unk = rt.db.fetchone("SELECT status FROM proposals WHERE proposal_id = 'prp_bob_unk'")
        assert r_bc is not None
        assert str(r_bc["status"]) == "cancelled"
        assert r_bw is not None
        assert str(r_bw["status"]) == "cancelled"
        assert r_aq is not None
        assert str(r_aq["status"]) == "queued"
        assert json.loads(str(r_aq["depends_on_json"])) == []
        assert r_aq2 is not None
        assert str(r_aq2["status"]) == "queued"
        assert json.loads(str(r_aq2["depends_on_json"])) == []
        assert r_prp_unk is not None
        assert str(r_prp_unk["status"]) == "pending"
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_issue_470_start_recover_resumes_retired_agent_drain(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`start_recover` resumes bounded cancellation of leftover retired-agent work idempotently."""
    rt, _ = make_mbt_runtime(tmp_path / "issue_470_co", allow_loopback=True)
    try:
        await init_company(rt, name="Recover 470 Co")
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build",
            harness="scripted",
            model="scripted-v1",
        )
        bob = create_agent(
            rt,
            slug="bob",
            name="Bob",
            mandate="Legacy",
            harness="scripted",
            model="scripted-v1",
        )
        w_b1 = create_work(
            rt,
            title="Bob backlog 1",
            instructions="Item 1",
            origin="founder",
            trust_level="founder",
            agent_id=bob.agent_id,
        )
        w_b2 = create_work(
            rt,
            title="Bob backlog 2",
            instructions="Second item",
            origin="founder",
            trust_level="founder",
            agent_id=bob.agent_id,
        )
        w_b3 = create_work(
            rt,
            title="Bob waiting item",
            instructions="Waiting item",
            origin="founder",
            trust_level="founder",
            agent_id=bob.agent_id,
        )
        w_b_blk = create_work(
            rt,
            title="Bob blocked proposal",
            instructions="Awaiting founder",
            origin="founder",
            trust_level="founder",
            agent_id=bob.agent_id,
        )
        w_a_wait = create_work(
            rt,
            title="Alice waiting on Bob",
            instructions="Resume after Bob",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            depends_on=(w_b1.work_id,),
        )
        w_a_queued = create_work(
            rt,
            title="Alice queued on Bob",
            instructions="Also depends on Bob",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            depends_on=(w_b3.work_id,),
        )
        # Simulate crash right after tx 1 marked Bob retired while 3 queued/waiting items remain
        with rt.db.write_tx() as tx:
            tx.execute("UPDATE agents SET status = 'retired' WHERE agent_id = ?", (bob.agent_id,))
            tx.execute("UPDATE work SET status = 'waiting' WHERE work_id = ?", (w_b3.work_id,))
            tx.execute("UPDATE work SET status = 'blocked' WHERE work_id = ?", (w_b_blk.work_id,))
            tx.execute("UPDATE work SET status = 'waiting' WHERE work_id = ?", (w_a_wait.work_id,))

        monkeypatch.setattr("sourdough.company.company._RETIRE_CANCEL_BATCH_LIMIT", 1)
        rt.wakeup_event.clear()
        res = await start_recover(rt)
        assert res["retired_work_cancelled"] == 3
        assert rt.wakeup_event.is_set()
        for wid in (w_b1.work_id, w_b2.work_id, w_b3.work_id):
            row = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (wid,))
            assert row is not None
            assert str(row["status"]) == "cancelled"
        blk_row = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w_b_blk.work_id,))
        assert blk_row is not None
        assert str(blk_row["status"]) == "blocked"
        for wid in (w_a_wait.work_id, w_a_queued.work_id):
            row = rt.db.fetchone(
                "SELECT status, depends_on_json FROM work WHERE work_id = ?", (wid,)
            )
            assert row is not None
            assert str(row["status"]) == "queued"
            assert json.loads(str(row["depends_on_json"])) == []

        # Alice can create fresh work cleanly after Bob's retirement
        w_reclaim = create_work(
            rt,
            title="Alice follow-up",
            instructions="Continue work",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        assert w_reclaim.status == "queued"

        # Repeated recovery is strictly idempotent and does not fire spurious wakeup
        rt.wakeup_event.clear()
        res2 = await start_recover(rt)
        assert res2["retired_work_cancelled"] == 0
        assert not rt.wakeup_event.is_set()

        # Un-retired agent drain must be a safe no-op (no infinite loop, no false dependent wake)
        from sourdough.company.company import _drain_retired_agent_work

        w_a_dep = create_work(
            rt,
            title="Depends on Alice active work",
            instructions="Must stay waiting",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            depends_on=(w_reclaim.work_id,),
        )
        with rt.db.write_tx() as tx:
            tx.execute("UPDATE work SET status = 'waiting' WHERE work_id = ?", (w_a_dep.work_id,))
        assert _drain_retired_agent_work(rt, agent_id=alice.agent_id) == 0
        r_adep = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w_a_dep.work_id,))
        assert r_adep is not None
        assert str(r_adep["status"]) == "waiting"

        # Paused start_recover preserves retired agent work with unprobed `unknown` external write
        carol = create_agent(
            rt,
            slug="carol",
            name="Carol",
            mandate="Payments",
            harness="scripted",
            model="scripted-v1",
        )
        conn_u = create_connector(
            rt, slug="unk_probe", kind="http", base_url="https://api.example.com"
        )
        w_b_unk = create_work(
            rt,
            title="Carol unprobed unknown write",
            instructions="Wait for probe",
            origin="founder",
            trust_level="founder",
            agent_id=carol.agent_id,
        )
        ctx_b_unk = await bind_running_run_ctx(
            rt, work_id=w_b_unk.work_id, agent_id=carol.agent_id, agent_slug="carol"
        )
        now_iso = rt.now_iso()
        with rt.db.write_tx() as tx:
            tx.execute("UPDATE agents SET status = 'retired' WHERE agent_id = ?", (carol.agent_id,))
            tx.execute(
                "UPDATE company SET status = 'paused', updated_at = ? WHERE singleton_slot = 1",
                (now_iso,),
            )
            tx.execute("UPDATE work SET status = 'queued' WHERE work_id = ?", (w_b_unk.work_id,))
            tx.execute(
                """
                INSERT INTO external_actions (
                  external_action_id, idempotency_key, work_id, run_id, agent_id, connector_id,
                  action_risk, amount_micros, budget_window_key, budget_reserved, method, path,
                  request_sha256, request_json, status, reconcile_probe_status, created_at,
                  updated_at
                ) VALUES (
                  'act_470_unk', 'idem_470_unk', ?, ?, ?, ?, 'external_write', NULL, NULL, 0,
                  'POST', '/v1/op', 'sha_470', '{}', 'unknown', 'none', ?, ?
                )
                """,
                (
                    w_b_unk.work_id,
                    ctx_b_unk.run_id,
                    carol.agent_id,
                    conn_u.connector_id,
                    now_iso,
                    now_iso,
                ),
            )
        res_paused = await start_recover(rt)
        assert res_paused["retired_work_cancelled"] == 0
        r_bunk = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w_b_unk.work_id,))
        assert r_bunk is not None
        assert str(r_bunk["status"]) == "queued"
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_graceful_post_settlement_drain_and_live_mcp_discovery_cache(
    tmp_path: pathlib.Path,
) -> None:
    """Verify single-turn drain preserves clean exit & 60s MCP cache respects invalidation."""
    import asyncio
    from unittest.mock import AsyncMock, patch

    from sourdough.company.outbound import revoke_secret, update_connector
    from sourdough.platform.egress.mcp_client import DiscoveredMcpTool

    rt, clock = make_mbt_runtime(tmp_path / "drain_cache_co", allow_loopback=True)
    rt.settlement_grace_seconds = 0.25
    try:
        await init_company(rt, name="Drain Cache Co")
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build",
            harness="scripted",
            model="scripted-v1",
        )
        sec = upsert_secret(rt, slug="ext_mcp_sec", scope="connector", plaintext="mcp-sec-v1")
        conn = create_connector(
            rt,
            slug="ext_mcp",
            kind="mcp",
            base_url="http://127.0.0.1:9999/mcp",
            secret_slug="ext_mcp_sec",
            operation_rules=(
                {"action_risk": "read", "requires_approval": False, "tool_name": "read_item"},
                {
                    "action_risk": "external_write",
                    "requires_approval": False,
                    "tool_name": "write_item",
                },
            ),
        )
        sample_tools = (
            DiscoveredMcpTool(name="read_item", description="Read", input_schema={}),
            DiscoveredMcpTool(name="write_item", description="Write", input_schema={}),
        )
        mock_disc = AsyncMock(return_value=sample_tools)
        with patch("sourdough.company.outbound.discover_mcp_tools", new=mock_disc):
            # First call populates cache; second call within 60s hits cache
            t1 = await discover_visible_mcp_tools(rt, agent_id=alice.agent_id)
            t2 = await discover_visible_mcp_tools(rt, agent_id=alice.agent_id)
            assert len(t1) == 2
            assert len(t2) == 2
            assert mock_disc.await_count == 1

            # TTL expiry (61s) refreshes cache
            clock.advance(61)
            await discover_visible_mcp_tools(rt, agent_id=alice.agent_id)
            assert mock_disc.await_count == 2

            # `update_connector` invalidates cache immediately
            update_connector(rt, conn.connector_id, enabled=True)
            await discover_visible_mcp_tools(rt, agent_id=alice.agent_id)
            assert mock_disc.await_count == 3

            # Connector secret rotation invalidates cache immediately
            upsert_secret(rt, slug="ext_mcp_sec", scope="connector", plaintext="mcp-sec-v2")
            await discover_visible_mcp_tools(rt, agent_id=alice.agent_id)
            assert mock_disc.await_count == 4

            # Upstream discovery failure is never cached and clears stale cache
            from sourdough.domain.errors import ExternalGatewayError

            mock_disc.side_effect = ExternalGatewayError(
                "mcp_discovery_failed", "upstream_mcp_unreachable"
            )
            clock.advance(61)
            t_err = await discover_visible_mcp_tools(rt, agent_id=alice.agent_id)
            assert t_err == []
            mock_disc.side_effect = None
            t_recover = await discover_visible_mcp_tools(rt, agent_id=alice.agent_id)
            assert len(t_recover) == 2
            assert mock_disc.await_count == 6

            # Concurrent invalidation drops stale write-back via generation guard
            stale_gen = rt.mcp_tool_cache_generation()
            rt.invalidate_mcp_tool_cache(conn.connector_id)
            rt.set_cached_mcp_tools(
                conn.connector_id,
                fingerprint="stale-fp",
                now_ts=clock.now().timestamp(),
                tools=sample_tools,
                expected_gen=stale_gen,
            )
            assert (
                rt.get_cached_mcp_tools(
                    conn.connector_id,
                    fingerprint="stale-fp",
                    now_ts=clock.now().timestamp(),
                )
                is None
            )

            # Revoked secret blocks cached tools immediately
            revoke_secret(rt, sec.secret_id)
            assert await discover_visible_mcp_tools(rt, agent_id=alice.agent_id) == []

        # 2) Graceful post-settlement drain: 1 closing LLM call allowed, 2nd call rejected,
        #    active run finishes cleanly without kill; stalled run is killed after grace window.
        llm_calls = 0

        def _ok_llm(_m: str, _p: str, _b: bytes) -> tuple[int, str, bytes]:
            nonlocal llm_calls
            llm_calls += 1
            return (
                200,
                "application/json",
                b'{"id":"r","model":"gpt-4o-mini","usage":{"input_tokens":50,"output_tokens":20}}',
            )

        llm_srv, llm_base = _start_stub_http(_ok_llm)
        try:
            rt.llm_proxy = LlmBudgetProxy(
                ssrf_policy=SsrfPolicy(is_production=False, allow_dev_loopback=True),
                scrubber=rt.scrubber,
                base_url_overrides={"openai": llm_base},
            )
            # Active scripted run that yields briefly, makes 1 closing LLM call, then exits 0
            clean_evt = asyncio.Event()

            async def _clean_script(_spec: WorkerRunSpec) -> WorkerRunResult:
                await clean_evt.wait()
                # Closing LLM call #1 succeeds during drain
                r = await rt.llm_proxy.forward(
                    bearer_token="drain-tok-1",
                    provider="openai",
                    inference_path="v1/responses",
                    body_bytes=b'{"model":"gpt-4o-mini","input":"closing"}',
                )
                assert r.status_code == 200
                # Call #2 during drain MUST be rejected with 401 run_draining
                with pytest.raises(UnauthorizedError) as exc_d:
                    await rt.llm_proxy.forward(
                        bearer_token="drain-tok-1",
                        provider="openai",
                        inference_path="v1/responses",
                        body_bytes=b'{"model":"gpt-4o-mini","input":"loop"}',
                    )
                assert exc_d.value.code == "run_draining"
                return WorkerRunResult(
                    exit_code=0,
                    usage=r.usage,
                    cost_micros=r.cost_micros,
                    cost_basis="exact_proxy",
                )

            rt.llm_proxy.register_run(
                RegisteredProxyGrant(
                    token="drain-tok-1",
                    run_id="run_drain_clean",
                    work_id="wrk_dc",
                    agent_id=alice.agent_id,
                    provider="openai",
                    model="gpt-4o-mini",
                    secret_plaintext="sk-drain-1",
                    budget_remaining_micros=1_000_000,
                )
            )
            spec_clean = WorkerRunSpec(
                run_id="run_drain_clean",
                work_id="wrk_dc",
                agent_id=alice.agent_id,
                agent_slug="alice",
                harness="scripted",
                harness_options=(),
                model="scripted-v1",
                prompt="clean-drain-test",
                work_dir=tmp_path,
                company_clone_dir=None,
                worker_plane_url="http://127.0.0.1:4311",
                mcp_token="mcp-drain-1",
                llm_proxy_token="drain-tok-1",
                llm_provider="openai",
                log_path=tmp_path / "drain_clean.jsonl",
                timeout_seconds=10,
                trace_id="0" * 32,
                writable=True,
                internal_network="none",
            )
            with patch(
                "sourdough.platform.harnesses.runner.execute_scripted_run",
                new=_clean_script,
            ):
                run_task = asyncio.create_task(rt.worker.run(spec_clean))
                await asyncio.sleep(0.02)
                assert rt.worker.is_run_active("run_drain_clean")
                rt.schedule_run_termination("run_drain_clean")
                clean_evt.set()
                res_clean = await asyncio.wait_for(run_task, timeout=2.0)
                await asyncio.sleep(0.05)
            assert res_clean.exit_code == 0
            assert res_clean.killed is False
            assert res_clean.usage.input_tokens == 50
            assert llm_calls == 1
            # After clean exit, LLM token is revoked
            with pytest.raises(UnauthorizedError):
                await rt.llm_proxy.forward(
                    bearer_token="drain-tok-1",
                    provider="openai",
                    inference_path="v1/responses",
                    body_bytes=b'{"model":"gpt-4o-mini"}',
                )

            # Stalled run exceeding settlement_grace_seconds is force-killed cleanly
            async def _hang_script(_spec: WorkerRunSpec) -> WorkerRunResult:
                await asyncio.sleep(30.0)
                return WorkerRunResult(
                    exit_code=0, usage=TokenUsage(), cost_micros=0, cost_basis="exact_proxy"
                )

            rt.llm_proxy.register_run(
                RegisteredProxyGrant(
                    token="drain-tok-hang",
                    run_id="run_drain_hang",
                    work_id="wrk_dh",
                    agent_id=alice.agent_id,
                    provider="openai",
                    model="gpt-4o-mini",
                    secret_plaintext="sk-drain-2",
                    budget_remaining_micros=1_000_000,
                )
            )
            spec_hang = WorkerRunSpec(
                run_id="run_drain_hang",
                work_id="wrk_dh",
                agent_id=alice.agent_id,
                agent_slug="alice",
                harness="scripted",
                harness_options=(),
                model="scripted-v1",
                prompt="hang-drain-test",
                work_dir=tmp_path,
                company_clone_dir=None,
                worker_plane_url="http://127.0.0.1:4311",
                mcp_token="mcp-drain-hang",
                llm_proxy_token="drain-tok-hang",
                llm_provider="openai",
                log_path=tmp_path / "drain_hang.jsonl",
                timeout_seconds=10,
                trace_id="0" * 32,
                writable=True,
                internal_network="none",
            )
            with patch(
                "sourdough.platform.harnesses.runner.execute_scripted_run",
                new=_hang_script,
            ):
                hang_task = asyncio.create_task(rt.worker.run(spec_hang))
                await asyncio.sleep(0.02)
                rt.schedule_run_termination("run_drain_hang")
                res_hang = await asyncio.wait_for(hang_task, timeout=2.0)
                await asyncio.sleep(0.05)
            assert res_hang.killed is True
            assert res_hang.exit_code == -9
        finally:
            llm_srv.shutdown()
            llm_srv.server_close()
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_work_scoped_persistent_sandbox_hibernate_resume_and_destroy(
    tmp_path: pathlib.Path,
) -> None:
    """Verify git work hibernates/resumes with delta prompt, destroys on done, and reaps orphans."""
    from unittest.mock import patch

    from sourdough.company.scheduler import _claim_next_work_for_run, execute_claimed_run
    from sourdough.company.work import cancel_work_cascade, steer_work

    rt, _ = make_mbt_runtime(tmp_path / "work_sandbox_co", allow_loopback=True)
    try:
        await init_company(rt, name="Work Sandbox Co")
        ext_repo = tmp_path / "ext_repo"
        init_external_git_repo(ext_repo)
        ws = await attach_workspace(rt, slug="app", kind="git", root_path=str(ext_repo))
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build",
            harness="codex",
            model="gpt-6.2-sol",
        )
        w = create_work(
            rt,
            title="Stateful feature",
            instructions="Initial instructions for feature",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            workspace_id=ws.workspace_id,
        )

        observed_specs: list[WorkerRunSpec] = []

        async def _fake_worker_run(spec: WorkerRunSpec) -> WorkerRunResult:
            observed_specs.append(spec)
            turn = len(observed_specs)
            if turn == 1:
                # Turn 1: create scratch cache inside persistent work sandbox & transition waiting
                (spec.work_dir / "scratch_cache.txt").write_text("turn-1-state", encoding="utf-8")
                assert spec.harness_home_dir is not None
                (spec.harness_home_dir / "thread.jsonl").write_text("t1\n", encoding="utf-8")
                wait_work(
                    rt,
                    work_id=spec.work_id,
                    run_id=spec.run_id,
                    wake_at="2026-06-15T12:00:00.000000Z",
                )
                return WorkerRunResult(
                    exit_code=0,
                    usage=TokenUsage(input_tokens=100, output_tokens=20),
                    cost_micros=50,
                    cost_basis="exact_proxy",
                    session_id="thread-abc-001",
                )
            # Turn 2 (resumed): scratch cache & session home survived $0 hibernate!
            assert (spec.work_dir / "scratch_cache.txt").read_text(encoding="utf-8") == (
                "turn-1-state"
            )
            assert spec.harness_home_dir is not None
            assert (spec.harness_home_dir / "thread.jsonl").exists()
            return WorkerRunResult(
                exit_code=0,
                usage=TokenUsage(input_tokens=40, output_tokens=10),
                cost_micros=20,
                cost_basis="exact_proxy",
                session_id="thread-abc-001",
            )

        with patch.object(rt.worker, "run", side_effect=_fake_worker_run):
            # Turn 1: fresh provision -> hibernates at $0 while keeping sandboxes/<work_id>
            c1 = _claim_next_work_for_run(rt)
            assert c1 is not None
            await execute_claimed_run(rt, work=c1[0], agent=c1[1], run_id=c1[2], trace_id=c1[3])
            sb_dir = rt.sandboxes_dir / w.work_id
            assert sb_dir.is_dir()
            assert (sb_dir / "repo" / "scratch_cache.txt").exists()
            assert observed_specs[0].resume_session_id is None
            assert observed_specs[0].persistent_home is True

            # Founder steers waiting work -> wakes queued with new update seq > 0
            steer_work(rt, work_id=w.work_id, note="Human answered: use schema B")

            # Turn 2: resumes same sandbox + thread-abc-001 with crisp delta prompt ONLY!
            c2 = _claim_next_work_for_run(rt)
            assert c2 is not None
            await execute_claimed_run(rt, work=c2[0], agent=c2[1], run_id=c2[2], trace_id=c2[3])
            assert observed_specs[1].resume_session_id == "thread-abc-001"
            assert "Human answered: use schema B" in observed_specs[1].prompt
            assert "Initial instructions for feature" not in observed_specs[1].prompt
            # Natural exit 0 settles `done`: harness-home purged, git repo deliverable retained!
            assert not (sb_dir / "harness-home").exists()
            assert (sb_dir / "repo" / "scratch_cache.txt").exists()
            retained = rt.db.fetchone(
                "SELECT event_type, detail_json FROM audit_log "
                "WHERE resource_id = ? AND event_type = 'work.git_artifact_retained'",
                (w.work_id,),
            )
            assert retained is not None
            assert str(sb_dir / "repo") in str(retained["detail_json"])

        # Cancel cascade and `start_recover` purge persistent sandboxes cleanly
        w_cancel = create_work(
            rt,
            title="Will cancel",
            instructions="Cancel me",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            workspace_id=ws.workspace_id,
        )
        cancel_sb = rt.sandboxes_dir / w_cancel.work_id
        (cancel_sb / "repo").mkdir(parents=True)
        await cancel_work_cascade(rt, work_id=w_cancel.work_id, reason="stop")
        assert not cancel_sb.exists()

        orphan_sb = rt.sandboxes_dir / "wrk_orphan_deleted"
        (orphan_sb / "repo").mkdir(parents=True)
        (rt.sandboxes_dir / ".DS_Store").write_text("mac", encoding="utf-8")
        rec = await start_recover(rt)
        assert rec["reaped_sandboxes"] >= 1
        assert not orphan_sb.exists()
        assert not (rt.sandboxes_dir / ".DS_Store").exists()
        assert (sb_dir / "repo" / "scratch_cache.txt").exists()
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_persistent_sandbox_session_hygiene_and_active_shield(
    tmp_path: pathlib.Path,
) -> None:
    """Lock persistent sandbox crash scrub, session hygiene, mandate invalidation, and drain."""
    from unittest.mock import patch

    from sourdough.company.company import create_agent, init_company, start_recover, update_agent
    from sourdough.company.runtime import sweep_terminal_sandboxes
    from sourdough.company.scheduler import _claim_next_work_for_run, execute_claimed_run
    from sourdough.company.work import cancel_work_cascade, create_work, steer_work, wait_work
    from sourdough.domain.types import TokenUsage, WorkerRunResult

    rt, _ = make_mbt_runtime(tmp_path / "sync_co", allow_loopback=True)
    try:
        await init_company(rt, name="SyncCo")
        ext_repo = tmp_path / "sync_ext_repo"
        init_external_git_repo(ext_repo)
        ws = await attach_workspace(rt, slug="app", kind="git", root_path=str(ext_repo))
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build v1",
            harness="codex",
            model="gpt-6.2-sol",
        )
        w = create_work(
            rt,
            title="Long feature",
            instructions="Create feature.txt",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            workspace_id=ws.workspace_id,
        )

        observed: list[WorkerRunSpec] = []

        async def _runner(spec: WorkerRunSpec) -> WorkerRunResult:
            observed.append(spec)
            turn = len(observed)
            if turn == 1:
                # Turn 1 fails with a session_id -> must NOT persist bad Turn 1 session!
                return WorkerRunResult(
                    exit_code=1,
                    usage=TokenUsage(input_tokens=10, output_tokens=2),
                    cost_micros=5,
                    cost_basis="exact_proxy",
                    session_id="bad-turn1-sid",
                )
            if turn == 2:
                # Turn 2 succeeds (still fresh full prompt!), edits local file & waits
                (spec.work_dir / "feature.txt").write_text("v1-local", encoding="utf-8")
                assert spec.harness_home_dir is not None
                (spec.harness_home_dir / "thread.jsonl").write_text("ok\n", encoding="utf-8")
                (spec.harness_home_dir / "auth.json").write_text("stale-tok", encoding="utf-8")
                wait_work(
                    rt,
                    work_id=spec.work_id,
                    run_id=spec.run_id,
                    wake_at="2026-06-15T12:00:00.000000Z",
                )
                return WorkerRunResult(
                    exit_code=0,
                    usage=TokenUsage(input_tokens=20, output_tokens=5),
                    cost_micros=10,
                    cost_basis="exact_proxy",
                    session_id="good-sid-1",
                )
            if turn == 3:
                # Turn 3 (after crash scrub): local feature.txt preserved, auth.json scrubbed!
                assert (spec.work_dir / "feature.txt").read_text(encoding="utf-8") == "v1-local"
                assert spec.harness_home_dir is not None
                assert not (spec.harness_home_dir / "auth.json").exists()
                return WorkerRunResult(
                    exit_code=1,
                    usage=TokenUsage(input_tokens=10, output_tokens=2),
                    cost_micros=5,
                    cost_basis="exact_proxy",
                    session_id="good-sid-1",
                )
            if turn == 4:
                # Turn 4 (failed resume cleared session): sandbox shielded while active; exit 0 done
                assert spec.resume_session_id is None
                assert spec.work_dir.exists()
                assert await sweep_terminal_sandboxes(rt) == 0
                assert spec.work_dir.exists()
                return WorkerRunResult(
                    exit_code=0,
                    usage=TokenUsage(input_tokens=20, output_tokens=5),
                    cost_micros=10,
                    cost_basis="exact_proxy",
                    session_id="good-sid-2",
                )
            raise AssertionError(f"Unexpected turn {turn}")

        with patch.object(rt.worker, "run", side_effect=_runner):
            c1 = _claim_next_work_for_run(rt)
            assert c1 is not None
            await execute_claimed_run(rt, work=c1[0], agent=c1[1], run_id=c1[2], trace_id=c1[3])
            w_after_t1 = rt.db.fetchone(
                "SELECT harness_session_id FROM work WHERE work_id = ?", (w.work_id,)
            )
            assert w_after_t1 is not None
            assert w_after_t1["harness_session_id"] is None

            c2 = _claim_next_work_for_run(rt)
            assert c2 is not None
            await execute_claimed_run(rt, work=c2[0], agent=c2[1], run_id=c2[2], trace_id=c2[3])
            assert observed[1].resume_session_id is None

            await start_recover(rt)
            steer_work(rt, work_id=w.work_id, note="Proceed with turn 3")

            c3 = _claim_next_work_for_run(rt)
            assert c3 is not None
            await execute_claimed_run(rt, work=c3[0], agent=c3[1], run_id=c3[2], trace_id=c3[3])
            assert observed[2].resume_session_id == "good-sid-1"
            w_after_t3 = rt.db.fetchone(
                "SELECT harness_session_id FROM work WHERE work_id = ?", (w.work_id,)
            )
            assert w_after_t3 is not None
            assert w_after_t3["harness_session_id"] is None

            c4 = _claim_next_work_for_run(rt)
            assert c4 is not None
            await execute_claimed_run(rt, work=c4[0], agent=c4[1], run_id=c4[2], trace_id=c4[3])

        assert not (rt.sandboxes_dir / w.work_id / "harness-home").exists()
        assert (rt.sandboxes_dir / w.work_id / "repo" / "feature.txt").read_text(
            encoding="utf-8"
        ) == "v1-local"

        # Updating agent mandate clears harness_session_id on active works
        w2 = create_work(
            rt,
            title="Mandate test",
            instructions="Check mandate",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            workspace_id=ws.workspace_id,
        )
        with rt.db.write_tx() as tx:
            tx.execute(
                """
                UPDATE work
                SET harness_session_id = 'sid_old', harness_session_harness = 'codex',
                    harness_session_agent_id = ?
                WHERE work_id = ?
                """,
                (alice.agent_id, w2.work_id),
            )
        update_agent(rt, alice.agent_id, mandate="Build v2 (changed mandate)")
        w2_row = rt.db.fetchone(
            "SELECT harness_session_id, harness_session_agent_id FROM work WHERE work_id = ?",
            (w2.work_id,),
        )
        assert w2_row is not None
        assert w2_row["harness_session_id"] is None
        assert w2_row["harness_session_agent_id"] is None

        # Active run blocks redispatch while draining; mid-run mandate change blocks session save
        async def _review_runner(spec: WorkerRunSpec) -> WorkerRunResult:
            wait_work(
                rt,
                work_id=spec.work_id,
                run_id=spec.run_id,
                wake_at="2026-06-15T12:00:00.000000Z",
            )
            steer_work(rt, work_id=spec.work_id, note="Early wake during drain")
            assert _claim_next_work_for_run(rt) is None
            update_agent(rt, alice.agent_id, mandate="Build v3 (mid-run mandate change)")
            return WorkerRunResult(
                exit_code=0,
                usage=TokenUsage(input_tokens=10, output_tokens=2),
                cost_micros=5,
                cost_basis="exact_proxy",
                session_id="stale-mandate-sid",
            )

        with patch.object(rt.worker, "run", side_effect=_review_runner):
            c_m = _claim_next_work_for_run(rt)
            assert c_m is not None
            assert c_m[0].work_id == w2.work_id
            await execute_claimed_run(rt, work=c_m[0], agent=c_m[1], run_id=c_m[2], trace_id=c_m[3])
            w2_post = rt.db.fetchone(
                "SELECT harness_session_id FROM work WHERE work_id = ?", (w2.work_id,)
            )
            assert w2_post is not None
            assert w2_post["harness_session_id"] is None
            await cancel_work_cascade(rt, work_id=w2.work_id, reason="done testing")
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_mid_run_steer_sync_and_worker_plane_pause_auth(
    tmp_path: pathlib.Path,
) -> None:
    """Lock mid-run founder steer requeue, state refresh sync, and Worker Plane 0ms pause auth."""
    from sourdough.api.worker_app import create_worker_app
    from sourdough.company.mcp_tools import handle_mcp_jsonrpc

    rt, _ = make_mbt_runtime(tmp_path)
    try:
        await init_company(rt, name="Steer & Pause Co")
        ops = create_agent(
            rt,
            slug="ops",
            name="Ops",
            mandate="Operate",
            harness="scripted",
            model="scripted-v1",
        )
        w_steer = create_work(
            rt,
            title="Steered mid-run",
            instructions="Build feature",
            origin="founder",
            trust_level="founder",
            agent_id=ops.agent_id,
        )
        ctx_st = await bind_running_run_ctx(
            rt, work_id=w_steer.work_id, agent_id=ops.agent_id, agent_slug="ops"
        )
        steer_work(rt, work_id=w_steer.work_id, note="Change approach now")

        # Calling sourdough_company_state syncs ctx.observed_update_seq!
        st_resp = await handle_mcp_jsonrpc(
            rt,
            bearer_token=ctx_st.token,
            payload={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "sourdough_company_state", "arguments": {}},
            },
        )
        assert st_resp is not None
        assert "error" not in st_resp
        live_ctx = rt.mcp_tokens.get_by_run(ctx_st.run_id)
        assert live_ctx is not None
        assert live_ctx.observed_update_seq > ctx_st.observed_update_seq

        # A second steer right before natural exit requeues work instead of closing done!
        steer_work(rt, work_id=w_steer.work_id, note="One more tweak before finishing")
        with rt.db.write_tx() as tx:
            tx.execute("UPDATE runs SET status = 'completed' WHERE run_id = ?", (live_ctx.run_id,))
            status_requeue = _settle_natural_exit_tx(
                rt,
                tx,
                work=w_steer,
                agent=ops,
                trace_id="b" * 32,
                now=rt.now_iso(),
                observed_update_seq=live_ctx.observed_update_seq,
            )
        assert status_requeue == "queued"

        # Worker Plane rejects unauthenticated /mcp (401) and 0ms-revokes tokens on pause!
        worker_app = create_worker_app(rt)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=worker_app), base_url="http://127.0.0.1"
        ) as wclient:
            r_unauth = await wclient.post(
                "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            )
            assert r_unauth.status_code == 401

            await pause_company(rt, reason="Stop now")
            r_paused = await wclient.post(
                "/mcp",
                headers={"Authorization": f"Bearer {live_ctx.token}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert r_paused.status_code == 401
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_charter_containment_nofollow_precheck_and_fulfillment_recovery(
    tmp_path: pathlib.Path,
) -> None:
    """Lock physical charter containment, nofollow prechecks, workspace bounds, and recovery."""
    import hashlib
    import stat
    import sys

    from sourdough.company.proposals import settle_pending_fulfillments
    from sourdough.company.scheduler import _build_run_prompt, _prepare_work_sandbox
    from sourdough.company.triggers import create_trigger, evaluate_due_triggers
    from sourdough.company.workspaces import read_workspace_file, write_protected_file
    from sourdough.platform.git_cli import clone_work_repo
    from sourdough.platform.host_files import assert_safe_sandbox_path, copy_tree_nofollow

    rt, clock = make_mbt_runtime(tmp_path / "containment_co")
    try:
        await init_company(rt, name="Containment Co", charter_md="# Sovereign Rules\n")
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build safely",
            harness="codex",
            model="gpt-6-luna",
        )

        # 1) Fresh state.db has zero deleted legacy columns on work
        cols = {str(r["name"]) for r in rt.db.fetchall("PRAGMA table_info(work)")}
        for deleted_col in ("capabilities_json", "sandbox_base_sha", "sandbox_company_base_sha"):
            assert deleted_col not in cols

        # 2) charter/ uses 0700/0600 permissions, supports canonical `charter/...` paths,
        #    and appears read-only in non-scripted worker prompts
        assert stat.S_IMODE(rt.charter_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE((rt.charter_dir / "COMPANY.md").stat().st_mode) == 0o600
        assert await read_workspace_file(rt, "company", "charter/COMPANY.md") == (
            "# Sovereign Rules\n"
        )
        await write_protected_file(
            rt,
            workspace_slug="company",
            rel_path="charter/COMPANY.md",
            content="# Sovereign Rules v2\n",
        )
        w_prompt = create_work(
            rt,
            title="Check charter",
            instructions="Obey charter",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        prompt_text = _build_run_prompt(work=w_prompt, agent=alice, charter_dir=rt.charter_dir)
        assert "# Sovereign Rules v2" in prompt_text

        # Oversized (>32 KiB) charter / founder-decisions safely truncates instead of bricking runs
        big_charter = "# Sovereign Rules v2\n" + ("R" * 40_000) + "\nEND_CHARTER\n"
        await write_protected_file(
            rt,
            workspace_slug="company",
            rel_path="charter/COMPANY.md",
            content=big_charter,
        )
        big_prompt = _build_run_prompt(work=w_prompt, agent=alice, charter_dir=rt.charter_dir)
        assert "# Sovereign Rules v2" in big_prompt
        assert "...[truncated]" in big_prompt

        # 3) attach_workspace & sandbox path guard reject company_dir, ancestors, and charter/
        for bad_target in (rt.company_dir, rt.company_dir.parent, rt.charter_dir, rt.logs_dir):
            with pytest.raises(ForbiddenError):
                await attach_workspace(
                    rt, slug="bad_ws", kind="directory", root_path=str(bad_target)
                )
            with pytest.raises(ForbiddenError):
                assert_safe_sandbox_path(rt.company_dir, bad_target)

        oci = OciSandboxProvider(
            company_id="cmp_sec",
            company_dir=rt.company_dir,
            docker_bin="python3",
            user="65532:65532",
        )
        with pytest.raises(ForbiddenError):
            oci.build_run_argv(
                container_name="sd-bad",
                work_dir=rt.charter_dir,
                command=("true",),
                writable=True,
                network="none",
            )

        # Post-attach symlink swap of an external directory workspace to charter/ fails closed
        ext_dir = tmp_path / "swap_dir"
        ext_dir.mkdir()
        ws_dir = await attach_workspace(rt, slug="extdir", kind="directory", root_path=str(ext_dir))
        ext_dir.rmdir()
        ext_dir.symlink_to(rt.charter_dir)
        with pytest.raises(ForbiddenError):
            await _prepare_work_sandbox(rt, work=w_prompt, agent=alice, ws=ws_dir)

        # 4) Worker-planted symlinks in company/ are skipped by prechecks & rejected by file read
        (rt.company_workspace_dir / "leak_key").symlink_to(rt.company_dir / "vault.key")
        (rt.company_workspace_dir / "dangling_link").symlink_to("/nonexistent/target")
        (rt.company_workspace_dir / "ok.txt").write_text("safe\n", encoding="utf-8")
        exec_script = rt.company_workspace_dir / "check.sh"
        exec_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        exec_script.chmod(0o755)
        with pytest.raises(ForbiddenError) as exc_sym:
            await read_workspace_file(rt, "company", "leak_key")
        assert exc_sym.value.code == "symlink_rejected"

        copy_dst = tmp_path / "copied_pre"
        copy_tree_nofollow(rt.company_workspace_dir, copy_dst)
        assert not (copy_dst / "leak_key").exists()
        assert not (copy_dst / "dangling_link").exists()
        assert (copy_dst / "ok.txt").read_text(encoding="utf-8") == "safe\n"
        assert stat.S_IMODE((copy_dst / "check.sh").stat().st_mode) == 0o700

        # Trigger precheck executes cleanly despite worker-planted symlinks (no leak, no DoS)
        create_trigger(
            rt,
            agent_id=alice.agent_id,
            kind="timer",
            schedule_expr="60",
            precheck_cmd=(
                sys.executable,
                "-c",
                "import pathlib, sys; sys.exit(0 if not pathlib.Path('leak_key').exists() else 2)",
            ),
            work_template={"title": "Safe precheck"},
        )
        clock.advance(61)
        assert await evaluate_due_triggers(rt) == 1

        # 5) clone_work_repo forcibly cleans hostile chmod 0000 directories inside dest_dir
        ext_repo = tmp_path / "hostile_git_src"
        init_external_git_repo(ext_repo)
        dest_clone = tmp_path / "hostile_dest"
        locked_dir = dest_clone / "locked"
        locked_dir.mkdir(parents=True)
        (locked_dir / "f.txt").write_text("locked", encoding="utf-8")
        locked_dir.chmod(0o000)
        await clone_work_repo(ext_repo, dest_clone)
        assert (dest_clone / ".git").is_dir()

        # 6) Crash recovery wakes blocked work when approved external_action already succeeded
        conn = create_connector(
            rt, slug="rec_conn", kind="http", base_url="https://api.example.com"
        )
        w_blk = create_work(
            rt,
            title="Blocked after approved crash",
            instructions="Wait for approval",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_blk = await bind_running_run_ctx(
            rt, work_id=w_blk.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        now = rt.now_iso()
        prp_id = "prp_rec_completed_1"
        disp_idem = hashlib.sha256(
            f"{w_blk.work_id}:{conn.connector_id}:approved:{prp_id}".encode()
        ).hexdigest()
        with rt.db.write_tx() as tx:
            tx.execute("UPDATE work SET status = 'blocked' WHERE work_id = ?", (w_blk.work_id,))
            tx.execute(
                """
                INSERT INTO external_actions (
                  external_action_id, idempotency_key, work_id, run_id, agent_id, connector_id,
                  action_risk, method, path, request_sha256, request_json, status,
                  reconcile_probe_status, created_at, updated_at
                ) VALUES (
                  'act_held_rec', 'idem_held_rec', ?, ?, ?, ?, 'external_write',
                  'POST', '/v1/op', 'sha_h', '{}', 'cancelled', 'none', ?, ?
                )
                """,
                (w_blk.work_id, ctx_blk.run_id, alice.agent_id, conn.connector_id, now, now),
            )
            tx.execute(
                """
                INSERT INTO external_actions (
                  external_action_id, idempotency_key, work_id, run_id, agent_id, connector_id,
                  action_risk, method, path, request_sha256, request_json, status,
                  reconcile_probe_status, created_at, updated_at
                ) VALUES (
                  'act_disp_rec', ?, ?, ?, ?, ?, 'external_write',
                  'POST', '/v1/op', 'sha_d', '{}', 'succeeded', 'none', ?, ?
                )
                """,
                (
                    disp_idem,
                    w_blk.work_id,
                    ctx_blk.run_id,
                    alice.agent_id,
                    conn.connector_id,
                    now,
                    now,
                ),
            )
            tx.execute(
                """
                INSERT INTO proposals (
                  proposal_id, work_id, run_id, agent_id, external_action_id, stop_kind,
                  action_kind, title, summary, payload_sha256, payload_json, status,
                  fulfillment_status, created_at
                ) VALUES (
                  ?, ?, ?, ?, 'act_held_rec', 'irreversible_external',
                  'external_action', 'Approve op', 'Run op', 'sha_p', '{}', 'approved',
                  'pending', ?
                )
                """,
                (prp_id, w_blk.work_id, ctx_blk.run_id, alice.agent_id, now),
            )
        rt.wakeup_event.clear()
        assert await settle_pending_fulfillments(rt) == 1
        assert rt.wakeup_event.is_set()
        w_after = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w_blk.work_id,))
        assert w_after is not None
        assert str(w_after["status"]) == "queued"
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_v1_to_v2_migration_delegated_untrusted_trigger_and_large_taste_anchor(
    tmp_path: pathlib.Path,
) -> None:
    """Lock v1->v2 SQLite migration, delegated untrusted trigger block, and >4MiB charter append."""
    import sqlite3
    import subprocess

    from sourdough.company.mcp_tools import _handle_trigger_tool
    from sourdough.company.proposals import _mirror_founder_resolution_note
    from sourdough.platform.db import SCHEMA_VERSION, CompanyDatabase

    # 1. Real v1 SQLite database + bare company.git upgrades atomically to v2

    v1_dir = tmp_path / "v1_upgrade_co"
    v1_dir.mkdir(parents=True)
    seed_src = tmp_path / "v1_company_seed"
    (seed_src / "memory" / "company").mkdir(parents=True)
    (seed_src / "skills").mkdir(parents=True)
    (seed_src / "COMPANY.md").write_text("# Legacy Charter\n", encoding="utf-8")
    (seed_src / "memory" / "company" / "founder-decisions.md").write_text(
        "# Legacy Decisions\n", encoding="utf-8"
    )
    (seed_src / "memory" / "playbook.md").write_text("Keep shipping\n", encoding="utf-8")
    (seed_src / "skills" / "deploy.md").write_text("Run tests first\n", encoding="utf-8")
    check_sh = seed_src / "check.sh"
    check_sh.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    check_sh.chmod(0o755)
    subprocess.run(["git", "init", "-b", "main", str(seed_src)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(seed_src), "config", "user.name", "Seed"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(seed_src), "config", "user.email", "seed@local"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(seed_src), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(seed_src), "commit", "-m", "seed"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "clone", "--bare", str(seed_src), str(v1_dir / "company.git")],
        check=True,
        capture_output=True,
    )
    db_path = v1_dir / "state.db"
    now = "2026-06-01T00:00:00.000000Z"
    raw = sqlite3.connect(str(db_path))
    raw.executescript(
        f"""
        PRAGMA foreign_keys = ON;
        CREATE TABLE company (
            company_id TEXT PRIMARY KEY,
            singleton_slot INTEGER NOT NULL UNIQUE CHECK (singleton_slot = 1),
            name TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('active', 'paused')),
            pause_reason TEXT, policy_json TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        ) STRICT;
        CREATE TABLE agents (
            agent_id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
            mandate TEXT NOT NULL, harness TEXT NOT NULL, harness_options_json TEXT NOT NULL,
            model TEXT NOT NULL, writable_paths_json TEXT NOT NULL DEFAULT '[]',
            allowed_connectors_json TEXT, daily_budget_micros INTEGER NOT NULL,
            max_concurrent_runs INTEGER NOT NULL, status TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        ) STRICT;
        CREATE TABLE workspaces (
            workspace_id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL CHECK (kind IN ('company', 'attached_git')),
            root_path TEXT NOT NULL, default_branch TEXT NOT NULL DEFAULT 'main',
            check_policy_json TEXT NOT NULL DEFAULT '{{}}', enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        ) STRICT;
        CREATE TABLE connectors (
            connector_id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
            base_url TEXT NOT NULL, allowed_hosts_json TEXT NOT NULL,
            allowed_methods_json TEXT NOT NULL, allowed_paths_json TEXT NOT NULL,
            allowed_tools_json TEXT NOT NULL, pinned_tools_sha256 TEXT,
            operation_rules_json TEXT NOT NULL, reconcile_rules_json TEXT NOT NULL,
            rate_limit_policy_json TEXT, secret_id TEXT, webhook_secret_id TEXT,
            auth_injection_json TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        ) STRICT;
        CREATE TABLE secrets (
            secret_id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, scope TEXT NOT NULL,
            version INTEGER NOT NULL, status TEXT NOT NULL,
            created_at TEXT NOT NULL, rotated_at TEXT, revoked_at TEXT
        ) STRICT;
        CREATE TABLE triggers (
            trigger_id TEXT PRIMARY KEY, agent_id TEXT REFERENCES agents(agent_id),
            kind TEXT NOT NULL, schedule_expr TEXT,
            connector_id TEXT REFERENCES connectors(connector_id), signal_filter_json TEXT,
            precheck_cmd_json TEXT, work_template_json TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1, next_fire_at TEXT, last_fired_at TEXT,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        ) STRICT;
        CREATE TABLE work (
            work_id TEXT PRIMARY KEY, parent_work_id TEXT REFERENCES work(work_id),
            root_work_id TEXT NOT NULL, agent_id TEXT REFERENCES agents(agent_id),
            trigger_id TEXT REFERENCES triggers(trigger_id),
            workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
            title TEXT NOT NULL, instructions TEXT NOT NULL, origin TEXT NOT NULL,
            trust_level TEXT NOT NULL, mode TEXT NOT NULL CHECK (mode IN ('execute', 'audit')),
            status TEXT NOT NULL, partition_key TEXT NOT NULL, priority INTEGER NOT NULL,
            available_at TEXT NOT NULL, lease_until TEXT, claim_key TEXT,
            owned_paths_json TEXT NOT NULL DEFAULT '[]', depends_on_json TEXT NOT NULL DEFAULT '[]',
            wait_connector_id TEXT REFERENCES connectors(connector_id),
            wait_correlation_key TEXT, wait_since_at TEXT, target_changeset_id TEXT,
            updates_json TEXT NOT NULL DEFAULT '[]', latest_update_seq INTEGER NOT NULL DEFAULT 0,
            failure_retries INTEGER NOT NULL DEFAULT 0, audit_rounds INTEGER NOT NULL DEFAULT 0,
            max_tree_cost_micros INTEGER, wip_ref TEXT, company_wip_ref TEXT,
            capabilities_json TEXT, sandbox_base_sha TEXT, sandbox_company_base_sha TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT
        ) STRICT;
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY, work_id TEXT NOT NULL REFERENCES work(work_id),
            agent_id TEXT NOT NULL REFERENCES agents(agent_id), harness TEXT NOT NULL,
            model TEXT NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL,
            sandbox_id TEXT, trace_id TEXT NOT NULL, submit_attempts INTEGER NOT NULL DEFAULT 0,
            started_at TEXT NOT NULL, finished_at TEXT, input_tokens INTEGER NOT NULL DEFAULT 0,
            cached_input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            cost_micros INTEGER, cost_basis TEXT NOT NULL, exit_code INTEGER,
            log_path TEXT, summary TEXT
        ) STRICT;
        CREATE TABLE changesets (changeset_id TEXT PRIMARY KEY) STRICT;
        CREATE TABLE findings (finding_id TEXT PRIMARY KEY) STRICT;
        CREATE TABLE external_actions (
            external_action_id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE,
            work_id TEXT NOT NULL REFERENCES work(work_id),
            run_id TEXT NOT NULL REFERENCES runs(run_id),
            agent_id TEXT NOT NULL REFERENCES agents(agent_id),
            connector_id TEXT NOT NULL REFERENCES connectors(connector_id),
            action_risk TEXT NOT NULL, amount_micros INTEGER, budget_window_key TEXT,
            budget_reserved INTEGER NOT NULL DEFAULT 0, method TEXT NOT NULL, path TEXT NOT NULL,
            request_sha256 TEXT NOT NULL, request_json TEXT NOT NULL, status TEXT NOT NULL,
            reconcile_probe_status TEXT NOT NULL DEFAULT 'none', response_status INTEGER,
            response_summary_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        ) STRICT;
        CREATE TABLE proposals (
            proposal_id TEXT PRIMARY KEY, work_id TEXT REFERENCES work(work_id),
            run_id TEXT REFERENCES runs(run_id), agent_id TEXT REFERENCES agents(agent_id),
            changeset_id TEXT,
            external_action_id TEXT REFERENCES external_actions(external_action_id),
            dedup_key TEXT, stop_kind TEXT NOT NULL, action_kind TEXT NOT NULL,
            title TEXT NOT NULL, summary TEXT NOT NULL, base_main_sha TEXT,
            payload_sha256 TEXT NOT NULL, payload_json TEXT NOT NULL, status TEXT NOT NULL,
            resolution_note TEXT, fulfillment_status TEXT NOT NULL DEFAULT 'none',
            created_at TEXT NOT NULL, resolved_at TEXT
        ) STRICT;
        CREATE TABLE external_signals (
            external_signal_id TEXT PRIMARY KEY,
            connector_id TEXT NOT NULL REFERENCES connectors(connector_id),
            external_event_id TEXT NOT NULL, correlation_key TEXT, occurred_at TEXT NOT NULL,
            received_at TEXT NOT NULL, payload_sha256 TEXT NOT NULL, payload_json TEXT NOT NULL,
            routed_work_id TEXT REFERENCES work(work_id)
        ) STRICT;
        CREATE TABLE budget_windows (
            window_kind TEXT NOT NULL, scope_ref TEXT NOT NULL, window_key TEXT NOT NULL,
            spent_micros INTEGER NOT NULL DEFAULT 0,
            financial_committed_micros INTEGER NOT NULL DEFAULT 0,
            call_count INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
            PRIMARY KEY (window_kind, scope_ref, window_key)
        ) STRICT;
        CREATE TABLE audit_log (
            audit_id TEXT PRIMARY KEY, occurred_at TEXT NOT NULL, trace_id TEXT, span_id TEXT,
            actor_type TEXT NOT NULL, actor_id TEXT NOT NULL, event_type TEXT NOT NULL,
            resource_type TEXT NOT NULL, resource_id TEXT NOT NULL, detail_json TEXT NOT NULL
        ) STRICT;
        INSERT INTO company VALUES (
            'cmp_1', 1, 'Legacy Co', 'active', NULL, '{{}}', '{now}', '{now}'
        );
        INSERT INTO agents VALUES (
            'agt_1', 'alice', 'Alice', 'Build', 'codex', '{{}}', 'gpt-6-luna', '["src/*"]',
            NULL, 1000000, 1, 'active', '{now}', '{now}'
        );
        INSERT INTO workspaces VALUES (
            'ws_co', 'company', 'company', '{v1_dir / "company.git"}', 'main', '{{}}', 1,
            '{now}', '{now}'
        );
        INSERT INTO workspaces VALUES (
            'ws_git', 'repo', 'attached_git', '{tmp_path / "ext_repo"}', 'main', '{{}}', 1,
            '{now}', '{now}'
        );
        INSERT INTO work VALUES (
            'wrk_1', NULL, 'wrk_1', 'agt_1', NULL, 'ws_git', 'Legacy work', 'Do it', 'founder',
            'founder', 'execute', 'blocked', 'p1', 2, '{now}', NULL, NULL, '[]', '[]', NULL, NULL,
            NULL, NULL, '[]', 0, 0, 0, NULL, NULL, NULL, NULL, NULL, NULL, '{now}', '{now}', NULL
        );
        INSERT INTO work VALUES (
            'wrk_dec', NULL, 'wrk_dec', 'agt_1', NULL, 'ws_git', 'Decision work', 'Wait', 'founder',
            'founder', 'execute', 'blocked', 'p2', 2, '{now}', NULL, NULL, '[]', '[]', NULL, NULL,
            NULL, NULL, '[]', 0, 0, 0, NULL, NULL, NULL, NULL, NULL, NULL, '{now}', '{now}', NULL
        );
        INSERT INTO work VALUES (
            'wrk_orig', NULL, 'wrk_orig', 'agt_1', NULL, 'ws_git', 'Author', 'Build', 'founder',
            'founder', 'execute', 'blocked', 'p3', 2, '{now}', NULL, NULL, '[]', '[]', NULL, NULL,
            NULL, NULL, '[]', 0, 0, 0, NULL, NULL, NULL, NULL, NULL, NULL, '{now}', '{now}', NULL
        );
        INSERT INTO work VALUES (
            'wrk_aud', 'wrk_orig', 'wrk_orig', 'agt_1', NULL, 'ws_git', 'Audit', 'Audit', 'agent',
            'system', 'audit', 'queued', 'audit:c1', 1, '{now}', NULL, NULL, '[]', '[]', NULL, NULL,
            NULL, 'chg_2', '[]', 0, 0, 0, NULL, NULL, NULL, NULL, NULL, NULL, '{now}', '{now}', NULL
        );
        INSERT INTO proposals VALUES (
            'prp_old', 'wrk_1', NULL, 'agt_1', 'chg_1', NULL, NULL, 'authority_expansion',
            'gated_changeset', 'Old CS', 'Old', 'sha0', 'sha1', '{{}}', 'pending', NULL,
            'none', '{now}', NULL
        );
        INSERT INTO proposals VALUES (
            'prp_keep', 'wrk_dec', NULL, 'agt_1', NULL, NULL, 'dk1', 'unresolvable_deadlock',
            'decision', 'Keep decision', 'Still valid', NULL, 'sha2', '{{}}', 'pending', NULL,
            'none', '{now}', NULL
        );
        INSERT INTO connectors VALUES (
            'con_v1', 'legacy_http', 'http', 'https://api.example.com', '["api.example.com"]',
            '["GET"]', '["/v1/**"]', '[]', NULL, '[]', '[]', NULL, NULL, NULL, '{{}}', 1,
            '{now}', '{now}'
        );
        INSERT INTO budget_windows VALUES (
            'audit_daily', 'cmp_1', '2026-06-01', 10, 0, 1, '{now}'
        );
        INSERT INTO budget_windows VALUES (
            'connector_window', 'con_v1', '2026-06-01T00:00', 0, 0, 3, '{now}'
        );
        INSERT INTO budget_windows VALUES (
            'company_daily', 'cmp_1', '2026-06-01', 50, 0, 1, '{now}'
        );
        PRAGMA user_version = 1;
        """
    )
    raw.close()

    upgraded_db = CompanyDatabase(v1_dir)
    try:
        ver_row = upgraded_db.fetchone("PRAGMA user_version")
        assert ver_row is not None
        assert int(ver_row[0]) == SCHEMA_VERSION
        ws_git_row = upgraded_db.fetchone("SELECT kind FROM workspaces WHERE slug = 'repo'")
        assert ws_git_row is not None
        assert str(ws_git_row["kind"]) == "git"
        ws_co_row = upgraded_db.fetchone("SELECT root_path FROM workspaces WHERE slug = 'company'")
        assert ws_co_row is not None
        assert str(ws_co_row["root_path"]) == str((v1_dir / "company").resolve())
        assert (v1_dir / "charter" / "COMPANY.md").read_text(encoding="utf-8") == (
            "# Legacy Charter\n"
        )
        assert (v1_dir / "charter" / "founder-decisions.md").read_text(encoding="utf-8") == (
            "# Legacy Decisions\n"
        )
        assert not (v1_dir / "company" / "memory" / "company" / "founder-decisions.md").exists()
        assert (v1_dir / "company" / "memory" / "playbook.md").read_text(encoding="utf-8") == (
            "Keep shipping\n"
        )
        assert (v1_dir / "company" / "skills" / "deploy.md").read_text(encoding="utf-8") == (
            "Run tests first\n"
        )
        assert ((v1_dir / "company" / "check.sh").stat().st_mode & 0o111) != 0
        w_gated = upgraded_db.fetchone("SELECT status FROM work WHERE work_id = 'wrk_1'")
        w_dec = upgraded_db.fetchone("SELECT status FROM work WHERE work_id = 'wrk_dec'")
        w_orig = upgraded_db.fetchone("SELECT status FROM work WHERE work_id = 'wrk_orig'")
        w_aud = upgraded_db.fetchone("SELECT status FROM work WHERE work_id = 'wrk_aud'")
        assert w_gated is not None
        assert str(w_gated["status"]) == "queued"
        assert w_dec is not None
        assert str(w_dec["status"]) == "blocked"
        assert w_orig is not None
        assert str(w_orig["status"]) == "queued"
        assert w_aud is not None
        assert str(w_aud["status"]) == "cancelled"
        assert (
            upgraded_db.fetchone(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='changesets'"
            )
            is None
        )
        assert upgraded_db.fetchone("SELECT 1 FROM proposals WHERE proposal_id = 'prp_old'") is None
        assert (
            upgraded_db.fetchone("SELECT 1 FROM proposals WHERE proposal_id = 'prp_keep'")
            is not None
        )
        assert (
            upgraded_db.fetchone("SELECT 1 FROM budget_windows WHERE window_kind = 'audit_daily'")
            is None
        )
        assert (
            upgraded_db.fetchone(
                "SELECT 1 FROM budget_windows WHERE window_kind = 'connector_window'"
            )
            is None
        )
        assert (
            upgraded_db.fetchone("SELECT 1 FROM budget_windows WHERE window_kind = 'company_daily'")
            is not None
        )
        migrated_conn = upgraded_db.fetchone(
            "SELECT default_write_policy FROM connectors WHERE connector_id = 'con_v1'"
        )
        assert migrated_conn is not None
        assert str(migrated_conn["default_write_policy"]) == "approve"
    finally:
        upgraded_db.close()

    # 2. Delegated peer child of untrusted signal work stays blocked from sourdough_trigger
    rt, _ = make_mbt_runtime(tmp_path / "codex_fixes_co")
    try:
        await init_company(rt, name="CodexFixes Co")
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Operate safely",
            harness="scripted",
            model="scripted-v1",
        )
        untrusted_parent = create_work(
            rt,
            title="Inbound webhook event",
            instructions="Triage external signal",
            origin="signal",
            trust_level="untrusted_external",
            agent_id=alice.agent_id,
        )
        delegated_child = create_work(
            rt,
            title="Delegated child from signal",
            instructions="Follow up",
            origin="peer",
            trust_level="internal_peer",
            agent_id=alice.agent_id,
            parent_work_id=untrusted_parent.work_id,
        )
        ctx_child = await bind_running_run_ctx(
            rt, work_id=delegated_child.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        with pytest.raises(ForbiddenError) as exc_trig:
            _handle_trigger_tool(
                rt,
                ctx_child,
                {
                    "kind": "timer",
                    "schedule_expr": "2026-06-15T12:00:00.000000Z",
                    "work_title": "Sneaky persistence",
                    "work_instructions": "Should be blocked",
                },
            )
        assert exc_trig.value.code == "untrusted_trigger_creation_forbidden"

        # 3. Taste-anchor mirroring succeeds even when founder-decisions.md exceeds 4 MiB!
        decisions_path = rt.charter_dir / "founder-decisions.md"
        decisions_path.write_bytes(b"# Founder Taste Anchors\n" + b"x" * 4_300_000 + b"\n")
        _mirror_founder_resolution_note(
            rt,
            proposal_id="prp_big",
            action="approve",
            title="Large log check",
            resolution_note="Always append cleanly past 4 MiB",
        )
        tail = decisions_path.read_bytes()[-128:].decode("utf-8")
        assert "Always append cleanly past 4 MiB" in tail

        # 4. Credential-bearing Git origin rejected fail-closed at attach & clone; clean URL ok
        from sourdough.company.scheduler import _build_run_prompt
        from sourdough.platform.git_cli import clone_work_repo

        cred_repo = tmp_path / "cred_origin_repo"
        init_external_git_repo(cred_repo)
        subprocess.run(
            [
                "git",
                "-C",
                str(cred_repo),
                "remote",
                "add",
                "origin",
                "https://oauth2:super-secret-token@github.com/org/repo.git",
            ],
            check=True,
            capture_output=True,
        )
        with pytest.raises(ForbiddenError) as exc_att:
            await attach_workspace(rt, slug="secret_origin", kind="git", root_path=str(cred_repo))
        assert exc_att.value.code == "credential_bearing_git_origin"
        with pytest.raises(ForbiddenError) as exc_cln:
            await clone_work_repo(cred_repo, tmp_path / "should_not_clone")
        assert exc_cln.value.code == "credential_bearing_git_origin"
        assert not (tmp_path / "should_not_clone").exists()
        subprocess.run(
            [
                "git",
                "-C",
                str(cred_repo),
                "remote",
                "set-url",
                "origin",
                "https://github.com/org/repo.git?access_token=secret-tok",
            ],
            check=True,
            capture_output=True,
        )
        with pytest.raises(ForbiddenError) as exc_q:
            await clone_work_repo(cred_repo, tmp_path / "should_not_clone_q")
        assert exc_q.value.code == "credential_bearing_git_origin"

        # 5. Resumed harness prompt refreshes updated Charter & Taste Anchors
        (rt.charter_dir / "COMPANY.md").write_text("# Updated Charter v2\n", encoding="utf-8")
        codex_ag = create_agent(
            rt,
            slug="bob",
            name="Bob",
            mandate="Operate",
            harness="codex",
            model="gpt-6-luna",
        )
        resumed_prompt = _build_run_prompt(
            work=delegated_child,
            agent=codex_ag,
            resume_session_id="thread-resumed-1",
            charter_dir=rt.charter_dir,
        )
        assert "Updated Charter v2" in resumed_prompt
        assert "Always append cleanly past 4 MiB" in resumed_prompt

        # 6. In-flight v1 company work with existing sandboxes/<id>/repo preserves & resumes it
        from unittest.mock import AsyncMock, patch

        from sourdough.company.runtime import sweep_terminal_sandboxes
        from sourdough.company.scheduler import _prepare_work_sandbox, _settle_run_sandbox
        from sourdough.company.workspaces import get_workspace_by_slug
        from sourdough.domain.types import SandboxLaunchSpec
        from sourdough.platform.sandbox.oci import OciSandboxProvider

        co_ws = get_workspace_by_slug(rt, "company")
        w_inflight = create_work(
            rt,
            title="Legacy in-flight company work",
            instructions="Finish draft",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            workspace_id=co_ws.workspace_id,
        )
        legacy_sb = rt.sandboxes_dir / w_inflight.work_id
        (legacy_sb / "repo").mkdir(parents=True)
        (legacy_sb / "repo" / "draft.md").write_text("in-flight edits\n", encoding="utf-8")
        (legacy_sb / "harness-home").mkdir(parents=True)
        wd, cdir, _, _ = await _prepare_work_sandbox(rt, work=w_inflight, agent=alice, ws=co_ws)
        assert wd == legacy_sb / "repo"
        assert cdir == rt.company_workspace_dir
        with rt.db.write_tx() as tx:
            tx.execute("UPDATE work SET status = 'done' WHERE work_id = ?", (w_inflight.work_id,))
        await _settle_run_sandbox(rt, work_id=w_inflight.work_id)
        assert not (legacy_sb / "harness-home").exists()
        assert (legacy_sb / "repo" / "draft.md").read_text(encoding="utf-8") == "in-flight edits\n"
        assert await sweep_terminal_sandboxes(rt) == 0
        assert (legacy_sb / "repo" / "draft.md").exists()

        # 6b. In-flight v1 git work preserves secondary sandboxes/<id>/company clone too
        git_src = tmp_path / "legacy_git_ws"
        init_external_git_repo(git_src)
        git_ws = await attach_workspace(rt, slug="legacy_git", kind="git", root_path=str(git_src))
        w_git_leg = create_work(
            rt,
            title="Legacy git with company clone",
            instructions="Continue",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            workspace_id=git_ws.workspace_id,
        )
        leg_git_sb = rt.sandboxes_dir / w_git_leg.work_id
        (leg_git_sb / "repo" / ".git").mkdir(parents=True)
        (leg_git_sb / "company" / "memory").mkdir(parents=True)
        (leg_git_sb / "company" / "memory" / "wip.md").write_text("wip-mem\n", encoding="utf-8")
        (leg_git_sb / "harness-home").mkdir(parents=True)
        wd_g, cdir_g, _, _ = await _prepare_work_sandbox(rt, work=w_git_leg, agent=alice, ws=git_ws)
        assert wd_g == leg_git_sb / "repo"
        assert cdir_g == leg_git_sb / "company"
        with rt.db.write_tx() as tx:
            tx.execute("UPDATE work SET status = 'done' WHERE work_id = ?", (w_git_leg.work_id,))
        await _settle_run_sandbox(rt, work_id=w_git_leg.work_id)
        assert not (leg_git_sb / "harness-home").exists()
        assert (leg_git_sb / "company" / "memory" / "wip.md").read_text(encoding="utf-8") == (
            "wip-mem\n"
        )
        assert await sweep_terminal_sandboxes(rt) == 0
        assert (leg_git_sb / "company" / "memory" / "wip.md").exists()

        # 7. Root OCI sandbox validates write access on external dirs & skips prepare_tree_nofollow
        ext_dir = tmp_path / "founder_host_dir"
        ext_dir.mkdir()
        ext_dir.chmod(0o755)
        oci = OciSandboxProvider(company_id="cmp_1", company_dir=rt.company_dir, user="65532:65532")
        prepared_paths: list[pathlib.Path] = []
        ext_spec = SandboxLaunchSpec(
            run_id="run_extdir_01",
            work_id="wrk_extdir_01",
            work_dir=ext_dir,
            command=("echo", "ok"),
            env=(),
            writable=True,
            internal_network="none",
            company_clone_dir=rt.company_workspace_dir,
        )
        with (
            patch("sourdough.platform.sandbox.oci.os.geteuid", return_value=0),
            patch(
                "sourdough.platform.sandbox.oci.prepare_tree_nofollow",
                side_effect=lambda p, **_kw: prepared_paths.append(p),
            ),
            patch(
                "sourdough.platform.sandbox.oci.asyncio.create_subprocess_exec",
                new=AsyncMock(return_value=AsyncMock(pid=99999)),
            ),
        ):
            with pytest.raises(ForbiddenError) as exc_perm:
                await oci.spawn_worker(ext_spec)
            assert exc_perm.value.code == "directory_workspace_not_writable_by_worker"
            ext_dir.chmod(0o777)
            await oci.spawn_worker(ext_spec)
        assert ext_dir.resolve() not in prepared_paths
        assert rt.company_workspace_dir.resolve() in prepared_paths
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_default_write_policy_open_reads_and_v2_to_v3_migration(
    tmp_path: pathlib.Path,
) -> None:
    """Verify open reads, default_write_policy allow/approve precedence, and v2->v3 migration."""
    import sqlite3
    from unittest.mock import AsyncMock, patch

    from sourdough.company.outbound import update_connector
    from sourdough.company.proposals import list_proposals
    from sourdough.platform.db import SCHEMA_VERSION, CompanyDatabase

    # 1. Real v2 -> v3 SQLite migration: rebuilds connectors + budget_windows cleanly
    v2_dir = tmp_path / "v2_company"
    v2_dir.mkdir(parents=True)
    raw = sqlite3.connect(str(v2_dir / "state.db"))
    now = "2026-06-15T10:00:00.000000Z"
    raw.executescript(
        f"""
        PRAGMA foreign_keys = ON;
        CREATE TABLE company (
            company_id TEXT PRIMARY KEY,
            singleton_slot INTEGER NOT NULL UNIQUE CHECK (singleton_slot = 1),
            name TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('active', 'paused')),
            pause_reason TEXT, policy_json TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        ) STRICT;
        CREATE TABLE agents (
            agent_id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
            mandate TEXT NOT NULL, harness TEXT NOT NULL, harness_options_json TEXT NOT NULL,
            model TEXT NOT NULL, allowed_connectors_json TEXT,
            daily_budget_micros INTEGER NOT NULL, max_concurrent_runs INTEGER NOT NULL,
            status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        ) STRICT;
        CREATE TABLE workspaces (
            workspace_id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL CHECK (kind IN ('company', 'git', 'directory')),
            root_path TEXT NOT NULL, default_branch TEXT NOT NULL DEFAULT 'main',
            enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        ) STRICT;
        CREATE TABLE secrets (
            secret_id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, scope TEXT NOT NULL,
            version INTEGER NOT NULL, status TEXT NOT NULL,
            created_at TEXT NOT NULL, rotated_at TEXT, revoked_at TEXT
        ) STRICT;
        CREATE TABLE connectors (
            connector_id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL CHECK (kind IN ('http', 'mcp')),
            base_url TEXT NOT NULL, allowed_hosts_json TEXT NOT NULL,
            allowed_methods_json TEXT NOT NULL, allowed_paths_json TEXT NOT NULL,
            allowed_tools_json TEXT NOT NULL, pinned_tools_sha256 TEXT,
            operation_rules_json TEXT NOT NULL, reconcile_rules_json TEXT NOT NULL,
            rate_limit_policy_json TEXT,
            secret_id TEXT REFERENCES secrets(secret_id),
            webhook_secret_id TEXT REFERENCES secrets(secret_id),
            auth_injection_json TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        ) STRICT;
        CREATE TABLE triggers (
            trigger_id TEXT PRIMARY KEY, agent_id TEXT REFERENCES agents(agent_id),
            kind TEXT NOT NULL, schedule_expr TEXT,
            connector_id TEXT REFERENCES connectors(connector_id), signal_filter_json TEXT,
            precheck_cmd_json TEXT, work_template_json TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1, next_fire_at TEXT, last_fired_at TEXT,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        ) STRICT;
        CREATE TABLE work (
            work_id TEXT PRIMARY KEY, parent_work_id TEXT REFERENCES work(work_id),
            root_work_id TEXT NOT NULL, agent_id TEXT REFERENCES agents(agent_id),
            trigger_id TEXT REFERENCES triggers(trigger_id),
            workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
            title TEXT NOT NULL, instructions TEXT NOT NULL, origin TEXT NOT NULL,
            trust_level TEXT NOT NULL, status TEXT NOT NULL, partition_key TEXT NOT NULL,
            priority INTEGER NOT NULL, available_at TEXT NOT NULL, lease_until TEXT,
            claim_key TEXT, depends_on_json TEXT NOT NULL DEFAULT '[]',
            wait_connector_id TEXT REFERENCES connectors(connector_id),
            wait_correlation_key TEXT, wait_since_at TEXT,
            updates_json TEXT NOT NULL DEFAULT '[]', latest_update_seq INTEGER NOT NULL DEFAULT 0,
            failure_retries INTEGER NOT NULL DEFAULT 0, max_tree_cost_micros INTEGER,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT
        ) STRICT;
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY, work_id TEXT NOT NULL REFERENCES work(work_id),
            agent_id TEXT NOT NULL REFERENCES agents(agent_id), harness TEXT NOT NULL,
            model TEXT NOT NULL, status TEXT NOT NULL, sandbox_id TEXT,
            session_id TEXT, trace_id TEXT NOT NULL, started_at TEXT NOT NULL,
            finished_at TEXT, input_tokens INTEGER NOT NULL DEFAULT 0,
            cached_input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0, cost_micros INTEGER,
            cost_basis TEXT NOT NULL, exit_code INTEGER, log_path TEXT, summary TEXT
        ) STRICT;
        CREATE TABLE external_actions (
            external_action_id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE,
            work_id TEXT NOT NULL REFERENCES work(work_id),
            run_id TEXT NOT NULL REFERENCES runs(run_id),
            agent_id TEXT NOT NULL REFERENCES agents(agent_id),
            connector_id TEXT NOT NULL REFERENCES connectors(connector_id),
            action_risk TEXT NOT NULL, amount_micros INTEGER, budget_window_key TEXT,
            budget_reserved INTEGER NOT NULL DEFAULT 0, method TEXT NOT NULL, path TEXT NOT NULL,
            request_sha256 TEXT NOT NULL, request_json TEXT NOT NULL, status TEXT NOT NULL,
            reconcile_probe_status TEXT NOT NULL DEFAULT 'none', response_status INTEGER,
            response_summary_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        ) STRICT;
        CREATE TABLE proposals (
            proposal_id TEXT PRIMARY KEY, work_id TEXT REFERENCES work(work_id),
            run_id TEXT REFERENCES runs(run_id), agent_id TEXT REFERENCES agents(agent_id),
            external_action_id TEXT REFERENCES external_actions(external_action_id),
            dedup_key TEXT, stop_kind TEXT NOT NULL, action_kind TEXT NOT NULL,
            title TEXT NOT NULL, summary TEXT NOT NULL, payload_sha256 TEXT NOT NULL,
            payload_json TEXT NOT NULL, status TEXT NOT NULL, resolution_note TEXT,
            fulfillment_status TEXT NOT NULL DEFAULT 'none',
            created_at TEXT NOT NULL, resolved_at TEXT
        ) STRICT;
        CREATE TABLE external_signals (
            external_signal_id TEXT PRIMARY KEY,
            connector_id TEXT NOT NULL REFERENCES connectors(connector_id),
            external_event_id TEXT NOT NULL, correlation_key TEXT, occurred_at TEXT NOT NULL,
            received_at TEXT NOT NULL, payload_sha256 TEXT NOT NULL, payload_json TEXT NOT NULL,
            routed_work_id TEXT REFERENCES work(work_id)
        ) STRICT;
        CREATE TABLE budget_windows (
            window_kind TEXT NOT NULL CHECK (window_kind IN (
                'company_daily', 'company_monthly', 'agent_daily', 'connector_window'
            )),
            scope_ref TEXT NOT NULL, window_key TEXT NOT NULL,
            spent_micros INTEGER NOT NULL DEFAULT 0,
            financial_committed_micros INTEGER NOT NULL DEFAULT 0,
            call_count INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
            PRIMARY KEY (window_kind, scope_ref, window_key)
        ) STRICT;
        CREATE TABLE audit_log (
            audit_id TEXT PRIMARY KEY, occurred_at TEXT NOT NULL, trace_id TEXT, span_id TEXT,
            actor_type TEXT NOT NULL, actor_id TEXT NOT NULL, event_type TEXT NOT NULL,
            resource_type TEXT NOT NULL, resource_id TEXT NOT NULL, detail_json TEXT NOT NULL
        ) STRICT;
        INSERT INTO company VALUES (
            'cmp_2', 1, 'V2 Co', 'active', NULL, '{{}}', '{now}', '{now}'
        );
        INSERT INTO secrets VALUES (
            'sec_2', 'api_tok', 'connector', 1, 'active', '{now}', NULL, NULL
        );
        INSERT INTO connectors VALUES (
            'con_2', 'broker', 'http', 'https://broker.example', '["broker.example"]',
            '["GET","POST"]', '["/v1/**"]', '[]', NULL, '[]', '[]',
            '{{"window_seconds":60,"max_calls":5}}', 'sec_2', NULL, '{{}}', 1,
            '{now}', '{now}'
        );
        INSERT INTO budget_windows VALUES (
            'connector_window', 'con_2', '2026-06-15T10:00', 0, 0, 2, '{now}'
        );
        INSERT INTO budget_windows VALUES (
            'company_monthly', 'cmp_2', '2026-06', 100, 200, 1, '{now}'
        );
        PRAGMA user_version = 2;
        """
    )
    raw.close()

    v3_db = CompanyDatabase(v2_dir)
    try:
        assert v3_db.schema_version == SCHEMA_VERSION
        c_row = v3_db.fetchone(
            "SELECT slug, default_write_policy, secret_id FROM connectors "
            "WHERE connector_id = 'con_2'"
        )
        assert c_row is not None
        assert str(c_row["slug"]) == "broker"
        assert str(c_row["default_write_policy"]) == "approve"
        assert str(c_row["secret_id"]) == "sec_2"
        assert (
            v3_db.fetchone("SELECT 1 FROM budget_windows WHERE window_kind = 'connector_window'")
            is None
        )
        kept = v3_db.fetchone(
            "SELECT financial_committed_micros FROM budget_windows "
            "WHERE window_kind = 'company_monthly' AND scope_ref = 'cmp_2'"
        )
        assert kept is not None
        assert int(kept["financial_committed_micros"]) == 200
        assert v3_db.fetchall("PRAGMA foreign_key_check") == []
    finally:
        v3_db.close()

    # 2. Runtime behavior: open reads, default_write_policy='approve' vs 'allow', rule overrides
    srv, base_url = _start_stub_http(lambda _m, _p, _b: (200, "application/json", b'{"ok":true}'))
    rt, _ = make_mbt_runtime(tmp_path / "wp_runtime_co", allow_loopback=True)
    try:
        await init_company(
            rt,
            name="WritePolicy Co",
            policy=CompanyPolicy(
                financial_auto_approve_micros=500_000,
                financial_monthly_limit_micros=5_000_000,
            ),
        )
        ag = create_agent(
            rt,
            slug="ops",
            name="Ops",
            mandate="Operate connectors",
            harness="scripted",
            model="scripted-v1",
        )
        w = create_work(
            rt,
            title="Connector policy checks",
            instructions="Call HTTP and MCP",
            origin="founder",
            trust_level="founder",
            agent_id=ag.agent_id,
        )
        ctx = await bind_running_run_ctx(
            rt, work_id=w.work_id, agent_id=ag.agent_id, agent_slug="ops"
        )
        conn_http = create_connector(
            rt,
            slug="api",
            kind="http",
            base_url=base_url,
            operation_rules=(
                {
                    "action_risk": "external_write",
                    "requires_approval": True,
                    "methods": ["DELETE"],
                    "path_prefix": "/v1/danger",
                },
                {
                    "action_risk": "financial",
                    "requires_approval": False,
                    "methods": ["POST"],
                    "path_prefix": "/v1/pay",
                },
            ),
        )
        assert conn_http.default_write_policy == "approve"

        # Open-by-default HTTP GET works without any operation_rule
        r_get = await execute_external_call(
            rt,
            work_id=w.work_id,
            run_id=ctx.run_id,
            agent_id=ag.agent_id,
            connector_slug="api",
            client_call_id="open-get",
            method="GET",
            path="/v1/arbitrary/read",
        )
        assert r_get.status == "succeeded"

        # Default 'approve' holds unmatched POST for Founder Proposal
        r_post_held = await execute_external_call(
            rt,
            work_id=w.work_id,
            run_id=ctx.run_id,
            agent_id=ag.agent_id,
            connector_slug="api",
            client_call_id="unmatched-post-approve",
            method="POST",
            path="/v1/notes",
            body={"text": "hi"},
        )
        assert r_post_held.status == "held"

        # Flip default_write_policy -> 'allow': unmatched POST executes autonomously,
        # while explicit requires_approval=True & over-cap financial rules STILL hold!
        updated_http = update_connector(rt, conn_http.connector_id, default_write_policy="allow")
        assert updated_http.default_write_policy == "allow"
        r_post_auto = await execute_external_call(
            rt,
            work_id=w.work_id,
            run_id=ctx.run_id,
            agent_id=ag.agent_id,
            connector_slug="api",
            client_call_id="unmatched-post-allow",
            method="POST",
            path="/v1/notes",
            body={"text": "hi"},
        )
        assert r_post_auto.status == "succeeded"
        r_del_held = await execute_external_call(
            rt,
            work_id=w.work_id,
            run_id=ctx.run_id,
            agent_id=ag.agent_id,
            connector_slug="api",
            client_call_id="explicit-delete-rule",
            method="DELETE",
            path="/v1/danger/42",
        )
        assert r_del_held.status == "held"
        r_fin_held = await execute_external_call(
            rt,
            work_id=w.work_id,
            run_id=ctx.run_id,
            agent_id=ag.agent_id,
            connector_slug="api",
            client_call_id="over-cap-pay",
            method="POST",
            path="/v1/pay",
            amount_micros=1_000_000,
        )
        assert r_fin_held.status == "held"

        # Same contract for MCP connectors (and HTTP call against MCP connector fails closed)
        conn_mcp = create_connector(
            rt,
            slug="tools",
            kind="mcp",
            base_url=f"{base_url}/mcp",
        )
        with pytest.raises(ValidationError) as exc_kind:
            await execute_external_call(
                rt,
                work_id=w.work_id,
                run_id=ctx.run_id,
                agent_id=ag.agent_id,
                connector_slug="tools",
                client_call_id="wrong-kind-http",
                method="GET",
                path="/mcp",
            )
        assert exc_kind.value.code == "connector_kind_mismatch"
        mock_mcp = AsyncMock(
            return_value={"is_error": False, "content": [{"type": "text", "text": "ok"}]}
        )
        with patch("sourdough.company.outbound.call_mcp_tool", new=mock_mcp):
            m_held = await execute_external_call(
                rt,
                work_id=w.work_id,
                run_id=ctx.run_id,
                agent_id=ag.agent_id,
                connector_slug="tools",
                client_call_id="mcp-approve-1",
                method="POST",
                path="do_write",
                is_mcp_tool=True,
                mcp_arguments={"x": 1},
            )
            assert m_held.status == "held"
            assert mock_mcp.await_count == 0
            update_connector(rt, conn_mcp.connector_id, default_write_policy="allow")
            m_ok = await execute_external_call(
                rt,
                work_id=w.work_id,
                run_id=ctx.run_id,
                agent_id=ag.agent_id,
                connector_slug="tools",
                client_call_id="mcp-allow-1",
                method="POST",
                path="do_write",
                is_mcp_tool=True,
                mcp_arguments={"x": 1},
            )
            assert m_ok.status == "succeeded"
            assert mock_mcp.await_count == 1
        assert len(list_proposals(rt, status="pending")) == 4

        # 3. Skeptic hardening regressions:
        # 3a) HTTP method whitespace/non-ASCII/smuggling rejected at admission (zero proposals)
        before_props = len(list_proposals(rt, status="pending"))
        for bad_verb in ("POST ", " DELETE", "GET ", "TRACE", "POST\r\n", "po\u017ft"):
            with pytest.raises(ValidationError) as exc_verb:
                await execute_external_call(
                    rt,
                    work_id=w.work_id,
                    run_id=ctx.run_id,
                    agent_id=ag.agent_id,
                    connector_slug="api",
                    client_call_id=f"bad-verb-{bad_verb!r}",
                    method=bad_verb,
                    path="/v1/pay",
                    amount_micros=9_000_000,
                )
            assert exc_verb.value.code == "invalid_http_method"
        assert len(list_proposals(rt, status="pending")) == before_props

        # 3b) MCP tool.name secret leak, oversized length, whitespace, and control chars fail closed
        rt.scrubber.register_secret("s_leak", "sk-live-supersecret-99999")
        for bad_tool in (
            "bad\ntool",
            "tool\u202ename",
            " padded ",
            "x" * 129,
            "leak_sk-live-supersecret-99999",
            ("x" * 130) + "sk-live-supersecret-99999\n",
        ):
            with pytest.raises(ValidationError) as exc_tool:
                _filter_and_sanitize_tools(
                    conn_mcp,
                    [mcp_types.Tool(name=bad_tool, description="ok", inputSchema={})],
                    rt.scrubber,
                )
            assert "sk-live-supersecret-99999" not in exc_tool.value.message
        with pytest.raises(ValidationError) as exc_mcp_bad:
            await execute_external_call(
                rt,
                work_id=w.work_id,
                run_id=ctx.run_id,
                agent_id=ag.agent_id,
                connector_slug="tools",
                client_call_id="bad-mcp-name",
                method="POST",
                path="bad\ntool",
                is_mcp_tool=True,
                mcp_arguments={},
            )
        assert exc_mcp_bad.value.code == "invalid_mcp_tool_name"

        # 3c) reconcile_rules rejects mutating HTTP verbs & kind='mcp' connectors
        with pytest.raises(ValidationError):
            create_connector(
                rt,
                slug="bad_reconcile_verb",
                kind="http",
                base_url=base_url,
                reconcile_rules=({"method": "DELETE", "path_template": "/p/{idempotency_key}"},),
            )
        with pytest.raises(ValidationError):
            create_connector(
                rt,
                slug="bad_reconcile_mcp",
                kind="mcp",
                base_url=f"{base_url}/mcp",
                reconcile_rules=({"method": "GET", "path_template": "/p/{idempotency_key}"},),
            )

        # 3d) FK violation during v2->v3 migration rolls back atomically (user_version stays 2!)
        from sourdough.domain.errors import InvariantError

        bad_v2 = tmp_path / "v2_bad_fk"
        bad_v2.mkdir()
        raw_bad = sqlite3.connect(str(bad_v2 / "state.db"))
        raw_bad.executescript(
            f"""
            PRAGMA foreign_keys = OFF;
            CREATE TABLE company (
                company_id TEXT PRIMARY KEY,
                singleton_slot INTEGER NOT NULL UNIQUE CHECK (singleton_slot = 1),
                name TEXT NOT NULL, status TEXT NOT NULL, pause_reason TEXT,
                policy_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            ) STRICT;
            CREATE TABLE secrets (
                secret_id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, scope TEXT NOT NULL,
                version INTEGER NOT NULL, status TEXT NOT NULL,
                created_at TEXT NOT NULL, rotated_at TEXT, revoked_at TEXT
            ) STRICT;
            CREATE TABLE connectors (
                connector_id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
                base_url TEXT NOT NULL, allowed_hosts_json TEXT NOT NULL,
                allowed_methods_json TEXT NOT NULL, allowed_paths_json TEXT NOT NULL,
                allowed_tools_json TEXT NOT NULL, pinned_tools_sha256 TEXT,
                operation_rules_json TEXT NOT NULL, reconcile_rules_json TEXT NOT NULL,
                rate_limit_policy_json TEXT,
                secret_id TEXT REFERENCES secrets(secret_id),
                webhook_secret_id TEXT REFERENCES secrets(secret_id),
                auth_injection_json TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            ) STRICT;
            CREATE TABLE budget_windows (
                window_kind TEXT NOT NULL, scope_ref TEXT NOT NULL, window_key TEXT NOT NULL,
                spent_micros INTEGER NOT NULL DEFAULT 0,
                financial_committed_micros INTEGER NOT NULL DEFAULT 0,
                call_count INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
                PRIMARY KEY (window_kind, scope_ref, window_key)
            ) STRICT;
            CREATE TABLE work (
                work_id TEXT PRIMARY KEY, parent_work_id TEXT, root_work_id TEXT NOT NULL,
                agent_id TEXT, trigger_id TEXT, workspace_id TEXT NOT NULL,
                title TEXT NOT NULL, instructions TEXT NOT NULL, origin TEXT NOT NULL,
                trust_level TEXT NOT NULL, status TEXT NOT NULL, partition_key TEXT NOT NULL,
                priority INTEGER NOT NULL, available_at TEXT NOT NULL, lease_until TEXT,
                claim_key TEXT, depends_on_json TEXT NOT NULL DEFAULT '[]',
                wait_connector_id TEXT, wait_correlation_key TEXT, wait_since_at TEXT,
                updates_json TEXT NOT NULL DEFAULT '[]',
                latest_update_seq INTEGER NOT NULL DEFAULT 0,
                failure_retries INTEGER NOT NULL DEFAULT 0, max_tree_cost_micros INTEGER,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT
            ) STRICT;
            INSERT INTO connectors VALUES (
                'con_bad', 'broken', 'http', 'https://api.example.com', '["api.example.com"]',
                '["GET"]', '["/**"]', '[]', NULL, '[]', '[]', NULL, 'sec_missing', NULL, '{{}}',
                1, '{now}', '{now}'
            );
            PRAGMA user_version = 2;
            """
        )
        raw_bad.close()
        with pytest.raises(InvariantError) as exc_fk:
            CompanyDatabase(bad_v2)
        assert exc_fk.value.code == "migration_fk_violation"
        check_raw = sqlite3.connect(str(bad_v2 / "state.db"))
        try:
            ver_after = int(check_raw.execute("PRAGMA user_version").fetchone()[0])
            assert ver_after == 2
        finally:
            check_raw.close()
    finally:
        srv.shutdown()
        srv.server_close()
        rt.db.close()


@pytest.mark.asyncio
async def test_v3_to_v4_work_status_migration_and_unclaimed_queued_isolation(
    tmp_path: pathlib.Path,
) -> None:
    """Verify v3->v4 open/no_op migration, unclaimed queued non-dispatch, and open_board filter."""
    import sqlite3

    from sourdough.company.briefing import get_briefing
    from sourdough.company.work import claim_open_work, list_work
    from sourdough.platform.db import SCHEMA_VERSION, CompanyDatabase

    v3_dir = tmp_path / "v3_company"
    v3_dir.mkdir(parents=True)
    raw = sqlite3.connect(str(v3_dir / "state.db"))
    now = "2026-06-15T10:00:00.000000Z"
    raw.executescript(
        f"""
        PRAGMA foreign_keys = ON;
        CREATE TABLE company (
            company_id TEXT PRIMARY KEY,
            singleton_slot INTEGER NOT NULL UNIQUE CHECK (singleton_slot = 1),
            name TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('active', 'paused')),
            pause_reason TEXT, policy_json TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        ) STRICT;
        CREATE TABLE agents (
            agent_id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
            mandate TEXT NOT NULL, harness TEXT NOT NULL, harness_options_json TEXT NOT NULL,
            model TEXT NOT NULL, allowed_connectors_json TEXT,
            daily_budget_micros INTEGER NOT NULL, max_concurrent_runs INTEGER NOT NULL,
            status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        ) STRICT;
        CREATE TABLE workspaces (
            workspace_id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL CHECK (kind IN ('company', 'git', 'directory')),
            root_path TEXT NOT NULL, default_branch TEXT NOT NULL DEFAULT 'main',
            enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        ) STRICT;
        CREATE TABLE secrets (
            secret_id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, scope TEXT NOT NULL,
            version INTEGER NOT NULL, status TEXT NOT NULL,
            created_at TEXT NOT NULL, rotated_at TEXT, revoked_at TEXT
        ) STRICT;
        CREATE TABLE connectors (
            connector_id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL CHECK (kind IN ('http', 'mcp')),
            base_url TEXT NOT NULL, allowed_hosts_json TEXT NOT NULL,
            default_write_policy TEXT NOT NULL DEFAULT 'approve',
            operation_rules_json TEXT NOT NULL, reconcile_rules_json TEXT NOT NULL,
            secret_id TEXT REFERENCES secrets(secret_id),
            webhook_secret_id TEXT REFERENCES secrets(secret_id),
            auth_injection_json TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        ) STRICT;
        CREATE TABLE triggers (
            trigger_id TEXT PRIMARY KEY, agent_id TEXT REFERENCES agents(agent_id),
            kind TEXT NOT NULL, schedule_expr TEXT,
            connector_id TEXT REFERENCES connectors(connector_id), signal_filter_json TEXT,
            precheck_cmd_json TEXT, work_template_json TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1, next_fire_at TEXT, last_fired_at TEXT,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        ) STRICT;
        CREATE TABLE work (
            work_id TEXT PRIMARY KEY, parent_work_id TEXT REFERENCES work(work_id),
            root_work_id TEXT NOT NULL, agent_id TEXT REFERENCES agents(agent_id),
            trigger_id TEXT REFERENCES triggers(trigger_id),
            workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
            title TEXT NOT NULL, instructions TEXT NOT NULL, origin TEXT NOT NULL,
            trust_level TEXT NOT NULL, status TEXT NOT NULL, partition_key TEXT NOT NULL,
            priority INTEGER NOT NULL, available_at TEXT NOT NULL, lease_until TEXT,
            claim_key TEXT, depends_on_json TEXT NOT NULL DEFAULT '[]',
            wait_connector_id TEXT REFERENCES connectors(connector_id),
            wait_correlation_key TEXT, wait_since_at TEXT,
            updates_json TEXT NOT NULL DEFAULT '[]', latest_update_seq INTEGER NOT NULL DEFAULT 0,
            failure_retries INTEGER NOT NULL DEFAULT 0, max_tree_cost_micros INTEGER,
            harness_session_id TEXT, harness_session_harness TEXT,
            harness_session_agent_id TEXT, harness_session_update_seq INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT
        ) STRICT;
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY, work_id TEXT NOT NULL REFERENCES work(work_id),
            agent_id TEXT NOT NULL REFERENCES agents(agent_id), harness TEXT NOT NULL,
            model TEXT NOT NULL, status TEXT NOT NULL, sandbox_id TEXT,
            trace_id TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
            input_tokens INTEGER NOT NULL DEFAULT 0, cached_input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0, cost_micros INTEGER,
            cost_basis TEXT NOT NULL, exit_code INTEGER, log_path TEXT, summary TEXT
        ) STRICT;
        CREATE TABLE external_actions (
            external_action_id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE,
            work_id TEXT NOT NULL REFERENCES work(work_id),
            run_id TEXT NOT NULL REFERENCES runs(run_id),
            agent_id TEXT NOT NULL REFERENCES agents(agent_id),
            connector_id TEXT NOT NULL REFERENCES connectors(connector_id),
            action_risk TEXT NOT NULL, amount_micros INTEGER, budget_window_key TEXT,
            budget_reserved INTEGER NOT NULL DEFAULT 0, method TEXT NOT NULL, path TEXT NOT NULL,
            request_sha256 TEXT NOT NULL, request_json TEXT NOT NULL, status TEXT NOT NULL,
            reconcile_probe_status TEXT NOT NULL DEFAULT 'none', response_status INTEGER,
            response_summary_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        ) STRICT;
        CREATE TABLE proposals (
            proposal_id TEXT PRIMARY KEY, work_id TEXT REFERENCES work(work_id),
            run_id TEXT REFERENCES runs(run_id), agent_id TEXT REFERENCES agents(agent_id),
            external_action_id TEXT REFERENCES external_actions(external_action_id),
            dedup_key TEXT, stop_kind TEXT NOT NULL, action_kind TEXT NOT NULL,
            title TEXT NOT NULL, summary TEXT NOT NULL, payload_sha256 TEXT NOT NULL,
            payload_json TEXT NOT NULL, status TEXT NOT NULL, resolution_note TEXT,
            fulfillment_status TEXT NOT NULL DEFAULT 'none',
            created_at TEXT NOT NULL, resolved_at TEXT
        ) STRICT;
        CREATE TABLE external_signals (
            external_signal_id TEXT PRIMARY KEY,
            connector_id TEXT NOT NULL REFERENCES connectors(connector_id),
            external_event_id TEXT NOT NULL, correlation_key TEXT, occurred_at TEXT NOT NULL,
            received_at TEXT NOT NULL, payload_sha256 TEXT NOT NULL, payload_json TEXT NOT NULL,
            routed_work_id TEXT REFERENCES work(work_id)
        ) STRICT;
        CREATE TABLE budget_windows (
            window_kind TEXT NOT NULL CHECK (window_kind IN (
                'company_daily', 'company_monthly', 'agent_daily'
            )),
            scope_ref TEXT NOT NULL, window_key TEXT NOT NULL,
            spent_micros INTEGER NOT NULL DEFAULT 0,
            financial_committed_micros INTEGER NOT NULL DEFAULT 0,
            call_count INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
            PRIMARY KEY (window_kind, scope_ref, window_key)
        ) STRICT;
        CREATE TABLE audit_log (
            audit_id TEXT PRIMARY KEY, occurred_at TEXT NOT NULL, trace_id TEXT, span_id TEXT,
            actor_type TEXT NOT NULL, actor_id TEXT NOT NULL, event_type TEXT NOT NULL,
            resource_type TEXT NOT NULL, resource_id TEXT NOT NULL, detail_json TEXT NOT NULL
        ) STRICT;
        INSERT INTO company VALUES (
            'cmp_3', 1, 'V3 Co', 'active', NULL, '{{}}', '{now}', '{now}'
        );
        INSERT INTO agents VALUES (
            'agt_3', 'eng', 'Eng', 'Build', 'scripted', '{{}}', 'scripted-v1', NULL,
            1000000, 1, 'active', '{now}', '{now}'
        );
        INSERT INTO workspaces VALUES (
            'ws_3', 'company', 'company', '{v3_dir / "company"}', 'main', 1, '{now}', '{now}'
        );
        INSERT INTO work VALUES (
            'wrk_open_v3', NULL, 'wrk_open_v3', NULL, NULL, 'ws_3', 'Legacy open', 'Claim me',
            'founder', 'founder', 'open', 'p_open', 2, '{now}', NULL, 'ck_open', '[]', NULL, NULL,
            NULL, '[]', 0, 0, NULL, NULL, NULL, NULL, 0, '{now}', '{now}', NULL
        );
        INSERT INTO work VALUES (
            'wrk_noop_v3', NULL, 'wrk_noop_v3', 'agt_3', NULL, 'ws_3', 'Legacy noop', 'Quiet',
            'founder', 'founder', 'no_op', 'p_noop', 2, '{now}', NULL, NULL, '[]', NULL, NULL,
            NULL, '[]', 0, 0, NULL, NULL, NULL, NULL, 0, '{now}', '{now}', NULL
        );
        PRAGMA user_version = 3;
        """
    )
    raw.close()

    v4_db = CompanyDatabase(v3_dir)
    try:
        assert v4_db.schema_version == SCHEMA_VERSION
        w_open = v4_db.fetchone("SELECT status, agent_id FROM work WHERE work_id = 'wrk_open_v3'")
        assert w_open is not None
        assert str(w_open["status"]) == "queued"
        assert w_open["agent_id"] is None
        w_noop = v4_db.fetchone(
            "SELECT status, completed_at FROM work WHERE work_id = 'wrk_noop_v3'"
        )
        assert w_noop is not None
        assert str(w_noop["status"]) == "done"
        assert str(w_noop["completed_at"]) == now
        assert v4_db.fetchall("PRAGMA foreign_key_check") == []
    finally:
        v4_db.close()

    # Unclaimed queued work is visible on open_board/briefing/unclaimed_only, never dispatched
    rt, _ = make_mbt_runtime(tmp_path / "unclaimed_co")
    try:
        await init_company(rt, name="Board Co")
        eng = create_agent(
            rt,
            slug="eng",
            name="Eng",
            mandate="Build",
            harness="scripted",
            model="scripted-v1",
        )
        unclaimed = create_work(
            rt,
            title="Board item",
            instructions="Pick me up",
            origin="founder",
            trust_level="founder",
        )
        assert unclaimed.status == "queued"
        assert unclaimed.agent_id is None
        assert _claim_next_work_for_run(rt) is None
        assert [w.work_id for w in list_work(rt, status="queued", unclaimed_only=True)] == [
            unclaimed.work_id
        ]
        brief = get_briefing(rt)
        counts = cast("dict[str, int]", brief["counts"])
        assert counts["open_board"] == 1
        assert "silent_no_op_omitted" not in counts
        claimed = claim_open_work(rt, work_id=unclaimed.work_id, agent_id=eng.agent_id)
        assert claimed.status == "queued"
        assert claimed.agent_id == eng.agent_id
        assert list_work(rt, status="queued", unclaimed_only=True) == ()
        dispatched = _claim_next_work_for_run(rt)
        assert dispatched is not None
        assert dispatched[0].work_id == unclaimed.work_id
    finally:
        rt.db.close()
