"""Connected Phase 1A End-to-End offline flow ($0 CI): Inbox -> Shift -> Git push -> Settle."""

from __future__ import annotations

import asyncio
import io
import json
import pathlib
from collections.abc import Mapping
from contextlib import redirect_stdout

from starlette.testclient import TestClient
from tests.fakes.events import FakeEventTransport
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.agent import AgentShiftRunner, GitPushResult, JsonlSessionStore
from sourdough.cli import main as cli_main
from sourdough.company.dispatch.dispatcher import (
    LEASE_FINALIZE_GRACE_SECONDS,
    CompanyDispatcher,
    DispatcherHooks,
)
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.contracts.execution import ShiftExecutionInput, ShiftExecutionResult
from sourdough.foundation.contracts.proxy import ShiftPrincipal
from sourdough.foundation.contracts.sandbox import (
    ExecRequest,
    RepoMountSpec,
    SandboxHandle,
    SandboxPolicy,
    SandboxRuntime,
    SandboxSpec,
)
from sourdough.foundation.contracts.state_models import AgentRecord, InboxItemRecord, ShiftRecord
from sourdough.foundation.storage import SqlStateStore
from sourdough.runtime.proxy import ShiftTokenRegistry
from sourdough.runtime.repos import (
    GitSyncContext,
    LocalGitRepoStore,
    commit_and_push_safety_net,
    sync_repo_in_sandbox,
)
from sourdough.server import _close_event_transport, build_control_plane


class _ScriptedAgentAdapter:
    """Offline test adapter writing one personal memory note inside /repo/agents/<id>/."""

    adapter_name = "acp"

    def layer1_files(self, shift: ShiftExecutionInput) -> Mapping[str, bytes]:
        return {"/tmp/sourdough/layer1.md": b"# Layer 1 Contract\n"}

    def build_exec_request(
        self,
        shift: ShiftExecutionInput,
        *,
        prompt_path: str,
        warm_sandbox: bool,
    ) -> ExecRequest:
        script = (
            "from pathlib import Path; "
            "p = Path('MEMORY.md'); "
            "p.write_text(p.read_text() + 'Shift completed cleanly.\\n', encoding='utf-8')"
        )
        return ExecRequest(
            argv=("python3", "-c", script),
            cwd=f"/repo/{shift.repo_mount.agent_dir}",
            env={"SOURDOUGH_SHIFT_TOKEN": shift.shift_token},
            timeout_seconds=30.0,
        )

    def build_cancel_request(self, shift: ShiftExecutionInput) -> ExecRequest | None:
        return None


async def test_phase1a_full_shift_lifecycle_and_crash_reconciliation(
    tmp_path: pathlib.Path,
) -> None:
    data_dir = tmp_path / "instance-a"
    cfg_mgr = ConfigManager(data_dir / "config.json", environ={})
    state = SqlStateStore.from_data_dir(data_dir)
    repo = LocalGitRepoStore(data_dir / "repo.git")
    repo.ensure_repo(
        initial_files={
            "CHARTER.md": b"# Charter\n",
            "agents/ceo/MEMORY.md": b"# CEO Memory\n",
        }
    )
    # Offline FakeSandboxRuntime uses file:// clone without HTTP hook env; remove hook here.
    (repo.bare_repo_path / "hooks" / "pre-receive").unlink()

    sandbox = FakeSandboxRuntime(tmp_path / "sandboxes")
    tokens = ShiftTokenRegistry()
    sessions = JsonlSessionStore(data_dir)

    def _git_push(
        rt: SandboxRuntime,
        handle: SandboxHandle,
        mount: RepoMountSpec,
        token: str,
        agent_id: str,
        shift_id: str,
    ) -> GitPushResult:
        res = commit_and_push_safety_net(
            rt, handle, mount, shift_token=token, agent_id=agent_id, shift_id=shift_id
        )
        return GitPushResult(
            status=res.status,
            commit_sha=res.commit_sha,
            conflict_branch=res.conflict_branch,
            detail=res.detail,
        )

    runner = AgentShiftRunner(
        sandbox=sandbox,
        adapter=_ScriptedAgentAdapter(),
        sessions=sessions,
        git_pull=lambda rt, h, m, tok, aid, sid: sync_repo_in_sandbox(
            rt, h, m, shift_token=tok, ctx=GitSyncContext(agent_id=aid, shift_id=sid)
        ),
        git_push=_git_push,
    )
    dispatcher = CompanyDispatcher(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        runner=runner,
        tokens=tokens,
        hooks=DispatcherHooks(reconcile_sandboxes=sandbox.reconcile_instance),
    )

    with state.begin_write() as uow:
        uow.agents.insert(
            AgentRecord(
                agent_id="ceo",
                name="CEO",
                agent_dir="agents/ceo",
                mission="Deliver charter",
                adapter="acp",
                provider="openai_codex",
                execution_profile_ref="default",
                fencing_token=1,
                status="active",
                created_at_ns=10,
            )
        )
        uow.scheduler.enqueue_inbox_idempotent(
            InboxItemRecord(
                item_id="in-1",
                agent_id="ceo",
                event_id="ev-1",
                topic="message.posted",
                event_payload_json='{"body":"kickoff"}',
                priority=0,
                state="queued",
                attempt_count=0,
                next_attempt_at_ns=0,
                created_at_ns=10,
                updated_at_ns=10,
            )
        )
        uow.commit()

    outcome = await dispatcher.dispatch_agent("ceo", repo_proxy_url=repo.bare_repo_path.as_uri())
    assert outcome.dispatched is True
    assert outcome.result is not None
    assert outcome.result.status == "succeeded"
    assert outcome.result.no_op is False
    # ShiftToken MUST be revoked synchronously in finally.
    assert tokens.active_count == 0
    # Agent's MEMORY.md persisted in Plane 3 RepoStore.
    assert b"Shift completed cleanly." in repo.read_file("agents/ceo/MEMORY.md")
    # Plane 1 JSONL session transcript recorded outside Plane 2.
    assert len(sessions.read_recent("ceo")) == 2

    # Simulate pre-crash expired shift + leaked ephemeral sandbox -> startup_reconcile() recovers.
    sandbox.acquire(
        SandboxSpec(
            "sourdough-main", "leak", "sourdough-agent:dev", SandboxPolicy(), "p", ephemeral=True
        )
    )
    with state.begin_write() as uow:
        uow.scheduler.enqueue_inbox_idempotent(
            InboxItemRecord("in-2", "ceo", "ev-2", "timer.due", "{}", 1, "queued", 0, 0, 10, 10)
        )
        tok, _ = uow.scheduler.claim_next_batch(
            "ceo", shift_id="sh-crashed", now_ns=100, lease_expires_at_ns=200, max_batch_size=4
        )
        uow.scheduler.insert_shift(ShiftRecord("sh-crashed", "ceo", tok, "{}", "running", 100))
        uow.commit()

    reclaimed, sbx_report = dispatcher.startup_reconcile()
    assert reclaimed == ["sh-crashed"]
    assert sbx_report is not None
    assert sbx_report.destroyed_sandboxes == 1
    state.close()


def test_composition_root_and_thin_operator_cli_parity(tmp_path: pathlib.Path) -> None:
    data_dir = tmp_path / "srv"
    sandbox = FakeSandboxRuntime(tmp_path / "sbx")
    rt = build_control_plane(data_dir, sandbox_override=sandbox)
    try:
        # Exercise thin :8080 operator CLI directly against admin ASGI app (no live port needed).
        with TestClient(rt.server.admin_app, base_url="http://admin.local") as client:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["--admin-url", "http://admin.local", "health"], client=client)
            assert rc == 0
            assert json.loads(buf.getvalue())["ok"] is True

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main(["--admin-url", "http://admin.local", "status"], client=client)
            assert rc2 == 0
            assert json.loads(buf2.getvalue())["instance_id"] == "sourdough-main"
            assert client.get("/v1/admin/config").status_code == 200
    finally:
        rt.state.close()


class _LiveMutableClock:
    def __init__(self, start_ns: int = 10_000_000_000) -> None:
        self.t = start_ns

    def now_ns(self) -> int:
        return self.t


class _BlockingRunner:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.interrupted: list[tuple[str, str]] = []

    async def run_shift(self, shift: ShiftExecutionInput) -> ShiftExecutionResult:
        self.started.set()
        await self.release.wait()
        return ShiftExecutionResult(shift_id=shift.shift_id, status="succeeded")

    async def interrupt_shift(self, agent_id: str, shift_id: str) -> bool:
        self.interrupted.append((agent_id, shift_id))
        return True


def _build_live_dispatcher_harness(
    tmp_path: pathlib.Path,
) -> tuple[
    SqlStateStore,
    ConfigManager,
    _LiveMutableClock,
    ShiftTokenRegistry,
    FakeEventTransport,
    _BlockingRunner,
    list[tuple[str, str]],
    CompanyDispatcher,
]:
    cfg_mgr = ConfigManager(tmp_path / "config.json", environ={})
    state = SqlStateStore.from_data_dir(tmp_path)
    clock = _LiveMutableClock()
    tokens = ShiftTokenRegistry()
    transport = FakeEventTransport()
    runner = _BlockingRunner()
    destroyed: list[tuple[str, str]] = []

    def _destroy_sandbox(instance_id: str, agent_id: str) -> int:
        destroyed.append((instance_id, agent_id))
        return 1

    dispatcher = CompanyDispatcher(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        runner=runner,
        tokens=tokens,
        hooks=DispatcherHooks(
            clock=clock, transport=transport, destroy_agent_sandbox=_destroy_sandbox
        ),
    )
    with state.begin_write() as uow:
        uow.agents.insert(
            AgentRecord(
                agent_id="ceo",
                name="CEO",
                agent_dir="agents/ceo",
                mission="Lead",
                adapter="acp",
                provider="openai_codex",
                execution_profile_ref="default",
                fencing_token=1,
                status="active",
                created_at_ns=10,
            )
        )
        uow.commit()
    return state, cfg_mgr, clock, tokens, transport, runner, destroyed, dispatcher


async def test_wave1_live_dispatcher_fencing_and_reclaim(tmp_path: pathlib.Path) -> None:
    """REQ-REF-01/02: Reclaim revokes/interrupts active shift and blocks stale settlement."""
    state, cfg_mgr, clock, tokens, transport, runner, _, dispatcher = (
        _build_live_dispatcher_harness(tmp_path / "live-fence")
    )
    try:
        with state.begin_write() as uow:
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    "in-live-1", "ceo", "ev-live-1", "message.posted", "{}", 1, "queued", 0, 0, 1, 1
                )
            )
            uow.commit()

        task = asyncio.create_task(dispatcher.dispatch_agent("ceo"))
        await runner.started.wait()
        assert tokens.active_count == 1

        cfg = cfg_mgr.get().config
        expected_exp = clock.t + int(
            (cfg.sandbox.policy.shift_timeout_seconds + LEASE_FINALIZE_GRACE_SECONDS)
            * 1_000_000_000
        )
        with state.begin_read() as ro:
            inbox_items = ro.scheduler.list_inbox_items(agent_id="ceo")
            assert inbox_items[0].lease_expires_at_ns == expected_exp
            running_shift_id = inbox_items[0].shift_id
            assert running_shift_id is not None

        clock.t = expected_exp + 1_000
        assert await dispatcher.reclaim_expired_shifts() == [running_shift_id]
        assert tokens.active_count == 0
        assert runner.interrupted == [("ceo", running_shift_id)]

        runner.release.set()
        await task
        with state.begin_read() as ro:
            sh = ro.scheduler.get_shift(running_shift_id)
            assert sh is not None and sh.status == "timed_out"
        finished_ids = [
            ev.payload.get("shift_id") for ev in transport.events if ev.topic == "shift.finished"
        ]
        assert running_shift_id not in finished_ids
    finally:
        state.close()


async def test_wave1_startup_reconcile_future_lease_and_shutdown_interrupt(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-REF-03: Startup reclaims future-lease shifts & sandboxes; shutdown interrupts."""
    state, cfg_mgr, clock, tokens, _, runner, destroyed, dispatcher = (
        _build_live_dispatcher_harness(tmp_path / "live-crash")
    )
    try:
        with state.begin_write() as uow:
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    "in-crash-future",
                    "ceo",
                    "ev-crash-future",
                    "timer.due",
                    "{}",
                    1,
                    "queued",
                    0,
                    0,
                    10,
                    10,
                )
            )
            tok_crash, _ = uow.scheduler.claim_next_batch(
                "ceo",
                shift_id="sh-crash-future",
                now_ns=clock.t,
                lease_expires_at_ns=clock.t + 3_600 * 1_000_000_000,
                max_batch_size=4,
            )
            uow.scheduler.insert_shift(
                ShiftRecord("sh-crash-future", "ceo", tok_crash, "{}", "running", clock.t)
            )
            # Also seed an orphaned running shift row (no inbox row) alongside the active one.
            uow.scheduler.insert_shift(
                ShiftRecord("sh-orphan", "ceo", tok_crash, "{}", "running", clock.t)
            )
            uow.commit()

        reclaimed_boot, _ = dispatcher.startup_reconcile()
        assert set(reclaimed_boot) == {"sh-crash-future", "sh-orphan"}
        assert destroyed == [(cfg_mgr.get().config.instance_id, "ceo")]

        task = asyncio.create_task(dispatcher.dispatch_agent("ceo"))
        await runner.started.wait()
        assert tokens.active_count == 1
        assert await dispatcher.interrupt_active_shifts() == 1
        assert tokens.active_count == 0
        assert len(runner.interrupted) == 1
        runner.release.set()
        await task
    finally:
        state.close()


async def test_wave1_proxy_409_shift_fenced_and_event_transport_close(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-REF-01/03: :8000 /v1/actions/call returns 409 shift_fenced; sync/async close works."""
    rt = build_control_plane(tmp_path / "srv-fence", sandbox_override=FakeSandboxRuntime(tmp_path))
    try:
        with rt.state.begin_write() as uow:
            uow.agents.insert(
                AgentRecord(
                    agent_id="ceo",
                    name="CEO",
                    agent_dir="agents/ceo",
                    mission="Lead",
                    adapter="acp",
                    provider="openai_codex",
                    execution_profile_ref="default",
                    fencing_token=5,
                    status="active",
                    created_at_ns=10,
                )
            )
            uow.commit()
        stale_tok = rt.tokens.mint(
            ShiftPrincipal(
                instance_id="sourdough-main",
                agent_id="ceo",
                shift_id="sh-stale",
                fencing_token=4,
                expires_at_ns=10**19,
            )
        )
        with TestClient(rt.server.sandbox_app, base_url="http://sandbox.local") as client:
            resp = client.post(
                "/v1/actions/call",
                headers={"Authorization": f"Bearer {stale_tok}"},
                json={"action": "agent.list", "args": {}},
            )
        assert resp.status_code == 409
        assert resp.json()["error"]["code"] == "shift_fenced"
    finally:
        await _close_event_transport(rt.events)
        rt.state.close()

    closed: list[str] = []

    class _SyncTransport:
        def close(self) -> None:
            closed.append("sync")

    class _AsyncTransport:
        async def close(self) -> None:
            closed.append("async")

    await _close_event_transport(_SyncTransport())
    await _close_event_transport(_AsyncTransport())
    assert closed == ["sync", "async"]
