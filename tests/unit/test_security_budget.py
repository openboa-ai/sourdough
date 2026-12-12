"""Unit tests for L2 operating/financial budget reservation, settlement, and bounded sweep."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.ids import new_id
from sourdough.foundation.types import AgentPolicy, CompanyPolicy
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.security.budget import (
    conservatively_settle_session_reservation,
    get_budget_window,
    reserve_operating_budget,
    settle_financial_spend,
    settle_operating_spend,
    sweep_expired_and_terminal_reservations,
)

if TYPE_CHECKING:
    import pathlib


def test_budget_contention_vs_exhaustion_settlement_and_bounded_sweep(
    tmp_path: pathlib.Path,
) -> None:
    """Verify 5s contention backoff vs. midnight exhaustion, crash settle, and paged sweep."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    db = CompanyDatabase(tmp_path / "companies" / cid)
    try:
        agt_id = new_id("agent")
        tsk1_id = new_id("task")
        tsk2_id = new_id("task")
        ses1 = new_id("session")
        ses2 = new_id("session")
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, model_preference, "
                "policy_json, version, created_at, updated_at) "
                "VALUES (?, 'a1', 'A1', '', 'active', 'm1', '{}', 1, ?, ?);",
                (agt_id, now_iso, now_iso),
            )
            for tid, branch in ((tsk1_id, "task/t1"), (tsk2_id, "task/t2")):
                tx.execute(
                    "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                    "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                    "VALUES (?, 'T', '', 'running', 2, ?, ?, ?, 1, ?, ?);",
                    (tid, agt_id, branch, "a" * 40, now_iso, now_iso),
                )
            for sid, tid in ((ses1, tsk1_id), (ses2, tsk2_id)):
                tx.execute(
                    "INSERT INTO sessions (session_id, task_id, agent_id, status, isolation_scope, "
                    "priority_lane, depth, created_at, updated_at) "
                    "VALUES (?, ?, ?, 'running', 'standard', 2, 0, ?, ?);",
                    (sid, tid, agt_id, now_iso, now_iso),
                )

        policy = CompanyPolicy(
            daily_budget_micros=1_000_000,
            monthly_budget_micros=5_000_000,
            max_task_cost_micros=5_000_000,
        )
        with db.write_tx() as tx:
            r1 = reserve_operating_budget(
                tx,
                session_id=ses1,
                task_id=tsk1_id,
                agent_id=agt_id,
                call_id="call_1",
                call_max_micros=900_000,
                min_viable_micros=200_000,
                company_policy=policy,
                agent_policy=AgentPolicy(),
                default_session_cost_cap=2_000_000,
                trace_id="trc_1",
                clock=clock,
            )
            assert r1.kind == "reserved"
            assert r1.reserved_micros == 900_000

            r2 = reserve_operating_budget(
                tx,
                session_id=ses2,
                task_id=tsk2_id,
                agent_id=agt_id,
                call_id="call_2",
                call_max_micros=500_000,
                min_viable_micros=200_000,
                company_policy=policy,
                agent_policy=AgentPolicy(),
                default_session_cost_cap=2_000_000,
                trace_id="trc_2",
                clock=clock,
            )
            assert r2.kind == "contention_backoff"
            assert r2.defer_until_utc == "2026-12-01T10:00:05.000000Z"

            assert settle_operating_spend(
                tx,
                session_id=ses1,
                agent_id=agt_id,
                call_id="call_1",
                exact_cost_micros=950_000,
                window_date="2026-12-01",
                trace_id="trc_1",
                clock=clock,
            )
            assert not settle_operating_spend(
                tx,
                session_id=ses1,
                agent_id=agt_id,
                call_id="call_1",
                exact_cost_micros=950_000,
                window_date="2026-12-01",
                trace_id="trc_1",
                clock=clock,
            )

            r3 = reserve_operating_budget(
                tx,
                session_id=ses2,
                task_id=tsk2_id,
                agent_id=agt_id,
                call_id="call_3",
                call_max_micros=500_000,
                min_viable_micros=200_000,
                company_policy=policy,
                agent_policy=AgentPolicy(),
                default_session_cost_cap=2_000_000,
                trace_id="trc_3",
                clock=clock,
            )
            assert r3.kind == "company_daily_exhausted"
            assert r3.defer_until_utc == "2026-12-02T00:00:00.000000Z"

            r4 = reserve_operating_budget(
                tx,
                session_id=ses2,
                task_id=tsk2_id,
                agent_id=agt_id,
                call_id="call_4",
                call_max_micros=40_000,
                min_viable_micros=10_000,
                company_policy=policy,
                agent_policy=AgentPolicy(),
                default_session_cost_cap=2_000_000,
                trace_id="trc_4",
                clock=clock,
            )
            assert r4.kind == "reserved"
            assert (
                conservatively_settle_session_reservation(
                    tx,
                    session_id=ses2,
                    agent_id=agt_id,
                    trace_id="trc_crash",
                    clock=clock,
                )
                == 40_000
            )
            win = get_budget_window(
                tx,
                period_kind="daily",
                window_date="2026-12-01",
                scope_kind="operating",
                scope_ref="",
            )
            assert win.spent_micros == 990_000
            assert win.reserved_micros == 0

            r_short = reserve_operating_budget(
                tx,
                session_id=ses2,
                task_id=tsk2_id,
                agent_id=agt_id,
                call_id="call_5_unfitted",
                call_max_micros=50_000,
                min_viable_micros=1,
                company_policy=policy,
                agent_policy=AgentPolicy(),
                default_session_cost_cap=2_000_000,
                trace_id="trc_5",
                clock=clock,
            )
            assert r_short.kind == "company_daily_exhausted"
            assert r_short.remaining_micros == 10_000

            r_fit = reserve_operating_budget(
                tx,
                session_id=ses2,
                task_id=tsk2_id,
                agent_id=agt_id,
                call_id="call_6_fitted",
                call_max_micros=50_000,
                min_viable_micros=1,
                company_policy=policy,
                agent_policy=AgentPolicy(),
                default_session_cost_cap=2_000_000,
                trace_id="trc_6",
                clock=clock,
                fit_call_micros=lambda avail: min(avail, 8_000),
            )
            assert r_fit.kind == "reserved"
            assert r_fit.reserved_micros == 8_000

            # Mark ses2 failed so bounded keyset sweeper settles its lingering 8_000 reservation!
            tx.execute("UPDATE sessions SET status = 'failed' WHERE session_id = ?;", (ses2,))
            swept = sweep_expired_and_terminal_reservations(
                tx,
                trace_id="trc_sweep",
                clock=clock,
                batch_size=1,
            )
            assert swept == 1

            assert settle_financial_spend(
                tx,
                external_action_id="act_1",
                agent_id=agt_id,
                amount_micros=100_000,
                window_date="2026-12-01",
                is_owner_approved=False,
                trace_id="trc_f1",
                clock=clock,
            )
            assert settle_financial_spend(
                tx,
                external_action_id="act_2",
                agent_id=agt_id,
                amount_micros=500_000,
                window_date="2026-12-01",
                is_owner_approved=True,
                trace_id="trc_f2",
                clock=clock,
            )
            auto_w = get_budget_window(
                tx,
                period_kind="daily",
                window_date="2026-12-01",
                scope_kind="autonomous_financial",
                scope_ref="",
            )
            appr_w = get_budget_window(
                tx,
                period_kind="daily",
                window_date="2026-12-01",
                scope_kind="approved_financial",
                scope_ref="",
            )
            assert auto_w.spent_micros == 100_000
            assert appr_w.spent_micros == 500_000

            # True exhaustion on one cap MUST beat contention backoff on another tied cap!
            ses3 = new_id("session")
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, status, isolation_scope, "
                "priority_lane, depth, cost_micros, created_at, updated_at) "
                "VALUES (?, ?, ?, 'running', 'standard', 2, 0, 5000, ?, ?);",
                (ses3, tsk2_id, agt_id, now_iso, now_iso),
            )
            r_tie = reserve_operating_budget(
                tx,
                session_id=ses3,
                task_id=tsk2_id,
                agent_id=agt_id,
                call_id="call_tie_break",
                call_max_micros=5_000,
                min_viable_micros=1_000,
                company_policy=CompanyPolicy(
                    daily_budget_micros=2_000_000,
                    monthly_budget_micros=5_000_000,
                    max_task_cost_micros=5_000_000,
                ),
                agent_policy=AgentPolicy(),
                default_session_cost_cap=5_000,
                trace_id="trc_tie",
                clock=clock,
            )
            assert r_tie.kind == "session_cap_exhausted"
    finally:
        db.close()
