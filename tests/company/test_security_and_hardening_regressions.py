"""Targeted regression tests locking every security, containment, and gateway hardening fix."""

from __future__ import annotations

import http.server
import json
import pathlib
import subprocess
import sys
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
from sourdough.company.memory import validate_memory_and_skill_changes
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
    row_to_changeset,
    row_to_connector,
    row_to_proposal,
    row_to_work,
)
from sourdough.company.scheduler import (
    _claim_next_work_for_run,
    _finalize_run,
    recover_expired_leases,
    wake_due_waiting_work,
)
from sourdough.company.signals import ingest_external_signal
from sourdough.company.verification_gate import (
    _land_approved_audit_changeset,
    land_changeset_three_step,
    record_audit_verdict,
    settle_natural_exit_tx,
)
from sourdough.company.work import create_work, steer_work, wait_work
from sourdough.company.workspaces import (
    attach_git_workspace,
    get_workspace_by_slug,
    update_workspace,
    write_protected_file,
)
from sourdough.domain.clock import utc_month_key
from sourdough.domain.errors import (
    BudgetExceededError,
    ConflictError,
    ForbiddenError,
    PausedError,
    UnauthorizedError,
    ValidationError,
)
from sourdough.domain.ids import new_ephemeral_token
from sourdough.domain.policy import (
    classify_external_operation,
    is_protected_path,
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
    commit_and_submit_clone,
    init_attached_git_repo,
    make_mbt_runtime,
)

if TYPE_CHECKING:
    import asyncio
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
            mode="execute",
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
        mode="execute",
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
async def test_verification_gate_pre_scan_secret_never_touches_git_and_blocks_cross_ws(
    tmp_path: pathlib.Path,
) -> None:
    """Secret scan rejects before git commit/push; unmounted & disabled workspaces fail closed."""
    rt, _ = make_mbt_runtime(tmp_path)
    try:
        await init_company(rt, name="Gate Reg")
        repo_a = tmp_path / "repo_a"
        repo_b = tmp_path / "repo_b"
        init_attached_git_repo(repo_a)
        init_attached_git_repo(repo_b)
        ws_a = await attach_git_workspace(rt, slug="repo_a", root_path=str(repo_a))
        await attach_git_workspace(rt, slug="repo_b", root_path=str(repo_b))
        ag = create_agent(
            rt,
            slug="dev",
            name="Dev",
            mandate="Code",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("repo_a:**", "repo_b:**", "company:**"),
        )
        secret_val = "sk-live-top-secret-never-commit-998877"
        upsert_secret(rt, slug="api_key", scope="connector", plaintext=secret_val)
        w = create_work(
            rt,
            title="Edit repo_a",
            instructions="Write code",
            origin="founder",
            trust_level="founder",
            agent_id=ag.agent_id,
            workspace_id=ws_a.workspace_id,
        )
        ctx = await bind_running_run_ctx(
            rt,
            work_id=w.work_id,
            agent_id=ag.agent_id,
            agent_slug="dev",
            workspace_slug="repo_a",
        )

        # 1) Cross-workspace overwrite attempt rejected
        (ctx.work_clone_dir / "touch.txt").write_text("hi\n", encoding="utf-8")
        with pytest.raises(ForbiddenError) as exc_ws:
            await commit_and_submit_clone(rt, ctx=ctx, action="checkpoint", workspace_slug="repo_b")
        assert exc_ws.value.code == "workspace_not_mounted"
        (ctx.work_clone_dir / "touch.txt").unlink()

        # 2) Secret leak rejected BEFORE any commit/ref touches repo_a Git object store
        (ctx.work_clone_dir / "leak.txt").write_text(f"TOKEN={secret_val}\n", encoding="utf-8")
        with pytest.raises(ForbiddenError) as exc_sec:
            await commit_and_submit_clone(rt, ctx=ctx, action="complete")
        assert exc_sec.value.code == "secret_leak_detected"
        refs = subprocess.run(
            ["git", "-C", str(repo_a), "show-ref"], capture_output=True, text=True, check=True
        ).stdout
        assert "refs/changesets/" not in refs
        subprocess.run(
            ["git", "-C", str(ctx.work_clone_dir), "reset", "--hard", ctx.base_sha],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(ctx.work_clone_dir), "clean", "-fd"],
            check=True,
            capture_output=True,
        )

        # 3) Disabled workspace rejected
        update_workspace(rt, ws_a.workspace_id, enabled=False)
        (ctx.work_clone_dir / "ok.txt").write_text("ok\n", encoding="utf-8")
        with pytest.raises(ForbiddenError) as exc_dis:
            await commit_and_submit_clone(rt, ctx=ctx, action="complete")
        assert exc_dis.value.code == "workspace_disabled"
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_audit_and_isolated_research_fail_closed_and_checkpoint_audit_no_overclose(
    tmp_path: pathlib.Path,
) -> None:
    """Empty audit_allowed_read_connectors denies all; isolated_research blocks writes."""
    srv, base_url = _start_stub_http(lambda _m, _p, _b: (200, "application/json", b'{"ok":true}'))
    rt, _ = make_mbt_runtime(tmp_path)
    try:
        # Default policy has audit_allowed_read_connectors=() -> must fail CLOSED!
        await init_company(
            rt,
            name="CleanRoom Reg",
            policy=CompanyPolicy(audit_required_paths=("company:docs/**",)),
        )
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("company:docs/**",),
        )
        bob = create_agent(
            rt,
            slug="bob",
            name="Bob",
            mandate="Audit",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("company:docs/**",),
        )
        create_connector(
            rt,
            slug="ext_api",
            kind="http",
            base_url=base_url,
            allowed_methods=("GET", "POST"),
            allowed_paths=("/v1/**",),
            operation_rules=(
                cast(
                    "dict[str, object]",
                    asdict(OperationRule(action_risk="read", methods=("GET",), path_prefix="/v1/")),
                ),
                cast(
                    "dict[str, object]",
                    asdict(
                        OperationRule(
                            action_risk="external_write", methods=("POST",), path_prefix="/v1/"
                        )
                    ),
                ),
            ),
        )
        # Isolated research blocks external_write
        w_res = create_work(
            rt,
            title="Research",
            instructions="Read only",
            origin="founder",
            trust_level="founder",
            mode="isolated_research",
            agent_id=alice.agent_id,
        )
        ctx_res = await bind_running_run_ctx(
            rt,
            work_id=w_res.work_id,
            agent_id=alice.agent_id,
            agent_slug="alice",
            mode="isolated_research",
        )
        with pytest.raises(ForbiddenError) as exc_iso:
            await execute_external_call(
                rt,
                work_id=ctx_res.work_id,
                run_id=ctx_res.run_id,
                agent_id=alice.agent_id,
                connector_slug="ext_api",
                client_call_id="iso-wr-1",
                method="POST",
                path="/v1/mutate",
            )
        assert exc_iso.value.code == "isolated_research_write_forbidden"

        # Tier-1 checkpoint audit: empty audit allowlist fails closed, wrong target rejected,
        # and approved checkpoint keeps parent work queued (NOT prematurely done!)
        w_chk = create_work(
            rt,
            title="Doc checkpoint",
            instructions="Write docs/a.md",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_chk = await bind_running_run_ctx(
            rt, work_id=w_chk.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        doc_f = ctx_chk.work_clone_dir / "docs" / "a.md"
        doc_f.parent.mkdir(parents=True, exist_ok=True)
        doc_f.write_text("# Draft\n", encoding="utf-8")
        sub = await commit_and_submit_clone(rt, ctx=ctx_chk, action="checkpoint")
        chg_id = str(sub["changeset_id"])
        audit_row = rt.db.fetchone(
            "SELECT work_id FROM work WHERE target_changeset_id = ?", (chg_id,)
        )
        assert audit_row is not None
        ctx_aud = await bind_running_run_ctx(
            rt,
            work_id=str(audit_row["work_id"]),
            agent_id=bob.agent_id,
            agent_slug="bob",
            mode="audit",
        )
        with pytest.raises(ForbiddenError) as exc_aud_read:
            await execute_external_call(
                rt,
                work_id=ctx_aud.work_id,
                run_id=ctx_aud.run_id,
                agent_id=bob.agent_id,
                connector_slug="ext_api",
                client_call_id="aud-r-1",
                method="GET",
                path="/v1/items",
            )
        assert exc_aud_read.value.code == "audit_connector_not_allowlisted"
        assert await discover_visible_mcp_tools(rt, agent_id=bob.agent_id, mode="audit") == []

        # Create a second pending changeset and verify audit work pinned to chg_id cannot approve it
        w_other = create_work(
            rt,
            title="Other doc",
            instructions="Write docs/b.md",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_other = await bind_running_run_ctx(
            rt, work_id=w_other.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        doc_b = ctx_other.work_clone_dir / "docs" / "b.md"
        doc_b.parent.mkdir(parents=True, exist_ok=True)
        doc_b.write_text("# Other\n", encoding="utf-8")
        sub_b = await commit_and_submit_clone(rt, ctx=ctx_other, action="checkpoint")
        other_chg_id = str(sub_b["changeset_id"])

        with pytest.raises(ForbiddenError) as exc_wrong:
            await record_audit_verdict(
                rt,
                ctx=ctx_aud,
                audited_changeset_id=other_chg_id,
                outcome="approved",
                title="Wrong",
                summary="Wrong",
                evidence={"observations": ["x"]},
            )
        assert exc_wrong.value.code == "audit_target_mismatch"

        _, landed = await record_audit_verdict(
            rt,
            ctx=ctx_aud,
            audited_changeset_id=chg_id,
            outcome="approved",
            title="Checkpoint OK",
            summary="Clean",
            evidence={"observations": ["docs/a.md looks good"]},
        )
        assert landed is not None
        assert landed.status == "merged"
        parent_row = rt.db.fetchone("SELECT * FROM work WHERE work_id = ?", (w_chk.work_id,))
        assert parent_row is not None
        assert row_to_work(dict(parent_row)).status == "queued"
    finally:
        rt.db.close()
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_http_url_override_empty_allowlists_ssrf_6to4_and_mcp_schema_sanitization() -> None:
    """Block urljoin scheme override, empty allowlists, 6to4 metadata, and nested MCP poisoning."""
    scrubber = SecretScrubber()
    scrubber.register_secret("s1", "sk-secret-inside-schema-999")
    conn = ConnectorRecord(
        connector_id="con_1",
        slug="c1",
        kind="http",
        base_url="https://api.example.com",
        allowed_hosts=("api.example.com",),
        allowed_methods=("GET",),
        allowed_paths=("/v1/**",),
        allowed_tools=(),
        pinned_tools_sha256=None,
        operation_rules=(),
        reconcile_rules=(),
        rate_limit_policy=None,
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

    # MCP empty allowed_tools fails closed; inputSchema strings are recursively scrubbed
    mcp_empty = ConnectorRecord(**{**asdict(conn), "kind": "mcp", "allowed_tools": ()})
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
    assert _filter_and_sanitize_tools(mcp_empty, [raw_tool], scrubber).tools == ()
    mcp_ok = ConnectorRecord(**{**asdict(conn), "kind": "mcp", "allowed_tools": ("read_x",)})
    disc = _filter_and_sanitize_tools(mcp_ok, [raw_tool], scrubber)
    assert len(disc.tools) == 1
    schema_dump = json.dumps(disc.tools[0].input_schema)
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
        assert resp_multi.usage.input_tokens == 500
        assert resp_multi.usage.output_tokens == 250

        # 3) SSE stream response meters exact tokens from message_start + message_delta
        resp = await proxy.forward(
            bearer_token="tok-pin",
            provider="anthropic",
            inference_path="v1/messages",
            body_bytes=b'{"model":"claude-3-5-haiku-latest","stream":true}',
        )
        assert resp.usage.input_tokens == 500
        assert resp.usage.cached_input_tokens == 100
        assert resp.usage.output_tokens == 250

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
                max_company_memory_bytes=100,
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
            allowed_methods=("POST",),
            allowed_paths=("/v1/charge/ok",),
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

        # 4) founder-decisions.md protected; [EXPIRED] line cannot bypass byte cap; nested .git
        assert is_protected_path("company", "memory/company/founder-decisions.md", co.policy)
        with pytest.raises(ValidationError) as exc_cap:
            validate_memory_and_skill_changes(
                agent_slug="ops",
                retired_agent_slugs=frozenset(),
                workspace_slug="company",
                changed_paths=("memory/company/bloat.md",),
                workspace_files={
                    "memory/company/bloat.md": ("[EXPIRED] old\n" + ("A" * 200)).encode("utf-8")
                },
                policy=co.policy,
            )
        assert exc_cap.value.code == "company_memory_cap_exceeded"
        with pytest.raises(ValidationError) as exc_yaml:
            validate_memory_and_skill_changes(
                agent_slug="ops",
                retired_agent_slugs=frozenset(),
                workspace_slug="company",
                changed_paths=("skills/bad/SKILL.md",),
                workspace_files={"skills/bad/SKILL.md": b"---\nname: [unclosed\n---\nbody"},
                policy=co.policy,
            )
        assert exc_yaml.value.code == "invalid_skill_frontmatter"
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
async def test_standing_checks_from_trusted_main_audit_no_early_wake_and_verdict_cas(
    tmp_path: pathlib.Path,
) -> None:
    """Protect .sourdough/** on attached_git, load checks from main, block early audit wake."""
    rt, _ = make_mbt_runtime(tmp_path)
    try:
        co = await init_company(
            rt,
            name="Trusted Gate Co",
            policy=CompanyPolicy(audit_required_paths=("repo_a:src/**",)),
        )
        repo_a = tmp_path / "repo_a"
        init_attached_git_repo(repo_a)
        ws_a = await attach_git_workspace(rt, slug="repo_a", root_path=str(repo_a))
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("repo_a:**",),
        )
        bob = create_agent(
            rt,
            slug="bob",
            name="Bob",
            mandate="Audit",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("repo_a:**",),
        )
        # Seed trusted standing check on main that always fails unless sentinel file exists
        check_script = "import pathlib, sys; sys.exit(0 if pathlib.Path('OK').exists() else 1)"
        checks_doc = json.dumps(
            {
                "checks": [
                    {
                        "name": "must_have_sentinel",
                        "command": [sys.executable, "-c", check_script],
                        "timeout_seconds": 10,
                    }
                ]
            }
        )
        await write_protected_file(
            rt,
            workspace_slug="repo_a",
            rel_path=".sourdough/checks.json",
            content=checks_doc,
            reason="Seed trusted standing checks",
        )
        assert is_protected_path("repo_a", ".sourdough/checks.json", co.policy)

        # Agent attempts to empty .sourdough/checks.json in its clone without creating OK sentinel
        w1 = create_work(
            rt,
            title="Bypass check",
            instructions="Try deleting checks",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            workspace_id=ws_a.workspace_id,
        )
        ctx1 = await bind_running_run_ctx(
            rt,
            work_id=w1.work_id,
            agent_id=alice.agent_id,
            agent_slug="alice",
            workspace_slug="repo_a",
        )
        (ctx1.work_clone_dir / ".sourdough" / "checks.json").write_text(
            '{"checks": []}\n', encoding="utf-8"
        )
        with pytest.raises(ValidationError) as exc_chk:
            await commit_and_submit_clone(rt, ctx=ctx1, action="complete")
        assert exc_chk.value.code == "standing_checks_failed"

        # Now satisfy trusted check and submit Tier-1 audit changeset
        (ctx1.work_clone_dir / ".sourdough" / "checks.json").write_text(
            checks_doc, encoding="utf-8"
        )
        (ctx1.work_clone_dir / "OK").write_text("1\n", encoding="utf-8")
        (ctx1.work_clone_dir / "src").mkdir(parents=True, exist_ok=True)
        (ctx1.work_clone_dir / "src" / "m.py").write_text("X = 1\n", encoding="utf-8")
        sub = await commit_and_submit_clone(rt, ctx=ctx1, action="complete")
        assert sub["tier"] == "tier1_audit"
        chg_id = str(sub["changeset_id"])

        # wake_due_waiting_work MUST NOT wake author work while pending_audit is active!
        assert wake_due_waiting_work(rt) == 0
        w_row = rt.db.fetchone("SELECT * FROM work WHERE work_id = ?", (w1.work_id,))
        assert w_row is not None
        assert row_to_work(dict(w_row)).status == "waiting"

        # Concurrent/duplicate audit verdict and landing a rejected changeset both fail closed
        audit_row = rt.db.fetchone(
            "SELECT work_id FROM work WHERE target_changeset_id = ?", (chg_id,)
        )
        assert audit_row is not None
        ctx_aud = await bind_running_run_ctx(
            rt,
            work_id=str(audit_row["work_id"]),
            agent_id=bob.agent_id,
            agent_slug="bob",
            workspace_slug="repo_a",
            mode="audit",
        )
        await record_audit_verdict(
            rt,
            ctx=ctx_aud,
            audited_changeset_id=chg_id,
            outcome="changes_requested",
            title="Reject",
            summary="Fix",
            evidence={"observations": ["bad"]},
        )
        with pytest.raises(ConflictError):
            await record_audit_verdict(
                rt,
                ctx=ctx_aud,
                audited_changeset_id=chg_id,
                outcome="approved",
                title="Late approve",
                summary="Race",
                evidence={"observations": ["late"]},
            )
        with pytest.raises(ConflictError) as exc_term:
            await land_changeset_three_step(rt, changeset_id=chg_id)
        assert exc_term.value.code == "changeset_terminal"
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
        mode="execute",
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
                audit_required_paths=("company:docs/**",),
                require_owner_approval_paths=("company:gated/**",),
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
            writable_paths=("company:docs/**", "company:gated/**"),
        )
        bob = create_agent(
            rt,
            slug="bob",
            name="Bob",
            mandate="Audit",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("company:docs/**",),
        )

        # P1-R3-1: `wake_due_waiting_work` excludes `merging` changesets too
        w_merge = create_work(
            rt,
            title="Doc audit merge",
            instructions="Write docs/m.md",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_m = await bind_running_run_ctx(
            rt, work_id=w_merge.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        doc_m = ctx_m.work_clone_dir / "docs" / "m.md"
        doc_m.parent.mkdir(parents=True, exist_ok=True)
        doc_m.write_text("# Merge window\n", encoding="utf-8")
        sub_m = await commit_and_submit_clone(rt, ctx=ctx_m, action="complete")
        chg_m_id = str(sub_m["changeset_id"])
        with rt.db.write_tx() as tx:
            tx.execute(
                "UPDATE changesets SET status = 'merging' WHERE changeset_id = ?", (chg_m_id,)
            )
        clock.advance(3600)
        assert wake_due_waiting_work(rt) == 0
        wm_row = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w_merge.work_id,))
        assert wm_row is not None
        assert str(wm_row["status"]) == "waiting"

        # P2-R3-3: Pause during `_land_approved_audit_changeset` marks `rejected` + `landing_paused`
        await pause_company(rt, reason="test pause during audit landing")
        chg_m_row = rt.db.fetchone("SELECT * FROM changesets WHERE changeset_id = ?", (chg_m_id,))
        assert chg_m_row is not None
        chg_m_rec = row_to_changeset(dict(chg_m_row))
        with pytest.raises(PausedError):
            await _land_approved_audit_changeset(
                rt,
                ctx=ctx_m,
                chg=chg_m_rec,
                audited_changeset_id=chg_m_id,
                submit_action="complete",
            )
        chg_after_p = rt.db.fetchone(
            "SELECT status FROM changesets WHERE changeset_id = ?", (chg_m_id,)
        )
        assert chg_after_p is not None
        assert str(chg_after_p["status"]) == "rejected"
        upd_p = rt.db.fetchone(
            "SELECT updates_json FROM work WHERE work_id = ?",
            (w_merge.work_id,),
        )
        assert upd_p is not None
        parsed_updates = json.loads(str(upd_p["updates_json"]))
        assert parsed_updates[-1]["kind"] == "landing_paused"

        # Resume company for remaining assertions
        with rt.db.write_tx() as tx:
            tx.execute("UPDATE company SET status = 'active' WHERE singleton_slot = 1")

        # P2-R3-1: Founder approving a Tier-2 `checkpoint` proposal requeues `blocked` parent work
        w_gate = create_work(
            rt,
            title="Gated checkpoint",
            instructions="Write gated/k.md",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_g = await bind_running_run_ctx(
            rt, work_id=w_gate.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        gf = ctx_g.work_clone_dir / "gated" / "k.md"
        gf.parent.mkdir(parents=True, exist_ok=True)
        gf.write_text("# Checkpointed gated file\n", encoding="utf-8")
        sub_g = await commit_and_submit_clone(rt, ctx=ctx_g, action="checkpoint")
        chg_g_id = str(sub_g["changeset_id"])
        prop_g_row = rt.db.fetchone(
            "SELECT proposal_id, payload_sha256 FROM proposals WHERE changeset_id = ?",
            (chg_g_id,),
        )
        assert prop_g_row is not None
        await resolve_proposal(
            rt,
            proposal_id=str(prop_g_row["proposal_id"]),
            action="approve",
            expected_payload_sha256=str(prop_g_row["payload_sha256"]),
        )
        wg_row = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w_gate.work_id,))
        assert wg_row is not None
        assert str(wg_row["status"]) == "queued"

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
            allowed_methods=("GET", "POST"),
            allowed_paths=("/v1/**",),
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
    """Lock all Codex PR #467 review findings: merged checks, WIP replay, audit seq, wait, queue."""
    from sourdough.company.company import update_agent
    from sourdough.platform.git_cli import (
        clone_standalone,
        commit_direct_files_cas,
        fetch_verified_commit,
        resolve_ref_sha,
        run_git,
    )

    rt, clock = make_mbt_runtime(tmp_path / "codex_r_co", allow_loopback=True)
    try:
        await init_company(
            rt,
            name="Codex Review Co",
            policy=CompanyPolicy(
                audit_required_paths=("company:audited/**",),
            ),
        )
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("company:work/**", "company:audited/**"),
        )
        bob = create_agent(
            rt,
            slug="bob",
            name="Bob",
            mandate="Audit",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("company:work/**",),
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

        # 1) Codex P2-1: Consecutive Tier-0 pushes on the SAME line land cleanly via Git
        w_chk = create_work(
            rt,
            title="Multi-checkpoint",
            instructions="Edit same line twice",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_chk = await bind_running_run_ctx(
            rt, work_id=w_chk.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        f_notes = ctx_chk.work_clone_dir / "work" / "notes.txt"
        f_notes.parent.mkdir(parents=True, exist_ok=True)
        f_notes.write_text("line1=v1\n", encoding="utf-8")
        r1 = await commit_and_submit_clone(rt, ctx=ctx_chk, action="checkpoint")
        assert r1["status"] == "merged"
        f_notes.write_text("line1=v2\n", encoding="utf-8")
        r2 = await commit_and_submit_clone(rt, ctx=ctx_chk, action="complete")
        assert r2["status"] == "merged"
        assert r2["work_status"] == "running"

        # 2) Codex P1-1: Standing checks verify COMBINED merged tree (`main + checked_sha`)
        await write_protected_file(
            rt,
            workspace_slug="company",
            rel_path=".sourdough/checks.json",
            content=json.dumps(
                {
                    "checks": [
                        {
                            "name": "no-ab-combo",
                            "command": [
                                sys.executable,
                                "-c",
                                (
                                    "import pathlib, sys; "
                                    "sys.exit(1 if (pathlib.Path('work/a.txt').exists() "
                                    "and pathlib.Path('work/b.txt').exists()) else 0)"
                                ),
                            ],
                            "timeout_seconds": 15,
                        }
                    ]
                }
            ),
            reason="Add combined-tree invariant check",
        )
        w_combo = create_work(
            rt,
            title="Add b.txt",
            instructions="Write work/b.txt",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_combo = await bind_running_run_ctx(
            rt, work_id=w_combo.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        # Another commit lands work/a.txt onto main AFTER ctx_combo cloned base_sha
        co_ws = get_workspace_by_slug(rt, "company")
        co_repo = pathlib.Path(co_ws.root_path)
        head_before_a = await resolve_ref_sha(co_repo, "refs/heads/main")
        await commit_direct_files_cas(
            co_repo,
            rt.staging_dir,
            branch="main",
            expected_branch_sha=head_before_a,
            files={"work/a.txt": "A\n"},
            commit_message="Concurrent a.txt",
        )
        fb = ctx_combo.work_clone_dir / "work" / "b.txt"
        fb.parent.mkdir(parents=True, exist_ok=True)
        fb.write_text("B\n", encoding="utf-8")
        with pytest.raises(ValidationError) as exc_combo:
            await commit_and_submit_clone(rt, ctx=ctx_combo, action="complete")
        assert exc_combo.value.code == "standing_checks_failed"
        # Reset standing checks for remaining assertions
        await write_protected_file(
            rt,
            workspace_slug="company",
            rel_path=".sourdough/checks.json",
            content=json.dumps({"checks": []}),
            reason="Clear checks",
        )

        # 3) Codex P1-2: `clone_standalone` replays WIP delta onto newer `main` (no silent revert)
        m0 = await resolve_ref_sha(co_repo, "refs/heads/main")
        wip_src = tmp_path / "wip_src"
        await clone_standalone(co_repo, wip_src, commit_sha=m0)
        (wip_src / "work").mkdir(parents=True, exist_ok=True)
        (wip_src / "work" / "mine.txt").write_text("wip-edit\n", encoding="utf-8")
        await run_git(("add", "-A"), cwd=wip_src)
        await run_git(("commit", "-m", "WIP save"), cwd=wip_src)
        _, wip_sha_out, _ = await run_git(("rev-parse", "HEAD"), cwd=wip_src)
        await fetch_verified_commit(
            co_repo, wip_src, commit_sha=wip_sha_out.strip(), target_ref="refs/wip/wrk_replay_test"
        )
        m1 = await commit_direct_files_cas(
            co_repo,
            rt.staging_dir,
            branch="main",
            expected_branch_sha=m0,
            files={"work/other.txt": "newer-main\n"},
            commit_message="Other agent commit",
        )
        resumed = tmp_path / "wip_resumed"
        conflicted = await clone_standalone(
            co_repo, resumed, commit_sha=m1, wip_ref="refs/wip/wrk_replay_test"
        )
        assert conflicted is False
        assert (resumed / "work" / "mine.txt").read_text(encoding="utf-8") == "wip-edit\n"
        assert (resumed / "work" / "other.txt").read_text(encoding="utf-8") == "newer-main\n"

        # 4) Codex P1-3: Founder `steer_work` during Tier-1 audit blocks stale audit landing
        w_aud = create_work(
            rt,
            title="Audited doc",
            instructions="Write audited/spec.md",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_aud_a = await bind_running_run_ctx(
            rt, work_id=w_aud.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        fa = ctx_aud_a.work_clone_dir / "audited" / "spec.md"
        fa.parent.mkdir(parents=True, exist_ok=True)
        fa.write_text("# v1\n", encoding="utf-8")
        sub_aud = await commit_and_submit_clone(rt, ctx=ctx_aud_a, action="complete")
        chg_aud_id = str(sub_aud["changeset_id"])
        aud_w_row = rt.db.fetchone(
            "SELECT work_id FROM work WHERE target_changeset_id = ?", (chg_aud_id,)
        )
        assert aud_w_row is not None
        # Founder steers parent work while audit is pending -> increments latest_update_seq!
        steer_work(rt, work_id=w_aud.work_id, note="Change approach before landing")
        ctx_aud_b = await bind_running_run_ctx(
            rt,
            work_id=str(aud_w_row["work_id"]),
            agent_id=bob.agent_id,
            agent_slug="bob",
            mode="audit",
        )
        with pytest.raises(ConflictError) as exc_stale:
            await record_audit_verdict(
                rt,
                ctx=ctx_aud_b,
                audited_changeset_id=chg_aud_id,
                outcome="approved",
                title="LGTM",
                summary="Looks good",
                evidence={"observations": ["verified"]},
            )
        assert exc_stale.value.code == "stale_context"
        chg_aud_row = rt.db.fetchone(
            "SELECT status FROM changesets WHERE changeset_id = ?", (chg_aud_id,)
        )
        assert chg_aud_row is not None
        assert str(chg_aud_row["status"]) == "rejected"
        wa_after = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w_aud.work_id,))
        assert wa_after is not None
        assert str(wa_after["status"]) != "done"

        # 5) Codex P1-4: `wait_work` settles `runs`, revokes LLM proxy, and allows re-claim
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
        # LLM proxy token is revoked in 0ms
        with pytest.raises(UnauthorizedError):
            await rt.llm_proxy.forward(
                bearer_token="wait-proxy-tok",
                provider="openai",
                inference_path="v1/responses",
                body_bytes=b'{"model":"gpt-6-luna"}',
            )

        # 6) Codex P2-2 + Aging: 210 blocked P1 works + 205 fresh P2 works never starve aged P3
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
        w_aged_p3 = create_work(
            rt,
            title="Aged P3",
            instructions="Waited past priority_aging_seconds",
            origin="founder",
            trust_level="founder",
            agent_id=bob.agent_id,
            priority=3,
        )
        # Advance clock past aging threshold (default 1800s) before creating 205 fresh P2 works
        clock.advance(2000)
        for idx in range(205):
            create_work(
                rt,
                title=f"Fresh P2 #{idx}",
                instructions="Newer than aged P3",
                origin="founder",
                trust_level="founder",
                agent_id=bob.agent_id,
                priority=2,
            )
        claimed = _claim_next_work_for_run(rt)
        assert claimed is not None
        assert claimed[0].work_id == w_aged_p3.work_id

        # 7) Skeptic P1-4 + P1-3: Tier-0 checkpoint 3-way merge sync preserves concurrent edits
        #    on the same file AND syncs `.gitignore` / `.github/**` without silent revert!
        from sourdough.platform.git_cli import read_file_at_ref

        ws_repo = rt.company_dir / "company.git"
        shared_init = "\n".join(f"line {i}" for i in range(1, 21)) + "\n"
        main_s0 = await resolve_ref_sha(ws_repo, "refs/heads/main")
        await commit_direct_files_cas(
            ws_repo,
            rt.staging_dir,
            branch="main",
            expected_branch_sha=main_s0,
            files={"work/shared.txt": shared_init},
            commit_message="Seed work/shared.txt",
        )
        w_3w = create_work(
            rt,
            title="3-way merge checkpoint",
            instructions="Edit line 20 then checkpoint and complete",
            origin="founder",
            trust_level="founder",
            agent_id=bob.agent_id,
        )
        ctx_3w = await bind_running_run_ctx(
            rt, work_id=w_3w.work_id, agent_id=bob.agent_id, agent_slug="bob"
        )
        # Concurrent edit on line 1 + `.gitignore` + `.github/ci.yml` lands while worker is running
        main_s1 = await resolve_ref_sha(ws_repo, "refs/heads/main")
        await commit_direct_files_cas(
            ws_repo,
            rt.staging_dir,
            branch="main",
            expected_branch_sha=main_s1,
            files={
                "work/shared.txt": "CONCURRENT LINE 1\n"
                + "\n".join(f"line {i}" for i in range(2, 21))
                + "\n",
                ".gitignore": "*.tmp\n",
                ".github/ci.yml": "on: push\n",
            },
            commit_message="Concurrent line 1 + dotgit metadata",
        )
        # Worker edits line 20 of work/shared.txt and pushes Tier-0 commit (3-way merge)
        worker_shared = "\n".join(f"line {i}" for i in range(1, 20)) + "\nWORKER LINE 20\n"
        (ctx_3w.work_clone_dir / "work/shared.txt").write_text(worker_shared, encoding="utf-8")
        res_cp = await commit_and_submit_clone(
            rt, ctx=ctx_3w, action="checkpoint", summary="Checkpoint line 20"
        )
        assert res_cp["status"] == "merged"
        # Worker then adds final.txt and pushes -> concurrent edits stay intact on main!
        (ctx_3w.work_clone_dir / "work/final.txt").write_text("done\n", encoding="utf-8")
        res_fin = await commit_and_submit_clone(
            rt, ctx=ctx_3w, action="complete", summary="Finish after 3-way checkpoint"
        )
        assert res_fin["status"] == "merged"
        final_shared = await read_file_at_ref(ws_repo, "work/shared.txt", ref="refs/heads/main")
        assert "CONCURRENT LINE 1" in final_shared
        assert "WORKER LINE 20" in final_shared
        assert await read_file_at_ref(ws_repo, ".gitignore", ref="refs/heads/main") == "*.tmp\n"
        assert (
            await read_file_at_ref(ws_repo, ".github/ci.yml", ref="refs/heads/main") == "on: push\n"
        )

        # 8) Skeptic P1-5 & P1-6 & P1-9: `_record_wip_conflict_tx` clears `wip_ref`; early-settled
        #    `_finalize_run` backfills unpriced tokens + `sandbox_id` & logs `completed` status;
        #    `_resolve_llm_secret` + `_has_any_llm_secret_row` handle absent/active/revoked rows.
        from sourdough.company.outbound import revoke_secret, upsert_secret
        from sourdough.company.scheduler import (
            _finalize_run,
            _has_any_llm_secret_row,
            _record_wip_conflict_tx,
            _resolve_llm_secret,
        )
        from sourdough.domain.types import TokenUsage, WorkerRunResult

        assert _resolve_llm_secret(rt, "openai") is None
        assert not _has_any_llm_secret_row(rt, "openai")
        sec_oai = upsert_secret(rt, slug="openai", scope="llm_provider", plaintext="sk-test-oai-1")
        assert _resolve_llm_secret(rt, "openai") == "sk-test-oai-1"
        assert _has_any_llm_secret_row(rt, "openai")
        revoke_secret(rt, sec_oai.secret_id)
        assert _resolve_llm_secret(rt, "openai") is None
        assert _has_any_llm_secret_row(rt, "openai")

        with rt.db.write_tx() as tx:
            tx.execute(
                "UPDATE work SET wip_ref = 'refs/wip/stale' WHERE work_id = ?", (w_wait.work_id,)
            )
        cleared_w = _record_wip_conflict_tx(rt, work_id=w_wait.work_id, base_sha=main_s1)
        assert cleared_w is not None
        assert cleared_w.wip_ref is None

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
    """Lock PR #467 Round-2 findings: cancelled land, company WIP, trigger skip, quota, leases."""
    from sourdough.company.mcp_tools import _handle_wait_tool
    from sourdough.company.runtime import ActiveRunContext
    from sourdough.company.triggers import create_trigger, evaluate_due_triggers
    from sourdough.company.verification_gate import land_changeset_three_step
    from sourdough.company.work import cancel_work_cascade
    from sourdough.company.workspaces import attach_git_workspace
    from sourdough.domain.errors import RateLimitError
    from sourdough.platform.git_cli import clone_standalone, init_bare_company_repo, resolve_ref_sha

    rt, clock = make_mbt_runtime(tmp_path / "codex_r2_co", allow_loopback=True)
    srv, base_url = _start_stub_http(
        lambda _m, _p, _b: (500, "application/json", b'{"error":"upstream_down"}')
    )
    try:
        await init_company(
            rt,
            name="Round2 Co",
            policy=CompanyPolicy(audit_required_paths=("company:audited/**",)),
        )
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("company:**", "app:**"),
        )
        # 1) Cancelled Work MUST reject landing & remain cancelled
        w_can = create_work(
            rt,
            title="Cancel before land",
            instructions="Submit audited change then cancel",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_can = await bind_running_run_ctx(
            rt, work_id=w_can.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        (ctx_can.work_clone_dir / "audited").mkdir(parents=True, exist_ok=True)
        (ctx_can.work_clone_dir / "audited/x.txt").write_text("x\n", encoding="utf-8")
        sub_can = await commit_and_submit_clone(
            rt, ctx=ctx_can, action="complete", summary="Audited"
        )
        chg_can_id = str(sub_can["changeset_id"])
        await cancel_work_cascade(rt, work_id=w_can.work_id)
        with pytest.raises(ConflictError) as exc_term:
            await land_changeset_three_step(rt, changeset_id=chg_can_id, close_work_done=True)
        assert exc_term.value.code == "work_terminal"
        chg_row = rt.db.fetchone(
            "SELECT status FROM changesets WHERE changeset_id = ?", (chg_can_id,)
        )
        assert chg_row is not None
        assert str(chg_row["status"]) == "rejected"
        w_can_row = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w_can.work_id,))
        assert w_can_row is not None
        assert str(w_can_row["status"]) == "cancelled"

        # 2) Attached-workspace `_handle_wait_tool` persists BOTH `wip_ref` and `company_wip_ref`
        app_bare = tmp_path / "app.git"
        await init_bare_company_repo(app_bare, initial_files={"README.md": "app\n"})
        await attach_git_workspace(rt, slug="app", root_path=str(app_bare), default_branch="main")
        w_att = create_work(
            rt,
            title="Attached wait WIP",
            instructions="Edit both clones then wait",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            workspace_slug="app",
        )
        ctx_att = await bind_running_run_ctx(
            rt,
            work_id=w_att.work_id,
            agent_id=alice.agent_id,
            agent_slug="alice",
            workspace_slug="app",
        )
        co_repo = rt.company_dir / "company.git"
        co_head = await resolve_ref_sha(co_repo, "refs/heads/main")
        co_clone = ctx_att.work_clone_dir.parent / "company"
        await clone_standalone(co_repo, co_clone, commit_sha=co_head)
        ctx_att_full = ActiveRunContext(
            token=ctx_att.token,
            run_id=ctx_att.run_id,
            work_id=ctx_att.work_id,
            agent_id=ctx_att.agent_id,
            agent_slug=ctx_att.agent_slug,
            workspace_id=ctx_att.workspace_id,
            workspace_slug=ctx_att.workspace_slug,
            mode=ctx_att.mode,
            base_sha=ctx_att.base_sha,
            work_clone_dir=ctx_att.work_clone_dir,
            company_clone_dir=co_clone,
            trace_id=ctx_att.trace_id,
            company_base_sha=co_head,
        )
        rt.mcp_tokens.register(ctx_att_full)
        (ctx_att.work_clone_dir / "app_wip.txt").write_text("app-wip\n", encoding="utf-8")
        (co_clone / "memory/agents/alice/wip_note.md").parent.mkdir(parents=True, exist_ok=True)
        (co_clone / "memory/agents/alice/wip_note.md").write_text("co-wip\n", encoding="utf-8")
        wait_res = await _handle_wait_tool(
            rt, ctx_att_full, {"wake_at": "2026-06-15T12:00:00.000000Z"}
        )
        assert wait_res["status"] == "waiting"
        # Persistent work sandboxes keep local edits untouched across $0 hibernate (no WIP mirror)
        assert (ctx_att.work_clone_dir / "app_wip.txt").read_text(encoding="utf-8") == "app-wip\n"
        assert (co_clone / "memory/agents/alice/wip_note.md").read_text(
            encoding="utf-8"
        ) == "co-wip\n"

        # 3) Duplicate-claim trigger advances `next_fire_at` instead of staying overdue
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

        # 4) Failed read retry charges connector quota before redispatching
        create_connector(
            rt,
            slug="flaky_read",
            kind="http",
            base_url=base_url,
            allowed_methods=("GET",),
            allowed_paths=("/status",),
            rate_limit_policy={
                "window_seconds": 60,
                "max_calls": 1,
                "per_agent_max_calls": 1,
                "p1_reserved_calls": 0,
            },
        )
        w_q = create_work(
            rt,
            title="Quota retry",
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
        with pytest.raises(RateLimitError):
            await execute_external_call(
                rt,
                work_id=w_q.work_id,
                run_id=ctx_q.run_id,
                agent_id=alice.agent_id,
                connector_slug="flaky_read",
                client_call_id="retry-read-1",
                method="GET",
                path="/status",
            )

        # 5) Parent work leasing `company:src/**` can delegate `company:src/api/**` to a child
        w_par = create_work(
            rt,
            title="Parent lease",
            instructions="Delegate subdir",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            owned_paths=("company:src/**",),
        )
        w_child = create_work(
            rt,
            title="Child lease",
            instructions="Own api subdir",
            origin="agent",
            trust_level="system",
            agent_id=alice.agent_id,
            parent_work_id=w_par.work_id,
            owned_paths=("company:src/api/**",),
        )
        assert w_child.parent_work_id == w_par.work_id
        # Unrelated work overlapping child/parent still conflicts!
        with pytest.raises(ConflictError) as exc_own:
            create_work(
                rt,
                title="Foreign overlap",
                instructions="Must fail",
                origin="founder",
                trust_level="founder",
                agent_id=alice.agent_id,
                owned_paths=("company:src/api/routes.py",),
            )
        assert exc_own.value.code == "owned_paths_conflict"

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
    """Lock PR #467 Round-3 findings: Tier-2 seq, dep wait, clean WIP clear, MCP, signals, UTC."""
    from sourdough.company.mcp_tools import _handle_wait_tool
    from sourdough.company.runtime import ActiveRunContext
    from sourdough.platform.egress.mcp_client import (
        _filter_and_sanitize_tools,
        _list_all_tools_bounded,
    )
    from sourdough.platform.git_cli import clone_standalone, init_bare_company_repo, resolve_ref_sha

    rt, _ = make_mbt_runtime(tmp_path / "codex_r3_co", allow_loopback=True)
    try:
        await init_company(
            rt,
            name="Round3 Co",
            policy=CompanyPolicy(require_owner_approval_paths=("company:gated/**",)),
        )
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("company:**", "app:**"),
        )

        # 1) Tier-2 proposal approval forwards `expected_update_seq` and rejects after steering
        w_t2 = create_work(
            rt,
            title="Tier-2 gated",
            instructions="Edit gated file",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_t2 = await bind_running_run_ctx(
            rt, work_id=w_t2.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        (ctx_t2.work_clone_dir / "gated").mkdir(parents=True, exist_ok=True)
        (ctx_t2.work_clone_dir / "gated/spec.txt").write_text("v1\n", encoding="utf-8")
        sub_t2 = await commit_and_submit_clone(
            rt, ctx=ctx_t2, action="complete", summary="Gated v1"
        )
        assert sub_t2["status"] == "pending_proposal"
        prop_row = rt.db.fetchone(
            "SELECT proposal_id, payload_sha256 FROM proposals WHERE changeset_id = ?",
            (str(sub_t2["changeset_id"]),),
        )
        assert prop_row is not None
        # Founder steers work while proposal is pending -> latest_update_seq becomes 1
        steer_work(rt, work_id=w_t2.work_id, note="Change v1 to v2 before landing")
        resolved_prop = await resolve_proposal(
            rt,
            proposal_id=str(prop_row["proposal_id"]),
            action="approve",
            expected_payload_sha256=str(prop_row["payload_sha256"]),
        )
        assert resolved_prop.fulfillment_status == "failed"
        chg_t2 = rt.db.fetchone(
            "SELECT status FROM changesets WHERE changeset_id = ?", (str(sub_t2["changeset_id"]),)
        )
        assert chg_t2 is not None
        assert str(chg_t2["status"]) == "rejected"

        # 2) `wait_work` returns immediately when a waited dependency already failed/cancelled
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

        # 3) Clean `_handle_wait_tool` explicitly clears prior `wip_ref` and `company_wip_ref`
        app_bare = tmp_path / "app_r3.git"
        await init_bare_company_repo(app_bare, initial_files={"README.md": "app\n"})
        await attach_git_workspace(rt, slug="app", root_path=str(app_bare), default_branch="main")
        w_wip = create_work(
            rt,
            title="Clean wait clears WIP",
            instructions="Revert edits and wait",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            workspace_slug="app",
        )
        with rt.db.write_tx() as tx:
            tx.execute(
                """
                UPDATE work SET wip_ref = 'refs/wip/old', company_wip_ref = 'refs/wip/old-co'
                WHERE work_id = ?
                """,
                (w_wip.work_id,),
            )
        ctx_wip = await bind_running_run_ctx(
            rt,
            work_id=w_wip.work_id,
            agent_id=alice.agent_id,
            agent_slug="alice",
            workspace_slug="app",
        )
        co_repo = rt.company_dir / "company.git"
        co_head = await resolve_ref_sha(co_repo, "refs/heads/main")
        co_clone = ctx_wip.work_clone_dir.parent / "company"
        await clone_standalone(co_repo, co_clone, commit_sha=co_head)
        ctx_wip_full = ActiveRunContext(
            token=ctx_wip.token,
            run_id=ctx_wip.run_id,
            work_id=ctx_wip.work_id,
            agent_id=ctx_wip.agent_id,
            agent_slug=ctx_wip.agent_slug,
            workspace_id=ctx_wip.workspace_id,
            workspace_slug=ctx_wip.workspace_slug,
            mode=ctx_wip.mode,
            base_sha=ctx_wip.base_sha,
            work_clone_dir=ctx_wip.work_clone_dir,
            company_clone_dir=co_clone,
            trace_id=ctx_wip.trace_id,
            company_base_sha=co_head,
        )
        rt.mcp_tokens.register(ctx_wip_full)
        # Neither clone has dirty edits -> both wip_ref and company_wip_ref MUST be cleared!
        w_res = await _handle_wait_tool(rt, ctx_wip_full, {"wake_at": "2026-06-15T12:00:00+00:00"})
        assert w_res["status"] == "waiting"
        wip_row = rt.db.fetchone(
            "SELECT wip_ref, company_wip_ref, available_at FROM work WHERE work_id = ?",
            (w_wip.work_id,),
        )
        assert wip_row is not None
        assert wip_row["wip_ref"] is None
        assert wip_row["company_wip_ref"] is None
        assert str(wip_row["available_at"]) == "2026-06-15T12:00:00.000000Z"

        # 4) Canonicalize non-canonical ISO-8601 timestamps & preserve signal correlation after wake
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
            allowed_tools=("page_tool_2",),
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
        disc = _filter_and_sanitize_tools(conn_mcp, paged_tools, rt.scrubber)
        assert len(disc.tools) == 1
        props = cast("dict[str, dict[str, object]]", disc.tools[0].input_schema["properties"])
        assert props["state"]["enum"] == ["in  progress", "done"]
        assert props["state"]["pattern"] == long_pattern
        assert props["fixed"]["const"] == "exact  spaces"
        assert props["state"]["description"] == "Status withnoise"
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_codex_pr467_round4_review_regressions(tmp_path: pathlib.Path) -> None:
    """Lock PR #467 Round-4 findings: renames, Idempotency-Key, shared budget, research, etc."""
    import time

    from sourdough.company.mcp_tools import _handle_decision_tool, _handle_record_finding
    from sourdough.company.triggers import create_trigger, evaluate_due_triggers
    from sourdough.domain.errors import BudgetExceededError
    from sourdough.platform.egress.llm_proxy import LlmBudgetProxy, RegisteredProxyGrant
    from sourdough.platform.egress.ssrf import SsrfPolicy
    from sourdough.platform.git_cli import clone_standalone, resolve_ref_sha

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
        await init_company(
            rt,
            name="Round4 Co",
            policy=CompanyPolicy(audit_required_paths=("company:audited/**",)),
        )
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("company:work/**", "company:audited/**"),
        )
        bob = create_agent(
            rt,
            slug="bob",
            name="Bob",
            mandate="Review",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("company:**",),
        )

        # 1) Renaming non-writable `COMPANY.md` -> `work/copied.md` MUST fail `path_not_writable`
        w_ren = create_work(
            rt,
            title="Rename bypass attempt",
            instructions="Rename COMPANY.md",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_ren = await bind_running_run_ctx(
            rt, work_id=w_ren.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        (ctx_ren.work_clone_dir / "work").mkdir(parents=True, exist_ok=True)
        (ctx_ren.work_clone_dir / "COMPANY.md").rename(ctx_ren.work_clone_dir / "work/copied.md")
        with pytest.raises(ForbiddenError) as exc_ren:
            await commit_and_submit_clone(rt, ctx=ctx_ren, action="complete", summary="Renamed")
        assert exc_ren.value.code == "path_not_writable"

        # 2) HTTP write transmits server-authoritative `Idempotency-Key` header
        create_connector(
            rt,
            slug="idem_http",
            kind="http",
            base_url=f"http://127.0.0.1:{idem_port}",
            allowed_methods=("POST",),
            allowed_paths=("/v1/orders",),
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

        # 4) `isolated_research` settles to `done` and wakes dependent work after recording finding
        w_res = create_work(
            rt,
            title="Research",
            instructions="Investigate",
            origin="founder",
            trust_level="founder",
            agent_id=bob.agent_id,
            mode="isolated_research",
        )
        w_dep = create_work(
            rt,
            title="Depends on research",
            instructions="Wait for research",
            origin="founder",
            trust_level="founder",
            agent_id=bob.agent_id,
            depends_on=(w_res.work_id,),
        )
        with rt.db.write_tx() as tx:
            tx.execute("UPDATE work SET status = 'waiting' WHERE work_id = ?", (w_dep.work_id,))
        ctx_res = await bind_running_run_ctx(
            rt,
            work_id=w_res.work_id,
            agent_id=bob.agent_id,
            agent_slug="bob",
            mode="isolated_research",
        )
        await _handle_record_finding(
            rt,
            ctx_res,
            {"title": "Found root cause", "summary": "Evidence attached", "evidence": {"x": 1}},
        )
        r_res = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w_res.work_id,))
        r_dep = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w_dep.work_id,))
        assert r_res is not None
        assert str(r_res["status"]) == "done"
        assert r_dep is not None
        assert str(r_dep["status"]) == "queued"

        # 5) Invalid trigger `work_template` rejected at creation; failing trigger isolated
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

        # 7) Foreign active `owned_paths` lease enforced on unleased submit;
        #    audit `changes_requested` preserves rejected candidate in `work.wip_ref`
        w_lease = create_work(
            rt,
            title="Leased subtree",
            instructions="Own work/leased/**",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            owned_paths=("company:work/leased/**",),
        )
        w_unleased = create_work(
            rt,
            title="Unleased intruder",
            instructions="Try editing work/leased/a.txt",
            origin="founder",
            trust_level="founder",
            agent_id=bob.agent_id,
        )
        ctx_unl = await bind_running_run_ctx(
            rt, work_id=w_unleased.work_id, agent_id=bob.agent_id, agent_slug="bob"
        )
        (ctx_unl.work_clone_dir / "work/leased").mkdir(parents=True, exist_ok=True)
        (ctx_unl.work_clone_dir / "work/leased/a.txt").write_text("intrude\n", encoding="utf-8")
        with pytest.raises(ConflictError) as exc_lease:
            await commit_and_submit_clone(rt, ctx=ctx_unl, action="complete", summary="Intrude")
        assert exc_lease.value.code == "owned_paths_conflict"
        assert w_lease.work_id != w_unleased.work_id

        # Audit changes_requested restores submitted candidate into author's `wip_ref`
        w_aud = create_work(
            rt,
            title="Audited rework",
            instructions="Submit then revise",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_a = await bind_running_run_ctx(
            rt, work_id=w_aud.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        (ctx_a.work_clone_dir / "audited").mkdir(parents=True, exist_ok=True)
        (ctx_a.work_clone_dir / "audited/draft.txt").write_text("draft-v1\n", encoding="utf-8")
        sub_a = await commit_and_submit_clone(rt, ctx=ctx_a, action="complete", summary="Draft v1")
        chg_a_id = str(sub_a["changeset_id"])
        aud_w_row = rt.db.fetchone(
            "SELECT work_id FROM work WHERE mode = 'audit' AND target_changeset_id = ?",
            (chg_a_id,),
        )
        assert aud_w_row is not None
        ctx_rev = await bind_running_run_ctx(
            rt,
            work_id=str(aud_w_row["work_id"]),
            agent_id=bob.agent_id,
            agent_slug="bob",
            mode="audit",
        )
        await record_audit_verdict(
            rt,
            ctx=ctx_rev,
            audited_changeset_id=chg_a_id,
            outcome="changes_requested",
            title="Fix draft",
            summary="Needs tweak",
            evidence={"observations": ["audited/draft.txt:1 needs revision"]},
        )
        rework_row = rt.db.fetchone(
            "SELECT status, wip_ref FROM work WHERE work_id = ?", (w_aud.work_id,)
        )
        assert rework_row is not None
        assert str(rework_row["status"]) == "queued"
        assert str(rework_row["wip_ref"]) == f"refs/changesets/{chg_a_id}"
        co_repo = rt.company_dir / "company.git"
        co_head = await resolve_ref_sha(co_repo, "refs/heads/main")
        restored = tmp_path / "restored_audit_draft"
        assert not await clone_standalone(
            co_repo, restored, commit_sha=co_head, wip_ref=str(rework_row["wip_ref"])
        )
        assert (restored / "audited/draft.txt").read_text(encoding="utf-8") == "draft-v1\n"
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
        mode="execute",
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
    """Lock Issue #468: MCP idempotency, connector validation, seq recheck, retire, steer."""
    from sourdough.company.company import update_agent
    from sourdough.company.mcp_tools import _handle_ext_tool
    from sourdough.company.outbound import list_connectors
    from sourdough.company.proposals import resolve_proposal
    from sourdough.company.runtime import row_to_agent
    from sourdough.company.work import record_finding
    from sourdough.platform.git_cli import clone_standalone, resolve_ref_sha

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
            writable_paths=("company:**",),
            allowed_connectors=("orders_mcp",),
        )
        bob = create_agent(
            rt,
            slug="bob",
            name="Bob",
            mandate="Assist",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("company:work/**",),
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
                slug="bad_rl",
                kind="http",
                base_url="https://api.example.com",
                rate_limit_policy={"max_calls": 5, "p1_reserved_calls": 10},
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
            allowed_tools=("get_quote", "create_order"),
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

        # 3) Zero-diff natural exit settles cleanly to `done` without expected_update_seq ceremony
        w_zdiff = create_work(
            rt,
            title="Zero-diff natural exit",
            instructions="Record finding then exit cleanly",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_zdiff = await bind_running_run_ctx(
            rt, work_id=w_zdiff.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        record_finding(
            rt,
            title="Observed",
            summary="Done",
            evidence={"observations": ["verified"]},
            work_id=w_zdiff.work_id,
            run_id=ctx_zdiff.run_id,
            agent_id=alice.agent_id,
        )
        with rt.db.write_tx() as tx:
            co_now = get_company_required(rt, tx=tx)
            w_z_row = tx.fetchone("SELECT * FROM work WHERE work_id = ?", (w_zdiff.work_id,))
            a_z_row = tx.fetchone("SELECT * FROM agents WHERE agent_id = ?", (alice.agent_id,))
            assert w_z_row is not None
            assert a_z_row is not None
            st_z = settle_natural_exit_tx(
                rt,
                tx,
                company=co_now,
                work=row_to_work(dict(w_z_row)),
                agent=row_to_agent(dict(a_z_row)),
                run_id=ctx_zdiff.run_id,
                trace_id=ctx_zdiff.trace_id,
                summary="Done",
                now=rt.now_iso(),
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

        # 5) Founder-steered Tier-2 proposal preserves submitted candidate in `wip_ref`
        w_t2 = create_work(
            rt,
            title="Charter tweak",
            instructions="Propose COMPANY.md update",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_t2 = await bind_running_run_ctx(
            rt, work_id=w_t2.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        (ctx_t2.work_clone_dir / "COMPANY.md").write_text(
            "# Revised Charter v2\n", encoding="utf-8"
        )
        sub_t2 = await commit_and_submit_clone(
            rt, ctx=ctx_t2, action="complete", summary="Update charter"
        )
        chg_t2_id = str(sub_t2["changeset_id"])
        prop_row = rt.db.fetchone(
            "SELECT proposal_id, payload_sha256 FROM proposals WHERE changeset_id = ?",
            (chg_t2_id,),
        )
        assert prop_row is not None
        await resolve_proposal(
            rt,
            proposal_id=str(prop_row["proposal_id"]),
            action="steer",
            expected_payload_sha256=str(prop_row["payload_sha256"]),
            resolution_note="Keep v2 heading, expand section 2",
        )
        steered_row = rt.db.fetchone(
            "SELECT status, wip_ref FROM work WHERE work_id = ?", (w_t2.work_id,)
        )
        assert steered_row is not None
        assert str(steered_row["status"]) == "queued"
        assert str(steered_row["wip_ref"]) == f"refs/changesets/{chg_t2_id}"
        co_repo = rt.company_dir / "company.git"
        co_head = await resolve_ref_sha(co_repo, "refs/heads/main")
        restored = tmp_path / "restored_steered_t2"
        assert not await clone_standalone(
            co_repo, restored, commit_sha=co_head, wip_ref=str(steered_row["wip_ref"])
        )
        assert (restored / "COMPANY.md").read_text(encoding="utf-8") == "# Revised Charter v2\n"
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
    from sourdough.company.proposals import settle_pending_fulfillments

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
            writable_paths=("company:**",),
            allowed_connectors=("pay_mcp",),
        )
        bob = create_agent(
            rt,
            slug="bob",
            name="Bob",
            mandate="Subtask",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("company:work/**",),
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

        # 2) update_connector rejects empty/whitespace pinned_tools_sha256
        pay_conn = create_connector(
            rt,
            slug="pay_mcp",
            kind="mcp",
            base_url="https://pay.example.com",
            pinned_tools_sha256="a" * 64,
            allowed_tools=("charge",),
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
            update_connector(rt, pay_conn.connector_id, pinned_tools_sha256="")
        with pytest.raises(ValidationError):
            update_connector(rt, pay_conn.connector_id, pinned_tools_sha256="   ")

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

        # 5) Crash recovery on interrupted approved gated_changeset preserves WIP ref
        w_rec = create_work(
            rt,
            title="Interrupted charter",
            instructions="Edit COMPANY.md",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )
        ctx_rec = await bind_running_run_ctx(
            rt, work_id=w_rec.work_id, agent_id=alice.agent_id, agent_slug="alice"
        )
        (ctx_rec.work_clone_dir / "COMPANY.md").write_text("# Interrupted v3\n", encoding="utf-8")
        sub_rec = await commit_and_submit_clone(
            rt, ctx=ctx_rec, action="complete", summary="Charter v3"
        )
        chg_rec_id = str(sub_rec["changeset_id"])
        with rt.db.write_tx() as tx:
            tx.execute(
                """
                UPDATE proposals SET status = 'approved', fulfillment_status = 'pending'
                WHERE changeset_id = ?
                """,
                (chg_rec_id,),
            )
        assert await settle_pending_fulfillments(rt) == 1
        rec_row = rt.db.fetchone(
            "SELECT status, wip_ref FROM work WHERE work_id = ?", (w_rec.work_id,)
        )
        assert rec_row is not None
        assert str(rec_row["status"]) == "queued"
        assert str(rec_row["wip_ref"]) == f"refs/changesets/{chg_rec_id}"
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
            writable_paths=("company:**",),
        )
        bob = create_agent(
            rt,
            slug="bob",
            name="Bob",
            mandate="Legacy",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("company:work/**",),
        )
        w_b1 = create_work(
            rt,
            title="Bob leased backlog 1",
            instructions="Own work/bob/**",
            origin="founder",
            trust_level="founder",
            agent_id=bob.agent_id,
            owned_paths=("company:work/bob/**",),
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

        # Owned-path lease previously held by Bob's cancelled work is now free for Alice
        w_reclaim = create_work(
            rt,
            title="Alice reclaims subtree",
            instructions="Own work/bob/**",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
            owned_paths=("company:work/bob/**",),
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
            writable_paths=("company:work/**",),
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
    from sourdough.platform.egress.mcp_client import (
        DiscoveredMcpTool,
        McpDiscoveryResult,
        McpRugPullError,
    )

    rt, clock = make_mbt_runtime(tmp_path / "drain_cache_co", allow_loopback=True)
    rt.settlement_grace_seconds = 0.25
    try:
        await init_company(
            rt,
            name="Drain Cache Co",
            policy=CompanyPolicy(audit_allowed_read_connectors=("ext_mcp",)),
        )
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("company:work/**",),
        )
        sec = upsert_secret(rt, slug="ext_mcp_sec", scope="connector", plaintext="mcp-sec-v1")
        conn = create_connector(
            rt,
            slug="ext_mcp",
            kind="mcp",
            base_url="http://127.0.0.1:9999/mcp",
            allowed_tools=("*",),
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
        sample_disc = McpDiscoveryResult(
            tools=(
                DiscoveredMcpTool(name="read_item", description="Read", input_schema={}),
                DiscoveredMcpTool(name="write_item", description="Write", input_schema={}),
            ),
            tools_sha256="a" * 64,
        )
        mock_disc = AsyncMock(return_value=sample_disc)
        with patch("sourdough.company.outbound.discover_mcp_tools", new=mock_disc):
            # First call populates cache; second call within 60s hits cache
            t1 = await discover_visible_mcp_tools(rt, agent_id=alice.agent_id, mode="execute")
            t2 = await discover_visible_mcp_tools(rt, agent_id=alice.agent_id, mode="execute")
            assert len(t1) == 2
            assert len(t2) == 2
            assert mock_disc.await_count == 1

            # Audit mode reuses connector cache while strictly filtering write tools!
            t_aud = await discover_visible_mcp_tools(rt, agent_id=alice.agent_id, mode="audit")
            assert [t["name"] for t in t_aud] == ["ext__ext_mcp__read_item"]
            assert mock_disc.await_count == 1

            # TTL expiry (61s) refreshes cache
            clock.advance(61)
            await discover_visible_mcp_tools(rt, agent_id=alice.agent_id, mode="execute")
            assert mock_disc.await_count == 2

            # `update_connector` invalidates cache immediately
            update_connector(rt, conn.connector_id, enabled=True)
            await discover_visible_mcp_tools(rt, agent_id=alice.agent_id, mode="execute")
            assert mock_disc.await_count == 3

            # Connector secret rotation invalidates cache immediately
            upsert_secret(rt, slug="ext_mcp_sec", scope="connector", plaintext="mcp-sec-v2")
            await discover_visible_mcp_tools(rt, agent_id=alice.agent_id, mode="execute")
            assert mock_disc.await_count == 4

            # Rug-pull error is never cached and clears stale cache
            mock_disc.side_effect = McpRugPullError("ext_mcp", "a" * 64, "b" * 64)
            clock.advance(61)
            t_rug = await discover_visible_mcp_tools(rt, agent_id=alice.agent_id, mode="execute")
            assert t_rug == []
            mock_disc.side_effect = None
            t_recover = await discover_visible_mcp_tools(
                rt, agent_id=alice.agent_id, mode="execute"
            )
            assert len(t_recover) == 2
            assert mock_disc.await_count == 6

            # Concurrent invalidation drops stale write-back via generation guard
            stale_gen = rt.mcp_tool_cache_generation()
            rt.invalidate_mcp_tool_cache(conn.connector_id)
            rt.set_cached_mcp_tools(
                conn.connector_id,
                fingerprint="stale-fp",
                now_ts=clock.now().timestamp(),
                tools=sample_disc.tools,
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
            assert (
                await discover_visible_mcp_tools(rt, agent_id=alice.agent_id, mode="execute") == []
            )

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
                mode="execute",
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
                mode="execute",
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
async def test_work_scoped_persistent_sandbox_hibernate_resume_destroy_and_rw_audit(
    tmp_path: pathlib.Path,
) -> None:
    """Verify execute work hibernates/resumes with delta prompt, destroys on done, and RW audit."""
    from unittest.mock import patch

    from sourdough.company.scheduler import _claim_next_work_for_run, execute_claimed_run
    from sourdough.company.work import cancel_work_cascade, steer_work

    rt, _ = make_mbt_runtime(tmp_path / "work_sandbox_co", allow_loopback=True)
    try:
        await init_company(rt, name="Work Sandbox Co")
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build",
            harness="codex",
            model="gpt-6.2-sol",
            writable_paths=("company:work/**",),
        )
        bob = create_agent(
            rt,
            slug="bob",
            name="Bob",
            mandate="Review",
            harness="codex",
            model="gpt-6.2-sol",
            writable_paths=(),
        )
        w = create_work(
            rt,
            title="Stateful feature",
            instructions="Initial instructions for feature",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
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
            if turn == 2:
                # Turn 2 (resumed): scratch cache & session home survived $0 hibernate!
                assert (spec.work_dir / "scratch_cache.txt").read_text(encoding="utf-8") == (
                    "turn-1-state"
                )
                assert spec.harness_home_dir is not None
                assert (spec.harness_home_dir / "thread.jsonl").exists()
                with rt.db.write_tx() as tx:
                    tx.execute(
                        "UPDATE work SET status = 'done', completed_at = ?, updated_at = ? "
                        "WHERE work_id = ?",
                        (rt.now_iso(), rt.now_iso(), spec.work_id),
                    )
                return WorkerRunResult(
                    exit_code=0,
                    usage=TokenUsage(input_tokens=40, output_tokens=10),
                    cost_micros=20,
                    cost_basis="exact_proxy",
                    session_id="thread-abc-001",
                )
            # Turn 3 (clean-room audit): fresh ephemeral RW clone isolated from author sandbox!
            assert spec.mode == "audit"
            assert spec.writable is True
            assert spec.persistent_home is False
            assert spec.resume_session_id is None
            (spec.work_dir / ".pytest_cache_probe").write_text("ok", encoding="utf-8")
            with rt.db.write_tx() as tx:
                tx.execute(
                    "UPDATE work SET status = 'done', completed_at = ?, updated_at = ? "
                    "WHERE work_id = ?",
                    (rt.now_iso(), rt.now_iso(), spec.work_id),
                )
            return WorkerRunResult(
                exit_code=0,
                usage=TokenUsage(input_tokens=20, output_tokens=5),
                cost_micros=10,
                cost_basis="exact_proxy",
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
            # Terminal `done` immediately destroyed the persistent work sandbox!
            assert not sb_dir.exists()

            # Turn 3: independent `audit` gets a fresh RW clean-room clone destroyed on exit
            w_aud = create_work(
                rt,
                title="Clean-room audit",
                instructions="Run pytest on changeset",
                origin="founder",
                trust_level="founder",
                agent_id=bob.agent_id,
                mode="audit",
            )
            c3 = _claim_next_work_for_run(rt)
            assert c3 is not None
            assert c3[0].work_id == w_aud.work_id
            await execute_claimed_run(rt, work=c3[0], agent=c3[1], run_id=c3[2], trace_id=c3[3])
            assert not (rt.clones_dir / c3[2]).exists()
            assert not (rt.sandboxes_dir / w_aud.work_id).exists()

        # Cancel cascade and `start_recover` purge persistent sandboxes cleanly
        w_cancel = create_work(
            rt,
            title="Will cancel",
            instructions="Cancel me",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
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
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_persistent_sandbox_syncs_main_advances_and_self_heals_sessions(
    tmp_path: pathlib.Path,
) -> None:
    """PR 2 audit regressions: P0-1 sync/rebase, P1-2 crash scrub, P1-3/P2-3 session hygiene."""
    from unittest.mock import patch

    from sourdough.company.company import create_agent, init_company, start_recover, update_agent
    from sourdough.company.runtime import sweep_terminal_sandboxes
    from sourdough.company.scheduler import _claim_next_work_for_run, execute_claimed_run
    from sourdough.company.work import cancel_work_cascade, create_work, steer_work, wait_work
    from sourdough.company.workspaces import get_workspace_by_slug
    from sourdough.domain.types import TokenUsage, WorkerRunResult
    from sourdough.platform.git_cli import read_file_at_ref, resolve_ref_sha, run_git

    rt, _ = make_mbt_runtime(tmp_path / "sync_co", allow_loopback=True)
    try:
        await init_company(rt, name="SyncCo")
        alice = create_agent(
            rt,
            slug="alice",
            name="Alice",
            mandate="Build v1",
            harness="codex",
            model="gpt-6.2-sol",
            writable_paths=("company:**",),
        )
        company_ws = get_workspace_by_slug(rt, "company")
        repo_path = pathlib.Path(company_ws.root_path)
        w = create_work(
            rt,
            title="Long feature",
            instructions="Create feature.txt without clobbering concurrent commits",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
        )

        observed: list[WorkerRunSpec] = []

        async def _commit_concurrent_file(rel: str, content: str) -> str:
            tmp_clone = tmp_path / f"concurrent_{rel.replace('/', '_')}_{len(observed)}"
            await run_git(("clone", str(repo_path), str(tmp_clone)))
            await run_git(("config", "user.name", "Concurrent"), cwd=tmp_clone)
            await run_git(("config", "user.email", "c@sourdough.local"), cwd=tmp_clone)
            (tmp_clone / rel).write_text(content, encoding="utf-8")
            await run_git(("add", rel), cwd=tmp_clone)
            await run_git(("commit", "-m", f"concurrent {rel}"), cwd=tmp_clone)
            await run_git(("push", "origin", "main"), cwd=tmp_clone)
            return await resolve_ref_sha(repo_path, "refs/heads/main")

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
                # Turn 3 (after crash scrub): local feature.txt preserved in persistent sandbox,
                # auth.json scrubbed, origin set to sourdough.local; fail to verify session clear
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
                # Turn 4 (failed resume cleared session): full prompt delivered, pushes merged-v3,
                # sandbox stays shielded while active, natural exit 0 settles & destroys sandbox!
                assert spec.resume_session_id is None
                (spec.work_dir / "feature.txt").write_text("merged-v3", encoding="utf-8")
                ctx = rt.mcp_tokens.get_by_run(spec.run_id)
                assert ctx is not None
                await commit_and_submit_clone(
                    rt,
                    ctx=ctx,
                    workspace_slug="company",
                    action="complete",
                    summary="Land merged-v3 without reverting other.txt",
                )
                # P1-A: sandbox stays alive during active run even if sweep runs!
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
            # Turn 1: fails -> session_id NOT persisted
            c1 = _claim_next_work_for_run(rt)
            assert c1 is not None
            await execute_claimed_run(rt, work=c1[0], agent=c1[1], run_id=c1[2], trace_id=c1[3])
            w_after_t1 = rt.db.fetchone(
                "SELECT harness_session_id FROM work WHERE work_id = ?", (w.work_id,)
            )
            assert w_after_t1 is not None
            assert w_after_t1["harness_session_id"] is None

            # Turn 2: fresh full prompt -> waits & persists good-sid-1
            c2 = _claim_next_work_for_run(rt)
            assert c2 is not None
            await execute_claimed_run(rt, work=c2[0], agent=c2[1], run_id=c2[2], trace_id=c2[3])
            assert observed[1].resume_session_id is None

            # Simulate crash recovery scrubbing lingering auth.json + disjoint main advance!
            await start_recover(rt)
            await _commit_concurrent_file("other.txt", "concurrent")
            steer_work(rt, work_id=w.work_id, note="Proceed with turn 3")

            # Turn 3: resumes good-sid-1 with synced other.txt, then crashes -> clears session!
            c3 = _claim_next_work_for_run(rt)
            assert c3 is not None
            await execute_claimed_run(rt, work=c3[0], agent=c3[1], run_id=c3[2], trace_id=c3[3])
            assert observed[2].resume_session_id == "good-sid-1"
            w_after_t3 = rt.db.fetchone(
                "SELECT harness_session_id FROM work WHERE work_id = ?", (w.work_id,)
            )
            assert w_after_t3 is not None
            assert w_after_t3["harness_session_id"] is None

            # Turn 4: pushes merged-v3 and exits cleanly -> settles done & destroys sandbox!
            c4 = _claim_next_work_for_run(rt)
            assert c4 is not None
            await execute_claimed_run(rt, work=c4[0], agent=c4[1], run_id=c4[2], trace_id=c4[3])

        # Both concurrent other.txt AND merged-v3 feature.txt are intact on main (zero revert!)
        assert await read_file_at_ref(repo_path, "other.txt", ref="refs/heads/main") == "concurrent"
        assert (
            await read_file_at_ref(repo_path, "feature.txt", ref="refs/heads/main") == "merged-v3"
        )
        assert not (rt.sandboxes_dir / w.work_id).exists()

        # P2-3: updating agent mandate clears harness_session_id on active works
        w2 = create_work(
            rt,
            title="Mandate test",
            instructions="Check mandate",
            origin="founder",
            trust_level="founder",
            agent_id=alice.agent_id,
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

        # Codex Review regressions:
        # 1) Active run blocks redispatch while draining; 2) mid-run mandate change blocks save;
        # 3) Tier-0 checkpoint overlap refuses base advancement and cleanly re-queues for rebase!
        async def _review_runner(spec: WorkerRunSpec) -> WorkerRunResult:
            if spec.work_id == w2.work_id:
                # 1) While draining after wait_work + steer, _claim_next_work_for_run skips w2!
                wait_work(
                    rt,
                    work_id=spec.work_id,
                    run_id=spec.run_id,
                    wake_at="2026-06-15T12:00:00.000000Z",
                )
                steer_work(rt, work_id=spec.work_id, note="Early wake during drain")
                assert _claim_next_work_for_run(rt) is None
                # 2) Founder updates mandate mid-run -> session_id MUST NOT be saved on finalize!
                update_agent(rt, alice.agent_id, mandate="Build v3 (mid-run mandate change)")
                return WorkerRunResult(
                    exit_code=0,
                    usage=TokenUsage(input_tokens=10, output_tokens=2),
                    cost_micros=5,
                    cost_basis="exact_proxy",
                    session_id="stale-mandate-sid",
                )
            # 3) Tier-0 push lands cleanly alongside concurrent main commit; natural exit 0 finishes
            (spec.work_dir / "cp.txt").write_text("cp-v1", encoding="utf-8")
            await _commit_concurrent_file("unrelated_main.txt", "keep-me")
            ctx = rt.mcp_tokens.get_by_run(spec.run_id)
            assert ctx is not None
            res_cp = await commit_and_submit_clone(
                rt,
                ctx=ctx,
                workspace_slug="company",
                action="checkpoint",
                summary="Checkpoint alongside unrelated main commit",
            )
            assert res_cp["status"] == "merged"
            assert res_cp["work_status"] == "running"
            return WorkerRunResult(
                exit_code=0,
                usage=TokenUsage(input_tokens=10, output_tokens=2),
                cost_micros=5,
                cost_basis="exact_proxy",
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

            # Now drain w2 by marking it cancelled so w3 can be claimed cleanly
            await cancel_work_cascade(rt, work_id=w2.work_id, reason="done testing")
            w3 = create_work(
                rt,
                title="Checkpoint overlap test",
                instructions="Checkpoint then continue",
                origin="founder",
                trust_level="founder",
                agent_id=alice.agent_id,
            )
            c_cp = _claim_next_work_for_run(rt)
            assert c_cp is not None
            assert c_cp[0].work_id == w3.work_id
            await execute_claimed_run(
                rt, work=c_cp[0], agent=c_cp[1], run_id=c_cp[2], trace_id=c_cp[3]
            )
            assert (
                await read_file_at_ref(repo_path, "unrelated_main.txt", ref="refs/heads/main")
                == "keep-me"
            )
            assert await read_file_at_ref(repo_path, "cp.txt", ref="refs/heads/main") == "cp-v1"
    finally:
        rt.db.close()


@pytest.mark.asyncio
async def test_worker_git_smart_http_security_edge_cases(tmp_path: pathlib.Path) -> None:
    """Lock PR 3 Worker Plane Git Smart-HTTP security boundaries against hostile pack inputs."""
    import base64
    import gzip

    from sourdough.platform.git_http import (
        ZERO_SHA,
        assert_safe_intra_repo_symlink,
        decompress_git_body,
        extract_git_auth_token,
        parse_receive_pack_commands,
        pkt_line,
        stage_receive_pack_push,
        validate_pushed_tree_boundaries,
    )

    # 1) Auth header parsing: Bearer + Basic accepted; missing/malformed rejected
    assert extract_git_auth_token("Bearer tok-123") == "tok-123"
    b64 = base64.b64encode(b"x-token:tok-456").decode("ascii")
    assert extract_git_auth_token(f"Basic {b64}") == "tok-456"
    for bad_hdr in (None, "", "Digest abc", "Basic !!!not-b64!!!"):
        with pytest.raises(UnauthorizedError):
            extract_git_auth_token(bad_hdr)

    # 2) Gzip bomb decompression strictly bounded by max_bytes
    bomb = gzip.compress(b"A" * 4096)
    assert len(decompress_git_body(bomb, "gzip", max_bytes=4096)) == 4096
    with pytest.raises(ValidationError) as exc_gz:
        decompress_git_body(bomb, "gzip", max_bytes=1024)
    assert exc_gz.value.code == "git_payload_too_large"
    with pytest.raises(ValidationError) as exc_enc:
        decompress_git_body(b"hi", "br", max_bytes=1024)
    assert exc_enc.value.code == "unsupported_encoding"

    # 3) Symlink boundary: relative intra-repo OK; non-UTF8, NUL, absolute, escaping, .git rejected
    assert_safe_intra_repo_symlink("a/b/link.txt", b"../sibling.txt")
    for rel, tgt in (
        ("a/link", b"\xff\xfe"),
        ("a/link", b"ok\x00bad"),
        ("a/link", b"/etc/passwd"),
        ("a/link", b"../../outside"),
        ("a/link", b"../.git/hooks/pre-commit"),
    ):
        with pytest.raises(ForbiddenError) as exc_sym:
            assert_safe_intra_repo_symlink(rel, tgt)
        assert exc_sym.value.code == "symlink_rejected"

    # 4) Receive-pack command guards: ref delete, non-heads ref, multi-ref, stale base rejected
    sha_a = "a" * 40
    sha_b = "b" * 40
    del_body = pkt_line(f"{sha_a} {ZERO_SHA} refs/heads/main\n".encode()) + b"0000"
    cmds, _ = parse_receive_pack_commands(del_body)
    assert cmds == [(sha_a, ZERO_SHA, "refs/heads/main")]
    with pytest.raises(ForbiddenError) as exc_del:
        await stage_receive_pack_push(
            tmp_path, tmp_path / "st", default_branch="main", pinned_main_sha=sha_a, body=del_body
        )
    assert exc_del.value.code == "ref_delete_forbidden"

    tag_body = pkt_line(f"{ZERO_SHA} {sha_b} refs/tags/v1\n".encode()) + b"0000"
    with pytest.raises(ForbiddenError) as exc_tag:
        await stage_receive_pack_push(
            tmp_path, tmp_path / "st", default_branch="main", pinned_main_sha=sha_a, body=tag_body
        )
    assert exc_tag.value.code == "invalid_push_ref"

    multi_body = (
        pkt_line(f"{sha_a} {sha_b} refs/heads/main\n".encode())
        + pkt_line(f"{ZERO_SHA} {sha_b} refs/heads/dev\n".encode())
        + b"0000"
    )
    with pytest.raises(ValidationError) as exc_multi:
        await stage_receive_pack_push(
            tmp_path, tmp_path / "st", default_branch="main", pinned_main_sha=sha_a, body=multi_body
        )
    assert exc_multi.value.code == "single_ref_push_only"

    stale_body = pkt_line(f"{sha_b} {sha_a} refs/heads/main\n".encode()) + b"0000"
    with pytest.raises(ConflictError) as exc_stale:
        await stage_receive_pack_push(
            tmp_path, tmp_path / "st", default_branch="main", pinned_main_sha=sha_a, body=stale_body
        )
    assert exc_stale.value.code == "stale_branch_base"

    # 5) Tree boundary validation rejects submodule (160000) and .gitmodules entries immediately
    scrubber = SecretScrubber()
    with pytest.raises(ForbiddenError) as exc_sub:
        await validate_pushed_tree_boundaries(
            tmp_path,
            excluded_base_sha=sha_a,
            new_sha=sha_b,
            entries=(("vendor/sub", "160000", sha_b, "A"),),
            scrubber=scrubber,
        )
    assert exc_sub.value.code == "submodule_rejected"
    with pytest.raises(ForbiddenError) as exc_gm:
        await validate_pushed_tree_boundaries(
            tmp_path,
            excluded_base_sha=sha_a,
            new_sha=sha_b,
            entries=((".gitmodules", "100644", sha_b, "A"),),
            scrubber=scrubber,
        )
    assert exc_gm.value.code == "git_metadata_forbidden"


@pytest.mark.asyncio
async def test_pr3_round1_audit_external_bypass_stale_steer_auth_and_memory_case(
    tmp_path: pathlib.Path,
) -> None:
    """Lock P0-4, P1-1, P1-2, P1-4, P1-5, P2-5 security fixes in worker_app & verification_gate."""
    from sourdough.api.worker_app import create_worker_app
    from sourdough.company.company import pause_company
    from sourdough.company.mcp_tools import handle_mcp_jsonrpc
    from sourdough.company.verification_gate import settle_natural_exit_tx
    from sourdough.domain.ids import new_id

    rt, _ = make_mbt_runtime(tmp_path)
    try:
        co = await init_company(
            rt,
            name="PR3 Audit Co",
            policy=CompanyPolicy(
                max_company_memory_bytes=80,
                max_submit_attempts_per_run=2,
                audit_external_actions=True,
                audit_allowed_read_connectors=("ext_crm",),
            ),
        )
        ops = create_agent(
            rt,
            slug="ops",
            name="Ops",
            mandate="Operate",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("company:**",),
        )
        create_agent(
            rt,
            slug="aud",
            name="Auditor",
            mandate="Audit",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("company:**",),
            allowed_connectors=("ext_crm",),
        )
        create_connector(
            rt,
            slug="ext_crm",
            kind="http",
            base_url="https://api.crm.example",
            allowed_methods=("POST",),
            allowed_paths=("/v1/notes",),
        )
        conn_row = rt.db.fetchone("SELECT connector_id FROM connectors WHERE slug = 'ext_crm'")
        assert conn_row is not None
        conn_id = str(conn_row["connector_id"])

        # 1) P0-4: Tier-0 push THEN unaudited external write THEN natural exit MUST trigger audit!
        w_ext = create_work(
            rt,
            title="External write after Tier-0 push",
            instructions="Push memory then external write",
            origin="founder",
            trust_level="founder",
            agent_id=ops.agent_id,
        )
        ctx_ext = await bind_running_run_ctx(
            rt, work_id=w_ext.work_id, agent_id=ops.agent_id, agent_slug="ops"
        )
        (ctx_ext.work_clone_dir / "memory" / "agents" / "ops").mkdir(parents=True, exist_ok=True)
        (ctx_ext.work_clone_dir / "memory" / "agents" / "ops" / "note.md").write_text(
            "ok\n", encoding="utf-8"
        )
        sub_t0 = await commit_and_submit_clone(rt, ctx=ctx_ext, action="complete")
        assert sub_t0["status"] == "merged"
        with rt.db.write_tx() as tx:
            tx.execute(
                """
                INSERT INTO external_actions(
                    external_action_id, idempotency_key, work_id, run_id, agent_id, connector_id,
                    action_risk, method, path, request_sha256, request_json, status,
                    created_at, updated_at
                ) VALUES (?, 'idem-after-t0', ?, ?, ?, ?, 'external_write', 'POST', '/v1/notes',
                          ?, '{}', 'succeeded', ?, ?)
                """,
                (
                    new_id("external_action"),
                    w_ext.work_id,
                    ctx_ext.run_id,
                    ops.agent_id,
                    conn_id,
                    "a" * 64,
                    rt.now_iso(),
                    rt.now_iso(),
                ),
            )
            tx.execute("UPDATE runs SET status = 'completed' WHERE run_id = ?", (ctx_ext.run_id,))
            status_ext = settle_natural_exit_tx(
                rt,
                tx,
                company=co,
                work=w_ext,
                agent=ops,
                run_id=ctx_ext.run_id,
                trace_id="a" * 32,
                summary="done after tier0 + ext",
                now=rt.now_iso(),
                observed_update_seq=ctx_ext.observed_update_seq,
            )
        assert status_ext == "waiting"
        aud_spawn = rt.db.fetchone(
            "SELECT work_id, mode FROM work WHERE parent_work_id = ? AND mode = 'audit'",
            (w_ext.work_id,),
        )
        assert aud_spawn is not None

        # 2) P1-1: Mid-run founder steer blocks git push until sourdough_company_state refresh,
        #    and causes natural exit 0 to requeue `queued` (NOT `done`)!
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
        (ctx_st.work_clone_dir / "docs").mkdir(parents=True, exist_ok=True)
        (ctx_st.work_clone_dir / "docs" / "plan.md").write_text("v1\n", encoding="utf-8")
        with pytest.raises(ConflictError) as exc_stale:
            await commit_and_submit_clone(rt, ctx=ctx_st, action="complete")
        assert exc_stale.value.code == "stale_context"

        # Calling sourdough_company_state syncs ctx.observed_update_seq -> push now succeeds!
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
        sub_after_sync = await commit_and_submit_clone(rt, ctx=live_ctx, action="complete")
        assert sub_after_sync["status"] == "merged"

        # A second steer right before natural exit requeues work instead of closing done!
        steer_work(rt, work_id=w_steer.work_id, note="One more tweak before finishing")
        with rt.db.write_tx() as tx:
            tx.execute("UPDATE runs SET status = 'completed' WHERE run_id = ?", (live_ctx.run_id,))
            status_requeue = settle_natural_exit_tx(
                rt,
                tx,
                company=co,
                work=w_steer,
                agent=ops,
                run_id=live_ctx.run_id,
                trace_id="b" * 32,
                summary="finished before steer",
                now=rt.now_iso(),
                observed_update_seq=live_ctx.observed_update_seq,
            )
        assert status_requeue == "queued"

        # 3) P1-5 & Round-2 P1-1: Case-insensitive AND non-ASCII `memory/company/café.md` capped!
        w_mem = create_work(
            rt,
            title="Case memory & symlink",
            instructions="Check policy",
            origin="founder",
            trust_level="founder",
            agent_id=ops.agent_id,
        )
        ctx_mem = await bind_running_run_ctx(
            rt, work_id=w_mem.work_id, agent_id=ops.agent_id, agent_slug="ops"
        )
        (ctx_mem.work_clone_dir / "Memory" / "Company").mkdir(parents=True, exist_ok=True)
        (ctx_mem.work_clone_dir / "Memory" / "Company" / "bloat.md").write_text(
            "X" * 200, encoding="utf-8"
        )
        with pytest.raises(ValidationError) as exc_case:
            await commit_and_submit_clone(rt, ctx=ctx_mem, action="complete")
        assert exc_case.value.code == "company_memory_cap_exceeded"

        w_utf = create_work(
            rt,
            title="Non-ASCII company memory cap",
            instructions="Check core.quotePath bypass",
            origin="founder",
            trust_level="founder",
            agent_id=ops.agent_id,
        )
        ctx_utf = await bind_running_run_ctx(
            rt, work_id=w_utf.work_id, agent_id=ops.agent_id, agent_slug="ops"
        )
        (ctx_utf.work_clone_dir / "memory" / "company").mkdir(parents=True, exist_ok=True)
        (ctx_utf.work_clone_dir / "memory" / "company" / "café.md").write_text(
            "Y" * 200, encoding="utf-8"
        )
        with pytest.raises(ValidationError) as exc_utf_cap:
            await commit_and_submit_clone(rt, ctx=ctx_utf, action="complete")
        assert exc_utf_cap.value.code == "company_memory_cap_exceeded"

        # 3b) Round-2 P0-2: Checkpoint audit finding MUST NOT bypass external-action audit on run 2!
        w_cp_ext = create_work(
            rt,
            title="Checkpoint finding cannot bypass external audit",
            instructions="External write then checkpoint finding then natural exit",
            origin="founder",
            trust_level="founder",
            agent_id=ops.agent_id,
        )
        ctx_cp_r1 = await bind_running_run_ctx(
            rt, work_id=w_cp_ext.work_id, agent_id=ops.agent_id, agent_slug="ops"
        )
        aud_row = rt.db.fetchone("SELECT agent_id FROM agents WHERE slug = 'aud'")
        assert aud_row is not None
        with rt.db.write_tx() as tx:
            tx.execute(
                """
                INSERT INTO external_actions(
                    external_action_id, idempotency_key, work_id, run_id, agent_id, connector_id,
                    action_risk, method, path, request_sha256, request_json, status,
                    created_at, updated_at
                ) VALUES (?, 'idem-cp-bypass', ?, ?, ?, ?, 'external_write', 'POST', '/v1/notes',
                          ?, '{}', 'succeeded', ?, ?)
                """,
                (
                    new_id("external_action"),
                    w_cp_ext.work_id,
                    ctx_cp_r1.run_id,
                    ops.agent_id,
                    conn_id,
                    "b" * 64,
                    rt.now_iso(),
                    rt.now_iso(),
                ),
            )
            tx.execute(
                """
                INSERT INTO findings(
                    finding_id, work_id, run_id, agent_id, severity, title, summary,
                    evidence_json, outcome, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'info', 'Checkpoint code ok', 'ok', '{}',
                          'approved', 'open', ?, ?)
                """,
                (
                    new_id("finding"),
                    w_cp_ext.work_id,
                    ctx_cp_r1.run_id,
                    str(aud_row["agent_id"]),
                    rt.now_iso(),
                    rt.now_iso(),
                ),
            )
            tx.execute("UPDATE runs SET status = 'completed' WHERE run_id = ?", (ctx_cp_r1.run_id,))
            tx.execute("UPDATE work SET status = 'queued' WHERE work_id = ?", (w_cp_ext.work_id,))
        ctx_cp_r2 = await bind_running_run_ctx(
            rt, work_id=w_cp_ext.work_id, agent_id=ops.agent_id, agent_slug="ops"
        )
        with rt.db.write_tx() as tx:
            tx.execute("UPDATE runs SET status = 'completed' WHERE run_id = ?", (ctx_cp_r2.run_id,))
            st_cp_ext = settle_natural_exit_tx(
                rt,
                tx,
                company=co,
                work=w_cp_ext,
                agent=ops,
                run_id=ctx_cp_r2.run_id,
                trace_id="c" * 32,
                summary="try bypassing ext audit on run 2",
                now=rt.now_iso(),
                observed_update_seq=ctx_cp_r2.observed_update_seq,
            )
        assert st_cp_ext == "waiting"

        # 3c) Round-3 P1-1 & P1-2:
        # - `.sourdough` exact path is protected across all workspaces & `.sourdough` symlink denied
        from sourdough.platform.git_cli import commit_direct_files_cas, resolve_ref_sha, run_git
        from sourdough.platform.git_http import validate_pushed_tree_boundaries

        assert is_protected_path("app", ".sourdough", co.policy) is True
        assert is_protected_path("company", ".sourdough", co.policy) is True
        app_repo = tmp_path / "app_sourdough_sym"
        init_attached_git_repo(app_repo)
        ws_app = await attach_git_workspace(rt, slug="app", root_path=str(app_repo))
        ops_app = create_agent(
            rt,
            slug="ops_app",
            name="OpsApp",
            mandate="Code",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("app:**",),
        )
        w_sd = create_work(
            rt,
            title="Attempt .sourdough symlink",
            instructions="Try shadowing .sourdough",
            origin="founder",
            trust_level="founder",
            agent_id=ops_app.agent_id,
            workspace_id=ws_app.workspace_id,
        )
        ctx_sd = await bind_running_run_ctx(
            rt,
            work_id=w_sd.work_id,
            agent_id=ops_app.agent_id,
            agent_slug="ops_app",
            workspace_slug="app",
        )
        (ctx_sd.work_clone_dir / "src").mkdir(exist_ok=True)
        (ctx_sd.work_clone_dir / "src" / ".keep").write_text("ok\n", encoding="utf-8")
        (ctx_sd.work_clone_dir / ".sourdough").symlink_to("src")
        with pytest.raises(ForbiddenError) as exc_sd_sym:
            await validate_pushed_tree_boundaries(
                ctx_sd.work_clone_dir / ".git",
                excluded_base_sha=ctx_sd.base_sha,
                new_sha=(
                    await run_git(("-C", str(ctx_sd.work_clone_dir), "add", "-A"))
                    and await run_git(
                        ("-C", str(ctx_sd.work_clone_dir), "commit", "-m", "shadow .sourdough")
                    )
                    and (await run_git(("-C", str(ctx_sd.work_clone_dir), "rev-parse", "HEAD")))[
                        1
                    ].strip()
                ),
                entries=((".sourdough", "120000", ctx_sd.base_sha, "A"),),
                scrubber=rt.scrubber,
                forbid_symlink_prefixes=(".sourdough/",),
            )
        assert exc_sd_sym.value.code == "symlink_rejected"

        # - P1-1: Concurrent main memory-cap overflow during Tier-1 audit approval cleanly rejects
        #   changeset & requeues parent work (zero permanent 'merging' / 'waiting' deadlock!)
        from sourdough.company.company import update_company_policy

        update_company_policy(
            rt,
            {
                "audit_required_paths": ["company:memory/company/**"],
                "audit_external_actions": False,
            },
        )
        w_ov = create_work(
            rt,
            title="Audit memory overflow test",
            instructions="Add 50B memory note",
            origin="founder",
            trust_level="founder",
            agent_id=ops.agent_id,
        )
        ctx_ov = await bind_running_run_ctx(
            rt, work_id=w_ov.work_id, agent_id=ops.agent_id, agent_slug="ops"
        )
        (ctx_ov.work_clone_dir / "memory" / "company").mkdir(parents=True, exist_ok=True)
        (ctx_ov.work_clone_dir / "memory" / "company" / "m1.md").write_text(
            "A" * 50, encoding="utf-8"
        )
        sub_ov = await commit_and_submit_clone(rt, ctx=ctx_ov, action="complete")
        assert sub_ov["status"] == "pending_audit"
        chg_ov_id = str(sub_ov["changeset_id"])
        # Concurrently land another 50B company memory file onto main (50+50 = 100 > 80 cap!)
        co_ws = get_workspace_by_slug(rt, "company")
        co_head = await resolve_ref_sha(pathlib.Path(co_ws.root_path), "refs/heads/main")
        await commit_direct_files_cas(
            pathlib.Path(co_ws.root_path),
            rt.staging_dir,
            branch="main",
            expected_branch_sha=co_head,
            files={"memory/company/m2.md": "B" * 50},
            commit_message="Concurrent memory commit",
        )
        aud_ov_row = rt.db.fetchone(
            "SELECT work_id FROM work WHERE target_changeset_id = ?", (chg_ov_id,)
        )
        assert aud_ov_row is not None
        ctx_aud_ov = await bind_running_run_ctx(
            rt,
            work_id=str(aud_ov_row["work_id"]),
            agent_id=str(aud_row["agent_id"]),
            agent_slug="aud",
            mode="audit",
        )
        with pytest.raises(ValidationError) as exc_ov:
            await record_audit_verdict(
                rt,
                ctx=ctx_aud_ov,
                audited_changeset_id=chg_ov_id,
                outcome="approved",
                title="Approve m1",
                summary="Looks ok",
                evidence={"observations": ["m1 is 50B"]},
            )
        assert exc_ov.value.code == "company_memory_cap_exceeded"
        chg_ov_post = rt.db.fetchone(
            "SELECT status FROM changesets WHERE changeset_id = ?", (chg_ov_id,)
        )
        w_ov_post = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w_ov.work_id,))
        assert chg_ov_post is not None
        assert str(chg_ov_post["status"]) == "rejected"
        assert w_ov_post is not None
        assert str(w_ov_post["status"]) == "queued"

        # - Codex PR #478 P1/P2 regressions:
        #   1) Tier-0 Phase B->C crash recovery converges changeset='merged' WITHOUT closing work!
        from sourdough.company.verification_gate import converge_merging_changesets

        w_t0c = create_work(
            rt,
            title="Tier-0 crash recovery preserves continuation",
            instructions="Push Tier-0 then simulate Phase B->C crash",
            origin="founder",
            trust_level="founder",
            agent_id=ops.agent_id,
        )
        ctx_t0c = await bind_running_run_ctx(
            rt, work_id=w_t0c.work_id, agent_id=ops.agent_id, agent_slug="ops"
        )
        (ctx_t0c.work_clone_dir / "docs").mkdir(exist_ok=True)
        (ctx_t0c.work_clone_dir / "docs" / "t0_crash.md").write_text("ok\n", encoding="utf-8")
        sub_t0c = await commit_and_submit_clone(rt, ctx=ctx_t0c, action="complete")
        assert sub_t0c["status"] == "merged"
        chg_t0c_id = str(sub_t0c["changeset_id"])
        msha_t0c = str(sub_t0c["merge_sha"])
        # Extract Sourdough-Merge-Id trailer from Git and rewind SQLite row to status='merging'
        _, commit_msg_out, _ = await run_git(
            ("-C", co_ws.root_path, "show", "-s", "--format=%B", msha_t0c)
        )
        mrg_id_line = next(
            ln for ln in commit_msg_out.splitlines() if ln.startswith("Sourdough-Merge-Id: ")
        )
        mrg_id_val = mrg_id_line.split(": ", 1)[1].strip()
        with rt.db.write_tx() as tx:
            tx.execute(
                "UPDATE changesets SET status = 'merging', merge_sha = NULL, "
                "pending_merge_id = ? WHERE changeset_id = ?",
                (mrg_id_val, chg_t0c_id),
            )
        assert await converge_merging_changesets(rt) == 1
        chg_t0c_row = rt.db.fetchone(
            "SELECT status, merge_sha FROM changesets WHERE changeset_id = ?", (chg_t0c_id,)
        )
        w_t0c_row = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w_t0c.work_id,))
        assert chg_t0c_row is not None
        assert str(chg_t0c_row["status"]) == "merged"
        assert str(chg_t0c_row["merge_sha"]) == msha_t0c
        assert w_t0c_row is not None
        assert str(w_t0c_row["status"]) == "running"

        #   2) Pre-upgrade receipt with legacy `expected_update_seq` still rejects stale steer!
        w_leg = create_work(
            rt,
            title="Legacy receipt freshness",
            instructions="Check expected_update_seq fallback",
            origin="founder",
            trust_level="founder",
            agent_id=ops.agent_id,
        )
        ctx_leg = await bind_running_run_ctx(
            rt, work_id=w_leg.work_id, agent_id=ops.agent_id, agent_slug="ops"
        )
        leg_chg_id = new_id("changeset")
        with rt.db.write_tx() as tx:
            tx.execute(
                """
                INSERT INTO changesets (
                    changeset_id, work_id, run_id, workspace_id, agent_id, base_sha,
                    checked_sha, status, check_receipt_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending_audit', ?, ?, ?)
                """,
                (
                    leg_chg_id,
                    w_leg.work_id,
                    ctx_leg.run_id,
                    co_ws.workspace_id,
                    ops.agent_id,
                    co_head,
                    co_head,
                    json.dumps({"expected_update_seq": 0, "changed_paths": ["docs/x.md"]}),
                    rt.now_iso(),
                    rt.now_iso(),
                ),
            )
        steer_work(rt, work_id=w_leg.work_id, note="Steered after pre-upgrade receipt")
        with pytest.raises(ConflictError) as exc_leg:
            await land_changeset_three_step(rt, changeset_id=leg_chg_id)
        assert exc_leg.value.code == "stale_context"

        #   3) Pre-upgrade persistent sandbox (no `origin`, detached HEAD) migrates via O_NOFOLLOW
        #      preserving local uncommitted edits so `git push origin main` works cleanly!
        from sourdough.company.scheduler import _ensure_reused_clone_git_remote
        from sourdough.platform.git_cli import clone_standalone
        from sourdough.platform.git_push_guard import run_git_rpc

        pre_clone = tmp_path / "pre_upgrade_clone"
        await clone_standalone(
            pathlib.Path(co_ws.root_path),
            pre_clone,
            commit_sha=co_head,
            remote_url=None,
            checkout_branch=False,
        )
        (pre_clone / "local_draft.txt").write_text("keep-me\n", encoding="utf-8")
        assert _ensure_reused_clone_git_remote(
            pre_clone,
            remote_url="http://sourdough.local/git/company.git",
            default_branch="main",
            base_sha=co_head,
        )
        assert (pre_clone / "local_draft.txt").read_text(encoding="utf-8") == "keep-me\n"
        _, rem_out, _ = await run_git(("-C", str(pre_clone), "remote", "get-url", "origin"))
        assert rem_out.strip() == "http://sourdough.local/git/company.git"
        _, br_out, _ = await run_git(("-C", str(pre_clone), "symbolic-ref", "--short", "HEAD"))
        assert br_out.strip() == "main"

        #   3b) Hostile FIFO at `.git/config` is rejected immediately without blocking!
        import os

        fifo_clone = tmp_path / "fifo_clone"
        (fifo_clone / ".git").mkdir(parents=True)
        os.mkfifo(fifo_clone / ".git" / "config")
        assert (
            _ensure_reused_clone_git_remote(
                fifo_clone,
                remote_url="http://sourdough.local/git/company.git",
                default_branch="main",
                base_sha=co_head,
            )
            is False
        )

        #   4) Bounded `run_git_rpc` stdout cap drains & kills buffered multi-MiB output cleanly;
        #      Worker Plane Git read rate & concurrency limits return 429 cleanly!
        big_file = tmp_path / "big_blob.bin"
        big_file.write_bytes(b"Z" * (1_500_000))
        _, big_blob_sha, _ = await run_git(
            ("-C", str(pre_clone), "hash-object", "-w", str(big_file))
        )
        with pytest.raises(ValidationError) as exc_big_out:
            await run_git_rpc(
                ("-C", str(pre_clone), "cat-file", "-p", big_blob_sha.strip()),
                max_stdout_bytes=16,
            )
        assert exc_big_out.value.code == "git_response_too_large"

        limited_app = create_worker_app(rt, max_git_reads_per_run=2, max_git_per_run=1)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=limited_app), base_url="http://127.0.0.1"
        ) as lim_client:
            lim_hdr = {"Authorization": f"Bearer {ctx_leg.token}"}
            for _ in range(2):
                r_ok = await lim_client.get(
                    "/git/company.git/info/refs?service=git-upload-pack", headers=lim_hdr
                )
                assert r_ok.status_code == 200
            r_429 = await lim_client.get(
                "/git/company.git/info/refs?service=git-upload-pack", headers=lim_hdr
            )
            assert r_429.status_code == 429
            assert "git_read_limit_exceeded" in r_429.text

        # 4) P1-2 & P1-4: Auth/pause checked BEFORE body read; submit_attempts capped pre-unpack!
        worker_app = create_worker_app(rt)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=worker_app), base_url="http://127.0.0.1"
        ) as wclient:
            r_unauth = await wclient.post(
                "/git/company.git/git-receive-pack",
                headers={"Content-Length": str(10**12)},
                content=b"bad",
            )
            assert r_unauth.status_code == 401

            # Burn max_submit_attempts_per_run=2 with malformed `0004` flood payloads (charged
            # BEFORE parsing so malformed receive-pack bodies cannot bypass submit_attempts!)
            from sourdough.platform.git_http import parse_receive_pack_commands

            with pytest.raises(ValidationError) as exc_flood:
                parse_receive_pack_commands(b"0004" * 1000)
            assert exc_flood.value.code == "invalid_git_command"
            w_cap = create_work(
                rt,
                title="Submit cap test",
                instructions="Spam bad packs",
                origin="founder",
                trust_level="founder",
                agent_id=ops.agent_id,
            )
            ctx_cap = await bind_running_run_ctx(
                rt, work_id=w_cap.work_id, agent_id=ops.agent_id, agent_slug="ops"
            )
            hdr = {"Authorization": f"Bearer {ctx_cap.token}"}
            r_bad1 = await wclient.post(
                "/git/company.git/git-receive-pack", headers=hdr, content=b"0004" * 100
            )
            assert r_bad1.status_code == 200
            assert "invalid_git_command" in r_bad1.text
            # Bad gzip body ALSO charges submit_attempts BEFORE decompression!
            r_bad2 = await wclient.post(
                "/git/company.git/git-receive-pack",
                headers={**hdr, "Content-Encoding": "gzip"},
                content=b"not-valid-gzip",
            )
            assert r_bad2.status_code == 422
            assert "invalid_gzip" in r_bad2.text
            # 3rd request is rejected 403 BEFORE body buffering or gzip decoding!
            r_third = await wclient.post(
                "/git/company.git/git-receive-pack",
                headers={**hdr, "Content-Encoding": "gzip", "Content-Length": str(10**12)},
                content=b"0004" * 100,
            )
            assert r_third.status_code == 403
            assert "submit_attempts_exceeded" in r_third.text

            # Pause company revokes all active tokens at 0ms -> 401 BEFORE body read (not 413)!
            await pause_company(rt, reason="Stop now")
            r_paused = await wclient.post(
                "/git/company.git/git-receive-pack",
                headers={**hdr, "Content-Length": str(10**12)},
                content=b"bad",
            )
            assert r_paused.status_code == 401
            # Even if a token were present while paused, assert_company_active runs pre-body -> 409!
            rt.mcp_tokens.register(ctx_cap)
            r_paused_active_tok = await wclient.post(
                "/git/company.git/git-receive-pack",
                headers={**hdr, "Content-Length": str(10**12)},
                content=b"bad",
            )
            assert r_paused_active_tok.status_code == 409
    finally:
        rt.db.close()
