"""Live ephemeral ITF Model-Based Conformance Tests for `work_queue.qnt`."""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import sys
from typing import TYPE_CHECKING, cast

import pytest
from scripts.verify_formal import get_target, trace_slot_names

from sourdough.company.company import (
    create_agent,
    get_company,
    init_company,
    pause_company,
    resume_company,
)
from sourdough.company.outbound import create_connector, upsert_secret
from sourdough.company.runtime import CompanyRuntime, row_to_work
from sourdough.company.scheduler import (
    _claim_next_work_for_run,
    recover_expired_leases,
    wake_due_waiting_work,
)
from sourdough.company.signals import ingest_external_signal
from sourdough.company.triggers import create_trigger, evaluate_due_triggers, update_trigger
from sourdough.company.work import (
    cancel_work_cascade,
    claim_open_work,
    create_work,
    wait_work,
    wake_dependent_works_tx,
)
from sourdough.domain.clock import FakeClock, format_utc
from sourdough.domain.errors import BudgetExceededError, UnauthorizedError
from sourdough.domain.ids import new_id
from sourdough.domain.types import AgentRecord, CompanyPolicy, WorkPriority
from tests.formal_mbt.itf_loader import (
    as_str_map,
    as_str_set,
    load_trace_states,
    make_mbt_runtime,
    verify_target_slots_present,
)

if TYPE_CHECKING:
    import pathlib

TARGET = get_target("work_queue")

_QUINT_TO_DB_STATUS: dict[str, str] = {
    "WOpen": "open",
    "WQueued": "queued",
    "WRunning": "running",
    "WWaiting": "waiting",
    "WBlocked": "blocked",
    "WDone": "done",
    "WNoOp": "no_op",
    "WFailed": "failed",
    "WCancelled": "cancelled",
}


def _prio(w: str) -> WorkPriority:
    return 1 if w == "w1" else (2 if w == "w2" else 3)


def _part(w: str) -> str:
    return "p2" if w == "w2" else "p1"


class _WorkQueueHarness:
    """Replays `work_queue.qnt` steps against live SQLite WAL Company OS services."""

    def __init__(self, rt: CompanyRuntime, clk: FakeClock) -> None:
        self.rt = rt
        self.clk = clk
        self.agents: dict[str, AgentRecord] = {}
        self.work_ids: dict[str, str] = {}
        self.run_ids: dict[str, str] = {}
        self.action_sent_at: str = ""
        self.sig_seq = 0
        self.skip_trigger_id = ""
        self.fail_trigger_id = ""

    async def setup(self) -> None:
        await init_company(
            self.rt,
            name="WorkQueue MBT",
            policy=CompanyPolicy(
                max_concurrent_runs=2,
                p1_reserved_slots=1,
                priority_aging_seconds=600,
                max_tree_cost_micros=2_000_000,
            ),
        )
        for slug in ("a1", "a2"):
            self.agents[slug] = create_agent(
                self.rt,
                slug=slug,
                name=slug.upper(),
                mandate="Execute",
                harness="scripted",
                model="scripted-v1",
                max_concurrent_runs=2,
            )
        upsert_secret(self.rt, slug="wh_hmac", scope="connector", plaintext="mbt-hmac-secret")
        create_connector(
            self.rt,
            slug="ext",
            kind="http",
            base_url="https://hooks.example.com",
            webhook_secret_slug="wh_hmac",
        )
        skip_trg = create_trigger(
            self.rt,
            kind="timer",
            agent_id=self.agents["a1"].agent_id,
            schedule_expr="60",
            precheck_cmd=[sys.executable, "-c", "import sys; sys.exit(1)"],
            work_template={"title": "Quiet skip timer", "instructions": "Check"},
        )
        fail_trg = create_trigger(
            self.rt,
            kind="timer",
            agent_id=self.agents["a1"].agent_id,
            schedule_expr="60",
            precheck_cmd=[sys.executable, "-c", "import sys; sys.exit(2)"],
            work_template={"title": "Failing timer", "instructions": "Check"},
        )
        self.skip_trigger_id = skip_trg.trigger_id
        self.fail_trigger_id = fail_trg.trigger_id
        update_trigger(self.rt, self.skip_trigger_id, enabled=False)
        update_trigger(self.rt, self.fail_trigger_id, enabled=False)

    def _signed_headers(self, raw: bytes) -> tuple[str, str]:
        ts = str(int(self.clk.now().timestamp()))
        mac = hmac.new(b"mbt-hmac-secret", f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
        return f"sha256={mac}", ts

    async def apply_step(self, st: dict[str, object]) -> None:
        op = cast("dict[str, str]", st["lastOp"])
        kind, target, actor = op["kind"], op["target"], op["actor"]
        if kind in {"post_open", "enqueue_assigned", "claim_open", "age_work"}:
            self._step_board(kind, target, actor, st)
        elif kind in {"dispatch", "p1_reserve_block", "outbound_action"}:
            self._step_dispatch(kind, target)
        elif kind in {"signal_arrive", "signal_dedup_drop", "signal_hmac_reject"}:
            self._step_signal(kind)
        elif kind in {"wait_signal_arrived", "wait_signal_sleep", "wait_deadline_expire"}:
            self._step_wait(kind)
        elif kind in {"post_dep_and_wait", "finish_work", "cancel_cascade"}:
            await self._step_dag(kind, target, st)
        elif kind in {"trigger_precheck", "accrue_tree_cost", "deny_tree_budget"}:
            await self._step_caps(kind, st)
        elif kind == "pause_company":
            await pause_company(self.rt, reason="MBT pause")
            self.run_ids.clear()
        elif kind == "resume_company":
            await resume_company(self.rt)
        elif kind == "crash_recover_leases":
            self.clk.advance(700.0)
            assert await recover_expired_leases(self.rt) >= 1
            self.run_ids.clear()

    def _step_board(self, kind: str, target: str, actor: str, st: dict[str, object]) -> None:
        paths = as_str_map(st["workPath"])
        if kind == "post_open":
            w = create_work(
                self.rt,
                title=target,
                instructions="Open work",
                origin="founder",
                trust_level="founder",
                partition_key=_part(target),
                priority=_prio(target),
                owned_paths=(f"company:{paths[target]}.txt",),
            )
            self.work_ids[target] = w.work_id
        elif kind == "enqueue_assigned":
            w = create_work(
                self.rt,
                title=target,
                instructions="Assigned work",
                origin="founder",
                trust_level="founder",
                agent_id=self.agents[actor].agent_id,
                partition_key=_part(target),
                priority=_prio(target),
                owned_paths=(f"company:{paths[target]}.txt",),
                max_tree_cost_micros=2_000_000 if target == "w2" else None,
            )
            self.work_ids[target] = w.work_id
        elif kind == "claim_open":
            claim_open_work(
                self.rt, work_id=self.work_ids[target], agent_id=self.agents[actor].agent_id
            )
        elif kind == "age_work":
            self.clk.advance(650.0)

    def _step_dispatch(self, kind: str, target: str) -> None:
        if kind == "dispatch":
            wid = self.work_ids[target]
            # Drive REAL `_claim_next_work_for_run`! Defer unrelated queued siblings briefly
            # so non-deterministic Quint pick matches deterministic scheduler tie-breaking.
            deferred: list[tuple[str, str]] = []
            future_iso = format_utc(self.clk.now() + dt.timedelta(seconds=60))
            with self.rt.db.write_tx() as tx:
                sibs = tx.fetchall(
                    "SELECT work_id, available_at FROM work "
                    "WHERE status = 'queued' AND work_id != ?",
                    (wid,),
                )
                for row in sibs:
                    deferred.append((str(row["work_id"]), str(row["available_at"])))
                    tx.execute(
                        "UPDATE work SET available_at = ? WHERE work_id = ?",
                        (future_iso, str(row["work_id"])),
                    )
            try:
                claimed = _claim_next_work_for_run(self.rt)
            finally:
                if deferred:
                    with self.rt.db.write_tx() as tx:
                        for sib_id, orig_avail in deferred:
                            tx.execute(
                                "UPDATE work SET available_at = ? WHERE work_id = ?",
                                (orig_avail, sib_id),
                            )
            assert claimed is not None, f"Scheduler refused eligible Quint dispatch for {target}"
            claimed_work, _, rid, _ = claimed
            assert claimed_work.work_id == wid
            self.run_ids[target] = rid
        elif kind == "p1_reserve_block":
            claimed = _claim_next_work_for_run(self.rt)
            assert claimed is None or claimed[0].priority == 1
        elif kind == "outbound_action":
            self.action_sent_at = self.rt.now_iso()
            self.clk.advance(1.0)

    def _step_signal(self, kind: str) -> None:
        if kind == "signal_arrive":
            self.sig_seq += 1
            ev_id = f"ev{self.sig_seq}"
            payload = {"n": self.sig_seq}
            raw = json.dumps(payload).encode("utf-8")
            sig_hdr, ts_hdr = self._signed_headers(raw)
            _, dup = ingest_external_signal(
                self.rt,
                connector_slug="ext",
                external_event_id=ev_id,
                correlation_key="corr_w1",
                raw_body=raw,
                payload=payload,
                signature_header=sig_hdr,
                timestamp_header=ts_hdr,
            )
            assert not dup
        elif kind == "signal_dedup_drop":
            payload = {"n": 1}
            raw = json.dumps(payload).encode("utf-8")
            sig_hdr, ts_hdr = self._signed_headers(raw)
            _, dup = ingest_external_signal(
                self.rt,
                connector_slug="ext",
                external_event_id="ev1",
                correlation_key="corr_w1",
                raw_body=raw,
                payload=payload,
                signature_header=sig_hdr,
                timestamp_header=ts_hdr,
            )
            assert dup
        elif kind == "signal_hmac_reject":
            raw = b'{"forged":true}'
            with pytest.raises(UnauthorizedError):
                ingest_external_signal(
                    self.rt,
                    connector_slug="ext",
                    external_event_id="ev_forged",
                    correlation_key="corr_w1",
                    raw_body=raw,
                    payload={"forged": True},
                    signature_header="sha256=deadbeef",
                    timestamp_header=str(int(self.clk.now().timestamp())),
                )

    def _step_wait(self, kind: str) -> None:
        if kind in {"wait_signal_arrived", "wait_signal_sleep"}:
            wake_at = format_utc(self.clk.now() + dt.timedelta(hours=1))
            status, _ = wait_work(
                self.rt,
                work_id=self.work_ids["w1"],
                run_id=self.run_ids["w1"],
                wake_at=wake_at,
                connector_slug="ext",
                correlation_key="corr_w1",
                since_at=self.action_sent_at,
            )
            if kind == "wait_signal_arrived":
                assert status == "signal_already_arrived"
            else:
                assert status == "waiting"
                self.run_ids.pop("w1", None)
        elif kind == "wait_deadline_expire":
            self.clk.advance(3700.0)
            assert wake_due_waiting_work(self.rt) >= 1

    async def _step_dag(self, kind: str, target: str, st: dict[str, object]) -> None:
        if kind == "post_dep_and_wait":
            paths = as_str_map(st["workPath"])
            w3 = create_work(
                self.rt,
                title="w3",
                instructions="Child dep",
                origin="agent",
                trust_level="internal_peer",
                parent_work_id=self.work_ids["w2"],
                partition_key=_part("w3"),
                priority=3,
                owned_paths=(f"company:{paths['w3']}.txt",),
            )
            self.work_ids["w3"] = w3.work_id
            wake_at = format_utc(self.clk.now() + dt.timedelta(hours=2))
            status, _ = wait_work(
                self.rt,
                work_id=self.work_ids["w2"],
                run_id=self.run_ids["w2"],
                wake_at=wake_at,
                wait_for_work_ids=(w3.work_id,),
            )
            assert status == "waiting"
            self.run_ids.pop("w2", None)
        elif kind == "finish_work":
            exp_st = _QUINT_TO_DB_STATUS[as_str_map(st["workStatus"])[target]]
            now = self.rt.now_iso()
            wid = self.work_ids[target]
            with self.rt.db.write_tx() as tx:
                tx.execute(
                    "UPDATE work SET status = ?, lease_until = NULL, completed_at = ?, "
                    "updated_at = ? WHERE work_id = ?",
                    (exp_st, now, now, wid),
                )
                tx.execute(
                    "UPDATE runs SET status = 'completed', finished_at = ? "
                    "WHERE work_id = ? AND status = 'running'",
                    (now, wid),
                )
                wake_dependent_works_tx(
                    self.rt, tx, finished_work_ids=(wid,), terminal_status=exp_st
                )
            self.run_ids.pop(target, None)
        elif kind == "cancel_cascade":
            await cancel_work_cascade(self.rt, work_id=self.work_ids["w2"], reason="MBT cancel")
            self.run_ids.pop("w2", None)
            self.run_ids.pop("w3", None)

    async def _step_caps(self, kind: str, st: dict[str, object]) -> None:
        if kind == "trigger_precheck":
            tripped = bool(st["triggerTripped"])
            fails = int(str(st["triggerFailures"]))
            if fails == 0:
                # Exercise REAL exit-1 quiet skip at $0 (0 work created, 0 failure increment)
                update_trigger(self.rt, self.skip_trigger_id, enabled=True)
                self.clk.advance(120.0)
                before_row = self.rt.db.fetchone("SELECT COUNT(*) AS c FROM work")
                assert before_row is not None
                created = await evaluate_due_triggers(self.rt)
                after_row = self.rt.db.fetchone("SELECT COUNT(*) AS c FROM work")
                assert after_row is not None
                assert created == 0
                assert int(after_row["c"]) == int(before_row["c"])
                skip_row = self.rt.db.fetchone(
                    "SELECT consecutive_failures, enabled FROM triggers WHERE trigger_id = ?",
                    (self.skip_trigger_id,),
                )
                assert skip_row is not None
                assert int(skip_row["consecutive_failures"]) == 0
                assert int(skip_row["enabled"]) == 1
                update_trigger(self.rt, self.skip_trigger_id, enabled=False)
            else:
                row_en = self.rt.db.fetchone(
                    "SELECT enabled FROM triggers WHERE trigger_id = ?", (self.fail_trigger_id,)
                )
                if row_en is not None and int(row_en["enabled"]) == 0:
                    update_trigger(self.rt, self.fail_trigger_id, enabled=True)
                self.clk.advance(120.0)
                await evaluate_due_triggers(self.rt)
                if tripped:
                    # Production trips after 3 consecutive failures (Quint model cap=2 -> 1 more)
                    self.clk.advance(120.0)
                    await evaluate_due_triggers(self.rt)
                    row = self.rt.db.fetchone(
                        "SELECT enabled, consecutive_failures FROM triggers WHERE trigger_id = ?",
                        (self.fail_trigger_id,),
                    )
                    assert row is not None
                    assert int(row["enabled"]) == 0
                    assert int(row["consecutive_failures"]) >= 3
        elif kind == "accrue_tree_cost":
            rid = new_id("run")
            with self.rt.db.write_tx() as tx:
                tx.execute(
                    """
                    INSERT INTO runs
                      (run_id, work_id, agent_id, mode, harness, model, status,
                       trace_id, cost_micros, cost_basis, started_at, finished_at)
                    VALUES (?, ?, ?, 'execute', 'scripted', 'scripted-v1', 'completed', ?,
                            1000000, 'exact_proxy', ?, ?)
                    """,
                    (
                        rid,
                        self.work_ids["w2"],
                        self.agents["a1"].agent_id,
                        "0" * 32,
                        self.rt.now_iso(),
                        self.rt.now_iso(),
                    ),
                )
        elif kind == "deny_tree_budget":
            with pytest.raises(BudgetExceededError):
                create_work(
                    self.rt,
                    title="Over budget child",
                    instructions="Denied",
                    origin="agent",
                    trust_level="internal_peer",
                    parent_work_id=self.work_ids["w2"],
                )

    def assert_parity(self, st: dict[str, object]) -> None:
        assert get_company(self.rt).status == str(st["companyStatus"])
        exp_status = as_str_map(st["workStatus"])
        for w_key, wid in self.work_ids.items():
            row = self.rt.db.fetchone("SELECT * FROM work WHERE work_id = ?", (wid,))
            assert row is not None
            actual = row_to_work(dict(row))
            assert actual.status == _QUINT_TO_DB_STATUS[exp_status[w_key]]
        sig_rows = self.rt.db.fetchall("SELECT external_event_id FROM external_signals")
        db_sigs = {str(r["external_event_id"]) for r in sig_rows}
        assert db_sigs == as_str_set(st["seenExternalEventIds"])


@pytest.mark.formal_mbt
def test_work_queue_all_trace_slots_exported() -> None:
    """Confirm every random + milestone ITF trace was freshly exported by Quint."""
    verify_target_slots_present(TARGET.name)


@pytest.mark.formal_mbt
@pytest.mark.asyncio
@pytest.mark.parametrize("slot", trace_slot_names(TARGET))
async def test_work_queue_itf_conformance(slot: str, tmp_path: pathlib.Path) -> None:
    """Replay Quint `work_queue.qnt` trace step-by-step against live SQLite Company OS."""
    states = load_trace_states(TARGET.name, slot)
    rt, clk = make_mbt_runtime(tmp_path)
    try:
        harness = _WorkQueueHarness(rt, clk)
        await harness.setup()
        for st in states[1:]:
            await harness.apply_step(st)
            harness.assert_parity(st)
    finally:
        rt.db.close()
