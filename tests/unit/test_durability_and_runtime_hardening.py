"""Regression tests for zero-IO config/budgets, durability, outbox backoff, PKCE, and cleanup."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import pathlib
import stat
from collections.abc import AsyncIterator, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from alembic import command as alembic_cmd
from alembic.config import Config as AlembicConfig
from pydantic import BaseModel, ValidationError
from sqlalchemy import create_engine, inspect, text
from tests.fakes.events import FakeEventTransport

from sourdough.agent.state_dir import render_layer1_system_md, render_shift_prompt
from sourdough.company.admin.bootstrap import build_portable_export
from sourdough.company.admin.oauth import (
    MAX_PENDING_OAUTH_STATES,
    OAUTH_STATE_TTL_NS,
    ConnectorOAuthService,
)
from sourdough.company.budgets import (
    BudgetGuardDeps,
    BudgetOverrideRequest,
    CompanyBudgetGuard,
    parse_agent_budget_override,
)
from sourdough.company.connectors.outbox import (
    MAX_OUTBOX_RECONCILE_ATTEMPTS,
    OUTBOX_RECONCILE_BACKOFF_SECONDS,
)
from sourdough.company.connectors.service import (
    ConnectorService,
    ConnectorServiceHooks,
    RegisterConnectorInput,
)
from sourdough.company.connectors.stream_runner import (
    ConnectorStreamManager,
    StreamManagerDeps,
    StreamTarget,
)
from sourdough.company.dispatch.context_vm import SessionLifecycleTracker
from sourdough.company.dispatch.dispatcher import CompanyDispatcher, DispatcherHooks
from sourdough.company.events import EventRouter
from sourdough.company.gateway import ActionGateway
from sourdough.company.governance.agents import AgentService, AgentServiceHooks, HireAgentInput
from sourdough.company.governance.pause import OperationalPauseService, PauseHooks
from sourdough.company.governance.policy_service import PolicyService, PolicyServiceHooks
from sourdough.company.ledger.service import LedgerService
from sourdough.company.loop import ControlPlaneOrchestrator, OrchestratorDeps
from sourdough.company.scheduler import TimerScheduler
from sourdough.company.work import (
    CreateWorkInput,
    UpdateWorkInput,
    WorkBoardHooks,
    WorkBoardService,
)
from sourdough.foundation.config import (
    ConfigManager,
    EventsConfig,
    ExecutionProfileConfig,
    RuntimeConfig,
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
    InvokeUnknown,
    NormalizedInboundEvent,
    OAuthConfig,
    RawWebhookRequest,
    ReconcileConfirmedSucceeded,
    ReconcileOutcome,
    ReconcileStillPending,
    ReconcileUnsupported,
    StreamOpenSpec,
    WebhookParseResult,
)
from sourdough.foundation.contracts.execution import (
    SessionRecord,
    ShiftExecutionInput,
    ShiftExecutionResult,
    ShiftReceipt,
)
from sourdough.foundation.contracts.proxy import ActionCallRequest, UsageRecordInput
from sourdough.foundation.contracts.sandbox import RepoMountSpec, SandboxPolicy
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    ConnectorOutboxRecord,
    ConnectorRecord,
    InboxItemRecord,
    ShiftRecord,
)
from sourdough.foundation.errors import (
    OutcomeUnknownError,
    PolicyDeniedError,
    PreconditionFailedError,
    ValidationFailedError,
)
from sourdough.foundation.lru import BoundedLru
from sourdough.foundation.oauth import SingleFlightRefresher
from sourdough.foundation.storage.engine import SqlStateStore
from sourdough.foundation.storage.stores_ledger import SqlLedgerStore
from sourdough.runtime.proxy.tokens import ShiftTokenRegistry
from sourdough.runtime.repos.local_git import LocalGitRepoStore
from sourdough.runtime.sandbox.docker import DockerSandboxRuntime
from sourdough.runtime.secrets.env import EnvSecretStore
from sourdough.runtime.secrets.file import FileSecretStore


class _FakeClock:
    def __init__(self, now_ns: int = 1_770_033_600_000_000_000) -> None:
        self._now = now_ns

    def now_ns(self) -> int:
        return self._now

    def advance_ns(self, delta_ns: int) -> None:
        self._now += delta_ns

    def advance_s(self, seconds: int) -> None:
        self._now += seconds * 1_000_000_000


class _StreamCfg(BaseModel):
    url: str = "https://stream.example.test/events"


class _BaseStubAdapter:
    adapter_type = "base_stub"
    capabilities = ConnectorCapabilities(supports_outbound=True)

    def config_schema(self) -> type[BaseModel]:
        return _StreamCfg

    def oauth_config(self, config: BaseModel | None = None) -> OAuthConfig | None:
        del config
        return None

    async def health_check(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> HealthStatus:
        del config, http, auth
        return HealthStatus(ok=True)

    def static_actions(self, config: BaseModel) -> Sequence[ConnectorActionSpec]:
        del config
        return ()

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
        del config, request, http, auth
        return InvokeUnknown(message="stub")

    async def reconcile(
        self,
        config: BaseModel,
        idempotency_key: str,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> ReconcileOutcome:
        del config, idempotency_key, http, auth
        return ReconcileUnsupported(reason="stub")

    async def parse_webhook(
        self,
        config: BaseModel,
        raw_request: RawWebhookRequest,
        *,
        webhook_auth: AuthContext | None,
    ) -> Sequence[NormalizedInboundEvent] | WebhookParseResult:
        del config, raw_request, webhook_auth
        return ()

    def list_views(self, config: BaseModel | None = None) -> Sequence[ConnectorViewSpec]:
        del config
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


def test_config_manager_stat_cache_zero_disk_reads_and_precomputed_schema(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Oracle 3a: ConfigManager performs 0 steady-state disk reads and reuses JSON schema."""
    cfg_path = tmp_path / "config.json"
    mgr = ConfigManager(cfg_path, environ={})
    snap0 = mgr.get()
    mgr.patch({"company": {"name": "Cached Co"}}, base_hash=snap0.base_hash)

    read_calls = 0
    orig_read_text = pathlib.Path.read_text

    def _spy_read_text(self: pathlib.Path, *args: Any, **kwargs: Any) -> str:
        nonlocal read_calls
        if self == cfg_path:
            read_calls += 1
        return orig_read_text(self, *args, **kwargs)

    def _fail_schema(cls: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
        del cls, args, kwargs
        raise AssertionError("model_json_schema() must not be recomputed on get()")

    monkeypatch.setattr(pathlib.Path, "read_text", _spy_read_text)
    monkeypatch.setattr(RuntimeConfig, "model_json_schema", classmethod(_fail_schema))

    for _ in range(25):
        assert mgr.current_config().company.name == "Cached Co"
    assert mgr.get().json_schema is snap0.json_schema
    assert read_calls == 0

    raw = json.loads(orig_read_text(cfg_path, encoding="utf-8"))
    raw["company"]["name"] = "Externally Reloaded Co"
    cfg_path.write_text(json.dumps(raw, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert mgr.current_config().company.name == "Externally Reloaded Co"
    assert mgr.current_config().company.name == "Externally Reloaded Co"
    assert read_calls == 1


def _build_budget_fixture(
    tmp_path: pathlib.Path, clock: _FakeClock
) -> tuple[
    pathlib.Path,
    bytes,
    SqlStateStore,
    OperationalPauseService,
    LedgerService,
    CompanyBudgetGuard,
    AgentService,
]:
    cfg_path = tmp_path / "config.json"
    cfg_mgr = ConfigManager(cfg_path, environ={})
    cfg_mgr.patch(
        {
            "budgets": {
                "enabled": True,
                "company_daily_usd_minor": 50_000_000,
                "company_daily_tokens": 100_000,
                "agent_daily_usd_minor": 20_000_000,
                "agent_daily_tokens": 10_000,
                "agent_overrides": {
                    "worker": {
                        "daily_tokens": 20_000,
                        "updated_by": "board:owner",
                        "reason": "legacy config override",
                    }
                },
            }
        },
        base_hash=cfg_mgr.get().base_hash,
    )
    cfg_bytes = cfg_path.read_bytes()
    state = SqlStateStore.from_data_dir(tmp_path / "state")
    pause = OperationalPauseService(hooks=PauseHooks(clock=clock))
    guard = CompanyBudgetGuard(
        BudgetGuardDeps(state=state, config_mgr=cfg_mgr, pause=pause, clock=clock)
    )
    ledger = LedgerService(
        state=state,
        config_provider=cfg_mgr.current_config,
        clock=clock,
        on_usage_recorded=lambda aid, usd, tok, ts: guard.record_settled_usage(
            aid, usd_micro=usd, tokens=tok, recorded_at_ns=ts
        ),
    )
    agents = AgentService(
        state=state,
        config_provider=cfg_mgr.current_config,
        hooks=AgentServiceHooks(budget_guard=guard),
    )
    agents.hire(
        HireAgentInput(
            agent_id="worker",
            name="worker",
            role="Engineer",
            execution_profile_ref="default",
            mission="Ship",
            actor_id="board:owner",
        )
    )
    with state.begin_write() as uow:
        for sid in ("sh-b1", "sh-b2"):
            uow.scheduler.insert_shift(
                ShiftRecord(sid, "worker", 1, "{}", "running", clock.now_ns())
            )
        uow.commit()
    return cfg_path, cfg_bytes, state, pause, ledger, guard, agents


@pytest.mark.asyncio
async def test_budget_guard_zero_sql_sum_and_midnight_rollover(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Oracle 3b: Steady-state turn checks do 0 disk reads & 0 SQL SUM; midnight re-seeds once."""
    clock = _FakeClock()
    cfg_path, _, state, _, ledger, guard, _ = _build_budget_fixture(tmp_path, clock)
    try:
        assert guard.import_legacy_overrides() == 1
        sum_calls = 0
        orig_sum = SqlLedgerStore.summarize_usage_since

        def _spy_sum(self: SqlLedgerStore, since_ns: int) -> dict[str, tuple[int, int]]:
            nonlocal sum_calls
            sum_calls += 1
            return orig_sum(self, since_ns)

        disk_reads = 0
        orig_read = pathlib.Path.read_text

        def _spy_read(self: pathlib.Path, *args: Any, **kwargs: Any) -> str:
            nonlocal disk_reads
            if self == cfg_path:
                disk_reads += 1
            return orig_read(self, *args, **kwargs)

        monkeypatch.setattr(SqlLedgerStore, "summarize_usage_since", _spy_sum)
        monkeypatch.setattr(pathlib.Path, "read_text", _spy_read)

        for _ in range(10):
            assert (await guard.check_turn("worker", inflight_usage=())).allowed is True
        assert sum_calls == 1 and disk_reads == 0

        ledger.record_shift_usage(
            UsageRecordInput(
                agent_id="worker",
                shift_id="sh-b1",
                provider="openai_codex",
                model="gpt-5-mini",
                billing_mode="api_usage",
                request_count=1,
                input_tokens=15_000,
                output_tokens=6_000,
                recorded_at_ns=clock.now_ns(),
            )
        )
        blocked = await guard.check_turn("worker", inflight_usage=())
        assert blocked.allowed is False and blocked.scope == "agent:worker"
        assert sum_calls == 1 and disk_reads == 0

        clock.advance_s(24 * 60 * 60 + 5)
        assert (await guard.check_turn("worker", inflight_usage=())).allowed is True
        assert sum_calls == 2 and disk_reads == 0
    finally:
        state.close()


@pytest.mark.asyncio
async def test_budget_overrides_atomic_sqlite_and_idempotent_legacy_migration(
    tmp_path: pathlib.Path,
) -> None:
    """Oracle 3c: agent.update persists overrides atomically in SQLite without touching config."""
    clock = _FakeClock()
    cfg_path, cfg_bytes, state, pause, ledger, guard, agents = _build_budget_fixture(
        tmp_path, clock
    )
    try:
        assert guard.import_legacy_overrides() == 1
        assert guard.import_legacy_overrides() == 0
        ov0 = parse_agent_budget_override(agents.get("worker").budget_override_json)
        assert ov0 is not None and ov0.daily_tokens == 20_000

        ledger.record_shift_usage(
            UsageRecordInput(
                agent_id="worker",
                shift_id="sh-b2",
                provider="openai_codex",
                model="gpt-5-mini",
                billing_mode="api_usage",
                request_count=1,
                input_tokens=15_000,
                output_tokens=6_000,
                recorded_at_ns=clock.now_ns(),
            )
        )
        assert (await guard.check_turn("worker", inflight_usage=())).allowed is False

        with pytest.raises(PolicyDeniedError):
            agents.update(
                "worker",
                role="ShouldRollback",
                actor_id="agent:worker",
                budget_override=BudgetOverrideRequest(
                    agent_id="worker",
                    actor_id="agent:worker",
                    daily_tokens=30_000,
                    reason="self raise forbidden",
                ),
            )
        assert agents.get("worker").role == "Engineer"

        updated = agents.update(
            "worker",
            role="Senior Engineer",
            actor_id="board:owner",
            budget_override=BudgetOverrideRequest(
                agent_id="worker",
                actor_id="board:owner",
                daily_tokens=40_000,
                reason="raise for sprint",
            ),
        )
        assert updated.role == "Senior Engineer"
        assert cfg_path.read_bytes() == cfg_bytes
        assert pause.is_paused(agent_id="worker") is None
        assert (await guard.check_turn("worker", inflight_usage=())).allowed is True

        assert guard.import_legacy_overrides() == 0
        ov1 = parse_agent_budget_override(agents.get("worker").budget_override_json)
        assert ov1 is not None and ov1.daily_tokens == 40_000
    finally:
        state.close()


def test_alembic_0008_durability_columns_upgrade_downgrade_fk_safe(tmp_path: pathlib.Path) -> None:
    """Migration 0008 adds/removes durability columns cleanly with FK=ON & existing rows."""
    db_path = tmp_path / "alembic_0008.sqlite3"
    cfg = AlembicConfig()
    mig_dir = (
        pathlib.Path(__file__).resolve().parents[2]
        / "src"
        / "sourdough"
        / "foundation"
        / "storage"
        / "alembic"
    )
    cfg.set_main_option("script_location", str(mig_dir))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    alembic_cmd.upgrade(cfg, "0007_shift_no_op")
    eng = create_engine(f"sqlite:///{db_path}")
    try:
        with eng.begin() as conn:
            conn.execute(text("PRAGMA foreign_keys = ON"))
            conn.execute(
                text(
                    "INSERT INTO agents (agent_id, name, role, agent_dir, mission, adapter, "
                    "provider, execution_profile_ref, fencing_token, status, created_at_ns) "
                    "VALUES ('a1', 'A1', 'Eng', 'agents/a1', 'M', 'acp', 'openai_codex', "
                    "'default', 1, 'active', 1)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO connectors (connector_id, name, adapter_type, ledger_authority, "
                    "status, config_json, auth_kind, created_at_ns, updated_at_ns) "
                    "VALUES ('c1', 'alpha', 'webhook', 'none', 'active', '{}', 'none', 1, 1)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO connector_outbox (outbox_id, idempotency_key, request_hash, "
                    "connector_id, action_name, actor_id, state, attempt_count, "
                    "request_redacted_json, created_at_ns, updated_at_ns) "
                    "VALUES ('ob1', 'k1', 'h1', 'c1', 'ping', 'agent:a1', 'pending', 1, '{}', 1, 1)"
                )
            )

        alembic_cmd.upgrade(cfg, "0008_durability_columns")
        assert "budget_override_json" in {c["name"] for c in inspect(eng).get_columns("agents")}
        assert {"stream_cursor", "stream_cursor_updated_at_ns"} <= {
            c["name"] for c in inspect(eng).get_columns("connectors")
        }

        alembic_cmd.downgrade(cfg, "0007_shift_no_op")
        assert "budget_override_json" not in {c["name"] for c in inspect(eng).get_columns("agents")}
        assert "stream_cursor" not in {c["name"] for c in inspect(eng).get_columns("connectors")}
        with eng.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM connector_outbox")).scalar() == 1

        alembic_cmd.upgrade(cfg, "head")
        assert "budget_override_json" in {c["name"] for c in inspect(eng).get_columns("agents")}
    finally:
        eng.dispose()


class _ReconcileAdapterCfg(BaseModel):
    mode: str = "pending"


class _ConfigurableReconcileAdapter(_BaseStubAdapter):
    adapter_type = "reconcile_test"
    capabilities = ConnectorCapabilities(
        supports_outbound=True,
        supports_reconcile=True,
        requires_explicit_read_only_policy=False,
    )

    def __init__(self) -> None:
        self.reconcile_calls = 0
        self.reconcile_outcome: ReconcileOutcome = ReconcileStillPending()

    def config_schema(self) -> type[BaseModel]:
        return _ReconcileAdapterCfg

    def static_actions(self, config: BaseModel) -> Sequence[ConnectorActionSpec]:
        del config
        return (
            ConnectorActionSpec(
                name="submit",
                summary="Submit",
                input_schema={"type": "object", "properties": {}},
                read_only_hint=False,
                destructive_hint=True,
            ),
        )

    async def invoke(
        self,
        config: BaseModel,
        request: ActionInvokeRequest,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> InvokeOutcome:
        del config, request, http, auth
        return InvokeUnknown(message="network drop")

    async def reconcile(
        self,
        config: BaseModel,
        idempotency_key: str,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> ReconcileOutcome:
        del config, idempotency_key, http, auth
        self.reconcile_calls += 1
        return self.reconcile_outcome


@pytest.mark.asyncio
async def test_active_outbox_reconciler_backoff_restart_and_exhaustion(
    tmp_path: pathlib.Path,
) -> None:
    """Oracle 4a: Scheduled outcome_unknown backoff survives restart and exhausts at 12."""
    clock = _FakeClock()
    state_dir = tmp_path / "state"
    adapter = _ConfigurableReconcileAdapter()
    transport = FakeEventTransport()

    state1 = SqlStateStore.from_data_dir(state_dir)
    try:
        svc1 = ConnectorService(
            state=state1,
            adapters={adapter.adapter_type: adapter},
            secrets=EnvSecretStore(environ={}),
            transport=transport,
            hooks=ConnectorServiceHooks(clock=clock),
        )
        svc1.register_connector(
            RegisterConnectorInput(
                name="pay",
                adapter_type=adapter.adapter_type,
                ledger_authority="none",
                config={"mode": "pending"},
            )
        )
        with pytest.raises(OutcomeUnknownError):
            await svc1.invoke_connector_action(
                ActionCallRequest("board:owner", "connector.pay.submit", {}, idempotency_key="k-1")
            )
        with state1.begin_read() as ro:
            ob0 = ro.connectors.get_outbox_by_key("k-1")
        assert ob0 is not None and ob0.next_reconcile_at_ns == clock.now_ns() + 15 * 1_000_000_000
    finally:
        state1.close()

    state2 = SqlStateStore.from_data_dir(state_dir)
    try:
        svc2 = ConnectorService(
            state=state2,
            adapters={adapter.adapter_type: adapter},
            secrets=EnvSecretStore(environ={}),
            transport=transport,
            hooks=ConnectorServiceHooks(clock=clock),
        )
        assert (await svc2.reconcile_pending_on_startup()).checked == 0
        expected_delays = list(OUTBOX_RECONCILE_BACKOFF_SECONDS[1:])
        clock.advance_s(15)
        for step_idx in range(MAX_OUTBOX_RECONCILE_ATTEMPTS - 1):
            assert await svc2.reconcile_due_outbox() == 1
            with state2.begin_read() as ro:
                ob = ro.connectors.get_outbox_by_key("k-1")
            assert ob is not None
            if step_idx < MAX_OUTBOX_RECONCILE_ATTEMPTS - 2:
                expected_s = expected_delays[min(step_idx, len(expected_delays) - 1)]
                assert ob.next_reconcile_at_ns == clock.now_ns() + expected_s * 1_000_000_000
                clock.advance_s(expected_s)
            else:
                assert ob.attempt_count == MAX_OUTBOX_RECONCILE_ATTEMPTS
                assert ob.next_reconcile_at_ns is None

        assert any(
            e.payload.get("kind") == "outbox_reconcile_exhausted"
            for e in transport.events
            if e.topic == "company.health_alert"
        )
        assert await svc2.reconcile_due_outbox() == 0
    finally:
        state2.close()


@pytest.mark.asyncio
async def test_outbox_reconciler_unsupported_and_confirmed_settlement(
    tmp_path: pathlib.Path,
) -> None:
    """ReconcileUnsupported stops polling & alerts; confirmed success clears schedule."""
    clock = _FakeClock()
    adapter = _ConfigurableReconcileAdapter()
    transport = FakeEventTransport()
    state = SqlStateStore.from_data_dir(tmp_path / "state")
    try:
        svc = ConnectorService(
            state=state,
            adapters={adapter.adapter_type: adapter},
            secrets=EnvSecretStore(environ={}),
            transport=transport,
            hooks=ConnectorServiceHooks(clock=clock),
        )
        svc.register_connector(
            RegisterConnectorInput(
                name="pay",
                adapter_type=adapter.adapter_type,
                ledger_authority="none",
                config={"mode": "pending"},
            )
        )
        adapter.reconcile_outcome = ReconcileUnsupported(reason="no status endpoint")
        with pytest.raises(OutcomeUnknownError):
            await svc.invoke_connector_action(
                ActionCallRequest("board:owner", "connector.pay.submit", {}, idempotency_key="k-u")
            )
        clock.advance_s(15)
        assert await svc.reconcile_due_outbox() == 1
        with state.begin_read() as ro:
            ob_u = ro.connectors.get_outbox_by_key("k-u")
        assert ob_u is not None and ob_u.next_reconcile_at_ns is None
        assert ob_u.error_code == "reconcile_unsupported"
        assert any(
            e.payload.get("kind") == "outbox_reconcile_unsupported"
            for e in transport.events
            if e.topic == "company.health_alert"
        )

        adapter.reconcile_outcome = ReconcileConfirmedSucceeded(
            external_ref_id="ext-99", data={"settled": True}
        )
        with pytest.raises(OutcomeUnknownError):
            await svc.invoke_connector_action(
                ActionCallRequest("board:owner", "connector.pay.submit", {}, idempotency_key="k-s")
            )
        clock.advance_s(15)
        assert await svc.reconcile_due_outbox() == 1
        with state.begin_read() as ro:
            ob_s = ro.connectors.get_outbox_by_key("k-s")
        assert ob_s is not None and ob_s.state == "succeeded" and ob_s.external_ref_id == "ext-99"
        assert ob_s.next_reconcile_at_ns is None
    finally:
        state.close()


class _FakeSseHttp:
    def __init__(self, events: list[tuple[str | None, str | None, str]]) -> None:
        self._events = events

    async def stream_sse(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        on_connected: Any = None,
    ) -> AsyncIterator[tuple[str | None, str | None, str]]:
        del url, headers
        if on_connected is not None:
            on_connected()
        for item in self._events:
            yield item


class _FakeStreamAdapter(_BaseStubAdapter):
    adapter_type = "fake_stream"
    capabilities = ConnectorCapabilities(
        supports_outbound=False,
        supports_stream_inbound=True,
        requires_explicit_read_only_policy=False,
    )

    def __init__(self) -> None:
        self.seen_last_event_ids: list[str | None] = []

    async def prepare_stream(
        self,
        config: BaseModel,
        *,
        http: HttpClient,
        auth: AuthContext | None,
        last_event_id: str | None = None,
    ) -> StreamOpenSpec | None:
        del http, auth
        self.seen_last_event_ids.append(last_event_id)
        assert isinstance(config, _StreamCfg)
        return StreamOpenSpec(url=config.url, headers={})

    def parse_stream_event(
        self,
        config: BaseModel,
        *,
        event_id: str | None,
        event_type: str | None,
        data: str,
        now_ns: int,
    ) -> NormalizedInboundEvent | None:
        del config, event_type
        return NormalizedInboundEvent(
            event_type="msg",
            dedupe_key=f"ev:{event_id or now_ns}",
            payload={"data": data},
            occurred_at_ns=now_ns,
        )


async def _run_stream_pass_until(
    state: SqlStateStore,
    svc: ConnectorService,
    adapter: _FakeStreamAdapter,
    events: list[tuple[str | None, str | None, str]],
    clock: _FakeClock,
    expected_cursor: str,
) -> ConnectorStreamManager:
    async def _resolve(rec: ConnectorRecord) -> StreamTarget:
        return StreamTarget(
            rec=rec,
            adapter=adapter,
            cfg=_StreamCfg(),
            http=_FakeSseHttp(events),  # type: ignore[arg-type]
        )

    async def _on_event(rec: ConnectorRecord, ev: NormalizedInboundEvent) -> bool:
        del rec, ev
        return True

    def _persist(name: str, cursor: str, ts_ns: int) -> None:
        with state.begin_write() as uow:
            uow.connectors.update_stream_cursor(name, stream_cursor=cursor, updated_at_ns=ts_ns)
            uow.commit()

    mgr = ConnectorStreamManager(
        StreamManagerDeps(
            list_connectors=lambda: list(svc.list_connectors()),
            resolve_stream_target=_resolve,
            on_event=_on_event,
            persist_cursor=_persist,
            clock=clock,
            eof_backoff_seconds=5.0,
        )
    )
    await mgr.start()
    for _ in range(40):
        if mgr.get_cursor("feed") == expected_cursor:
            break
        await asyncio.sleep(0.01)
    await mgr.stop()
    return mgr


@pytest.mark.asyncio
async def test_sse_stream_cursor_persists_across_restart_and_patch(tmp_path: pathlib.Path) -> None:
    """Oracle 4b: SSE cursor flushes durably, survives patch, and hydrates on restart."""
    clock = _FakeClock()
    state_dir = tmp_path / "state"
    adapter1 = _FakeStreamAdapter()

    state1 = SqlStateStore.from_data_dir(state_dir)
    try:
        svc1 = ConnectorService(
            state=state1,
            adapters={adapter1.adapter_type: adapter1},
            secrets=EnvSecretStore(environ={}),
            transport=FakeEventTransport(),
            hooks=ConnectorServiceHooks(clock=clock),
        )
        svc1.register_connector(
            RegisterConnectorInput(
                name="feed",
                adapter_type=adapter1.adapter_type,
                ledger_authority="none",
                config={"url": "https://stream.example.test/events"},
                inbound_mode="stream",
            )
        )
        mgr1 = await _run_stream_pass_until(
            state1, svc1, adapter1, [("cur-1", "msg", "a"), ("cur-2", "msg", "b")], clock, "cur-2"
        )
        assert mgr1.get_cursor("feed") == "cur-2"
        svc1.patch_connector(
            "feed", {"config": {"url": "https://stream.example.test/v2"}}, actor_id="board:owner"
        )
        rec_patched = svc1.get_connector("feed")
        assert rec_patched.stream_cursor == "cur-2"
        assert rec_patched.stream_cursor_updated_at_ns is not None
    finally:
        state1.close()

    state2 = SqlStateStore.from_data_dir(state_dir)
    try:
        adapter2 = _FakeStreamAdapter()
        svc2 = ConnectorService(
            state=state2,
            adapters={adapter2.adapter_type: adapter2},
            secrets=EnvSecretStore(environ={}),
            transport=FakeEventTransport(),
            hooks=ConnectorServiceHooks(clock=clock),
        )
        await _run_stream_pass_until(
            state2, svc2, adapter2, [("cur-3", "msg", "c")], clock, "cur-3"
        )
        assert adapter2.seen_last_event_ids[0] == "cur-2"
        assert svc2.get_connector("feed").stream_cursor == "cur-3"
    finally:
        state2.close()


class _OAuthDummyAdapter(_BaseStubAdapter):
    adapter_type = "oauth_test"

    def __init__(self, oauth_cfg: OAuthConfig) -> None:
        self._oauth = oauth_cfg

    def oauth_config(self, config: BaseModel | None = None) -> OAuthConfig | None:
        del config
        return self._oauth


def _start_stub_token_server() -> tuple[HTTPServer, int]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            del fmt, args

        def do_POST(self) -> None:
            _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            body = json.dumps(
                {"access_token": "tok-123", "refresh_token": "ref-456", "expires_in": 3600}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    Thread(target=srv.serve_forever, daemon=True).start()
    return srv, int(srv.server_address[1])


def _make_oauth_fixture(
    tmp_path: pathlib.Path, port: int, clock: _FakeClock
) -> tuple[SqlStateStore, LocalGitRepoStore, FileSecretStore, ConnectorService, pathlib.Path]:
    state = SqlStateStore.from_data_dir(tmp_path / "state")
    repo = LocalGitRepoStore(tmp_path / "repo")
    repo.ensure_repo(initial_files={"CHARTER.md": b"# Charter\n"})
    adapter = _OAuthDummyAdapter(
        OAuthConfig(
            authorize_url=f"http://127.0.0.1:{port}/authorize",
            token_url=f"http://127.0.0.1:{port}/token",
            scopes=("read",),
            pkce_required=True,
            client_id="cli-1",
        )
    )
    file_secrets = FileSecretStore(tmp_path / "secrets.json")
    connectors = ConnectorService(
        state=state,
        adapters={adapter.adapter_type: adapter},
        secrets=file_secrets,
        transport=FakeEventTransport(),
        hooks=ConnectorServiceHooks(clock=clock),
    )
    connectors.register_connector(
        RegisterConnectorInput(
            name="my_oauth",
            adapter_type=adapter.adapter_type,
            ledger_authority="none",
            config={"url": "https://api.example.test"},
            secret_ref="oauth_my_tok",
            call_policy={"allow_http": True, "allow_private_ips": True},
        )
    )
    return state, repo, file_secrets, connectors, tmp_path / "state" / "oauth_pkce"


@pytest.mark.asyncio
async def test_durable_0600_oauth_pkce_store_restart_and_security(tmp_path: pathlib.Path) -> None:
    """Oracle 4c: 0o600 PKCE files survive restart, reject symlinks/replay, and stay <= 64."""
    srv, port = _start_stub_token_server()
    clock = _FakeClock()
    state, repo, file_secrets, connectors, pkce_dir = _make_oauth_fixture(tmp_path, port, clock)
    try:
        oauth1 = ConnectorOAuthService(
            connectors=connectors,
            secrets_store=EnvSecretStore(environ={}),
            clock=clock,
            state_dir=pkce_dir,
        )
        started = await oauth1.start_oauth("my_oauth", redirect_uri="http://127.0.0.1/cb")
        state_tok = parse_qs(urlparse(started.authorize_url).query)["state"][0]
        pkce_file = pkce_dir / f"{hashlib.sha256(state_tok.encode()).hexdigest()}.json"
        assert stat.S_IMODE(os.stat(pkce_file).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(pkce_dir).st_mode) == 0o700
        assert state_tok not in json.dumps(
            build_portable_export(state=state, repo=repo, clock=clock)
        )

        oauth2 = ConnectorOAuthService(
            connectors=connectors, secrets_store=file_secrets, clock=clock, state_dir=pkce_dir
        )
        cb = await oauth2.finish_callback("my_oauth", code="c1", state_param=state_tok)
        assert cb.connected is True
        assert not pkce_file.exists()
        with pytest.raises(ValidationFailedError):
            await oauth2.finish_callback("my_oauth", code="c1", state_param=state_tok)

        decoy = tmp_path / "decoy.json"
        decoy.write_text("{}", encoding="utf-8")
        sym = pkce_dir / f"{hashlib.sha256(b'sym-tok').hexdigest()}.json"
        sym.symlink_to(decoy)
        with pytest.raises(ValidationFailedError):
            await oauth2.finish_callback("my_oauth", code="c", state_param="sym-tok")
        sym.unlink(missing_ok=True)

        for _ in range(MAX_PENDING_OAUTH_STATES + 6):
            clock.advance_ns(1_000)
            await oauth2.start_oauth("my_oauth", redirect_uri="http://127.0.0.1/cb")
        assert (
            len([p for p in pkce_dir.iterdir() if p.suffix == ".json"]) <= MAX_PENDING_OAUTH_STATES
        )

        exp = await oauth2.start_oauth("my_oauth", redirect_uri="http://127.0.0.1/cb")
        exp_state = parse_qs(urlparse(exp.authorize_url).query)["state"][0]
        clock.advance_ns(OAUTH_STATE_TTL_NS + 1_000_000_000)
        with pytest.raises(ValidationFailedError):
            await oauth2.finish_callback("my_oauth", code="c", state_param=exp_state)
    finally:
        srv.shutdown()
        srv.server_close()
        state.close()


def _inbox(item_id: str, agent_id: str, topic: str, payload: str, ts: int) -> InboxItemRecord:
    return InboxItemRecord(
        item_id, agent_id, f"e-{item_id}", topic, payload, 0, "running", 1, ts, ts, ts
    )


def _seed_agents(state: SqlStateStore, names: tuple[str, ...], now_ns: int) -> None:
    with state.begin_write() as uow:
        for aid in names:
            uow.agents.insert(
                AgentRecord(
                    agent_id=aid,
                    name=aid.title(),
                    role="Engineer",
                    agent_dir=f"agents/{aid}",
                    mission="Work",
                    adapter="acp",
                    provider="openai_codex",
                    execution_profile_ref="default",
                    fencing_token=1,
                    status="active",
                    created_at_ns=now_ns,
                )
            )
        uow.commit()


@pytest.mark.asyncio
async def test_durable_context_vm_taint_cancelled_and_reopened_multi_agent_restart(
    tmp_path: pathlib.Path,
) -> None:
    """Oracle 4d: Durable scope_state.json survives >25 shifts, cancelled, reopened & restarts."""
    clock = _FakeClock()
    data_dir = tmp_path / "data"
    state = SqlStateStore.from_data_dir(data_dir)
    profile = ExecutionProfileConfig()
    try:
        _seed_agents(state, ("alice", "bob"), clock.now_ns())
        board = WorkBoardService(state=state, transport=FakeEventTransport(), clock=clock)
        work, _ = await board.create_item(
            CreateWorkInput(
                title="Feature X",
                description="Build X",
                assignee_id="alice",
                reviewer_id="bob",
                created_by="board:owner",
            )
        )
        w_batch = [_inbox("i1", "alice", "work.assigned", f'{{"work_id": "{work.work_id}"}}', 1)]
        ops_batch = [_inbox("i2", "alice", "timer.fired", "{}", 2)]

        # 1. Taint survives 30 intervening ops shifts AND restart
        vm1 = SessionLifecycleTracker(data_dir=data_dir)
        d0 = vm1.decide(
            "alice", w_batch, is_consolidation=False, profile=profile, agent_dir="agents/alice"
        )
        vm1.record_outcome(
            agent_id="alice",
            session_scope=d0.session_scope,
            result=ShiftExecutionResult(shift_id="sh-fail", status="failed", summary="boom"),
            profile=profile,
            agent_dir="agents/alice",
        )
        for i in range(30):
            ops_d = vm1.decide(
                "alice",
                ops_batch,
                is_consolidation=False,
                profile=profile,
                agent_dir="agents/alice",
            )
            vm1.record_outcome(
                agent_id="alice",
                session_scope=ops_d.session_scope,
                result=ShiftExecutionResult(
                    shift_id=f"sh-ops-{i}",
                    status="succeeded",
                    summary="ok",
                    receipt=ShiftReceipt(
                        shift_id=f"sh-ops-{i}",
                        agent_id="alice",
                        status="succeeded",
                        shift_kind="standard",
                        session_scope="ops",
                        no_op=False,
                    ),
                ),
                profile=profile,
                agent_dir="agents/alice",
            )
        vm2 = SessionLifecycleTracker(data_dir=data_dir)
        d_restart = vm2.decide(
            "alice", w_batch, is_consolidation=False, profile=profile, agent_dir="agents/alice"
        )
        assert d_restart.reset_session is True and d_restart.reset_reason == "tainted"

        # 2. Transition to 'cancelled' stamps completed_at_ns; reopening preserves it
        clock.advance_s(10)
        cancelled, _ = await board.update_item(
            UpdateWorkInput(
                work_id=work.work_id,
                expected_version=work.version,
                status="cancelled",
                actor_id="board:owner",
            )
        )
        assert cancelled.completed_at_ns == clock.now_ns()
        clock.advance_s(10)
        reopened, _ = await board.update_item(
            UpdateWorkInput(
                work_id=work.work_id,
                expected_version=cancelled.version,
                status="open",
                actor_id="board:owner",
            )
        )
        assert reopened.completed_at_ns == cancelled.completed_at_ns

        # 3. Both assignee & reviewer independently reset once after restart, never twice
        bob_batch = [_inbox("i3", "bob", "work.commented", f'{{"work_id": "{work.work_id}"}}', 3)]
        vm3 = SessionLifecycleTracker(data_dir=data_dir)
        a_res = vm3.decide(
            "alice",
            w_batch,
            is_consolidation=False,
            profile=profile,
            agent_dir="agents/alice",
            work_completed_at_ns=reopened.completed_at_ns,
        )
        b_res = vm3.decide(
            "bob",
            bob_batch,
            is_consolidation=False,
            profile=profile,
            agent_dir="agents/bob",
            work_completed_at_ns=reopened.completed_at_ns,
        )
        assert a_res.reset_session is True and a_res.reset_reason == "work_closed"
        assert b_res.reset_session is True and b_res.reset_reason == "work_closed"

        vm4 = SessionLifecycleTracker(data_dir=data_dir)
        assert (
            vm4.decide(
                "alice",
                w_batch,
                is_consolidation=False,
                profile=profile,
                agent_dir="agents/alice",
                work_completed_at_ns=reopened.completed_at_ns,
            ).reset_session
            is False
        )
        assert (
            vm4.decide(
                "bob",
                bob_batch,
                is_consolidation=False,
                profile=profile,
                agent_dir="agents/bob",
                work_completed_at_ns=reopened.completed_at_ns,
            ).reset_session
            is False
        )
    finally:
        state.close()


@pytest.mark.asyncio
async def test_orchestrator_runs_periodic_outbox_reconciler_every_15s(
    tmp_path: pathlib.Path,
) -> None:
    """ControlPlaneOrchestrator invokes reconcile_due_outbox on its 15-second cadence."""

    class _NoopRunner:
        async def run_shift(self, shift: Any) -> ShiftExecutionResult:
            return ShiftExecutionResult(shift_id=shift.shift_id, status="succeeded")

        async def interrupt_shift(self, agent_id: str, shift_id: str) -> bool:
            del agent_id, shift_id
            return False

    clock = _FakeClock()
    state = SqlStateStore.from_data_dir(tmp_path / "state")
    try:
        cfg = RuntimeConfig()
        transport = FakeEventTransport()
        policies = PolicyService(
            state=state, config_provider=lambda: cfg, hooks=PolicyServiceHooks(clock=clock)
        )
        dispatcher = CompanyDispatcher(
            state=state,
            config_provider=lambda: cfg,
            runner=_NoopRunner(),
            tokens=ShiftTokenRegistry(clock=clock),
            hooks=DispatcherHooks(clock=clock),
        )
        reconcile_calls = 0

        async def _reconcile() -> int:
            nonlocal reconcile_calls
            reconcile_calls += 1
            return 1

        orch = ControlPlaneOrchestrator(
            OrchestratorDeps(
                state=state,
                config_provider=lambda: cfg,
                events=transport,
                event_router=EventRouter(state=state, clock=clock),
                timers=TimerScheduler(state=state, transport=transport, clock=clock),
                dispatcher=dispatcher,
                gateway=ActionGateway(
                    catalog={}, policies=policies, pause=OperationalPauseService()
                ),
                reconcile_due_outbox=_reconcile,
                clock=clock,
            )
        )
        await orch.tick_once()
        assert reconcile_calls == 1
        clock.advance_s(10)
        await orch.tick_once()
        assert reconcile_calls == 1
        clock.advance_s(5)
        await orch.tick_once()
        assert reconcile_calls == 2
    finally:
        state.close()


@pytest.mark.asyncio
async def test_lru_single_flight_docker_proxy_events_and_prompt_hygiene() -> None:
    """Oracle 5 hygiene: BoundedLru, SingleFlightRefresher, Docker proxy guard, events & prompts."""
    lru: BoundedLru[str, int] = BoundedLru(2)
    lru.put("a", 1)
    lru.put("b", 2)
    assert lru.get("a") == 1
    lru.put("c", 3)
    assert "a" in lru and "c" in lru and "b" not in lru and len(lru) == 2

    calls = 0
    latest_tok = "tok-0"
    sf = SingleFlightRefresher()

    async def _refresh_if_stale(before_gen: int) -> str:
        nonlocal calls, latest_tok
        if sf.generation("k") != before_gen:
            return latest_tok
        calls += 1
        await asyncio.sleep(0.02)
        latest_tok = f"tok-{calls}"
        sf.bump_generation("k")
        return latest_tok

    gen0 = sf.generation("k")
    r1, r2, r3 = await asyncio.gather(
        sf.run("k", lambda _g: _refresh_if_stale(gen0)),
        sf.run("k", lambda _g: _refresh_if_stale(gen0)),
        sf.run("k", lambda _g: _refresh_if_stale(gen0)),
    )
    assert r1 == r2 == r3 == "tok-1" and calls == 1

    for bad_url in ("/var/run/docker.sock", "unix:///var/run/docker.sock", "ftp://proxy:2375"):
        with pytest.raises(ValidationFailedError, match=r"http\(s\)://"):
            DockerSandboxRuntime(socket_proxy_url=bad_url)

    with pytest.raises(ValidationError):
        EventsConfig.model_validate({"transport": "cloudflare"})

    shift_inp = ShiftExecutionInput(
        instance_id="test",
        shift_id="sh-1",
        agent_id="worker",
        name="Worker",
        fencing_token=1,
        adapter="acp",
        provider="openai_codex",
        model="gpt-5-mini",
        reasoning_effort="medium",
        mission="Ship clean code",
        sandbox_image="sourdough:test",
        sandbox_policy=SandboxPolicy(),
        repo_mount=RepoMountSpec(agent_dir="agents/worker"),
        gateway_url="http://127.0.0.1:8081",
        shift_token="tok",
        triggers=(),
        authorized_actions=("work.list", "work.update"),
    )
    for text_out in (
        render_layer1_system_md(shift_inp).decode("utf-8"),
        render_shift_prompt(shift_inp).decode("utf-8"),
    ):
        assert "ADR-" not in text_out and "REQ-" not in text_out


@pytest.mark.asyncio
async def test_budget_guard_seed_generation_fence_preserves_concurrent_writes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent settled usage or override commit during initial seed is never silently dropped."""
    clock = _FakeClock()
    _, _, state, _, ledger, guard, _ = _build_budget_fixture(tmp_path, clock)
    try:
        orig_sum = SqlLedgerStore.summarize_usage_since
        injected = False

        def _racy_sum(self: SqlLedgerStore, since_ns: int) -> dict[str, tuple[int, int]]:
            nonlocal injected
            snap = orig_sum(self, since_ns)
            if not injected:
                injected = True
                # Commit usage + override AFTER the first seed read took its stale snapshot.
                ledger.record_shift_usage(
                    UsageRecordInput(
                        agent_id="worker",
                        shift_id="sh-b1",
                        provider="openai_codex",
                        model="gpt-5-mini",
                        billing_mode="api_usage",
                        request_count=1,
                        input_tokens=9_000,
                        output_tokens=2_000,
                        recorded_at_ns=clock.now_ns(),
                    )
                )
                guard.set_agent_override(
                    BudgetOverrideRequest(
                        agent_id="worker",
                        actor_id="board:owner",
                        daily_tokens=10_500,
                        reason="tight cap",
                    )
                )
            return snap

        monkeypatch.setattr(SqlLedgerStore, "summarize_usage_since", _racy_sum)
        # 11_000 settled tokens >= 10_500 override cap -> MUST block (not dropped by stale seed!).
        decision = await guard.check_turn("worker", inflight_usage=())
        assert decision.allowed is False and decision.scope == "agent:worker"
    finally:
        state.close()


@pytest.mark.asyncio
async def test_startup_reconcile_preserves_backoff_and_alerts_on_errors(
    tmp_path: pathlib.Path,
) -> None:
    """Startup reconcile keeps StillPending backoff, alerts unsupported, and retries errors."""
    clock = _FakeClock()
    transport = FakeEventTransport()
    state = SqlStateStore.from_data_dir(tmp_path / "state")

    class _FlakyReconcileAdapter(_ConfigurableReconcileAdapter):
        adapter_type = "flaky_reconcile"

        def __init__(self) -> None:
            super().__init__()
            self.outcomes: dict[str, ReconcileOutcome | Exception] = {}

        async def reconcile(
            self,
            config: BaseModel,
            idempotency_key: str,
            *,
            http: HttpClient,
            auth: AuthContext | None,
        ) -> ReconcileOutcome:
            del config, http, auth
            self.reconcile_calls += 1
            out = self.outcomes[idempotency_key]
            if isinstance(out, Exception):
                raise out
            return out

    adapter = _FlakyReconcileAdapter()
    adapter.outcomes = {
        "k-pend": ReconcileStillPending(),
        "k-err": RuntimeError("temporary 503"),
        "k-unsup": ReconcileUnsupported(reason="unsupported"),
    }
    try:
        svc = ConnectorService(
            state=state,
            adapters={adapter.adapter_type: adapter},
            secrets=EnvSecretStore(environ={}),
            transport=transport,
            hooks=ConnectorServiceHooks(clock=clock),
        )
        conn = svc.register_connector(
            RegisterConnectorInput(
                name="pay",
                adapter_type=adapter.adapter_type,
                ledger_authority="none",
                config={"mode": "pending"},
            )
        )
        now = clock.now_ns()
        with state.begin_write() as uow:
            uow.connectors.prepare_outbox(
                ConnectorOutboxRecord(
                    "ob-p",
                    "k-pend",
                    "h1",
                    conn.connector_id,
                    "submit",
                    "agent:a",
                    "pending",
                    1,
                    "{}",
                    now,
                    now,
                )
            )
            uow.connectors.prepare_outbox(
                ConnectorOutboxRecord(
                    "ob-e",
                    "k-err",
                    "h2",
                    conn.connector_id,
                    "submit",
                    "agent:a",
                    "outcome_unknown",
                    1,
                    "{}",
                    now,
                    now,
                )
            )
            uow.connectors.prepare_outbox(
                ConnectorOutboxRecord(
                    "ob-u",
                    "k-unsup",
                    "h3",
                    conn.connector_id,
                    "submit",
                    "agent:a",
                    "outcome_unknown",
                    1,
                    "{}",
                    now,
                    now,
                )
            )
            uow.commit()

        rep = await svc.reconcile_pending_on_startup()
        assert (rep.checked, rep.transitioned_unknown, rep.errors) == (3, 1, 1)
        with state.begin_read() as ro:
            ob_p = ro.connectors.get_outbox("ob-p")
            ob_e = ro.connectors.get_outbox("ob-e")
            ob_u = ro.connectors.get_outbox("ob-u")
        assert ob_p is not None and ob_p.error_code == "still_pending" and ob_p.attempt_count == 2
        assert ob_p.next_reconcile_at_ns == now + 30 * 1_000_000_000
        assert ob_e is not None and ob_e.attempt_count == 2
        assert ob_e.next_reconcile_at_ns == now + 30 * 1_000_000_000
        assert ob_u is not None and ob_u.next_reconcile_at_ns is None
        assert any(
            e.payload.get("kind") == "outbox_reconcile_unsupported"
            for e in transport.events
            if e.topic == "company.health_alert"
        )
    finally:
        state.close()


def _setup_stream_feed(
    tmp_path: pathlib.Path, clock: _FakeClock, adapter: _FakeStreamAdapter
) -> tuple[SqlStateStore, ConnectorService]:
    state = SqlStateStore.from_data_dir(tmp_path / "state")
    svc = ConnectorService(
        state=state,
        adapters={adapter.adapter_type: adapter},
        secrets=EnvSecretStore(environ={}),
        transport=FakeEventTransport(),
        hooks=ConnectorServiceHooks(clock=clock),
    )
    svc.register_connector(
        RegisterConnectorInput(
            name="feed",
            adapter_type=adapter.adapter_type,
            ledger_authority="none",
            config={"url": "https://stream.example.test/events"},
            inbound_mode="stream",
        )
    )
    return state, svc


@pytest.mark.asyncio
async def test_sse_stream_cursor_debounces_ten_events_within_interval(
    tmp_path: pathlib.Path,
) -> None:
    """SSE cursor flushes on event #1, debounces 9 dirty events (<2s), & flushes on 10th."""
    clock = _FakeClock()
    adapter = _FakeStreamAdapter()
    state, svc = _setup_stream_feed(tmp_path, clock, adapter)
    try:
        flushes: list[str] = []
        mid_flushes: dict[str, list[str]] = {}
        events_12: list[tuple[str | None, str | None, str]] = [
            (f"c-{i}", "msg", f"p{i}") for i in range(1, 13)
        ]

        def _persist(name: str, cursor: str, ts_ns: int) -> None:
            flushes.append(cursor)
            with state.begin_write() as uow:
                uow.connectors.update_stream_cursor(name, stream_cursor=cursor, updated_at_ns=ts_ns)
                uow.commit()

        async def _on_event(rec: ConnectorRecord, ev: NormalizedInboundEvent) -> bool:
            del rec
            mid_flushes[ev.dedupe_key] = list(flushes)
            return True

        async def _resolve(rec: ConnectorRecord) -> StreamTarget:
            return StreamTarget(
                rec=rec,
                adapter=adapter,
                cfg=_StreamCfg(),
                http=_FakeSseHttp(events_12),  # type: ignore[arg-type]
            )

        mgr = ConnectorStreamManager(
            StreamManagerDeps(
                list_connectors=lambda: list(svc.list_connectors()),
                resolve_stream_target=_resolve,
                on_event=_on_event,
                persist_cursor=_persist,
                clock=clock,
                cursor_flush_interval_seconds=2.0,
                cursor_flush_event_threshold=10,
                eof_backoff_seconds=5.0,
            )
        )
        await mgr.start()
        for _ in range(40):
            if mgr.get_cursor("feed") == "c-12":
                break
            await asyncio.sleep(0.01)
        await mgr.stop()
        assert mid_flushes["ev:c-2"] == ["c-1"]
        assert mid_flushes["ev:c-11"] == ["c-1"]
        assert mid_flushes["ev:c-12"] == ["c-1", "c-11"]
        assert svc.get_connector("feed").stream_cursor == "c-12"
    finally:
        state.close()


@pytest.mark.asyncio
async def test_sse_stream_on_event_error_preserves_prior_cursor(tmp_path: pathlib.Path) -> None:
    """Raising inside on_event on event #2 keeps persisted stream cursor at event #1."""
    clock = _FakeClock()
    adapter = _FakeStreamAdapter()
    state, svc = _setup_stream_feed(tmp_path, clock, adapter)
    try:
        flushes: list[str] = []
        events_err: list[tuple[str | None, str | None, str]] = [
            ("err-1", "msg", "ok"),
            ("err-2", "msg", "boom"),
        ]

        def _persist(name: str, cursor: str, ts_ns: int) -> None:
            flushes.append(cursor)
            with state.begin_write() as uow:
                uow.connectors.update_stream_cursor(name, stream_cursor=cursor, updated_at_ns=ts_ns)
                uow.commit()

        async def _on_event(rec: ConnectorRecord, ev: NormalizedInboundEvent) -> bool:
            del rec
            if ev.dedupe_key == "ev:err-2":
                raise RuntimeError("sink error")
            return True

        async def _resolve(rec: ConnectorRecord) -> StreamTarget:
            return StreamTarget(
                rec=rec,
                adapter=adapter,
                cfg=_StreamCfg(),
                http=_FakeSseHttp(events_err),  # type: ignore[arg-type]
            )

        mgr = ConnectorStreamManager(
            StreamManagerDeps(
                list_connectors=lambda: list(svc.list_connectors()),
                resolve_stream_target=_resolve,
                on_event=_on_event,
                persist_cursor=_persist,
                clock=clock,
                eof_backoff_seconds=5.0,
            )
        )
        await mgr.start()
        for _ in range(40):
            if flushes == ["err-1"] and mgr.get_status("feed") == "error:RuntimeError":
                break
            await asyncio.sleep(0.01)
        await mgr.stop()
        assert svc.get_connector("feed").stream_cursor == "err-1"
    finally:
        state.close()


@pytest.mark.asyncio
async def test_work_non_transition_update_and_pkce_symlink_dir(tmp_path: pathlib.Path) -> None:
    """Already-done work metadata edit skips on_work_closed; symlinked PKCE dir fails closed."""
    clock = _FakeClock()
    state = SqlStateStore.from_data_dir(tmp_path / "state")
    closed_calls: list[str] = []
    try:
        board = WorkBoardService(
            state=state,
            transport=FakeEventTransport(),
            clock=clock,
            hooks=WorkBoardHooks(on_work_closed=closed_calls.append),
        )
        work, _ = await board.create_item(
            CreateWorkInput(title="Done test", created_by="board:owner")
        )
        done, _ = await board.update_item(
            UpdateWorkInput(
                work_id=work.work_id,
                expected_version=work.version,
                status="done",
                actor_id="board:owner",
            )
        )
        assert closed_calls == [work.work_id]
        # Updating metadata while remaining 'done' must NOT fire on_work_closed again.
        await board.update_item(
            UpdateWorkInput(
                work_id=done.work_id,
                expected_version=done.version,
                description="post-completion note",
                actor_id="board:owner",
            )
        )
        assert closed_calls == [work.work_id]

        # Symlinked PKCE state_dir fails closed.
        real_dir = tmp_path / "real_pkce"
        real_dir.mkdir()
        sym_dir = tmp_path / "sym_pkce"
        sym_dir.symlink_to(real_dir)
        adapter = _OAuthDummyAdapter(
            OAuthConfig(
                authorize_url="https://auth.example.test/authorize",
                token_url="https://auth.example.test/token",
                scopes=("read",),
                pkce_required=True,
                client_id="cli-1",
            )
        )
        connectors = ConnectorService(
            state=state,
            adapters={adapter.adapter_type: adapter},
            secrets=EnvSecretStore(environ={}),
            transport=FakeEventTransport(),
            hooks=ConnectorServiceHooks(clock=clock),
        )
        connectors.register_connector(
            RegisterConnectorInput(
                name="sym_oauth",
                adapter_type=adapter.adapter_type,
                ledger_authority="none",
                config={"url": "https://api.example.test"},
            )
        )
        oauth = ConnectorOAuthService(connectors=connectors, clock=clock, state_dir=sym_dir)
        with pytest.raises(PreconditionFailedError, match="symlink"):
            await oauth.start_oauth("sym_oauth", redirect_uri="http://127.0.0.1/cb")
    finally:
        state.close()


@pytest.mark.asyncio
async def test_paused_connector_outbox_rows_do_not_starve_active_connectors(
    tmp_path: pathlib.Path,
) -> None:
    """Earliest due rows on a paused connector must not starve later rows on active connectors."""
    clock = _FakeClock()
    state = SqlStateStore.from_data_dir(tmp_path / "state")
    transport = FakeEventTransport()
    pause = OperationalPauseService(hooks=PauseHooks(clock=clock))

    class _ConfirmAdapter(_ConfigurableReconcileAdapter):
        adapter_type = "stub_confirm_reconcile"

        def __init__(self) -> None:
            super().__init__()
            self.reconciled_keys: list[str] = []

        async def reconcile(
            self,
            config: BaseModel,
            idempotency_key: str,
            *,
            http: HttpClient,
            auth: AuthContext | None,
        ) -> ReconcileOutcome:
            del config, http, auth
            self.reconciled_keys.append(idempotency_key)
            return ReconcileConfirmedSucceeded(external_ref_id=f"ext-{idempotency_key}", data={})

    adapter = _ConfirmAdapter()
    try:
        svc = ConnectorService(
            state=state,
            adapters={adapter.adapter_type: adapter},
            secrets=EnvSecretStore(environ={}),
            transport=transport,
            hooks=ConnectorServiceHooks(clock=clock, pause_guard=pause),
        )
        paused_conn = svc.register_connector(
            RegisterConnectorInput(
                name="paused_api",
                adapter_type=adapter.adapter_type,
                ledger_authority="none",
                config={"mode": "ok"},
            )
        )
        healthy_conn = svc.register_connector(
            RegisterConnectorInput(
                name="healthy_api",
                adapter_type=adapter.adapter_type,
                ledger_authority="none",
                config={"mode": "ok"},
            )
        )
        pause.engage(scope="connector:paused_api", reason="maintenance", actor_id="board:owner")
        now = clock.now_ns()
        with state.begin_write() as uow:
            for idx in range(25):
                uow.connectors.prepare_outbox(
                    ConnectorOutboxRecord(
                        f"ob-paused-{idx}",
                        f"k-paused-{idx}",
                        f"hp-{idx}",
                        paused_conn.connector_id,
                        "submit",
                        "agent:a",
                        "outcome_unknown",
                        1,
                        "{}",
                        now - 5_000_000_000,
                        now - 5_000_000_000,
                        next_reconcile_at_ns=now - (30 - idx) * 1_000_000_000,
                    )
                )
            uow.connectors.prepare_outbox(
                ConnectorOutboxRecord(
                    "ob-healthy",
                    "k-healthy",
                    "hh",
                    healthy_conn.connector_id,
                    "submit",
                    "agent:a",
                    "outcome_unknown",
                    1,
                    "{}",
                    now - 1_000_000_000,
                    now - 1_000_000_000,
                    next_reconcile_at_ns=now - 1_000_000_000,
                )
            )
            uow.commit()

        processed = await svc.reconcile_due_outbox(limit=20)
        assert processed == 1
        assert adapter.reconciled_keys == ["k-healthy"]
        with state.begin_read() as ro:
            healthy = ro.connectors.get_outbox("ob-healthy")
            paused_row = ro.connectors.get_outbox("ob-paused-0")
        assert healthy is not None and healthy.state == "succeeded"
        assert paused_row is not None and paused_row.state == "outcome_unknown"
    finally:
        state.close()


@pytest.mark.asyncio
async def test_sse_stream_idle_dirty_cursor_flushes_after_debounce_interval(
    tmp_path: pathlib.Path,
) -> None:
    """A dirty SSE cursor observed within the debounce window flushes once idle past interval."""
    clock = _FakeClock()
    adapter = _FakeStreamAdapter()
    state, svc = _setup_stream_feed(tmp_path, clock, adapter)
    try:
        flushes: list[str] = []

        def _persist(name: str, cursor: str, ts_ns: int) -> None:
            flushes.append(cursor)
            with state.begin_write() as uow:
                uow.connectors.update_stream_cursor(name, stream_cursor=cursor, updated_at_ns=ts_ns)
                uow.commit()

        class _IdleAfterTwoHttp:
            async def stream_sse(
                self,
                url: str,
                *,
                headers: Mapping[str, str] | None = None,
                on_connected: Any = None,
            ) -> AsyncIterator[tuple[str | None, str | None, str]]:
                del url, headers
                if on_connected is not None:
                    on_connected()
                yield ("c-1", "msg", "p1")
                yield ("c-2", "msg", "p2")
                await asyncio.sleep(5.0)

        async def _on_event(rec: ConnectorRecord, ev: NormalizedInboundEvent) -> bool:
            del rec, ev
            return True

        async def _resolve(rec: ConnectorRecord) -> StreamTarget:
            return StreamTarget(
                rec=rec,
                adapter=adapter,
                cfg=_StreamCfg(),
                http=_IdleAfterTwoHttp(),  # type: ignore[arg-type]
            )

        mgr = ConnectorStreamManager(
            StreamManagerDeps(
                list_connectors=lambda: list(svc.list_connectors()),
                resolve_stream_target=_resolve,
                on_event=_on_event,
                persist_cursor=_persist,
                clock=clock,
                cursor_flush_interval_seconds=0.05,
                cursor_flush_event_threshold=10,
                eof_backoff_seconds=5.0,
            )
        )
        await mgr.start()
        try:
            for _ in range(40):
                if "c-2" in flushes:
                    break
                await asyncio.sleep(0.01)
            assert flushes == ["c-1", "c-2"]
            assert svc.get_connector("feed").stream_cursor == "c-2"
        finally:
            await mgr.stop()
    finally:
        state.close()


def test_context_vm_legacy_jsonl_migration_preserves_other_tainted_scopes(
    tmp_path: pathlib.Path,
) -> None:
    """Migrating to scope_state.json on work-a must also preserve tainted work-b from JSONL."""

    class _LegacySessionStore:
        def __init__(self, records: Sequence[SessionRecord]) -> None:
            self._records = list(records)

        def append(self, agent_id: str, record: SessionRecord) -> None:
            del agent_id
            self._records.append(record)

        def read_shift(self, agent_id: str, shift_id: str) -> Sequence[SessionRecord]:
            del agent_id
            return [r for r in self._records if r.shift_id == shift_id]

        def read_recent(self, agent_id: str, *, limit: int = 50) -> Sequence[SessionRecord]:
            del agent_id
            return self._records[-limit:]

    legacy = _LegacySessionStore(
        [
            SessionRecord(
                shift_id="sh-a",
                agent_id="ceo",
                occurred_at_ns=1,
                kind="shift_end",
                data={"status": "failed", "receipt": {"session_scope": "work-work-a"}},
            ),
            SessionRecord(
                shift_id="sh-b",
                agent_id="ceo",
                occurred_at_ns=2,
                kind="shift_end",
                data={"status": "failed", "receipt": {"session_scope": "work-work-b"}},
            ),
        ]
    )
    profile = ExecutionProfileConfig()
    data_dir = tmp_path / "data"
    vm1 = SessionLifecycleTracker(sessions=legacy, data_dir=data_dir)
    item_a = _inbox("ib-a", "ceo", "work.assigned", '{"work_id": "work-a"}', 1)
    item_b = _inbox("ib-b", "ceo", "work.assigned", '{"work_id": "work-b"}', 2)
    dec_a = vm1.decide(
        "ceo", [item_a], is_consolidation=False, profile=profile, agent_dir="agents/ceo"
    )
    assert dec_a.reset_session is True
    assert dec_a.reset_reason == "tainted"

    # Both same-process and post-restart decisions for work-b must preserve legacy taint.
    vm2 = SessionLifecycleTracker(sessions=legacy, data_dir=data_dir)
    dec_b = vm2.decide(
        "ceo", [item_b], is_consolidation=False, profile=profile, agent_dir="agents/ceo"
    )
    assert dec_b.reset_session is True
    assert dec_b.reset_reason == "tainted"


def test_context_vm_reloads_and_preserves_evicted_durable_scopes(tmp_path: pathlib.Path) -> None:
    """LRU eviction must neither drop on-disk tainted scopes nor skip reloading them."""
    profile = ExecutionProfileConfig()
    data_dir = tmp_path / "data"
    vm = SessionLifecycleTracker(data_dir=data_dir, max_tracked_scopes=2)

    # 1. Taint work-a (persisted to scope_state.json).
    vm.record_outcome(
        agent_id="ceo",
        session_scope="work-work-a",
        result=ShiftExecutionResult(shift_id="sh-fail-a", status="failed", summary="boom"),
        profile=profile,
        agent_dir="agents/ceo",
    )
    # 2. Churn 3 more scopes to evict work-a from RAM AND trigger subsequent file persists.
    for slug in ("work-b", "work-c", "work-d"):
        vm.record_outcome(
            agent_id="ceo",
            session_scope=f"work-{slug}",
            result=ShiftExecutionResult(shift_id=f"sh-{slug}", status="succeeded", summary="ok"),
            profile=profile,
            agent_dir="agents/ceo",
        )
    # 3. Deciding work-a in the SAME process reloads durable taint from scope_state.json!
    item_a = _inbox("ib-a", "ceo", "work.assigned", '{"work_id": "work-a"}', 10)
    dec_a = vm.decide(
        "ceo", [item_a], is_consolidation=False, profile=profile, agent_dir="agents/ceo"
    )
    assert dec_a.reset_session is True
    assert dec_a.reset_reason == "tainted"
