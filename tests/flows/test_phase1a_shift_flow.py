"""Connected Phase 1A End-to-End offline flow ($0 CI): Inbox -> Shift -> Git push -> Settle."""

from __future__ import annotations

import io
import json
import pathlib
from collections.abc import Mapping
from contextlib import redirect_stdout

from starlette.testclient import TestClient
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.agent import AgentShiftRunner, GitPushResult, JsonlSessionStore
from sourdough.cli import main as cli_main
from sourdough.company.dispatcher import CompanyDispatcher, DispatcherHooks
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.contracts.execution import ShiftExecutionInput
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
from sourdough.server import build_control_plane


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
                display_name="CEO",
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
