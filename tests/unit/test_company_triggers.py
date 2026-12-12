"""Unit tests for L4 `$0`-idle Triggers (cron/timer/event), bounded list, and circuit breaker."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.company.triggers import (
    check_and_trip_circuit_breaker,
    create_trigger,
    evaluate_p3_learning_lane_and_deferral,
    get_trigger,
    has_new_learning_outcomes,
    list_triggers,
    parse_cron_expression,
    pause_trigger,
    reset_learning_deferral_counter,
    resume_trigger,
    update_trigger,
)
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.errors import AuthorizationError, ConflictError, ValidationError
from sourdough.foundation.ids import new_id
from sourdough.foundation.types import CompanyPolicy, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap

if TYPE_CHECKING:
    import pathlib


def test_trigger_cron_parsing_bounded_listing_pause_resume_and_breaker(
    tmp_path: pathlib.Path,
) -> None:
    """Verify cron validation, bounded trigger listing, pause/resume, and failure breaker."""
    sched = parse_cron_expression("0 9 * * 1-5")
    assert 9 in sched.hours
    assert 0 in sched.minutes
    with pytest.raises(ValidationError):
        parse_cron_expression("invalid cron")

    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    db = CompanyDatabase(tmp_path / "companies" / cid)
    try:
        agt_id = new_id("agent")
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
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, model_preference, "
                "policy_json, version, created_at, updated_at) "
                "VALUES (?, 'ops', 'Ops', '', 'active', 'm1', '{}', 1, ?, ?);",
                (agt_id, now_iso, now_iso),
            )
            t1 = create_trigger(
                tx,
                owner_agent_id=agt_id,
                kind="cron",
                spec={"cron": "0 * * * *", "timezone": "UTC", "title": "Hourly check"},
                clock=clock,
            )
            t2 = create_trigger(
                tx,
                owner_agent_id=agt_id,
                kind="timer",
                spec={"title": "Follow up"},
                next_fire_at="2026-12-01T13:00:00Z",
                clock=clock,
            )
            assert t1.next_fire_at is not None
            assert t2.status == "active"

            partial = list_triggers(tx, limit=1)
            assert len(partial.items) == 1
            assert partial.has_more is True
            assert partial.coverage_complete is False

            paused = pause_trigger(tx, trigger_id=t1.trigger_id, clock=clock)
            assert paused.status == "paused"
            resumed = resume_trigger(tx, trigger_id=t1.trigger_id, clock=clock)
            assert resumed.status == "active"

            tx.execute(
                "UPDATE triggers SET consecutive_failures = 5 WHERE trigger_id = ?;",
                (t2.trigger_id,),
            )
            assert (
                check_and_trip_circuit_breaker(
                    tx,
                    trigger_id=t2.trigger_id,
                    clock=clock,
                    max_failures=5,
                )
                is True
            )
            # Circuit breaker MUST persist a deduplicated open anomaly finding in the same tx!
            fnd = tx.fetchone(
                "SELECT kind, status FROM findings WHERE dedupe_key = ?;",
                (f"trigger_circuit_breaker:{t2.trigger_id}",),
            )
            assert fnd is not None
            assert fnd["kind"] == "anomaly"
            assert fnd["status"] == "open"

            # 1. Timer without future next_fire_at fails closed; paused agent cannot own triggers!
            with pytest.raises(ValidationError):
                create_trigger(
                    tx, owner_agent_id=agt_id, kind="timer", spec={"title": "No time"}, clock=clock
                )
            agt_paused = new_id("agent")
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, model_preference, "
                "policy_json, version, created_at, updated_at) "
                "VALUES (?, 'pbot', 'PBot', '', 'paused', 'm1', '{}', 1, ?, ?);",
                (agt_paused, now_iso, now_iso),
            )
            with pytest.raises(ConflictError):
                create_trigger(
                    tx,
                    owner_agent_id=agt_paused,
                    kind="cron",
                    spec={"cron": "0 * * * *", "timezone": "UTC"},
                    clock=clock,
                )

            # 2. Agent learning self-update checks acting_agent_id ownership + priority_lane == 3!
            agt_other = new_id("agent")
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, model_preference, "
                "policy_json, version, created_at, updated_at) "
                "VALUES (?, 'other', 'Other', '', 'active', 'm1', '{}', 1, ?, ?);",
                (agt_other, now_iso, now_iso),
            )
            t_learn = create_trigger(
                tx,
                owner_agent_id=agt_id,
                priority_lane=3,
                kind="cron",
                spec={"cron": "0 */6 * * *", "timezone": "UTC", "task_template": "learning"},
                clock=clock,
            )
            with pytest.raises(AuthorizationError):
                update_trigger(
                    tx,
                    trigger_id=t_learn.trigger_id,
                    expected_version=t_learn.version,
                    clock=clock,
                    pace_limits={"min_interval_seconds": 7200, "max_fires_per_day": 2},
                    agent_self_update=True,
                    acting_agent_id=agt_other,
                )
            # Non-owner operator cannot convert an ordinary trigger to task_template='learning'!
            with pytest.raises(AuthorizationError):
                update_trigger(
                    tx,
                    trigger_id=resumed.trigger_id,
                    expected_version=resumed.version,
                    clock=clock,
                    spec={"cron": "0 * * * *", "timezone": "UTC", "task_template": "learning"},
                    caller_role="operator",
                )

            # 3. Learning pre-check scopes task outcomes to owner_agent_id!
            other_task = new_id("task")
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, completed_at, version, "
                "created_at, updated_at) "
                "VALUES (?, 'OtherDone', '', 'done', 2, ?, 'task/o', ?, ?, 1, ?, ?);",
                (
                    other_task,
                    agt_other,
                    "a" * 40,
                    "2026-12-01T11:50:00.000000Z",
                    now_iso,
                    now_iso,
                ),
            )
            assert (
                has_new_learning_outcomes(
                    tx, trigger=t_learn, agent_model_preference="m1", clock=clock
                )
                is False
            )

            # 4. P3 anti-starvation counter persists across below-cutoff evaluation until reset!
            tx.execute(
                "UPDATE triggers SET spec_json = json_set(spec_json, "
                "'$.consecutive_deferred_days', 3) WHERE trigger_id = ?;",
                (t_learn.trigger_id,),
            )
            t_learn_def = get_trigger(tx, t_learn.trigger_id)
            lane1, defer1 = evaluate_p3_learning_lane_and_deferral(
                tx, trigger=t_learn_def, clock=clock
            )
            assert lane1 == 2
            assert defer1 is None
            # Second evaluation BEFORE claim STILL returns lane=2!
            lane2, _ = evaluate_p3_learning_lane_and_deferral(
                tx, trigger=get_trigger(tx, t_learn.trigger_id), clock=clock
            )
            assert lane2 == 2
            reset_learning_deferral_counter(tx, trigger_id=t_learn.trigger_id, clock=clock)
            assert get_trigger(tx, t_learn.trigger_id).spec["consecutive_deferred_days"] == 0

            # 5. While company is paused: pace narrowing succeeds; widening/spec edits fail!
            tx.execute("UPDATE company SET paused = 1 WHERE singleton = 1;")
            narrowed = update_trigger(
                tx,
                trigger_id=resumed.trigger_id,
                expected_version=resumed.version,
                clock=clock,
                pace_limits={"max_fires_per_day": 2, "min_interval_seconds": 3600},
                caller_role="operator",
            )
            assert narrowed.pace_limits["max_fires_per_day"] == 2
            with pytest.raises(ConflictError):
                update_trigger(
                    tx,
                    trigger_id=narrowed.trigger_id,
                    expected_version=narrowed.version,
                    clock=clock,
                    pace_limits={"max_fires_per_day": 10, "min_interval_seconds": 3600},
                    caller_role="operator",
                )
    finally:
        db.close()
