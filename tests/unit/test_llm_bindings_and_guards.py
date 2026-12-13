"""Unit tests for explicit host LLM bindings, runtime CLI guards, and 0ms pause cancellation."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError as PydanticValidationError

from sourdough import cli as sourdough_cli
from sourdough.adapters.llm_gateway import ProviderNativeLlmGateway
from sourdough.company.agents import create_agent
from sourdough.company.findings import list_findings
from sourdough.company.tasks import create_task, prepare_task_creation_git_context
from sourdough.composition import SourdoughNode
from sourdough.foundation.clock import FixedClock
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import (
    CliToolEscapeError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.foundation.ports import (
    LlmMessage,
    LlmRequest,
    LlmResponse,
    LlmToolCall,
    StreamDeltaCallback,
)
from sourdough.foundation.types import CancellationToken
from sourdough.platform.llm_bindings import (
    HostLlmBindingStore,
    validate_binding_method,
    validate_provider_name,
)
from sourdough.runtime.runner import SessionRunner
from sourdough.runtime.runner_helpers import make_budget_fitter
from sourdough.runtime.sessions import get_session
from sourdough.security.crypto import generate_ed25519_keypair
from sourdough.server import build_runtime_config_from_argv
from tests.fakes.llm import ScriptedLlmGateway
from tests.fakes.sandbox import InProcessSandboxProvider

if TYPE_CHECKING:
    from pathlib import Path

    from sourdough.api.context import MountedCompany


class _RecordingLlmGateway(ScriptedLlmGateway):
    """Captures resolved LlmRequests and optionally injects errors or waits for cancel."""

    def __init__(
        self,
        *,
        estimate_error: Exception | None = None,
        complete_error: Exception | None = None,
        wait_for_cancel: bool = False,
    ) -> None:
        super().__init__(
            [
                LlmResponse(
                    text="",
                    tool_calls=(
                        LlmToolCall(
                            tool_call_id="tc_done",
                            name="task_complete",
                            arguments={"summary": "done"},
                        ),
                    ),
                    input_tokens=100,
                    output_tokens=20,
                    cost_micros=50,
                )
            ]
        )
        self.recorded_requests: list[LlmRequest] = []
        self._estimate_error = estimate_error
        self._complete_error = complete_error
        self._wait_for_cancel = wait_for_cancel
        self.started_event = asyncio.Event()
        self.saw_cancel = False

    def estimate_max_cost_micros(self, request: LlmRequest) -> int:
        self.recorded_requests.append(request)
        if self._estimate_error is not None:
            raise self._estimate_error
        return max(100, request.max_output_tokens)

    async def complete(
        self,
        request: LlmRequest,
        *,
        cancel_token: CancellationToken | None = None,
        on_delta: StreamDeltaCallback | None = None,
    ) -> LlmResponse:
        if self._wait_for_cancel:
            self.started_event.set()
            assert cancel_token is not None
            await cancel_token.wait()
            self.saw_cancel = True
            return LlmResponse(
                text="",
                tool_calls=(),
                input_tokens=10,
                output_tokens=0,
                cost_micros=10,
                aborted=True,
            )
        if self._complete_error is not None:
            raise self._complete_error
        return await super().complete(request, cancel_token=cancel_token, on_delta=on_delta)


def _boot_node_with_task(
    tmp_path: Path,
    *,
    allow_local_cli_llm: bool,
    llm_gateway: _RecordingLlmGateway,
    model_preference: str = "gpt-6-luna",
    data_dir: Path | None = None,
) -> tuple[SourdoughNode, MountedCompany, str]:
    target_dir = data_dir or (tmp_path / "data")
    cfg = RuntimeConfig(
        data_dir=str(target_dir),
        host="127.0.0.1",
        allow_local_cli_llm=allow_local_cli_llm,
    )
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
    node = SourdoughNode(
        cfg,
        clock=clock,
        sandbox_provider=InProcessSandboxProvider(tmp_path / "sbx"),
        llm_gateway=llm_gateway,
    )
    owner_kp = generate_ed25519_keypair()
    mounted, _comp, mid, dev, _rp, _rpub = node.create_company(
        slug="cli-test-co",
        name="CLI Test Co",
        owner_display_name="Founder",
        owner_device_name="CLI",
        owner_device_kind="cli",
        owner_public_key_ed25519=owner_kp.public_key_b64u,
        step_up_credential_kind="none",
        step_up_credential_id=None,
        step_up_public_key_cose=None,
        policy=None,
        trace_id="tr_boot",
    )
    with mounted.db.write_tx() as tx:
        agent, _tr_id = create_agent(
            tx,
            slug="lead",
            name="Lead",
            role_summary="Generalist lead",
            model_preference=model_preference,
            clock=clock,
            actor_id=mid,
            device_id=dev.device_id,
            trace_id="tr_agt",
        )
    git_ctx = prepare_task_creation_git_context(
        mounted.git, company_id=mounted.company_id, review_branch=None
    )
    with mounted.db.write_tx() as tx:
        _task, ses = create_task(
            tx,
            title="Check routing",
            description="Verify LLM target resolution.",
            owner_agent_id=agent.agent_id,
            priority_lane=1,
            git_context=git_ctx,
            clock=clock,
            config=cfg,
            actor_type="member",
            actor_id=mid,
            trace_id="tr_tsk",
        )
    return node, mounted, ses.session_id


def test_host_llm_binding_store_lifecycle_and_symlink_rejection(tmp_path: Path) -> None:
    store = HostLlmBindingStore(tmp_path)
    assert store.list_bindings() == {}
    assert store.has_cli_bindings() is False
    assert store.get("openai") is None

    bound = store.bind("openai", method="cli")
    assert bound.provider == "openai"
    assert bound.method == "cli"
    assert bound.binary == "codex"
    assert store.has_cli_bindings() is True
    assert store.get("openai") == bound
    if os.name == "posix":
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o600

    custom = store.bind("anthropic", method="cli", binary="/opt/homebrew/bin/claude")
    assert custom.binary == "/opt/homebrew/bin/claude"
    api_b = store.bind("google", method="api")
    assert api_b.binary is None

    with pytest.raises(ValidationError):
        store.bind("openai", method="cli", binary="../bad")
    with pytest.raises(ValidationError):
        store.bind("openai", method="cli", binary="codex;id")
    for bad_bin in ("", "   ", "--version", "-c", "./codex", "sub/codex", ".", "/", "/usr/bin/"):
        with pytest.raises(ValidationError):
            store.bind("openai", method="cli", binary=bad_bin)
    with pytest.raises(ValidationError):
        validate_provider_name("unknown")
    with pytest.raises(ValidationError):
        validate_binding_method("oauth")

    assert store.unbind("openai") is True
    assert store.unbind("openai") is False
    assert store.get("openai") is None
    assert store.has_cli_bindings() is True
    assert store.unbind("anthropic") is True
    assert store.has_cli_bindings() is False

    # Dangling and valid symlinks on llm.json AND .llm.json.lock must fail closed.
    sym_dir = tmp_path / "sym"
    sym_dir.mkdir()
    (sym_dir / "llm.json").symlink_to(tmp_path / "nonexistent.json")
    sym_store = HostLlmBindingStore(sym_dir)
    with pytest.raises(ValidationError, match="symlink"):
        sym_store.list_bindings()
    with pytest.raises(ValidationError, match="symlink"):
        sym_store.bind("openai", method="cli")

    lock_sym_dir = tmp_path / "lock_sym"
    lock_sym_dir.mkdir()
    (lock_sym_dir / ".llm.json.lock").symlink_to(tmp_path / "lock_target")
    lock_sym_store = HostLlmBindingStore(lock_sym_dir)
    with pytest.raises(ValidationError, match="symlink"):
        lock_sym_store.bind("openai", method="cli")

    # Fail-closed on corrupt/mistyped schema (never silently treat as unbound!).
    for idx, bad_payload in enumerate(
        (
            "{}",
            '{"schema_version": 2, "providers": {}}',
            '{"schema_version": 1, "provider": {"openai": {"method": "cli"}}}',
            '{"schema_version": 1, "providers": {"openai": {"method": "api", "binary": "codex"}}}',
            '{"schema_version": 1, "providers": {}, "extra": true}',
        )
    ):
        corrupt_dir = tmp_path / f"corrupt_{idx}"
        corrupt_dir.mkdir()
        (corrupt_dir / "llm.json").write_text(bad_payload, encoding="utf-8")
        with pytest.raises(ValidationError):
            HostLlmBindingStore(corrupt_dir).list_bindings()


def test_runtime_config_allow_local_cli_llm_fails_closed(tmp_path: Path) -> None:
    ok_cfg = RuntimeConfig(
        env="development",
        data_dir=str(tmp_path),
        host="127.0.0.1",
        allow_local_cli_llm=True,
    )
    assert ok_cfg.allow_local_cli_llm is True

    parsed, _static_dir = build_runtime_config_from_argv(
        ["--data-dir", str(tmp_path), "--host", "127.0.0.1", "--allow-local-cli-llm"]
    )
    assert parsed.allow_local_cli_llm is True

    with pytest.raises(PydanticValidationError, match="allow_local_cli_llm"):
        RuntimeConfig(
            env="production",
            data_dir=str(tmp_path),
            host="127.0.0.1",
            sandbox_runtime_kind="microvm",
            default_sandbox_image="ghcr.io/example/sbx@sha256:" + "a" * 64,
            allow_local_dev_stepup=False,
            allow_local_cli_llm=True,
        )

    with pytest.raises(PydanticValidationError, match="allow_local_cli_llm"):
        RuntimeConfig(
            env="development",
            data_dir=str(tmp_path),
            host="0.0.0.0",
            tls_certfile=str(tmp_path / "cert.pem"),
            tls_keyfile=str(tmp_path / "key.pem"),
            allow_local_dev_stepup=False,
            allow_local_cli_llm=True,
        )


def test_make_budget_fitter_never_shrinks_cli_output_tokens() -> None:
    gw = _RecordingLlmGateway()
    cli_req = LlmRequest(
        model="gpt-6-luna",
        messages=(LlmMessage(role="user", content="hi"),),
        tools=(),
        max_output_tokens=4096,
        adapter_kind="codex-cli",
        cli_binary="codex",
    )
    call_max, min_viable, _box, fit_fn = make_budget_fitter(gw, cli_req)
    assert min_viable == call_max
    assert fit_fn(call_max) == call_max

    http_req = LlmRequest(
        model="gpt-6-luna",
        messages=(LlmMessage(role="user", content="hi"),),
        tools=(),
        max_output_tokens=4096,
        adapter_kind="openai-native",
    )
    h_max, h_min, _hbox, _hfit = make_budget_fitter(gw, http_req)
    assert h_min < h_max


@pytest.mark.asyncio
async def test_explicit_only_target_precedence_and_secret_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "host-openai-token-placeholder")

    # 1. Unbound provider uses native HTTP with host env key (NEVER CLI even if flag is on).
    gw_unbound = _RecordingLlmGateway()
    node1, m1, _s1 = _boot_node_with_task(
        tmp_path / "case1", allow_local_cli_llm=True, llm_gateway=gw_unbound
    )
    try:
        await m1.supervisor.tick(worker_id="w1", run_claimed=True, wait_for_sessions=True)
        assert gw_unbound.recorded_requests[0].adapter_kind == "openai-native"
        assert gw_unbound.recorded_requests[0].api_key == "host-openai-token-placeholder"
    finally:
        await node1.graceful_shutdown()

    # 2. Explicit CLI binding + allow_local_cli_llm=True routes to codex-cli and ignores host env.
    d2 = tmp_path / "case2" / "data"
    HostLlmBindingStore(d2).bind("openai", method="cli", binary="/usr/local/bin/codex")
    gw_cli = _RecordingLlmGateway()
    node2, m2, _s2 = _boot_node_with_task(
        tmp_path / "case2", allow_local_cli_llm=True, llm_gateway=gw_cli, data_dir=d2
    )
    try:
        await m2.supervisor.tick(worker_id="w2", run_claimed=True, wait_for_sessions=True)
        req2 = gw_cli.recorded_requests[0]
        assert req2.adapter_kind == "codex-cli"
        assert req2.api_key is None
        assert req2.cli_binary == "/usr/local/bin/codex"
    finally:
        await node2.graceful_shutdown()

    # 3. Explicit CLI binding + allow_local_cli_llm=False fails closed (never falls back to env!).
    d3 = tmp_path / "case3" / "data"
    HostLlmBindingStore(d3).bind("openai", method="cli")
    gw_disabled = _RecordingLlmGateway()
    node3, m3, s3 = _boot_node_with_task(
        tmp_path / "case3", allow_local_cli_llm=False, llm_gateway=gw_disabled, data_dir=d3
    )
    try:
        await m3.supervisor.tick(worker_id="w3", run_claimed=True, wait_for_sessions=True)
        assert gw_disabled.recorded_requests == []
        with m3.db.read_conn() as ro:
            assert get_session(ro, s3).status == "failed"
            aud = ro.fetchone(
                "SELECT event_name FROM audit_log WHERE event_name = ?;",
                ("llm.config.local_cli_llm_disabled",),
            )
            assert aud is not None
    finally:
        await node3.graceful_shutdown()

    # 4. Active company secret beats CLI binding; revoked / awaiting_rebind secret fails closed!
    d4 = tmp_path / "case4" / "data"
    HostLlmBindingStore(d4).bind("openai", method="cli")
    gw_sec = _RecordingLlmGateway()
    node4, m4, _s4 = _boot_node_with_task(
        tmp_path / "case4", allow_local_cli_llm=True, llm_gateway=gw_sec, data_dir=d4
    )
    try:
        rec = m4.secret_service.create_secret(
            name="OPENAI_API_KEY",
            connector_id=None,
            plaintext="company-byok-token-placeholder",
            actor_id="mem_owner",
            device_id=None,
            trace_id="tr_sec",
        )
        await m4.supervisor.tick(worker_id="w4", run_claimed=True, wait_for_sessions=True)
        assert gw_sec.recorded_requests[0].adapter_kind == "openai-native"
        assert gw_sec.recorded_requests[0].api_key == "company-byok-token-placeholder"

        # Revoke secret: resolver MUST fail closed (api_key=None, native), never falling back!
        m4.secret_service.revoke_secret(
            secret_id=rec.secret_id, actor_id="mem_owner", device_id=None, trace_id="tr_rev"
        )
        runner = m4.supervisor._runner
        assert isinstance(runner, SessionRunner)
        assert runner._llm_target_resolver is not None
        revoked_target = runner._llm_target_resolver("gpt-6-luna")
        assert revoked_target.adapter_kind == "openai-native"
        assert revoked_target.api_key is None

        # Transition row to awaiting_rebind AND pending: BOTH must fail closed!
        with m4.db.write_tx() as tx:
            tx.execute(
                "UPDATE secrets SET status = 'awaiting_rebind', store_ref = NULL, "
                "revoked_at = NULL WHERE secret_id = ?;",
                (rec.secret_id,),
            )
        rebind_target = runner._llm_target_resolver("gpt-6-luna")
        assert rebind_target.adapter_kind == "openai-native"
        assert rebind_target.api_key is None

        with m4.db.write_tx() as tx:
            tx.execute(
                "UPDATE secrets SET status = 'pending', store_ref = NULL, "
                "revoked_at = NULL WHERE secret_id = ?;",
                (rec.secret_id,),
            )
        pending_target = runner._llm_target_resolver("gpt-6-luna")
        assert pending_target.adapter_kind == "openai-native"
        assert pending_target.api_key is None
    finally:
        await node4.graceful_shutdown()


@pytest.mark.asyncio
async def test_cli_web_search_never_steals_cross_provider_env_and_escape_survives_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sourdough.foundation.ports import ToolContext
    from sourdough.runtime.runner_helpers import PreparedTurn
    from sourdough.runtime.runner_llm_turn import commit_llm_turn
    from sourdough.runtime.session_budget import settle_operating_spend
    from sourdough.runtime.sessions import list_all_session_events

    # 1. Cross-provider ambient host API key (ANTHROPIC_API_KEY) must NEVER be stolen when
    # openai is bound to CLI and no search connector is registered.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "host-anthropic-token-placeholder")
    d1 = tmp_path / "ws" / "data"
    HostLlmBindingStore(d1).bind("openai", method="cli")
    gw1 = _RecordingLlmGateway()
    node1, m1, s1 = _boot_node_with_task(
        tmp_path / "ws", allow_local_cli_llm=True, llm_gateway=gw1, data_dir=d1
    )
    try:
        with m1.db.read_conn() as ro:
            ses1 = get_session(ro, s1)
        runner1 = m1.supervisor._runner
        assert isinstance(runner1, SessionRunner)
        assert runner1._llm_target_resolver is not None
        ctx = ToolContext(
            company_id=m1.company_id,
            task_id=ses1.task_id,
            session_id=s1,
            agent_id=ses1.agent_id,
            agent_slug="lead",
            isolation_scope="workspace_blind",
            priority_lane=1,
            lease_epoch=1,
            llm_output_event_seq=1,
            tool_call_id="tc_ws",
            trace_id="tr_ws",
            cancel_token=CancellationToken(),
        )
        with pytest.raises(ServiceUnavailableError) as ws_exc:
            await node1._dispatch_hub.dispatch_external_driver(
                db=m1.db,
                secret_service=m1.secret_service,
                scrubber=m1.scrubber,
                llm_key_resolver=lambda adapter: node1._resolve_company_http_key(
                    m1.db, m1.secret_service, m1.scrubber, adapter
                ),
                llm_target_resolver=runner1._llm_target_resolver,
                ctx=ctx,
                tool_name="web_search",
                conn_slug="",
                arguments={"query": "sourdough test query"},
            )
        assert ws_exc.value.code == "web_search_not_configured"
        assert gw1.recorded_requests == []

        # Also verify CLI turn persists cost_basis='cli_subscription' in llm_output payload!
        await m1.supervisor.tick(worker_id="w_ws", run_claimed=True, wait_for_sessions=True)
        with m1.db.read_conn() as ro:
            evs = list_all_session_events(ro, session_id=s1)
        llm_evs = [e for e in evs if e.event_type == "llm_output"]
        assert llm_evs
        assert json.loads(llm_evs[0].payload_json).get("cost_basis") == "cli_subscription"
    finally:
        await node1.graceful_shutdown()

    # 2. CliToolEscapeError STILL writes scrubbed audit + critical Finding even if
    # reservation sweeper already settled call_id first!
    d2 = tmp_path / "sweep" / "data"
    HostLlmBindingStore(d2).bind("openai", method="cli")
    gw2 = _RecordingLlmGateway()
    node2, m2, s2 = _boot_node_with_task(
        tmp_path / "sweep", allow_local_cli_llm=True, llm_gateway=gw2, data_dir=d2
    )
    try:
        m2.scrubber.register("dynamic-company-secret-token-xyz")
        with m2.db.read_conn() as ro:
            ses2 = get_session(ro, s2)
            comp2 = ro.fetchone("SELECT policy_json FROM company LIMIT 1;")
            agt2 = ro.fetchone(
                "SELECT policy_json FROM agents WHERE agent_id = ?;", (ses2.agent_id,)
            )
        assert comp2 is not None
        assert agt2 is not None
        from sourdough.foundation.types import AgentPolicy, CompanyPolicy

        call_id = "llm_already_swept"
        with m2.db.write_tx() as tx:
            settle_operating_spend(
                tx,
                session_id=s2,
                agent_id=ses2.agent_id,
                call_id=call_id,
                exact_cost_micros=500,
                window_date="2026-06-01",
                trace_id="tr_sweep",
                clock=node2._clock,
            )
        prep = PreparedTurn(
            session=ses2,
            lease_epoch=ses2.lease_epoch,
            agent_slug="lead",
            company_policy=CompanyPolicy.model_validate_json(str(comp2["policy_json"])),
            agent_policy=AgentPolicy.model_validate_json(str(agt2["policy_json"])),
            request=LlmRequest(
                model="gpt-6-luna",
                messages=(LlmMessage(role="user", content="hi"),),
                tools=(),
                max_output_tokens=64,
                adapter_kind="codex-cli",
                cli_binary="codex",
            ),
            call_id=call_id,
            window_date="2026-06-01",
            turn_start_event_seq=0,
        )
        runner2 = m2.supervisor._runner
        assert isinstance(runner2, SessionRunner)
        y_after = await commit_llm_turn(
            m2.db,
            prep=prep,
            llm_resp=LlmResponse(
                text="", tool_calls=(), input_tokens=0, output_tokens=0, cost_micros=0, aborted=True
            ),
            elapsed_ms=10,
            consecutive_prose_only=0,
            trace_id="tr_sweep_esc",
            clock=node2._clock,
            company_sink=runner2._company_sink,
            usage_unknown=True,
            llm_err=CliToolEscapeError(
                "escaped", observed_event="cmd: curl -H dynamic-company-secret-token-xyz"
            ),
            scrubber=m2.scrubber,
        )
        from sourdough.runtime.runner_helpers import SessionYield

        assert isinstance(y_after, SessionYield)
        assert y_after.kind == "paused"
        with m2.db.read_conn() as ro:
            aud = ro.fetchone(
                "SELECT details_json FROM audit_log WHERE event_name = ?;",
                ("security.cli_tool_escape_blocked",),
            )
            assert aud is not None
            assert "dynamic-company-secret-token-xyz" not in str(aud["details_json"])
            findings = list_findings(ro).items
            assert any(f.dedupe_key == f"critical:cli_tool_escape:{s2}" for f in findings)
            assert all("dynamic-company-secret-token-xyz" not in f.summary for f in findings)
    finally:
        await node2.graceful_shutdown()


@pytest.mark.asyncio
async def test_unknown_rate_card_and_cli_tool_escape_fail_terminally(tmp_path: Path) -> None:
    # 1. Unknown model rate card fails session terminally without 60s worker crash-loop.
    gw_rate = _RecordingLlmGateway(
        estimate_error=ValidationError("unknown_model_rate_card", "No rate card for model")
    )
    node1, m1, s1 = _boot_node_with_task(
        tmp_path / "rate", allow_local_cli_llm=False, llm_gateway=gw_rate
    )
    try:
        await m1.supervisor.tick(worker_id="w_rate", run_claimed=True, wait_for_sessions=True)
        with m1.db.read_conn() as ro:
            assert get_session(ro, s1).status == "failed"
            aud = ro.fetchone(
                "SELECT event_name FROM audit_log WHERE event_name = ?;",
                ("llm.config.unknown_model_rate_card",),
            )
            assert aud is not None
    finally:
        await node1.graceful_shutdown()

    # 2. CliToolEscapeError writes audit_log + critical Finding + fails session terminally.
    d2 = tmp_path / "escape" / "data"
    HostLlmBindingStore(d2).bind("openai", method="cli")
    gw_esc = _RecordingLlmGateway(
        complete_error=CliToolEscapeError(
            "CLI attempted shell command execution", observed_event="item.started:command_execution"
        )
    )
    node2, m2, s2 = _boot_node_with_task(
        tmp_path / "escape", allow_local_cli_llm=True, llm_gateway=gw_esc, data_dir=d2
    )
    try:
        await m2.supervisor.tick(worker_id="w_esc", run_claimed=True, wait_for_sessions=True)
        with m2.db.read_conn() as ro:
            assert get_session(ro, s2).status == "failed"
            aud = ro.fetchone(
                "SELECT outcome, details_json FROM audit_log WHERE event_name = ?;",
                ("security.cli_tool_escape_blocked",),
            )
            assert aud is not None
            assert str(aud["outcome"]) == "denied"
            findings = list_findings(ro).items
            assert any(
                f.dedupe_key == f"critical:cli_tool_escape:{s2}" and f.status == "open"
                for f in findings
            )
    finally:
        await node2.graceful_shutdown()


@pytest.mark.asyncio
async def test_provider_native_gateway_rejects_cli_adapter_and_pause_cancels_active_session(
    tmp_path: Path,
) -> None:
    # 1. HTTP-only ProviderNativeLlmGateway refuses CLI adapters cleanly until PR 2 wires adapter.
    http_gw = ProviderNativeLlmGateway()
    with pytest.raises(ServiceUnavailableError) as exc_info:
        await http_gw.complete(
            LlmRequest(
                model="gpt-6-luna",
                messages=(LlmMessage(role="user", content="ping"),),
                tools=(),
                max_output_tokens=64,
                adapter_kind="codex-cli",
                cli_binary="codex",
            ),
            cancel_token=CancellationToken(),
        )
    assert exc_info.value.code == "cli_llm_adapter_not_wired"
    assert exc_info.value.retryable is False

    # 2. CompanyNodeSupervisor.cancel_active_sessions immediately cancels an active LLM call.
    gw_wait = _RecordingLlmGateway(wait_for_cancel=True)
    node, m, _sid = _boot_node_with_task(
        tmp_path / "pause", allow_local_cli_llm=False, llm_gateway=gw_wait
    )
    try:
        tick_task = asyncio.create_task(
            m.supervisor.tick(worker_id="w_pause", run_claimed=True, wait_for_sessions=True)
        )
        await asyncio.wait_for(gw_wait.started_event.wait(), timeout=5.0)
        cancelled_count = m.supervisor.cancel_active_sessions("company_paused")
        assert cancelled_count == 1
        await asyncio.wait_for(tick_task, timeout=5.0)
        assert gw_wait.saw_cancel is True
    finally:
        await node.graceful_shutdown()


def test_sourdough_llm_cli_commands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-env-token-placeholder")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    data_dir = tmp_path / "cli_data"

    rc = sourdough_cli.main(
        ["--data-dir", str(data_dir), "--json", "llm", "bind", "openai", "--method", "cli"]
    )
    assert rc == 0
    bound_out = json.loads(capsys.readouterr().out)
    assert bound_out["provider"] == "openai"
    assert bound_out["method"] == "cli"
    assert bound_out["binary"] == "codex"

    with pytest.raises(SystemExit):
        sourdough_cli.main(
            [
                "--data-dir",
                str(data_dir),
                "llm",
                "bind",
                "openai",
                "--method",
                "api",
                "--binary",
                "codex",
            ]
        )

    rc = sourdough_cli.main(["--data-dir", str(data_dir), "--json", "llm", "status"])
    assert rc == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["has_cli_bindings"] is True
    assert status_out["providers"]["openai"]["binding"] == {"binary": "codex", "method": "cli"}
    assert status_out["providers"]["openai"]["host_api_key_env_set"] is True
    assert status_out["providers"]["anthropic"]["binding"] is None
    assert status_out["providers"]["anthropic"]["host_api_key_env_set"] is False

    rc = sourdough_cli.main(["--data-dir", str(data_dir), "--json", "llm", "unbind", "openai"])
    assert rc == 0
    unbind_out = json.loads(capsys.readouterr().out)
    assert unbind_out["removed"] is True
