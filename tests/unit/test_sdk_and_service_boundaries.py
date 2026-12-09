"""Acceptance tests for Wave 4 Cohesive Architecture (REQ-REF-13..REQ-REF-16)."""

from __future__ import annotations

import ast
import http.server
import json
import pathlib
import threading
from collections.abc import Mapping, Sequence
from dataclasses import FrozenInstanceError
from typing import Any, ClassVar

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig
from pydantic import BaseModel, ValidationError
from tests.fakes.events import FakeEventTransport

from sourdough.company.admin.operations import (
    AdminAuditDeps,
    AdminProductionDeps,
    CompanyAdminAuditOps,
    CompanyAdminProductionOps,
)
from sourdough.company.admin.overview import import_legacy_board_ack
from sourdough.company.connectors.ingress import is_read_only_action
from sourdough.company.connectors.service import (
    ConnectorService,
    ConnectorServiceHooks,
    RegisterConnectorInput,
)
from sourdough.company.dispatch import compute_settlement_disposition
from sourdough.company.dispatch.wake_context import build_wake_context_md
from sourdough.company.events.causal import extract_batch_causal_context
from sourdough.company.gateway import ActionGateway
from sourdough.company.governance import PolicyService
from sourdough.company.governance.agents import AgentService, AgentServiceHooks, HireAgentInput
from sourdough.company.governance.audit import AuditService
from sourdough.company.governance.pause import OperationalPauseService
from sourdough.company.handlers import CoreCatalogDeps, build_core_action_catalog
from sourdough.company.ledger import LedgerLegInput, LedgerService, ManualTransactionInput
from sourdough.company.scheduler import TimerScheduler
from sourdough.company.work import (
    PublishCoordinator,
    PublishFlowInput,
    PublishResult,
    WorkBoardHooks,
    WorkBoardService,
)
from sourdough.foundation.config import (
    ConfigManager,
    ExecutionProfileConfig,
    SandboxPolicyConfig,
)
from sourdough.foundation.contracts.admin import (
    BoardOverviewDto,
    RepoFileEntryDto,
    RepoFilesDto,
)
from sourdough.foundation.contracts.connector import (
    ActionInvokeRequest,
    AuthContext,
    ConnectorActionSpec,
    ConnectorAdapter,
    ConnectorCapabilities,
    ConnectorViewSpec,
    HealthStatus,
    HttpClient,
    InvokeSucceeded,
    NormalizedInboundEvent,
    OAuthConfig,
    RawWebhookRequest,
    ReconcileConfirmedSucceeded,
)
from sourdough.foundation.contracts.proxy import ActionCallRequest
from sourdough.foundation.contracts.repos import RepoBranch
from sourdough.foundation.contracts.secrets import MaskedSecret
from sourdough.foundation.contracts.state import StateStore, UnitOfWork
from sourdough.foundation.contracts.state_models import (
    ConnectorOutboxRecord,
    InboxItemRecord,
    PolicyBindingRecord,
    PolicyRecord,
    PolicyStatementRecord,
    WorkItemRecord,
)
from sourdough.foundation.errors import (
    NotFoundError,
    PausedError,
    PreconditionFailedError,
    ValidationFailedError,
)
from sourdough.foundation.inbox_payload import (
    InboxPayloadEnvelope,
    classify_inbox_bucket,
    decode_inbox_payload,
    encode_inbox_payload,
    extract_inbox_work_id,
)
from sourdough.foundation.storage import SqlStateStore
from sourdough.foundation.work_branches import (
    branch_matches_work_item,
    extract_work_branches,
    normalize_work_branch,
    resolve_work_branch,
    work_branch_aliases,
)
from sourdough.runtime.proxy.body import dataclass_to_json_response
from sourdough.runtime.repos.local_git import LocalGitRepoStore
from sourdough.sdk.client import (
    ActionCallResponse,
    ActionClientError,
    ActionDescribeResponse,
    ActionListResponse,
    ActionResponse,
    SourdoughClient,
)

ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "sourdough"


class _FixedClock:
    def __init__(self, now: int) -> None:
        self._now = now

    def now_ns(self) -> int:
        return self._now


class _SeqIdGen:
    def __init__(self) -> None:
        self._n = 0

    def new_id(self, prefix: str = "") -> str:
        self._n += 1
        return f"{prefix}-{self._n}" if prefix else f"id-{self._n}"


class _CountingStateStore:
    """Wrapper counting write UoW scopes to assert single-UoW atomic mutations + audits."""

    backend_name = "sqlite_counting"

    def __init__(self, inner: StateStore) -> None:
        self._inner = inner
        self.write_uow_count = 0

    def begin_read(self) -> UnitOfWork:
        return self._inner.begin_read()

    def begin_write(self) -> UnitOfWork:
        self.write_uow_count += 1
        return self._inner.begin_write()

    def close(self) -> None:
        self._inner.close()


class _MemorySecretStore:
    store_name = "memory"

    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    def has_secret(self, secret_ref: str) -> bool:
        return secret_ref in self._data

    def resolve_secret(self, secret_ref: str) -> MaskedSecret:
        return MaskedSecret(self._data[secret_ref])

    def put_secret(self, key: str, secret: str) -> str:
        self._data[key] = secret
        return key

    def delete_secret(self, key: str) -> bool:
        return self._data.pop(key, None) is not None


class _DummyAdapterConfig(BaseModel):
    base_url: str = "https://example.test"


class _DummyConnectorAdapter:
    adapter_type = "dummy_wave4"
    category = "test"
    capabilities = ConnectorCapabilities(supports_reconcile=True)

    def config_schema(self) -> type[BaseModel]:
        return _DummyAdapterConfig

    def oauth_config(self, config: BaseModel | None = None) -> OAuthConfig:
        return OAuthConfig(
            authorize_url="https://auth.example.test/authorize",
            token_url="https://auth.example.test/token",
            scopes=("read", "write"),
            pkce_required=True,
        )

    def static_actions(self, config: BaseModel) -> Sequence[ConnectorActionSpec]:
        del config
        return (
            ConnectorActionSpec(
                name="ping",
                summary="Read-only ping",
                input_schema={"type": "object"},
                read_only_hint=True,
            ),
        )

    async def health_check(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> HealthStatus:
        del config, http, auth
        return HealthStatus(ok=True, detail="ok")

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
    ) -> InvokeSucceeded:
        del config, http, auth
        return InvokeSucceeded(data={"echo": request.action_name})

    async def reconcile(
        self,
        config: BaseModel,
        idempotency_key: str,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> ReconcileConfirmedSucceeded:
        del config, http, auth
        return ReconcileConfirmedSucceeded(
            external_ref_id=f"ext-{idempotency_key}",
            data={"reconciled": True},
        )

    async def parse_webhook(
        self,
        config: BaseModel,
        raw_request: RawWebhookRequest,
        *,
        webhook_auth: AuthContext | None,
    ) -> Sequence[NormalizedInboundEvent]:
        del config, raw_request, webhook_auth
        return ()

    def list_views(self, config: BaseModel | None = None) -> Sequence[ConnectorViewSpec]:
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
        return {}


def _make_config_manager(tmp_path: pathlib.Path) -> ConfigManager:
    cfg_mgr = ConfigManager(tmp_path / "config.json", environ={})
    snap = cfg_mgr.get()
    cfg_mgr.patch(
        {
            "execution_profiles": {
                "default": ExecutionProfileConfig(
                    adapter="acp",
                    provider="openai_codex",
                    model="gpt-test",
                ).model_dump(mode="json")
            }
        },
        base_hash=snap.base_hash,
    )
    return cfg_mgr


def _seed_agent_and_allow_all(
    state: StateStore, agents: AgentService, agent_id: str = "ceo"
) -> None:
    agents.hire(
        HireAgentInput(
            agent_id=agent_id,
            name="Chief Executive",
            role="CEO",
            mission="Lead company operations.",
            execution_profile_ref="default",
            actor_id="board:owner",
        )
    )
    with state.begin_write() as uow:
        uow.policies.upsert_policy(
            PolicyRecord(
                policy_id="pol-allow-all",
                name="allow-all",
                description="Allow all actions",
                version=1,
                created_by="board:owner",
                created_at_ns=1,
                updated_at_ns=1,
            ),
            (
                PolicyStatementRecord(
                    statement_id="st-1",
                    policy_id="pol-allow-all",
                    effect="allow",
                    action_pattern="*",
                    resource_pattern="*",
                ),
            ),
        )
        uow.policies.bind_policy(
            PolicyBindingRecord(
                binding_id="bind-ceo",
                subject_id=f"agent:{agent_id}",
                policy_id="pol-allow-all",
                binding_kind="grant",
                resource_scope="*",
                granted_by="board:owner",
                created_at_ns=1,
            )
        )
        uow.commit()


# ---------------------------------------------------------------------------
# REQ-REF-13: Admin DTOs, Tier 0 Codecs, PublishResult, Config & SDK Client
# ---------------------------------------------------------------------------


def test_req_ref_13_admin_dto_serialization_and_branch_codec() -> None:
    overview = BoardOverviewDto(
        instance_id="inst-1",
        company_name="Acme",
        agent_count=2,
        retired_agent_count=1,
        active_pauses=("company:all",),
        active_shifts=1,
        board_decision_count=3,
        board_elicitation_count=1,
        triage_count=0,
        pending_outcomes_count=1,
        exception_count=0,
        outcome_unknown_count=0,
        dead_letter_count=0,
        pending_branch_count=2,
        next_scheduled_wake_ns=123456,
        board_ack_at_ns=999,
    )
    resp = dataclass_to_json_response(overview, status_code=200)
    body = json.loads(bytes(resp.body).decode("utf-8"))
    assert resp.status_code == 200
    assert body["instance_id"] == "inst-1"
    assert body["active_pauses"] == ["company:all"]
    assert body["board_ack_at_ns"] == 999

    files_dto = RepoFilesDto(
        ref="main",
        prefix="docs",
        files=(RepoFileEntryDto(path="docs/a.md", kind="file", size_bytes=12),),
    )
    files_body = json.loads(bytes(dataclass_to_json_response(files_dto).body).decode("utf-8"))
    assert files_body == {
        "ref": "main",
        "prefix": "docs",
        "files": [{"path": "docs/a.md", "kind": "file", "size_bytes": 12}],
    }

    assert normalize_work_branch("branch:work/ceo/launch") == "work/ceo/launch"
    assert normalize_work_branch("  work/ceo/launch  ") == "work/ceo/launch"
    assert normalize_work_branch("main") is None
    links_json = json.dumps(["branch:work/w-1", "work/w-1", "https://example.test"])
    assert extract_work_branches(links_json) == ("work/w-1",)
    aliases = work_branch_aliases(links_json, "eng")
    assert "work/w-1" in aliases
    assert "work/eng/w-1" in aliases
    assert resolve_work_branch(links_json, "eng", existing_branches=("work/eng/w-1",)) == (
        "work/eng/w-1"
    )
    assert branch_matches_work_item("work/eng/w-1", links_json=links_json, assignee_id="eng")
    # Alias expansion MUST stay directional: never strip agent prefix from work/<agent>/<slug>.
    scoped_json = json.dumps(["work/eng/w-1"])
    assert work_branch_aliases(scoped_json, "eng") == {"work/eng/w-1"}
    assert not branch_matches_work_item("work/w-1", links_json=scoped_json, assignee_id="eng")


def test_req_ref_13_inbox_payload_codec_and_legacy_tolerance() -> None:
    env = InboxPayloadEnvelope(
        source="admin.steer",
        actor_id="board:owner",
        resource_ref="work:W-42",
        correlation_id="corr-1",
        causation_id="ev-0",
        loop_depth=2,
        payload={"message": "Focus on W-42", "work_id": "W-42"},
    )
    encoded = encode_inbox_payload(env)
    decoded = decode_inbox_payload(encoded)
    assert decoded.source == "admin.steer"
    assert decoded.actor_id == "board:owner"
    assert decoded.loop_depth == 2
    assert decoded.payload["message"] == "Focus on W-42"
    assert extract_inbox_work_id(encoded) == "W-42"
    assert classify_inbox_bucket("board.steer", encoded) == "work:W-42"

    legacy = json.dumps({"work_id": "W-7", "note": "legacy flat payload"})
    legacy_decoded = decode_inbox_payload(legacy)
    assert legacy_decoded.payload["work_id"] == "W-7"
    assert extract_inbox_work_id(legacy) == "W-7"
    assert classify_inbox_bucket("work.updated", legacy) == "work:W-7"


@pytest.mark.asyncio
async def test_req_ref_13_steer_canonical_envelope(tmp_path: pathlib.Path) -> None:
    cfg_mgr = _make_config_manager(tmp_path)
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    clock = _FixedClock(10_000)
    ids = _SeqIdGen()
    transport = FakeEventTransport()
    audit = AuditService(state=state, clock=clock, ids=ids)
    repo = LocalGitRepoStore(tmp_path / "repo")
    agents = AgentService(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        hooks=AgentServiceHooks(clock=clock, audit=audit),
    )
    _seed_agent_and_allow_all(state, agents, "ceo")

    counting = _CountingStateStore(state)
    audit_ops = CompanyAdminAuditOps(
        AdminAuditDeps(
            state=counting,
            repo=repo,
            transport=transport,
            audit=AuditService(state=counting, clock=clock, ids=ids),
            clock=clock,
            ids=ids,
        )
    )
    steer_dto = await audit_ops.steer_agent(
        "ceo",
        mode="follow_up",
        message="Review deliverable W-99",
        actor_id="board:owner",
    )
    assert steer_dto.inbox_item_id != ""
    assert counting.write_uow_count == 1

    with state.begin_read() as ro:
        items = ro.scheduler.list_inbox_items(agent_id="ceo", limit=10)
        audits = ro.audit.list_entries(limit=10)
    assert len(items) == 1
    assert any(a.action == "agent.steer" for a in audits)
    raw = items[0].event_payload_json
    decoded = decode_inbox_payload(raw)
    assert decoded.source == "board"
    assert decoded.payload["message"] == "Review deliverable W-99"
    assert classify_inbox_bucket(items[0].topic, raw) == "ops"
    loop_depth, corr_id, _caus_id = extract_batch_causal_context(items)
    assert loop_depth == 0
    assert corr_id != ""
    assert isinstance(build_wake_context_md(state, items), str)
    state.close()


@pytest.mark.asyncio
async def test_req_ref_13_publish_result_and_config_hardening(tmp_path: pathlib.Path) -> None:
    cfg_mgr = _make_config_manager(tmp_path)
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    clock = _FixedClock(10_000)
    ids = _SeqIdGen()
    transport = FakeEventTransport()
    repo = LocalGitRepoStore(tmp_path / "repo")
    repo.ensure_repo()
    wt = tmp_path / "wt"
    repo._git(["clone", str(repo.bare_repo_path), str(wt)], cwd=tmp_path)
    repo._git(["checkout", "-b", "work/ceo/demo"], cwd=wt)
    (wt / "deliverable.md").write_text("# Deliverable\n", encoding="utf-8")
    repo._git(["add", "deliverable.md"], cwd=wt)
    repo._git(["-c", "user.name=CEO", "-c", "user.email=ceo@test", "commit", "-m", "demo"], cwd=wt)
    repo._git(["push", "origin", "work/ceo/demo"], cwd=wt, env_extra={"SOURDOUGH_BYPASS_HOOK": "1"})
    work_board = WorkBoardService(
        state=state,
        transport=transport,
        clock=clock,
        ids=ids,
        hooks=WorkBoardHooks(repo=repo, config_provider=lambda: cfg_mgr.get().config),
    )
    publisher = PublishCoordinator(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        repo=repo,
        work_board=work_board,
        transport=transport,
        clock=clock,
    )
    pub_res = await publisher.publish(
        PublishFlowInput(mode="propose", branch="work/ceo/demo", actor_id="agent:ceo", dry_run=True)
    )
    assert isinstance(pub_res, PublishResult)
    assert pub_res.to_action_data()["status"] == "dry_run"
    assert pub_res.to_action_data()["branch"] == "work/ceo/demo"
    assert pub_res.to_action_data()["changed_files"] == ["deliverable.md"]

    with pytest.raises(ValidationError):
        ExecutionProfileConfig(
            adapter="acp",
            provider="openai_codex",
            model="gpt-test",
            **{"resource_limits": {"memory_mb": 512}},  # type: ignore[arg-type]
        )
    with pytest.raises(ValidationError):
        SandboxPolicyConfig(**{"allowed_endpoints": ["example.com"]})  # type: ignore[arg-type]
    state.close()


class _StatusTestHandler(http.server.BaseHTTPRequestHandler):
    mode: ClassVar[str] = "ok"
    status_to_return: ClassVar[int] = 200
    body_to_return: ClassVar[dict[str, Any]] = {}

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _reply(self, status: int, payload: dict[str, Any], content_type: str) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.mode == "error":
            ct = (
                "application/problem+json" if "title" in self.body_to_return else "application/json"
            )
            self._reply(self.status_to_return, self.body_to_return, ct)
            return
        if self.path.startswith("/v1/actions/"):
            self._reply(
                200,
                {"ok": True, "action": "work.list", "data": {"name": "work.list"}, "meta": {}},
                "application/json",
            )
            return
        self._reply(
            200,
            {"ok": True, "data": {"actions": [{"name": "work.list"}]}, "meta": {}},
            "application/json",
        )

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        _ = self.rfile.read(length)
        if self.mode == "error":
            ct = (
                "application/problem+json" if "title" in self.body_to_return else "application/json"
            )
            self._reply(self.status_to_return, self.body_to_return, ct)
            return
        self._reply(
            200,
            {"ok": True, "action": "work.list", "data": {"items": []}, "meta": {"trace_id": "t-1"}},
            "application/json",
        )


def test_req_ref_13_sdk_frozen_responses_and_status_error_mapping() -> None:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StatusTestHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = SourdoughClient(gateway_url=f"http://127.0.0.1:{port}", shift_token="tok")
        _StatusTestHandler.mode = "ok"
        listed = client.list_actions()
        described = client.describe("work.list")
        called = client.call("work.list")
        assert isinstance(listed, ActionListResponse)
        assert isinstance(described, ActionDescribeResponse)
        assert isinstance(called, ActionCallResponse)
        assert isinstance(called, ActionResponse)
        assert called["action"] == "work.list"
        with pytest.raises(FrozenInstanceError):
            called.ok = False  # type: ignore[misc]

        matrix = [
            (401, "unauthorized", False),
            (403, "policy_denied", False),
            (404, "not_found", False),
            (409, "precondition_failed", False),
            (422, "validation_error", False),
            (429, "rate_limited", True),
            (503, "paused", False),
            (504, "outcome_unknown", False),
            (500, "outcome_unknown", False),
        ]
        _StatusTestHandler.mode = "error"
        for status, expected_code, expected_retryable in matrix:
            _StatusTestHandler.status_to_return = status
            _StatusTestHandler.body_to_return = {
                "title": f"HTTP {status}",
                "detail": f"Problem detail for {status}",
                "trace_id": f"tr-{status}",
            }
            with pytest.raises(ActionClientError) as exc_info:
                client.call("work.list")
            err = exc_info.value
            assert err.code == expected_code
            assert err.retryable is expected_retryable
            assert err.status_code == status
            assert err.trace_id == f"tr-{status}"
            assert f"Problem detail for {status}" in err.message
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# REQ-REF-14: Domain Service Ownership, Atomic Audits & Deleted Shims
# ---------------------------------------------------------------------------


def test_req_ref_14_handler_ownership_deleted_shims_and_retire_result(
    tmp_path: pathlib.Path,
) -> None:
    assert not (SRC / "runtime" / "events" / "topic.py").exists()
    assert not (SRC / "company" / "ledger" / "settlement.py").exists()
    assert not (SRC / "company" / "admin" / "production_recovery.py").exists()

    for rel in (
        "company/handlers/finance.py",
        "company/handlers/scheduling.py",
        "company/handlers/governance.py",
    ):
        tree = ast.parse((SRC / rel).read_text(encoding="utf-8"))
        write_calls = [
            node.func.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "begin_write"
        ]
        assert write_calls == [], f"{rel} must delegate writes through domain services"

    cfg_mgr = _make_config_manager(tmp_path)
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    clock = _FixedClock(50_000)
    ids = _SeqIdGen()
    transport = FakeEventTransport()
    timers = TimerScheduler(state=state, transport=transport, clock=clock, ids=ids)
    agents = AgentService(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        hooks=AgentServiceHooks(clock=clock),
    )
    _seed_agent_and_allow_all(state, agents, "ceo")

    with pytest.raises(ValidationFailedError):
        timers.upsert_subscription(
            agent_id="ceo", label="bad-star", topic_pattern="*", assigned_by="board:owner"
        )
    with pytest.raises(ValidationFailedError):
        timers.upsert_subscription(
            agent_id="ceo", label="bad-gt", topic_pattern=">", assigned_by="board:owner"
        )
    sub = timers.upsert_subscription(
        agent_id="ceo", label="ok", topic_pattern="work.updated", assigned_by="board:owner"
    )
    assert sub.topic_pattern == "work.updated"

    agents.hire(
        HireAgentInput(
            agent_id="eng-1",
            name="Engineer One",
            role="Engineer",
            mission="Build features.",
            execution_profile_ref="default",
            actor_id="board:owner",
        )
    )
    with state.begin_write() as uow:
        uow.collab.create_work_item(
            WorkItemRecord(
                work_id="W-ORPHAN",
                title="Active eng work",
                description="desc",
                priority=1,
                status="in_progress",
                assignee_id="eng-1",
                created_by="ceo",
                links_json="[]",
                version=1,
                created_at_ns=50_000,
                updated_at_ns=50_000,
            )
        )
        uow.commit()

    retire_res = agents.retire("eng-1", actor_id="board:owner", reason="reorg")
    assert retire_res.agent.status == "retired"
    assert retire_res.orphaned_work_ids == ("W-ORPHAN",)
    assert retire_res.ceo_active is True
    state.close()


def _seed_recovery_rows(state: StateStore, connector_id: str) -> None:
    with state.begin_write() as uow:
        for item_id, ev_id, st_val, att in (
            ("inb-1", "ev-1", "dead_letter", 5),
            ("inb-2", "ev-2", "queued", 0),
        ):
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    item_id=item_id,
                    agent_id="ceo",
                    event_id=ev_id,
                    topic="work.updated",
                    event_payload_json="{}",
                    priority=0,
                    state=st_val,  # type: ignore[arg-type]
                    attempt_count=att,
                    next_attempt_at_ns=1,
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
        for ob_id, idem in (("ob-1", "idem-ob-1"), ("ob-2", "idem-ob-2")):
            uow.connectors.prepare_outbox(
                ConnectorOutboxRecord(
                    outbox_id=ob_id,
                    connector_id=connector_id,
                    action_name="write",
                    actor_id="agent:ceo",
                    idempotency_key=idem,
                    request_hash=f"h-{ob_id}",
                    state="outcome_unknown",
                    attempt_count=1,
                    request_redacted_json="{}",
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
        uow.commit()


def _build_prod_stack(
    tmp_path: pathlib.Path,
) -> tuple[SqlStateStore, _CountingStateStore, ConnectorService, CompanyAdminProductionOps]:
    cfg_mgr = _make_config_manager(tmp_path)
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    clock = _FixedClock(100_000)
    ids = _SeqIdGen()
    transport = FakeEventTransport()
    repo = LocalGitRepoStore(tmp_path / "repo")
    repo.ensure_repo()
    agents = AgentService(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        hooks=AgentServiceHooks(clock=clock),
    )
    _seed_agent_and_allow_all(state, agents, "ceo")
    counting = _CountingStateStore(state)
    audit = AuditService(state=counting, clock=clock, ids=ids)
    work_board = WorkBoardService(
        state=counting,
        transport=transport,
        clock=clock,
        ids=ids,
        hooks=WorkBoardHooks(repo=repo, config_provider=lambda: cfg_mgr.get().config, audit=audit),
    )
    adapters: dict[str, ConnectorAdapter] = {"dummy_wave4": _DummyConnectorAdapter()}
    connectors = ConnectorService(
        state=counting,
        secrets=_MemorySecretStore(),
        transport=transport,
        adapters=adapters,
        hooks=ConnectorServiceHooks(audit=audit, clock=clock, ids=ids),
    )
    connectors.register_connector(
        RegisterConnectorInput(
            name="demo",
            adapter_type="dummy_wave4",
            ledger_authority="none",
            config={"base_url": "https://example.test"},
            auth_kind="none",
        )
    )
    prod = CompanyAdminProductionOps(
        AdminProductionDeps(
            state=counting,
            repo=repo,
            config_mgr=cfg_mgr,
            pause=OperationalPauseService(),
            work_board=work_board,
            connectors=connectors,
            transport=transport,
            audit=audit,
            clock=clock,
            ids=ids,
        )
    )
    return state, counting, connectors, prod


@pytest.mark.asyncio
async def test_req_ref_14_and_15_atomic_audits_and_durable_board_state(
    tmp_path: pathlib.Path,
) -> None:
    state, counting, connectors, prod = _build_prod_stack(tmp_path)
    try:
        counting.write_uow_count = 0
        ack_dto = await prod.ack_board_visit(ack_at_ns=123_456, actor_id="board:owner")
        assert ack_dto.ack_at_ns == 123_456
        assert counting.write_uow_count == 1
        assert not (tmp_path / "board_ack.json").exists()
        assert (await prod.get_overview()).board_ack_at_ns == 123_456
        # Second upsert exercises ON CONFLICT DO UPDATE atomically.
        ack_dto2 = await prod.ack_board_visit(ack_at_ns=234_567, actor_id="board:owner")
        assert ack_dto2.ack_at_ns == 234_567
        assert (await prod.get_overview()).board_ack_at_ns == 234_567

        counting.write_uow_count = 0
        patched = await prod.patch_connector("demo", {"status": "disabled"}, actor_id="board:owner")
        assert patched.status == "disabled"
        assert counting.write_uow_count == 1

        _seed_recovery_rows(state, connectors.get_connector("demo").connector_id)
        for coro in (
            prod.retry_inbox("inb-1", actor_id="board:owner"),
            prod.cancel_inbox("inb-2", actor_id="board:owner"),
            prod.resolve_outbox("ob-1", outcome="failed", reason="manual", actor_id="board:owner"),
            connectors.reconcile_outbox(
                "demo", idempotency_key="idem-ob-2", actor_id="board:owner"
            ),
        ):
            counting.write_uow_count = 0
            await coro
            assert counting.write_uow_count == 1

        with state.begin_read() as ro:
            audit_actions = {a.action for a in ro.audit.list_entries(limit=50)}
        assert {
            "board.ack",
            "connector.patch",
            "inbox.retry",
            "inbox.cancel",
            "outbox.resolve",
            "connector.demo.reconcile",
        }.issubset(audit_actions)
    finally:
        state.close()


@pytest.mark.asyncio
async def test_req_ref_15_connector_oauth_pkce_lifecycle(tmp_path: pathlib.Path) -> None:
    state, _counting, _connectors, prod = _build_prod_stack(tmp_path)
    try:
        start_dto = await prod.start_connector_oauth("demo")
        assert "code_challenge=" in start_dto.authorize_url
        assert start_dto.pkce_required is True
        with pytest.raises(PreconditionFailedError, match="token exchange is not configured"):
            await prod.callback_connector_oauth(
                "demo", code="abc", state=start_dto.state, actor_id="board:owner"
            )
        with pytest.raises(ValidationFailedError):
            await prod.callback_connector_oauth(
                "demo", code="abc", state=start_dto.state, actor_id="board:owner"
            )
    finally:
        state.close()


def test_req_ref_15_alembic_0005_board_ack_upgrade_idempotent_and_downgrade(
    tmp_path: pathlib.Path,
) -> None:
    db_path = tmp_path / "alembic_0005.db"
    alembic_dir = SRC / "foundation" / "storage" / "alembic"
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(alembic_dir))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    command.upgrade(cfg, "head")
    eng = sa.create_engine(f"sqlite:///{db_path}")
    try:
        tables_head = set(sa.inspect(eng).get_table_names()) - {"alembic_version"}
        assert len(tables_head) == 22
        assert "board_state" in tables_head
        assert "artifacts" in tables_head
        assert "approval_requests" in tables_head
        assert "operational_signals" in tables_head

        # Downgrading to 0004 drops operational_signals, approval_requests, artifacts & board_state.
        command.downgrade(cfg, "0004_work_centric_os")
        tables_down = set(sa.inspect(eng).get_table_names()) - {"alembic_version"}
        assert "board_state" not in tables_down
        assert "artifacts" not in tables_down
        assert "approval_requests" not in tables_down
        assert "operational_signals" not in tables_down
        assert len(tables_down) == 18

        # Upgrading back from 0004 -> head recreates all 22 core tables.
        command.upgrade(cfg, "head")
        tables_reup = set(sa.inspect(eng).get_table_names()) - {"alembic_version"}
        assert len(tables_reup) == 22
        assert "board_state" in tables_reup
        assert "artifacts" in tables_reup
        assert "approval_requests" in tables_reup
        assert "operational_signals" in tables_reup

        # Idempotent check: stamping 0004 while tables already exist & upgrading to head.
        command.stamp(cfg, "0004_work_centric_os")
        command.upgrade(cfg, "head")
        tables_idem = set(sa.inspect(eng).get_table_names()) - {"alembic_version"}
        assert len(tables_idem) == 22
        assert "board_state" in tables_idem

        command.downgrade(cfg, "0001_core_20_tables")
        command.upgrade(cfg, "head")
        tables_full = set(sa.inspect(eng).get_table_names()) - {"alembic_version"}
        assert len(tables_full) == 22
        assert "board_state" in tables_full
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# REQ-REF-16: Fail-Closed Connector, Pure Dispatch Inputs & Gateway Predicate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_req_ref_16_connector_fail_closed_pure_dispatch_and_gateway_predicate(
    tmp_path: pathlib.Path,
) -> None:
    with pytest.raises(NotFoundError, match="not registered"):
        is_read_only_action(None, connector_name="demo", action_name="unknown")

    # AST purity verification for pure dispatch input & settlement functions (zero DB/Session I/O).
    pure_dispatch_fns = {
        "build_shift_input",
        "build_wake_context_options",
        "resolve_execution_profile",
        "resolve_execution_profile_ref",
        "resolve_shift_max_turns",
        "build_sandbox_policy",
        "to_shift_triggers",
        "build_shift_started_spec",
        "build_shift_finished_spec",
        "build_sync_conflict_spec",
        "build_consolidation_flagged_spec",
        "compute_settlement_disposition",
        "retry_backoff_seconds",
        "classify_shift_exception",
        "is_permanent_shift_error",
    }
    found_pure_fns: set[str] = set()
    io_attrs: set[str] = set()
    for mod_name in ("consolidation.py", "dispatcher.py"):
        mod_tree = ast.parse((SRC / "company" / "dispatch" / mod_name).read_text(encoding="utf-8"))
        for stmt in mod_tree.body:
            if isinstance(stmt, ast.FunctionDef) and stmt.name in pure_dispatch_fns:
                found_pure_fns.add(stmt.name)
                io_attrs.update(
                    node.func.attr
                    for node in ast.walk(stmt)
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                )
    assert found_pure_fns == pure_dispatch_fns
    assert not (io_attrs & {"begin_read", "begin_write", "get_session", "list_sessions"})

    # Pure compute_settlement_disposition unit tests.
    it = InboxItemRecord(
        item_id="i-1",
        agent_id="ceo",
        event_id="e-1",
        topic="work.updated",
        event_payload_json="{}",
        priority=0,
        state="running",
        attempt_count=2,
        next_attempt_at_ns=1,
        created_at_ns=1,
        updated_at_ns=1,
    )
    ok_disp = compute_settlement_disposition(
        (it,), shift_status="succeeded", finished_ns=1000, max_inbox_attempts=3
    )
    assert ok_disp.final_inbox_state == "done"
    retry_disp = compute_settlement_disposition(
        (it,), shift_status="failed", finished_ns=1000, max_inbox_attempts=3
    )
    assert retry_disp.final_inbox_state == "queued"
    assert retry_disp.next_attempt_at_ns > 1000
    dl_disp = compute_settlement_disposition(
        (it,), shift_status="failed", finished_ns=1000, max_inbox_attempts=2
    )
    assert dl_disp.final_inbox_state == "dead_letter"

    # Gateway uses ActionSpec.is_read_only_fn without hardcoding "ledger.accounts".
    gateway_src = (SRC / "company" / "gateway.py").read_text(encoding="utf-8")
    assert '"ledger.accounts"' not in gateway_src
    assert "'ledger.accounts'" not in gateway_src

    cfg_mgr = _make_config_manager(tmp_path)
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    clock = _FixedClock(1_000)
    ids = _SeqIdGen()
    transport = FakeEventTransport()
    repo = LocalGitRepoStore(tmp_path / "repo")
    pause = OperationalPauseService()
    policies = PolicyService(state=state, config_provider=lambda: cfg_mgr.get().config)
    agents = AgentService(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        hooks=AgentServiceHooks(clock=clock),
    )
    _seed_agent_and_allow_all(state, agents, "ceo")
    work_board = WorkBoardService(
        state=state,
        transport=transport,
        clock=clock,
        ids=ids,
        hooks=WorkBoardHooks(repo=repo, config_provider=lambda: cfg_mgr.get().config),
    )
    timers = TimerScheduler(state=state, transport=transport, clock=clock, ids=ids)
    ledger = LedgerService(
        state=state, config_provider=lambda: cfg_mgr.get().config, clock=clock, ids=ids
    )
    catalog = build_core_action_catalog(
        CoreCatalogDeps(
            state=state,
            config_provider=lambda: cfg_mgr.get().config,
            repo=repo,
            pause=pause,
            policies=policies,
            agents=agents,
            work_board=work_board,
            timers=timers,
            ledger=ledger,
            transport=transport,
            clock=clock,
            ids=ids,
        )
    )
    gateway = ActionGateway(catalog=catalog, policies=policies, pause=pause)
    pause.engage("company:all", reason="maintenance", actor_id="board:owner")

    # Board read-only ledger.accounts(mode="list") succeeds during Operational Pause.
    list_res = await gateway.call_action(
        ActionCallRequest(
            action="ledger.accounts",
            args={"mode": "list"},
            actor_id="board:owner",
        )
    )
    assert "accounts" in list_res.data

    # Mutating ledger.accounts(mode="create") is rejected by OperationalPauseService.
    with pytest.raises(PausedError):
        await gateway.call_action(
            ActionCallRequest(
                action="ledger.accounts",
                args={"mode": "create", "code": "1000", "name": "Cash", "account_type": "asset"},
                actor_id="board:owner",
            )
        )

    assert isinstance(
        RepoBranch(name="work/ceo/demo", sha="abc", timestamp_ns=1, subject="init", kind="work"),
        RepoBranch,
    )
    state.close()


def test_ledger_list_transactions_paginates_before_loading_entries(
    tmp_path: pathlib.Path,
) -> None:
    cfg_mgr = _make_config_manager(tmp_path)
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    clock = _FixedClock(1_000)
    ids = _SeqIdGen()
    ledger = LedgerService(
        state=state, config_provider=lambda: cfg_mgr.get().config, clock=clock, ids=ids
    )
    cash = ledger.create_account(code="1000", name="Cash", account_type="asset")
    rev = ledger.create_account(code="4000", name="Revenue", account_type="revenue")
    for idx in range(5):
        ledger.post_manual_transaction(
            ManualTransactionInput(
                status="posted",
                idempotency_key=f"tx-k-{idx}",
                description=f"Sale {idx}",
                actor_id="board:owner",
                source_ref="manual",
                entries=(
                    LedgerLegInput(cash.account_id, "debit", 100, "USD"),
                    LedgerLegInput(rev.account_id, "credit", 100, "USD"),
                ),
            )
        )
    page, nxt, entries_by_tx = ledger.list_transactions(limit=2)
    assert len(page) == 2
    assert nxt is not None
    assert set(entries_by_tx.keys()) == {t.tx_id for t in page}
    assert len(entries_by_tx) == 2
    state.close()


@pytest.mark.asyncio
async def test_legacy_board_ack_import_preserves_upgrade_and_never_overwrites(
    tmp_path: pathlib.Path,
) -> None:
    state, _counting, _connectors, prod = _build_prod_stack(tmp_path)
    try:
        legacy_file = tmp_path / "state" / "board_ack.json"
        legacy_file.parent.mkdir(parents=True, exist_ok=True)
        legacy_file.write_text(
            json.dumps({"ack_at_ns": 77_000, "actor_id": "board:legacy"}), encoding="utf-8"
        )
        imported = import_legacy_board_ack(state, tmp_path, clock=_FixedClock(90_000))
        assert imported is not None
        assert imported.ack_at_ns == 77_000
        assert imported.ack_by == "board:legacy"
        digest = await prod.get_digest()
        assert digest.ack_at_ns == 77_000
        assert digest.since_ns == 77_000

        # Updating DB ack and re-running import MUST NOT overwrite the newer DB acknowledgement.
        await prod.ack_board_visit(ack_at_ns=99_000, actor_id="board:owner")
        reimported = import_legacy_board_ack(state, tmp_path, clock=_FixedClock(100_000))
        assert reimported is not None
        assert reimported.ack_at_ns == 99_000
        assert reimported.ack_by == "board:owner"
    finally:
        state.close()
