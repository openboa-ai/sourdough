"""Live Model-Based Conformance Tests replaying Quint ITF traces for L2 Commons Quota."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
from datetime import UTC, datetime, timedelta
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
from sourdough.domain.errors import PolicyDeniedError
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.domain.policy import rate_limit_bucket_key
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.egress import OutboundGateway, OutboundResponse
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber
from tests.sandbox_helpers import LocalSubprocessSandbox

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from scripts.verify_formal import QuintTarget

pytestmark = pytest.mark.formal_mbt

TARGET: Final[QuintTarget] = get_target("commons_quota")
TRACE_SLOTS: Final[tuple[str, ...]] = trace_slot_names(TARGET)
WINDOW_SECONDS: Final[int] = 60
CALL_META: Final[tuple[tuple[str, str, int, bool], ...]] = (
    ("c1", "ag1", 2, False),
    ("c2", "ag1", 2, False),
    ("c3", "ag1", 2, False),
    ("c4", "ag2", 2, False),
    ("c5", "ag2", 2, False),
    ("c6", "ag2", 1, False),
    ("h1", "ag2", 2, True),
)
STATUS_MAP: Final[tuple[tuple[str, str], ...]] = (
    ("CNone", "none"),
    ("CHeld", "held"),
    ("CExecuting", "executing"),
    ("CSucceeded", "succeeded"),
    ("CFailed", "failed"),
    ("CUnknown", "unknown"),
    ("CCancelled", "cancelled"),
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
    return dict(STATUS_MAP)[str(raw["tag"])]


class _ControllableGateway(OutboundGateway):
    """Deterministic OutboundGateway pausing each call on a controllable asyncio Future."""

    def __init__(
        self,
        *,
        scrubber: SecretScrubber,
        dispatched_by_window: dict[str, int],
        current_window_fn: Callable[[], str],
    ) -> None:
        super().__init__(scrubber=scrubber, is_production=False, allow_dev_loopback=True)
        self.entered: dict[str, asyncio.Event] = {}
        self.futures: dict[str, asyncio.Future[OutboundResponse]] = {}
        self.dispatched_by_window = dispatched_by_window
        self._current_window_fn = current_window_fn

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
        call_key = str(body["call_key"])
        win_alias = self._current_window_fn()
        self.dispatched_by_window[win_alias] = self.dispatched_by_window.get(win_alias, 0) + 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[OutboundResponse] = loop.create_future()
        self.futures[call_key] = fut
        ev = self.entered.setdefault(call_key, asyncio.Event())
        ev.set()
        return await fut


class _CommonsQuotaMbtHarness:
    """Live Sourdough driver replaying Quint `commons_quota` steps against SQLite + Outbound."""

    def __init__(self, tmp_path: pathlib.Path) -> None:
        self.tmp_path = tmp_path
        self.w1_dt = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
        self.w2_dt = self.w1_dt + timedelta(seconds=WINDOW_SECONDS)
        self.window_buckets = {
            "w1": rate_limit_bucket_key(int(self.w1_dt.timestamp()), WINDOW_SECONDS),
            "w2": rate_limit_bucket_key(int(self.w2_dt.timestamp()), WINDOW_SECONDS),
        }
        self.current_win_alias = "w1"
        self.clock = FixedClock(self.w1_dt)
        self.ids = Uuid7IdGenerator()
        self.db = CompanyDatabase(tmp_path)
        self.scrubber = SecretScrubber(("mbt-commons-token-123456",))
        self.ws = GitWorkspace(tmp_path)
        self.vault = LocalAesGcmSecretStore(tmp_path)
        self.upstream_dispatched: dict[str, int] = {}
        self.gw = _ControllableGateway(
            scrubber=self.scrubber,
            dispatched_by_window=self.upstream_dispatched,
            current_window_fn=lambda: self.current_win_alias,
        )
        self.company, self.outbound, self.proposals = self._build_services(self.gw)
        self.connector_id = ""
        self.agent_ids: dict[str, str] = {}
        self.task_ids: dict[str, str] = {}
        self.session_ids: dict[str, str] = {}
        self.inflight: dict[str, asyncio.Task[dict[str, object]]] = {}
        self._orphans: list[asyncio.Task[dict[str, object]]] = []
        self._meta = {c: (ag, prio, held) for c, ag, prio, held in CALL_META}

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
        await self.company.init_company(name="Commons Co", charter_md="# Commons Co\n")
        for slug in ("ag1", "ag2"):
            ag = self.company.create_agent(
                slug=slug, name=slug.upper(), harness="scripted", model="test-model"
            )
            self.agent_ids[slug] = str(ag["agent_id"])
        connectors = ConnectorRegistry(company=self.company)
        conn = connectors.create_connector(
            slug="shared-api",
            kind="http",
            base_url="http://127.0.0.1:9998",
            allowed_hosts=("127.0.0.1",),
            allowed_methods=("POST",),
            allowed_paths=("/auto/*", "/held/*"),
            operation_rules=(
                {
                    "methods": ["POST"],
                    "path_globs": ["/auto/*"],
                    "action_risk": "external_write",
                    "requires_approval": False,
                },
                {
                    "methods": ["POST"],
                    "path_globs": ["/held/*"],
                    "action_risk": "external_write",
                    "requires_approval": True,
                },
            ),
            rate_limit_policy={
                "window_seconds": WINDOW_SECONDS,
                "max_calls_total": 4,
                "per_agent_max_calls": 2,
                "p1_reserved_calls": 1,
            },
        )
        self.connector_id = str(conn["connector_id"])
        now = now_utc_str(self.clock)
        with self.db.write_tx() as tx:
            for c_key, ag_slug, prio, _ in CALL_META:
                tid = self.ids.new_id("task")
                sid = self.ids.new_id("session")
                aid = self.agent_ids[ag_slug]
                tx.execute(
                    "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, "
                    "instructions, status, created_at, updated_at) "
                    "VALUES (?, ?, 'standard', ?, 0, ?, ?, 'running', ?, ?)",
                    (tid, aid, prio, f"Call {c_key}", f"Invoke {c_key}", now, now),
                )
                tx.execute(
                    "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                    "status, started_at, cost_basis, log_path) VALUES (?, ?, ?, 'scripted', "
                    "'test-model', 'standard', 'running', ?, 'unknown_killed', ?)",
                    (sid, tid, aid, now, str(self.tmp_path / f"{c_key}.jsonl")),
                )
                self.task_ids[c_key] = tid
                self.session_ids[c_key] = sid

    def _call_kwargs(self, target: str) -> dict[str, object]:
        ag_slug, _, is_held = self._meta[target]
        prefix = "/held" if is_held else "/auto"
        return {
            "session_id": self.session_ids[target],
            "task_id": self.task_ids[target],
            "agent_id": self.agent_ids[ag_slug],
            "connector_slug": "shared-api",
            "client_call_id": f"cid-{target}",
            "method": "POST",
            "path": f"{prefix}/{target}",
            "body": {"call_key": target, "win_alias": self.current_win_alias},
        }

    def _pending_proposal(self, target: str) -> dict[str, object]:
        with self.db.read_tx() as tx:
            row = tx.fetchone(
                "SELECT * FROM proposals WHERE task_id = ? AND status = 'pending' LIMIT 1",
                (self.task_ids[target],),
            )
        assert row is not None
        return dict(row)

    async def apply_step(self, op: Mapping[str, object]) -> None:
        kind, target, outcome = str(op["kind"]), str(op["target"]), str(op["outcome"])
        if kind == "dispatch_allowed":
            ev = asyncio.Event()
            self.gw.entered[target] = ev
            kw = self._call_kwargs(target)
            self.inflight[target] = asyncio.create_task(
                self.outbound.execute_outbound_action(
                    session_id=str(kw["session_id"]),
                    task_id=str(kw["task_id"]),
                    agent_id=str(kw["agent_id"]),
                    connector_slug=str(kw["connector_slug"]),
                    client_call_id=str(kw["client_call_id"]),
                    method=str(kw["method"]),
                    path=str(kw["path"]),
                    body=kw["body"],
                )
            )
            await asyncio.wait_for(ev.wait(), timeout=2.0)
            return
        if kind == "dispatch_denied":
            kw = self._call_kwargs(target)
            with pytest.raises(PolicyDeniedError) as exc_info:
                await self.outbound.execute_outbound_action(
                    session_id=str(kw["session_id"]),
                    task_id=str(kw["task_id"]),
                    agent_id=str(kw["agent_id"]),
                    connector_slug=str(kw["connector_slug"]),
                    client_call_id=str(kw["client_call_id"]),
                    method=str(kw["method"]),
                    path=str(kw["path"]),
                    body=kw["body"],
                )
            assert exc_info.value.code == outcome
            return
        if kind == "submit_held":
            kw = self._call_kwargs(target)
            res = await self.outbound.execute_outbound_action(
                session_id=str(kw["session_id"]),
                task_id=str(kw["task_id"]),
                agent_id=str(kw["agent_id"]),
                connector_slug=str(kw["connector_slug"]),
                client_call_id=str(kw["client_call_id"]),
                method=str(kw["method"]),
                path=str(kw["path"]),
                body=kw["body"],
            )
            assert res["status"] == "held_for_approval"
            return
        if kind == "founder_approve_held":
            prop = self._pending_proposal(target)
            ev = asyncio.Event()
            self.gw.entered[target] = ev
            self.inflight[target] = asyncio.create_task(
                self.proposals.resolve_proposal(
                    proposal_id=str(prop["proposal_id"]),
                    action="approve",
                    expected_payload_sha256=str(prop["payload_sha256"]),
                    resolution_note="Approved override in MBT",
                )
            )
            await asyncio.wait_for(ev.wait(), timeout=2.0)
            return
        if kind == "founder_reject_held":
            prop = self._pending_proposal(target)
            await self.proposals.resolve_proposal(
                proposal_id=str(prop["proposal_id"]),
                action="reject",
                expected_payload_sha256=str(prop["payload_sha256"]),
                resolution_note="Rejected in MBT",
            )
            return
        if kind == "idempotent_retry":
            kw = self._call_kwargs(target)
            # Reuse the original body stored for the first execution so idempotency hash matches.
            with self.db.read_tx() as tx:
                row = tx.fetchone(
                    "SELECT request_json FROM external_actions WHERE task_id = ?",
                    (self.task_ids[target],),
                )
            assert row is not None
            orig_body = json.loads(str(row["request_json"])).get("body")
            res = await self.outbound.execute_outbound_action(
                session_id=str(kw["session_id"]),
                task_id=str(kw["task_id"]),
                agent_id=str(kw["agent_id"]),
                connector_slug=str(kw["connector_slug"]),
                client_call_id=str(kw["client_call_id"]),
                method=str(kw["method"]),
                path=str(kw["path"]),
                body=orig_body,
            )
            assert res.get("deduplicated") is True
            return
        if kind in {"complete_success", "complete_failure"}:
            resp = (
                OutboundResponse(outcome="succeeded", status_code=200, body_text='{"ok":true}')
                if kind == "complete_success"
                else OutboundResponse(outcome="failed", status_code=500, body_text='{"ok":false}')
            )
            self.gw.futures[target].set_result(resp)
            await self.inflight.pop(target)
            return
        if kind == "server_crash_recover":
            self._orphans.extend(self.inflight.values())
            self.inflight.clear()
            self.gw = _ControllableGateway(
                scrubber=self.scrubber,
                dispatched_by_window=self.upstream_dispatched,
                current_window_fn=lambda: self.current_win_alias,
            )
            self.company, self.outbound, self.proposals = self._build_services(self.gw)
            assert self.proposals.reconcile_executing_actions_on_startup() >= 1
            return
        if kind == "window_rollover":
            self.current_win_alias = "w2"
            self.clock.set(self.w2_dt)
            return
        raise AssertionError(f"Unhandled Quint op kind: {kind!r}")

    def assert_matches_state(self, state: Mapping[str, object], *, step_idx: int) -> None:
        exp_win = _itf_map(state["winCalls"])
        exp_ag1 = _itf_map(state["ag1Calls"])
        exp_ag2 = _itf_map(state["ag2Calls"])
        exp_auto = _itf_map(state["upstreamAutoTotal"])
        exp_ovr = _itf_map(state["upstreamOverride"])
        exp_status = _itf_map(state["callStatus"])
        exp_inflight_raw = state["inflight"]
        assert isinstance(exp_inflight_raw, dict)
        exp_inflight_set = exp_inflight_raw.get("#set")
        assert isinstance(exp_inflight_set, list)
        assert set(self.inflight.keys()) == {str(c) for c in exp_inflight_set}, (
            f"step {step_idx}: inflight mismatch actual={set(self.inflight)} "
            f"expected={exp_inflight_set}"
        )
        with self.db.read_tx() as tx:
            for w_alias, b_key in self.window_buckets.items():
                actual_up = self.upstream_dispatched.get(w_alias, 0)
                want_up = _itf_int(exp_auto[w_alias]) + _itf_int(exp_ovr[w_alias])
                assert actual_up == want_up, (
                    f"step {step_idx}: upstream[{w_alias}] actual={actual_up} expected={want_up}"
                )
                w_row = tx.fetchone(
                    "SELECT call_count FROM budget_windows "
                    "WHERE window_kind = 'connector_window' AND scope_ref = ? AND window_key = ?",
                    (self.connector_id, b_key),
                )
                actual_w = int(str(w_row["call_count"])) if w_row is not None else 0
                assert actual_w == _itf_int(exp_win[w_alias]), (
                    f"step {step_idx}: winCalls[{w_alias}] actual={actual_w} "
                    f"expected={_itf_int(exp_win[w_alias])}"
                )
                for ag_slug, exp_map in (("ag1", exp_ag1), ("ag2", exp_ag2)):
                    a_row = tx.fetchone(
                        "SELECT call_count FROM budget_windows "
                        "WHERE window_kind = 'connector_agent_window' "
                        "AND scope_ref = ? AND window_key = ?",
                        (f"{self.connector_id}:{self.agent_ids[ag_slug]}", b_key),
                    )
                    actual_a = int(str(a_row["call_count"])) if a_row is not None else 0
                    assert actual_a == _itf_int(exp_map[w_alias]), (
                        f"step {step_idx}: {ag_slug}[{w_alias}] actual={actual_a} "
                        f"expected={_itf_int(exp_map[w_alias])}"
                    )
            for c_key, _, _, _ in CALL_META:
                act = tx.fetchone(
                    "SELECT status FROM external_actions WHERE task_id = ?",
                    (self.task_ids[c_key],),
                )
                want = _itf_status(exp_status[c_key])
                if want == "none":
                    assert act is None, f"step {step_idx}: expected no row for {c_key}"
                else:
                    assert act is not None, f"step {step_idx}: missing row for {c_key}"
                    assert str(act["status"]) == want, (
                        f"step {step_idx}: {c_key}.status={act['status']} != {want}"
                    )

    async def close(self) -> None:
        for task in list(self.inflight.values()):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self.db.close()
        for orphan in self._orphans:
            orphan.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await orphan
        self._orphans.clear()


EXPECTED_OP_KINDS: Final[frozenset[str]] = frozenset(
    {
        "dispatch_allowed",
        "dispatch_denied",
        "submit_held",
        "founder_approve_held",
        "founder_reject_held",
        "idempotent_retry",
        "complete_success",
        "complete_failure",
        "server_crash_recover",
        "window_rollover",
    }
)


@pytest.fixture(scope="session")
def commons_quota_traces(tmp_path_factory: pytest.TempPathFactory) -> dict[str, pathlib.Path]:
    """Resolve freshly exported ITF traces from `verify_formal.py` or generate on demand."""
    env_dir = os.environ.get(TRACES_ENV_VAR)
    if env_dir:
        base = pathlib.Path(env_dir)
        traces = {slot: base / f"{TARGET.name}_{slot}.itf.json" for slot in TRACE_SLOTS}
        missing = [slot for slot, path in traces.items() if not path.is_file()]
        assert not missing, f"Missing exported ITF traces in {base}: {missing}"
        return traces
    return export_target_traces(TARGET, tmp_path_factory.mktemp("commons_quota_itf"))


def test_commons_quota_itf_traces_cover_all_protocol_ops(
    commons_quota_traces: dict[str, pathlib.Path],
) -> None:
    """Anti-gaming coverage guard: exported traces must cover all 10 commons quota ops."""
    seen: set[str] = set()
    for path in commons_quota_traces.values():
        states = json.loads(path.read_text(encoding="utf-8"))["states"]
        for state in states[1:]:
            seen.add(str(state["lastOp"]["kind"]))
    assert seen == EXPECTED_OP_KINDS, f"Missing op kinds: {EXPECTED_OP_KINDS - seen}"


@pytest.mark.parametrize("trace_slot", TRACE_SLOTS)
async def test_commons_quota_itf_trace_conformance(
    tmp_path: pathlib.Path,
    commons_quota_traces: dict[str, pathlib.Path],
    trace_slot: str,
) -> None:
    """Replay every freshly exported CommonsQuota ITF trace against live Sourdough services."""
    payload = json.loads(commons_quota_traces[trace_slot].read_text(encoding="utf-8"))
    states = payload["states"]
    assert isinstance(states, list)
    assert len(states) >= 2
    harness = _CommonsQuotaMbtHarness(tmp_path)
    try:
        await harness.bootstrap()
        harness.assert_matches_state(states[0], step_idx=0)
        for idx, state in enumerate(states[1:], start=1):
            await harness.apply_step(state["lastOp"])
            harness.assert_matches_state(state, step_idx=idx)
    finally:
        await harness.close()


async def test_cross_window_held_approval_attributes_dispatch_to_approval_window(
    tmp_path: pathlib.Path,
) -> None:
    """Submitting held call in w1 and approving after rollover to w2 credits w2, not w1."""
    harness = _CommonsQuotaMbtHarness(tmp_path)
    try:
        await harness.bootstrap()
        await harness.apply_step({"kind": "submit_held", "target": "h1", "outcome": "held"})
        await harness.apply_step({"kind": "window_rollover", "target": "w2", "outcome": "ok"})
        await harness.apply_step(
            {"kind": "founder_approve_held", "target": "h1", "outcome": "approved"}
        )
        assert harness.upstream_dispatched.get("w1", 0) == 0
        assert harness.upstream_dispatched.get("w2", 0) == 1
        await harness.apply_step(
            {"kind": "complete_success", "target": "h1", "outcome": "succeeded"}
        )
    finally:
        await harness.close()
