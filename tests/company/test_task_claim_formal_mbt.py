"""Live Model-Based Conformance Tests replaying Quint ITF traces for Task Claims & Owned Paths."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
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
from sourdough.company.merge_gate import MergeGate
from sourdough.company.tasks import cancel_task, create_task, spawn_child_task
from sourdough.domain.clock import FixedClock, now_utc_str
from sourdough.domain.errors import ConflictError
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber
from tests.sandbox_helpers import LocalSubprocessSandbox

if TYPE_CHECKING:
    from collections.abc import Mapping

    from scripts.verify_formal import QuintTarget

pytestmark = pytest.mark.formal_mbt

TARGET: Final[QuintTarget] = get_target("task_claim")
TRACE_SLOTS: Final[tuple[str, ...]] = trace_slot_names(TARGET)
TASK_ALIASES: Final[tuple[str, ...]] = ("t1", "t2", "t3", "t4")
STATE_MAP: Final[tuple[tuple[str, str], ...]] = (
    ("TNone", "none"),
    ("TActive", "active"),
    ("TDone", "done"),
    ("TCancelled", "cancelled"),
)
EXPECTED_OP_PAIRS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("create", "created"),
        ("create", "claim_conflict"),
        ("create", "path_conflict"),
        ("merge", "merged"),
        ("merge", "out_of_scope"),
        ("merge", "foreign_lease"),
        ("cancel", "cancelled"),
    }
)


def _itf_map(raw: object) -> dict[str, object]:
    assert isinstance(raw, dict)
    entries = raw.get("#map")
    assert isinstance(entries, list)
    return {str(k): v for k, v in entries}


def _itf_set(raw: object) -> set[str]:
    assert isinstance(raw, dict)
    items = raw.get("#set")
    assert isinstance(items, list)
    return {str(x) for x in items}


def _itf_state(raw: object) -> str:
    assert isinstance(raw, dict)
    return dict(STATE_MAP)[str(raw["tag"])]


class _TaskClaimMbtHarness:
    """Live Sourdough driver replaying Quint `task_claim` steps against SQLite + Git + MergeGate."""

    def __init__(self, tmp_path: pathlib.Path) -> None:
        self.tmp_path = tmp_path
        self.clock = FixedClock(datetime(2026, 6, 15, 14, 0, 0, tzinfo=UTC))
        self.ids = Uuid7IdGenerator()
        self.db = CompanyDatabase(tmp_path)
        self.scrubber = SecretScrubber()
        self.ws = GitWorkspace(tmp_path)
        self.vault = LocalAesGcmSecretStore(tmp_path)
        self.company = CompanyService(
            db=self.db,
            git_ws=self.ws,
            secret_store=self.vault,
            scrubber=self.scrubber,
            clock=self.clock,
            ids=self.ids,
        )
        self.gate = MergeGate(company=self.company, sandbox=LocalSubprocessSandbox())
        self.agent_id = ""
        self.agent_slug = "builder"
        self.task_ids: dict[str, str] = {}
        self.session_ids: dict[str, str] = {}
        self.expected_file_content: dict[str, str] = {}
        self.expected_rollback_sha: dict[str, str] = {}
        self._step_seq = 0

    async def bootstrap(self) -> None:
        await self.company.init_company(
            name="Claim MBT Co",
            charter_md="# Claim MBT Co\n",
            policy={"max_children_per_task": 8, "max_submit_attempts_per_session": 32},
        )
        ag = self.company.create_agent(
            slug=self.agent_slug,
            name="Builder",
            harness="scripted",
            model="m",
            writable_path_globs=("**",),
        )
        self.agent_id = str(ag["agent_id"])

    def _activate_task(self, alias: str, task_id: str) -> None:
        now = now_utc_str(self.clock)
        sid = self.ids.new_id("session")
        with self.db.write_tx() as tx:
            tx.execute(
                "UPDATE tasks SET status = 'running', updated_at = ? WHERE task_id = ?",
                (now, task_id),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                "status, started_at, cost_basis, log_path) VALUES (?, ?, ?, 'scripted', 'm', "
                "'standard', 'running', ?, 'unknown_killed', '/mbt.jsonl')",
                (sid, task_id, self.agent_id, now),
            )
        self.task_ids[alias] = task_id
        self.session_ids[alias] = sid

    async def _apply_create(self, op: Mapping[str, object]) -> None:
        tid = str(op["tid"])
        pid = str(op["pid"])
        claim = str(op["claim"]) or None
        owned = [str(op["path"])] if str(op["path"]) else None
        outcome = str(op["outcome"])

        async def _invoke() -> dict[str, object]:
            if not pid:
                return await create_task(
                    self.company,
                    agent_id=self.agent_id,
                    agent_slug=None,
                    mode="standard",
                    target_sha=None,
                    priority=2,
                    title=f"Task {tid}",
                    instructions="Do work",
                    claim_key=claim,
                    owned_paths=owned,
                )
            parent_id = self.task_ids[pid]
            return await spawn_child_task(
                self.company,
                parent_task_id=parent_id,
                caller_agent_id=self.agent_id,
                agent_slug=self.agent_slug,
                mode="standard",
                priority=2,
                target_sha=None,
                title=f"Child {tid}",
                instructions="Do child work",
                verify_parent_tx=lambda tx: dict(
                    tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (parent_id,)) or {}
                ),
                claim_key=claim,
                owned_paths=owned,
            )

        if outcome == "claim_conflict":
            with pytest.raises(ConflictError) as exc_c:
                await _invoke()
            assert exc_c.value.code == "claim_key_active"
            return
        if outcome == "path_conflict":
            with pytest.raises(ConflictError) as exc_p:
                await _invoke()
            assert exc_p.value.code == "owned_paths_conflict"
            return
        assert outcome == "created"
        created = await _invoke()
        self._activate_task(tid, str(created["task_id"]))

    async def _apply_merge(self, op: Mapping[str, object]) -> None:
        tid = str(op["tid"])
        rel_file = str(op["path"])
        outcome = str(op["outcome"])
        live_tid = self.task_ids[tid]
        live_sid = self.session_ids[tid]
        main_sha = self.ws.main_sha()
        with self.db.write_tx() as tx:
            tx.execute(
                "UPDATE tasks SET base_sha = ?, updated_at = ? WHERE task_id = ?",
                (main_sha, now_utc_str(self.clock), live_tid),
            )
            row = tx.fetchone("SELECT latest_update_seq FROM tasks WHERE task_id = ?", (live_tid,))
        assert row is not None
        expected_seq = int(str(row["latest_update_seq"]))
        clone_id = f"{live_sid}_{self._step_seq}"
        clone_dir = self.ws.prepare_worker_clone(clone_id, mode="standard", ref_sha=main_sha)
        expected_body = f"# step {self._step_seq} by {tid}\n"
        try:
            target_path = clone_dir / rel_file
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(expected_body, encoding="utf-8")
            res = await self.gate.submit_from_worker(
                session_id=live_sid,
                task_id=live_tid,
                clone_dir=clone_dir,
                summary=f"step {self._step_seq} edit {rel_file}",
                expected_update_seq=expected_seq,
            )
        finally:
            shutil.rmtree(clone_dir, ignore_errors=True)
        if outcome == "out_of_scope":
            assert res.status == "rejected"
            assert any(c.get("name") == "owned_paths" for c in res.failed_checks)
            assert self.ws.main_sha() == main_sha
            return
        if outcome == "foreign_lease":
            assert res.status == "rejected"
            assert any(c.get("name") == "owned_paths_conflict" for c in res.failed_checks)
            assert self.ws.main_sha() == main_sha
            return
        assert outcome == "merged"
        assert res.status == "merged"
        assert res.merge_sha == self.ws.main_sha()
        assert res.merge_sha is not None
        self.expected_file_content[rel_file] = expected_body
        self.expected_rollback_sha[tid] = res.merge_sha

    async def apply_step(self, op: Mapping[str, object]) -> None:
        self._step_seq += 1
        self.clock.advance(timedelta(seconds=1))
        kind = str(op["kind"])
        if kind == "create":
            await self._apply_create(op)
            return
        if kind == "merge":
            await self._apply_merge(op)
            return
        if kind == "cancel":
            tid = str(op["tid"])
            live_tid = self.task_ids[tid]

            async def _noop_cancel(_tid: str) -> int:
                return 0

            await cancel_task(self.company, task_id=live_tid, cancel_sessions=_noop_cancel)
            return
        raise AssertionError(f"Unhandled Quint op kind: {kind!r}")

    def assert_matches_state(self, state: Mapping[str, object], *, step_idx: int) -> None:
        exp_states = _itf_map(state["taskState"])
        exp_parents = _itf_map(state["parentOf"])
        exp_claims = _itf_map(state["claimKey"])
        exp_paths = _itf_map(state["ownedPath"])
        exp_merged = _itf_map(state["mergedFiles"])
        live_main = self.ws.main_sha()
        expected_row_count = sum(
            1 for alias in TASK_ALIASES if _itf_state(exp_states[alias]) != "none"
        )
        with self.db.read_tx() as tx:
            assert tx.fetch_int("SELECT COUNT(*) FROM tasks") == expected_row_count
            for alias in TASK_ALIASES:
                want_state = _itf_state(exp_states[alias])
                if want_state == "none":
                    assert alias not in self.task_ids, f"step {step_idx}: {alias} should not exist"
                    continue
                row = tx.fetchone(
                    "SELECT status, parent_task_id, claim_key, owned_paths_json, rollback_sha "
                    "FROM tasks WHERE task_id = ?",
                    (self.task_ids[alias],),
                )
                assert row is not None, f"step {step_idx}: missing row for {alias}"
                actual_st = str(row["status"])
                if want_state == "active":
                    assert actual_st in {
                        "queued",
                        "running",
                        "waiting_children",
                        "blocked_proposal",
                    }
                else:
                    assert actual_st == want_state, (
                        f"step {step_idx}: {alias}.status={actual_st} != {want_state}"
                    )
                want_parent_alias = str(exp_parents[alias])
                want_parent_id = self.task_ids[want_parent_alias] if want_parent_alias else None
                assert row["parent_task_id"] == want_parent_id
                want_claim = str(exp_claims[alias]) or None
                assert row["claim_key"] == want_claim
                want_owned = [str(exp_paths[alias])] if str(exp_paths[alias]) else []
                assert json.loads(str(row["owned_paths_json"])) == want_owned
                if want_state == "done":
                    assert row["rollback_sha"] == self.expected_rollback_sha[alias]
                for merged_file in _itf_set(exp_merged[alias]):
                    content = self.ws.read_file_at_ref(live_main, merged_file)
                    assert content == self.expected_file_content[merged_file]

    def close(self) -> None:
        self.db.close()


@pytest.fixture(scope="module")
def task_claim_traces(tmp_path_factory: pytest.TempPathFactory) -> dict[str, pathlib.Path]:
    """Resolve freshly exported ITF traces from `verify_formal.py` or generate on demand."""
    env_dir = os.environ.get(TRACES_ENV_VAR)
    if env_dir:
        base = pathlib.Path(env_dir)
        traces = {slot: base / f"{TARGET.name}_{slot}.itf.json" for slot in TRACE_SLOTS}
        missing = [slot for slot, path in traces.items() if not path.is_file()]
        assert not missing, f"Missing exported ITF traces in {base}: {missing}"
        return traces
    return export_target_traces(TARGET, tmp_path_factory.mktemp("task_claim_itf"))


def test_task_claim_itf_traces_cover_all_protocol_ops(
    task_claim_traces: dict[str, pathlib.Path],
) -> None:
    """Anti-gaming coverage guard: exported traces must cover every `(kind, outcome)` pair."""
    seen: set[tuple[str, str]] = set()
    for path in task_claim_traces.values():
        states = json.loads(path.read_text(encoding="utf-8"))["states"]
        for state in states[1:]:
            op = state["lastOp"]
            seen.add((str(op["kind"]), str(op["outcome"])))
    assert seen == EXPECTED_OP_PAIRS, f"Missing (kind, outcome) pairs: {EXPECTED_OP_PAIRS - seen}"


@pytest.mark.parametrize("trace_slot", TRACE_SLOTS)
async def test_task_claim_itf_trace_conformance(
    tmp_path: pathlib.Path,
    task_claim_traces: dict[str, pathlib.Path],
    trace_slot: str,
) -> None:
    """Replay every freshly exported TaskClaim ITF trace against live Sourdough services."""
    payload = json.loads(task_claim_traces[trace_slot].read_text(encoding="utf-8"))
    states = payload["states"]
    assert isinstance(states, list)
    assert len(states) >= 2
    harness = _TaskClaimMbtHarness(tmp_path)
    try:
        await harness.bootstrap()
        harness.assert_matches_state(states[0], step_idx=0)
        for idx, state in enumerate(states[1:], start=1):
            await harness.apply_step(state["lastOp"])
            harness.assert_matches_state(state, step_idx=idx)
    finally:
        harness.close()
