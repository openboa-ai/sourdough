"""Unit tests for L4 persistent Agent lifecycle, policy narrowing, bounded list, and pause."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.company.agents import (
    count_active_agents,
    create_agent,
    list_agents,
    pause_agent,
    resume_agent,
    update_agent,
)
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.errors import ConflictError, ValidationError
from sourdough.foundation.ids import new_id
from sourdough.foundation.types import AgentPolicy, CompanyPolicy, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.runtime.sessions import get_session

if TYPE_CHECKING:
    import pathlib


def test_agent_create_narrowing_bounded_list_pause_and_resume(tmp_path: pathlib.Path) -> None:
    """Verify agent creation, monotonic policy check, bounded list, and sandbox teardown pause."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    db = CompanyDatabase(tmp_path / "companies" / cid)
    try:
        with db.write_tx() as tx:
            insert_company_bootstrap(
                tx,
                company_id=cid,
                slug="acme",
                name="Acme",
                policy=CompanyPolicy(daily_budget_micros=5_000_000),
                node_public_key_ed25519="node-pub",
                owner_recovery_key_sha256=sha256_hex("rec-pub"),
                owner_display_name="Founder",
                owner_device_name="Laptop",
                owner_device_kind="browser",
                owner_public_key_ed25519="owner-pub",
                relay_url=None,
                clock=clock,
            )

            # Policy wider than company fails closed!
            with pytest.raises(ValidationError):
                create_agent(
                    tx,
                    slug="wide-bot",
                    name="Wide",
                    role_summary="Too wide",
                    model_preference="gpt-6-luna",
                    clock=clock,
                    actor_id="mem_1",
                    device_id="dev_1",
                    trace_id="trc_w",
                    policy=AgentPolicy(daily_operating_budget_micros=99_000_000),
                )

            a1, trig1 = create_agent(
                tx,
                slug="builder",
                name="Builder",
                role_summary="Ships code",
                model_preference="gpt-6-luna",
                clock=clock,
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_1",
            )
            a2, _ = create_agent(
                tx,
                slug="reviewer",
                name="Reviewer",
                role_summary="Reviews code",
                model_preference="gpt-6-luna",
                clock=clock,
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_2",
            )
            assert trig1.startswith("trg_")
            assert count_active_agents(tx) == 2

            partial = list_agents(tx, limit=1)
            assert len(partial.items) == 1
            assert partial.has_more is True
            assert partial.coverage_complete is False

            # Pause collects active sandbox_id via bounded keyset scan.
            tsk_id = new_id("task")
            ses_id = new_id("session")
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                "VALUES (?, 'T', '', 'running', 2, ?, 'task/t1', ?, 1, ?, ?);",
                (tsk_id, a1.agent_id, "a" * 40, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, status, isolation_scope, "
                "priority_lane, depth, sandbox_id, sandbox_created_at, created_at, updated_at) "
                "VALUES (?, ?, ?, 'running', 'standard', 2, 0, 'sbx_live_1', ?, ?, ?);",
                (ses_id, tsk_id, a1.agent_id, now_iso, now_iso, now_iso),
            )
            paused, sandboxes = pause_agent(
                tx,
                agent_id=a1.agent_id,
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_pause",
                clock=clock,
            )
            assert paused.status == "paused"
            assert sandboxes == ("sbx_live_1",)
            queued = get_session(tx, ses_id)
            assert queued.status == "queued"
            assert queued.sandbox_id is None
            assert queued.sandbox_created_at is None

            resumed = resume_agent(
                tx,
                agent_id=a1.agent_id,
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_resume",
                clock=clock,
            )
            assert resumed.status == "active"
            assert a2.status == "active"

            # Redundant resume on an already-active agent MUST NOT skip due cron triggers!
            due_iso = "2026-12-01T11:59:00.000000Z"
            tx.execute(
                "UPDATE triggers SET next_fire_at = ? WHERE trigger_id = ?;",
                (due_iso, trig1),
            )
            redundant = resume_agent(
                tx,
                agent_id=a1.agent_id,
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_redundant",
                clock=clock,
            )
            assert redundant.version == resumed.version
            trig_row = tx.fetchone(
                "SELECT next_fire_at FROM triggers WHERE trigger_id = ?;", (trig1,)
            )
            assert trig_row is not None
            assert trig_row["next_fire_at"] == due_iso

            # Clearing sandbox_image override with explicit None works; omitting preserves it!
            a1_img = update_agent(
                tx,
                agent_id=a1.agent_id,
                expected_version=resumed.version,
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_img1",
                clock=clock,
                sandbox_image="ghcr.io/acme/sandbox:v1",
                policy=AgentPolicy(daily_operating_budget_micros=2_000_000),
            )
            assert a1_img.sandbox_image == "ghcr.io/acme/sandbox:v1"
            a1_keep = update_agent(
                tx,
                agent_id=a1.agent_id,
                expected_version=a1_img.version,
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_img2",
                clock=clock,
                name="Builder Prime",
            )
            assert a1_keep.sandbox_image == "ghcr.io/acme/sandbox:v1"
            a1_cleared = update_agent(
                tx,
                agent_id=a1.agent_id,
                expected_version=a1_keep.version,
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_img3",
                clock=clock,
                sandbox_image=None,
            )
            assert a1_cleared.sandbox_image is None

            # While company is paused: metadata & policy narrowing succeed; widening/image fail!
            tx.execute("UPDATE company SET paused = 1 WHERE singleton = 1;")
            a1_narrow = update_agent(
                tx,
                agent_id=a1.agent_id,
                expected_version=a1_cleared.version,
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_narrow",
                clock=clock,
                name="Builder Narrowed",
                policy=AgentPolicy(daily_operating_budget_micros=1_000_000),
            )
            assert a1_narrow.policy.daily_operating_budget_micros == 1_000_000
            with pytest.raises(ConflictError):
                update_agent(
                    tx,
                    agent_id=a1.agent_id,
                    expected_version=a1_narrow.version,
                    actor_id="mem_1",
                    device_id="dev_1",
                    trace_id="trc_widen",
                    clock=clock,
                    policy=AgentPolicy(daily_operating_budget_micros=3_000_000),
                )
            with pytest.raises(ConflictError):
                update_agent(
                    tx,
                    agent_id=a1.agent_id,
                    expected_version=a1_narrow.version,
                    actor_id="mem_1",
                    device_id="dev_1",
                    trace_id="trc_p_img",
                    clock=clock,
                    sandbox_image="ghcr.io/acme/sandbox:v2",
                )

            # Raising cap while still below live spend keeps deferral; exceeding spend clears it!
            tx.execute("UPDATE company SET paused = 0 WHERE singleton = 1;")
            tx.execute(
                "INSERT INTO budget_windows (period_kind, window_date, scope_kind, scope_ref, "
                "spent_micros, reserved_micros, updated_at) "
                "VALUES ('daily', '2026-12-01', 'operating', ?, 2000000, 0, ?);",
                (a1.agent_id, now_iso),
            )
            tx.execute(
                "UPDATE sessions SET status = 'queued', "
                "not_before_at = '2026-12-02T00:00:00.000000Z', "
                'wait_spec_json = \'{"deferral_kind":"agent_daily_exhausted"}\' '
                "WHERE session_id = ?;",
                (ses_id,),
            )
            a1_still_over = update_agent(
                tx,
                agent_id=a1.agent_id,
                expected_version=a1_narrow.version,
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_over",
                clock=clock,
                policy=AgentPolicy(daily_operating_budget_micros=1_500_000),
            )
            s_row = tx.fetchone(
                "SELECT not_before_at FROM sessions WHERE session_id = ?;", (ses_id,)
            )
            assert s_row is not None
            assert s_row["not_before_at"] is not None

            _ = update_agent(
                tx,
                agent_id=a1.agent_id,
                expected_version=a1_still_over.version,
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_unblock",
                clock=clock,
                policy=AgentPolicy(daily_operating_budget_micros=3_000_000),
            )
            s_row2 = tx.fetchone(
                "SELECT not_before_at FROM sessions WHERE session_id = ?;", (ses_id,)
            )
            assert s_row2 is not None
            assert s_row2["not_before_at"] is None
    finally:
        db.close()
