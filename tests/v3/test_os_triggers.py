"""Real-substrate contract tests for L2 `os/triggers.py`."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sourdough.boundary.db import CompanyDatabase
from sourdough.boundary.git_cli import GitWorkspace
from sourdough.boundary.secrets import LocalAesGcmSecretStore, SecretScrubber
from sourdough.kernel.clock import FixedClock, now_utc_str
from sourdough.kernel.ids import Uuid7IdGenerator
from sourdough.kernel.types import SandboxCommandResult
from sourdough.os.company import CompanyService
from sourdough.os.triggers import (
    TriggerEvaluator,
    compute_next_cron_utc,
    should_checkpoint_standard_tx,
    wake_ready_parents,
)

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Mapping, Sequence


class _StubSandbox:
    def __init__(self) -> None:
        self.calls = 0
        self.mode = "ok"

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
        trig_ov = svc.create_trigger(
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

        # 3. Precheck timeout trips 3-strike circuit breaker + opens dedup Finding.
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET status = 'done' WHERE trigger_id = ?", (tid_ov,))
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

        # 5. wake_ready_parents + should_checkpoint_standard_tx helpers.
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
        assert wake_ready_parents(svc, now_utc_str(clock)) == 1
    finally:
        db.close()
