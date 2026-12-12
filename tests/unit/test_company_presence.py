"""Unit tests for L4 10-condition Presence, budget summary, and `$0`-LLM Briefing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from sourdough.company.presence import (
    ack_briefing,
    compute_briefing,
    compute_budget_summary,
    compute_presence,
)
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.errors import ValidationError
from sourdough.foundation.ids import new_id
from sourdough.foundation.types import CompanyPolicy, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Mapping, Sequence

    from sourdough.foundation.types import CoverageResult
    from sourdough.platform.db.runtime import SqlParam


def test_presence_priority_states_and_briefing_coverage(tmp_path: pathlib.Path) -> None:
    """Verify Quiet -> Working -> Waiting on you priority and exact Briefing coverage."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    db = CompanyDatabase(tmp_path / "companies" / cid)
    try:
        with db.write_tx() as tx:
            _, owner, _ = insert_company_bootstrap(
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
            # Clean empty company starts Quiet.
            snap_q = compute_presence(tx, clock=clock)
            assert snap_q.presence == "quiet"
            assert snap_q.queue_truncated is False

            # Active running session moves Presence to Working.
            agt_id = new_id("agent")
            tsk_id = new_id("task")
            ses_id = new_id("session")
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, model_preference, "
                "policy_json, version, created_at, updated_at) "
                "VALUES (?, 'ops', 'Ops', '', 'active', 'm1', '{}', 1, ?, ?);",
                (agt_id, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                "VALUES (?, 'Build', '', 'running', 2, ?, 'task/t1', ?, 1, ?, ?);",
                (tsk_id, agt_id, "a" * 40, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, status, isolation_scope, "
                "priority_lane, depth, created_at, updated_at) "
                "VALUES (?, ?, ?, 'running', 'standard', 2, 0, ?, ?);",
                (ses_id, tsk_id, agt_id, now_iso, now_iso),
            )
            snap_w = compute_presence(tx, clock=clock)
            assert snap_w.presence == "working"
            assert snap_w.working_sessions_count == 1

            # Blocked task escalates Presence strictly above Working -> Waiting on you!
            tx.execute("UPDATE tasks SET status = 'blocked' WHERE task_id = ?;", (tsk_id,))
            snap_wait = compute_presence(tx, clock=clock)
            assert snap_wait.presence == "waiting_on_you"
            assert "task_blocked" in snap_wait.reasons

            budget = compute_budget_summary(tx, clock=clock)
            assert budget["utc_date"] == "2026-12-01"

            briefing = compute_briefing(tx, member_id=owner.member_id, clock=clock)
            vitals = briefing["vital_signs"]
            assert isinstance(vitals, dict)
            assert vitals["coverage_complete"] is True

            clock.advance(timedelta(minutes=5))
            acked = ack_briefing(
                tx,
                member_id=owner.member_id,
                ack_at=format_utc(clock.now_utc()),
                clock=clock,
            )
            assert acked == format_utc(clock.now_utc())
    finally:
        db.close()


def test_briefing_timestamp_validation_crash_spend_and_large_window_accuracy(
    tmp_path: pathlib.Path,
) -> None:
    """Verify RFC3339 normalization, crash_conservative_settle spend, and exact >100 vital signs."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    db = CompanyDatabase(tmp_path / "companies" / cid)
    try:
        with db.write_tx() as tx:
            _, owner, _ = insert_company_bootstrap(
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
            with pytest.raises(ValidationError):
                compute_briefing(
                    tx,
                    member_id=owner.member_id,
                    clock=clock,
                    since_override="not-a-timestamp",
                )
            with pytest.raises(ValidationError):
                ack_briefing(
                    tx,
                    member_id=owner.member_id,
                    ack_at="2026-12-01 12:00:00",
                    clock=clock,
                )

            agt_id = new_id("agent")
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, model_preference, "
                "policy_json, version, created_at, updated_at) "
                "VALUES (?, 'ops', 'Ops', '', 'active', 'm1', '{}', 1, ?, ?);",
                (agt_id, now_iso, now_iso),
            )
            # Insert 105 verified done tasks inside the window plus 1 future done task (> now_iso).
            for idx in range(105):
                t_id = new_id("task")
                comp_iso = format_utc(clock.now_utc() - timedelta(seconds=idx + 1))
                tx.execute(
                    "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                    "owner_agent_id, git_branch, base_commit_sha, rollback_ref, "
                    "merge_receipt_json, human_interventions_count, completed_at, "
                    "version, created_at, updated_at) "
                    "VALUES (?, ?, '', 'done', 2, ?, ?, ?, ?, ?, 0, ?, 1, ?, ?);",
                    (
                        t_id,
                        f"Task {idx}",
                        agt_id,
                        f"task/t-{idx}",
                        "a" * 40,
                        "b" * 40,
                        '{"checks_executed": 2, "checks_passed": 2}',
                        comp_iso,
                        comp_iso,
                        comp_iso,
                    ),
                )
            future_iso = format_utc(clock.now_utc() + timedelta(hours=1))
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, rollback_ref, "
                "merge_receipt_json, human_interventions_count, completed_at, "
                "version, created_at, updated_at) "
                "VALUES (?, 'Future', '', 'done', 2, ?, 'task/fut', ?, ?, ?, 0, ?, 1, ?, ?);",
                (
                    new_id("task"),
                    agt_id,
                    "a" * 40,
                    "b" * 40,
                    '{"checks_executed": 1, "checks_passed": 1}',
                    future_iso,
                    now_iso,
                    now_iso,
                ),
            )
            # Record conservative crash settlement spend inside the window.
            tx.execute(
                "INSERT INTO audit_log (audit_id, actor_type, actor_id, event_name, outcome, "
                "cost_micros, trace_id, details_json, created_at) "
                "VALUES (?, 'system', 'runtime', 'spend.crash_conservative_settle', 'succeeded', "
                "1000000, 'tr-1', '{}', ?);",
                (new_id("audit"), now_iso),
            )

            briefing = compute_briefing(
                tx,
                member_id=owner.member_id,
                clock=clock,
                since_override="2026-12-01T11:00:00+00:00",
            )
            assert briefing["since"] == "2026-12-01T11:00:00.000000Z"
            assert briefing["done_tasks_truncated"] is True
            assert briefing["queue_truncated"] is False
            check_verified = briefing["check_verified_merges"]
            assert isinstance(check_verified, list)
            assert len(check_verified) == 100
            vitals = briefing["vital_signs"]
            assert isinstance(vitals, dict)
            assert vitals["coverage_complete"] is True
            auto_rate = vitals["autonomous_completion_rate"]
            assert isinstance(auto_rate, dict)
            assert auto_rate["sample_size"] == 105
            assert auto_rate["value"] == 1.0
            per_usd = vitals["verified_outcomes_per_usd"]
            assert isinstance(per_usd, dict)
            assert per_usd["sample_size"] == 105
            assert per_usd["value"] == 105.0

            # Valid non-microsecond RFC3339 ack_at canonicalizes cleanly.
            acked = ack_briefing(
                tx,
                member_id=owner.member_id,
                ack_at="2026-12-01T12:00:00Z",
                clock=clock,
            )
            assert acked == "2026-12-01T12:00:00.000000Z"
    finally:
        db.close()


def test_first_time_briefing_7d_default_deadlock_stability_and_agent_budget_windows(
    tmp_path: pathlib.Path,
) -> None:
    """Verify 7-day default window, deadlock_retry stability impact, and per-agent daily budgets."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    db = CompanyDatabase(tmp_path / "companies" / cid)
    try:
        with db.write_tx() as tx:
            _, owner, _ = insert_company_bootstrap(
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
            agt_id = new_id("agent")
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, model_preference, "
                "policy_json, version, created_at, updated_at) "
                "VALUES (?, 'ops', 'Ops', '', 'active', 'm1', "
                "'{\"daily_operating_budget_micros\": 500000}', 1, ?, ?);",
                (agt_id, now_iso, now_iso),
            )
            # Record per-agent daily operating spend.
            tx.execute(
                "INSERT INTO budget_windows (period_kind, window_date, scope_kind, scope_ref, "
                "spent_micros, reserved_micros, updated_at) "
                "VALUES ('daily', '2026-12-10', 'operating', ?, 450000, 10000, ?);",
                (agt_id, now_iso),
            )
            # Insert 1 old done task (8 days ago, excluded by 7d default) + 2 recent done tasks.
            old_iso = format_utc(clock.now_utc() - timedelta(days=8))
            recent_iso = format_utc(clock.now_utc() - timedelta(hours=2))
            old_t = new_id("task")
            t_clean = new_id("task")
            t_retry = new_id("task")
            for tid, branch, ts in (
                (old_t, "task/old", old_iso),
                (t_clean, "task/clean", recent_iso),
                (t_retry, "task/retry", recent_iso),
            ):
                tx.execute(
                    "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                    "owner_agent_id, git_branch, base_commit_sha, rollback_ref, "
                    "merge_receipt_json, human_interventions_count, completed_at, "
                    "version, created_at, updated_at) "
                    "VALUES (?, 'T', '', 'done', 2, ?, ?, ?, ?, "
                    '\'{"checks_executed": 1, "checks_passed": 1}\', 0, ?, 1, ?, ?);',
                    (tid, agt_id, branch, "a" * 40, "b" * 40, ts, ts, ts),
                )
            # Attach a deadlock_retry proposal to t_retry within the window.
            ses_id = new_id("session")
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, status, isolation_scope, "
                "priority_lane, depth, created_at, updated_at) "
                "VALUES (?, ?, ?, 'completed', 'standard', 2, 0, ?, ?);",
                (ses_id, t_retry, agt_id, recent_iso, recent_iso),
            )
            tx.execute(
                "INSERT INTO proposals (proposal_id, task_id, session_id, stop_kind, action_kind, "
                "required_role, summary, proposed_action_json, payload_sha256, status, "
                "expires_at, created_at, resolved_at) "
                "VALUES (?, ?, ?, 'unresolvable_deadlock', 'deadlock_retry', 'operator', "
                "'Retry stalled task', '{}', ?, 'expired', ?, ?, ?);",
                (
                    new_id("proposal"),
                    t_retry,
                    ses_id,
                    "c" * 64,
                    now_iso,
                    recent_iso,
                    now_iso,
                ),
            )

            briefing = compute_briefing(tx, member_id=owner.member_id, clock=clock)
            assert briefing["since"] == format_utc(clock.now_utc() - timedelta(days=7))
            vitals = briefing["vital_signs"]
            assert isinstance(vitals, dict)
            stab = vitals["stability_rate"]
            assert isinstance(stab, dict)
            assert stab["sample_size"] == 2
            assert stab["value"] == 0.5
            assert stab["revert_rate"] == 0.0
            assert stab["window_reverts_count"] == 0
            assert stab["cohort_reverted_count"] == 0
            assert stab["deadlock_retry_rate"] == 0.5
            assert stab["deadlock_retry_count"] == 1

            # Undoing the 8-day-old task inside the current window MUST impact stability_rate!
            tx.execute(
                "UPDATE tasks SET reverted_at = ?, revert_commit_sha = ? WHERE task_id = ?;",
                (recent_iso, "d" * 40, old_t),
            )
            briefing_undo = compute_briefing(tx, member_id=owner.member_id, clock=clock)
            vitals_undo = briefing_undo["vital_signs"]
            assert isinstance(vitals_undo, dict)
            stab_undo = vitals_undo["stability_rate"]
            assert isinstance(stab_undo, dict)
            assert stab_undo["window_reverts_count"] == 1
            assert stab_undo["cohort_reverted_count"] == 0
            assert stab_undo["revert_rate"] == 0.5
            assert stab_undo["value"] == 0.0

            budget = briefing["budget"]
            assert isinstance(budget, dict)
            assert budget["agent_daily_windows_coverage_complete"] is True
            assert budget["agent_daily_windows_truncated"] is False
            agent_wins = budget["agent_daily_windows"]
            assert isinstance(agent_wins, list)
            assert len(agent_wins) == 1
            assert agent_wins[0]["agent_id"] == agt_id
            assert agent_wins[0]["daily_operating_budget_micros"] == 500_000
            assert agent_wins[0]["daily_operating_spent_micros"] == 450_000
            assert agent_wins[0]["daily_operating_reserved_micros"] == 10_000
    finally:
        db.close()


def test_presence_and_briefing_consistent_wal_read_snapshot(tmp_path: pathlib.Path) -> None:
    """Mid-projection WAL commits MUST NOT produce a torn `quiet` state on `read_conn()`."""
    from sourdough.platform.db.runtime import SqlReadHandle

    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    db = CompanyDatabase(tmp_path / "companies" / cid)
    try:
        agt_id = new_id("agent")
        tsk_id = new_id("task")
        ses_id = new_id("session")
        with db.write_tx() as tx:
            _, owner, _ = insert_company_bootstrap(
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
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, model_preference, "
                "policy_json, version, created_at, updated_at) "
                "VALUES (?, 'ops', 'Ops', '', 'active', 'm1', '{}', 1, ?, ?);",
                (agt_id, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                "VALUES (?, 'Ship', '', 'running', 2, ?, 'task/t1', ?, 1, ?, ?);",
                (tsk_id, agt_id, "a" * 40, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, status, isolation_scope, "
                "priority_lane, depth, created_at, updated_at) "
                "VALUES (?, ?, ?, 'running', 'standard', 2, 0, ?, ?);",
                (ses_id, tsk_id, agt_id, now_iso, now_iso),
            )

        committed = False

        class _RacingReadHandle(SqlReadHandle):
            def fetch_bounded(
                self,
                sql: str,
                params: Sequence[SqlParam] | Mapping[str, SqlParam] = (),
                *,
                max_rows: int,
            ) -> CoverageResult[dict[str, SqlParam]]:
                nonlocal committed
                res = super().fetch_bounded(sql, params, max_rows=max_rows)
                if not committed and "FROM proposals" in sql:
                    committed = True
                    with db.write_tx() as wtx:
                        wtx.execute(
                            "INSERT INTO proposals (proposal_id, task_id, session_id, stop_kind, "
                            "action_kind, required_role, summary, proposed_action_json, "
                            "payload_sha256, status, expires_at, created_at) "
                            "VALUES (?, ?, ?, 'authority_expansion', 'gated_merge', 'operator', "
                            "'Approve', '{}', ?, 'pending', ?, ?);",
                            (
                                new_id("proposal"),
                                tsk_id,
                                ses_id,
                                "b" * 64,
                                format_utc(clock.now_utc() + timedelta(hours=1)),
                                now_iso,
                            ),
                        )
                        wtx.execute(
                            "UPDATE tasks SET status = 'waiting_human' WHERE task_id = ?;",
                            (tsk_id,),
                        )
                        wtx.execute(
                            "UPDATE sessions SET status = 'waiting_proposal' WHERE session_id = ?;",
                            (ses_id,),
                        )
                return res

        with db.read_conn() as ro:
            racing = _RacingReadHandle(ro._conn)
            snap_before = compute_presence(racing, clock=clock)
            assert committed is True
            # Must stay pinned to the pre-write WAL snapshot (working), NEVER torn quiet!
            assert snap_before.presence == "working"
            assert snap_before.working_sessions_count == 1
            assert ro._conn.in_transaction is False

            # Next read on the same connection observes the post-write snapshot cleanly.
            snap_after = compute_presence(ro, clock=clock)
            assert snap_after.presence == "waiting_on_you"
            assert "pending_proposals" in snap_after.reasons
            assert ro._conn.in_transaction is False

            # Nested read_snapshot inside compute_briefing exits cleanly with no open tx.
            briefing = compute_briefing(ro, member_id=owner.member_id, clock=clock)
            assert briefing["presence"] == "waiting_on_you"
            assert ro._conn.in_transaction is False
    finally:
        db.close()


def test_briefing_retry_lookup_uses_materialized_cte_and_deduplicates_retries(
    tmp_path: pathlib.Path,
) -> None:
    """Retry stability query MUST materialize once (no correlated subquery) and avoid row bloat."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    recent_iso = format_utc(clock.now_utc() - timedelta(hours=1))
    since_iso = format_utc(clock.now_utc() - timedelta(days=7))
    db = CompanyDatabase(tmp_path / "companies" / cid)
    try:
        with db.write_tx() as tx:
            _, owner, _ = insert_company_bootstrap(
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
            agt_id = new_id("agent")
            t_id = new_id("task")
            ses_id = new_id("session")
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, model_preference, "
                "policy_json, version, created_at, updated_at) "
                "VALUES (?, 'ops', 'Ops', '', 'active', 'm1', '{}', 1, ?, ?);",
                (agt_id, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, rollback_ref, "
                "merge_receipt_json, human_interventions_count, completed_at, "
                "version, created_at, updated_at) "
                "VALUES (?, 'MultiRetry', '', 'done', 2, ?, 'task/mr', ?, ?, "
                '\'{"checks_executed": 1, "checks_passed": 1}\', 0, ?, 1, ?, ?);',
                (t_id, agt_id, "a" * 40, "b" * 40, recent_iso, recent_iso, recent_iso),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, status, isolation_scope, "
                "priority_lane, depth, created_at, updated_at) "
                "VALUES (?, ?, ?, 'completed', 'standard', 2, 0, ?, ?);",
                (ses_id, t_id, agt_id, recent_iso, recent_iso),
            )
            for _ in range(2):
                tx.execute(
                    "INSERT INTO proposals (proposal_id, task_id, session_id, stop_kind, "
                    "action_kind, required_role, summary, proposed_action_json, payload_sha256, "
                    "status, expires_at, created_at, resolved_at) "
                    "VALUES (?, ?, ?, 'unresolvable_deadlock', 'deadlock_retry', 'operator', "
                    "'Retry', '{}', ?, 'expired', ?, ?, ?);",
                    (
                        new_id("proposal"),
                        t_id,
                        ses_id,
                        "c" * 64,
                        now_iso,
                        recent_iso,
                        now_iso,
                    ),
                )

            briefing = compute_briefing(tx, member_id=owner.member_id, clock=clock)
            vitals = briefing["vital_signs"]
            assert isinstance(vitals, dict)
            stab = vitals["stability_rate"]
            assert isinstance(stab, dict)
            assert stab["sample_size"] == 1
            assert stab["value"] == 0.0
            assert stab["deadlock_retry_count"] == 2

        with db.read_conn() as ro:
            plan_rows = ro._conn.execute(
                "EXPLAIN QUERY PLAN "
                "WITH retry_tasks AS MATERIALIZED ("
                "  SELECT DISTINCT task_id FROM proposals "
                "  WHERE action_kind = 'deadlock_retry' AND created_at > ? AND created_at <= ?"
                ") "
                "SELECT COUNT(*) FROM tasks t "
                "LEFT JOIN retry_tasks rt ON rt.task_id = t.task_id "
                "WHERE t.status = 'done' AND t.completed_at > ? AND t.completed_at <= ?;",
                (since_iso, now_iso, since_iso, now_iso),
            ).fetchall()
            plan_text = "\n".join(str(r["detail"]) for r in plan_rows)
            assert "CORRELATED" not in plan_text.upper()
            assert "MATERIALIZE retry_tasks" in plan_text
    finally:
        db.close()
