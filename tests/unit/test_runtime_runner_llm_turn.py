"""Unit tests for `runner_llm_turn` pre-turn fencing, partial spend settlement, & prose guard."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.company.lifecycle_sink import SqlCompanyLifecycleSink
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import PayloadTooLargeError
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import (
    LlmRequest,
    LlmResponse,
    LlmToolCall,
    StreamDeltaCallback,
    ToolRegistry,
)
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import AgentPolicy, CancellationToken, CompanyPolicy, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.runtime.runner_helpers import (
    CommittedLlmTurn,
    PreparedTurn,
    SessionLimits,
    SessionYield,
)
from sourdough.runtime.runner_llm_turn import (
    commit_llm_turn,
    invoke_llm_for_turn,
    prepare_turn_and_reserve,
)
from sourdough.runtime.sessions import (
    append_session_event,
    claim_next_runnable_session,
    create_session,
    get_session,
    list_all_session_events,
)
from sourdough.security.budget import get_budget_window

if TYPE_CHECKING:
    from pathlib import Path


class _RecordingSandbox:
    def __init__(self) -> None:
        self.destroyed: list[str] = []

    async def destroy(self, sandbox_id: str) -> None:
        self.destroyed.append(sandbox_id)


class _FailingPartialLlm:
    def estimate_max_cost_micros(self, request: LlmRequest) -> int:
        _ = request
        return 1_000

    async def complete(
        self,
        request: LlmRequest,
        *,
        cancel_token: CancellationToken | None = None,
        on_delta: StreamDeltaCallback | None = None,
    ) -> LlmResponse:
        _ = (request, cancel_token, on_delta)
        raise PayloadTooLargeError(
            "llm_stream_too_large",
            "Stream exceeded cap.",
            details={
                "partial_cost_micros": 375,
                "partial_input_tokens": 120,
                "partial_output_tokens": 45,
            },
        )


def _seed(
    tmp_path: Path,
    *,
    daily_budget_micros: int = 50_000_000,
    mode: str = "owner",
) -> tuple[CompanyDatabase, DulwichGitProvider, FixedClock, str, str, str, str]:
    cid = new_id("company")
    agt_id = new_id("agent")
    tsk_id = new_id("task")
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    db = CompanyDatabase(tmp_path / "companies" / cid)
    git = DulwichGitProvider(tmp_path / "git")
    main0 = git.init_company_repo(cid)
    assert main0 is not None
    with db.write_tx() as tx:
        insert_company_bootstrap(
            tx,
            company_id=cid,
            slug="acme",
            name="Acme",
            policy=CompanyPolicy(
                daily_budget_micros=daily_budget_micros,
                monthly_budget_micros=max(daily_budget_micros, 100_000_000),
            ),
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
            "VALUES (?, 'worker', 'Worker', '', 'gpt-5', ?, 'active', 1, ?, ?);",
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
            isolation_scope="read_only" if mode == "read_only" else "standard",
            fresh_context=mode == "fresh",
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
        return db, git, clock, cid, agt_id, tsk_id, claimed.session_id


@pytest.mark.parametrize("mode", ["owner", "fresh", "review", "read_only"])
def test_shared_work_hints_respect_session_isolation(tmp_path: Path, mode: str) -> None:
    """Only the owner gets discovery hints, never the underlying text in the prompt."""
    db, git, clock, cid, agent, task, session = _seed(tmp_path, mode=mode)
    now = format_utc(clock.now_utc())
    try:
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO findings (finding_id, kind, title, summary, evidence_refs_json, "
                "status, created_at, updated_at) VALUES (?, 'risk', 'untrusted-finding', "
                "'untrusted-detail', '[\"ref\"]', 'open', ?, ?);",
                (new_id("finding"), now, now),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, title, owner_agent_id, git_branch, status, "
                "created_at, updated_at) VALUES (?, 'untrusted-task', ?, 'task/peer', "
                "'open', ?, ?);",
                (new_id("task"), agent, now, now),
            )
            tx.execute(
                "UPDATE tasks SET base_commit_sha=?, review_branch=? WHERE task_id=?;",
                ("1" * 40, "task/peer" if mode == "review" else None, task),
            )
        turn = asyncio.run(
            prepare_turn_and_reserve(
                db,
                company_id=cid,
                git=git,
                llm=_FailingPartialLlm(),
                tools=ToolRegistry(),
                session_id=session,
                lease_epoch=1,
                limits=SessionLimits(),
                trace_id="trc_context",
                config=RuntimeConfig(),
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
            )
        )
        assert isinstance(turn, PreparedTurn)
        messages = turn.request.messages
        for hint in (
            now,
            "Other unfinished tasks",
            "finding_query",
            "ref='main'",
            "workspace_sync_main",
        ):
            assert (hint in messages[-1].content) == (mode == "owner")
        assert all("untrusted-" not in item.content for item in messages)
    finally:
        db.close()


def test_pre_turn_fence_rejects_task_owner_mismatch_and_destroys_sandbox(tmp_path: Path) -> None:
    """Top-level session fails closed and tears down sandbox if `tasks.owner_agent_id` changes."""
    db, git, clock, cid, _agt, tsk, sid = _seed(tmp_path)
    sbx = _RecordingSandbox()
    now_iso = format_utc(clock.now_utc())
    other_agt = new_id("agent")
    try:
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, model_preference, "
                "policy_json, status, version, created_at, updated_at) "
                "VALUES (?, 'other', 'Other', '', 'gpt-5', '{}', 'active', 1, ?, ?);",
                (other_agt, now_iso, now_iso),
            )
            tx.execute("UPDATE tasks SET owner_agent_id = ? WHERE task_id = ?;", (other_agt, tsk))
            tx.execute(
                "UPDATE sessions SET sandbox_id = 'sbx_owner', sandbox_created_at = ? "
                "WHERE session_id = ?;",
                (now_iso, sid),
            )

        out = asyncio.run(
            prepare_turn_and_reserve(
                db,
                company_id=cid,
                git=git,
                llm=_FailingPartialLlm(),
                tools=ToolRegistry(),
                session_id=sid,
                lease_epoch=1,
                limits=SessionLimits(),
                trace_id="trc_owner",
                config=RuntimeConfig(),
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                sandbox=sbx,
            )
        )
        assert not isinstance(out, PreparedTurn)
        assert out.kind == "paused"
        assert out.reason == "task_owner_changed"
        assert sbx.destroyed == ["sbx_owner"]
    finally:
        db.close()


def test_partial_spend_error_settlement_and_post_append_budget_deferral(tmp_path: Path) -> None:
    """Partial spend on gateway error settles honestly; crossing daily budget defers tool calls."""
    db, git, clock, cid, _agt, _tsk, sid = _seed(tmp_path, daily_budget_micros=5_000)
    sbx = _RecordingSandbox()
    now_iso = format_utc(clock.now_utc())
    try:
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE sessions SET sandbox_id = 'sbx_bud', sandbox_created_at = ? "
                "WHERE session_id = ?;",
                (now_iso, sid),
            )

        # 1. Partial spend preserved on PayloadTooLargeError!
        prep1 = asyncio.run(
            prepare_turn_and_reserve(
                db,
                company_id=cid,
                git=git,
                llm=_FailingPartialLlm(),
                tools=ToolRegistry(),
                session_id=sid,
                lease_epoch=1,
                limits=SessionLimits(),
                trace_id="trc_part",
                config=RuntimeConfig(),
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                sandbox=sbx,
            )
        )
        assert isinstance(prep1, PreparedTurn)
        resp_err, exc = asyncio.run(
            invoke_llm_for_turn(
                _FailingPartialLlm(),
                prep1.request,
                cancel_token=CancellationToken(),
                scrubber=SecretScrubber(),
            )
        )
        assert exc is not None
        assert resp_err.aborted is True
        assert resp_err.cost_micros == 375
        y_abort = asyncio.run(
            commit_llm_turn(
                db,
                prep=prep1,
                llm_resp=resp_err,
                elapsed_ms=200,
                consecutive_prose_only=0,
                trace_id="trc_part",
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                sandbox=sbx,
            )
        )
        assert isinstance(y_abort, SessionYield)
        assert y_abort.kind == "paused"
        with db.read_conn() as ro:
            win = get_budget_window(
                ro,
                period_kind="daily",
                window_date="2026-06-01",
                scope_kind="operating",
                scope_ref="",
            )
            assert win.spent_micros == 375
            assert get_session(ro, sid).active_reservation_micros == 0

        # 2. Normal turn crossing daily_budget_micros=5_000 commits llm_output, defers tool_calls,
        #    parks session queued with not_before_at, and destroys sandbox!
        prep2 = asyncio.run(
            prepare_turn_and_reserve(
                db,
                company_id=cid,
                git=git,
                llm=_FailingPartialLlm(),
                tools=ToolRegistry(),
                session_id=sid,
                lease_epoch=1,
                limits=SessionLimits(),
                trace_id="trc_defer",
                config=RuntimeConfig(),
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                sandbox=sbx,
            )
        )
        assert isinstance(prep2, PreparedTurn)
        big_resp = LlmResponse(
            text="Running tool",
            tool_calls=(LlmToolCall(tool_call_id="tc_1", name="workspace_read", arguments={}),),
            input_tokens=100,
            output_tokens=50,
            cost_micros=4_700,
        )
        y_defer = asyncio.run(
            commit_llm_turn(
                db,
                prep=prep2,
                llm_resp=big_resp,
                elapsed_ms=100,
                consecutive_prose_only=0,
                trace_id="trc_defer",
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                sandbox=sbx,
            )
        )
        assert isinstance(y_defer, SessionYield)
        assert y_defer.kind == "budget_exhausted"
        assert sbx.destroyed == ["sbx_bud"]
        with db.read_conn() as ro:
            ses_after = get_session(ro, sid)
            assert ses_after.status == "queued"
            assert ses_after.not_before_at is not None
            evs = list_all_session_events(ro, session_id=sid)
            assert len(evs) == 2
            assert evs[0].event_type == "llm_output"
            assert "deferred_due_to_budget_deferral" in evs[1].payload_json
    finally:
        db.close()


def test_prose_only_guard_child_unseen_input_and_top_level_notice(tmp_path: Path) -> None:
    """Child with unseen `turn_input` stays running; top-level prose emits corrective notice."""
    db, git, clock, cid, agt, tsk, sid = _seed(tmp_path)
    try:
        # Top-level prose-only emits system_notice and stays running (does NOT complete!).
        prep = asyncio.run(
            prepare_turn_and_reserve(
                db,
                company_id=cid,
                git=git,
                llm=_FailingPartialLlm(),
                tools=ToolRegistry(),
                session_id=sid,
                lease_epoch=1,
                limits=SessionLimits(),
                trace_id="trc_prose",
                config=RuntimeConfig(),
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
            )
        )
        assert isinstance(prep, PreparedTurn)
        out = asyncio.run(
            commit_llm_turn(
                db,
                prep=prep,
                llm_resp=LlmResponse(
                    text="Done!", tool_calls=(), input_tokens=10, output_tokens=5, cost_micros=10
                ),
                elapsed_ms=50,
                consecutive_prose_only=0,
                trace_id="trc_prose",
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
            )
        )
        assert isinstance(out, CommittedLlmTurn)
        assert out.next_prose_count == 1
        with db.read_conn() as ro:
            assert get_session(ro, sid).status == "running"
            evs = list_all_session_events(ro, session_id=sid)
            assert evs[-1].event_type == "system_notice"

        # Child session with unseen turn_input mid-turn stays running instead of completing.
        with db.write_tx() as tx:
            child = create_session(
                tx,
                task_id=tsk,
                agent_id=agt,
                parent_session_id=sid,
                depth=1,
                isolation_scope="read_only",
                priority_lane=2,
                clock=clock,
            )
            claimed_child = claim_next_runnable_session(
                tx,
                worker_id="w2",
                lease_ttl_seconds=60,
                max_concurrent_sessions=4,
                clock=clock,
            )
            assert claimed_child is not None
            assert claimed_child.session_id == child.session_id

        child_prep = asyncio.run(
            prepare_turn_and_reserve(
                db,
                company_id=cid,
                git=git,
                llm=_FailingPartialLlm(),
                tools=ToolRegistry(),
                session_id=child.session_id,
                lease_epoch=1,
                limits=SessionLimits(),
                trace_id="trc_child",
                config=RuntimeConfig(),
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
            )
        )
        assert isinstance(child_prep, PreparedTurn)
        with db.write_tx() as tx:
            append_session_event(
                tx,
                session_id=child.session_id,
                event_type="turn_input",
                provenance="internal_workspace",
                payload={"text": "Wait, also check line 42"},
                clock=clock,
            )
        child_out = asyncio.run(
            commit_llm_turn(
                db,
                prep=child_prep,
                llm_resp=LlmResponse(
                    text="Looks good",
                    tool_calls=(),
                    input_tokens=10,
                    output_tokens=5,
                    cost_micros=10,
                ),
                elapsed_ms=20,
                consecutive_prose_only=0,
                trace_id="trc_child",
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
            )
        )
        assert isinstance(child_out, CommittedLlmTurn)
        with db.read_conn() as ro:
            assert get_session(ro, child.session_id).status == "running"
    finally:
        db.close()


def test_idempotent_commit_conservative_cancel_monthly_finding_and_caps(tmp_path: Path) -> None:
    """Verify replay idempotency, conservative usage_unknown settle, and monthly finding signal."""
    db, git, clock, cid, agt, tsk, sid = _seed(tmp_path, daily_budget_micros=5_000)
    sbx = _RecordingSandbox()
    now_iso = format_utc(clock.now_utc())
    try:
        # 1. Duplicate commit_llm_turn replay is idempotent (zero duplicate events or token drift).
        prep = asyncio.run(
            prepare_turn_and_reserve(
                db,
                company_id=cid,
                git=git,
                llm=_FailingPartialLlm(),
                tools=ToolRegistry(),
                session_id=sid,
                lease_epoch=1,
                limits=SessionLimits(),
                trace_id="trc_idem",
                config=RuntimeConfig(),
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                sandbox=sbx,
            )
        )
        assert isinstance(prep, PreparedTurn)
        resp = LlmResponse(
            text="Hi", tool_calls=(), input_tokens=50, output_tokens=20, cost_micros=200
        )
        first = asyncio.run(
            commit_llm_turn(
                db,
                prep=prep,
                llm_resp=resp,
                elapsed_ms=10,
                consecutive_prose_only=0,
                trace_id="trc_idem",
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                sandbox=sbx,
            )
        )
        replay = asyncio.run(
            commit_llm_turn(
                db,
                prep=prep,
                llm_resp=resp,
                elapsed_ms=10,
                consecutive_prose_only=0,
                trace_id="trc_idem",
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                sandbox=sbx,
            )
        )
        assert isinstance(first, CommittedLlmTurn)
        assert isinstance(replay, CommittedLlmTurn)
        with db.read_conn() as ro:
            s = get_session(ro, sid)
            assert s.input_tokens == 50
            assert s.turn_count == 1
            assert len(list_all_session_events(ro, session_id=sid)) == 2

        # 2. usage_unknown=True settles the full reserved ceiling (1_000), never fake $0!
        prep_u = asyncio.run(
            prepare_turn_and_reserve(
                db,
                company_id=cid,
                git=git,
                llm=_FailingPartialLlm(),
                tools=ToolRegistry(),
                session_id=sid,
                lease_epoch=1,
                limits=SessionLimits(),
                trace_id="trc_unk",
                config=RuntimeConfig(),
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                sandbox=sbx,
            )
        )
        assert isinstance(prep_u, PreparedTurn)
        y_unk = asyncio.run(
            commit_llm_turn(
                db,
                prep=prep_u,
                llm_resp=LlmResponse(
                    text="",
                    tool_calls=(),
                    input_tokens=0,
                    output_tokens=0,
                    cost_micros=0,
                    aborted=True,
                ),
                elapsed_ms=25,
                consecutive_prose_only=0,
                trace_id="trc_unk",
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                usage_unknown=True,
                sandbox=sbx,
            )
        )
        assert isinstance(y_unk, SessionYield)
        assert y_unk.kind == "paused"
        with db.read_conn() as ro:
            win = get_budget_window(
                ro,
                period_kind="daily",
                window_date="2026-06-01",
                scope_kind="operating",
                scope_ref="",
            )
            assert win.spent_micros == 1_200  # 200 + conservative 1_000!

        # 3. Monthly exhaustion parks ALL running sessions + emits audit & deduplicated finding!
        with db.write_tx() as tx:
            c2 = create_session(
                tx,
                task_id=tsk,
                agent_id=agt,
                parent_session_id=sid,
                depth=1,
                isolation_scope="read_only",
                priority_lane=2,
                clock=clock,
            )
            claimed_c2 = claim_next_runnable_session(
                tx, worker_id="w2", lease_ttl_seconds=60, max_concurrent_sessions=4, clock=clock
            )
            assert claimed_c2 is not None
            assert claimed_c2.session_id == c2.session_id
            tx.execute(
                "UPDATE sessions SET sandbox_id = 'sbx_peer', sandbox_created_at = ? "
                "WHERE session_id = ?;",
                (now_iso, c2.session_id),
            )
            tx.execute(
                "UPDATE company SET policy_json = ?;",
                (
                    CompanyPolicy(
                        daily_budget_micros=5_000, monthly_budget_micros=5_000
                    ).model_dump_json(),
                ),
            )
            tx.execute(
                "UPDATE budget_windows SET spent_micros = 4800 "
                "WHERE period_kind = 'monthly' AND window_date = '2026-06-01' "
                "AND scope_kind = 'operating' AND scope_ref = '';"
            )
        y_mon = asyncio.run(
            prepare_turn_and_reserve(
                db,
                company_id=cid,
                git=git,
                llm=_FailingPartialLlm(),
                tools=ToolRegistry(),
                session_id=sid,
                lease_epoch=1,
                limits=SessionLimits(),
                trace_id="trc_mon",
                config=RuntimeConfig(),
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                sandbox=sbx,
            )
        )
        assert isinstance(y_mon, SessionYield)
        assert y_mon.kind == "budget_exhausted"
        assert y_mon.reason == "company_monthly_exhausted"
        assert "sbx_peer" in sbx.destroyed
        with db.read_conn() as ro:
            assert get_session(ro, sid).status == "queued"
            assert get_session(ro, c2.session_id).status == "queued"
            f_row = ro.fetchone(
                "SELECT kind, status FROM findings "
                "WHERE dedupe_key = 'critical:operating_budget.monthly_exhausted:2026-06';"
            )
            assert f_row is not None
            assert f_row["kind"] == "anomaly"
            assert f_row["status"] == "open"
    finally:
        db.close()
