"""Unit tests for L4 workspace, blob, and sandbox tools."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.blob_local import LocalBlobStore
from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.company.agents import create_agent
from sourdough.company.merge_gate import MergeGateService
from sourdough.company.tasks import create_task, prepare_task_creation_git_context
from sourdough.company.tools import (
    BlobReadTool,
    CompanyToolDependencies,
    SandboxExecTool,
    WorkspaceDiffTool,
    WorkspaceListTool,
    WorkspaceReadTool,
    WorkspaceSearchTool,
    WorkspaceSyncMainTool,
    WorkspaceWriteTool,
)
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import (
    BlobMount,
    ExecResult,
    ExportedFile,
    FileChange,
    SandboxHandle,
    SandboxSpec,
    ToolContext,
    WorkspaceDiff,
)
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import (
    AgentPolicy,
    CancellationToken,
    CompanyPolicy,
    sha256_hex,
)
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.runtime.sessions import (
    append_session_event,
    claim_next_runnable_session,
    get_session,
    list_all_session_events,
)
from sourdough.security.gateway import OutboundTrafficGuard

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from sourdough.foundation.types import JsonObject


class _FakeSandbox:
    def __init__(self) -> None:
        self.synced_files: dict[str, bytes] = {}
        self.sync_calls: list[tuple[dict[str, bytes], tuple[str, ...], str]] = []
        self.mounted_blobs: list[str] = []
        self.next_changes: tuple[FileChange, ...] = ()
        self.next_rejected: tuple[str, ...] = ()
        self.next_exports: tuple[ExportedFile, ...] = ()
        self.next_timed_out = False
        self.fail_next_sync = False
        self.sync_barrier: tuple[asyncio.Event, asyncio.Event] | None = None
        self.destroyed: list[str] = []
        self.seen_timeouts: list[int] = []
        self.exec_count = 0

    def profile_billing_factor(self, spec: SandboxSpec) -> Decimal:
        _ = spec
        return Decimal(1)

    async def create(
        self, sandbox_id: str, company_id: str, session_id: str, spec: SandboxSpec
    ) -> SandboxHandle:
        return SandboxHandle(
            sandbox_id=sandbox_id, company_id=company_id, session_id=session_id, spec=spec
        )

    async def sync_in(
        self,
        handle: SandboxHandle,
        files: Mapping[str, bytes],
        deleted_paths: Sequence[str],
        *,
        target_head_sha: str,
        readonly_blobs: Sequence[BlobMount] = (),
        file_modes: Mapping[str, int] | None = None,
    ) -> None:
        _ = (handle, file_modes)
        if self.sync_barrier is not None:
            entered, release = self.sync_barrier
            self.sync_barrier = None
            entered.set()
            await release.wait()
        if self.fail_next_sync:
            self.fail_next_sync = False
            raise OSError("sync failed mid-way")
        self.sync_calls.append((dict(files), tuple(deleted_paths), target_head_sha))
        self.synced_files = dict(files)
        self.mounted_blobs = [m.blob_id for m in readonly_blobs]

    async def exec(
        self,
        handle: SandboxHandle,
        argv: Sequence[str],
        *,
        cwd: str = "/workspace",
        env_non_secret: Mapping[str, str] = {},
        timeout_seconds: int = 120,
        max_output_bytes: int = 1024 * 1024,
        cancel_token: CancellationToken | None = None,
    ) -> ExecResult:
        _ = (handle, argv, cwd, env_non_secret, max_output_bytes, cancel_token)
        self.exec_count += 1
        self.seen_timeouts.append(timeout_seconds)
        timed_out = self.next_timed_out
        self.next_timed_out = False
        return ExecResult(
            exit_code=0,
            stdout="ran\n",
            stderr="",
            timed_out=timed_out,
            cancelled=False,
            billed_compute_seconds=Decimal("1.0"),
        )

    async def capture_diff(
        self,
        handle: SandboxHandle,
        baseline_files: Mapping[str, str],
        *,
        baseline_modes: Mapping[str, int] | None = None,
        ignore_patterns: Sequence[str] = (),
        max_file_bytes: int = 16 * 1024 * 1024,
        max_commit_diff_bytes: int = 32 * 1024 * 1024,
        max_diff_entries: int = 2048,
        max_scan_entries: int = 10_000,
    ) -> WorkspaceDiff:
        _ = (
            handle,
            baseline_files,
            baseline_modes,
            ignore_patterns,
            max_file_bytes,
            max_commit_diff_bytes,
            max_diff_entries,
            max_scan_entries,
        )
        return WorkspaceDiff(changes=self.next_changes, rejected_paths=self.next_rejected)

    async def export_blobs(
        self,
        handle: SandboxHandle,
        paths: Sequence[str],
        *,
        max_blob_bytes: int = 128 * 1024 * 1024,
    ) -> tuple[ExportedFile, ...]:
        _ = (handle, paths, max_blob_bytes)
        return self.next_exports

    async def destroy(self, sandbox_id: str) -> None:
        self.destroyed.append(sandbox_id)

    async def reap_orphans(
        self,
        *,
        batch_limit: int = 100,
        min_age_seconds: int = 60,
        is_active_fn: object = None,
        company_id: str | None = None,
    ) -> int:
        _ = (batch_limit, min_age_seconds, is_active_fn, company_id)
        return 0


async def _check_late_sync(
    tool: SandboxExecTool, sandbox: _FakeSandbox, clock: FixedClock, ctx: ToolContext, blob_id: str
) -> None:
    """A late success or failure may clean up only the old worker's handle."""
    deps = tool.deps
    for fail in (False, True):
        entered, release = asyncio.Event(), asyncio.Event()
        sandbox.sync_barrier = entered, release
        before = sandbox.exec_count
        old = asyncio.create_task(tool.execute(ctx, {"argv": ["old"], "input_blob_ids": [blob_id]}))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            clock.advance(timedelta(seconds=60))
            with deps.db.write_tx() as tx:
                retired = get_session(tx, ctx.session_id).sandbox_id
                assert retired is not None
                renewed = claim_next_runnable_session(
                    tx,
                    worker_id="replacement",
                    lease_ttl_seconds=60,
                    max_concurrent_sessions=1,
                    clock=clock,
                )
                assert renewed is not None
                assert renewed.session_id == ctx.session_id
            ctx = replace(ctx, lease_epoch=renewed.lease_epoch, cancel_token=CancellationToken())
            await tool.execute(ctx, {"argv": ["new"]})
            assert deps.active_sandboxes is not None
            current = deps.active_sandboxes[ctx.session_id].handle.sandbox_id
            assert current != retired
            sandbox.fail_next_sync = fail
        finally:
            release.set()
        if fail:
            with pytest.raises(OSError, match="sync failed"):
                await old
        else:
            with pytest.raises(ConflictError) as stale:
                await old
            assert stale.value.code == "session_lease_lost"
        assert sandbox.exec_count == before + 1
        assert retired in sandbox.destroyed
        assert current not in sandbox.destroyed
        assert deps.active_sandboxes[ctx.session_id].handle.sandbox_id == current
        with deps.db.read_conn() as ro:
            assert get_session(ro, ctx.session_id).sandbox_id == current


async def _check_combined_snapshot(
    tool: SandboxExecTool, sandbox: _FakeSandbox, owner_id: str, parent: ToolContext
) -> None:
    """Measure the current company state alongside local changes without publishing them."""
    deps = tool.deps
    git, cid = deps.git, deps.company_id
    base = prepare_task_creation_git_context(git, company_id=cid)
    with deps.db.write_tx() as tx:
        task, pending = create_task(
            tx,
            git_context=base,
            title="Check combined outcome",
            description="",
            owner_agent_id=parent.agent_id,
            actor_type="member",
            actor_id=owner_id,
            trace_id="trc_combine",
            config=deps.config,
            clock=deps.clock,
        )
        session = claim_next_runnable_session(
            tx,
            worker_id="combine",
            lease_ttl_seconds=60,
            max_concurrent_sessions=4,
            clock=deps.clock,
        )
        assert session is not None
        assert session.session_id == pending.session_id
    ctx = replace(
        parent, task_id=task.task_id, session_id=session.session_id, lease_epoch=session.lease_epoch
    )
    sync_tool = WorkspaceSyncMainTool(
        name="workspace_sync_main",
        description="Sync main",
        input_schema={},
        action_risk="internal_write",
        provenance_output="internal_workspace",
        allowed_scopes=frozenset({"standard"}),
        stateful=True,
        deps=deps,
    )
    command: JsonObject = {"argv": ["measure"]}

    def publish(path: str, content: bytes) -> str:
        return git.commit_tree(
            cid,
            "main",
            git.head_sha(cid, "main"),
            (FileChange(path=path, content=content),),
            author_name="Peer",
            author_email="peer@example.test",
            message="Publish peer work",
        )

    before = sandbox.exec_count
    with pytest.raises(AuthorizationError):
        await sync_tool.execute(replace(ctx, isolation_scope="read_only"), {})
    with pytest.raises(ConflictError):
        await sync_tool.execute(replace(ctx, lease_epoch=ctx.lease_epoch + 1), {})
    with deps.db.write_tx() as tx:
        tx.execute("UPDATE sessions SET fresh_context = 1 WHERE session_id = ?;", (ctx.session_id,))
    with pytest.raises(AuthorizationError):
        await sync_tool.execute(ctx, {})
    with deps.db.write_tx() as tx:
        tx.execute("UPDATE sessions SET fresh_context = 0 WHERE session_id = ?;", (ctx.session_id,))
    assert git.head_sha(cid, task.git_branch) is None
    assert sandbox.exec_count == before

    first = publish("workspace/peer", b"first")
    sync_first = await sync_tool.execute(ctx, {})
    assert sync_first.payload["included_main_sha"] == first
    assert sync_first.payload["head_commit_sha"] == first
    assert git.head_sha(cid, task.git_branch) is None
    observation = await tool.execute(ctx, command)
    assert observation.payload["input_commit_sha"] == first
    assert git.head_sha(cid, task.git_branch) is None
    sandbox.next_changes = (FileChange(path="workspace/local", content=b"ours"),)
    initial = await tool.execute(ctx, command)
    assert initial.payload["input_commit_sha"] == first
    assert initial.payload["head_commit_sha"] == git.head_sha(cid, task.git_branch) != first
    sandbox.next_changes = ()
    second = publish("workspace/peer", b"second")
    ordinary = await tool.execute(ctx, command)
    assert "included_main_sha" not in ordinary.payload
    assert git.head_sha(cid, task.git_branch) == initial.payload["head_commit_sha"]
    with deps.db.read_conn() as ro:
        warm_id = get_session(ro, ctx.session_id).sandbox_id
    sandbox.synced_files["workspace/local"] = b"uncaptured"
    synced_second = await sync_tool.execute(ctx, {})
    combined = git.head_sha(cid, task.git_branch)
    assert combined is not None
    assert synced_second.payload["head_commit_sha"] == combined
    assert git.head_sha(cid, "main") == synced_second.payload["included_main_sha"] == second
    assert warm_id in sandbox.destroyed
    result = await tool.execute(ctx, command)
    assert combined == result.payload["input_commit_sha"]
    assert result.payload["head_commit_sha"] is None
    assert sandbox.synced_files["workspace/peer"] == b"second"
    assert sandbox.synced_files["workspace/local"] == b"ours"
    assert git.read_file(cid, combined, "workspace/local") == b"ours"
    assert git.read_file(cid, combined, "workspace/peer") == b"second"
    assert git.diff(cid, second, combined).changed_paths == ("workspace/local",)
    assert (await sync_tool.execute(ctx, {})).payload["head_commit_sha"] == combined

    conflict = publish("workspace/local", b"theirs")
    before = sandbox.exec_count
    with pytest.raises(ConflictError) as blocked:
        await sync_tool.execute(ctx, {})
    assert blocked.value.code == "workspace_merge_conflict"
    assert blocked.value.details["conflicting_paths"] == ("workspace/local",)
    assert "workspace/local" in blocked.value.remediation
    assert conflict in blocked.value.remediation
    assert combined in blocked.value.remediation
    assert git.head_sha(cid, "main") == conflict
    assert git.head_sha(cid, task.git_branch) == combined
    assert sandbox.exec_count == before
    with deps.db.read_conn() as ro:
        assert get_session(ro, ctx.session_id).active_reservation_micros == 0


def test_workspace_blob_and_sandbox_tools_isolation_and_lease_fencing(tmp_path: Path) -> None:
    """Verify workspace read/write/diff/search, skill_loaded, blind isolation, & sandbox leases."""

    async def _run() -> None:
        cid = new_id("company")
        clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
        cfg = RuntimeConfig(sandbox_compute_second_micros=10)
        db = CompanyDatabase(tmp_path / "companies" / cid)
        git = DulwichGitProvider(tmp_path / "git")
        git.init_company_repo(cid)
        blobs = LocalBlobStore(tmp_path / "blobs")
        sbx = _FakeSandbox()
        scrubber = SecretScrubber()
        mg = MergeGateService(
            company_id=cid,
            db=db,
            git=git,
            sandbox=sbx,
            config=cfg,
            clock=clock,
            scrubber=scrubber,
            blob_store=blobs,
        )
        deps = CompanyToolDependencies(
            company_id=cid,
            db=db,
            git=git,
            blob_store=blobs,
            sandbox=sbx,
            merge_gate=mg,
            config=cfg,
            clock=clock,
            scrubber=scrubber,
            traffic_guard=OutboundTrafficGuard(),
        )
        try:
            with db.write_tx() as tx:
                _, owner, dev = insert_company_bootstrap(
                    tx,
                    company_id=cid,
                    slug="acme",
                    name="Acme",
                    policy=CompanyPolicy(),
                    node_public_key_ed25519="node-pub",
                    owner_recovery_key_sha256=sha256_hex("rec"),
                    owner_display_name="Founder",
                    owner_device_name="Mac",
                    owner_device_kind="browser",
                    owner_public_key_ed25519="owner-pub",
                    relay_url=None,
                    clock=clock,
                )
                agent, _ = create_agent(
                    tx,
                    slug="eng",
                    name="Eng",
                    role_summary="Builds",
                    model_preference="gpt-5",
                    policy=AgentPolicy(),
                    actor_id=owner.member_id,
                    device_id=dev.device_id,
                    trace_id="trc_boot",
                    clock=clock,
                )
                gctx = prepare_task_creation_git_context(git, company_id=cid)
                task, _ = create_task(
                    tx,
                    git_context=gctx,
                    title="Build feature",
                    description="Do it",
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=owner.member_id,
                    trace_id="trc_t1",
                )
                ses = claim_next_runnable_session(
                    tx,
                    worker_id="w1",
                    lease_ttl_seconds=60,
                    max_concurrent_sessions=4,
                    clock=clock,
                )
                assert ses is not None

            ctx = ToolContext(
                company_id=cid,
                task_id=task.task_id,
                session_id=ses.session_id,
                agent_id=agent.agent_id,
                agent_slug=agent.slug,
                lease_epoch=ses.lease_epoch,
                isolation_scope="standard",
                priority_lane=1,
                llm_output_event_seq=1,
                trace_id="trc_tool",
                tool_call_id="tc_1",
                cancel_token=CancellationToken(),
            )
            w_list = WorkspaceListTool(
                name="workspace_list",
                description="list",
                input_schema={},
                action_risk="read",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard", "read_only"}),
                stateful=False,
                deps=deps,
            )
            w_read = WorkspaceReadTool(
                name="workspace_read",
                description="read",
                input_schema={},
                action_risk="read",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard", "read_only"}),
                stateful=False,
                deps=deps,
            )
            w_write = WorkspaceWriteTool(
                name="workspace_write",
                description="write",
                input_schema={},
                action_risk="internal_write",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard"}),
                stateful=True,
                deps=deps,
            )
            w_diff = WorkspaceDiffTool(
                name="workspace_diff",
                description="diff",
                input_schema={},
                action_risk="read",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard", "read_only"}),
                stateful=False,
                deps=deps,
            )
            w_search = WorkspaceSearchTool(
                name="workspace_search",
                description="search",
                input_schema={},
                action_risk="read",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard", "read_only"}),
                stateful=False,
                deps=deps,
            )
            b_read = BlobReadTool(
                name="blob_read",
                description="blob",
                input_schema={},
                action_risk="read",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard", "read_only", "workspace_blind"}),
                stateful=False,
                deps=deps,
            )
            sbx_tool = SandboxExecTool(
                name="sandbox_exec",
                description="exec",
                input_schema={},
                action_risk="internal_write",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard", "read_only"}),
                stateful=True,
                deps=deps,
            )

            # 1. Lazy read resolves to task.base_commit_sha; COMPANY.md gets trusted_charter!
            listed = await w_list.execute(ctx, {})
            assert listed.payload["ref"] == task.base_commit_sha
            charter = await w_read.execute(ctx, {"path": "COMPANY.md"})
            assert charter.provenance == "trusted_charter"
            await w_read.execute(ctx, {"path": "skills/learning/SKILL.md"})
            with db.read_conn() as ro:
                evs = list_all_session_events(ro, session_id=ses.session_id)
                assert any(e.event_type == "skill_loaded" for e in evs)

            path = "skills/learning/SKILL.md"
            issued = git.commit_tree(
                cid,
                "main",
                task.base_commit_sha,
                (
                    FileChange(path=path, content=b"Updated guidance"),
                    FileChange(path="workspace/new.md", content=b"New file"),
                ),
                author_name="Ops",
                author_email="ops@acme.test",
                message="Revise guidance",
            )
            with pytest.raises(NotFoundError) as absent:
                await w_read.execute(ctx, {"path": "workspace/new.md"})
            assert issued in absent.value.remediation
            with pytest.raises(NotFoundError) as exact:
                await w_read.execute(ctx, {"path": "workspace/new.md", "ref": task.base_commit_sha})
            assert issued not in exact.value.remediation
            latest = await w_read.execute(ctx, {"path": path})
            assert latest.payload["company_change"] == {
                "ref": issued,
                "preview": "Updated guidance",
                "truncated": False,
            }
            pinned = await w_read.execute(ctx, {"path": path, "ref": task.base_commit_sha})
            assert "company_change" not in pinned.payload
            assert latest.payload["content"] == pinned.payload["content"] != "Updated guidance"

            # Invalid delete="false" string & mutually-exclusive write args fail closed!
            with pytest.raises(ValidationError):
                await w_write.execute(
                    ctx, {"path": "src/app.py", "delete": "false", "content": "a"}
                )
            with pytest.raises(ValidationError):
                await w_write.execute(ctx, {"path": "src/app.py", "delete": True, "content": "a"})

            # 2. Write -> Diff -> Search; stale lease write fails closed!
            wr = await w_write.execute(ctx, {"path": "src/app.py", "content": "x = 42\n"})
            assert wr.payload["head_commit_sha"] is not None
            df = await w_diff.execute(ctx, {})
            assert df.payload["changed_paths"] == ["src/app.py"]
            sr = await w_search.execute(ctx, {"query": "42", "mode": "exact"})
            assert len(sr.payload["results"]) == 1  # type: ignore[arg-type]

            stale_ctx = ToolContext(
                company_id=cid,
                task_id=task.task_id,
                session_id=ses.session_id,
                agent_id=agent.agent_id,
                agent_slug=agent.slug,
                lease_epoch=ses.lease_epoch + 5,
                isolation_scope="standard",
                priority_lane=1,
                llm_output_event_seq=1,
                trace_id="trc_stale",
                tool_call_id="tc_2",
                cancel_token=CancellationToken(),
            )
            with pytest.raises(ConflictError) as stale_err:
                await w_write.execute(stale_ctx, {"path": "src/app.py", "content": "bad"})
            assert stale_err.value.code == "session_lease_lost"

            # 3. Sandbox exec commits CBSE diff, exports sha256, & warm sync skips unchanged!
            sbx.next_changes = (FileChange(path="src/gen.py", content=b"y = 7\n"),)
            sbx.next_exports = (
                ExportedFile(path="/tmp/out.txt", data=b"report", size_bytes=6, sha256="orig"),
            )
            ex = await sbx_tool.execute(
                ctx, {"argv": ["echo", "hi"], "export_paths": ["/tmp/out.txt"]}
            )
            assert ex.payload["changed_files"] == ["src/gen.py"]
            exported = ex.payload["exported_blobs"]
            assert isinstance(exported, list)
            assert len(exported) == 1
            first_exp = exported[0]
            assert isinstance(first_exp, dict)
            blob_id = str(first_exp["blob_id"])
            assert first_exp["sha256"] == sha256_hex(b"report")

            # Warm second call with unchanged SHA skips redundant sync_in completely!
            sync_before = len(sbx.sync_calls)
            sbx.next_changes = ()
            sbx.next_exports = ()
            await sbx_tool.execute(ctx, {"argv": ["true"]})
            assert len(sbx.sync_calls) == sync_before

            # Rejected path causes atomic diff rejection and resets dirty sandbox!
            sbx.next_changes = (FileChange(path="src/good.py", content=b"ok\n"),)
            sbx.next_rejected = ("../escape.txt",)
            with pytest.raises(AuthorizationError) as rej_err:
                await sbx_tool.execute(ctx, {"argv": ["bad"]})
            assert rej_err.value.code == "sandbox_diff_rejected"
            sbx.next_changes = ()
            sbx.next_rejected = ()
            assert ctx.session_id not in (deps.active_sandboxes or {})
            assert len(sbx.destroyed) >= 1

            # Timed-out execution resets sandbox so partial files cannot leak to next command!
            sbx.next_timed_out = True
            t_out = await sbx_tool.execute(ctx, {"argv": ["sleep", "99"]})
            assert t_out.payload["timed_out"] is True
            assert ctx.session_id not in (deps.active_sandboxes or {})

            # workspace_blind cannot invoke sandbox_exec even with empty workspace!
            blind_ctx = ToolContext(
                company_id=cid,
                task_id=task.task_id,
                session_id=ses.session_id,
                agent_id=agent.agent_id,
                agent_slug=agent.slug,
                lease_epoch=ses.lease_epoch,
                isolation_scope="workspace_blind",
                priority_lane=1,
                llm_output_event_seq=1,
                trace_id="trc_blind",
                tool_call_id="tc_3",
                cancel_token=CancellationToken(),
            )
            with pytest.raises(AuthorizationError):
                await b_read.execute(blind_ctx, {"blob_id": blob_id})
            with pytest.raises(AuthorizationError) as blind_sbx:
                await sbx_tool.execute(blind_ctx, {"argv": ["ls"]})
            assert blind_sbx.value.code == "sandbox_exec_scope_denied"

            # UTF-8 safe streaming pagination on multibyte blob "a界b"!
            utf8_meta = blobs.put(
                cid,
                "a界b".encode(),
                tier="ephemeral",
                content_type="text/plain",
                provenance="untrusted_external",
                created_at=format_utc(clock.now_utc()),
                max_blob_bytes=cfg.max_blob_bytes,
                max_company_blob_bytes=cfg.max_company_blob_bytes,
            )
            with db.write_tx() as tx:
                append_session_event(
                    tx,
                    session_id=ses.session_id,
                    event_type="tool_result",
                    provenance="untrusted_external",
                    payload={"tool_call_id": "tc_prev"},
                    blob_ref=utf8_meta.blob_id,
                    clock=clock,
                )
            p1 = await b_read.execute(blind_ctx, {"blob_id": utf8_meta.blob_id, "max_bytes": 3})
            assert p1.payload["content"] == "a"
            assert p1.payload["next_offset"] == 1
            p2 = await b_read.execute(
                blind_ctx, {"blob_id": utf8_meta.blob_id, "offset": 1, "max_bytes": 3}
            )
            assert p2.payload["content"] == "界"
            assert p2.payload["next_offset"] == 4
            p3 = await b_read.execute(
                blind_ctx, {"blob_id": utf8_meta.blob_id, "offset": 4, "max_bytes": 3}
            )
            assert p3.payload["content"] == "b"
            assert p3.payload["has_more"] is False
            with pytest.raises(ValidationError) as tiny_page:
                await b_read.execute(
                    blind_ctx, {"blob_id": utf8_meta.blob_id, "offset": 1, "max_bytes": 2}
                )
            assert tiny_page.value.code == "max_bytes_too_small"

            await _check_late_sync(sbx_tool, sbx, clock, ctx, blob_id)

            # Missing peer-review target branch fails explicitly & review tasks reject writes!
            rev_gctx = prepare_task_creation_git_context(
                git, company_id=cid, review_branch=task.git_branch
            )
            with db.write_tx() as tx:
                rev_task, _ = create_task(
                    tx,
                    git_context=rev_gctx,
                    title="Review task",
                    description="Check only",
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=owner.member_id,
                    trace_id="trc_rev",
                    review_branch=task.git_branch,
                )
                rev_ses = claim_next_runnable_session(
                    tx, worker_id="w1", lease_ttl_seconds=60, max_concurrent_sessions=4, clock=clock
                )
                assert rev_ses is not None
            git.delete_branch(cid, task.git_branch)
            rev_ctx = ToolContext(
                company_id=cid,
                task_id=rev_task.task_id,
                session_id=rev_ses.session_id,
                agent_id=agent.agent_id,
                agent_slug=agent.slug,
                lease_epoch=rev_ses.lease_epoch,
                isolation_scope="standard",
                priority_lane=1,
                llm_output_event_seq=1,
                trace_id="trc_rev_run",
                tool_call_id="tc_rev",
                cancel_token=CancellationToken(),
            )
            with pytest.raises(AuthorizationError) as rev_wr:
                await w_write.execute(rev_ctx, {"path": "src/x.py", "content": "nope"})
            assert rev_wr.value.code == "review_task_read_only"
            with pytest.raises(NotFoundError) as rev_sbx:
                await sbx_tool.execute(rev_ctx, {"argv": ["ls"]})
            assert rev_sbx.value.code == "review_branch_not_found"
            sync_tool = WorkspaceSyncMainTool(
                name="workspace_sync_main",
                description="Sync main",
                input_schema={},
                action_risk="internal_write",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard"}),
                stateful=True,
                deps=deps,
            )
            with pytest.raises(AuthorizationError):
                await sync_tool.execute(rev_ctx, {})
            await _check_combined_snapshot(sbx_tool, sbx, owner.member_id, rev_ctx)
        finally:
            db.close()

    asyncio.run(_run())


def test_sandbox_budget_fitting_recovery_commit_and_contention_parking(tmp_path: Path) -> None:
    """Verify timeout fitting, prior-reservation recovery commit on denial, & contention park."""

    async def _run() -> None:
        cid = new_id("company")
        clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
        cfg = RuntimeConfig(sandbox_compute_second_micros=10)
        db = CompanyDatabase(tmp_path / "companies" / cid)
        git = DulwichGitProvider(tmp_path / "git")
        git.init_company_repo(cid)
        blobs = LocalBlobStore(tmp_path / "blobs")
        sbx = _FakeSandbox()
        scrubber = SecretScrubber()
        mg = MergeGateService(company_id=cid, db=db, git=git, sandbox=sbx, config=cfg, clock=clock)
        deps = CompanyToolDependencies(
            company_id=cid,
            db=db,
            git=git,
            blob_store=blobs,
            sandbox=sbx,
            merge_gate=mg,
            config=cfg,
            clock=clock,
            scrubber=scrubber,
            traffic_guard=OutboundTrafficGuard(),
        )
        try:
            with db.write_tx() as tx:
                _, owner, dev = insert_company_bootstrap(
                    tx,
                    company_id=cid,
                    slug="acme",
                    name="Acme",
                    policy=CompanyPolicy(daily_budget_micros=500),
                    node_public_key_ed25519="node-pub",
                    owner_recovery_key_sha256=sha256_hex("rec"),
                    owner_display_name="Founder",
                    owner_device_name="Mac",
                    owner_device_kind="browser",
                    owner_public_key_ed25519="owner-pub",
                    relay_url=None,
                    clock=clock,
                )
                agent, _ = create_agent(
                    tx,
                    slug="eng",
                    name="Eng",
                    role_summary="Builds",
                    model_preference="gpt-5",
                    policy=AgentPolicy(),
                    actor_id=owner.member_id,
                    device_id=dev.device_id,
                    trace_id="trc_b",
                    clock=clock,
                )
                gctx = prepare_task_creation_git_context(git, company_id=cid)
                t1, _ = create_task(
                    tx,
                    git_context=gctx,
                    title="Fit budget",
                    description="d",
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=owner.member_id,
                    trace_id="trc_1",
                )
                ses = claim_next_runnable_session(
                    tx, worker_id="w1", lease_ttl_seconds=60, max_concurrent_sessions=4, clock=clock
                )
                assert ses is not None
            ctx = ToolContext(
                company_id=cid,
                task_id=t1.task_id,
                session_id=ses.session_id,
                agent_id=agent.agent_id,
                agent_slug=agent.slug,
                lease_epoch=ses.lease_epoch,
                isolation_scope="standard",
                priority_lane=1,
                llm_output_event_seq=1,
                trace_id="trc_fit",
                tool_call_id="tc_fit",
                cancel_token=CancellationToken(),
            )
            sbx_tool = SandboxExecTool(
                name="sandbox_exec",
                description="exec",
                input_schema={},
                action_risk="internal_write",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard", "read_only"}),
                stateful=True,
                deps=deps,
            )
            # 120s default request fits cleanly into 500 micros -> 50s effective timeout!
            await sbx_tool.execute(ctx, {"argv": ["echo", "fit"]})
            assert sbx.seen_timeouts[-1] == 50

            # Lingering 495-micro reservation recovered & COMMITTED even when next call is denied!
            with db.write_tx() as tx:
                tx.execute(
                    "UPDATE sessions SET active_reservation_micros = 495, "
                    "active_reservation_call_id = 'stale_call_1', "
                    "active_reservation_window_date = '2026-06-01' WHERE session_id = ?;",
                    (ses.session_id,),
                )
            with pytest.raises(ConflictError) as exh:
                await sbx_tool.execute(ctx, {"argv": ["echo", "over"], "ref": "main"})
            assert exh.value.code == "company_daily_exhausted"
            assert git.head_sha(cid, t1.git_branch) is None
            with db.read_conn() as ro:
                row = ro.fetchone(
                    "SELECT active_reservation_micros, status, not_before_at "
                    "FROM sessions WHERE session_id = ?;",
                    (ses.session_id,),
                )
                assert row is not None
                assert int(row["active_reservation_micros"] or 0) == 0
                assert str(row["status"]) == "queued"
                assert row["not_before_at"] is not None
        finally:
            db.close()

    asyncio.run(_run())
