"""Boundary & Flow tests for PR 1: Execution Kernel & Context VM (REQ-SYS-01..07)."""

from __future__ import annotations

import json
import pathlib
from collections.abc import Callable, Mapping
from typing import Any

import httpx
import pytest
from alembic import command as alembic_command
from starlette.testclient import TestClient
from tests.fakes.events import FakeEventTransport
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.agent import (
    AgentShiftRunner,
    GitPullResult,
    GitPushResult,
    JsonlSessionStore,
    ShiftRunnerHooks,
)
from sourdough.company import (
    ActionGateway,
    AdminAuditDeps,
    CompanyAdminAuditOps,
    CompanyDispatcher,
    DispatcherHooks,
    LedgerService,
    OperationalPauseService,
    PolicyService,
)
from sourdough.company.handlers.oversight import build_oversight_actions
from sourdough.foundation.config import ConfigManager, ExecutionProfileConfig
from sourdough.foundation.contracts.execution import (
    ShiftActionTrace,
    ShiftExecutionInput,
    ShiftExecutionResult,
    ShiftReceipt,
)
from sourdough.foundation.contracts.proxy import ActionCallRequest, ShiftPrincipal, UsageRecordInput
from sourdough.foundation.contracts.sandbox import (
    ExecRequest,
    RepoMountSpec,
    SandboxHandle,
    SandboxRuntime,
)
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    InboxItemRecord,
    PolicyBindingRecord,
    PolicyRecord,
    PolicyStatementRecord,
    ShiftRecord,
)
from sourdough.foundation.errors import PreconditionFailedError
from sourdough.foundation.scrubbing import REDACTED_SENTINEL
from sourdough.foundation.storage import SqlStateStore
from sourdough.foundation.storage.migrations import build_alembic_config
from sourdough.runtime.proxy import (
    LlmProxyOptions,
    LlmProxyService,
    ProviderEndpoint,
    SandboxProxyDeps,
    ShiftTokenRegistry,
    create_sandbox_proxy_app,
)
from sourdough.runtime.repos import LocalGitRepoStore
from sourdough.runtime.secrets import EnvSecretStore


class _FakeClock:
    def __init__(self, now: int = 1_000_000_000) -> None:
        self.now = now

    def now_ns(self) -> int:
        return self.now


class _FixedIds:
    def __init__(self, ids: list[str]) -> None:
        self._ids = list(ids)

    def new_id(self, prefix: str = "") -> str:
        return self._ids.pop(0) if self._ids else f"{prefix}_extra"


class _RecordingRunner:
    """Fake ShiftRunner recording inputs and returning scripted results or raising faults."""

    def __init__(self) -> None:
        self.calls: list[ShiftExecutionInput] = []
        self.next_error: Exception | None = None
        self.next_result: ShiftExecutionResult | None = None

    async def run_shift(self, shift: ShiftExecutionInput) -> ShiftExecutionResult:
        self.calls.append(shift)
        if self.next_error is not None:
            err = self.next_error
            self.next_error = None
            raise err
        if self.next_result is not None:
            res = self.next_result
            self.next_result = None
            return ShiftExecutionResult(
                shift_id=shift.shift_id,
                status=res.status,
                sandbox_id=res.sandbox_id,
                repo_before_sha=res.repo_before_sha,
                repo_after_sha=res.repo_after_sha,
                no_op=res.no_op,
                error_code=res.error_code,
                summary=res.summary,
                receipt=res.receipt,
                sync_conflict_branch=res.sync_conflict_branch,
            )
        return ShiftExecutionResult(shift_id=shift.shift_id, status="succeeded", no_op=True)

    async def interrupt_shift(self, agent_id: str, shift_id: str) -> bool:
        return False


class _NdjsonAdapter:
    adapter_name = "acp"

    def __init__(self, secret_text: str) -> None:
        self._secret = secret_text

    def layer1_files(self, shift: ShiftExecutionInput) -> Mapping[str, bytes]:
        return {"/tmp/layer1.md": b"rules"}

    def build_exec_request(
        self, shift: ShiftExecutionInput, *, prompt_path: str, warm_sandbox: bool
    ) -> ExecRequest:
        line = json.dumps(
            {
                "params": {
                    "update": {
                        "content": {
                            "type": "text",
                            "text": f"Posted work update using key {self._secret}",
                        }
                    }
                }
            }
        )
        return ExecRequest(argv=("python3", "-c", f"print({line!r})"), cwd="/repo", env={})

    def build_cancel_request(self, shift: ShiftExecutionInput) -> ExecRequest | None:
        return None


def _seed_agent(state: SqlStateStore, agent_id: str = "ceo") -> None:
    with state.begin_write() as uow:
        uow.agents.insert(
            AgentRecord(
                agent_id=agent_id,
                name="CEO",
                agent_dir=f"agents/{agent_id}",
                mission="Operate company.",
                adapter="acp",
                provider="openai_codex",
                execution_profile_ref="default",
                fencing_token=1,
                status="active",
                created_at_ns=10,
            )
        )
        uow.commit()


def _enqueue(
    state: SqlStateStore,
    *,
    item_id: str,
    event_id: str,
    topic: str,
    payload: Mapping[str, Any],
    agent_id: str = "ceo",
    now_ns: int = 10,
) -> None:
    with state.begin_write() as uow:
        uow.scheduler.enqueue_inbox_idempotent(
            InboxItemRecord(
                item_id=item_id,
                agent_id=agent_id,
                event_id=event_id,
                topic=topic,
                event_payload_json=json.dumps(dict(payload), sort_keys=True),
                priority=1,
                state="queued",
                attempt_count=0,
                next_attempt_at_ns=now_ns,
                created_at_ns=now_ns,
                updated_at_ns=now_ns,
            )
        )
        uow.commit()


def _grant_usage_report(state: SqlStateStore) -> None:
    with state.begin_write() as uow:
        uow.policies.upsert_policy(
            PolicyRecord("pol-u", "usage-read", "", 1, "board:owner", 10, 10),
            [PolicyStatementRecord("st-u", "pol-u", "allow", "usage.report", "*", "{}")],
        )
        uow.policies.bind_policy(
            PolicyBindingRecord("b-u", "agent:ceo", "pol-u", "grant", "*", "board:owner", 10)
        )
        uow.commit()


def _build_llm_test_harness(
    tmp_path: pathlib.Path,
    *,
    max_requests_per_shift: int | Callable[[], int] = 0,
) -> tuple[
    SqlStateStore, LlmProxyService, ShiftTokenRegistry, ActionGateway, TestClient, list[int]
]:
    data_dir = tmp_path / "data"
    state = SqlStateStore.from_data_dir(data_dir)
    cfg_mgr = ConfigManager(data_dir / "config.json")
    ledger = LedgerService(state=state, config_provider=lambda: cfg_mgr.get().config)
    secrets = EnvSecretStore(prefix="T_LLM_", environ={})
    sec_ref = secrets.put_secret("openai", "sk-test-token")
    _seed_agent(state)
    _grant_usage_report(state)
    with state.begin_write() as uow:
        uow.scheduler.insert_shift(
            ShiftRecord(
                shift_id="sh-turns",
                agent_id="ceo",
                fencing_token=1,
                execution_profile_snapshot_json="{}",
                status="running",
                started_at_ns=10,
            )
        )
        uow.commit()

    turn_usage = [
        {
            "prompt_tokens": 10_000,
            "completion_tokens": 200,
            "prompt_tokens_details": {"cached_tokens": 2_000},
        },
        {
            "prompt_tokens": 60_000,
            "completion_tokens": 500,
            "prompt_tokens_details": {"cached_tokens": 50_000},
            "completion_tokens_details": {"reasoning_tokens": 1_500},
        },
    ]
    hits = [0]

    def _mock_upstream(req: httpx.Request) -> httpx.Response:
        idx = min(hits[0], len(turn_usage) - 1)
        hits[0] += 1
        return httpx.Response(200, json={"model": "gpt-6-luna", "usage": turn_usage[idx]})

    llm = LlmProxyService(
        endpoints={
            "openai_codex": ProviderEndpoint(
                provider="openai_codex",
                upstream_base_url="https://api.openai.test/v1",
                secret_ref=sec_ref,
                billing_mode="subscription",
            )
        },
        secret_store=secrets,
        usage_sink=ledger,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_mock_upstream)),
        options=LlmProxyOptions(max_requests_per_shift=max_requests_per_shift),
    )
    tokens = ShiftTokenRegistry()
    repo = LocalGitRepoStore(data_dir / "repo.git")
    pause = OperationalPauseService(state_path=data_dir / "state" / "pause.json")
    policies = PolicyService(state=state, config_provider=lambda: cfg_mgr.get().config)
    catalog = {spec.descriptor.name: spec for spec in build_oversight_actions(state=state)}
    gateway = ActionGateway(catalog=catalog, policies=policies, pause=pause)
    app = create_sandbox_proxy_app(
        SandboxProxyDeps(
            tokens=tokens,
            dispatcher=gateway,
            bare_repo_path=repo.bare_repo_path,
            repo_write_lock=repo.repo_write_lock,
            pause_guard=pause,
            llm_proxy=llm,
        )
    )
    return state, llm, tokens, gateway, TestClient(app), hits


@pytest.mark.asyncio
async def test_shift_fsm_settles_on_provisioning_and_git_sync_faults(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-SYS-01: Provisioning/sync exceptions settle immediately with zero zombie locks."""
    data_dir = tmp_path / "data"
    state = SqlStateStore.from_data_dir(data_dir)
    cfg_mgr = ConfigManager(data_dir / "config.json")
    tokens = ShiftTokenRegistry()
    clock = _FakeClock(5_000_000_000)
    settled_ids: list[str] = []
    runner = _RecordingRunner()
    _seed_agent(state)
    _enqueue(
        state, item_id="in-1", event_id="ev-1", topic="work.assigned", payload={"work_id": "w1"}
    )
    dispatcher = CompanyDispatcher(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        runner=runner,
        tokens=tokens,
        hooks=DispatcherHooks(
            transport=FakeEventTransport(), on_shift_settled=settled_ids.append, clock=clock
        ),
    )

    runner.next_error = RuntimeError("Sandbox acquire refused: container daemon offline")
    out1 = await dispatcher.dispatch_agent("ceo")
    assert out1.dispatched is True and out1.result is not None
    assert out1.result.status == "failed" and out1.result.error_code == "provisioning_error"
    assert tokens.active_count == 0 and out1.shift_id in settled_ids

    with state.begin_read() as ro:
        assert ro.scheduler.get_running_shift("ceo") is None
        row = ro.scheduler.list_inbox_items(agent_id="ceo")[0]
        assert row.state == "queued" and row.next_attempt_at_ns > clock.now

    for attempt in range(2, 6):
        clock.now += 2_000_000_000_000
        runner.next_error = PreconditionFailedError("Sandbox git fetch failed: connection reset")
        out_n = await dispatcher.dispatch_agent("ceo")
        assert out_n.result is not None and out_n.result.error_code == "git_sync_error"
        assert tokens.active_count == 0
        with state.begin_read() as ro:
            assert ro.scheduler.get_running_shift("ceo") is None
            expected = "queued" if attempt < 5 else "dead_letter"
            assert ro.scheduler.list_inbox_items(agent_id="ceo")[0].state == expected
    state.close()


@pytest.mark.asyncio
async def test_work_scoped_sessions_and_closed_work_reset(tmp_path: pathlib.Path) -> None:
    """REQ-SYS-06: Route sessions by work-<id> / ops / consolidation and reset closed work."""
    data_dir = tmp_path / "data"
    state = SqlStateStore.from_data_dir(data_dir)
    cfg_mgr = ConfigManager(data_dir / "config.json")
    runner = _RecordingRunner()
    _seed_agent(state)
    dispatcher = CompanyDispatcher(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        runner=runner,
        tokens=ShiftTokenRegistry(),
    )

    _enqueue(state, item_id="i1", event_id="e1", topic="work.assigned", payload={"work_id": "wk_a"})
    await dispatcher.dispatch_agent("ceo")
    c1 = runner.calls[-1]
    assert c1.session_scope == "work-wk_a" and c1.reset_session is False

    _enqueue(state, item_id="i2", event_id="e2", topic="work.assigned", payload={"work_id": "wk_b"})
    await dispatcher.dispatch_agent("ceo")
    c2 = runner.calls[-1]
    assert c2.session_scope == "work-wk_b" and c2.reset_session is False

    _enqueue(state, item_id="i3", event_id="e3", topic="message.posted", payload={"body": "hi"})
    await dispatcher.dispatch_agent("ceo")
    assert runner.calls[-1].session_scope == "ops"

    dispatcher.mark_work_closed("wk_b")
    _enqueue(
        state, item_id="i4", event_id="e4", topic="work.completed", payload={"work_id": "wk_b"}
    )
    await dispatcher.dispatch_agent("ceo")
    c4 = runner.calls[-1]
    assert c4.session_scope == "work-wk_b" and c4.reset_session is True

    _enqueue(state, item_id="i5", event_id="e5", topic="memory.consolidation_due", payload={})
    await dispatcher.dispatch_agent("ceo")
    c5 = runner.calls[-1]
    assert c5.session_scope == "consolidation"
    assert c5.shift_kind == "consolidation" and c5.reset_session is True
    state.close()


@pytest.mark.asyncio
async def test_tainted_session_reset_and_context_pressure_rollover(tmp_path: pathlib.Path) -> None:
    """REQ-SYS-02 & REQ-SYS-06: Abnormal exit taints scope; peak context triggers rollover."""
    data_dir = tmp_path / "data"
    state = SqlStateStore.from_data_dir(data_dir)
    cfg_mgr = ConfigManager(data_dir / "config.json")
    snap = cfg_mgr.get()
    cfg_mgr.patch(
        {
            "execution_profiles": {
                "default": ExecutionProfileConfig(
                    context_window_tokens=100_000, session_rollover_ratio=0.25
                ).model_dump(mode="json")
            }
        },
        base_hash=snap.base_hash,
    )
    runner = _RecordingRunner()
    _seed_agent(state)
    dispatcher = CompanyDispatcher(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        runner=runner,
        tokens=ShiftTokenRegistry(),
        hooks=DispatcherHooks(sessions=JsonlSessionStore(data_dir)),
    )

    _enqueue(state, item_id="i1", event_id="e1", topic="work.assigned", payload={"work_id": "wk_a"})
    runner.next_result = ShiftExecutionResult(
        shift_id="x", status="timed_out", error_code="shift_timeout"
    )
    await dispatcher.dispatch_agent("ceo")

    _enqueue(
        state,
        item_id="i2",
        event_id="e2",
        topic="work.review_requested",
        payload={"work_id": "wk_a"},
        now_ns=1,
    )
    runner.next_result = ShiftExecutionResult(
        shift_id="x",
        status="succeeded",
        receipt=ShiftReceipt(
            shift_id="sh-heavy",
            agent_id="ceo",
            shift_kind="standard",
            session_scope="work-wk_a",
            status="succeeded",
            no_op=False,
            peak_context_tokens=30_000,
            outcome_summary="Drafted section 1 cleanly.",
        ),
    )
    await dispatcher.dispatch_agent("ceo")
    assert runner.calls[-1].reset_session is True

    _enqueue(
        state,
        item_id="i3",
        event_id="e3",
        topic="work.changes_requested",
        payload={"work_id": "wk_a"},
        now_ns=1,
    )
    await dispatcher.dispatch_agent("ceo")
    assert runner.calls[-1].reset_session is True
    assert "Session Rollover Handoff" in runner.calls[-1].wake_context_md
    assert "Drafted section 1 cleanly." in runner.calls[-1].wake_context_md
    state.close()


@pytest.mark.asyncio
async def test_boundary_shift_receipt_exact_noop_and_admin_transcript(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-SYS-04: Single boundary ShiftReceipt parse, scrubbing, exact no_op, and :8080 surface."""
    data_dir = tmp_path / "data"
    state = SqlStateStore.from_data_dir(data_dir)
    repo = LocalGitRepoStore(data_dir / "repo.git")
    repo.ensure_repo(initial_files={"agents/ceo/MEMORY.md": b"# Memory\n"})
    cfg_mgr = ConfigManager(data_dir / "config.json")
    sessions = JsonlSessionStore(data_dir)
    _seed_agent(state)

    fake_secret = "sk" + "-live-" + "8" * 24
    actions_by_shift: dict[str, list[ShiftActionTrace]] = {
        "sh-act": [ShiftActionTrace("collab.post", True, "allowed", resource="ch:gen")]
    }
    branches_by_shift: dict[str, list[str]] = {"sh-br": ["work/ceo/research-doc"]}
    usage_by_shift: dict[str, list[UsageRecordInput]] = {
        "sh-act": [
            UsageRecordInput(
                agent_id="ceo",
                shift_id="sh-act",
                provider="openai_codex",
                model="gpt-6-luna",
                billing_mode="subscription",
                request_count=2,
                input_tokens=15_000,
                output_tokens=400,
                cached_tokens=10_000,
                reasoning_tokens=120,
                peak_context_tokens=9_500,
            )
        ]
    }

    def _pull(
        rt: SandboxRuntime, h: SandboxHandle, m: RepoMountSpec, tok: str, aid: str, sid: str
    ) -> GitPullResult:
        del rt, h, m, tok, aid, sid
        return GitPullResult(commit_sha="a" * 40)

    def _push(
        rt: SandboxRuntime, h: SandboxHandle, m: RepoMountSpec, tok: str, aid: str, sid: str
    ) -> GitPushResult:
        del rt, h, m, tok, aid, sid
        return GitPushResult(status="clean", commit_sha="a" * 40)

    runner = AgentShiftRunner(
        sandbox=FakeSandboxRuntime(tmp_path / "sbx"),
        adapter=_NdjsonAdapter(fake_secret),
        sessions=sessions,
        git_pull=_pull,
        git_push=_push,
        hooks=ShiftRunnerHooks(
            get_shift_actions=lambda sid: actions_by_shift.get(sid, ()),
            get_shift_usage=lambda sid: usage_by_shift.get(sid, ()),
            get_shift_pushed_branches=lambda sid: branches_by_shift.get(sid, ()),
        ),
    )
    dispatcher = CompanyDispatcher(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        runner=runner,
        tokens=ShiftTokenRegistry(),
        hooks=DispatcherHooks(
            transport=FakeEventTransport(),
            sessions=sessions,
            ids=_FixedIds(["sh-act", "ev-s1", "ev-f1", "sh-br", "ev-s2", "ev-f2", "sh-idle"]),
        ),
    )

    _enqueue(state, item_id="m1", event_id="em1", topic="work.assigned", payload={"work_id": "w9"})
    out_act = await dispatcher.dispatch_agent("ceo")
    assert out_act.result is not None and out_act.result.no_op is False
    assert out_act.result.receipt is not None
    assert out_act.result.receipt.mutating_action_count == 1
    assert fake_secret not in out_act.result.receipt.outcome_summary
    assert REDACTED_SENTINEL in out_act.result.receipt.outcome_summary

    audit_ops = CompanyAdminAuditOps(AdminAuditDeps(state=state, repo=repo, sessions=sessions))
    transcript = await audit_ops.get_shift_transcript("sh-act")
    assert transcript.receipt is not None
    assert transcript.receipt["peak_context_tokens"] == 9_500
    assert fake_secret not in json.dumps(
        {
            "shift": dict(transcript.shift),
            "receipt": dict(transcript.receipt),
            "entries": list(transcript.session_entries),
        }
    )
    assert (await audit_ops.list_shifts(agent_id="ceo")).shifts[0]["receipt"][
        "shift_id"
    ] == "sh-act"

    _enqueue(state, item_id="m2", event_id="em2", topic="work.assigned", payload={"work_id": "w9"})
    out_br = await dispatcher.dispatch_agent("ceo")
    assert out_br.result is not None and out_br.result.no_op is False
    assert out_br.result.receipt is not None
    assert out_br.result.receipt.branches_pushed == ("work/ceo/research-doc",)

    _enqueue(state, item_id="m3", event_id="em3", topic="timer.due", payload={})
    out_idle = await dispatcher.dispatch_agent("ceo")
    assert out_idle.result is not None and out_idle.result.no_op is True
    state.close()


@pytest.mark.asyncio
async def test_llm_proxy_turn_ceiling_peak_context_and_usage_report(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-SYS-05 & REQ-SYS-07: Peak context, cache ratio in usage.report, and 429 turn ceiling."""
    limit_box = [2]
    state, llm, tokens, gateway, client, hits = _build_llm_test_harness(
        tmp_path, max_requests_per_shift=lambda: limit_box[0]
    )
    tok = tokens.mint(
        ShiftPrincipal("inst-a", "ceo", "sh-turns", 1, expires_at_ns=10**20, agent_dir="agents/ceo")
    )
    hdrs = {"Authorization": f"Bearer {tok}"}

    assert (
        client.post("/v1/llm/openai_codex/responses", headers=hdrs, json={"i": 1}).status_code
        == 200
    )
    assert (
        client.post("/v1/llm/openai_codex/responses", headers=hdrs, json={"i": 2}).status_code
        == 200
    )
    blocked = client.post("/v1/llm/openai_codex/responses", headers=hdrs, json={"i": 3})
    assert blocked.status_code == 429 and blocked.json()["error"]["code"] == "shift_turn_limit"
    assert hits[0] == 2

    snap = llm.snapshot_shift_usage("sh-turns")
    assert len(snap) == 1 and snap[0].peak_context_tokens == 60_000
    llm.flush_shift_usage("sh-turns")

    limit_box[0] = 0
    tok2 = tokens.mint(
        ShiftPrincipal("inst-a", "ceo", "sh-unlim", 2, expires_at_ns=10**20, agent_dir="agents/ceo")
    )
    for idx in range(3):
        resp = client.post(
            "/v1/llm/openai_codex/responses",
            headers={"Authorization": f"Bearer {tok2}"},
            json={"i": idx},
        )
        assert resp.status_code == 200

    summary = (
        await gateway.call_action(ActionCallRequest(actor_id="agent:ceo", action="usage.report"))
    ).data
    assert summary["total_request_count"] == 2
    assert summary["total_input_tokens"] == 70_000 and summary["total_cached_tokens"] == 52_000
    assert summary["cache_hit_ratio"] == round(52_000 / 70_000, 4)
    assert summary["max_peak_context_tokens"] == 60_000
    assert summary["total_reasoning_tokens"] == 1_500
    assert summary["by_agent"]["ceo"]["peak_context_tokens"] == 60_000

    raw = (
        await gateway.call_action(
            ActionCallRequest(actor_id="agent:ceo", action="usage.report", args={"mode": "raw"})
        )
    ).data
    assert raw["records"][0]["peak_context_tokens"] == 60_000
    state.close()


def test_alembic_0002_peak_context_upgrade_and_downgrade(tmp_path: pathlib.Path) -> None:
    """Verify reversible Alembic migration 0002_usage_peak_context upgrades & downgrades cleanly."""
    cfg = build_alembic_config(f"sqlite+pysqlite:///{tmp_path / 'mig.sqlite'}")
    alembic_command.upgrade(cfg, "0001_core_20_tables")
    alembic_command.upgrade(cfg, "head")
    alembic_command.downgrade(cfg, "0001_core_20_tables")
    alembic_command.upgrade(cfg, "head")
