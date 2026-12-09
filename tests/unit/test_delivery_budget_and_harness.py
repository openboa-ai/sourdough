"""Tests for Delivery Budget, artifacts (#21), retry_class, O(1) prompt & harness."""

from __future__ import annotations

import http.server
import json
import os
import pathlib
import socket
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import pytest
import sqlalchemy as sa
import uvicorn
from alembic import command
from alembic.config import Config as AlembicConfig
from pydantic import BaseModel
from starlette.testclient import TestClient
from tests.fakes.events import FakeEventTransport
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.agent.runner import AgentShiftRunner, GitPullResult, GitPushResult
from sourdough.agent.sessions import JsonlSessionStore
from sourdough.agent.state_dir import render_layer1_system_md, render_shift_prompt
from sourdough.company import (
    ActionGateway,
    AgentService,
    AgentServiceHooks,
    ArtifactService,
    AuditService,
    CompanyDeliveryBudget,
    CompanyDispatcher,
    ConnectorService,
    ConnectorServiceHooks,
    CoreCatalogDeps,
    DispatcherHooks,
    OperationalPauseService,
    PolicyService,
    PolicyServiceHooks,
    RegisterConnectorInput,
    TimerScheduler,
    WorkBoardService,
    apply_delivery_budget,
    build_core_action_catalog,
    build_portable_export,
    pack_error_envelope,
)
from sourdough.company.dispatch.context_vm import (
    SessionLifecycleTracker,
    build_rollover_handoff_md,
)
from sourdough.company.governance import HireAgentInput
from sourdough.foundation.config import ConfigManager, ExecutionProfileConfig
from sourdough.foundation.contracts.connector import (
    ActionInvokeRequest,
    AuthContext,
    ConnectorActionSpec,
    ConnectorCapabilities,
    ConnectorViewSpec,
    HealthStatus,
    HttpClient,
    InvokeFailed,
    InvokeOutcome,
    InvokeSucceeded,
    InvokeUnknown,
    NormalizedInboundEvent,
    RawWebhookRequest,
    ReconcileOutcome,
    ReconcileUnsupported,
)
from sourdough.foundation.contracts.execution import (
    ShiftExecutionInput,
    ShiftExecutionResult,
    ShiftReceipt,
)
from sourdough.foundation.contracts.proxy import (
    ActionCallRequest,
    ShiftPrincipal,
)
from sourdough.foundation.contracts.sandbox import (
    ExecRequest,
    ExecResult,
    ReconcileReport,
    RepoMountSpec,
    SandboxCapabilities,
    SandboxHandle,
    SandboxPolicy,
    SandboxSpec,
)
from sourdough.foundation.contracts.secrets import MaskedSecret
from sourdough.foundation.contracts.state_models import (
    ArtifactRecord,
    PolicyStatementRecord,
    ShiftRecord,
)
from sourdough.foundation.deadline import Deadline
from sourdough.foundation.errors import (
    CircuitBreakerOpenError,
    ErrorCode,
    ExternalTransportError,
    NotFoundError,
    OutcomeUnknownError,
    PausedError,
    PolicyDeniedError,
    PreconditionFailedError,
    RateLimitedError,
    ShiftFencedError,
    SourdoughError,
    ThrashingDetectedError,
    UnauthorizedError,
    ValidationFailedError,
    VersionConflictError,
    teaching_refusal,
)
from sourdough.foundation.scrubbing import REDACTED_SENTINEL
from sourdough.foundation.storage import CORE_METADATA, SqlStateStore
from sourdough.runtime.proxy import (
    SandboxProxyDeps,
    ShiftTokenRegistry,
    create_sandbox_proxy_app,
)
from sourdough.runtime.repos import LocalGitRepoStore
from sourdough.runtime.sandbox import DockerSandboxRuntime, OpenShellSandboxRuntime
from sourdough.sdk.client import ActionClientError, SourdoughClient


class _FakeClock:
    def __init__(self, now_ns: int = 1_000_000_000_000) -> None:
        self._now_ns = now_ns

    def now_ns(self) -> int:
        return self._now_ns

    def advance_seconds(self, seconds: int) -> None:
        self._now_ns += seconds * 1_000_000_000


class _MemorySecrets:
    store_name = "memory"

    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    def is_available(self) -> tuple[bool, str | None]:
        return True, None

    def has_secret(self, secret_ref: str) -> bool:
        return secret_ref in self._data

    def resolve_secret(self, secret_ref: str) -> MaskedSecret:
        return MaskedSecret(self._data[secret_ref])

    def put_secret(self, key: str, secret: str) -> str:
        self._data[key] = secret
        return key

    def delete_secret(self, key: str) -> bool:
        return self._data.pop(key, None) is not None


class _EmptyConfig(BaseModel):
    pass


class _StubConnectorAdapter:
    adapter_type = "stub_big"
    capabilities = ConnectorCapabilities(
        supports_outbound=True,
        supports_views=True,
        requires_explicit_read_only_policy=False,
    )

    def __init__(
        self,
        *,
        read_payload: Mapping[str, Any] | None = None,
        write_payload: Mapping[str, Any] | None = None,
        fail_mode: str | None = None,
        extra_actions: int = 0,
    ) -> None:
        self._read_payload = dict(read_payload or {"ok": True})
        self._write_payload = dict(write_payload or {"committed_id": "ext-1"})
        self._fail_mode = fail_mode
        self._extra_actions = extra_actions

    def config_schema(self) -> type[BaseModel]:
        return _EmptyConfig

    def oauth_config(self, config: BaseModel | None = None) -> None:
        del config
        return

    def list_views(self, config: BaseModel | None = None) -> Sequence[ConnectorViewSpec]:
        del config
        return (ConnectorViewSpec(view_id="items", title="Items", layout="table"),)

    def static_actions(self, config: BaseModel) -> Sequence[ConnectorActionSpec]:
        del config
        specs = [
            ConnectorActionSpec(
                name="big_read",
                summary="Read large payload",
                input_schema={"type": "object", "properties": {}},
                read_only_hint=True,
                destructive_hint=False,
            ),
            ConnectorActionSpec(
                name="big_write",
                summary="Commit large mutation",
                input_schema={"type": "object", "properties": {}},
                read_only_hint=False,
                destructive_hint=True,
            ),
        ]
        specs.extend(
            ConnectorActionSpec(
                name=f"op_{idx:02d}",
                summary=f"Extra op {idx}",
                input_schema={"type": "object", "properties": {}},
                read_only_hint=True,
                destructive_hint=False,
            )
            for idx in range(self._extra_actions)
        )
        return specs

    async def health_check(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> HealthStatus:
        del config, http, auth
        return HealthStatus(ok=True)

    async def list_actions(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> Sequence[ConnectorActionSpec]:
        del http, auth
        return self.static_actions(config)

    async def invoke(
        self,
        config: BaseModel,
        request: ActionInvokeRequest,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> InvokeOutcome:
        del config, http, auth
        if self._fail_mode == "rate_limit":
            return InvokeFailed(error_code="rate_limited", message="Upstream throttled")
        if self._fail_mode == "unknown":
            return InvokeUnknown(message="Upstream dropped TCP connection")
        if self._fail_mode == "failed":
            return InvokeFailed(error_code="upstream_500", message="Remote failure")
        if request.action_name == "big_write":
            return InvokeSucceeded(data=self._write_payload, external_ref_id="ext-commit-1")
        return InvokeSucceeded(data=self._read_payload)

    async def reconcile(
        self,
        config: BaseModel,
        idempotency_key: str,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> ReconcileOutcome:
        del config, idempotency_key, http, auth
        return ReconcileUnsupported()

    async def parse_webhook(
        self,
        config: BaseModel,
        raw_request: RawWebhookRequest,
        *,
        webhook_auth: AuthContext | None,
    ) -> Sequence[NormalizedInboundEvent]:
        del config, raw_request, webhook_auth
        return ()

    async def fetch_view(
        self,
        config: BaseModel,
        view_id: str,
        params: Mapping[str, Any],
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> Mapping[str, Any]:
        del config, view_id, params, http, auth
        if self._fail_mode == "view_error":
            raise PreconditionFailedError("Upstream view unavailable")
        return self._read_payload


def _sample_shift_input(
    *,
    authorized_actions: tuple[str, ...] = (),
    deferred_context_md: str = "",
    run_token: str = "",
    shift_timeout_seconds: float = 30.0,
    finalize_timeout_seconds: float = 10.0,
) -> ShiftExecutionInput:
    return ShiftExecutionInput(
        instance_id="inst-test",
        shift_id="sh-1",
        agent_id="ceo",
        name="Kai",
        role="Executive Lead",
        fencing_token=1,
        adapter="acp",
        provider="openai_codex",
        model="gpt-6-luna",
        reasoning_effort="low",
        mission="Deliver charter cleanly.",
        sandbox_image="sourdough-agent:dev",
        sandbox_policy=SandboxPolicy(),
        repo_mount=RepoMountSpec(
            agent_dir="agents/ceo", proxy_url="http://127.0.0.1:8000/v1/git/repo.git"
        ),
        gateway_url="http://127.0.0.1:8000",
        shift_token="tok-1",
        triggers=(),
        authorized_actions=authorized_actions,
        deferred_context_md=deferred_context_md,
        run_token=run_token,
        shift_timeout_seconds=shift_timeout_seconds,
        finalize_timeout_seconds=finalize_timeout_seconds,
    )


# ---------------------------------------------------------------------------
# 1. Core Table #21 (artifacts), Alembic 0009, ArtifactService & Owner Isolation
# ---------------------------------------------------------------------------


def test_alembic_0009_artifacts_upgrade_downgrade(tmp_path: pathlib.Path) -> None:
    assert len(CORE_METADATA.tables) == 22
    assert "artifacts" in CORE_METADATA.tables
    assert "approval_requests" in CORE_METADATA.tables
    assert "operational_signals" in CORE_METADATA.tables

    db_path = tmp_path / "mig0009.sqlite"
    alembic_dir = (
        pathlib.Path(__file__).resolve().parents[2]
        / "src"
        / "sourdough"
        / "foundation"
        / "storage"
        / "alembic"
    )
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(alembic_dir))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    command.upgrade(cfg, "head")
    eng = sa.create_engine(f"sqlite:///{db_path}")
    try:
        assert "artifacts" in sa.inspect(eng).get_table_names()
        command.downgrade(cfg, "0008_durability_columns")
        assert "artifacts" not in sa.inspect(eng).get_table_names()

        command.upgrade(cfg, "head")
        insp = sa.inspect(eng)
        assert "artifacts" in insp.get_table_names()
        idx_names = {idx["name"] for idx in insp.get_indexes("artifacts")}
        assert {
            "idx_artifacts_kind_created",
            "idx_artifacts_work",
            "idx_artifacts_shift",
            "idx_artifacts_sha256",
        } <= idx_names

        # Idempotent re-upgrade when artifacts already exists.
        command.stamp(cfg, "0008_durability_columns")
        command.upgrade(cfg, "head")
        assert "artifacts" in sa.inspect(eng).get_table_names()
    finally:
        eng.dispose()


def test_artifact_service_content_addressing_paging_and_owner_isolation(
    tmp_path: pathlib.Path,
) -> None:
    import base64

    clock = _FakeClock(10_000_000_000_000)
    data_dir = tmp_path / "data"
    state = SqlStateStore.from_data_dir(data_dir)
    try:
        svc = ArtifactService(
            state=state,
            data_dir=data_dir,
            max_blob_bytes=4096,
            company_quota_bytes=6000,
            clock=clock,
        )
        with pytest.raises(PreconditionFailedError, match="per-file cap"):
            svc.store_blob(b"x" * 5000, kind="blob", title="too big", created_by="agent:a1")

        payload = ("hello-utf8-emoji-🚀-" * 160).encode("utf-8")
        art1 = svc.store_blob(
            payload,
            kind="delivery_spill",
            title="spill-1",
            media_type="text/plain",
            created_by="agent:a1",
            metadata={"provenance": {"trust": "untrusted_external", "source": "connector:github"}},
        )
        art2 = svc.store_blob(
            payload, kind="report", title="shared-report", media_type="text/plain", created_by="a2"
        )
        assert art1.artifact_id != art2.artifact_id
        assert art1.sha256 == art2.sha256
        blob_path = svc.blob_path_for(art1.sha256)
        assert blob_path.is_file() and (blob_path.stat().st_mode & 0o777) == 0o600

        chunk_owner = svc.read_artifact_chunk(
            art1.artifact_id, actor_id="agent:a1", is_board=False, offset_bytes=0, max_bytes=120
        )
        assert chunk_owner["provenance"] == {
            "trust": "untrusted_external",
            "source": "connector:github",
        }
        assert chunk_owner["has_more"] is True
        chunk_board = svc.read_artifact_chunk(
            art1.artifact_id, actor_id="board:owner", is_board=True, offset_bytes=0, max_bytes=120
        )
        assert chunk_board["content"] == chunk_owner["content"]
        with pytest.raises(PolicyDeniedError):
            svc.read_artifact_chunk(
                art1.artifact_id, actor_id="agent:a2", is_board=False, offset_bytes=0, max_bytes=120
            )

        rebuilt: list[bytes] = []
        offset = 0
        while True:
            page = svc.read_artifact_chunk(
                art1.artifact_id,
                actor_id="agent:a1",
                is_board=False,
                offset_bytes=offset,
                max_bytes=101,
            )
            assert page["encoding"] == "utf-8"
            rebuilt.append(page["content"].encode("utf-8"))
            if not page["has_more"]:
                break
            offset = int(page["next_offset_bytes"])
        assert b"".join(rebuilt) == payload

        raw_bin = bytes(range(256)) * 4
        art_bin = svc.store_blob(
            raw_bin,
            kind="blob",
            title="bin",
            media_type="application/octet-stream",
            created_by="a1",
        )
        bin_page = svc.read_artifact_chunk(
            art_bin.artifact_id, actor_id="agent:a2", is_board=False, offset_bytes=0, max_bytes=4096
        )
        assert bin_page["encoding"] == "base64"
        assert base64.b64decode(bin_page["content"]) == raw_bin
    finally:
        state.close()


def test_artifact_service_ttl_sweep_quota_nofollow_and_export_exclusion(
    tmp_path: pathlib.Path,
) -> None:
    clock = _FakeClock(10_000_000_000_000)
    data_dir = tmp_path / "data_ttl"
    state = SqlStateStore.from_data_dir(data_dir)
    try:
        svc = ArtifactService(
            state=state,
            data_dir=data_dir,
            max_blob_bytes=4096,
            company_quota_bytes=5500,
            clock=clock,
        )
        payload = b"R" * 3500
        art1 = svc.store_blob(
            payload, kind="delivery_spill", title="spill-1", created_by="agent:a1"
        )
        art2 = svc.store_blob(payload, kind="report", title="shared-report", created_by="agent:a2")
        blob_path = svc.blob_path_for(art1.sha256)

        # TTL sweep deletes expired delivery_spill row, KEEPS blob still referenced by art2.
        clock.advance_seconds(8 * 86400)
        assert svc.sweep_expired_spills(ttl_seconds=7 * 86400) == 1
        assert svc.get_artifact(art1.artifact_id) is None
        assert svc.get_artifact(art2.artifact_id) is not None
        assert blob_path.exists()

        # Unreferenced expired spill IS unlinked on disk AND frees quota for new blobs.
        art_exp = svc.store_blob(
            b"z" * 1500, kind="delivery_spill", title="exp", created_by="agent:a1"
        )
        exp_path = svc.blob_path_for(art_exp.sha256)
        assert exp_path.exists()
        clock.advance_seconds(8 * 86400)
        art_after_sweep = svc.store_blob(
            b"q" * 1000, kind="blob", title="after-sweep", created_by="agent:a1"
        )
        assert not exp_path.exists()
        assert svc.blob_path_for(art_after_sweep.sha256).exists()

        with pytest.raises(PreconditionFailedError, match="quota exceeded"):
            svc.store_blob(b"w" * 2000, kind="blob", title="over-quota", created_by="agent:a1")

        if hasattr(os, "O_NOFOLLOW"):
            sym_digest = "a" * 64
            sym_path = svc.blob_path_for(sym_digest)
            sym_path.parent.mkdir(parents=True, exist_ok=True)
            target = tmp_path / "outside.txt"
            target.write_text("secret", encoding="utf-8")
            sym_path.symlink_to(target)
            with state.begin_write() as uow:
                uow.artifacts.insert(
                    ArtifactRecord(
                        artifact_id="art_symlink_test",
                        kind="blob",
                        title="sym",
                        uri=f"artifact://{sym_digest}",
                        sha256=sym_digest,
                        media_type="text/plain",
                        byte_size=6,
                        created_by="agent:a1",
                        created_at_ns=clock.now_ns(),
                    )
                )
                uow.commit()
            with pytest.raises(PreconditionFailedError, match="unsafe artifact blob"):
                svc.read_artifact_chunk("art_symlink_test", actor_id="agent:a1", is_board=False)

        repo = LocalGitRepoStore(tmp_path / "repo.git")
        repo.ensure_repo(initial_files={"CHARTER.md": b"# Charter\n"})
        exported = build_portable_export(state=state, repo=repo, clock=clock)
        assert "artifacts" not in exported["team"]
        assert not any("artifacts/" in p for p in exported["repo_files_b64"])
    finally:
        state.close()


# ---------------------------------------------------------------------------
# 2. Non-Refusing :8000 Delivery Budget (>32 KiB & >4 MiB), OverflowRecovery & Provenance
# ---------------------------------------------------------------------------


def _build_gateway_harness(
    tmp_path: pathlib.Path,
    *,
    adapter: _StubConnectorAdapter,
    budget_bytes: int = 32 * 1024,
) -> tuple[SqlStateStore, ActionGateway, ArtifactService, ShiftTokenRegistry, TestClient]:
    data_dir = tmp_path / "data"
    cfg_mgr = ConfigManager(data_dir / "config.json", environ={})
    state = SqlStateStore.from_data_dir(data_dir)
    repo = LocalGitRepoStore(data_dir / "repo.git")
    repo.ensure_repo(initial_files={"CHARTER.md": b"# Charter\n"})
    transport = FakeEventTransport()
    audit = AuditService(state)
    pause = OperationalPauseService()
    policies = PolicyService(
        state=state,
        config_provider=cfg_mgr.current_config,
        hooks=PolicyServiceHooks(audit=audit),
    )
    agents = AgentService(
        state=state,
        config_provider=cfg_mgr.current_config,
        hooks=AgentServiceHooks(repo=repo, audit=audit),
    )
    work_board = WorkBoardService(state=state, transport=transport)
    timers = TimerScheduler(state=state, transport=transport, pause_guard=pause)
    artifacts = ArtifactService(state=state, data_dir=data_dir)
    connectors = ConnectorService(
        state=state,
        secrets=_MemorySecrets(),
        transport=transport,
        adapters={"stub_big": adapter},
        hooks=ConnectorServiceHooks(audit=audit, pause_guard=pause, policies=policies),
    )
    connectors.register_connector(
        RegisterConnectorInput(
            name="ext_svc",
            adapter_type="stub_big",
            ledger_authority="none",
            config={},
            call_policy={"action_policies": {"big_write": {"effect_class": "internal_write"}}},
        )
    )
    pol = policies.upsert_policy(
        name="all-worker",
        description="Worker grant",
        statements=[
            PolicyStatementRecord("s1", "", "allow", "artifact.read"),
            PolicyStatementRecord("s2", "", "allow", "work.*"),
            PolicyStatementRecord("s3", "", "allow", "connector.*"),
        ],
        actor_id="board:owner",
    )
    agents.hire(
        HireAgentInput(
            agent_id="worker",
            name="Worker",
            mission="Test spills",
            execution_profile_ref="default",
            actor_id="board:owner",
            grant_policy_ids=(pol.policy_id,),
            boundary_policy_ids=(pol.policy_id,),
        )
    )
    agents.hire(
        HireAgentInput(
            agent_id="peer",
            name="Peer",
            mission="Peer isolation check",
            execution_profile_ref="default",
            actor_id="board:owner",
            grant_policy_ids=(pol.policy_id,),
            boundary_policy_ids=(pol.policy_id,),
        )
    )
    with state.begin_write() as uow:
        for sid, aid in (("sh-w1", "worker"), ("sh-p1", "peer"), ("sh-e1", "worker")):
            uow.scheduler.insert_shift(
                ShiftRecord(
                    shift_id=sid,
                    agent_id=aid,
                    fencing_token=1,
                    execution_profile_snapshot_json="{}",
                    status="running",
                    started_at_ns=1_000,
                )
            )
        uow.commit()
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
            artifacts=artifacts,
        )
    )
    gateway = ActionGateway(
        catalog=catalog,
        policies=policies,
        pause=pause,
        connector_bridge=connectors,
    )
    tokens = ShiftTokenRegistry()
    app = create_sandbox_proxy_app(
        SandboxProxyDeps(
            tokens=tokens,
            dispatcher=gateway,
            bare_repo_path=data_dir / "repo.git",
            repo_write_lock=threading.Lock(),
            pause_guard=pause,
            delivery_budget=CompanyDeliveryBudget(artifacts=artifacts, budget_bytes=budget_bytes),
        )
    )
    return state, gateway, artifacts, tokens, TestClient(app, base_url="http://127.0.0.1:8000")


def test_delivery_budget_spills_4mib_connector_and_committed_write_with_scrubbing(
    tmp_path: pathlib.Path,
) -> None:
    secret_val = "sk-live-secretvalue1234567890abcdef"
    big_4_5mib = {
        "rows": ["A" * 4096 for _ in range(1150)],  # ~4.7 MiB > 4 MiB!
        "api_key": secret_val,
    }
    big_write_40k = {"receipt_blob": "B" * 45_000, "token": secret_val}
    adapter = _StubConnectorAdapter(read_payload=big_4_5mib, write_payload=big_write_40k)
    state, _gw, artifacts, tokens, cli = _build_gateway_harness(tmp_path, adapter=adapter)
    try:
        tok_worker = tokens.mint(
            ShiftPrincipal("inst-1", "worker", "sh-w1", 1, expires_at_ns=10**20)
        )
        tok_peer = tokens.mint(ShiftPrincipal("inst-1", "peer", "sh-p1", 1, expires_at_ns=10**20))
        hdr_w = {"Authorization": f"Bearer {tok_worker}"}
        hdr_p = {"Authorization": f"Bearer {tok_peer}"}

        resp_ro = cli.post(
            "/v1/actions/call",
            headers=hdr_w,
            json={"action": "connector.ext_svc.big_read", "args": {}},
        )
        assert resp_ro.status_code == 200 and len(resp_ro.content) <= 32 * 1024
        body_ro = resp_ro.json()
        assert body_ro["ok"] is True and body_ro["meta"]["truncated"] is True
        expected_prov = {"trust": "untrusted_external", "source": "connector:ext_svc"}
        assert body_ro["meta"]["provenance"] == expected_prov
        delivery_ro = body_ro["data"]["delivery"]
        assert delivery_ro["overflow_recovery"] == "retained"
        assert delivery_ro["complete_bytes"] > 4 * 1024 * 1024
        assert delivery_ro["artifact_id"].startswith("art_") and secret_val not in resp_ro.text

        art_rec = artifacts.get_artifact(delivery_ro["artifact_id"])
        assert art_rec is not None
        disk_text = artifacts.blob_path_for(art_rec.sha256).read_text(encoding="utf-8")
        assert secret_val not in disk_text and REDACTED_SENTINEL in disk_text

        page_resp = cli.post(
            "/v1/actions/call",
            headers=hdr_w,
            json={
                "action": "artifact.read",
                "args": {
                    "artifact_id": delivery_ro["artifact_id"],
                    "offset_bytes": 0,
                    "max_bytes": 100_000,
                },
            },
        )
        assert page_resp.status_code == 200 and len(page_resp.content) <= 32 * 1024
        page_body = page_resp.json()
        assert page_body["meta"]["provenance"] == expected_prov
        assert page_body["data"]["returned_bytes"] <= 24576 and page_body["data"]["has_more"]
        assert secret_val not in page_resp.text

        deny_resp = cli.post(
            "/v1/actions/call",
            headers=hdr_p,
            json={"action": "artifact.read", "args": {"artifact_id": delivery_ro["artifact_id"]}},
        )
        assert deny_resp.status_code == 403 and deny_resp.json()["error"]["code"] == "policy_denied"

        resp_rw = cli.post(
            "/v1/actions/call",
            headers=hdr_w,
            json={
                "action": "connector.ext_svc.big_write",
                "args": {},
                "idempotency_key": "idem-big-write-1",
            },
        )
        assert resp_rw.status_code == 200 and len(resp_rw.content) <= 32 * 1024
        body_rw = resp_rw.json()
        assert body_rw["data"]["delivery"]["overflow_recovery"] == "committed"
        assert body_rw["meta"]["provenance"] == expected_prov
    finally:
        state.close()


def test_delivery_budget_spills_32kib_core_work_list_without_external_provenance(
    tmp_path: pathlib.Path,
) -> None:
    adapter = _StubConnectorAdapter()
    state, _gw, _artifacts, tokens, cli = _build_gateway_harness(tmp_path, adapter=adapter)
    try:
        tok_worker = tokens.mint(
            ShiftPrincipal("inst-1", "worker", "sh-w1", 1, expires_at_ns=10**20)
        )
        hdr_w = {"Authorization": f"Bearer {tok_worker}"}
        for idx in range(15):
            cr = cli.post(
                "/v1/actions/call",
                headers=hdr_w,
                json={
                    "action": "work.create",
                    "args": {"title": f"Big item {idx}", "description": "D" * 3500},
                },
            )
            assert cr.status_code == 200
        wl = cli.post(
            "/v1/actions/call",
            headers=hdr_w,
            json={"action": "work.list", "args": {"limit": 50, "concise": False}},
        )
        assert wl.status_code == 200 and len(wl.content) <= 32 * 1024
        wl_body = wl.json()
        assert wl_body["data"]["delivery"]["overflow_recovery"] == "retained"
        assert "provenance" not in wl_body["meta"]
        wl_art_id = wl_body["data"]["delivery"]["artifact_id"]
        wl_page = cli.post(
            "/v1/actions/call",
            headers=hdr_w,
            json={"action": "artifact.read", "args": {"artifact_id": wl_art_id}},
        )
        assert wl_page.status_code == 200
        assert "Big item 0" in wl_page.json()["data"]["content"]
    finally:
        state.close()


def test_delivery_budget_storage_cap_truncation_and_error_detail_smallest_first_packing(
    tmp_path: pathlib.Path,
) -> None:
    data_dir = tmp_path / "cap_data"
    state = SqlStateStore.from_data_dir(data_dir)
    try:
        artifacts = ArtifactService(
            state=state, data_dir=data_dir, max_blob_bytes=2048, company_quota_bytes=10_000
        )
        huge_env = {
            "ok": True,
            "action": "work.list",
            "data": {"blob": "X" * 5000},
            "meta": {"trace_id": "tr-cap"},
        }
        spilled = apply_delivery_budget(
            huge_env,
            mutating=False,
            artifacts=artifacts,
            actor_id="agent:ceo",
            shift_id=None,
            action="work.list",
            budget_bytes=1024,
        )
        assert len(json.dumps(spilled, separators=(",", ":")).encode("utf-8")) <= 1024
        assert spilled["data"]["delivery"]["truncated_at_storage_cap"] is True
        assert spilled["data"]["delivery"]["overflow_recovery"] == "retained"

        # Error envelope packing: smallest-first details, omitted_details, preserves core metadata.
        err_env = {
            "ok": False,
            "error": {
                "code": "validation_error",
                "message": "Invalid payload",
                "hint": "Check fields",
                "retry_class": "change_first",
                "retryable": False,
                "recovery": [{"action": "describe", "command": "sd describe work.create"}],
                "details": {
                    "huge_field": "Z" * 10_000,
                    "tiny": 1,
                    "medium": "M" * 40,
                },
            },
            "meta": {
                "trace_id": "tr-err",
                "provenance": {"trust": "untrusted_external", "source": "connector:github"},
            },
        }
        packed = pack_error_envelope(err_env, budget_bytes=512)
        assert len(json.dumps(packed, separators=(",", ":")).encode("utf-8")) <= 512
        assert packed["error"]["code"] == "validation_error"
        assert packed["error"]["retry_class"] == "change_first"
        assert packed["error"]["retryable"] is False
        assert packed["error"]["recovery"] == [
            {"action": "describe", "command": "sd describe work.create"}
        ]
        assert packed["meta"]["provenance"] == {
            "trust": "untrusted_external",
            "source": "connector:github",
        }
        assert "tiny" in packed["error"]["details"]
        assert "huge_field" not in packed["error"]["details"]
        assert "huge_field" in packed["error"]["omitted_details"]
    finally:
        state.close()


# ---------------------------------------------------------------------------
# 3. 4-Way retry_class, Teaching Refusals, Connector Error Provenance & SDK Alignment
# ---------------------------------------------------------------------------


def test_four_way_retry_class_teaching_refusals_and_connector_error_provenance(
    tmp_path: pathlib.Path,
) -> None:
    expected = [
        (RateLimitedError("rl"), "same_call", True, 429),
        (CircuitBreakerOpenError("cb"), "same_call", True, 503),
        (VersionConflictError("vc"), "change_first", False, 409),
        (ValidationFailedError("vf"), "change_first", False, 422),
        (PreconditionFailedError("pf"), "change_first", False, 409),
        (ThrashingDetectedError("th"), "change_first", False, 429),
        (OutcomeUnknownError("ou"), "unknown_outcome", False, 504),
        (ExternalTransportError("et"), "unknown_outcome", False, 504),
        (UnauthorizedError("un"), "never", False, 401),
        (ShiftFencedError("sf"), "never", False, 409),
        (PausedError("pa"), "never", False, 503),
        (PolicyDeniedError("pd"), "never", False, 403),
        (NotFoundError("nf"), "never", False, 404),
    ]
    for err, exp_rc, exp_retryable, exp_status in expected:
        assert err.retry_class == exp_rc
        assert err.retryable is exp_retryable
        assert err.retryable == (err.retry_class == "same_call")
        assert err.status_code == exp_status
        wire = err.to_action_error_payload(trace_id="t1")
        assert wire["error"]["retry_class"] == exp_rc
        assert wire["error"]["retryable"] is exp_retryable
        prob = err.to_problem_details(trace_id="t1")
        assert prob["retry_class"] == exp_rc

    # Legacy retryable= override never breaks invariant.
    legacy = SourdoughError(ErrorCode.PRECONDITION_FAILED, "custom", retryable=True)
    assert legacy.retry_class == "same_call" and legacy.retryable is True

    # Teaching refusal never echoes raw secret caller values.
    tr = teaching_refusal(
        "work.create.priority",
        "range constraint",
        "an integer from 0 to 4",
        recovery=[{"action": "describe", "command": "sd describe work.create"}],
    )
    assert tr.retry_class == "change_first" and tr.retryable is False
    assert "work.create.priority" in tr.message
    assert tr.recovery[0]["command"] == "sd describe work.create"

    # End-to-end :8000 connector error provenance & Pydantic teaching refusal secret hygiene.
    for fail_mode, expected_status, expected_rc in (
        ("rate_limit", 429, "same_call"),
        ("unknown", 504, "unknown_outcome"),
        ("failed", 409, "change_first"),
        ("view_error", 502, "unknown_outcome"),
    ):
        adapter = _StubConnectorAdapter(fail_mode=fail_mode)
        state, _gw, _arts, tokens, cli = _build_gateway_harness(
            tmp_path / f"err_{fail_mode}", adapter=adapter
        )
        try:
            tok = tokens.mint(ShiftPrincipal("inst-1", "worker", "sh-e1", 1, expires_at_ns=10**20))
            hdr = {"Authorization": f"Bearer {tok}"}
            if fail_mode == "view_error":
                resp = cli.post(
                    "/v1/actions/call",
                    headers=hdr,
                    json={
                        "action": "connector.view",
                        "args": {"connector_name": "ext_svc", "view_id": "items"},
                    },
                )
            else:
                resp = cli.post(
                    "/v1/actions/call",
                    headers=hdr,
                    json={"action": "connector.ext_svc.big_read", "args": {}},
                )
            assert resp.status_code == expected_status
            payload = resp.json()
            assert payload["ok"] is False
            assert payload["error"]["retry_class"] == expected_rc
            assert payload["error"]["retryable"] is (expected_rc == "same_call")
            assert payload["meta"]["provenance"] == {
                "trust": "untrusted_external",
                "source": "connector:ext_svc",
            }

            # Validation refusal on Core action MUST NOT echo raw caller secret values.
            caller_secret = "SUPER_SECRET_RAW_CALLER_VALUE_XYZ"
            bad_resp = cli.post(
                "/v1/actions/call",
                headers=hdr,
                json={"action": "work.create", "args": {"title": "ok", "priority": caller_secret}},
            )
            assert bad_resp.status_code == 422
            assert caller_secret not in bad_resp.text
            assert bad_resp.json()["error"]["retry_class"] == "change_first"
        finally:
            state.close()


def test_sdk_client_parses_retry_class_recovery_details_and_provenance() -> None:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            del fmt, args

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            if req["action"] == "connector.gh.fail":
                body = {
                    "ok": False,
                    "error": {
                        "code": "outcome_unknown",
                        "message": "Gateway timeout",
                        "hint": "Reconcile first",
                        "retry_class": "unknown_outcome",
                        "retryable": False,
                        "recovery": [{"action": "outbox.list"}],
                        "details": {"outbox_id": "obx-1"},
                    },
                    "meta": {
                        "trace_id": "tr-504",
                        "provenance": {"trust": "untrusted_external", "source": "connector:gh"},
                    },
                }
                raw = json.dumps(body).encode("utf-8")
                self.send_response(504)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        client = SourdoughClient(
            gateway_url=f"http://127.0.0.1:{srv.server_address[1]}",
            shift_token="tok-sdk",
        )
        with pytest.raises(ActionClientError) as exc1:
            client.call("connector.gh.fail")
        e1 = exc1.value
        assert e1.code == "outcome_unknown"
        assert e1.retry_class == "unknown_outcome"
        assert e1.retryable is False
        assert e1.recovery == ({"action": "outbox.list"},)
        assert e1.details == {"outbox_id": "obx-1"}
        assert e1.provenance == {"trust": "untrusted_external", "source": "connector:gh"}

        with pytest.raises(ActionClientError) as exc2:
            client.call("work.list")
        e2 = exc2.value
        assert e2.code == "paused"
        assert e2.retry_class == "never"
        assert e2.retryable is False
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 4. O(1) Layer 1 Prompt, Paginated connector.list & Append-Only Deferred Context
# ---------------------------------------------------------------------------


def test_o1_layer1_prompt_and_append_only_deferred_context() -> None:
    core_actions = ("work.list", "work.get", "work.create", "artifact.read", "connector.list")
    actions_1 = core_actions + tuple(f"connector.svc_00.act_{i}" for i in range(5))
    actions_10 = core_actions + tuple(
        f"connector.svc_{c:02d}.act_{i}" for c in range(10) for i in range(5)
    )
    actions_50 = core_actions + tuple(
        f"connector.svc_{c:02d}.act_{i}" for c in range(50) for i in range(5)
    )
    l1_1 = render_layer1_system_md(_sample_shift_input(authorized_actions=actions_1))
    l1_10 = render_layer1_system_md(_sample_shift_input(authorized_actions=actions_10))
    l1_50 = render_layer1_system_md(_sample_shift_input(authorized_actions=actions_50))
    assert len(l1_1) == len(l1_10) == len(l1_50)
    assert l1_1 == l1_50

    base_shift = _sample_shift_input(authorized_actions=actions_50)
    deferred_shift = _sample_shift_input(
        authorized_actions=actions_50,
        deferred_context_md="Discovered tool schema: connector.svc_00.act_0",
    )
    assert render_layer1_system_md(base_shift) == render_layer1_system_md(deferred_shift)
    base_prompt = render_shift_prompt(base_shift).decode("utf-8")
    def_prompt = render_shift_prompt(deferred_shift).decode("utf-8")
    assert def_prompt.startswith(base_prompt)
    assert "## Deferred Context" in def_prompt
    assert def_prompt.index("## Claimed Events") < def_prompt.index("## Deferred Context")


@pytest.mark.asyncio
async def test_paginated_connector_list_summary_and_detail_cursors(
    tmp_path: pathlib.Path,
) -> None:
    data_dir = tmp_path / "conn_page"
    state = SqlStateStore.from_data_dir(data_dir)
    try:
        adapter = _StubConnectorAdapter(extra_actions=10)
        svc = ConnectorService(
            state=state,
            secrets=_MemorySecrets(),
            transport=FakeEventTransport(),
            adapters={"stub_big": adapter},
        )
        for idx in range(25):
            svc.register_connector(
                RegisterConnectorInput(
                    name=f"svc_{idx:02d}",
                    adapter_type="stub_big",
                    ledger_authority="none",
                    config={},
                )
            )
        seen_names: list[str] = []
        cursor: str | None = None
        pages = 0
        while True:
            args: dict[str, Any] = {"limit": 10}
            if cursor is not None:
                args["cursor"] = cursor
            res = await svc.invoke_connector_action(
                ActionCallRequest("board:owner", "connector.list", args)
            )
            assert res["total_count"] == 25
            pages += 1
            res_conns = res["connectors"]
            assert isinstance(res_conns, list)
            for entry in res_conns:
                assert isinstance(entry, dict)
                entry_name = str(entry["name"])
                assert entry["action_prefix"] == f"connector.{entry_name}.*"
                assert entry["action_count"] == 12
                seen_names.append(entry_name)
            if not res["has_more"]:
                assert res["next_cursor"] is None
                break
            next_cur = res["next_cursor"]
            assert next_cur is None or isinstance(next_cur, str)
            cursor = next_cur
        assert pages == 3 and len(seen_names) == 25 and len(set(seen_names)) == 25

        act_names: list[str] = []
        act_cursor: str | None = None
        while True:
            d_args: dict[str, Any] = {"name": "svc_00", "detail": True, "limit": 5}
            if act_cursor is not None:
                d_args["cursor"] = act_cursor
            d_res = await svc.invoke_connector_action(
                ActionCallRequest("board:owner", "connector.list", d_args)
            )
            d_conns = d_res["connectors"]
            assert d_res["total_count"] == 12 and isinstance(d_conns, list) and len(d_conns) == 1
            first_conn = d_conns[0]
            assert isinstance(first_conn, dict) and isinstance(first_conn["actions"], list)
            act_names.extend(str(a["name"]) for a in first_conn["actions"] if isinstance(a, dict))
            if not d_res["has_more"]:
                break
            next_act_cur = d_res["next_cursor"]
            assert next_act_cur is None or isinstance(next_act_cur, str)
            act_cursor = next_act_cur
        assert len(act_names) == 12 and len(set(act_names)) == 12
    finally:
        state.close()


# ---------------------------------------------------------------------------
# 5. Deadline, cleanup_incomplete, Orphan Reconciliation & 4-Section Anchored Compression
# ---------------------------------------------------------------------------


def test_deadline_idempotent_begin_finalize_and_clamp() -> None:
    now = [100.0]
    dl = Deadline(30.0, 10.0, monotonic=lambda: now[0])
    assert bool(dl.in_finalize) is False
    assert dl.work_remaining() == pytest.approx(30.0)
    assert dl.finalize_remaining() == pytest.approx(10.0)
    assert dl.clamp_timeout(50.0) == pytest.approx(30.0)

    now[0] = 125.0
    assert dl.work_remaining() == pytest.approx(5.0)
    assert dl.expired() is False

    # Enter finalize at t=125 -> finalize deadline fixed at 135.0.
    assert dl.begin_finalize() == pytest.approx(10.0)
    assert dl.in_finalize
    assert dl.work_remaining() == 0.0

    # Advancing clock and calling begin_finalize() again MUST NOT extend deadline!
    now[0] = 132.0
    assert dl.begin_finalize() == pytest.approx(3.0)
    assert dl.clamp_timeout(5.0) == pytest.approx(3.0)
    assert dl.expired() is False

    now[0] = 136.0
    assert dl.begin_finalize() == 0.0
    assert dl.expired() is True
    assert dl.clamp_timeout(5.0, minimum_s=0.0) == 0.0


class _FailingReleaseSandbox:
    runtime_name = "fail-release"

    def __init__(self) -> None:
        self.acquired_specs: list[SandboxSpec] = []

    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities()

    def is_available(self) -> tuple[bool, str | None]:
        return True, None

    def reconcile_instance(self, instance_id: str) -> ReconcileReport:
        return ReconcileReport(instance_id=instance_id)

    def reconcile_orphans(self, *, instance_id: str, active_run_token: str) -> list[str]:
        del instance_id, active_run_token
        return []

    def acquire(self, spec: SandboxSpec) -> SandboxHandle:
        self.acquired_specs.append(spec)
        return SandboxHandle(
            "sbx-fail-rel", self.runtime_name, spec.instance_id, spec.agent_id, spec.policy_sha
        )

    def write_file(self, handle: SandboxHandle, sandbox_path: str, content: bytes) -> None:
        del handle, sandbox_path, content

    def start_exec(self, handle: SandboxHandle, request: ExecRequest) -> Any:
        del handle, request

        class _H:
            exec_id = "e-1"

            def wait(
                self, *, cancel_event: Any = None, timeout_seconds: float | None = None
            ) -> ExecResult:
                del cancel_event, timeout_seconds
                return ExecResult(
                    exit_code=0, stdout=b'{"type":"result","summary":"ok"}\n', stderr=b""
                )

            def kill(self) -> None:
                return None

        return _H()

    def release(self, handle: SandboxHandle, *, destroy: bool = False) -> None:
        del handle, destroy
        raise RuntimeError("docker socket down during release")


class _StubAdapter:
    adapter_name = "stub"

    def layer1_files(self, shift: ShiftExecutionInput) -> Mapping[str, bytes]:
        del shift
        return {}

    def build_exec_request(
        self, shift: ShiftExecutionInput, *, prompt_path: str, warm_sandbox: bool
    ) -> ExecRequest:
        del shift, prompt_path, warm_sandbox
        return ExecRequest(argv=("true",), cwd="/repo")

    def build_cancel_request(self, shift: ShiftExecutionInput) -> ExecRequest | None:
        del shift
        return None


@pytest.mark.asyncio
async def test_runner_release_failure_sets_cleanup_incomplete_and_propagates_run_token(
    tmp_path: pathlib.Path,
) -> None:
    sbx = _FailingReleaseSandbox()
    runner = AgentShiftRunner(
        sandbox=sbx,
        adapter=_StubAdapter(),
        sessions=JsonlSessionStore(tmp_path / "sessions"),
        git_pull=lambda *_: GitPullResult(commit_sha="a" * 40),
        git_push=lambda *_: GitPushResult(status="clean", commit_sha="a" * 40),
    )
    res = await runner.run_shift(_sample_shift_input(run_token="run_active_xyz"))
    assert res.status == "succeeded"
    assert res.cleanup_incomplete is True
    assert sbx.acquired_specs and sbx.acquired_specs[0].run_token == "run_active_xyz"


@dataclass
class _MockDockerContainer:
    id: str
    labels: dict[str, str]
    status: str = "running"
    removed: bool = False

    def remove(self, *, force: bool = False) -> None:
        del force
        self.removed = True


def test_orphan_reconciliation_scopes_strictly_to_instance_and_stale_run_token(
    tmp_path: pathlib.Path,
) -> None:
    stale_same = _MockDockerContainer(
        id="c-stale-same",
        labels={
            "sourdough.instance_id": "inst-a",
            "sourdough.run_token": "run-old",
            "sourdough.agent_id": "ceo",
        },
    )
    active_same = _MockDockerContainer(
        id="c-active-same",
        labels={
            "sourdough.instance_id": "inst-a",
            "sourdough.run_token": "run-cur",
            "sourdough.agent_id": "worker",
        },
    )
    other_inst = _MockDockerContainer(
        id="c-other-inst",
        labels={
            "sourdough.instance_id": "inst-b",
            "sourdough.run_token": "run-old",
            "sourdough.agent_id": "ceo",
        },
    )

    class _ContainersApi:
        def __init__(self, items: list[_MockDockerContainer]) -> None:
            self._items = items

        def list(self, *, all: bool = False, filters: Any = None) -> list[_MockDockerContainer]:
            del all, filters
            # Intentionally return ALL containers (including other instance) to test strict guard!
            return list(self._items)

    class _DockerCli:
        def __init__(self, items: list[_MockDockerContainer]) -> None:
            self.containers = _ContainersApi(items)

    rt = DockerSandboxRuntime(
        socket_proxy_url="http://docker-proxy:2375",
        client=_DockerCli([stale_same, active_same, other_inst]),
    )
    removed = rt.reconcile_orphans(instance_id="inst-a", active_run_token="run-cur")
    assert removed == ["c-stale-same"]
    assert stale_same.removed is True
    assert active_same.removed is False
    assert other_inst.removed is False

    # OpenShellSandboxRuntime reconcile_orphans also strictly scopes to (instance_id, run_token).
    @dataclass
    class _MockSess:
        sandbox_id: str
        labels: dict[str, str]
        state: str = "running"

    deleted_sessions: list[str] = []

    class _OsCli:
        def list_sessions(self, *, workspace: str, labels: Any) -> list[_MockSess]:
            del workspace, labels
            return [
                _MockSess(
                    "os-stale", {"sourdough.instance_id": "inst-a", "sourdough.run_token": "old"}
                ),
                _MockSess(
                    "os-cur", {"sourdough.instance_id": "inst-a", "sourdough.run_token": "cur"}
                ),
                _MockSess(
                    "os-other", {"sourdough.instance_id": "inst-b", "sourdough.run_token": "old"}
                ),
            ]

        def delete_session(self, sid: str) -> None:
            deleted_sessions.append(sid)

        def wait_deleted(self, *, expected_sandbox_id: str) -> None:
            del expected_sandbox_id

    os_rt = OpenShellSandboxRuntime(workspace="ws", client=_OsCli())
    os_removed = os_rt.reconcile_orphans(instance_id="inst-a", active_run_token="cur")
    assert os_removed == ["os-stale"]
    assert deleted_sessions == ["os-stale"]

    # CompanyDispatcher.startup_reconcile() calls reconcile_orphans with dispatcher.run_token.
    state = SqlStateStore.from_data_dir(tmp_path / "disp_db")
    cfg_mgr = ConfigManager(tmp_path / "disp_cfg.json", environ={})
    fake_sbx = FakeSandboxRuntime(tmp_path / "disp_sbx")
    try:
        cfg = cfg_mgr.current_config()
        # Simulate pre-crash orphan container from previous process run_token.
        stale_h = fake_sbx.acquire(
            SandboxSpec(
                instance_id=cfg.instance_id,
                agent_id="ceo",
                image="img",
                policy=SandboxPolicy(),
                policy_sha="sha-1",
                run_token="run-previous-crash",
            )
        )
        other_h = fake_sbx.acquire(
            SandboxSpec(
                instance_id="other-instance",
                agent_id="ceo",
                image="img",
                policy=SandboxPolicy(),
                policy_sha="sha-1",
                run_token="run-previous-crash",
            )
        )
        runner = AgentShiftRunner(
            sandbox=fake_sbx,
            adapter=_StubAdapter(),
            sessions=JsonlSessionStore(tmp_path / "disp_sess"),
            git_pull=lambda *_: GitPullResult(commit_sha="a" * 40),
            git_push=lambda *_: GitPushResult(status="clean", commit_sha="a" * 40),
        )
        disp = CompanyDispatcher(
            state=state,
            config_provider=cfg_mgr.current_config,
            runner=runner,
            tokens=ShiftTokenRegistry(),
            hooks=DispatcherHooks(
                run_token="run-new-boot",
                reconcile_orphans=lambda inst, tok: fake_sbx.reconcile_orphans(
                    instance_id=inst, active_run_token=tok
                ),
            ),
        )
        _reclaimed, report = disp.startup_reconcile()
        assert report is not None and report.destroyed_sandboxes == 1
        assert stale_h.sandbox_id not in fake_sbx._sandboxes
        assert other_h.sandbox_id in fake_sbx._sandboxes
    finally:
        state.close()


def test_four_section_anchored_compression_preserves_headings_across_repeated_rollovers(
    tmp_path: pathlib.Path,
) -> None:
    headings = (
        "### Intent",
        "### Artifact & File Trail",
        "### Decisions & Constraints",
        "### Next Steps",
    )
    h1 = build_rollover_handoff_md(
        session_scope="work-w1",
        prior_shift_id="sh-1",
        peak_context_tokens=90_000,
        threshold_tokens=80_000,
        prior_summary="Implemented schema migration",
        agent_dir="agents/ceo",
        artifacts=["src/schema.py", "art_1234"],
        decisions=["Use SQLite STRICT"],
        next_steps=["Add contract tests"],
    )
    for heading in headings:
        assert heading in h1
    assert "src/schema.py" in h1
    assert "Use SQLite STRICT" in h1

    h2 = build_rollover_handoff_md(
        session_scope="work-w1",
        prior_shift_id="sh-2",
        peak_context_tokens=95_000,
        threshold_tokens=80_000,
        prior_summary="Wired delivery budget",
        agent_dir="agents/ceo",
        prior_handoff_md=h1,
        artifacts=["src/delivery.py"],
        decisions=["Spill > 32 KiB"],
        next_steps=["Run full pytest"],
    )
    h3 = build_rollover_handoff_md(
        session_scope="work-w1",
        prior_shift_id="sh-3",
        peak_context_tokens=99_000,
        threshold_tokens=80_000,
        prior_summary="Finished docs fold",
        agent_dir="agents/ceo",
        prior_handoff_md=h2,
        artifacts=[f"file_{i}.py" for i in range(20)],
        decisions=[f"decision_{i}" for i in range(20)],
        next_steps=[f"step_{i}" for i in range(20)],
        max_bytes=1200,
    )
    for heading in headings:
        assert heading in h2
        assert heading in h3
    assert "src/schema.py" in h2 and "src/delivery.py" in h2
    assert len(h3.encode("utf-8")) <= 1200

    # SessionLifecycleTracker automatically chains repeated rollovers on disk.
    tracker = SessionLifecycleTracker(data_dir=tmp_path / "vm")
    profile = ExecutionProfileConfig(
        adapter="acp",
        provider="openai_codex",
        model="gpt-6-luna",
        context_window_tokens=100_000,
        session_rollover_ratio=0.75,
    )
    tracker.record_outcome(
        agent_id="ceo",
        session_scope="work-w9",
        result=ShiftExecutionResult(
            shift_id="sh-r1",
            status="succeeded",
            receipt=ShiftReceipt(
                shift_id="sh-r1",
                agent_id="ceo",
                shift_kind="standard",
                session_scope="work-w9",
                status="succeeded",
                no_op=False,
                peak_context_tokens=82_000,
                changed_files=("company/plan.md",),
                outcome_summary="Drafted plan",
            ),
        ),
        profile=profile,
        agent_dir="agents/ceo",
    )
    # Second rollover chains prior anchored handoff even after intermediate decide() consumed it.
    d1 = tracker.decide(
        "ceo",
        batch=(),
        is_consolidation=False,
        profile=profile,
        agent_dir="agents/ceo",
    )
    assert d1.session_scope == "ops"
    tracker.record_outcome(
        agent_id="ceo",
        session_scope="work-w9",
        result=ShiftExecutionResult(
            shift_id="sh-r2",
            status="succeeded",
            receipt=ShiftReceipt(
                shift_id="sh-r2",
                agent_id="ceo",
                shift_kind="standard",
                session_scope="work-w9",
                status="succeeded",
                no_op=False,
                peak_context_tokens=85_000,
                changed_files=("company/impl.py",),
                outcome_summary="Shipped impl",
            ),
        ),
        profile=profile,
        agent_dir="agents/ceo",
    )
    reloaded = SessionLifecycleTracker(data_dir=tmp_path / "vm")
    agent_state = reloaded._ensure_agent_loaded("ceo", scope="work-w9")
    entry = agent_state.scopes.get("work-w9")
    assert entry is not None
    for heading in headings:
        assert heading in entry.rollover_handoff_md
    assert "company/plan.md" in entry.rollover_handoff_md
    assert "company/impl.py" in entry.rollover_handoff_md


def _build_live_view_proxy_app(tmp_path: pathlib.Path) -> tuple[SqlStateStore, Any, str]:
    data_dir = tmp_path / "live_data"
    cfg_mgr = ConfigManager(data_dir / "config.json", environ={})
    state = SqlStateStore.from_data_dir(data_dir)
    repo = LocalGitRepoStore(data_dir / "repo.git")
    widget_doc = {
        "version": 1,
        "id": "ext-board",
        "title": "External Board",
        "refresh_seconds": 30,
        "blocks": [
            {
                "id": "b1",
                "title": "External Items",
                "layout": "table",
                "source": {
                    "kind": "connector_view",
                    "connector": "ext_svc",
                    "view_id": "items",
                },
            }
        ],
    }
    repo.ensure_repo(
        initial_files={
            "CHARTER.md": b"# Charter\n",
            "company/widgets/ext-board.json": json.dumps(widget_doc).encode("utf-8"),
        }
    )
    transport = FakeEventTransport()
    audit = AuditService(state)
    pause = OperationalPauseService()
    policies = PolicyService(
        state=state,
        config_provider=cfg_mgr.current_config,
        hooks=PolicyServiceHooks(audit=audit),
    )
    agents = AgentService(
        state=state,
        config_provider=cfg_mgr.current_config,
        hooks=AgentServiceHooks(repo=repo, audit=audit),
    )
    artifacts = ArtifactService(state=state, data_dir=data_dir)
    big_table = {
        "columns": ["id", "payload"],
        "rows": [[i, "Z" * 4096] for i in range(1100)],  # > 4.5 MiB!
    }
    connectors = ConnectorService(
        state=state,
        secrets=_MemorySecrets(),
        transport=transport,
        adapters={"stub_big": _StubConnectorAdapter(read_payload=big_table)},
        hooks=ConnectorServiceHooks(
            audit=audit,
            pause_guard=pause,
            policies=policies,
            repo=repo,
            config_provider=cfg_mgr.current_config,
        ),
    )
    connectors.register_connector(
        RegisterConnectorInput(
            name="ext_svc", adapter_type="stub_big", ledger_authority="none", config={}
        )
    )
    pol = policies.upsert_policy(
        name="sdk-worker",
        description="Worker grant",
        statements=[
            PolicyStatementRecord("sv1", "", "allow", "artifact.read"),
            PolicyStatementRecord("sv2", "", "allow", "connector.*"),
            PolicyStatementRecord("sv3", "", "allow", "view.*"),
        ],
        actor_id="board:owner",
    )
    agents.hire(
        HireAgentInput(
            agent_id="worker",
            name="Worker",
            mission="Verify SDK > 4 MiB & view.render provenance",
            execution_profile_ref="default",
            actor_id="board:owner",
            grant_policy_ids=(pol.policy_id,),
            boundary_policy_ids=(pol.policy_id,),
        )
    )
    with state.begin_write() as uow:
        uow.scheduler.insert_shift(
            ShiftRecord(
                shift_id="sh-live",
                agent_id="worker",
                fencing_token=1,
                execution_profile_snapshot_json="{}",
                status="running",
                started_at_ns=1_000,
            )
        )
        uow.commit()
    catalog = build_core_action_catalog(
        CoreCatalogDeps(
            state=state,
            config_provider=cfg_mgr.current_config,
            repo=repo,
            pause=pause,
            policies=policies,
            agents=agents,
            work_board=WorkBoardService(state=state, transport=transport),
            timers=TimerScheduler(state=state, transport=transport, pause_guard=pause),
            artifacts=artifacts,
        )
    )
    gateway = ActionGateway(
        catalog=catalog, policies=policies, pause=pause, connector_bridge=connectors
    )
    tokens = ShiftTokenRegistry()
    tok = tokens.mint(ShiftPrincipal("inst-1", "worker", "sh-live", 1, expires_at_ns=10**20))
    app = create_sandbox_proxy_app(
        SandboxProxyDeps(
            tokens=tokens,
            dispatcher=gateway,
            bare_repo_path=data_dir / "repo.git",
            repo_write_lock=threading.Lock(),
            pause_guard=pause,
            delivery_budget=CompanyDeliveryBudget(artifacts=artifacts),
        )
    )
    return state, app, tok


def test_sdk_client_live_http_handles_4mib_spill_and_view_render_provenance(
    tmp_path: pathlib.Path,
) -> None:
    state, app, tok = _build_live_view_proxy_app(tmp_path)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    uv_server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=uv_server.run, daemon=True)
    t.start()
    try:
        deadline_t = time.monotonic() + 5.0
        while not uv_server.started and time.monotonic() < deadline_t:
            time.sleep(0.02)
        assert uv_server.started
        client = SourdoughClient(gateway_url=f"http://127.0.0.1:{port}", shift_token=tok)

        res = client.call("view.render", {"view_id": "ext-board"})
        assert res.ok is True and res.meta["truncated"] is True
        assert res.meta["provenance"] == {
            "trust": "untrusted_external",
            "source": "connector:ext_svc",
            "sources": ["connector:ext_svc"],
        }
        art_id = res.data["delivery"]["artifact_id"]
        assert res.data["delivery"]["complete_bytes"] > 4 * 1024 * 1024
        assert res.data["delivery"]["overflow_recovery"] == "retained"

        chunk = client.call("artifact.read", {"artifact_id": art_id, "offset_bytes": 0})
        assert chunk.ok is True
        assert chunk.meta["provenance"]["trust"] == "untrusted_external"
        assert chunk.meta["provenance"]["source"] == "connector:ext_svc"
        assert chunk.data["has_more"] is True
    finally:
        uv_server.should_exit = True
        t.join(timeout=5.0)
        state.close()


# ---------------------------------------------------------------------------
# 6. Hardening Regressions (Rollover Termination, Escaped UTF-8 Paging,
#    Quota-Safe Spills, Bounded omitted_details, Multi-Connector Views, SDK, Sandbox)
# ---------------------------------------------------------------------------


def test_rollover_handoff_terminates_monotonically_under_tight_multibyte_and_long_header() -> None:
    headings = (
        "### Intent",
        "### Artifact & File Trail",
        "### Decisions & Constraints",
        "### Next Steps",
    )
    utf8_handoff = build_rollover_handoff_md(
        session_scope="work-w1",
        prior_shift_id="sh-1",
        peak_context_tokens=90_000,
        threshold_tokens=80_000,
        prior_summary="한" * 40,
        agent_dir="agents/ceo",
        artifacts=["한" * 40],
        decisions=["한" * 40],
        next_steps=["한" * 40],
        max_bytes=512,
    )
    assert len(utf8_handoff.encode("utf-8")) <= 512
    for heading in headings:
        assert heading in utf8_handoff

    long_hdr_handoff = build_rollover_handoff_md(
        session_scope="work-" + "s" * 200,
        prior_shift_id="sh-" + "i" * 200,
        peak_context_tokens=90_000,
        threshold_tokens=80_000,
        prior_summary="A" * 50,
        agent_dir="agents/ceo",
        artifacts=["B" * 50],
        decisions=["C" * 50],
        next_steps=["D" * 50],
        max_bytes=512,
    )
    assert len(long_hdr_handoff.encode("utf-8")) <= 512
    for heading in headings:
        assert heading in long_hdr_handoff


def test_artifact_read_escaped_utf8_tail_backoff_never_respills_and_blob_rollback(
    tmp_path: pathlib.Path,
) -> None:
    import hashlib

    data_dir = tmp_path / "art_edge"
    state = SqlStateStore.from_data_dir(data_dir)
    try:
        # 1. Split UTF-8 emoji tail on escaped quotes stays < 32 KiB and round-trips cleanly.
        raw_payload = ('"' * 24575).encode() + "🚀".encode() + b"tail"
        svc = ArtifactService(state=state, data_dir=data_dir)
        rec = svc.store_blob(
            raw_payload,
            kind="delivery_spill",
            title="escaped-tail",
            media_type="text/plain",
            created_by="agent:a1",
        )
        rebuilt: list[bytes] = []
        offset = 0
        while True:
            page = svc.read_artifact_chunk(
                rec.artifact_id, actor_id="agent:a1", is_board=False, offset_bytes=offset
            )
            wire = json.dumps({"ok": True, "action": "artifact.read", "data": page}).encode("utf-8")
            assert len(wire) <= 32 * 1024
            assert page["encoding"] == "utf-8"
            rebuilt.append(page["content"].encode("utf-8"))
            if not page["has_more"]:
                break
            offset = int(page["next_offset_bytes"])
        assert b"".join(rebuilt) == raw_payload

        # 2. Failed DB insert rolls back newly written on-disk blob (zero orphan quota leak).
        svc.store_blob(
            b"first-content",
            kind="blob",
            title="first",
            created_by="agent:a1",
            artifact_id="art_fixed_dup",
        )
        second_bytes = b"second-distinct-content"
        with pytest.raises(sa.exc.IntegrityError):
            svc.store_blob(
                second_bytes,
                kind="blob",
                title="dup",
                created_by="agent:a1",
                artifact_id="art_fixed_dup",
            )
        assert not svc.blob_path_for(hashlib.sha256(second_bytes).hexdigest()).exists()

        # 3. Pre-existing symlink at blob_path is rejected fail-closed by store_blob.
        sym_bytes = b"symlink-payload"
        sym_path = svc.blob_path_for(hashlib.sha256(sym_bytes).hexdigest())
        sym_path.parent.mkdir(parents=True, exist_ok=True)
        outside = tmp_path / "outside_target.txt"
        outside.write_text("do-not-follow", encoding="utf-8")
        sym_path.symlink_to(outside)
        with pytest.raises(PreconditionFailedError, match="symlink"):
            svc.store_blob(sym_bytes, kind="blob", title="sym", created_by="agent:a1")
    finally:
        state.close()


def test_delivery_budget_quota_exhausted_non_refusing_and_bounded_omitted_details(
    tmp_path: pathlib.Path,
) -> None:
    data_dir = tmp_path / "quota_edge"
    state = SqlStateStore.from_data_dir(data_dir)
    try:
        arts = ArtifactService(
            state=state, data_dir=data_dir, max_blob_bytes=4096, company_quota_bytes=5000
        )
        arts.store_blob(b"R" * 4000, kind="report", title="perm", created_by="agent:a1")

        # Committed mutating write MUST NOT crash with 409 when artifact quota is exhausted!
        res = apply_delivery_budget(
            {
                "ok": True,
                "action": "connector.github.create_issue",
                "data": {"body": "X" * 3000},
                "meta": {
                    "trace_id": "tr-q",
                    "provenance": {"trust": "untrusted_external", "source": "connector:github"},
                },
            },
            mutating=True,
            artifacts=arts,
            actor_id="agent:a1",
            shift_id=None,
            action="connector.github.create_issue",
            budget_bytes=1024,
        )
        assert res["ok"] is True
        assert res["data"]["delivery"]["overflow_recovery"] == "committed"
        assert res["data"]["delivery"]["artifact_id"] is None
        assert res["data"]["delivery"]["spill_unavailable"] is True
        assert res["meta"]["provenance"]["source"] == "connector:github"
        assert len(json.dumps(res, separators=(",", ":")).encode("utf-8")) <= 1024

        # Tight 512-byte budget strictly bounds skeleton even with long action + provenance.
        tight = apply_delivery_budget(
            {
                "ok": True,
                "action": "connector.github_enterprise.list_pull_requests",
                "data": {"x": "A" * 2000},
                "meta": {
                    "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
                    "provenance": {
                        "trust": "untrusted_external",
                        "source": "connector:github_enterprise",
                    },
                },
            },
            mutating=False,
            artifacts=None,
            actor_id="agent:a1",
            shift_id=None,
            action="connector.github_enterprise.list_pull_requests",
            budget_bytes=512,
        )
        assert len(json.dumps(tight, separators=(",", ":")).encode("utf-8")) <= 512

        # 1000-key error details stays <= budget_bytes while keeping tiny detail & message/hint.
        huge_err = {
            "ok": False,
            "error": {
                "code": "validation_error",
                "message": "Invalid payload",
                "hint": "Check fields",
                "retry_class": "change_first",
                "retryable": False,
                "recovery": [{"action": "describe"}],
                "details": {
                    "tiny": 1,
                    **{f"field_key_{i:04d}": "V" * 40 for i in range(1000)},
                },
            },
            "meta": {
                "trace_id": "t1",
                "provenance": {"trust": "untrusted_external", "source": "connector:gh"},
            },
        }
        packed = pack_error_envelope(huge_err, budget_bytes=1024)
        assert len(json.dumps(packed, separators=(",", ":")).encode("utf-8")) <= 1024
        assert packed["error"]["details"]["tiny"] == 1
        assert packed["error"]["message"] == "Invalid payload"
        assert packed["error"]["hint"] == "Check fields"
        assert packed["error"]["omitted_details"]
        assert packed["meta"]["provenance"]["source"] == "connector:gh"
    finally:
        state.close()


def test_cursor_secret_hygiene_sdk_code_retry_class_and_read_only_fn_overflow(
    tmp_path: pathlib.Path,
) -> None:
    import email.message
    import io
    import urllib.error

    from sourdough.company.handlers.common import decode_cursor
    from sourdough.sdk.client import _parse_http_error

    # 1. decode_cursor NEVER echoes raw caller values.
    raw_secret = "SECRET_CURSOR_TOKEN_XYZ_999"
    with pytest.raises(ValidationFailedError) as cur_exc:
        decode_cursor(raw_secret)
    assert raw_secret not in cur_exc.value.message
    assert cur_exc.value.retry_class == "change_first"

    # 2. sdk/client.py _parse_http_error honors canonical code retry_class when omitted on wire.
    for status, code, expected_rc in (
        (409, "shift_fenced", "never"),
        (429, "thrashing_detected", "change_first"),
    ):
        body = json.dumps({"ok": False, "error": {"code": code, "message": "err"}}).encode("utf-8")
        err = _parse_http_error(
            urllib.error.HTTPError(
                "http://127.0.0.1:8000/v1/actions/call",
                status,
                "E",
                email.message.Message(),
                io.BytesIO(body),
            )
        )
        assert err.code == code
        assert err.retry_class == expected_rc
        assert err.retryable is (expected_rc == "same_call")

    # 3. ledger.accounts(mode="list") uses is_read_only_fn -> mutating=False -> retained overflow.
    adapter = _StubConnectorAdapter()
    state, gw, _arts, tokens, _cli = _build_gateway_harness(tmp_path, adapter=adapter)
    try:
        del tokens
        # Board calling ledger.accounts(mode="list") must mark result.mutating=False!
        import asyncio

        res = asyncio.run(
            gw.call_action(ActionCallRequest("board:owner", "ledger.accounts", {"mode": "list"}))
        )
        assert res.mutating is False
    finally:
        state.close()


def test_openshell_and_docker_orphan_resilience_and_run_token_reuse_guard() -> None:
    @dataclass
    class _Sess:
        sandbox_id: str
        labels: dict[str, str]
        state: str = "running"

    deleted: list[str] = []
    created: list[dict[str, Any]] = []

    class _FlakyOsCli:
        def list_sessions(self, *, workspace: str, labels: Any) -> list[_Sess]:
            del workspace, labels
            return [
                _Sess("os-1", {"sourdough.instance_id": "inst-a", "sourdough.run_token": "old"}),
                _Sess("os-2", {"sourdough.instance_id": "inst-a", "sourdough.run_token": "old"}),
            ]

        def get_session(self, *, name: str, workspace: str) -> _Sess:
            del name, workspace
            return _Sess(
                "os-stale",
                {
                    "sourdough.instance_id": "inst-a",
                    "sourdough.policy_sha": "sha-1",
                    "sourdough.run_token": "old-run",
                },
            )

        def delete_session(self, sid: str) -> None:
            if sid == "os-1":
                raise RuntimeError("transient delete error")
            deleted.append(sid)

        def wait_deleted(self, *, expected_sandbox_id: str) -> None:
            del expected_sandbox_id

        def create_session(self, **kwargs: Any) -> _Sess:
            created.append(kwargs)
            return _Sess("os-fresh", kwargs["labels"])

    os_rt = OpenShellSandboxRuntime(workspace="ws", client=_FlakyOsCli())
    assert os_rt.reconcile_orphans(instance_id="", active_run_token="cur") == []
    assert os_rt.reconcile_orphans(instance_id="inst-a", active_run_token="") == []
    assert os_rt.reconcile_orphans(instance_id="inst-a", active_run_token="cur") == ["os-2"]
    assert deleted == ["os-2"]

    handle = os_rt.acquire(
        SandboxSpec(
            instance_id="inst-a",
            agent_id="ceo",
            image="img",
            policy=SandboxPolicy(),
            policy_sha="sha-1",
            run_token="new-run",
        )
    )
    assert handle.reused is False and handle.sandbox_id == "os-fresh"
    assert "os-stale" in deleted and created[0]["labels"]["sourdough.run_token"] == "new-run"

    # DockerSandboxRuntime also guards empty args & rejects unlabeled reuse when run_token is set.
    unlabeled = _MockDockerContainer(
        id="c-unlabeled",
        labels={
            "sourdough.instance_id": "inst-a",
            "sourdough.agent_id": "ceo",
            "sourdough.policy_sha": "sha-1",
        },
    )

    class _DockerContainers:
        def list(self, *, all: bool = False, filters: Any = None) -> list[_MockDockerContainer]:
            del all, filters
            return [unlabeled]

        def run(self, *args: Any, **kwargs: Any) -> _MockDockerContainer:
            del args
            return _MockDockerContainer(id="c-fresh", labels=dict(kwargs["labels"]))

    class _DockerCli:
        containers = _DockerContainers()

    dk_rt = DockerSandboxRuntime(socket_proxy_url="http://docker-proxy:2375", client=_DockerCli())
    assert dk_rt.reconcile_orphans(instance_id="", active_run_token="cur") == []
    assert dk_rt.reconcile_orphans(instance_id="inst-a", active_run_token="") == []
    dk_h = dk_rt.acquire(
        SandboxSpec(
            instance_id="inst-a",
            agent_id="ceo",
            image="img",
            policy=SandboxPolicy(),
            policy_sha="sha-1",
            run_token="run-cur",
        )
    )
    assert dk_h.reused is False and dk_h.sandbox_id == "c-fresh"
    assert unlabeled.removed is True


@pytest.mark.asyncio
async def test_multi_connector_view_render_provenance_source_has_no_double_prefix(
    tmp_path: pathlib.Path,
) -> None:
    data_dir = tmp_path / "multi_view"
    cfg_mgr = ConfigManager(data_dir / "config.json", environ={})
    state = SqlStateStore.from_data_dir(data_dir)
    repo = LocalGitRepoStore(data_dir / "repo.git")
    widget_doc = {
        "version": 1,
        "id": "multi-board",
        "title": "Multi Board",
        "refresh_seconds": 30,
        "blocks": [
            {
                "id": "b1",
                "title": "Alpha",
                "layout": "table",
                "source": {"kind": "connector_view", "connector": "alpha", "view_id": "items"},
            },
            {
                "id": "b2",
                "title": "Beta",
                "layout": "table",
                "source": {"kind": "connector_view", "connector": "beta", "view_id": "items"},
            },
        ],
    }
    repo.ensure_repo(
        initial_files={
            "CHARTER.md": b"# Charter\n",
            "company/widgets/multi-board.json": json.dumps(widget_doc).encode("utf-8"),
        }
    )
    try:
        connectors = ConnectorService(
            state=state,
            secrets=_MemorySecrets(),
            transport=FakeEventTransport(),
            adapters={"stub_big": _StubConnectorAdapter(read_payload={"items": [1, 2]})},
            hooks=ConnectorServiceHooks(repo=repo, config_provider=cfg_mgr.current_config),
        )
        for cname in ("alpha", "beta"):
            connectors.register_connector(
                RegisterConnectorInput(
                    name=cname, adapter_type="stub_big", ledger_authority="none", config={}
                )
            )
        policies = PolicyService(state=state, config_provider=cfg_mgr.current_config)
        gateway = ActionGateway(
            catalog={},
            policies=policies,
            pause=OperationalPauseService(),
            connector_bridge=connectors,
        )
        res = await gateway.call_action(
            ActionCallRequest("board:owner", "view.render", {"view_id": "multi-board"})
        )
        assert res.provenance == {
            "trust": "untrusted_external",
            "source": "view:multi-board",
            "sources": ["connector:alpha", "connector:beta"],
        }
    finally:
        state.close()


@pytest.mark.asyncio
async def test_pass1_review_regressions_finalize_preserve_db_fallback_fields_and_wizard(
    tmp_path: pathlib.Path,
) -> None:
    """Verify finalize timeout preserves sandbox, DB errors degrade, fields keep spill & wizard."""
    from dataclasses import replace

    from sourdough.company.artifacts import MAX_ARTIFACT_BLOB_BYTES

    # 1. Finalize expiry before _git_push marks failed + cleanup_incomplete and preserves sandbox.
    release_flags: list[bool] = []

    class _RecordingSandbox(_FailingReleaseSandbox):
        def release(self, handle: SandboxHandle, *, destroy: bool = False) -> None:
            del handle
            release_flags.append(destroy)

    git_push_called = False

    def _push(*_args: object) -> GitPushResult:
        nonlocal git_push_called
        git_push_called = True
        return GitPushResult(status="clean", commit_sha="a" * 40)

    sbx = _RecordingSandbox()
    runner = AgentShiftRunner(
        sandbox=sbx,
        adapter=_StubAdapter(),
        sessions=JsonlSessionStore(tmp_path / "sessions_fin"),
        git_pull=lambda *_: GitPullResult(commit_sha="a" * 40),
        git_push=_push,
    )
    shift_zero_fin = replace(_sample_shift_input(), finalize_timeout_seconds=0.0)
    res = await runner.run_shift(shift_zero_fin)
    assert git_push_called is False
    assert res.status == "failed"
    assert res.error_code == "finalize_deadline_expired"
    assert res.cleanup_incomplete is True
    assert release_flags == [False]

    # 2. Unexpected DB errors in shift lookup/store degrade non-refusingly to spill_unavailable.
    class _BrokenArtifacts:
        max_blob_bytes = MAX_ARTIFACT_BLOB_BYTES

        def resolve_existing_shift_id(self, shift_id: str | None) -> str | None:
            del shift_id
            raise RuntimeError("sqlite database is locked")

        def store_blob(self, *args: object, **kwargs: object) -> Any:
            del args, kwargs
            raise AssertionError("unreachable")

    degraded = apply_delivery_budget(
        {"ok": True, "action": "work.create", "data": {"body": "x" * 2048}, "meta": {}},
        mutating=True,
        artifacts=_BrokenArtifacts(),  # type: ignore[arg-type]
        actor_id="agent:worker",
        shift_id="sh-1",
        action="work.create",
        budget_bytes=1024,
    )
    assert degraded["ok"] is True
    assert degraded["data"]["delivery"]["overflow_recovery"] == "committed"
    assert degraded["data"]["delivery"]["spill_unavailable"] is True

    # 3. SourdoughClient.call(..., fields=[...]) preserves spill recovery envelope intact.
    spill_payload = {
        "ok": True,
        "action": "work.create",
        "data": {
            "summary": "preview...",
            "delivery": {
                "budget_bytes": 32768,
                "complete_bytes": 50000,
                "artifact_id": "art_abc_1",
                "sha256": "a" * 64,
                "overflow_recovery": "committed",
                "next": 'sd call artifact.read --json \'{"artifact_id":"art_abc_1"}\'',
            },
        },
        "meta": {"trace_id": "tr-1", "truncated": True},
    }
    client = SourdoughClient(gateway_url="http://127.0.0.1:8000", shift_token="tok")
    client._request_json = lambda *a, **kw: spill_payload  # type: ignore[method-assign]
    call_resp = client.call("work.create", {"title": "Big"}, fields=["work_id"])
    assert call_resp.data["delivery"]["artifact_id"] == "art_abc_1"
    assert call_resp.data["delivery"]["overflow_recovery"] == "committed"
    assert call_resp.data["summary"] == "preview..."

    # 4. Board FoundingWizard mirrors artifact.read across all 7 founding policies.
    wizard_src = (
        pathlib.Path(__file__).resolve().parents[2]
        / "apps"
        / "client"
        / "src"
        / "components"
        / "FoundingWizard.tsx"
    ).read_text(encoding="utf-8")
    assert wizard_src.count('action_pattern: "artifact.read"') == 7


@pytest.mark.asyncio
async def test_git_push_adapter_propagates_finalize_deadline(
    tmp_path: pathlib.Path,
) -> None:
    """Verify git_push_adapter bounds exec_git by Deadline and preserves sandbox on timeout."""
    from dataclasses import replace

    from sourdough.composition import git_push_adapter

    seen_req_timeouts: list[float] = []
    seen_wait_timeouts: list[float | None] = []
    release_flags: list[bool] = []

    class _TimingOutGitExecHandle:
        def __init__(self, is_git: bool) -> None:
            self._is_git = is_git

        def wait(
            self,
            *,
            cancel_event: Any = None,
            timeout_seconds: float | None = None,
        ) -> ExecResult:
            del cancel_event
            if self._is_git:
                seen_wait_timeouts.append(timeout_seconds)
                return ExecResult(exit_code=124, stdout=b"", stderr=b"", timed_out=True)
            return ExecResult(exit_code=0, stdout=b"", stderr=b"")

        def kill(self) -> None:
            return None

    class _GitBudgetSandbox(_FailingReleaseSandbox):
        def start_exec(self, handle: SandboxHandle, request: ExecRequest) -> Any:
            del handle
            is_git = bool(request.argv and request.argv[0] == "git")
            if is_git:
                seen_req_timeouts.append(request.timeout_seconds)
            return _TimingOutGitExecHandle(is_git)

        def release(self, handle: SandboxHandle, *, destroy: bool = False) -> None:
            del handle
            release_flags.append(destroy)

    runner = AgentShiftRunner(
        sandbox=_GitBudgetSandbox(),
        adapter=_StubAdapter(),
        sessions=JsonlSessionStore(tmp_path / "sessions_git_fin"),
        git_pull=lambda *_: GitPullResult(commit_sha="a" * 40),
        git_push=git_push_adapter,
    )
    res = await runner.run_shift(replace(_sample_shift_input(), finalize_timeout_seconds=12.0))
    assert seen_req_timeouts and all(0.0 < t <= 12.0 for t in seen_req_timeouts)
    assert seen_wait_timeouts and all(t is not None and 0.0 < t <= 12.0 for t in seen_wait_timeouts)
    assert res.status == "failed"
    assert res.error_code == "finalize_deadline_expired"
    assert res.cleanup_incomplete is True
    assert release_flags == [False]


class _FailingDockerContainer:
    id = "cid-fail-destroy"
    status = "running"

    def __init__(self) -> None:
        self.labels = {
            "sourdough.instance_id": "inst-1",
            "sourdough.agent_id": "worker",
            "sourdough.run_token": "run-cur",
        }
        self.fail_once = True
        self.removed = False

    def put_archive(self, path: str, data: bytes) -> bool:
        del path, data
        return True

    def exec_run(self, *_args: object, **_kwargs: object) -> tuple[int, bytes]:
        return 0, b""

    def remove(self, *, force: bool = False) -> None:
        del force
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("docker daemon busy")
        self.removed = True


@pytest.mark.asyncio
async def test_docker_destroy_failure_surfaces_cleanup_incomplete(
    tmp_path: pathlib.Path,
) -> None:
    """Verify DockerSandboxRuntime.release(destroy=True) surfaces remove failure & retains retry."""
    ctr = _FailingDockerContainer()

    class _DockerApi:
        def exec_create(self, *_args: object, **_kwargs: object) -> dict[str, str]:
            return {"Id": "ex-1"}

        def exec_start(self, *_args: object, **_kwargs: object) -> Any:
            return iter([(b"", b"")])

        def exec_inspect(self, *_args: object, **_kwargs: object) -> dict[str, Any]:
            return {"Running": False, "ExitCode": 137}

    class _DockerContainers:
        def list(self, *, all: bool = False, filters: Any = None) -> list[Any]:
            del all, filters
            return []

        def run(self, *_args: object, **_kwargs: object) -> Any:
            return ctr

        def get(self, cid: str) -> Any:
            assert cid == ctr.id
            return ctr

    class _DockerClient:
        api = _DockerApi()
        containers = _DockerContainers()

    dk_rt = DockerSandboxRuntime(
        socket_proxy_url="http://docker-proxy:2375", client=_DockerClient()
    )
    dk_runner = AgentShiftRunner(
        sandbox=dk_rt,
        adapter=_StubAdapter(),
        sessions=JsonlSessionStore(tmp_path / "sessions_dk_fail"),
        git_pull=lambda *_: GitPullResult(commit_sha="a" * 40),
        git_push=lambda *_: GitPushResult(status="clean", commit_sha="a" * 40),
    )
    dk_res = await dk_runner.run_shift(_sample_shift_input(run_token="run-cur"))
    assert dk_res.status == "failed"
    assert dk_res.cleanup_incomplete is True
    assert ctr.removed is False
    # Container remains tracked for sweep_idle retry once the daemon recovers.
    assert dk_rt.sweep_idle(now_monotonic=10**12) == 1
    assert ctr.removed is True
