"""Exercise durable event admission without running a model turn."""

from __future__ import annotations

import contextlib
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from sourdough.company.event_triggers import retain_event
from sourdough.company.merge_gate import MergeGateService
from sourdough.company.monitor import CompanyEventBus, CompanyNodeSupervisor
from sourdough.company.task_control import cancel_task_coordinated
from sourdough.company.triggers import create_trigger, get_trigger, pause_trigger, resume_trigger
from sourdough.foundation.clock import format_utc
from sourdough.foundation.errors import RateLimitError
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.security.gateway import create_connector
from sourdough.security.idempotency import insert_idempotency_key_once
from sourdough.security.secrets import SecretService
from tests.unit.test_company_use_cases_monitor import _bootstrap, _StubRunner

if TYPE_CHECKING:
    from pathlib import Path

    from sourdough.foundation.clock import Clock
    from sourdough.foundation.config import RuntimeConfig
    from sourdough.platform.db.runtime import SqlWriteHandle


def _event_triggers(tx: SqlWriteHandle, owner: str, clock: Clock) -> tuple[str, str]:
    channel = create_connector(tx, slug="orders", kind="channel", config={}, clock=clock)

    def _create(title: str) -> str:
        return create_trigger(
            tx,
            owner_agent_id=owner,
            kind="event",
            connector_id=channel.connector_id,
            spec={"title": title},
            pace_limits={"min_interval_seconds": 60},
            clock=clock,
        ).trigger_id

    return _create("Check inventory"), _create("Plan delivery")


async def test_pending_events_obey_capacity_pause_and_pacing_across_restart(tmp_path: Path) -> None:
    """A free slot admits one owner per trigger, including after an interrupted first task."""
    cid, clock, cfg, db, git, blobs, vault, _, sandbox, owner, _, agent = _bootstrap(tmp_path)
    scrubber = SecretScrubber()

    def _supervisor(store: CompanyDatabase, config: RuntimeConfig) -> CompanyNodeSupervisor:
        return CompanyNodeSupervisor(
            company_id=cid,
            db=store,
            git=git,
            blob_store=blobs,
            sandbox=sandbox,
            secret_service=SecretService(company_id=cid, db=store, secret_store=vault, clock=clock),
            merge_gate=MergeGateService(
                company_id=cid,
                db=store,
                git=git,
                sandbox=sandbox,
                config=config,
                clock=clock,
                scrubber=scrubber,
            ),
            runner=_StubRunner(),
            event_bus=CompanyEventBus(scrubber=scrubber),
            config=config,
            clock=clock,
        )

    with contextlib.closing(db):
        supervisor = _supervisor(db, cfg.model_copy(update={"max_active_tasks_per_company": 1}))
        with db.write_tx() as tx:
            first, second = _event_triggers(tx, agent, clock)
            for trigger_id in (first, second):
                retain_event(
                    tx,
                    trigger_id=trigger_id,
                    source="orders",
                    body="Order A",
                    clock=clock,
                    config=cfg,
                    scrubber=scrubber,
                )
        assert (await supervisor.tick(run_claimed=False)).fired_triggers == 1
        assert (await supervisor.tick(run_claimed=False)).fired_triggers == 0
        with db.write_tx() as tx:
            row = tx.fetchone("SELECT trigger_id, task_id FROM tasks LIMIT 1;")
            assert row is not None
            active = str(row["trigger_id"])
            queued = second if active == first else first
            assert get_trigger(tx, queued).fires_today == 0
            pause_trigger(tx, trigger_id=queued, clock=clock)
        cancel_task_coordinated(
            db,
            company_id=cid,
            git=git,
            task_id=str(row["task_id"]),
            actor_type="member",
            actor_id=owner.member.member_id,
            trace_id="trc_cancel",
            clock=clock,
        )

    with contextlib.closing(CompanyDatabase(db.company_dir)) as reopened:
        supervisor = _supervisor(reopened, cfg)
        clock.advance(timedelta(seconds=59))
        assert (await supervisor.tick(run_claimed=False)).fired_triggers == 0
        clock.advance(timedelta(seconds=1))
        assert (await supervisor.tick(run_claimed=False)).fired_triggers == 1
        with reopened.write_tx() as tx:
            assert get_trigger(tx, active).fires_today == 2
            assert get_trigger(tx, queued).fires_today == 0
            resume_trigger(tx, trigger_id=queued, clock=clock)
        assert (await supervisor.tick(run_claimed=False)).fired_triggers == 1
        clock.advance(timedelta(minutes=1))
        assert (await supervisor.tick(run_claimed=False)).fired_triggers == 0
        with reopened.read_conn() as reader:
            owners = reader.fetch_bounded(
                "SELECT trigger_id FROM tasks WHERE status NOT IN ('done','cancelled');",
                max_rows=2,
            )
            assert owners.coverage_complete
            assert {item["trigger_id"] for item in owners.items} == {first, second}
            assert reader.fetchone(
                "SELECT COUNT(*) AS total, COUNT(delivered_task_id) AS seen FROM trigger_inputs;"
            ) == {"total": 2, "seen": 0}


def test_backpressure_rolls_back_partial_delivery_and_deduplication(tmp_path: Path) -> None:
    """A delivery matching two triggers must remain retryable if only one slot is free."""
    _, clock, cfg, db, *_, agent = _bootstrap(tmp_path)
    with contextlib.closing(db):
        with db.write_tx() as tx:
            triggers = _event_triggers(tx, agent, clock)
            tx.execute(
                "WITH RECURSIVE batch(n) AS "
                "(SELECT 1 UNION ALL SELECT n + 1 FROM batch WHERE n < 255) "
                "INSERT INTO trigger_inputs(trigger_id, source, received_at, body) "
                "SELECT ?, 'orders', ?, 'queued' FROM batch;",
                (triggers[0], format_utc(clock.now_utc())),
            )

        admitted: list[str] = []

        def _deliver() -> None:
            with db.write_tx() as tx:
                assert insert_idempotency_key_once(
                    tx, scope_kind="webhook", dedupe_key="batch", ttl_seconds=86_400, clock=clock
                )
                for trigger_id in triggers:
                    retain_event(
                        tx,
                        trigger_id=trigger_id,
                        source="orders",
                        body="new",
                        clock=clock,
                        config=cfg,
                        scrubber=SecretScrubber(),
                    )
                    admitted.append(trigger_id)

        with pytest.raises(RateLimitError) as error:
            _deliver()
        assert error.value.code == "event_backlog_full"
        assert admitted == [triggers[0]]
        with db.read_conn() as reader:
            assert reader.fetchone("SELECT COUNT(*) AS n FROM trigger_inputs;") == {"n": 255}
            key = reader.fetchone(
                "SELECT 1 FROM idempotency_keys WHERE scope_kind='webhook' AND dedupe_key='batch';"
            )
            assert key is None


def test_connector_and_retained_quotas_prevent_starvation_and_reap_terminal_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One noisy connector cannot starve peers, and terminal delivered history is reaped."""
    from sourdough.runtime import trigger_inputs

    _, clock, cfg, db, *_, agent = _bootstrap(tmp_path)
    now_iso = format_utc(clock.now_utc())
    with contextlib.closing(db):
        with db.write_tx() as tx:
            noisy = create_connector(tx, slug="noisy", kind="channel", config={}, clock=clock)
            healthy = create_connector(tx, slug="healthy", kind="channel", config={}, clock=clock)
            noisy_trg = create_trigger(
                tx,
                owner_agent_id=agent,
                kind="event",
                connector_id=noisy.connector_id,
                spec={"title": "Noisy"},
                clock=clock,
            ).trigger_id
            healthy_trg = create_trigger(
                tx,
                owner_agent_id=agent,
                kind="event",
                connector_id=healthy.connector_id,
                spec={"title": "Healthy"},
                clock=clock,
            ).trigger_id
            # Saturate noisy source's 4 MiB partition with 4 x 1 MiB pending bodies.
            big = "x" * (1024 * 1024)
            for _ in range(4):
                retain_event(
                    tx,
                    trigger_id=noisy_trg,
                    source="noisy",
                    body=big,
                    clock=clock,
                    config=cfg,
                    scrubber=SecretScrubber(),
                )
            with pytest.raises(RateLimitError) as denied:
                retain_event(
                    tx,
                    trigger_id=noisy_trg,
                    source="noisy",
                    body="overflow",
                    clock=clock,
                    config=cfg,
                    scrubber=SecretScrubber(),
                )
            assert denied.value.code == "event_backlog_full"
            # Healthy connector retains its own partition cleanly despite noisy saturation.
            retain_event(
                tx,
                trigger_id=healthy_trg,
                source="healthy",
                body="important",
                clock=clock,
                config=cfg,
                scrubber=SecretScrubber(),
            )
            # Reap terminal delivered rows when total retained storage reaches cap.
            tx.execute(
                "INSERT INTO tasks (task_id, trigger_id, owner_agent_id, title, git_branch, "
                "status, created_at, updated_at, completed_at) "
                "VALUES ('tsk_done_1', ?, ?, 'Done', 'task/tsk_done_1', 'done', ?, ?, ?);",
                (healthy_trg, agent, now_iso, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, trigger_id, owner_agent_id, title, git_branch, "
                "status, created_at, updated_at) "
                "VALUES ('tsk_live_1', ?, ?, 'Live', 'task/tsk_live_1', 'running', ?, ?);",
                (healthy_trg, agent, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO trigger_inputs (trigger_id, source, received_at, body, "
                "delivered_task_id) VALUES (?, 'healthy', ?, ?, 'tsk_done_1');",
                (healthy_trg, now_iso, "d" * 4096),
            )
            tx.execute(
                "INSERT INTO trigger_inputs (trigger_id, source, received_at, body, "
                "delivered_task_id) VALUES (?, 'healthy', ?, ?, 'tsk_live_1');",
                (healthy_trg, now_iso, "a" * 4096),
            )

        with monkeypatch.context() as patch:
            patch.setattr(trigger_inputs, "_MAX_RETAINED_BYTES", 4 * 1024 * 1024 + 5000)
            with db.write_tx() as tx:
                retain_event(
                    tx,
                    trigger_id=healthy_trg,
                    source="healthy",
                    body="r" * 500,
                    clock=clock,
                    config=cfg,
                    scrubber=SecretScrubber(),
                )
            with db.read_conn() as ro:
                assert ro.fetchone(
                    "SELECT COUNT(*) AS n FROM trigger_inputs "
                    "WHERE delivered_task_id = 'tsk_done_1';"
                ) == {"n": 0}
                assert ro.fetchone(
                    "SELECT COUNT(*) AS n FROM trigger_inputs "
                    "WHERE delivered_task_id = 'tsk_live_1';"
                ) == {"n": 1}
            with pytest.raises(RateLimitError) as full, db.write_tx() as tx:
                retain_event(
                    tx,
                    trigger_id=healthy_trg,
                    source="healthy",
                    body="z" * 1024,
                    clock=clock,
                    config=cfg,
                    scrubber=SecretScrubber(),
                )
            assert full.value.code == "event_storage_full"
