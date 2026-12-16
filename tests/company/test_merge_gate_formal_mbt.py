"""Live Model-Based Conformance Tests replaying Quint ITF traces against real MergeGate + Git."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import subprocess
import threading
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
from sourdough.company.merge_gate import MergeGate
from sourdough.company.outbound import OutboundExecutor
from sourdough.company.proposals import ProposalService
from sourdough.company.scheduler import Scheduler
from sourdough.company.tasks import steer_task
from sourdough.domain.clock import FixedClock, now_utc_str
from sourdough.domain.errors import ConflictError, NotFoundError, PausedError
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.egress import OutboundGateway
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber
from tests.sandbox_helpers import LocalSubprocessSandbox

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from scripts.verify_formal import QuintTarget

    from sourdough.domain.ports import WorkerPort
    from sourdough.domain.types import HarnessKind, TaskMode

pytestmark = pytest.mark.formal_mbt

TARGET: Final[QuintTarget] = get_target("merge_gate")
TRACE_SLOTS: Final[tuple[str, ...]] = trace_slot_names(TARGET)
CHARTER_INITIAL: Final[str] = "# Formal MergeGate Co\nInitial charter.\n"
REQUIRED_OP_KINDS: Final[frozenset[str]] = frozenset(
    {
        "init",
        "founder_steer",
        "external_main_advance",
        "worker_reclaim_queued",
        "normal_stale_reject",
        "worker_submit_open_proposal",
        "founder_reject_proposal",
        "normal_phase_a",
        "founder_approve_gated_phase_a",
        "founder_approve_gated_stale_reject",
        "phase_b_git_merge",
        "phase_c_sqlite_commit",
        "server_crash_recover",
        "undo_git_step",
        "undo_sqlite_commit",
        "idempotent_undo_replay",
        "pause_company",
        "resume_company",
    }
)
REQUIRED_CRASH_SEAMS: Final[frozenset[str]] = frozenset(
    {"phase_a_done", "phase_b_done", "undo_git_done"}
)


class _SimulatedCrashError(RuntimeError):
    """Deterministic crash injected between SQLite WAL and bare `workspace.git` phases."""


class _NoopMcpRegistry:
    """Minimal `McpSessionRegistry` stub for running real `Scheduler.recover_on_startup()`."""

    def issue_session_token(
        self,
        *,
        session_id: str,
        task_id: str,
        agent_id: str,
        mode: TaskMode,
        clone_dir: pathlib.Path,
    ) -> str:
        _ = (session_id, task_id, agent_id, mode, clone_dir)
        return "unused-token"

    def revoke_session(self, session_id: str) -> None:
        _ = session_id

    def revoke_all(self) -> int:
        return 0


def _unused_worker_factory(_harness: HarnessKind) -> WorkerPort:
    raise AssertionError("recover_on_startup must not spawn worker processes")


def _itf_int(raw: object) -> int:
    if isinstance(raw, dict) and "#bigint" in raw:
        return int(str(raw["#bigint"]))
    assert isinstance(raw, int)
    return raw


def _git_first_parent_count(bare_dir: pathlib.Path) -> int:
    proc = subprocess.run(
        ["git", "rev-list", "--first-parent", "--count", "refs/heads/main"],
        cwd=str(bare_dir),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return int(proc.stdout.strip())


def _git_merge_second_parent(bare_dir: pathlib.Path, merge_sha: str) -> str:
    proc = subprocess.run(
        ["git", "rev-parse", f"{merge_sha}^2"],
        cwd=str(bare_dir),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return proc.stdout.strip().lower()


def _git_commits_with_trailer(bare_dir: pathlib.Path, trailer_line: str) -> list[str]:
    proc = subprocess.run(
        ["git", "log", "--first-parent", "--format=%H%x1e%B%x1d", "refs/heads/main"],
        cwd=str(bare_dir),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    matches: list[str] = []
    for record in proc.stdout.split("\x1d"):
        stripped = record.strip()
        if not stripped:
            continue
        commit_sha, _, body = stripped.partition("\x1e")
        if any(line.strip() == trailer_line for line in body.splitlines()):
            matches.append(commit_sha.strip().lower())
    return matches


class _ControllableGitWorkspace(GitWorkspace):
    """Real bare `GitWorkspace` exposing deterministic crash seams between Phase A/B/C and Undo."""

    def __init__(self, company_dir: pathlib.Path) -> None:
        super().__init__(company_dir)
        self.reset_seams()

    def reset_seams(self) -> None:
        """Reset all synchronization events before starting a new in-flight operation."""
        self.crash_now = False
        self.gate_undo_seam = False
        self.entered_before_git_merge = threading.Event()
        self.proceed_to_git_merge = threading.Event()
        self.entered_after_git_merge = threading.Event()
        self.proceed_to_phase_c = threading.Event()
        self.entered_after_undo_git = threading.Event()
        self.proceed_to_undo_sqlite = threading.Event()
        self.last_merge_sha: str | None = None
        self.last_revert_sha: str | None = None

    def trigger_crash(self) -> None:
        """Release any blocked seam thread with `_SimulatedCrashError`."""
        self.crash_now = True
        self.proceed_to_git_merge.set()
        self.proceed_to_phase_c.set()
        self.proceed_to_undo_sqlite.set()

    def merge_into_main(
        self,
        *,
        checked_sha: str,
        expected_main_sha: str,
        merge_id: str,
        task_id: str,
        summary: str,
        agent_id: str | None = None,
        session_id: str | None = None,
        reviewed_by: Sequence[str] = (),
    ) -> str:
        self.entered_before_git_merge.set()
        assert self.proceed_to_git_merge.wait(timeout=5.0), "Timed out waiting for Phase B release"
        if self.crash_now:
            raise _SimulatedCrashError("simulated crash between Phase A and Phase B")
        merge_sha = super().merge_into_main(
            checked_sha=checked_sha,
            expected_main_sha=expected_main_sha,
            merge_id=merge_id,
            task_id=task_id,
            summary=summary,
            agent_id=agent_id,
            session_id=session_id,
            reviewed_by=reviewed_by,
        )
        self.last_merge_sha = merge_sha
        self.entered_after_git_merge.set()
        assert self.proceed_to_phase_c.wait(timeout=5.0), "Timed out waiting for Phase C release"
        if self.crash_now:
            raise _SimulatedCrashError("simulated crash between Phase B and Phase C")
        return merge_sha

    def revert_merge_commit(self, *, merge_sha: str, expected_main_sha: str, reason: str) -> str:
        revert_sha = super().revert_merge_commit(
            merge_sha=merge_sha, expected_main_sha=expected_main_sha, reason=reason
        )
        self.last_revert_sha = revert_sha
        if self.gate_undo_seam:
            self.entered_after_undo_git.set()
            assert self.proceed_to_undo_sqlite.wait(timeout=5.0), "Timed out waiting for Undo C"
            if self.crash_now:
                raise _SimulatedCrashError("simulated crash between Undo Git and Undo SQLite")
        return revert_sha

    def find_revert_commit_for_merge(self, merge_sha: str) -> str | None:
        existing = super().find_revert_commit_for_merge(merge_sha)
        if existing is not None and self.gate_undo_seam:
            self.last_revert_sha = existing
            self.entered_after_undo_git.set()
            assert self.proceed_to_undo_sqlite.wait(timeout=5.0), "Timed out waiting for Undo C"
            if self.crash_now:
                raise _SimulatedCrashError("simulated crash after finding existing Undo Git revert")
        return existing


class _MergeGateMbtHarness:
    """Live Sourdough driver mapping Quint `merge_gate` steps 1:1 to SQLite + bare Git."""

    def __init__(self, tmp_path: pathlib.Path) -> None:
        self.tmp_path = tmp_path
        self.clock = FixedClock(datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC))
        self.ids = Uuid7IdGenerator()
        self.db = CompanyDatabase(tmp_path)
        self.scrubber = SecretScrubber(())
        self.vault = LocalAesGcmSecretStore(tmp_path)
        self.git_reader = GitWorkspace(tmp_path)
        self.ws = _ControllableGitWorkspace(tmp_path)
        self.company, self.gate, self.proposals, self.scheduler = self._build_services(self.ws)
        self.agent_id = ""
        self.task_id = ""
        self.session_id = ""
        self.path_kind = "normal"
        self.revision_counter = 0
        self.proposal_ver_counter = 0
        self.external_counter = 0
        self.inflight_task: asyncio.Task[object] | None = None
        self.active_proposal_id: str | None = None
        self.pinned_sha_by_ver: dict[int, str] = {}
        self.merged_content = ""
        self.expected_live_seq = 0
        self.worker_seen_live_seq = 0
        self.expected_git_main_commits = 1

    def _build_services(
        self, ws: _ControllableGitWorkspace
    ) -> tuple[CompanyService, MergeGate, ProposalService, Scheduler]:
        comp = CompanyService(
            db=self.db,
            git_ws=ws,
            secret_store=self.vault,
            scrubber=self.scrubber,
            clock=self.clock,
            ids=self.ids,
        )
        sandbox = LocalSubprocessSandbox()
        gate = MergeGate(company=comp, sandbox=sandbox)
        gw = OutboundGateway(scrubber=self.scrubber, is_production=False, allow_dev_loopback=True)
        outbound = OutboundExecutor(company=comp, egress=gw)
        props = ProposalService(company=comp, merge_gate=gate, outbound=outbound)
        sched = Scheduler(
            company=comp,
            merge_gate=gate,
            proposals=props,
            sandbox=sandbox,
            worker_factory=_unused_worker_factory,
            mcp_registry=_NoopMcpRegistry(),
            mcp_url="http://127.0.0.1:0/mcp",
        )
        return comp, gate, props, sched

    async def bootstrap(self, path_kind: str) -> None:
        self.path_kind = path_kind
        await self.company.init_company(
            name="Formal MergeGate Co",
            charter_md=CHARTER_INITIAL,
            policy={"max_submit_attempts_per_session": 10},
        )
        ag = self.company.create_agent(
            slug="builder",
            name="Builder",
            harness="scripted",
            model="test-model",
            writable_path_globs=("src/**", "COMPANY.md"),
        )
        self.agent_id = str(ag["agent_id"])
        base_sha = self.git_reader.main_sha()
        self.task_id = self.ids.new_id("task")
        self.session_id = self.ids.new_id("session")
        now = now_utc_str(self.clock)
        with self.db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, parent_task_id, agent_id, trigger_id, title, "
                "instructions, updates_json, latest_update_seq, mode, priority, depth, status, "
                "target_sha, base_sha, head_sha, created_at, updated_at) VALUES (?, NULL, ?, NULL, "
                "'Formal Task', 'Execute work', '[]', 0, 'standard', 1, 0, 'running', NULL, ?, "
                "NULL, ?, ?)",
                (self.task_id, self.agent_id, base_sha, now, now),
            )
            log_path = str(self.tmp_path / "mbt-session.jsonl")
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                "status, submit_attempts, started_at, cost_basis, log_path) VALUES (?, ?, ?, "
                "'scripted', 'test-model', 'standard', 'running', 0, ?, 'harness_reported', ?)",
                (self.session_id, self.task_id, self.agent_id, now, log_path),
            )

    def _task_row(self) -> dict[str, object]:
        with self.db.read_tx() as tx:
            row = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (self.task_id,))
        assert row is not None
        return dict(row)

    def _latest_proposal_row(self) -> dict[str, object] | None:
        with self.db.read_tx() as tx:
            row = tx.fetchone(
                "SELECT * FROM proposals WHERE task_id = ? ORDER BY rowid DESC LIMIT 1",
                (self.task_id,),
            )
        return dict(row) if row is not None else None

    def _prepare_worker_edit(self) -> pathlib.Path:
        self.revision_counter += 1
        task = self._task_row()
        ref_sha = str(task["base_sha"] or self.git_reader.main_sha())
        clone = self.git_reader.prepare_worker_clone(
            f"{self.session_id}-r{self.revision_counter}", mode="standard", ref_sha=ref_sha
        )
        if self.path_kind == "protected":
            content = f"# Formal MergeGate Co\nProtected revision {self.revision_counter}.\n"
            (clone / "COMPANY.md").write_text(content, encoding="utf-8")
        else:
            (clone / "src").mkdir(exist_ok=True)
            content = f"normal deliverable revision {self.revision_counter}\n"
            (clone / "src" / "work.txt").write_text(content, encoding="utf-8")
        self.merged_content = content
        return clone

    async def _wait_event(self, ev: threading.Event) -> None:
        deadline = asyncio.get_running_loop().time() + 5.0
        while not ev.is_set():
            if self.inflight_task is not None and self.inflight_task.done():
                self.inflight_task.result()
                raise AssertionError("Inflight task finished before reaching expected seam")
            if asyncio.get_running_loop().time() > deadline:
                raise TimeoutError("Timed out waiting for ControllableGitWorkspace seam event")
            await asyncio.sleep(0.005)

    async def _op_founder_steer(self) -> None:
        res = steer_task(self.company, task_id=self.task_id, note=f"Steer {self.expected_live_seq}")
        self.expected_live_seq += 1
        assert res["latest_update_seq"] == self.expected_live_seq

    async def _op_external_main_advance(self) -> None:
        self.external_counter += 1
        await asyncio.to_thread(
            self.git_reader.write_protected_file,
            rel_path=f"external/note_{self.external_counter}.txt",
            content=f"external advance {self.external_counter}\n",
            message=f"chore: external advance {self.external_counter}",
        )
        self.expected_git_main_commits += 1

    async def _op_worker_reclaim_queued(self) -> None:
        now = now_utc_str(self.clock)
        with self.db.write_tx() as tx:
            tx.execute(
                "UPDATE sessions SET status = 'completed', finished_at = COALESCE(finished_at, ?) "
                "WHERE task_id = ? AND status = 'running'",
                (now, self.task_id),
            )
            cur = tx.execute(
                "UPDATE tasks SET status = 'running', updated_at = ? "
                "WHERE task_id = ? AND status = 'queued'",
                (now, self.task_id),
            )
            assert cur.rowcount == 1
            sid = self.ids.new_id("session")
            log_path = str(self.tmp_path / f"mbt-{sid}.jsonl")
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                "status, submit_attempts, started_at, cost_basis, log_path) VALUES (?, ?, ?, "
                "'scripted', 'test-model', 'standard', 'running', 0, ?, 'harness_reported', ?)",
                (sid, self.task_id, self.agent_id, now, log_path),
            )
            self.session_id = sid
        self.worker_seen_live_seq = self.expected_live_seq

    async def _op_normal_stale_reject(self) -> None:
        clone = self._prepare_worker_edit()
        assert self.worker_seen_live_seq < self.expected_live_seq
        res = await self.gate.submit_from_worker(
            session_id=self.session_id,
            task_id=self.task_id,
            clone_dir=clone,
            summary=f"Stale submit rev {self.revision_counter}",
            expected_update_seq=self.worker_seen_live_seq,
        )
        assert res.status == "stale_context"
        assert res.latest_update_seq == self.expected_live_seq
        self.worker_seen_live_seq = res.latest_update_seq

    async def _op_worker_submit_open_proposal(self) -> None:
        clone = self._prepare_worker_edit()
        res = await self.gate.submit_from_worker(
            session_id=self.session_id,
            task_id=self.task_id,
            clone_dir=clone,
            summary=f"Protected change rev {self.revision_counter}",
            expected_update_seq=self.worker_seen_live_seq,
        )
        assert res.status == "proposal_opened"
        assert res.proposal_id is not None
        assert res.checked_sha is not None
        self.proposal_ver_counter += 1
        self.active_proposal_id = res.proposal_id
        self.pinned_sha_by_ver[self.proposal_ver_counter] = res.checked_sha

    async def _op_founder_reject_proposal(self) -> None:
        prop = self._latest_proposal_row()
        assert prop is not None
        await self.proposals.resolve_proposal(
            proposal_id=str(prop["proposal_id"]),
            action="reject",
            expected_payload_sha256=str(prop["payload_sha256"]),
            resolution_note="Rejected in MBT",
        )

    async def _op_normal_phase_a(self) -> None:
        clone = self._prepare_worker_edit()
        self.ws.reset_seams()
        self.inflight_task = asyncio.create_task(
            self.gate.submit_from_worker(
                session_id=self.session_id,
                task_id=self.task_id,
                clone_dir=clone,
                summary=f"Normal change rev {self.revision_counter}",
                expected_update_seq=self.worker_seen_live_seq,
            )
        )
        await self._wait_event(self.ws.entered_before_git_merge)

    async def _op_founder_approve_gated_phase_a(self) -> None:
        prop = self._latest_proposal_row()
        assert prop is not None
        self.ws.reset_seams()
        self.inflight_task = asyncio.create_task(
            self.proposals.resolve_proposal(
                proposal_id=str(prop["proposal_id"]),
                action="approve",
                expected_payload_sha256=str(prop["payload_sha256"]),
                resolution_note="Approved fresh gated merge in MBT",
            )
        )
        await self._wait_event(self.ws.entered_before_git_merge)

    async def _op_founder_approve_gated_stale_reject(self) -> None:
        prop = self._latest_proposal_row()
        assert prop is not None
        res = await self.proposals.resolve_proposal(
            proposal_id=str(prop["proposal_id"]),
            action="approve",
            expected_payload_sha256=str(prop["payload_sha256"]),
            resolution_note="Approve stale gated merge in MBT",
        )
        assert res["merge_status"] == "rejected"
        self.expected_live_seq += 1
        updates = json.loads(str(self._task_row()["updates_json"]))
        assert isinstance(updates, list)
        assert updates
        assert "stale_context" in str(updates[-1]["text"])

    async def _op_phase_b_git_merge(self) -> None:
        assert self.inflight_task is not None
        self.ws.proceed_to_git_merge.set()
        await self._wait_event(self.ws.entered_after_git_merge)
        self.expected_git_main_commits += 1

    async def _op_phase_c_sqlite_commit(self) -> None:
        assert self.inflight_task is not None
        self.ws.proceed_to_phase_c.set()
        await self.inflight_task
        self.inflight_task = None

    async def _op_server_crash_recover(self, detail: str) -> None:
        had_orphan_prop = False
        if detail == "phase_a_done":
            prop = self._latest_proposal_row()
            if (
                prop is not None
                and str(prop["status"]) == "approved"
                and str(prop["fulfillment_status"]) == "pending"
            ):
                had_orphan_prop = True
        assert self.inflight_task is not None
        self.ws.trigger_crash()
        with pytest.raises(_SimulatedCrashError):
            await self.inflight_task
        self.inflight_task = None
        # Fresh service instances emulate cold restart via real `Scheduler.recover_on_startup()`.
        self.ws = _ControllableGitWorkspace(self.tmp_path)
        self.company, self.gate, self.proposals, self.scheduler = self._build_services(self.ws)
        await self.scheduler.recover_on_startup()
        if had_orphan_prop:
            self.expected_live_seq += 1

    async def _op_undo_git_step(self) -> None:
        task = self._task_row()
        rollback_sha = str(task["rollback_sha"] or "")
        already_in_git = self.git_reader.find_revert_commit_for_merge(rollback_sha) is not None
        self.ws.reset_seams()
        self.ws.gate_undo_seam = True
        self.inflight_task = asyncio.create_task(
            self.gate.undo_task_merge(task_id=self.task_id, reason="Founder undo in MBT")
        )
        await self._wait_event(self.ws.entered_after_undo_git)
        if not already_in_git:
            self.expected_git_main_commits += 1

    async def _op_undo_sqlite_commit(self) -> None:
        assert self.inflight_task is not None
        self.ws.proceed_to_undo_sqlite.set()
        res = await self.inflight_task
        assert isinstance(res, dict)
        assert res["already_undone"] is False
        self.inflight_task = None
        self.ws.gate_undo_seam = False

    async def _op_idempotent_undo_replay(self) -> None:
        self.ws.gate_undo_seam = False
        res = await self.gate.undo_task_merge(task_id=self.task_id, reason="Repeat undo in MBT")
        assert res["already_undone"] is True

    async def _op_pause_company(self) -> None:
        was_running = str(self._task_row()["status"]) == "running"
        await self.company.pause_company(reason="MBT 0ms pause")
        if was_running:
            self.expected_live_seq += 1

    async def _op_resume_company(self) -> None:
        await self.company.resume_company()

    async def apply_step(self, op: Mapping[str, object]) -> None:
        kind = str(op["kind"])
        detail = str(op["detail"])
        if kind == "server_crash_recover":
            await self._op_server_crash_recover(detail)
            return
        handlers = {
            "founder_steer": self._op_founder_steer,
            "external_main_advance": self._op_external_main_advance,
            "worker_reclaim_queued": self._op_worker_reclaim_queued,
            "normal_stale_reject": self._op_normal_stale_reject,
            "worker_submit_open_proposal": self._op_worker_submit_open_proposal,
            "founder_reject_proposal": self._op_founder_reject_proposal,
            "normal_phase_a": self._op_normal_phase_a,
            "founder_approve_gated_phase_a": self._op_founder_approve_gated_phase_a,
            "founder_approve_gated_stale_reject": self._op_founder_approve_gated_stale_reject,
            "phase_b_git_merge": self._op_phase_b_git_merge,
            "phase_c_sqlite_commit": self._op_phase_c_sqlite_commit,
            "undo_git_step": self._op_undo_git_step,
            "undo_sqlite_commit": self._op_undo_sqlite_commit,
            "idempotent_undo_replay": self._op_idempotent_undo_replay,
            "pause_company": self._op_pause_company,
            "resume_company": self._op_resume_company,
        }
        assert kind in handlers, f"Unhandled MergeGate ITF op kind: {kind}"
        await handlers[kind]()

    def assert_state_matches(self, q_state: Mapping[str, object], step_idx: int) -> None:
        comp = self.company.get_company()
        assert str(comp["status"]) == str(q_state["companyStatus"]), f"step {step_idx}"
        assert (self.inflight_task is not None) == (str(q_state["inflightPhase"]) != "idle"), (
            f"step {step_idx}"
        )

        task = self._task_row()
        live_seq = int(str(task["latest_update_seq"]))
        assert str(task["status"]) == str(q_state["taskStatus"]), f"step {step_idx}"
        assert live_seq == self.expected_live_seq, f"step {step_idx}"
        assert live_seq >= _itf_int(q_state["latestUpdateSeq"]), f"step {step_idx}"

        want_pending = _itf_int(q_state["pendingMergeId"]) != 0
        assert (task["pending_merge_id"] is not None) == want_pending, f"step {step_idx}"

        want_rollback = _itf_int(q_state["rollbackMergeId"]) != 0
        assert (task["rollback_sha"] is not None) == want_rollback, f"step {step_idx}"

        want_reverted = bool(q_state["revertedRecorded"])
        assert (task["reverted_sha"] is not None) == want_reverted, f"step {step_idx}"

        # Proposal parity + freshness bisimulation + pinned checked_sha check
        prop = self._latest_proposal_row()
        want_p_status = str(q_state["proposalStatus"])
        want_p_fulfill = str(q_state["proposalFulfillment"])
        if want_p_status == "none":
            assert prop is None, f"step {step_idx}"
        else:
            assert prop is not None, f"step {step_idx}"
            assert str(prop["status"]) == want_p_status, f"step {step_idx}"
            assert str(prop["fulfillment_status"]) == want_p_fulfill, f"step {step_idx}"
            if want_p_status == "pending":
                payload = json.loads(str(prop["payload_json"]))
                live_fresh = int(payload["expected_update_seq"]) == live_seq
                model_fresh = _itf_int(q_state["proposalPinnedSeq"]) == _itf_int(
                    q_state["latestUpdateSeq"]
                )
                assert live_fresh == model_fresh, f"step {step_idx}"
                pinned_ver = _itf_int(q_state["proposalPinnedSha"])
                assert str(payload["checked_sha"]) == self.pinned_sha_by_ver[pinned_ver], (
                    f"step {step_idx}"
                )

        # Real bare workspace.git two-store parity!
        assert _git_first_parent_count(self.git_reader.bare_dir) == (
            self.expected_git_main_commits
        ), f"step {step_idx}: unexpected first-parent commit count on refs/heads/main"
        want_git_merged = _itf_int(q_state["gitMergedId"]) != 0
        want_revert_count = _itf_int(q_state["gitRevertCount"])
        merge_shas = _git_commits_with_trailer(
            self.git_reader.bare_dir, f"Sourdough-Task-Id: {self.task_id}"
        )
        assert len(merge_shas) == (1 if want_git_merged else 0), f"step {step_idx}"

        if want_pending and task["pending_merge_id"] is not None:
            found_merge = self.git_reader.find_merge_commit_by_id(str(task["pending_merge_id"]))
            assert (found_merge is not None) == want_git_merged, f"step {step_idx}"

        if want_git_merged:
            actual_merge_sha = merge_shas[0]
            if task["rollback_sha"] is not None:
                assert str(task["rollback_sha"]) == actual_merge_sha, f"step {step_idx}"
            if self.path_kind == "protected":
                want_sha_ver = _itf_int(q_state["gitMergedSha"])
                assert (
                    _git_merge_second_parent(self.git_reader.bare_dir, actual_merge_sha)
                    == self.pinned_sha_by_ver[want_sha_ver]
                ), f"step {step_idx}: SHA pin mismatch"
            revert_shas = _git_commits_with_trailer(
                self.git_reader.bare_dir, f"Sourdough-Revert-Of: {actual_merge_sha}"
            )
            assert len(revert_shas) == want_revert_count, f"step {step_idx}"
            assert len(revert_shas) <= 1, f"step {step_idx}: AtMostOnceRevert violated on main"
            main_sha = self.git_reader.main_sha()
            if want_revert_count == 0:
                target_path = "COMPANY.md" if self.path_kind == "protected" else "src/work.txt"
                assert self.git_reader.read_file_at_ref(main_sha, target_path) == (
                    self.merged_content
                )
            elif self.path_kind == "protected":
                assert self.git_reader.read_file_at_ref(main_sha, "COMPANY.md") == CHARTER_INITIAL
            else:
                with pytest.raises(NotFoundError):
                    self.git_reader.read_file_at_ref(main_sha, "src/work.txt")

        if want_reverted and task["rollback_sha"] is not None:
            assert self.git_reader.find_revert_commit_for_merge(str(task["rollback_sha"])) == str(
                task["reverted_sha"]
            )

    async def close(self) -> None:
        self.ws.trigger_crash()
        if self.inflight_task is not None:
            with contextlib.suppress(BaseException):
                await self.inflight_task
            self.inflight_task = None
        self.db.close()


@pytest.fixture(scope="session")
def merge_gate_traces(tmp_path_factory: pytest.TempPathFactory) -> dict[str, pathlib.Path]:
    """Resolve freshly exported ITF traces from `verify_formal.py` or generate them on the fly."""
    env_dir = os.environ.get(TRACES_ENV_VAR)
    if env_dir:
        base = pathlib.Path(env_dir)
        traces = {slot: base / f"{TARGET.name}_{slot}.itf.json" for slot in TRACE_SLOTS}
        missing = [slot for slot, path in traces.items() if not path.is_file()]
        assert not missing, f"Missing exported ITF traces in {base}: {missing}"
        return traces
    return export_target_traces(TARGET, tmp_path_factory.mktemp("merge_gate_itf"))


def test_merge_gate_itf_traces_cover_all_protocol_ops(
    merge_gate_traces: dict[str, pathlib.Path],
) -> None:
    """Guard against trace-export coverage gaps across ops, path kinds, seams, & rev-2 SHA pins."""
    assert len(merge_gate_traces) >= 14
    seen_ops: set[str] = set()
    seen_seams: set[str] = set()
    seen_paths: set[str] = set()
    saw_protected_phase_b_crash = False
    saw_protected_rev2_merge = False
    saw_post_crash_undo_reuse = False
    for path in merge_gate_traces.values():
        data = json.loads(path.read_text(encoding="utf-8"))
        for st in data["states"]:
            op = st["lastOp"]
            kind = str(op["kind"])
            pk = str(st["pathKind"])
            seen_ops.add(kind)
            seen_paths.add(pk)
            if kind == "server_crash_recover":
                detail = str(op["detail"])
                seen_seams.add(detail)
                if pk == "protected" and detail == "phase_b_done":
                    saw_protected_phase_b_crash = True
            if kind == "undo_git_step" and str(op["detail"]) == "reuse":
                saw_post_crash_undo_reuse = True
            if (
                pk == "protected"
                and st["taskStatus"] == "done"
                and _itf_int(st["gitMergedSha"]) == 2
            ):
                saw_protected_rev2_merge = True
    assert seen_ops == REQUIRED_OP_KINDS, f"Missing op kinds: {REQUIRED_OP_KINDS - seen_ops}"
    assert seen_seams == REQUIRED_CRASH_SEAMS, (
        f"Missing crash seams: {REQUIRED_CRASH_SEAMS - seen_seams}"
    )
    assert seen_paths == {"normal", "protected"}
    assert saw_protected_phase_b_crash, "Protected Phase-B crash recovery not covered in ITF traces"
    assert saw_protected_rev2_merge, "Protected rev-2 SHA-pinned merge not covered in ITF traces"
    assert saw_post_crash_undo_reuse, "Post-crash undo reuse branch not covered in ITF traces"


@pytest.mark.parametrize("trace_slot", TRACE_SLOTS)
async def test_merge_gate_conforms_to_formal_itf_trace(
    trace_slot: str,
    merge_gate_traces: dict[str, pathlib.Path],
    tmp_path: pathlib.Path,
) -> None:
    """Replay each freshly exported Quint ITF trace step-by-step against SQLite + bare Git."""
    trace_path = merge_gate_traces[trace_slot]
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    states: list[dict[str, object]] = trace["states"]
    assert len(states) >= 2

    init_state = states[0]
    harness = _MergeGateMbtHarness(tmp_path)
    try:
        await harness.bootstrap(str(init_state["pathKind"]))
        harness.assert_state_matches(init_state, step_idx=0)
        for idx, state in enumerate(states[1:], start=1):
            op = state["lastOp"]
            assert isinstance(op, dict)
            await harness.apply_step(op)
            harness.assert_state_matches(state, step_idx=idx)
    finally:
        await harness.close()


async def test_merge_gate_active_negative_stale_paused_and_inflight_probes(
    tmp_path: pathlib.Path,
) -> None:
    """Active negative probes: stale normal submit, paused approve, and premature undo."""
    harness = _MergeGateMbtHarness(tmp_path)
    try:
        await harness.bootstrap("normal")
        await harness._op_founder_steer()
        clone = harness._prepare_worker_edit()
        main_before = harness.git_reader.main_sha()
        stale_res = await harness.gate.submit_from_worker(
            session_id=harness.session_id,
            task_id=harness.task_id,
            clone_dir=clone,
            summary="Stale normal submit",
            expected_update_seq=0,
        )
        assert stale_res.status == "stale_context"
        assert stale_res.latest_update_seq == 1
        assert harness.git_reader.main_sha() == main_before
        assert harness._task_row()["pending_merge_id"] is None

        # Refresh worker_seen_live_seq, enter Phase A, crash before Phase B -> Undo fails closed.
        harness.worker_seen_live_seq = 1
        await harness._op_normal_phase_a()
        harness.ws.trigger_crash()
        assert harness.inflight_task is not None
        with pytest.raises(_SimulatedCrashError):
            await harness.inflight_task
        harness.inflight_task = None
        assert harness._task_row()["pending_merge_id"] is not None
        with pytest.raises(ConflictError, match="unrecovered pending merge"):
            await harness.gate.undo_task_merge(task_id=harness.task_id, reason="Premature undo")
    finally:
        await harness.close()

    # Separate protected harness: approving gated_merge while company is paused raises PausedError.
    p_dir = tmp_path / "protected-paused"
    p_dir.mkdir()
    p_harness = _MergeGateMbtHarness(p_dir)
    try:
        await p_harness.bootstrap("protected")
        await p_harness._op_worker_submit_open_proposal()
        await p_harness._op_pause_company()
        prop = p_harness._latest_proposal_row()
        assert prop is not None
        main_before = p_harness.git_reader.main_sha()
        with pytest.raises(PausedError):
            await p_harness.proposals.resolve_proposal(
                proposal_id=str(prop["proposal_id"]),
                action="approve",
                expected_payload_sha256=str(prop["payload_sha256"]),
                resolution_note="Should fail while paused",
            )
        after_prop = p_harness._latest_proposal_row()
        assert after_prop is not None
        assert str(after_prop["status"]) == "pending"
        assert p_harness.git_reader.main_sha() == main_before
    finally:
        await p_harness.close()
