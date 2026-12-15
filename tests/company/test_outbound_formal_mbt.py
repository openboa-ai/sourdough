"""Live Model-Based Conformance Tests replaying Quint ITF traces against OutboundExecutor."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

import pytest
from scripts.verify_formal import (
    TRACES_ENV_VAR,
    export_target_traces,
    get_target,
    trace_slot_names,
)

from sourdough.company.company import CompanyService
from sourdough.company.connectors import ConnectorRegistry
from sourdough.company.merge_gate import MergeGate
from sourdough.company.outbound import OutboundExecutor
from sourdough.company.proposals import ProposalService
from sourdough.domain.clock import FixedClock, now_utc_str
from sourdough.domain.errors import ConflictError
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.egress import OutboundGateway, OutboundResponse
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber
from tests.sandbox_helpers import LocalSubprocessSandbox

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from scripts.verify_formal import QuintTarget

    from sourdough.company.proposals import ReconcileOutcome

pytestmark = pytest.mark.formal_mbt

TARGET: Final[QuintTarget] = get_target("outbound_gateway")
TRACE_SLOTS: Final[tuple[str, ...]] = trace_slot_names(TARGET)
MICRO_UNIT: Final[int] = 1_000_000
ACTION_COSTS: Final[tuple[tuple[str, int], ...]] = (("a1", 2 * MICRO_UNIT), ("a2", 3 * MICRO_UNIT))
MONTH_KEYS: Final[tuple[tuple[str, str], ...]] = (("m1", "2026-06"), ("m2", "2026-07"))
STATUS_TAGS: Final[tuple[tuple[str, str], ...]] = (
    ("SNone", "none"),
    ("SHeld", "held"),
    ("SExecuting", "executing"),
    ("SSucceeded", "succeeded"),
    ("SFailed", "failed"),
    ("SUnknown", "unknown"),
    ("SReconciled", "reconciled"),
    ("SCancelled", "cancelled"),
)


def _itf_map(raw: object) -> dict[str, object]:
    assert isinstance(raw, dict)
    pairs = raw["#map"]
    assert isinstance(pairs, list)
    return {str(k): v for k, v in pairs}


def _itf_int(raw: object) -> int:
    if isinstance(raw, dict) and "#bigint" in raw:
        return int(str(raw["#bigint"]))
    assert isinstance(raw, int)
    return raw


def _itf_status(raw: object) -> str:
    assert isinstance(raw, dict)
    tag = str(raw["tag"])
    mapping = dict(STATUS_TAGS)
    return mapping[tag]


class _ControllableGateway(OutboundGateway):
    """Deterministic OutboundGateway pausing each HTTP call on a controllable asyncio Future."""

    def __init__(self, *, scrubber: SecretScrubber) -> None:
        super().__init__(scrubber=scrubber, is_production=False, allow_dev_loopback=True)
        self.entered: dict[str, asyncio.Event] = {}
        self.futures: dict[str, asyncio.Future[OutboundResponse]] = {}

    async def dispatch_http(
        self,
        *,
        base_url: str,
        method: str,
        path: str,
        allowed_hosts: Sequence[str],
        allowed_methods: Sequence[str],
        allowed_paths: Sequence[str],
        body: object | None = None,
        caller_headers: Mapping[str, str] | None = None,
        secret_value: str | None = None,
        auth_injection: Mapping[str, object] | None = None,
    ) -> OutboundResponse:
        _ = (
            base_url,
            method,
            path,
            allowed_hosts,
            allowed_methods,
            allowed_paths,
            caller_headers,
            secret_value,
            auth_injection,
        )
        assert isinstance(body, dict)
        action_key = str(body["action_key"])
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[OutboundResponse] = loop.create_future()
        self.futures[action_key] = fut
        ev = self.entered.setdefault(action_key, asyncio.Event())
        ev.set()
        return await fut


class _OutboundMbtHarness:
    """Live Sourdough driver mapping Quint OutboundGateway steps 1:1 to SQLite + services."""

    def __init__(self, tmp_path: pathlib.Path) -> None:
        self.tmp_path = tmp_path
        self.clock = FixedClock(datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC))
        self.ids = Uuid7IdGenerator()
        self.db = CompanyDatabase(tmp_path)
        self.secret_tok = "mbt-broker-" + "token-99887766"
        self.scrubber = SecretScrubber((self.secret_tok,))
        self.ws = GitWorkspace(tmp_path)
        self.vault = LocalAesGcmSecretStore(tmp_path)
        self.gw = _ControllableGateway(scrubber=self.scrubber)
        self.company, self.outbound, self.proposals = self._build_services(self.gw)
        self.company_id = ""
        self.agent_id = ""
        self.task_ids: dict[str, str] = {}
        self.session_ids: dict[str, str] = {}
        self.inflight_tasks: dict[str, asyncio.Task[dict[str, object]]] = {}
        self._orphaned_tasks: list[asyncio.Task[dict[str, object]]] = []

    def _build_services(
        self, gw: _ControllableGateway
    ) -> tuple[CompanyService, OutboundExecutor, ProposalService]:
        comp = CompanyService(
            db=self.db,
            git_ws=self.ws,
            secret_store=self.vault,
            scrubber=self.scrubber,
            clock=self.clock,
            ids=self.ids,
        )
        ex = OutboundExecutor(company=comp, egress=gw)
        mg = MergeGate(company=comp, sandbox=LocalSubprocessSandbox())
        props = ProposalService(company=comp, merge_gate=mg, outbound=ex)
        return comp, ex, props

    async def bootstrap(self) -> None:
        comp = await self.company.init_company(
            name="Formal Trade Co",
            charter_md="# Formal Trade Co\n",
            policy={
                "financial_auto_approve_micros": 2 * MICRO_UNIT,
                "financial_monthly_limit_micros": 3 * MICRO_UNIT,
            },
        )
        self.company_id = str(comp["company_id"])
        ag = self.company.create_agent(
            slug="trader", name="Trader", harness="scripted", model="test-model"
        )
        self.agent_id = str(ag["agent_id"])
        connectors = ConnectorRegistry(company=self.company)
        sec = connectors.set_secret(slug="broker-key", scope="connector", plaintext=self.secret_tok)
        connectors.create_connector(
            slug="broker",
            kind="http",
            base_url="http://127.0.0.1:9999",
            allowed_hosts=("127.0.0.1",),
            allowed_methods=("POST",),
            allowed_paths=("/orders/*",),
            operation_rules=(
                {
                    "methods": ["POST"],
                    "path_globs": ["/orders/*"],
                    "action_risk": "financial",
                    "amount_field": "amount_micros",
                },
            ),
            secret_id=str(sec["secret_id"]),
            auth_injection={"kind": "bearer"},
        )
        now = now_utc_str(self.clock)
        with self.db.write_tx() as tx:
            for a_key, _ in ACTION_COSTS:
                tid = self.ids.new_id("task")
                sid = self.ids.new_id("session")
                tx.execute(
                    "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, "
                    "instructions, status, created_at, updated_at) "
                    "VALUES (?, ?, 'standard', 1, 0, ?, ?, 'running', ?, ?)",
                    (tid, self.agent_id, f"Trade {a_key}", f"Execute {a_key}", now, now),
                )
                log_path = str(self.tmp_path / f"mbt-{a_key}.jsonl")
                tx.execute(
                    "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                    "status, started_at, cost_basis, log_path) VALUES (?, ?, ?, 'scripted', "
                    "'test-model', 'standard', 'running', ?, 'unknown_killed', ?)",
                    (sid, tid, self.agent_id, now, log_path),
                )
                self.task_ids[a_key] = tid
                self.session_ids[a_key] = sid

    def _ensure_running_worker(self, a_key: str) -> tuple[str, str]:
        tid = self.task_ids[a_key]
        now = now_utc_str(self.clock)
        with self.db.write_tx() as tx:
            row = tx.fetchone("SELECT status FROM tasks WHERE task_id = ?", (tid,))
            assert row is not None
            if str(row["status"]) == "queued":
                tx.execute(
                    "UPDATE sessions SET status = 'completed', finished_at = ? "
                    "WHERE task_id = ? AND status = 'running'",
                    (now, tid),
                )
                tx.execute(
                    "UPDATE tasks SET status = 'running', updated_at = ? WHERE task_id = ?",
                    (now, tid),
                )
                sid = self.ids.new_id("session")
                log_path = str(self.tmp_path / f"mbt-{a_key}.jsonl")
                tx.execute(
                    "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                    "status, started_at, cost_basis, log_path) VALUES (?, ?, ?, 'scripted', "
                    "'test-model', 'standard', 'running', ?, 'unknown_killed', ?)",
                    (sid, tid, self.agent_id, now, log_path),
                )
                self.session_ids[a_key] = sid
        return tid, self.session_ids[a_key]

    def _payload(self, a_key: str) -> tuple[dict[str, object], int]:
        cost = dict(ACTION_COSTS)[a_key]
        return {"action_key": a_key, "amount_micros": cost}, cost

    def _pending_proposal(self, a_key: str, *, stop_kind: str | None = None) -> dict[str, object]:
        tid = self.task_ids[a_key]
        with self.db.read_tx() as tx:
            if stop_kind is not None:
                row = tx.fetchone(
                    "SELECT * FROM proposals WHERE task_id = ? AND status = 'pending' "
                    "AND stop_kind = ? ORDER BY created_at DESC LIMIT 1",
                    (tid, stop_kind),
                )
            else:
                row = tx.fetchone(
                    "SELECT * FROM proposals WHERE task_id = ? AND status = 'pending' "
                    "ORDER BY created_at DESC LIMIT 1",
                    (tid,),
                )
        assert row is not None, f"Missing pending proposal for {a_key} (stop_kind={stop_kind})"
        return dict(row)

    async def _op_submit_auto(self, target: str, _outcome: str) -> None:
        tid, sid = self._ensure_running_worker(target)
        body, cost = self._payload(target)
        ev = asyncio.Event()
        self.gw.entered[target] = ev
        self.inflight_tasks[target] = asyncio.create_task(
            self.outbound.execute_outbound_action(
                session_id=sid,
                task_id=tid,
                agent_id=self.agent_id,
                connector_slug="broker",
                client_call_id=f"call-{target}",
                method="POST",
                path=f"/orders/{target}",
                body=body,
                claimed_amount_micros=cost,
            )
        )
        await asyncio.wait_for(ev.wait(), timeout=2.0)

    async def _op_submit_held(self, target: str, _outcome: str) -> None:
        tid, sid = self._ensure_running_worker(target)
        body, cost = self._payload(target)
        res = await self.outbound.execute_outbound_action(
            session_id=sid,
            task_id=tid,
            agent_id=self.agent_id,
            connector_slug="broker",
            client_call_id=f"call-{target}",
            method="POST",
            path=f"/orders/{target}",
            body=body,
            claimed_amount_micros=cost,
        )
        assert res["status"] == "held_for_approval"

    async def _op_idempotent_retry(self, target: str, _outcome: str) -> None:
        tid, sid = self._ensure_running_worker(target)
        body, cost = self._payload(target)
        with self.db.read_tx() as tx:
            trow = tx.fetchone("SELECT status FROM tasks WHERE task_id = ?", (tid,))
        assert trow is not None
        if str(trow["status"]) == "blocked_proposal":
            with pytest.raises(ConflictError, match="Task is not running"):
                await self.outbound.execute_outbound_action(
                    session_id=sid,
                    task_id=tid,
                    agent_id=self.agent_id,
                    connector_slug="broker",
                    client_call_id=f"call-{target}",
                    method="POST",
                    path=f"/orders/{target}",
                    body=body,
                    claimed_amount_micros=cost,
                )
        else:
            with self.db.read_tx() as tx:
                ex_row = tx.fetchone(
                    "SELECT status FROM external_actions WHERE task_id = ?", (tid,)
                )
            assert ex_row is not None
            res = await self.outbound.execute_outbound_action(
                session_id=sid,
                task_id=tid,
                agent_id=self.agent_id,
                connector_slug="broker",
                client_call_id=f"call-{target}",
                method="POST",
                path=f"/orders/{target}",
                body=body,
                claimed_amount_micros=cost,
            )
            assert res.get("deduplicated") is True
            want_reply = (
                "held_for_approval" if str(ex_row["status"]) == "held" else str(ex_row["status"])
            )
            assert res["status"] == want_reply

    async def _op_approve_held(self, target: str, _outcome: str) -> None:
        prop = self._pending_proposal(target)
        ev = asyncio.Event()
        self.gw.entered[target] = ev
        self.inflight_tasks[target] = asyncio.create_task(
            self.proposals.resolve_proposal(
                proposal_id=str(prop["proposal_id"]),
                action="approve",
                expected_payload_sha256=str(prop["payload_sha256"]),
                resolution_note="Approved in MBT",
            )
        )
        await asyncio.wait_for(ev.wait(), timeout=2.0)

    async def _op_reject_held(self, target: str, _outcome: str) -> None:
        prop = self._pending_proposal(target)
        await self.proposals.resolve_proposal(
            proposal_id=str(prop["proposal_id"]),
            action="reject",
            expected_payload_sha256=str(prop["payload_sha256"]),
            resolution_note="Rejected in MBT",
        )

    async def _op_complete(self, target: str, outcome: str) -> None:
        if outcome == "succeeded":
            resp = OutboundResponse(outcome="succeeded", status_code=200, body_text='{"ok":true}')
        elif outcome == "failed":
            resp = OutboundResponse(outcome="failed", status_code=400, body_text='{"ok":false}')
        else:
            resp = OutboundResponse(
                outcome="unknown", status_code=None, body_text="", error_code="upstream_timeout"
            )
        self.gw.futures[target].set_result(resp)
        await self.inflight_tasks.pop(target)

    async def _op_pause(self, _target: str, _outcome: str) -> None:
        await self.company.pause_company(reason="MBT 0ms pause")
        for task in list(self.inflight_tasks.values()):
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self.inflight_tasks.clear()

    async def _op_resume(self, _target: str, _outcome: str) -> None:
        await self.company.resume_company()

    async def _op_crash_recover(self, _target: str, _outcome: str) -> None:
        self._orphaned_tasks.extend(self.inflight_tasks.values())
        self.inflight_tasks.clear()
        self.gw = _ControllableGateway(scrubber=self.scrubber)
        self.company, self.outbound, self.proposals = self._build_services(self.gw)
        assert self.proposals.reconcile_executing_actions_on_startup() >= 1

    async def _op_month_rollover(self, _target: str, _outcome: str) -> None:
        self.clock.set(datetime(2026, 7, 1, 0, 0, 0, tzinfo=UTC))

    async def _op_reconcile(self, target: str, outcome: str) -> None:
        prop = self._pending_proposal(target, stop_kind="unresolvable_deadlock")
        rec_outcome: ReconcileOutcome = "failed" if outcome == "failed" else "succeeded"
        await self.proposals.resolve_proposal(
            proposal_id=str(prop["proposal_id"]),
            action="reconcile",
            expected_payload_sha256=str(prop["payload_sha256"]),
            resolution_note=f"Reconciled {rec_outcome} in MBT",
            reconcile_outcome=rec_outcome,
        )

    async def apply_step(self, op: Mapping[str, object]) -> None:
        kind = str(op["kind"])
        target = str(op["target"])
        outcome = str(op["outcome"])
        if kind == "complete_success":
            await self._op_complete(target, "succeeded")
            return
        if kind == "complete_failure":
            await self._op_complete(target, "failed")
            return
        if kind == "timeout_or_drop":
            await self._op_complete(target, "unknown")
            return
        handlers = {
            "agent_submit_auto": self._op_submit_auto,
            "agent_submit_held": self._op_submit_held,
            "idempotent_retry": self._op_idempotent_retry,
            "founder_approve_held": self._op_approve_held,
            "founder_reject_held": self._op_reject_held,
            "pause_company": self._op_pause,
            "resume_company": self._op_resume,
            "server_crash_recover": self._op_crash_recover,
            "month_rollover": self._op_month_rollover,
            "founder_reconcile": self._op_reconcile,
        }
        await handlers[kind](target, outcome)

    async def assert_matches_state(self, state: Mapping[str, object], *, step_idx: int) -> None:
        exp_comp = str(state["companyStatus"])
        exp_budget = _itf_map(state["budget"])
        exp_status = _itf_map(state["actionStatus"])
        exp_reserved = _itf_map(state["budgetReserved"])
        exp_window = _itf_map(state["actionWindow"])
        exp_app_pend = _itf_map(state["approvalPending"])
        exp_rec_pend = _itf_map(state["reconcilePending"])
        exp_ful_pend = _itf_map(state["fulfillmentPending"])
        month_lookup = dict(MONTH_KEYS)

        with self.db.read_tx() as tx:
            comp = self.company.require_company_row(tx)
            assert str(comp["status"]) == exp_comp, f"step {step_idx}: company status mismatch"
            for m_alias, m_key in MONTH_KEYS:
                brow = tx.fetchone(
                    "SELECT financial_committed_micros FROM budget_windows "
                    "WHERE window_kind = 'company_monthly' AND scope_ref = ? AND window_key = ?",
                    (self.company_id, m_key),
                )
                actual_committed = int(str(brow["financial_committed_micros"])) if brow else 0
                expected_committed = _itf_int(exp_budget[m_alias]) * MICRO_UNIT
                assert actual_committed == expected_committed, (
                    f"step {step_idx}: budget[{m_key}] actual={actual_committed} "
                    f"expected={expected_committed}"
                )

            for a_key, _ in ACTION_COSTS:
                tid = self.task_ids[a_key]
                act = tx.fetchone("SELECT * FROM external_actions WHERE task_id = ?", (tid,))
                want_status = _itf_status(exp_status[a_key])
                if want_status == "none":
                    assert act is None, f"step {step_idx}: expected no row for {a_key}"
                else:
                    assert act is not None, f"step {step_idx}: missing row for {a_key}"
                    assert str(act["status"]) == want_status, (
                        f"step {step_idx}: {a_key}.status={act['status']} != {want_status}"
                    )
                    assert bool(int(str(act["budget_reserved"]))) == bool(exp_reserved[a_key])
                    want_win_raw = str(exp_window[a_key])
                    want_win = None if want_win_raw == "none" else month_lookup[want_win_raw]
                    assert act["budget_window_key"] == want_win

                pend_app = tx.fetch_int(
                    "SELECT COUNT(*) FROM proposals WHERE task_id = ? AND status = 'pending' "
                    "AND stop_kind != 'unresolvable_deadlock'",
                    (tid,),
                )
                assert (pend_app > 0) == bool(exp_app_pend[a_key])
                pend_rec = tx.fetch_int(
                    "SELECT COUNT(*) FROM proposals WHERE task_id = ? AND status = 'pending' "
                    "AND stop_kind = 'unresolvable_deadlock'",
                    (tid,),
                )
                assert (pend_rec > 0) == bool(exp_rec_pend[a_key])
                pend_ful = tx.fetch_int(
                    "SELECT COUNT(*) FROM proposals WHERE task_id = ? "
                    "AND fulfillment_status = 'pending'",
                    (tid,),
                )
                assert (pend_ful > 0) == bool(exp_ful_pend[a_key])

        # Verify live inflight count matches Quint's inflight set cardinality.
        raw_inflight = state["inflight"]
        assert isinstance(raw_inflight, dict)
        inflight_items = raw_inflight["#set"]
        assert isinstance(inflight_items, list)
        assert len(self.inflight_tasks) == len(inflight_items)

        # Active negative probes: when active with an unknown action, both founder approve on held
        # actions and new agent dispatches MUST fail closed (unknown_action_pending).
        has_unknown = any(_itf_status(exp_status[a]) == "unknown" for a, _ in ACTION_COSTS)
        if exp_comp == "active" and has_unknown:
            for a_key, _ in ACTION_COSTS:
                st_str = _itf_status(exp_status[a_key])
                if st_str == "held":
                    prop = self._pending_proposal(a_key)
                    with pytest.raises(ConflictError, match="Reconcile unknown"):
                        await self.proposals.resolve_proposal(
                            proposal_id=str(prop["proposal_id"]),
                            action="approve",
                            expected_payload_sha256=str(prop["payload_sha256"]),
                            resolution_note="Must be blocked by circuit breaker",
                        )
                elif st_str == "none":
                    tid, sid = self._ensure_running_worker(a_key)
                    body, cost = self._payload(a_key)
                    with pytest.raises(ConflictError, match="Reconcile unknown"):
                        await self.outbound.execute_outbound_action(
                            session_id=sid,
                            task_id=tid,
                            agent_id=self.agent_id,
                            connector_slug="broker",
                            client_call_id=f"probe-blocked-{a_key}",
                            method="POST",
                            path=f"/orders/{a_key}",
                            body=body,
                            claimed_amount_micros=cost,
                        )

    async def close(self) -> None:
        for task in list(self.inflight_tasks.values()):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self.db.close()
        for orphan in self._orphaned_tasks:
            orphan.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await orphan
        self._orphaned_tasks.clear()


EXPECTED_OP_KINDS: Final[frozenset[str]] = frozenset(
    {
        "agent_submit_auto",
        "agent_submit_held",
        "idempotent_retry",
        "founder_approve_held",
        "founder_reject_held",
        "complete_success",
        "complete_failure",
        "timeout_or_drop",
        "pause_company",
        "resume_company",
        "server_crash_recover",
        "month_rollover",
        "founder_reconcile",
    }
)


@pytest.fixture(scope="session")
def outbound_traces(tmp_path_factory: pytest.TempPathFactory) -> dict[str, pathlib.Path]:
    """Resolve freshly exported ITF traces from `verify_formal.py` or generate them on the fly."""
    env_dir = os.environ.get(TRACES_ENV_VAR)
    if env_dir:
        base = pathlib.Path(env_dir)
        traces = {slot: base / f"{TARGET.name}_{slot}.itf.json" for slot in TRACE_SLOTS}
        missing = [slot for slot, path in traces.items() if not path.is_file()]
        assert not missing, f"Missing exported ITF traces in {base}: {missing}"
        return traces
    return export_target_traces(TARGET, tmp_path_factory.mktemp("outbound_gateway_itf"))


def test_outbound_gateway_itf_traces_cover_all_protocol_ops(
    outbound_traces: dict[str, pathlib.Path],
) -> None:
    """Anti-gaming coverage guard: live exported ITF traces must exercise all 13 protocol ops."""
    seen_ops: set[str] = set()
    saw_approved_succeeded = False
    for path in outbound_traces.values():
        states = json.loads(path.read_text(encoding="utf-8"))["states"]
        approved_targets: set[str] = set()
        for state in states[1:]:
            op = state["lastOp"]
            kind = str(op["kind"])
            target = str(op["target"])
            seen_ops.add(kind)
            if kind == "founder_approve_held":
                approved_targets.add(target)
            elif kind == "complete_success" and target in approved_targets:
                saw_approved_succeeded = True
    assert seen_ops == EXPECTED_OP_KINDS, f"Missing op kinds: {EXPECTED_OP_KINDS - seen_ops}"
    assert saw_approved_succeeded, "Expected at least one founder_approve_held -> complete_success"


@pytest.mark.parametrize("trace_slot", TRACE_SLOTS)
async def test_outbound_gateway_itf_trace_conformance(
    tmp_path: pathlib.Path,
    outbound_traces: dict[str, pathlib.Path],
    trace_slot: str,
) -> None:
    """Replay every freshly exported OutboundGateway ITF trace against live Sourdough services."""
    trace_path = outbound_traces[trace_slot]
    payload = json.loads(trace_path.read_text(encoding="utf-8"))
    states = payload["states"]
    assert isinstance(states, list)
    assert len(states) >= 2

    harness = _OutboundMbtHarness(tmp_path)
    try:
        await harness.bootstrap()
        await harness.assert_matches_state(states[0], step_idx=0)
        for idx, state in enumerate(states[1:], start=1):
            await harness.apply_step(state["lastOp"])
            await harness.assert_matches_state(state, step_idx=idx)
    finally:
        await harness.close()
