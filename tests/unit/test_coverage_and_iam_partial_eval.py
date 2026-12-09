"""Regression tests for epistemic coverage, shift counters, and IAM partial evaluation."""

from __future__ import annotations

import os
import pathlib
import subprocess
import threading
from collections.abc import Mapping, Sequence
from typing import Any

import pytest
from pydantic import BaseModel
from starlette.testclient import TestClient
from tests.fakes.events import FakeEventTransport

from sourdough.agent.receipt import ParsedAgentOutput, ReceiptBuildInput, build_shift_receipt
from sourdough.agent.state_dir import render_layer1_system_md
from sourdough.company import scorecard as scorecard_mod
from sourdough.company.connectors.discovery import (
    ConnectorDiscoveryDeps,
    build_connector_list_payload,
)
from sourdough.company.connectors.service import (
    ConnectorService,
    ConnectorServiceHooks,
    RegisterConnectorInput,
)
from sourdough.company.dispatch.wake_context import build_wake_context_md
from sourdough.company.gateway import ActionGateway
from sourdough.company.governance.agents import AgentService, HireAgentInput
from sourdough.company.governance.pause import OperationalPauseService
from sourdough.company.governance.policy import (
    ActionCandidate,
    ResolvedBinding,
    can_action_possibly_be_allowed,
)
from sourdough.company.governance.policy_service import (
    BindPolicyInput,
    PolicyService,
    PolicyServiceHooks,
)
from sourdough.company.handlers.common import ActionSpec
from sourdough.company.work import CreateWorkInput, WorkBoardService
from sourdough.foundation.config import RuntimeConfig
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
    WebhookParseResult,
)
from sourdough.foundation.contracts.execution import ShiftExecutionInput
from sourdough.foundation.contracts.proxy import (
    ActionCallRequest,
    ActionDescriptor,
    ShiftPrincipal,
)
from sourdough.foundation.contracts.sandbox import RepoMountSpec, SandboxPolicy
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    InboxItemRecord,
    PolicyBindingRecord,
    PolicyStatementRecord,
    ShiftRecord,
    WorkEntryRecord,
    WorkItemRecord,
    WorkRelationRecord,
)
from sourdough.foundation.coverage import BoundedList, CoverageAccumulator
from sourdough.foundation.errors import PolicyDeniedError
from sourdough.foundation.storage.engine import SqlStateStore
from sourdough.runtime.proxy.server import SandboxProxyDeps, create_sandbox_proxy_app
from sourdough.runtime.proxy.tokens import ShiftTokenRegistry
from sourdough.runtime.repos.local_git import LocalGitRepoStore
from sourdough.runtime.secrets.env import EnvSecretStore


class _FakeClock:
    def __init__(self, now_ns: int = 1_770_000_000_000_000_000) -> None:
        self._now = now_ns

    def now_ns(self) -> int:
        return self._now

    def advance(self, seconds: int) -> None:
        self._now += seconds * 1_000_000_000


class _DummyAdapterCfg(BaseModel):
    base_url: str = "https://api.example.test"


class _StubConnectorAdapter:
    adapter_type = "stub_svc"
    capabilities = ConnectorCapabilities(
        supports_outbound=True,
        supports_views=True,
        requires_explicit_read_only_policy=False,
    )

    def config_schema(self) -> type[BaseModel]:
        return _DummyAdapterCfg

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
        return (
            ConnectorActionSpec(
                name="read_item",
                summary="Read an item",
                input_schema={"type": "object", "properties": {}},
                read_only_hint=True,
                destructive_hint=False,
            ),
            ConnectorActionSpec(
                name="write_item",
                summary="Mutate an item",
                input_schema={"type": "object", "properties": {}},
                read_only_hint=False,
                destructive_hint=True,
            ),
        )

    async def list_actions(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> Sequence[ConnectorActionSpec]:
        del http, auth
        return self.static_actions(config)

    def list_views(self, config: BaseModel | None = None) -> Sequence[ConnectorViewSpec]:
        del config
        return (ConnectorViewSpec(view_id="overview", title="Overview", layout="table"),)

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
        return {"ok": True}

    async def invoke(
        self,
        config: BaseModel,
        request: ActionInvokeRequest,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> InvokeOutcome:
        del config, request, http, auth
        return InvokeSucceeded(data={"ok": True})

    async def reconcile(
        self,
        config: BaseModel,
        idempotency_key: str,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> ReconcileOutcome:
        del config, idempotency_key, http, auth
        return ReconcileUnsupported(reason="not supported")

    async def parse_webhook(
        self,
        config: BaseModel,
        raw_request: RawWebhookRequest,
        *,
        webhook_auth: AuthContext | None,
    ) -> Sequence[NormalizedInboundEvent] | WebhookParseResult:
        del config, raw_request, webhook_auth
        return ()


def _stmt(
    action_pattern: str,
    *,
    effect: str = "allow",
    resource_pattern: str = "*",
    condition_json: str = "{}",
) -> PolicyStatementRecord:
    return PolicyStatementRecord(
        statement_id="",
        policy_id="",
        effect="deny" if effect == "deny" else "allow",
        action_pattern=action_pattern,
        resource_pattern=resource_pattern,
        condition_json=condition_json,
    )


def _sample_shift_input(
    shift_id: str,
    *,
    agent_id: str = "worker",
    authorized_actions: tuple[str, ...] = (),
) -> ShiftExecutionInput:
    return ShiftExecutionInput(
        instance_id="test",
        shift_id=shift_id,
        agent_id=agent_id,
        name="Worker",
        fencing_token=1,
        adapter="acp",
        provider="openai_codex",
        model="gpt-5-mini",
        reasoning_effort="medium",
        mission="Operate alpha only",
        sandbox_image="sourdough:test",
        sandbox_policy=SandboxPolicy(),
        repo_mount=RepoMountSpec(agent_dir=f"agents/{agent_id}"),
        gateway_url="http://127.0.0.1:8081",
        shift_token="tok",
        triggers=(),
        authorized_actions=authorized_actions,
    )


def _make_demo_gateway(state: SqlStateStore) -> ActionGateway:
    cfg = RuntimeConfig()
    policies = PolicyService(state=state, config_provider=lambda: cfg)

    async def _ok_handler(req: ActionCallRequest) -> Mapping[str, Any]:
        del req
        return {"ok": True}

    catalog = {
        name: ActionSpec(
            descriptor=ActionDescriptor(
                name=name, namespace="demo", summary=name, input_schema={}, mutating=mut
            ),
            handler=_ok_handler,
        )
        for name, mut in (
            ("demo.read", False),
            ("demo.write", True),
            ("demo.secret_write", True),
        )
    }
    gateway = ActionGateway(catalog=catalog, policies=policies, pause=OperationalPauseService())
    pol = policies.upsert_policy(
        name="worker-demo",
        description="demo",
        statements=[_stmt("demo.read"), _stmt("demo.write")],
        actor_id="board:owner",
    )
    policies.bind_policy(
        BindPolicyInput(
            subject_id="agent:worker",
            policy_id=pol.policy_id,
            binding_kind="grant",
            actor_id="board:owner",
        )
    )
    return gateway


def test_coverage_accumulator_precedence_and_bounded_list() -> None:
    """Zero observations finalize to unknown; precedence is unknown > partial > complete."""
    empty = CoverageAccumulator()
    assert empty.status == "unknown"
    assert empty.to_dict() == {
        "status": "unknown",
        "reasons": ["no_observations"],
        "omitted_counts": {},
    }

    acc = CoverageAccumulator()
    acc.observe_complete()
    assert acc.to_dict()["status"] == "complete"
    acc.observe_bounded_query("shifts", returned=10, limit=5000)
    assert acc.to_dict()["status"] == "complete"

    acc.observe_bounded_query("shifts", returned=5000, limit=5000)
    assert acc.to_dict()["status"] == "partial"
    assert "shifts_limit_reached:5000" in acc.reasons

    bl = BoundedList.from_sequence([1, 2, 3, 4, 5], limit=2, take_tail=True)
    assert bl.items == (4, 5)
    assert bl.omitted_count == 3
    assert bl.total_count == 5
    assert bl.omitted_suffix() == " (+3 omitted)"

    acc.observe_bounded_list("items", bl)
    assert acc.omitted_counts == {"items": 3}

    acc.observe_unknown("remote", reason="store_unavailable")
    assert acc.to_dict()["status"] == "unknown"
    acc.observe_complete()
    acc.observe_partial("other", reason="capped", omitted=2)
    assert acc.to_dict()["status"] == "unknown"

    with pytest.raises(ValueError, match="limit must be >= 0"):
        BoundedList.from_sequence([1, 2], limit=-1)
    with pytest.raises(ValueError, match="omitted_count must be >= 0"):
        BoundedList(items=(1,), omitted_count=-1)

    bad_lim = CoverageAccumulator()
    bad_lim.observe_bounded_query("shifts", returned=0, limit=0)
    assert bad_lim.status == "unknown"
    assert "shifts_invalid_limit:0" in bad_lim.reasons


@pytest.mark.asyncio
async def test_shift_action_counters_survive_ring_buffer_eviction(tmp_path: pathlib.Path) -> None:
    """Oracle 1: 128 read-only + 129th mutating action yields no_op=False & omitted_actions=1."""
    state = SqlStateStore.from_data_dir(tmp_path / "state")
    try:
        gateway = _make_demo_gateway(state)
        parsed = ParsedAgentOutput(assistant_text="done")

        # Case A: 128 read-only + 129th mutating -> no_op == False, omitted_actions == 1
        for i in range(128):
            await gateway.call_action(
                ActionCallRequest("agent:worker", "demo.read", {"n": i}, shift_id="sh-1")
            )
        await gateway.call_action(
            ActionCallRequest("agent:worker", "demo.write", {}, shift_id="sh-1")
        )
        r1 = build_shift_receipt(
            _sample_shift_input("sh-1"),
            ReceiptBuildInput(
                "succeeded", None, "clean", parsed, actions=gateway.get_shift_action_summary("sh-1")
            ),
        )
        assert (r1.no_op, r1.mutating_action_count, r1.total_actions, r1.omitted_actions) == (
            False,
            1,
            129,
            1,
        )
        assert len(r1.actions) == 128 and r1.denied_actions == 0

        # Case B: 1st mutating call evicted by 128 subsequent read-only calls -> STILL no_op=False
        await gateway.call_action(
            ActionCallRequest("agent:worker", "demo.write", {}, shift_id="sh-2")
        )
        for i in range(128):
            await gateway.call_action(
                ActionCallRequest("agent:worker", "demo.read", {"n": i}, shift_id="sh-2")
            )
        r2 = build_shift_receipt(
            _sample_shift_input("sh-2"),
            ReceiptBuildInput(
                "succeeded", None, "clean", parsed, actions=gateway.get_shift_action_summary("sh-2")
            ),
        )
        assert r2.no_op is False and r2.mutating_action_count == 1 and r2.omitted_actions == 1
        assert all(a.action == "demo.read" for a in r2.actions)

        # Case C: 128 read-only + 129th denied mutating call -> no_op == True, denied_actions == 1
        for i in range(128):
            await gateway.call_action(
                ActionCallRequest("agent:worker", "demo.read", {"n": i}, shift_id="sh-3")
            )
        with pytest.raises(PolicyDeniedError):
            await gateway.call_action(
                ActionCallRequest("agent:worker", "demo.secret_write", {}, shift_id="sh-3")
            )
        r3 = build_shift_receipt(
            _sample_shift_input("sh-3"),
            ReceiptBuildInput(
                "succeeded", None, "clean", parsed, actions=gateway.get_shift_action_summary("sh-3")
            ),
        )
        assert (r3.no_op, r3.mutating_action_count, r3.denied_actions, r3.omitted_actions) == (
            True,
            0,
            1,
            1,
        )
    finally:
        state.close()


def test_scorecard_coverage_propagates_query_and_slice_caps(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scorecard emits complete on untruncated windows and partial with reasons/omitted on caps."""
    clock = _FakeClock()
    state = SqlStateStore.from_data_dir(tmp_path / "state")
    try:
        with state.begin_write() as uow:
            uow.agents.insert(
                AgentRecord(
                    agent_id="worker",
                    name="Worker",
                    role="Engineer",
                    agent_dir="agents/worker",
                    mission="Build",
                    adapter="acp",
                    provider="openai_codex",
                    execution_profile_ref="default",
                    fencing_token=1,
                    status="active",
                    created_at_ns=clock.now_ns(),
                )
            )
            for idx in range(3):
                uow.scheduler.insert_shift(
                    ShiftRecord(
                        f"sh-{idx}", "worker", idx + 1, "{}", "running", clock.now_ns() + idx
                    )
                )
                uow.scheduler.finish_shift(
                    f"sh-{idx}", status="succeeded", finished_at_ns=clock.now_ns() + idx + 1
                )
            uow.collab.create_work_item(
                WorkItemRecord(
                    work_id="wk-cov",
                    title="Coverage test",
                    description="d",
                    kind="work",
                    status="in_progress",
                    priority=2,
                    version=1,
                    links_json="[]",
                    created_by="board:owner",
                    assignee_id="worker",
                    created_at_ns=clock.now_ns(),
                    updated_at_ns=clock.now_ns(),
                )
            )
            root_ids: list[int] = []
            for idx in range(4):
                ent, _ = uow.collab.add_work_entry(
                    WorkEntryRecord(
                        entry_id=0,
                        work_id="wk-cov",
                        author_id="board:owner",
                        kind="elicitation",
                        body=f"Question {idx}",
                        created_at_ns=clock.now_ns() + idx,
                        meta_json='{"target_id": "worker"}',
                    )
                )
                root_ids.append(ent.entry_id)
            for r_idx in range(2):
                uow.collab.add_work_entry(
                    WorkEntryRecord(
                        entry_id=0,
                        work_id="wk-cov",
                        author_id="agent:worker",
                        kind="comment",
                        body=f"Reply {r_idx}",
                        created_at_ns=clock.now_ns() + 10 + r_idx,
                        reply_to_entry_id=root_ids[-1],
                    )
                )
            uow.commit()

        full_card = scorecard_mod.compute_scorecard(state, agent_id="worker", clock=clock)
        assert full_card["coverage"] == {
            "status": "complete",
            "reasons": [],
            "omitted_counts": {},
        }

        monkeypatch.setattr(scorecard_mod, "_SHIFTS_QUERY_LIMIT", 2)
        monkeypatch.setattr(scorecard_mod, "_ELICIT_REPLY_LIMIT", 2)
        monkeypatch.setattr(scorecard_mod, "_ELICIT_REPLIES_QUERY_LIMIT", 2)
        cov = scorecard_mod.compute_scorecard(state, agent_id="worker", clock=clock)["coverage"]
        assert cov["status"] == "partial"
        assert "shifts_limit_reached:2" in cov["reasons"]
        assert "elicitation_replies_truncated:2/4" in cov["reasons"]
        assert "elicitation_reply_rows_limit_reached:2" in cov["reasons"]
        assert cov["omitted_counts"] == {"elicitation_replies": 2}
    finally:
        state.close()


def _create_test_branches(bare_path: pathlib.Path, work_dir: pathlib.Path) -> None:
    def _git(cwd: pathlib.Path, *args: str) -> None:
        env = {**os.environ, "SOURDOUGH_BYPASS_HOOK": "1"}
        res = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert res.returncode == 0, res.stderr

    _git(work_dir.parent, "clone", str(bare_path), str(work_dir))
    _git(work_dir, "config", "user.name", "worker")
    _git(work_dir, "config", "user.email", "worker@local")
    for bidx in range(3):
        bname = f"work/wk-main-b{bidx}"
        _git(work_dir, "checkout", "-B", bname, "origin/main")
        for fidx in range(23 if bidx == 0 else 1):
            fp = work_dir / f"files/f_{bidx}_{fidx}.txt"
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(f"line {fidx}\n", encoding="utf-8")
        _git(work_dir, "add", ".")
        _git(work_dir, "commit", "-m", f"branch {bidx}")
        _git(work_dir, "push", "origin", bname)


async def _seed_truncated_work_fixture(
    state: SqlStateStore, repo: LocalGitRepoStore, tmp_path: pathlib.Path, clock: _FakeClock
) -> str:
    repo.ensure_repo(initial_files={"README.md": b"# Repo\n"})
    _create_test_branches(tmp_path / "repo", tmp_path / "clone")
    board = WorkBoardService(state=state, transport=FakeEventTransport(), clock=clock)
    parent, _ = await board.create_item(
        CreateWorkInput(
            title="Main work",
            description="Desc",
            kind="work",
            links=("branch:work/wk-main-b0", "branch:work/wk-main-b1", "branch:work/wk-main-b2"),
            created_by="board:owner",
        )
    )
    blocker_ids = [
        (await board.create_item(CreateWorkInput(title=f"Blocker {i}", created_by="board:owner")))[
            0
        ].work_id
        for i in range(10)
    ]
    for i in range(8):
        await board.create_item(
            CreateWorkInput(title=f"Child {i}", parent_id=parent.work_id, created_by="board:owner")
        )
    with state.begin_write() as uow:
        for bid in blocker_ids:
            uow.collab.add_relation(
                WorkRelationRecord(bid, parent.work_id, "blocks", "board:owner", clock.now_ns())
            )
        for i in range(5):
            uow.collab.add_work_entry(
                WorkEntryRecord(
                    0,
                    parent.work_id,
                    "board:owner",
                    "elicitation",
                    f"Elicitation {i}",
                    clock.now_ns() + i,
                    meta_json='{"target_id": "worker"}',
                )
            )
        for i in range(10):
            uow.collab.add_work_entry(
                WorkEntryRecord(
                    0,
                    parent.work_id,
                    "board:owner",
                    "comment",
                    f"Comment {i}",
                    clock.now_ns() + 100 + i,
                )
            )
        uow.commit()
    return parent.work_id


@pytest.mark.asyncio
async def test_wake_context_emits_explicit_omitted_indicators(tmp_path: pathlib.Path) -> None:
    """Wake Context explicitly renders (+N omitted) for sliced diffstats, entries & relations."""
    clock = _FakeClock()
    state = SqlStateStore.from_data_dir(tmp_path / "state")
    repo = LocalGitRepoStore(tmp_path / "repo")
    try:
        work_id = await _seed_truncated_work_fixture(state, repo, tmp_path, clock)
        now = clock.now_ns()
        batch = [
            InboxItemRecord(
                "inb-1",
                "worker",
                "ev-1",
                "work.assigned",
                f'{{"work_id": "{work_id}"}}',
                0,
                "running",
                1,
                now,
                now,
                now,
            )
        ]
        md = build_wake_context_md(state, batch, repo=repo)
        assert "(+3 omitted)" in md
        assert "additional branches: (+1 omitted)" in md
        assert "blocked_by:" in md and "(+2 omitted)" in md
        assert "(+7 omitted)" in md
    finally:
        state.close()


def _setup_scoped_connector_env(
    state: SqlStateStore, clock: _FakeClock
) -> tuple[RuntimeConfig, PolicyService, AgentService, ActionGateway, str]:
    cfg = RuntimeConfig()
    policies = PolicyService(
        state=state, config_provider=lambda: cfg, hooks=PolicyServiceHooks(clock=clock)
    )
    agents = AgentService(state=state, config_provider=lambda: cfg)
    connectors = ConnectorService(
        state=state,
        adapters={"stub_svc": _StubConnectorAdapter()},
        secrets=EnvSecretStore(environ={}),
        transport=FakeEventTransport(),
        hooks=ConnectorServiceHooks(clock=clock, policies=policies),
    )
    gateway = ActionGateway(
        catalog={}, policies=policies, pause=OperationalPauseService(), connector_bridge=connectors
    )
    connectors.register_connector(
        RegisterConnectorInput(
            name="alpha", adapter_type="stub_svc", ledger_authority="none", config={}
        )
    )
    connectors.register_connector(
        RegisterConnectorInput(
            name="beta", adapter_type="stub_svc", ledger_authority="none", config={}
        )
    )
    connectors.register_connector(
        RegisterConnectorInput(
            name="live_svc",
            adapter_type="stub_svc",
            ledger_authority="authoritative",
            config={},
            call_policy={
                "action_policies": {
                    "read_item": {"effect_class": "financial_commit"},
                    "write_item": {"effect_class": "financial_commit"},
                }
            },
        )
    )
    pol_list = policies.upsert_policy(
        name="conn-list",
        description="list",
        statements=[_stmt("connector.list")],
        actor_id="board:owner",
    )
    pol_alpha = policies.upsert_policy(
        name="conn-alpha-ro",
        description="alpha read + view",
        statements=[
            _stmt("connector.*.read_item", resource_pattern="connector:alpha"),
            _stmt("connector.view", resource_pattern="connector:alpha"),
        ],
        actor_id="board:owner",
    )
    pol_live = policies.upsert_policy(
        name="conn-live-wildcard",
        description="blocked by external_effect_policy financial_commit=deny",
        statements=[_stmt("connector.live_svc.*", resource_pattern="connector:live_svc")],
        actor_id="board:owner",
    )
    worker = agents.hire(
        HireAgentInput(
            agent_id="worker",
            name="Worker",
            role="Engineer",
            execution_profile_ref="default",
            mission="Operate alpha only",
            actor_id="board:owner",
            grant_policy_ids=(pol_list.policy_id, pol_alpha.policy_id, pol_live.policy_id),
        )
    )
    return cfg, policies, agents, gateway, worker.agent_id


@pytest.mark.asyncio
async def test_iam_partial_eval_zero_scope_leak_across_all_surfaces(
    tmp_path: pathlib.Path,
) -> None:
    """Oracle 2: Non-Board actor with connector:alpha sandbox sees zero beta/live anywhere."""
    clock = _FakeClock()
    state = SqlStateStore.from_data_dir(tmp_path / "state")
    try:
        _, policies, agents, gateway, worker_id = _setup_scoped_connector_env(state, clock)
        actor = f"agent:{worker_id}"

        # Surface 1: /v1/actions (gateway.list_actions)
        listed = await gateway.list_actions(actor)
        names = {d.name for d in listed}
        assert {"connector.list", "connector.view", "connector.alpha.read_item"} <= names
        assert "connector.alpha.write_item" not in names
        assert not any(n.startswith(("connector.beta.", "connector.live_svc.")) for n in names)

        # Surface 2: sd describe (gateway.describe_action)
        assert (await gateway.describe_action(actor, "connector.alpha.read_item")).name == (
            "connector.alpha.read_item"
        )
        for denied in (
            "connector.alpha.write_item",
            "connector.beta.read_item",
            "connector.live_svc.read_item",
        ):
            with pytest.raises(PolicyDeniedError):
                await gateway.describe_action(actor, denied)

        # Surface 3: connector.list (compact & detail=True) + Board parity + view stripping
        compact = (await gateway.call_action(ActionCallRequest(actor, "connector.list", {}))).data
        assert [c["name"] for c in compact["connectors"]] == ["alpha"]
        detail = (
            await gateway.call_action(ActionCallRequest(actor, "connector.list", {"detail": True}))
        ).data
        assert [c["name"] for c in detail["connectors"]] == ["alpha"]
        assert [a["action"] for a in detail["connectors"][0]["actions"]] == [
            "connector.alpha.read_item"
        ]
        assert len(detail["connectors"][0]["views"]) == 1

        board_detail = (
            await gateway.call_action(
                ActionCallRequest("board:owner", "connector.list", {"detail": True})
            )
        ).data
        assert {c["name"] for c in board_detail["connectors"]} == {"alpha", "beta", "live_svc"}

        pol_nv = policies.upsert_policy(
            name="conn-alpha-noview",
            description="alpha read without view",
            statements=[
                _stmt("connector.list"),
                _stmt("connector.alpha.read_item", resource_pattern="connector:alpha"),
            ],
            actor_id="board:owner",
        )
        nv = agents.hire(
            HireAgentInput(
                agent_id="noview",
                name="NoView",
                role="Engineer",
                execution_profile_ref="default",
                mission="No views",
                actor_id="board:owner",
                grant_policy_ids=(pol_nv.policy_id,),
            )
        )
        nv_detail = (
            await gateway.call_action(
                ActionCallRequest(f"agent:{nv.agent_id}", "connector.list", {"detail": True})
            )
        ).data
        assert nv_detail["connectors"][0]["views"] == []

        # Surface 4: Layer 1 prompt (O(1) capability summary, zero connector leakage)
        layer1 = render_layer1_system_md(
            _sample_shift_input(
                "sh-l1", agent_id=worker_id, authorized_actions=tuple(d.name for d in listed)
            )
        ).decode("utf-8")
        assert "external connectors: authorized" in layer1
        assert "connector.beta" not in layer1
        assert "connector.live_svc" not in layer1
        assert "connector.alpha.write_item" not in layer1
    finally:
        state.close()


def test_partial_evaluator_enforces_abac_conditions_and_company_denies() -> None:
    """Partial evaluator checks company_denied_actions, binding scope, and known ABAC keys."""
    binding = PolicyBindingRecord(
        binding_id="b-1",
        subject_id="agent:a1",
        policy_id="p-1",
        binding_kind="grant",
        resource_scope="connector:alpha",
        granted_by="board:owner",
        created_at_ns=1,
    )
    stmt = _stmt(
        "connector.*", resource_pattern="connector:*", condition_json='{"ledger_authority": "none"}'
    )
    resolved = [ResolvedBinding(binding=binding, statements=(stmt,))]
    eff_policy = {
        "read": "allow",
        "internal_write": "allow",
        "external_commit": "require_approval",
        "financial_commit": "deny",
    }

    assert can_action_possibly_be_allowed(
        ActionCandidate(
            "connector.alpha.read",
            "connector:alpha",
            {"ledger_authority": "none", "effect_class": "read"},
        ),
        resolved,
        external_effect_policy=eff_policy,
        now_ns=10,
    )
    assert not can_action_possibly_be_allowed(
        ActionCandidate(
            "connector.beta.read",
            "connector:beta",
            {"ledger_authority": "none", "effect_class": "read"},
        ),
        resolved,
        external_effect_policy=eff_policy,
        now_ns=10,
    )
    assert not can_action_possibly_be_allowed(
        ActionCandidate(
            "connector.alpha.read",
            "connector:alpha",
            {"ledger_authority": "authoritative", "effect_class": "read"},
        ),
        resolved,
        external_effect_policy=eff_policy,
        now_ns=10,
    )
    assert not can_action_possibly_be_allowed(
        ActionCandidate(
            "connector.alpha.read",
            "connector:alpha",
            {"ledger_authority": "none", "effect_class": "read"},
        ),
        resolved,
        company_denied_actions=("connector.alpha.*",),
        external_effect_policy=eff_policy,
        now_ns=10,
    )
    assert not can_action_possibly_be_allowed(
        ActionCandidate(
            "connector.alpha.transfer",
            "connector:alpha",
            {"ledger_authority": "none", "effect_class": "financial_commit"},
        ),
        resolved,
        external_effect_policy=eff_policy,
        now_ns=10,
    )


def test_sandbox_proxy_http_routes_enforce_iam_partial_eval_end_to_end(
    tmp_path: pathlib.Path,
) -> None:
    """Oracle 2 over real Starlette ASGI routes (/v1/actions, /v1/actions/{a}, connector.list)."""
    clock = _FakeClock()
    state = SqlStateStore.from_data_dir(tmp_path / "state")
    try:
        _, _, _, gateway, worker_id = _setup_scoped_connector_env(state, clock)
        tokens = ShiftTokenRegistry(clock=clock)
        raw_tok = tokens.mint(
            ShiftPrincipal(
                instance_id="test",
                agent_id=worker_id,
                shift_id="sh-http",
                fencing_token=1,
                expires_at_ns=clock.now_ns() + 60_000_000_000,
                agent_dir=f"agents/{worker_id}",
            )
        )
        app = create_sandbox_proxy_app(
            SandboxProxyDeps(
                tokens=tokens,
                dispatcher=gateway,
                bare_repo_path=tmp_path / "repo.git",
                repo_write_lock=threading.Lock(),
            )
        )
        headers = {"Authorization": f"Bearer {raw_tok}"}
        with TestClient(app) as client:
            r_list = client.get("/v1/actions", headers=headers)
            assert r_list.status_code == 200
            names = {a["name"] for a in r_list.json()["data"]["actions"]}
            assert "connector.alpha.read_item" in names
            assert not any(n.startswith(("connector.beta.", "connector.live_svc.")) for n in names)

            assert (
                client.get("/v1/actions/connector.alpha.read_item", headers=headers).status_code
                == 200
            )
            assert (
                client.get("/v1/actions/connector.beta.read_item", headers=headers).status_code
                == 403
            )
            assert (
                client.get("/v1/actions/connector.live_svc.read_item", headers=headers).status_code
                == 403
            )

            r_call = client.post(
                "/v1/actions/call",
                headers=headers,
                json={"action": "connector.list", "args": {"detail": True}},
            )
            assert r_call.status_code == 200
            conns = r_call.json()["data"]["connectors"]
            assert [c["name"] for c in conns] == ["alpha"]
            assert [a["action"] for a in conns[0]["actions"]] == ["connector.alpha.read_item"]

        # Fail-closed guard: empty visibility strips all actions & views (never fail open).
        with state.begin_read() as ro:
            all_conns = ro.connectors.list_connectors()
        adapter = _StubConnectorAdapter()
        deps = ConnectorDiscoveryDeps(
            adapters={"stub_svc": adapter},
            presets=(),
            hydrate_actions=lambda _rec: adapter.static_actions(_DummyAdapterCfg()),
            parse_config=lambda _rec, _ad: _DummyAdapterCfg(),
        )
        payload = build_connector_list_payload(all_conns, detail=True, deps=deps, visibility={})
        connectors_list = payload["connectors"]
        assert isinstance(connectors_list, list)
        assert all(
            isinstance(c, dict) and c["actions"] == [] and c["views"] == [] for c in connectors_list
        )
    finally:
        state.close()
