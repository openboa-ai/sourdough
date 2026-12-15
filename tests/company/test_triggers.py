"""Real-substrate contract tests for L2 `company/triggers.py`."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal

import pytest

from sourdough.company.company import CompanyService
from sourdough.company.session_ops import should_checkpoint_standard_tx
from sourdough.company.tasks import has_required_finding_tx, wake_ready_parents
from sourdough.company.triggers import TriggerEvaluator, compute_next_cron_utc, create_trigger
from sourdough.company.validators import validate_cron_min_interval
from sourdough.domain.clock import FixedClock, now_utc_str
from sourdough.domain.errors import ValidationError
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.domain.policy import canonical_ascii_host
from sourdough.domain.types import SandboxCommandResult
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Mapping, Sequence


class _StubSandbox:
    def __init__(self) -> None:
        self.calls = 0
        self.mode = "ok"
        self.entered: asyncio.Event | None = None

    @property
    def is_oci(self) -> bool:
        return False

    def prepare_worker_launch(
        self,
        *,
        session_id: str,
        work_dir: pathlib.Path,
        command: Sequence[str],
        worker_env: Mapping[str, str],
        writable: bool,
        internal_network: str = "none",
        extra_ro_mounts: Sequence[tuple[pathlib.Path, str]] = (),
        extra_rw_paths: Sequence[pathlib.Path] = (),
    ) -> tuple[list[str], dict[str, str], str | None]:
        _ = (session_id, work_dir, writable, internal_network, extra_ro_mounts, extra_rw_paths)
        return list(command), dict(worker_env), None

    async def kill_worker(self, sandbox_id: str) -> None:
        _ = sandbox_id

    async def verify_network(self, internal_network: str) -> None:
        _ = internal_network

    async def run_airgapped_command(
        self,
        *,
        work_dir: pathlib.Path,
        command: Sequence[str],
        timeout_seconds: int,
        env: Mapping[str, str] | None = None,
    ) -> SandboxCommandResult:
        _ = (work_dir, command, timeout_seconds, env)
        self.calls += 1
        if self.entered is not None:
            self.entered.set()
        if self.mode == "sleep":
            await asyncio.sleep(5)
            return SandboxCommandResult(0, "", "", 1, False)
        if self.mode == "timeout":
            return SandboxCommandResult(-9, "", "timed out", 1, True)
        if self.mode == "skip":
            return SandboxCommandResult(1, "", "nothing to do", 1, False)
        return SandboxCommandResult(0, "ready", "", 1, False)

    async def reap_orphans(self) -> int:
        return 0


def test_compute_next_cron_utc_calendar_aware() -> None:
    t0 = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)
    assert compute_next_cron_utc("0 23 * * 1", t0) == datetime(2026, 6, 1, 23, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 6, 1, 23, 0, 0, tzinfo=UTC)
    assert compute_next_cron_utc("0 23 * * 1", t1) == datetime(2026, 6, 8, 23, 0, 0, tzinfo=UTC)


async def test_trigger_evaluator_pagination_overlap_circuit_breaker_and_pause(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC))
    ids = Uuid7IdGenerator(clock)
    db = CompanyDatabase(tmp_path)
    try:
        ws = GitWorkspace(tmp_path)
        vault = LocalAesGcmSecretStore(tmp_path)
        svc = CompanyService(
            db=db, git_ws=ws, secret_store=vault, scrubber=SecretScrubber(), clock=clock, ids=ids
        )
        await svc.init_company(name="Trig Co", charter_md="# Trig Co\n")
        ag = svc.create_agent(slug="lead", name="Lead", harness="scripted", model="test-model")
        aid = str(ag["agent_id"])
        sb = _StubSandbox()
        ev = TriggerEvaluator(company=svc, sandbox=sb)
        now = now_utc_str(clock)

        # 1. >50 due triggers paginated cleanly; bool priority does NOT escalate to P1.
        with db.write_tx() as tx:
            for i in range(55):
                tx.execute(
                    "INSERT INTO triggers (trigger_id, agent_id, kind, schedule_expr, "
                    "task_template_json, enabled, next_fire_at, consecutive_failures, created_at, "
                    "updated_at) VALUES (?, ?, 'timer', ?, ?, 1, ?, 0, ?, ?)",
                    (
                        f"trg_p_{i:03d}",
                        aid,
                        now,
                        json.dumps({"title": f"T{i}", "priority": True}),
                        now,
                        now,
                        now,
                    ),
                )
        assert await ev.tick() == 55
        with db.read_tx() as rtx:
            t0 = rtx.fetchone("SELECT priority FROM tasks WHERE trigger_id = 'trg_p_000'")
            tr_last = rtx.fetchone("SELECT enabled FROM triggers WHERE trigger_id = 'trg_p_054'")
        assert t0 is not None
        assert t0["priority"] == 3
        assert tr_last is not None
        assert tr_last["enabled"] == 0

        # 2. Overlap skip bypasses precheck completely (0 sandbox calls!) and doesn't trip breaker.
        trig_ov = create_trigger(
            svc,
            agent_id=aid,
            kind="cron",
            schedule_expr="*/15 * * * *",
            task_template={"title": "Periodic", "instructions": "Run"},
            next_fire_at="2026-06-01T10:15:00.000000Z",
            precheck_cmd=[sys.executable, "-c", "pass"],
        )
        tid_ov = str(trig_ov["trigger_id"])
        clock.advance(timedelta(minutes=16))
        assert await ev.tick() == 1
        assert sb.calls == 1
        clock.advance(timedelta(minutes=16))
        assert await ev.tick() == 0
        assert sb.calls == 1  # Precheck skipped due to open task overlap!

        # 3. Non-error precheck ('skip') resets consecutive_failures streak before 3-strike breaker.
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET status = 'done' WHERE trigger_id = ?", (tid_ov,))
        sb.mode = "timeout"
        for _ in range(2):
            clock.advance(timedelta(minutes=16))
            assert await ev.tick() == 0
        sb.mode = "skip"
        clock.advance(timedelta(minutes=16))
        assert await ev.tick() == 0
        with db.read_tx() as rtx:
            reset_row = rtx.fetchone(
                "SELECT enabled, consecutive_failures FROM triggers WHERE trigger_id = ?", (tid_ov,)
            )
        assert reset_row is not None
        assert reset_row["enabled"] == 1
        assert reset_row["consecutive_failures"] == 0

        sb.mode = "timeout"
        for _ in range(3):
            clock.advance(timedelta(minutes=16))
            assert await ev.tick() == 0
        with db.read_tx() as rtx:
            cb_row = rtx.fetchone(
                "SELECT enabled, consecutive_failures FROM triggers WHERE trigger_id = ?", (tid_ov,)
            )
            cb_find = rtx.fetchone(
                "SELECT finding_id FROM findings WHERE dedup_key = ?",
                (f"trigger_circuit:{tid_ov}",),
            )
        assert cb_row is not None
        assert cb_row["enabled"] == 0
        assert cb_row["consecutive_failures"] == 3
        assert cb_find is not None

        # 4. cancel_all_prechecks cancels in-flight precheck cleanly without killing caller loop.
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE triggers SET enabled = 1, consecutive_failures = 0, next_fire_at = ? "
                "WHERE trigger_id = ?",
                (now_utc_str(clock), tid_ov),
            )
        sb.mode = "sleep"
        tick_task = asyncio.create_task(ev.tick())
        await asyncio.sleep(0.05)
        await ev.cancel_all_prechecks()
        assert await tick_task == 0

        # 5. wake_ready_parents, should_checkpoint_standard_tx & paginated has_required_finding_tx.
        base = ws.main_sha()
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "base_sha, status, created_at, updated_at) VALUES "
                "('tsk_parent', ?, 'standard', 2, 0, 'P', 'I', ?, 'waiting_children', ?, ?), "
                "('tsk_dec_blk', ?, 'standard', 2, 0, 'D', 'I', ?, 'blocked_proposal', ?, ?)",
                (aid, base, now, now, aid, base, now, now),
            )
            assert should_checkpoint_standard_tx(tx, "tsk_dec_blk", "blocked_proposal") is True
            tx.execute(
                "INSERT INTO tasks (task_id, parent_task_id, agent_id, mode, priority, depth, "
                "title, instructions, target_sha, base_sha, status, created_at, updated_at) VALUES "
                "('tsk_rev_pg', 'tsk_parent', ?, 'review', 2, 1, 'R', 'I', ?, ?, 'running', ?, ?)",
                (aid, base, base, now, now),
            )
            tx.execute(
                "INSERT INTO findings (finding_id, task_id, agent_id, severity, title, summary, "
                "evidence_json, status, created_at, updated_at) VALUES "
                "('fnd_000', 'tsk_rev_pg', ?, 'info', 'Verdict', 'ok', ?, 'open', "
                "'2026-06-01T00:00:00.000000Z', '2026-06-01T00:00:00.000000Z')",
                (aid, json.dumps({"reviewed_sha": base, "outcome": "approved"})),
            )
            for idx in range(105):
                ts = f"2026-06-01T01:{idx // 60:02d}:{idx % 60:02d}.000000Z"
                tx.execute(
                    "INSERT INTO findings (finding_id, task_id, agent_id, severity, title, "
                    "summary, evidence_json, status, created_at, updated_at) VALUES "
                    "(?, 'tsk_rev_pg', ?, 'info', 'Note', 'note', '{}', 'open', ?, ?)",
                    (f"fnd_n_{idx:03d}", aid, ts, ts),
                )
            found = has_required_finding_tx(
                tx, task_id="tsk_rev_pg", agent_id=aid, mode="review", target_sha=base
            )
            assert found is not None
            assert found["finding_id"] == "fnd_000"
            tx.execute("UPDATE tasks SET status = 'done' WHERE task_id = 'tsk_rev_pg'")
        assert wake_ready_parents(svc, now_utc_str(clock)) == 1

        # 6. Cancellation during prepare_worker_clone waits for clone thread and removes orphan dir.
        created_clones: list[pathlib.Path] = []
        orig_prep = ws.prepare_worker_clone

        def _slow_clone(
            session_id: str,
            *,
            mode: Literal["standard", "review", "blind_research"] = "standard",
            ref_sha: str | None = None,
        ) -> pathlib.Path:
            time.sleep(0.15)
            path = orig_prep(session_id, mode=mode, ref_sha=ref_sha)
            created_clones.append(path)
            return path

        monkeypatch.setattr(ws, "prepare_worker_clone", _slow_clone)
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE triggers SET enabled = 1, next_fire_at = ? WHERE trigger_id = ?",
                (now_utc_str(clock), tid_ov),
            )
        sb.mode = "ok"
        t_cancel = asyncio.create_task(ev.tick())
        await asyncio.sleep(0.03)
        await ev.cancel_all_prechecks()
        assert await t_cancel == 0
        assert len(created_clones) == 1
        assert not created_clones[0].exists()

        # 7. Pausing mid-page stops evaluating subsequent triggers (no 2nd precheck launched).
        monkeypatch.setattr(ws, "prepare_worker_clone", orig_prep)
        trig_2 = create_trigger(
            svc,
            agent_id=aid,
            kind="cron",
            schedule_expr="*/15 * * * *",
            task_template={"title": "Periodic 2", "instructions": "Run 2"},
            next_fire_at=now_utc_str(clock),
            precheck_cmd=[sys.executable, "-c", "pass"],
        )
        _ = trig_2
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE triggers SET enabled = 1, next_fire_at = ? WHERE trigger_id = ?",
                (now_utc_str(clock), tid_ov),
            )
        calls_before = sb.calls
        sb.mode = "sleep"
        sb.entered = asyncio.Event()
        t_page = asyncio.create_task(ev.tick())
        await asyncio.wait_for(sb.entered.wait(), timeout=5.0)
        await svc.pause_company(reason="stop page")
        await ev.cancel_all_prechecks()
        assert await t_page == 0
        assert sb.calls == calls_before + 1

        # 8. Blind-research trigger enqueues task with NULL base_sha.
        await svc.resume_company()
        with db.write_tx() as tx:
            tx.execute("UPDATE triggers SET enabled = 0")
        trig_blind = create_trigger(
            svc,
            agent_id=aid,
            kind="timer",
            schedule_expr="2026-06-02T12:00:00.000000Z",
            task_template={
                "title": "Blind Trigger",
                "instructions": "Research cleanly",
                "mode": "blind_research",
            },
            next_fire_at="2026-06-02T12:00:00.000000Z",
        )
        clock.set(datetime(2026, 6, 2, 12, 1, 0, tzinfo=UTC))
        main_sha_calls = 0
        orig_main_sha = ws.main_sha

        def _counting_main_sha() -> str:
            nonlocal main_sha_calls
            main_sha_calls += 1
            return orig_main_sha()

        monkeypatch.setattr(ws, "main_sha", _counting_main_sha)
        assert await ev.tick() == 1
        assert main_sha_calls == 0
        with db.read_tx() as rtx:
            bt = rtx.fetchone(
                "SELECT mode, base_sha FROM tasks WHERE trigger_id = ?",
                (str(trig_blind["trigger_id"]),),
            )
        assert bt is not None
        assert bt["mode"] == "blind_research"
        assert bt["base_sha"] is None
    finally:
        db.close()


def test_cron_min_interval_and_canonical_host_edge_cases() -> None:
    # Regression: cross-midnight 60s gap hidden past 2,000 samples must be rejected.
    with pytest.raises(ValidationError) as exc_info:
        validate_cron_min_interval("0-50/5,59 0-20/2,23 15 * 1,3,5", 300)
    assert exc_info.value.code == "trigger_interval_too_short"
    # Regression: 28-year Gregorian cron (2044 -> 2072) must succeed.
    validate_cron_min_interval("0 0 * 2 MON#5", 300)

    assert canonical_ascii_host("[0:0:0:0:0:0:0:1]") == "::1"
    for bad in ("fe80::1%eth0", "api.example.com..", "bad_host/path", "host\\x"):
        with pytest.raises(ValidationError):
            canonical_ascii_host(bad)


async def test_corrupt_trigger_trips_circuit_without_starving_later_triggers(
    tmp_path: pathlib.Path,
) -> None:
    clock = FixedClock(datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC))
    events: list[tuple[str, dict[str, object]]] = []
    db = CompanyDatabase(tmp_path)
    try:
        ws = GitWorkspace(tmp_path)
        svc = CompanyService(
            db=db,
            git_ws=ws,
            secret_store=LocalAesGcmSecretStore(tmp_path),
            scrubber=SecretScrubber(),
            clock=clock,
            ids=Uuid7IdGenerator(clock),
            on_event=lambda et, payload: events.append((et, payload)),
        )
        await svc.init_company(name="TrgDbErrCo", charter_md="# Charter\n")
        ag = svc.create_agent(slug="a1", name="A1", harness="scripted", model="m1")
        aid = str(ag["agent_id"])
        t_bad = create_trigger(
            svc,
            agent_id=aid,
            kind="timer",
            schedule_expr="2026-06-01T12:10:00.000000Z",
            task_template={"title": "Will corrupt", "instructions": "Bad"},
            next_fire_at="2026-06-01T12:10:00.000000Z",
        )
        t_good = create_trigger(
            svc,
            agent_id=aid,
            kind="timer",
            schedule_expr="2026-06-01T12:11:00.000000Z",
            task_template={"title": "Healthy trigger", "instructions": "Run"},
            next_fire_at="2026-06-01T12:11:00.000000Z",
        )
        bad_id, good_id = str(t_bad["trigger_id"]), str(t_good["trigger_id"])
        # Corrupt the first trigger row to blank title directly in SQLite.
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE triggers SET task_template_json = ? WHERE trigger_id = ?",
                ('{"title": "   ", "instructions": "bad"}', bad_id),
            )
        clock.set(datetime(2026, 6, 1, 12, 15, 0, tzinfo=UTC))
        ev = TriggerEvaluator(company=svc, sandbox=_StubSandbox())
        fired = await ev.tick()
        assert fired == 1
        assert any(et == "task.created" and p.get("trigger_id") == good_id for et, p in events)
        with db.read_tx() as tx:
            bad_row = tx.fetchone(
                "SELECT consecutive_failures FROM triggers WHERE trigger_id = ?", (bad_id,)
            )
        assert bad_row is not None
        assert int(str(bad_row["consecutive_failures"])) == 1
    finally:
        db.close()
