"""End-to-end unit tests for unified `SessionRunner` and ordered tool dispatch."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.blob_local import LocalBlobStore
from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.company.lifecycle_sink import SqlCompanyLifecycleSink
from sourdough.company.merge_gate import MergeGateService
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import ConflictError, ValidationError
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import (
    BlobMount,
    ExecResult,
    ExportedFile,
    LlmRequest,
    LlmResponse,
    LlmToolCall,
    SandboxHandle,
    SandboxSpec,
    StreamDeltaCallback,
    ToolContext,
    ToolOutcome,
    ToolRegistry,
    WorkspaceDiff,
)
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import (
    ActionRisk,
    AgentPolicy,
    CancellationToken,
    CompanyPolicy,
    IsolationScope,
    JsonObject,
    Provenance,
    sha256_hex,
)
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.runtime.runner import SessionLimits, SessionRunner
from sourdough.runtime.runner_tools import teardown_session_sandbox
from sourdough.runtime.sessions import (
    claim_next_runnable_session,
    create_session,
    get_session,
    list_all_session_events,
)
from sourdough.security.proposals import create_proposal

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from pathlib import Path


class _StubSandbox:
    def __init__(self) -> None:
        self.destroyed: list[str] = []

    def profile_billing_factor(self, spec: SandboxSpec) -> Decimal:
        _ = spec
        return Decimal("1.00")

    async def create(
        self,
        sandbox_id: str,
        company_id: str,
        session_id: str,
        spec: SandboxSpec,
    ) -> SandboxHandle:
        return SandboxHandle(sandbox_id, company_id, session_id, spec)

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
        _ = (handle, files, deleted_paths, target_head_sha, readonly_blobs, file_modes)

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
        _ = (handle, argv, cwd, env_non_secret, timeout_seconds, max_output_bytes, cancel_token)
        return ExecResult(
            exit_code=0,
            stdout="",
            stderr="",
            timed_out=False,
            cancelled=False,
            billed_compute_seconds=Decimal("0.01"),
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
        return WorkspaceDiff(changes=(), rejected_paths=())

    async def export_blobs(
        self,
        handle: SandboxHandle,
        paths: Sequence[str],
        *,
        max_blob_bytes: int = 128 * 1024 * 1024,
    ) -> tuple[ExportedFile, ...]:
        _ = (handle, paths, max_blob_bytes)
        return ()

    async def destroy(self, sandbox_id: str) -> None:
        self.destroyed.append(sandbox_id)

    async def reap_orphans(
        self,
        *,
        batch_limit: int = 100,
        min_age_seconds: int = 60,
        is_active_fn: Callable[[str], bool],
        company_id: str | None = None,
    ) -> int:
        _ = (batch_limit, min_age_seconds, is_active_fn, company_id)
        return 0


class _QueueLlm:
    def __init__(self, responses: list[LlmResponse]) -> None:
        self._responses = list(responses)

    def estimate_max_cost_micros(self, request: LlmRequest) -> int:
        _ = request
        return 100

    async def complete(
        self,
        request: LlmRequest,
        *,
        cancel_token: CancellationToken | None = None,
        on_delta: StreamDeltaCallback | None = None,
    ) -> LlmResponse:
        _ = (request, cancel_token, on_delta)
        return self._responses.pop(0)


class _FuncTool:
    def __init__(
        self,
        name: str,
        action_risk: ActionRisk,
        fn: Callable[[ToolContext, JsonObject], Awaitable[ToolOutcome]],
        *,
        stateful: bool = False,
    ) -> None:
        self.name = name
        self.description = name
        self.input_schema: JsonObject = {"type": "object"}
        self.action_risk: ActionRisk = action_risk
        self.allowed_isolation_scopes: frozenset[IsolationScope] = frozenset(
            {"standard", "read_only", "workspace_blind"}
        )
        self.provenance_output: Provenance = "internal_workspace"
        self.is_stateful_or_yielding = stateful
        self._fn = fn

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        return await self._fn(ctx, arguments)


def test_session_runner_parallel_reads_blob_spill_and_mid_turn_yield(tmp_path: Path) -> None:
    """Verify contiguous read batching, oversized blob spill, trailing deferral, & teardown."""
    cid = new_id("company")
    agt_id = new_id("agent")
    tsk_id = new_id("task")
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    db = CompanyDatabase(tmp_path / "companies" / cid)
    git = DulwichGitProvider(tmp_path / "git")
    blobs = LocalBlobStore(tmp_path / "blobs")
    sbx = _StubSandbox()
    main0 = git.init_company_repo(cid)
    assert main0 is not None

    order: list[str] = []
    in_flight_reads = 0
    max_concurrent_reads = 0

    async def _slow_read(ctx: ToolContext, args: JsonObject) -> ToolOutcome:
        nonlocal in_flight_reads, max_concurrent_reads
        _ = ctx
        in_flight_reads += 1
        max_concurrent_reads = max(max_concurrent_reads, in_flight_reads)
        await asyncio.sleep(0.03)
        in_flight_reads -= 1
        tag = str(args.get("id", ""))
        order.append(f"read:{tag}")
        if tag == "big":
            return ToolOutcome(
                payload={"data": "A" * 4000, "secret": "synthetic-test-token-value-99"},
                provenance="internal_workspace",
            )
        return ToolOutcome(payload={"ok": tag}, provenance="internal_workspace")

    async def _finished_children(_ctx: ToolContext, _args: JsonObject) -> ToolOutcome:
        return ToolOutcome(
            payload={
                "status": "already_satisfied",
                "targets": [
                    {
                        "kind": "session",
                        "id": f"child_{n}",
                        "target_status": "completed",
                        "ready": True,
                        "output": "data" * 1500,
                    }
                    for n in range(5)
                ],
            },
            provenance="untrusted_external",
        )

    prop_id_box: list[str] = []

    async def _yielding_write(ctx: ToolContext, args: JsonObject) -> ToolOutcome:
        _ = args
        order.append("write:proposal")
        with db.write_tx() as tx:
            prop = create_proposal(
                tx,
                task_id=ctx.task_id,
                session_id=ctx.session_id,
                stop_kind="irreversible_external",
                action_kind="external_action",
                required_role="operator",
                summary="Authorize payment",
                proposed_action={"tool_call_id": ctx.tool_call_id},
                clock=clock,
            )
            tx.execute(
                "UPDATE sessions SET status = 'waiting_proposal', lease_holder = NULL, "
                "lease_expires_at = NULL, updated_at = ? WHERE session_id = ? AND lease_epoch = ?;",
                (now_iso, ctx.session_id, ctx.lease_epoch),
            )
            tx.execute(
                "UPDATE tasks SET status = 'waiting_human', updated_at = ? WHERE task_id = ?;",
                (now_iso, ctx.task_id),
            )
        prop_id_box.append(prop.proposal_id)
        return ToolOutcome(
            payload={"held": True},
            provenance="internal_workspace",
            yield_kind="proposal",
            yield_proposal_id=prop.proposal_id,
        )

    reg = ToolRegistry(
        tools={
            "fast_read": _FuncTool("fast_read", "read", _slow_read),
            "session_wait": _FuncTool("session_wait", "read", _finished_children, stateful=True),
            "pay_vendor": _FuncTool("pay_vendor", "external_write", _yielding_write),
        }
    )

    llm = _QueueLlm(
        [
            LlmResponse(
                text="reading then paying",
                tool_calls=(
                    LlmToolCall(tool_call_id="tc_1", name="fast_read", arguments={"id": "a"}),
                    LlmToolCall(tool_call_id="tc_2", name="fast_read", arguments={"id": "big"}),
                    LlmToolCall(tool_call_id="tc_wait", name="session_wait", arguments={}),
                    LlmToolCall(tool_call_id="tc_3", name="pay_vendor", arguments={}),
                    LlmToolCall(tool_call_id="tc_4", name="fast_read", arguments={"id": "tail"}),
                ),
                input_tokens=50,
                output_tokens=20,
                cost_micros=50,
            )
        ]
    )

    try:
        with db.write_tx() as tx:
            insert_company_bootstrap(
                tx,
                company_id=cid,
                slug="acme",
                name="Acme",
                policy=CompanyPolicy(),
                node_public_key_ed25519="node-pub",
                owner_recovery_key_sha256=sha256_hex("rec-pub"),
                owner_display_name="Founder",
                owner_device_name="Laptop",
                owner_device_kind="browser",
                owner_public_key_ed25519="owner-pub",
                relay_url=None,
                clock=clock,
            )
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, model_preference, "
                "policy_json, status, version, created_at, updated_at) "
                "VALUES (?, 'ops', 'Ops', '', 'gpt-5', ?, 'active', 1, ?, ?);",
                (agt_id, AgentPolicy().model_dump_json(), now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, owner_agent_id, git_branch, "
                "base_commit_sha, status, priority_lane, version, created_at, updated_at) "
                "VALUES (?, 'T1', 'desc', ?, 'task/t1', ?, 'running', 2, 1, ?, ?);",
                (tsk_id, agt_id, main0, now_iso, now_iso),
            )
            create_session(
                tx,
                task_id=tsk_id,
                agent_id=agt_id,
                isolation_scope="standard",
                priority_lane=2,
                clock=clock,
            )
            claimed = claim_next_runnable_session(
                tx,
                worker_id="worker-1",
                lease_ttl_seconds=60,
                max_concurrent_sessions=4,
                clock=clock,
            )
            assert claimed is not None
            tx.execute(
                "UPDATE sessions SET sandbox_id = 'sbx_run1', sandbox_created_at = ? "
                "WHERE session_id = ?;",
                (now_iso, claimed.session_id),
            )

        gate = MergeGateService(
            company_id=cid, db=db, git=git, sandbox=sbx, config=RuntimeConfig(), clock=clock
        )
        runner = SessionRunner(
            recover_task_completion=gate.recover_task_completion,
            company_id=cid,
            db=db,
            git=git,
            blob_store=blobs,
            llm=llm,
            sandbox=sbx,
            tools=reg,
            config=RuntimeConfig(),
            clock=clock,
            company_sink=SqlCompanyLifecycleSink(),
            scrubber=SecretScrubber(("synthetic-test-token-value-99",)),
        )
        yielded = asyncio.run(
            runner.run_until_yield(
                session_id=claimed.session_id,
                lease_epoch=1,
                limits=SessionLimits(max_inline_tool_result_bytes=1024),
            )
        )
        assert yielded.kind == "waiting_proposal"
        assert yielded.proposal_id == prop_id_box[0]
        assert max_concurrent_reads == 2
        assert "read:tail" not in order
        assert sbx.destroyed == ["sbx_run1"]

        with db.read_conn() as ro:
            # Verify authoritative durable DB state & pending tc_3 stays UNPAIRED!
            ses_after = get_session(ro, claimed.session_id)
            assert ses_after.status == "waiting_proposal"
            assert ses_after.sandbox_id is None
            p_row = ro.fetchone(
                "SELECT status FROM proposals WHERE proposal_id = ?;", (prop_id_box[0],)
            )
            assert p_row is not None
            assert p_row["status"] == "pending"
            evs = list_all_session_events(ro, session_id=claimed.session_id)
            # Spilling the group must keep the identities available for a later handoff.
            assert len(evs) == 5
            assert evs[3].blob_ref is not None
            assert evs[3].provenance == "untrusted_external"
            assert len(evs[3].payload_json.encode()) <= 1024
            group = json.loads(evs[3].payload_json)
            assert [t["id"] for t in group["targets"]] == [f"child_{i}" for i in range(5)]
            raw, _ = blobs.get(cid, evs[3].blob_ref)
            assert json.loads(raw)["result"]["targets"][4]["output"] == "data" * 1500
            assert evs[2].blob_ref is not None
            assert "synthetic-test-token-value-99" not in evs[2].payload_json
            blob_bytes, _meta = blobs.get(cid, evs[2].blob_ref)
            assert b"synthetic-test-token-value-99" not in blob_bytes
            assert "tc_3" not in evs[4].payload_json
            assert "deferred_due_to_proposal_yield" in evs[4].payload_json

        # Verify stale-epoch teardown NEVER destroys a reclaiming worker's sandbox!
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE sessions SET status = 'running', lease_epoch = 2, "
                "sandbox_id = 'sbx_worker2', sandbox_created_at = ? WHERE session_id = ?;",
                (now_iso, claimed.session_id),
            )
        asyncio.run(
            teardown_session_sandbox(
                db, sandbox=sbx, session_id=claimed.session_id, expected_lease_epoch=1
            )
        )
        assert "sbx_worker2" not in sbx.destroyed
        with db.read_conn() as ro:
            assert get_session(ro, claimed.session_id).sandbox_id == "sbx_worker2"

        # Pre-cancelled token exits immediately before convergence, and invalid parallelism fails!
        pre_cancel = CancellationToken()
        pre_cancel.cancel("stopped")
        y_cancel = asyncio.run(
            runner.run_until_yield(
                session_id=claimed.session_id,
                lease_epoch=2,
                cancel_token=pre_cancel,
            )
        )
        assert y_cancel.kind == "paused"
        assert y_cancel.reason == "cancelled"
        assert "sbx_worker2" in sbx.destroyed

        with pytest.raises(ValidationError) as bad_lim:
            asyncio.run(
                runner.run_until_yield(
                    session_id=claimed.session_id,
                    lease_epoch=2,
                    limits=SessionLimits(max_parallel_tool_calls=0),
                )
            )
        assert bad_lim.value.code == "invalid_max_parallel_tool_calls"

        # A buggy tool returning yield_kind="proposal" without committing DB state fails closed!
        async def _fake_yield(ctx: ToolContext, args: JsonObject) -> ToolOutcome:
            _ = (ctx, args)
            return ToolOutcome(
                payload={},
                provenance="internal_workspace",
                yield_kind="proposal",
                yield_proposal_id="prp_nonexistent",
            )

        bad_runner = SessionRunner(
            recover_task_completion=gate.recover_task_completion,
            company_id=cid,
            db=db,
            git=git,
            blob_store=blobs,
            llm=_QueueLlm(
                [
                    LlmResponse(
                        text="bad yield",
                        tool_calls=(
                            LlmToolCall(tool_call_id="tc_bad", name="bad_prop", arguments={}),
                        ),
                        input_tokens=10,
                        output_tokens=5,
                        cost_micros=10,
                    )
                ]
            ),
            sandbox=sbx,
            tools=ToolRegistry(
                tools={"bad_prop": _FuncTool("bad_prop", "external_write", _fake_yield)}
            ),
            config=RuntimeConfig(),
            clock=clock,
            company_sink=SqlCompanyLifecycleSink(),
        )
        tsk2_id = new_id("task")
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, owner_agent_id, git_branch, "
                "base_commit_sha, status, priority_lane, version, created_at, updated_at) "
                "VALUES (?, 'T2', 'desc', ?, 'task/t2', ?, 'running', 2, 1, ?, ?);",
                (tsk2_id, agt_id, main0, now_iso, now_iso),
            )
            s2 = create_session(
                tx,
                task_id=tsk2_id,
                agent_id=agt_id,
                isolation_scope="standard",
                priority_lane=2,
                clock=clock,
            )
            c2 = claim_next_runnable_session(
                tx, worker_id="w2", lease_ttl_seconds=60, max_concurrent_sessions=4, clock=clock
            )
            assert c2 is not None
            assert c2.session_id == s2.session_id
        with pytest.raises(ConflictError) as bad_y:
            asyncio.run(bad_runner.run_until_yield(session_id=s2.session_id, lease_epoch=1))
        assert bad_y.value.code == "invalid_proposal_yield"
    finally:
        db.close()
