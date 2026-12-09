"""Deterministic acceptance oracles for Core Wave 1 (`REQ-CW1-01`..`REQ-CW1-05`)."""

from __future__ import annotations

import asyncio
import base64
import json
import pathlib
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from pydantic import BaseModel
from starlette.testclient import TestClient

from sourdough.agent.runner import AgentShiftRunner, GitPullResult, GitPushResult
from sourdough.agent.sessions import JsonlSessionStore
from sourdough.agent.state_dir import render_shift_prompt
from sourdough.company.connectors import ConnectorService, ConnectorServiceHooks
from sourdough.company.connectors.plugin_loader import (
    discover_connector_plugins,
    resolve_manifest_dirs,
)
from sourdough.company.connectors.sync import RegisterConnectorInput
from sourdough.company.dispatch import (
    compute_settlement_disposition,
    retry_backoff_seconds,
)
from sourdough.company.dispatch.context_vm import build_rollover_handoff_md
from sourdough.company.dispatch.wake_context import build_cold_start_hydration_md
from sourdough.company.governance import BindPolicyInput, PolicyService
from sourdough.company.loop import ControlPlaneOrchestrator, OrchestratorDeps
from sourdough.composition import resolve_llm_endpoint
from sourdough.foundation.config import (
    ExecutionProfileConfig,
    LlmOAuthConfig,
    RuntimeConfig,
)
from sourdough.foundation.contracts.connector import (
    ActionInvokeRequest,
    AuthContext,
    ConnectorActionSpec,
    ConnectorCapabilities,
    ConnectorPresetManifest,
    ConnectorViewSpec,
    HealthStatus,
    HttpClient,
    InvokeSucceeded,
    NormalizedInboundEvent,
    RawWebhookRequest,
    ReconcileConfirmedSucceeded,
    ReconcileOutcome,
    ReconcileUnsupported,
)
from sourdough.foundation.contracts.events import ConsumerHandle, EventEnvelope, PublishReceipt
from sourdough.foundation.contracts.execution import (
    SessionRecord,
    ShiftExecutionInput,
    ShiftTriggerEvent,
)
from sourdough.foundation.contracts.proxy import (
    ActionCallRequest,
    ActionCallResult,
    ActionDescriptor,
    ShiftPrincipal,
)
from sourdough.foundation.contracts.sandbox import (
    ExecHandle,
    ExecRequest,
    ExecResult,
    ReconcileReport,
    RepoMountSpec,
    SandboxCapabilities,
    SandboxHandle,
    SandboxPolicy,
    SandboxSpec,
)
from sourdough.foundation.contracts.state_models import (
    ConnectorOutboxRecord,
    InboxItemRecord,
    PolicyStatementRecord,
)
from sourdough.foundation.errors import PolicyDeniedError, UnauthorizedError
from sourdough.foundation.storage import SqlStateStore
from sourdough.runtime.proxy import (
    LlmCredentialManager,
    LlmProxyService,
    ProviderEndpoint,
    SandboxProxyDeps,
    ShiftTokenRegistry,
    create_sandbox_proxy_app,
)
from sourdough.runtime.repos.local_git import LocalGitRepoStore
from sourdough.runtime.secrets import FileSecretStore
from sourdough.server import build_control_plane

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


class _FakeClock:
    def __init__(self, now: int = 1_700_000_000_000_000_000) -> None:
        self.now = now

    def now_ns(self) -> int:
        return self.now


class _CaptureTransport:
    transport_name = "capture"

    def __init__(self) -> None:
        self.events: list[EventEnvelope] = []

    def is_available(self) -> tuple[bool, str | None]:
        return True, None

    async def publish(self, event: EventEnvelope) -> PublishReceipt:
        self.events.append(event)
        return PublishReceipt(event_id=event.event_id)

    async def pull_consume(
        self,
        *,
        consumer_name: str,
        topic_filter: str,
        batch_size: int,
        handler: Callable[[Sequence[EventEnvelope]], Awaitable[None]],
    ) -> ConsumerHandle:
        _ = (topic_filter, batch_size, handler)

        class _Handle:
            def __init__(self, name: str) -> None:
                self.consumer_name = name

            async def stop(self) -> None:
                return None

        return _Handle(consumer_name)


def _make_jwt(payload: Mapping[str, Any]) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"none"}').decode("ascii").rstrip("=")
    body = (
        base64.urlsafe_b64encode(json.dumps(dict(payload)).encode("utf-8"))
        .decode("ascii")
        .rstrip("=")
    )
    return f"{hdr}.{body}.sig"


# ---------------------------------------------------------------------------
# REQ-CW1-01: Hardened Non-Escalating IAM & Founding CEO Manual
# ---------------------------------------------------------------------------


def test_cw1_01_policy_service_iam_hardening_and_founding_ceo_manual(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-CW1-01: Close self-boundary revocation and Board-policy overwrite holes."""
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    try:
        cfg = RuntimeConfig()
        policies = PolicyService(state=state, config_provider=lambda: cfg)

        board_grant = policies.upsert_policy(
            name="ceo-grant",
            description="CEO full non-admin grant",
            statements=[
                PolicyStatementRecord("s1", "p", "allow", "work.*", "*"),
                PolicyStatementRecord("s2", "p", "allow", "policy.*", "*"),
            ],
            actor_id="board:owner",
        )
        board_bound = policies.upsert_policy(
            name="ceo-boundary",
            description="CEO boundary",
            statements=[
                PolicyStatementRecord("s3", "p", "allow", "work.*", "*"),
                PolicyStatementRecord("s4", "p", "allow", "policy.*", "*"),
            ],
            actor_id="board:owner",
        )
        grant_bnd = policies.bind_policy(
            BindPolicyInput("agent:ceo", board_grant.policy_id, "grant", "board:owner")
        )
        bound_bnd = policies.bind_policy(
            BindPolicyInput("agent:ceo", board_bound.policy_id, "boundary", "board:owner")
        )

        # 1. Non-Board CANNOT revoke own active boundary binding
        with pytest.raises(PolicyDeniedError):
            policies.revoke_binding(bound_bnd.binding_id, actor_id="agent:ceo")

        # 2. Non-Board CANNOT revoke a Board-granted binding
        with pytest.raises(PolicyDeniedError):
            policies.revoke_binding(grant_bnd.binding_id, actor_id="agent:ceo")

        # 3. Non-Board CANNOT overwrite a Board-authored policy
        with pytest.raises(PolicyDeniedError):
            policies.upsert_policy(
                name="ceo-boundary",
                description="Attempted escalation",
                statements=[PolicyStatementRecord("s5", "p", "allow", "*", "*")],
                actor_id="agent:ceo",
            )

        # 4. Non-Board CANNOT overwrite a non-Board policy attached as own boundary
        self_pol = policies.upsert_policy(
            name="delegated-boundary",
            description="Delegated policy",
            statements=[PolicyStatementRecord("s6", "p", "allow", "work.list", "*")],
            actor_id="agent:ceo",
        )
        self_bnd = policies.bind_policy(
            BindPolicyInput("agent:ceo", self_pol.policy_id, "boundary", "agent:ceo")
        )
        with pytest.raises(PolicyDeniedError):
            policies.upsert_policy(
                name="delegated-boundary",
                description="Widen own boundary",
                statements=[PolicyStatementRecord("s7", "p", "allow", "work.*", "*")],
                actor_id="agent:ceo",
            )
        with pytest.raises(PolicyDeniedError):
            policies.revoke_binding(self_bnd.binding_id, actor_id="agent:ceo")

        # 5. Non-Board CAN revoke a subordinate grant it delegated itself
        sub_pol = policies.upsert_policy(
            name="worker-read",
            description="Worker read work",
            statements=[PolicyStatementRecord("s8", "p", "allow", "work.list", "*")],
            actor_id="agent:ceo",
        )
        sub_bnd = policies.bind_policy(
            BindPolicyInput("agent:worker", sub_pol.policy_id, "grant", "agent:ceo")
        )
        assert policies.revoke_binding(sub_bnd.binding_id, actor_id="agent:ceo") is True

        # 6. Board actor CAN revoke any binding and mutate Board policies
        assert policies.revoke_binding(bound_bnd.binding_id, actor_id="board:owner") is True
        updated = policies.upsert_policy(
            name="ceo-boundary",
            description="Board revision",
            statements=[PolicyStatementRecord("s9", "p", "allow", "work.*", "*")],
            actor_id="board:owner",
        )
        assert updated.version == 2

        # 7. Founding CEO AGENTS.md uses *-boundary for boundary_policy_ids
        ceo_manual = (
            REPO_ROOT / "templates" / "founding" / "agents" / "ceo" / "AGENTS.md"
        ).read_text(encoding="utf-8")
        assert "specialist-contributor-boundary" in ceo_manual
        assert "independent-reviewer-boundary" in ceo_manual
        assert "specialist-contributor-policy" in ceo_manual
    finally:
        state.close()


# ---------------------------------------------------------------------------
# REQ-CW1-02: Fault-Isolated 2-Tier Plugin Loader & Drop-In Manifest Dirs
# ---------------------------------------------------------------------------


class _EmptyCfg(BaseModel):
    pass


class _StubAdapter:
    def __init__(self, adapter_type: str, *, api_version: int = 1) -> None:
        self.adapter_type = adapter_type
        self.plugin_api_version = api_version
        self.capabilities = ConnectorCapabilities()

    def config_schema(self) -> type[BaseModel]:
        return _EmptyCfg

    def oauth_config(self, config: Any = None) -> None:
        _ = config
        return None

    async def health_check(
        self, config: Any, *, http: HttpClient, auth: AuthContext | None
    ) -> HealthStatus:
        _ = (config, http, auth)
        return HealthStatus(ok=True, detail="ok")

    async def list_actions(
        self, config: Any, *, http: HttpClient, auth: AuthContext | None
    ) -> Sequence[ConnectorActionSpec]:
        _ = (config, http, auth)
        return ()

    async def invoke(
        self,
        config: Any,
        request: ActionInvokeRequest,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> InvokeSucceeded:
        _ = (config, request, http, auth)
        return InvokeSucceeded(data={"ok": True})

    async def reconcile(
        self,
        config: Any,
        idempotency_key: str,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> ReconcileOutcome:
        _ = (config, idempotency_key, http, auth)
        return ReconcileUnsupported()

    async def parse_webhook(
        self,
        config: Any,
        raw_request: RawWebhookRequest,
        *,
        webhook_auth: AuthContext | None,
    ) -> Sequence[NormalizedInboundEvent]:
        _ = (config, raw_request, webhook_auth)
        return ()

    def list_views(self, config: Any = None) -> Sequence[ConnectorViewSpec]:
        _ = config
        return ()

    async def fetch_view(
        self,
        config: Any,
        view_id: str,
        params: Mapping[str, Any],
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> Mapping[str, Any]:
        _ = (config, view_id, params, http, auth)
        return {}


class _FakeEntryPoint:
    def __init__(self, name: str, loader: Callable[[], Any]) -> None:
        self.name = name
        self._loader = loader

    def load(self) -> Any:
        return self._loader()


class _StubPlugin:
    def __init__(
        self,
        adapters: Sequence[Any] = (),
        presets: Sequence[ConnectorPresetManifest] = (),
        *,
        api_version: int = 1,
    ) -> None:
        self._adapters = adapters
        self._presets = presets
        self.plugin_api_version = api_version

    def get_adapters(self) -> Sequence[Any]:
        return self._adapters

    def get_presets(self) -> Sequence[ConnectorPresetManifest]:
        return self._presets


def _seed_dropin_manifests(tmp_path: pathlib.Path) -> pathlib.Path:
    drop_dir = tmp_path / "dropins"
    valid_dir = drop_dir / "valid_pack"
    valid_dir.mkdir(parents=True)
    (valid_dir / "manifest.json").write_text(
        json.dumps(
            {
                "manifest_schema_version": 1,
                "sort_order": 5,
                "preset_id": "dropin_valid",
                "adapter_type": "custom_http",
                "display_name": "Drop-In Service",
                "category": "automation",
                "description": "Zero-code external service preset.",
            }
        ),
        encoding="utf-8",
    )
    outside = tmp_path / "outside.json"
    outside.write_text('{"preset_id": "escaped"}', encoding="utf-8")
    sym_dir = drop_dir / "sym_pack"
    sym_dir.mkdir()
    (sym_dir / "manifest.json").symlink_to(outside)
    big_dir = drop_dir / "big_pack"
    big_dir.mkdir()
    (big_dir / "manifest.json").write_text(" " * (260 * 1024), encoding="utf-8")
    unk_dir = drop_dir / "unk_pack"
    unk_dir.mkdir()
    (unk_dir / "manifest.json").write_text(
        json.dumps(
            {
                "manifest_schema_version": 1,
                "preset_id": "bad_adapter_preset",
                "adapter_type": "nonexistent_adapter",
                "display_name": "Bad Adapter",
                "category": "other",
                "description": "Missing adapter.",
            }
        ),
        encoding="utf-8",
    )
    col_dir = drop_dir / "col_pack"
    col_dir.mkdir()
    (col_dir / "manifest.json").write_text(
        json.dumps(
            {
                "manifest_schema_version": 1,
                "preset_id": "dup_preset",
                "adapter_type": "custom_http",
                "display_name": "Colliding Drop-In",
                "category": "other",
                "description": "Collides with Tier A.",
            }
        ),
        encoding="utf-8",
    )
    return drop_dir


@pytest.mark.asyncio
async def test_cw1_02_two_tier_plugin_loader_fault_isolation_and_drop_ins(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-CW1-02: Tier-A isolation/collision + Tier-B drop-in bounds & health reporting."""
    preset_a = ConnectorPresetManifest(
        preset_id="dup_preset",
        adapter_type="custom_http",
        display_name="Primary Preset",
        category="integration",
        description="First preset",
    )
    preset_dup = ConnectorPresetManifest(
        preset_id="dup_preset",
        adapter_type="custom_http",
        display_name="Duplicate Preset",
        category="integration",
        description="Colliding preset",
    )
    eps = [
        _FakeEntryPoint("broken", lambda: (_ for _ in ()).throw(RuntimeError("boom"))),
        _FakeEntryPoint("bad_ver", lambda: _StubAdapter("future_x", api_version=99)),
        _FakeEntryPoint("good", lambda: _StubPlugin([_StubAdapter("custom_http")], [preset_a])),
        _FakeEntryPoint("dup", lambda: _StubPlugin([_StubAdapter("custom_http")], [preset_dup])),
    ]
    monkeypatch.setattr(
        "sourdough.company.connectors.plugin_loader.entry_points",
        lambda *, group: eps,
    )
    drop_dir = _seed_dropin_manifests(tmp_path)
    loaded = discover_connector_plugins(manifest_dirs=(drop_dir,))
    assert "custom_http" in loaded.adapters and "future_x" not in loaded.adapters
    preset_ids = [p.preset_id for p in loaded.presets]
    assert "dup_preset" in preset_ids and "dropin_valid" in preset_ids
    assert "bad_adapter_preset" not in preset_ids
    assert len(loaded.issues) >= 8

    monkeypatch.setenv("SOURDOUGH_CONNECTOR_MANIFESTS_DIRS", str(drop_dir))
    dirs = resolve_manifest_dirs(tmp_path / "data")
    assert drop_dir in dirs and (tmp_path / "data" / "plugins" / "connectors") in dirs

    rt = build_control_plane(tmp_path / "cp_data", require_sandbox_available=False)
    try:
        resp = TestClient(rt.server.admin_app).get("/v1/admin/config")
        assert resp.status_code == 200
        plug_health = resp.json()["backend_health"]["connector_plugins"]
        assert plug_health["ok"] is False
        assert "2-tier(" in plug_health["backend"]
        assert plug_health["detail"]
    finally:
        rt.state.close()


# ---------------------------------------------------------------------------
# REQ-CW1-03: Cold-Sandbox Memory & Progress Hydration + Daily Memory Path
# ---------------------------------------------------------------------------


class _FakeExecHandle:
    exec_id = "exec-1"

    def __init__(self, stdout: bytes = b'{"type":"result","result":"ok"}\n') -> None:
        self._stdout = stdout

    def wait(self, *, cancel_event: Any = None, timeout_seconds: float | None = None) -> ExecResult:
        _ = (cancel_event, timeout_seconds)
        return ExecResult(exit_code=0, stdout=self._stdout, stderr=b"")

    def kill(self) -> None:
        return None


class _ToggleWarmSandbox:
    runtime_name = "fake"

    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities()

    def __init__(self) -> None:
        self.next_reused = False
        self.written_files: list[dict[str, bytes]] = []

    def is_available(self) -> tuple[bool, str | None]:
        return True, None

    def acquire(self, spec: SandboxSpec) -> SandboxHandle:
        self.written_files.append({})
        return SandboxHandle(
            sandbox_id=f"sbx-{spec.agent_id}-{len(self.written_files)}",
            runtime_name=self.runtime_name,
            instance_id=spec.instance_id,
            agent_id=spec.agent_id,
            policy_sha=spec.policy_sha,
            reused=self.next_reused,
        )

    def start_exec(self, handle: SandboxHandle, request: ExecRequest) -> ExecHandle:
        _ = (handle, request)
        return _FakeExecHandle()

    def write_file(self, handle: SandboxHandle, path: str, content: bytes) -> None:
        _ = handle
        self.written_files[-1][path] = content

    def read_file(self, handle: SandboxHandle, path: str) -> bytes:
        _ = (handle, path)
        return b""

    def release(self, handle: SandboxHandle, *, destroy: bool = False) -> None:
        _ = (handle, destroy)

    def reconcile_instance(self, instance_id: str) -> ReconcileReport:
        return ReconcileReport(instance_id=instance_id)

    def reconcile_orphans(self, *, instance_id: str, active_run_token: str) -> list[str]:
        del instance_id, active_run_token
        return []


class _MinimalAdapter:
    adapter_name = "acp"

    def layer1_files(self, shift: ShiftExecutionInput) -> Mapping[str, bytes]:
        _ = shift
        return {}

    def build_exec_request(
        self, shift: ShiftExecutionInput, *, prompt_path: str, warm_sandbox: bool
    ) -> ExecRequest:
        _ = (shift, prompt_path, warm_sandbox)
        return ExecRequest(argv=("true",), cwd="/repo")

    def build_cancel_request(self, shift: ShiftExecutionInput) -> ExecRequest | None:
        _ = shift
        return None


@pytest.mark.asyncio
async def test_cw1_03_cold_sandbox_hydrates_memory_and_progress_while_warm_omits(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-CW1-03: Cold sandbox injects MEMORY.md + progress.json; warm sandbox omits them."""
    repo = LocalGitRepoStore(tmp_path / "repo.git")
    repo.ensure_repo(
        initial_files={
            "agents/ceo/MEMORY.md": b"# Durable Memory\nAlways verify receipts.\n",
            "agents/ceo/state/progress.json": json.dumps(
                {"current_phase": "step-2", "pending_work": "w-42"}
            ).encode("utf-8"),
        },
        author_name="ceo",
        author_email="ceo@test.sourdough",
    )
    hydration = build_cold_start_hydration_md(repo, agent_dir="agents/ceo", default_branch="main")
    assert "Personal Memory Snapshot (`agents/ceo/MEMORY.md`)" in hydration
    assert "Always verify receipts." in hydration
    assert "Desk Progress Snapshot (`agents/ceo/state/progress.json`)" in hydration
    assert '"pending_work": "w-42"' in hydration

    shift = ShiftExecutionInput(
        instance_id="inst-1",
        shift_id="sh-1",
        agent_id="ceo",
        name="CEO",
        fencing_token=1,
        adapter="acp",
        provider="openai_codex",
        model="gpt-6-luna",
        reasoning_effort="low",
        mission="Lead",
        sandbox_image="img:dev",
        sandbox_policy=SandboxPolicy(),
        repo_mount=RepoMountSpec(
            mount_path="/repo",
            agent_dir="agents/ceo",
            proxy_url="http://localhost:8000/v1/git/repo.git",
        ),
        gateway_url="http://localhost:8000",
        shift_token="tok-1",
        triggers=(ShiftTriggerEvent("ev-1", "work.commented", {"work_id": "w-42"}),),
        reset_session=False,
        wake_context_md="## Company Actionable Radar\n- none",
        cold_start_hydration_md=hydration,
    )

    # Direct render_shift_prompt check
    cold_prompt = render_shift_prompt(shift, warm_sandbox=False).decode("utf-8")
    warm_prompt = render_shift_prompt(shift, warm_sandbox=True).decode("utf-8")
    assert "Always verify receipts." in cold_prompt
    assert '"pending_work": "w-42"' in cold_prompt
    assert "Always verify receipts." not in warm_prompt
    assert '"pending_work": "w-42"' not in warm_prompt

    # Full AgentShiftRunner wiring check (handle.reused=False vs True)
    sandbox = _ToggleWarmSandbox()
    sessions = JsonlSessionStore(tmp_path / "data")
    runner = AgentShiftRunner(
        sandbox=sandbox,
        adapter=_MinimalAdapter(),
        sessions=sessions,
        git_pull=lambda *_: GitPullResult(commit_sha="aaa"),
        git_push=lambda *_: GitPushResult(status="clean", commit_sha="aaa"),
    )
    sandbox.next_reused = False
    await runner.run_shift(shift)
    # Verify staged prompt bytes directly before post-exec cleanup wipes /tmp/shift_prompt.md
    cold_handle = sandbox.acquire(
        SandboxSpec("inst-1", "ceo", "img:dev", SandboxPolicy(), "sha1", "r1")
    )
    runner._stage_shift_inputs(cold_handle, shift)
    assert "Always verify receipts." in sandbox.written_files[-1]["/tmp/shift_prompt.md"].decode()
    assert '"pending_work": "w-42"' in sandbox.written_files[-1]["/tmp/shift_prompt.md"].decode()

    sandbox.next_reused = True
    warm_handle = sandbox.acquire(
        SandboxSpec("inst-1", "ceo", "img:dev", SandboxPolicy(), "sha1", "r2")
    )
    runner._stage_shift_inputs(warm_handle, shift)
    warm_staged = sandbox.written_files[-1]["/tmp/shift_prompt.md"].decode()
    assert "Always verify receipts." not in warm_staged
    assert '"pending_work": "w-42"' not in warm_staged

    # Rollover handoff daily memory path fix
    handoff = build_rollover_handoff_md(
        session_scope="work-w42",
        prior_shift_id="sh-0",
        peak_context_tokens=60_000,
        threshold_tokens=50_000,
        prior_summary="done step 1",
        agent_dir="agents/ceo",
    )
    assert "/repo/agents/ceo/memory/daily/YYYY-MM-DD.md" in handoff


# ---------------------------------------------------------------------------
# REQ-CW1-04: Single-Flight LLM OAuth Refresh, SSE 401 Retry & Circuit Breaker
# ---------------------------------------------------------------------------


class _NoopActionDispatcher:
    async def list_actions(
        self, actor_id: str, *, query: str | None = None, namespace: str | None = None
    ) -> Sequence[ActionDescriptor]:
        _ = (actor_id, query, namespace)
        return ()

    async def describe_action(self, actor_id: str, action: str) -> ActionDescriptor:
        _ = (actor_id, action)
        raise AssertionError("unused")

    async def call_action(self, request: ActionCallRequest) -> ActionCallResult:
        return ActionCallResult(action=request.action, data={})


def _make_codex_auth_bundle(now_s: int) -> tuple[str, str, str]:
    stale_jwt = _make_jwt(
        {
            "exp": now_s + 3600,
            "client_id": "app_custom_cid",
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct-codex-99"},
        }
    )
    fresh_jwt = _make_jwt(
        {
            "exp": now_s + 7200,
            "client_id": "app_custom_cid",
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct-codex-99"},
        }
    )
    initial_json = json.dumps(
        {
            "auth_mode": "chatgpt",
            "OPENAI_API_KEY": None,
            "tokens": {
                "access_token": stale_jwt,
                "refresh_token": "rt-initial",
                "id_token": stale_jwt,
                "account_id": "acct-codex-99",
            },
            "last_refresh": "2026-01-01T00:00:00+00:00",
        }
    )
    return stale_jwt, fresh_jwt, initial_json


def _make_mock_oauth_client(
    fresh_jwt: str, refresh_requests: list[dict[str, Any]], oauth_mode: dict[str, str]
) -> httpx.AsyncClient:
    async def _oauth_handler(request: httpx.Request) -> httpx.Response:
        refresh_requests.append(json.loads(request.content.decode("utf-8")))
        await asyncio.sleep(0.02)
        if oauth_mode["state"] == "transient_503":
            return httpx.Response(503, text="service unavailable")
        if oauth_mode["state"] == "permanent_reused":
            return httpx.Response(400, json={"error": "refresh_token_reused"})
        return httpx.Response(
            200,
            json={
                "access_token": fresh_jwt,
                "refresh_token": "rt-rotated-2",
                "id_token": fresh_jwt,
                "expires_in": 7200,
            },
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(_oauth_handler))


@pytest.mark.asyncio
async def test_cw1_04_single_flight_refresh_persistence_fallback_and_breaker(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-CW1-04: Single-flight CAS, SecretStore persist, proactive fallback & circuit breaker."""
    now_s = 1_700_000_000
    clock = _FakeClock(now_s * 1_000_000_000)
    secrets = FileSecretStore(tmp_path / "secrets")
    transport = _CaptureTransport()
    stale_jwt, fresh_jwt, initial_json = _make_codex_auth_bundle(now_s)
    secret_ref = secrets.put_secret("openai_codex_oauth", initial_json)
    refresh_requests: list[dict[str, Any]] = []
    oauth_mode = {"state": "ok"}
    oauth_client = _make_mock_oauth_client(fresh_jwt, refresh_requests, oauth_mode)
    cred_mgr = LlmCredentialManager(
        secrets, http_client=oauth_client, transport=transport, clock=clock
    )
    ep = ProviderEndpoint(
        provider="openai_codex",
        upstream_base_url="https://chatgpt.com/backend-api/codex",
        secret_ref=secret_ref,
        oauth=LlmOAuthConfig(token_url="https://auth.openai.test/oauth/token", body_format="json"),
    )

    results = await asyncio.gather(
        *[cred_mgr.refresh_after_401(ep, failed_secret=initial_json) for _ in range(5)]
    )
    assert len(refresh_requests) == 1
    assert set(refresh_requests[0].keys()) == {"client_id", "grant_type", "refresh_token"}
    assert refresh_requests[0]["client_id"] == "app_custom_cid"
    assert len(set(results)) == 1 and results[0] is not None

    persisted = json.loads(secrets.resolve_secret(secret_ref).reveal())
    assert (
        persisted["tokens"]["access_token"] == fresh_jwt
        and persisted["tokens"]["refresh_token"] == "rt-rotated-2"
        and persisted["tokens"]["account_id"] == "acct-codex-99"
        and persisted["last_refresh"] != "2026-01-01T00:00:00+00:00"
    )

    # Resilient proactive refresh fallback when still unexpired
    clock.now = (now_s + 7200 - 120) * 1_000_000_000
    oauth_mode["state"] = "transient_503"
    assert json.loads(await cred_mgr.resolve_credential(ep))["tokens"]["access_token"] == fresh_jwt

    # Permanent error trips breaker + emits health_alert + cleared on invalidate
    oauth_mode["state"] = "permanent_reused"
    with pytest.raises(UnauthorizedError):
        await cred_mgr.refresh_after_401(
            ep, failed_secret=secrets.resolve_secret(secret_ref).reveal()
        )
    assert cred_mgr.active_alerts()[0].reason_code == "refresh_token_reused"
    alerts = [e for e in transport.events if e.topic == "company.health_alert"]
    assert len(alerts) == 1 and alerts[0].payload["kind"] == "llm_auth_relogin_required"
    before_calls = len(refresh_requests)
    with pytest.raises(UnauthorizedError):
        await cred_mgr.resolve_credential(ep)
    assert len(refresh_requests) == before_calls

    clock.now = now_s * 1_000_000_000
    secrets.put_secret("openai_codex_oauth", initial_json)
    cred_mgr.invalidate("openai_codex_oauth")
    assert cred_mgr.active_alerts() == ()
    assert json.loads(await cred_mgr.resolve_credential(ep))["tokens"]["access_token"] == stale_jwt
    await oauth_client.aclose()


@pytest.mark.asyncio
async def test_cw1_04_sse_streaming_401_retry_and_profile_ref_routing(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-CW1-04: Live SSE streaming retries 401 cleanly & profile_ref routes exact credentials."""
    now_s = 1_700_000_000
    clock = _FakeClock(now_s * 1_000_000_000)
    secrets = FileSecretStore(tmp_path / "secrets")
    stale_jwt, fresh_jwt, initial_json = _make_codex_auth_bundle(now_s)
    secret_ref = secrets.put_secret("openai_codex_oauth", initial_json)

    oauth_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                json={"access_token": fresh_jwt, "refresh_token": "rt-2", "expires_in": 7200},
            )
        )
    )
    cred_mgr = LlmCredentialManager(secrets, http_client=oauth_client, clock=clock)
    ep = ProviderEndpoint(
        provider="openai_codex",
        upstream_base_url="https://chatgpt.com/backend-api/codex",
        secret_ref=secret_ref,
        oauth=LlmOAuthConfig(token_url="https://auth.openai.test/oauth/token", body_format="json"),
    )
    seen_sse_auth: list[tuple[str, str]] = []

    async def _llm_sse_handler(request: httpx.Request) -> httpx.Response:
        seen_sse_auth.append(
            (
                request.headers.get("authorization", ""),
                request.headers.get("chatgpt-account-id", ""),
            )
        )
        if request.headers.get("authorization") == f"Bearer {stale_jwt}":
            return httpx.Response(401, json={"error": "token_expired"})
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                b'data: {"model":"gpt-6-luna","usage":{"input_tokens":50,"output_tokens":12}}\n\n'
                b"data: [DONE]\n\n"
            ),
        )

    llm_http = httpx.AsyncClient(transport=httpx.MockTransport(_llm_sse_handler))
    llm = LlmProxyService(
        endpoints={"openai_codex": ep},
        secret_store=secrets,
        http_client=llm_http,
        oauth_refresher=cred_mgr,
    )
    tokens = ShiftTokenRegistry(clock=clock)
    tok = tokens.mint(
        ShiftPrincipal(
            "inst-1",
            "ceo",
            "sh-sse",
            1,
            expires_at_ns=clock.now + 60_000_000_000,
            profile_ref="ceo",
        )
    )
    repo = LocalGitRepoStore(tmp_path / "repo_sse.git")
    app = create_sandbox_proxy_app(
        SandboxProxyDeps(
            tokens=tokens,
            dispatcher=_NoopActionDispatcher(),
            bare_repo_path=repo.bare_repo_path,
            repo_write_lock=threading.Lock(),
            llm_proxy=llm,
        )
    )
    sse_resp = TestClient(app).post(
        "/v1/llm/openai_codex/responses",
        headers={"Authorization": f"Bearer {tok}", "Accept": "text/event-stream"},
        json={"model": "gpt-6-luna"},
    )
    assert sse_resp.status_code == 200
    assert "text/event-stream" in sse_resp.headers.get("content-type", "")
    assert b"data: [DONE]" in sse_resp.content
    assert seen_sse_auth == [
        (f"Bearer {stale_jwt}", "acct-codex-99"),
        (f"Bearer {fresh_jwt}", "acct-codex-99"),
    ]
    flushed = llm.flush_shift_usage("sh-sse")
    assert len(flushed) == 1 and flushed[0].input_tokens == 50 and flushed[0].output_tokens == 12

    cfg = RuntimeConfig(
        execution_profiles={
            "default": ExecutionProfileConfig(
                provider="anthropic_claude",
                model="claude-default",
                auth_mode="api_key",
                secret_ref="file:anth_api_key",
            ),
            "ceo": ExecutionProfileConfig(
                provider="anthropic_claude",
                model="claude-ceo",
                auth_mode="subscription_oauth",
                secret_ref="file:anth_ceo_oauth",
            ),
        }
    )
    ep_ceo = resolve_llm_endpoint(cfg, "anthropic_claude", profile_ref="ceo")
    ep_def = resolve_llm_endpoint(cfg, "anthropic_claude", profile_ref="default")
    assert ep_ceo is not None and ep_ceo.secret_ref == "file:anth_ceo_oauth"
    assert ep_ceo.auth_header == "Authorization" and ep_ceo.auth_prefix == "Bearer "
    assert ep_def is not None and ep_def.secret_ref == "file:anth_api_key"
    assert ep_def.auth_header == "x-api-key"
    await oauth_client.aclose()
    await llm_http.aclose()


# ---------------------------------------------------------------------------
# REQ-CW1-05: Startup Outbox Reconcile, Backoff, Bounded Sessions, WAL & Compose
# ---------------------------------------------------------------------------


class _ReconcilableAdapter(_StubAdapter):
    async def reconcile(
        self,
        config: Any,
        idempotency_key: str,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> ReconcileOutcome:
        _ = (config, http, auth)
        return ReconcileConfirmedSucceeded(
            external_ref_id=f"ext-{idempotency_key}", data={"settled": True}
        )


@pytest.mark.asyncio
async def test_cw1_05_startup_outbox_reconciliation(tmp_path: pathlib.Path) -> None:
    """REQ-CW1-05: Startup reconciles crashed pending outbox rows or marks outcome_unknown."""
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    try:
        clock = _FakeClock(10_000)
        transport = _CaptureTransport()
        secrets = FileSecretStore(tmp_path / "secrets")
        connectors = ConnectorService(
            state=state,
            secrets=secrets,
            transport=transport,
            adapters={
                "reconcilable": _ReconcilableAdapter("reconcilable"),
                "plain": _StubAdapter("plain"),
            },
            hooks=ConnectorServiceHooks(clock=clock),
        )
        c1 = connectors.register_connector(
            RegisterConnectorInput("broker", "reconcilable", {}, ledger_authority="none")
        )
        c2 = connectors.register_connector(
            RegisterConnectorInput("webhook", "plain", {}, ledger_authority="none")
        )
        with state.begin_write() as uow:
            uow.connectors.prepare_outbox(
                ConnectorOutboxRecord(
                    "obx-rec",
                    "idem-rec",
                    "h1",
                    c1.connector_id,
                    "submit",
                    "agent:ceo",
                    "pending",
                    1,
                    "{}",
                    100,
                    100,
                )
            )
            uow.connectors.prepare_outbox(
                ConnectorOutboxRecord(
                    "obx-unk",
                    "idem-unk",
                    "h2",
                    c2.connector_id,
                    "fire",
                    "agent:ceo",
                    "pending",
                    1,
                    "{}",
                    100,
                    100,
                )
            )
            uow.commit()

        report = await connectors.reconcile_pending_on_startup()
        assert (report.checked, report.reconciled, report.transitioned_unknown) == (2, 1, 1)
        with state.begin_read() as ro:
            r1 = ro.connectors.get_outbox("obx-rec")
            r2 = ro.connectors.get_outbox("obx-unk")
            assert (
                r1 is not None and r1.state == "succeeded" and r1.external_ref_id == "ext-idem-rec"
            )
            assert r2 is not None and r2.state == "outcome_unknown"
            assert r2.error_code == "crashed_in_flight"
        unk_events = [e for e in transport.events if e.topic == "connector.webhook.outcome_unknown"]
        assert len(unk_events) == 1
    finally:
        state.close()


@pytest.mark.asyncio
async def test_cw1_05_error_backoff_bounded_sessions_wal_and_compose(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-CW1-05: Error-class backoff, bounded JsonlSessionStore, WAL checkpoint & Compose."""
    item = InboxItemRecord("i-1", "ceo", "e-1", "work.assigned", "{}", 0, "running", 1, 1, 1, 1)
    for perm in (
        "thrashing_detected",
        "policy_denied",
        "validation_failed",
        "llm_auth_permanent",
    ):
        disp = compute_settlement_disposition(
            (item,), shift_status="failed", finished_ns=1_000, max_inbox_attempts=5, error_code=perm
        )
        assert disp.final_inbox_state == "dead_letter"

    for transient in ("prepare_failed", "shift_timeout", "exec_transport_error", "llm_429"):
        t_disp = compute_settlement_disposition(
            (item,),
            shift_status="failed",
            finished_ns=1_000,
            max_inbox_attempts=5,
            error_code=transient,
        )
        assert t_disp.final_inbox_state == "queued"

    assert [retry_backoff_seconds(i) for i in range(1, 7)] == [15, 60, 300, 900, 1800, 1800]
    trans = compute_settlement_disposition(
        (item,),
        shift_status="failed",
        finished_ns=1_000,
        max_inbox_attempts=5,
        error_code="llm_429",
    )
    assert trans.final_inbox_state == "queued"
    assert trans.next_attempt_at_ns == 1_000 + 15 * 1_000_000_000

    store = JsonlSessionStore(tmp_path / "sessions_data", max_files=5)
    for idx in range(12):
        store.append(
            "ceo", SessionRecord(f"sh-{idx:02d}", "ceo", 1_000 + idx, "shift_end", {"idx": idx})
        )
    sess_dir = tmp_path / "sessions_data" / "state" / "agents" / "ceo" / "sessions"
    assert sorted(p.name for p in sess_dir.glob("*.jsonl")) == [
        f"sh-{idx:02d}.jsonl" for idx in range(7, 12)
    ]
    assert [r.shift_id for r in store.read_recent("ceo", limit=3)] == ["sh-09", "sh-10", "sh-11"]

    state = SqlStateStore.from_data_dir(tmp_path / "wal_db")
    try:
        ckpt = state.checkpoint_wal()
        assert ckpt is not None and len(ckpt) == 3

        @dataclass
        class _DummyTimers:
            async def tick(self) -> int:
                return 0

        @dataclass
        class _DummyDispatcher:
            async def reclaim_expired_shifts(self) -> list[str]:
                return []

        clock = _FakeClock(20_000_000_000)
        ckpt_calls: list[int] = []
        orch = ControlPlaneOrchestrator(
            OrchestratorDeps(
                state=state,
                config_provider=RuntimeConfig,
                events=_CaptureTransport(),
                event_router=None,  # type: ignore[arg-type]
                timers=_DummyTimers(),  # type: ignore[arg-type]
                dispatcher=_DummyDispatcher(),  # type: ignore[arg-type]
                gateway=None,  # type: ignore[arg-type]
                checkpoint_state=lambda: ckpt_calls.append(1),
                clock=clock,
                checkpoint_interval_seconds=10.0,
            )
        )
        await orch.tick_once()
        assert len(ckpt_calls) == 1
    finally:
        state.close()

    compose_txt = (REPO_ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")
    assert "driver: json-file" in compose_txt
    assert 'max-size: "10m"' in compose_txt and 'max-file: "5"' in compose_txt


@pytest.mark.asyncio
async def test_cw1_04_in_flight_board_rotation_fences_stale_oauth_refresh(
    tmp_path: pathlib.Path,
) -> None:
    """In-flight refresh MUST NOT overwrite a newer Board rotation or recreate a deleted secret."""
    now_s = 1_700_000_000
    clock = _FakeClock(now_s * 1_000_000_000)
    secrets = FileSecretStore(tmp_path / "secrets")
    _stale_jwt, fresh_jwt, initial_json = _make_codex_auth_bundle(now_s)
    board_jwt = _make_jwt({"exp": now_s + 9999, "client_id": "app_custom_cid"})
    board_json = json.dumps({"tokens": {"access_token": board_jwt, "refresh_token": "rt-board"}})
    secret_ref = secrets.put_secret("openai_codex_oauth", initial_json)

    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_oauth(_req: httpx.Request) -> httpx.Response:
        started.set()
        await release.wait()
        return httpx.Response(
            200,
            json={
                "access_token": fresh_jwt,
                "refresh_token": "rt-stale-winner",
                "expires_in": 7200,
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(_slow_oauth))
    cred_mgr = LlmCredentialManager(secrets, http_client=client, clock=clock)
    ep = ProviderEndpoint(
        provider="openai_codex",
        upstream_base_url="https://chatgpt.com/backend-api/codex",
        secret_ref=secret_ref,
        oauth=LlmOAuthConfig(token_url="https://auth.openai.test/oauth/token", body_format="json"),
    )

    task = asyncio.create_task(cred_mgr.refresh_after_401(ep, failed_secret=initial_json))
    await started.wait()
    # Board rotates secret while refresh is in flight
    secrets.put_secret("openai_codex_oauth", board_json)
    cred_mgr.invalidate("openai_codex_oauth")
    release.set()
    returned = await task
    assert returned == board_json
    assert secrets.resolve_secret(secret_ref).reveal() == board_json
    await client.aclose()


@pytest.mark.asyncio
async def test_cw1_04_nested_envelope_expiry_and_standard_oauth2_refresh(
    tmp_path: pathlib.Path,
) -> None:
    """Nested Codex expires_at_ns and nested StandardOAuth2 tokens MUST update on refresh."""
    now_s = 1_700_000_000
    clock = _FakeClock(now_s * 1_000_000_000)
    secrets = FileSecretStore(tmp_path / "secrets")
    stale_jwt, fresh_jwt, _ = _make_codex_auth_bundle(now_s)
    codex_with_stale_exp = json.dumps(
        {
            "expires_at_ns": (now_s + 10) * 1_000_000_000,
            "tokens": {"access_token": stale_jwt, "refresh_token": "rt-old"},
        }
    )
    codex_ref = secrets.put_secret("codex_nested", codex_with_stale_exp)
    std_nested = json.dumps({"tokens": {"access_token": "old-tok", "refresh_token": "rt-std-1"}})
    std_ref = secrets.put_secret("std_nested", std_nested)
    calls = 0

    async def _handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={"access_token": fresh_jwt, "refresh_token": "rt-new", "expires_in": 7200},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    mgr = LlmCredentialManager(secrets, http_client=client, clock=clock)
    codex_ep = ProviderEndpoint(
        provider="openai_codex",
        upstream_base_url="https://chatgpt.com/backend-api/codex",
        secret_ref=codex_ref,
        oauth=LlmOAuthConfig(token_url="https://auth.openai.test/oauth/token", body_format="json"),
    )
    first = await mgr.resolve_credential(codex_ep)
    second = await mgr.resolve_credential(codex_ep)
    assert first == second and calls == 1  # updated expires_at_ns prevents proactive refresh loop
    assert json.loads(first)["expires_at_ns"] == (now_s + 7200) * 1_000_000_000

    std_ep = ProviderEndpoint(
        provider="google_gemini",
        upstream_base_url="https://generativelanguage.googleapis.com",
        secret_ref=std_ref,
        oauth=LlmOAuthConfig(token_url="https://oauth2.test/token", body_format="form"),
    )
    refreshed_std = await mgr.refresh_after_401(std_ep, failed_secret=std_nested)
    assert refreshed_std is not None
    parsed_std = json.loads(refreshed_std)
    assert parsed_std["tokens"]["access_token"] == fresh_jwt
    assert parsed_std["tokens"]["refresh_token"] == "rt-new"
    await client.aclose()


@pytest.mark.asyncio
async def test_cw1_05_startup_outbox_drains_older_pending_behind_many_unknowns(
    tmp_path: pathlib.Path,
) -> None:
    """Older crashed pending rows MUST NOT be starved behind newer outcome_unknown rows."""
    state = SqlStateStore.from_data_dir(tmp_path / "db_starve")
    try:
        clock = _FakeClock(10_000)
        transport = _CaptureTransport()
        secrets = FileSecretStore(tmp_path / "secrets")
        connectors = ConnectorService(
            state=state,
            secrets=secrets,
            transport=transport,
            adapters={"plain": _StubAdapter("plain")},
            hooks=ConnectorServiceHooks(clock=clock),
        )
        conn = connectors.register_connector(
            RegisterConnectorInput("webhook", "plain", {}, ledger_authority="none")
        )
        with state.begin_write() as uow:
            uow.connectors.prepare_outbox(
                ConnectorOutboxRecord(
                    "obx-old-pending",
                    "idem-old",
                    "h0",
                    conn.connector_id,
                    "fire",
                    "agent:ceo",
                    "pending",
                    1,
                    "{}",
                    10,
                    10,
                )
            )
            for idx in range(205):
                uow.connectors.prepare_outbox(
                    ConnectorOutboxRecord(
                        f"obx-unk-{idx:03d}",
                        f"idem-u-{idx:03d}",
                        f"hu{idx}",
                        conn.connector_id,
                        "fire",
                        "agent:ceo",
                        "outcome_unknown",
                        1,
                        "{}",
                        100 + idx,
                        100 + idx,
                    )
                )
            uow.commit()

        report = await connectors.reconcile_pending_on_startup()
        assert report.transitioned_unknown == 1
        with state.begin_read() as ro:
            old = ro.connectors.get_outbox("obx-old-pending")
            assert old is not None and old.state == "outcome_unknown"
            assert old.error_code == "crashed_in_flight"
    finally:
        state.close()
