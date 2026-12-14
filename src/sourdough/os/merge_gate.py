"""L2 Deterministic `$0`-LLM Merge Gate, isolated checks, 3-phase CAS merge, and `[Undo]`."""

from __future__ import annotations

import asyncio
import json
import shutil
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

from sourdough.kernel import policy as kp
from sourdough.kernel.clock import now_utc_str
from sourdough.kernel.errors import ConflictError, InvariantError, NotFoundError, ValidationError

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Coroutine, Sequence

    from sourdough.boundary.db import ReadSqlTx, SqlTx
    from sourdough.kernel.ports import SandboxProvider
    from sourdough.kernel.types import CompanyPolicy
    from sourdough.os.company import CompanyService

_MAX_CHECK_DIAG_CHARS: Final[int] = 8192

SubmitOutcome = Literal[
    "merged",
    "rejected",
    "stale_context",
    "unresolved_children",
    "proposal_opened",
    "review_requested",
]


@dataclass(frozen=True, slots=True)
class MergeGateResult:
    """Structured deterministic response returned to a live worker or proposal fulfillment."""

    status: SubmitOutcome
    checked_sha: str | None = None
    merge_sha: str | None = None
    proposal_id: str | None = None
    review_task_id: str | None = None
    latest_update_seq: int | None = None
    missed_updates: tuple[dict[str, object], ...] = ()
    failed_checks: tuple[dict[str, object], ...] = ()
    message: str = ""


@dataclass(frozen=True, slots=True)
class _GatedReq:
    task_id: str
    session_id: str
    main_sha: str
    checked_sha: str
    changed_paths: Sequence[str]
    gated_paths: Sequence[str]
    expected_update_seq: int
    summary: str


@dataclass(frozen=True, slots=True)
class _PublishReq:
    task_id: str
    checked_sha: str
    expected_main_sha: str
    expected_update_seq: int | None
    summary: str
    changed_paths: Sequence[str] = ()
    session_id: str | None = None
    proposal_id: str | None = None


def _reject(
    name: str, stderr: str, message: str, *, checked_sha: str | None = None
) -> MergeGateResult:
    return MergeGateResult(
        status="rejected",
        checked_sha=checked_sha,
        failed_checks=({"name": name, "passed": False, "stderr": stderr},),
        message=message,
    )


class MergeGate:
    """Deterministic `$0`-LLM publication gate with isolated checks, 3-phase CAS merge, and Undo."""

    def __init__(self, *, company: CompanyService, sandbox: SandboxProvider) -> None:
        """Bind `CompanyService` and `SandboxProvider` for air-gapped standing checks."""
        self._company = company
        self._sandbox = sandbox

    def _missed_updates(
        self, task_row: dict[str, object], expected_seq: int
    ) -> tuple[dict[str, object], ...]:
        raw = json.loads(str(task_row["updates_json"]))
        if not isinstance(raw, list):
            return ()
        return tuple(
            u for u in raw if isinstance(u, dict) and int(str(u.get("seq", 0))) > expected_seq
        )

    def _require_active_agent(self, tx: ReadSqlTx, agent_id: str) -> dict[str, object]:
        agent = tx.fetchone("SELECT * FROM agents WHERE agent_id = ?", (agent_id,))
        if agent is None:
            raise InvariantError("missing_agent", "Task references unknown agent.")
        if agent["status"] != "active":
            raise ConflictError("agent_not_active", f"Agent is '{agent['status']}'.")
        return agent

    def _verify_live_worker_tx(
        self, tx: ReadSqlTx, task_id: str, session_id: str, expected_seq: int
    ) -> (
        tuple[CompanyPolicy, dict[str, object], dict[str, object], dict[str, object]]
        | MergeGateResult
    ):
        _, policy = self._company.require_active_company(tx)
        task = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
        if task is None or task["status"] != "running":
            raise ConflictError("task_not_running", "Task is not running.")
        if task["mode"] != "standard":
            raise ValidationError("submit_forbidden_mode", "Only standard tasks may submit.")
        agent = self._require_active_agent(tx, str(task["agent_id"]))
        sess = tx.fetchone("SELECT * FROM sessions WHERE session_id = ?", (session_id,))
        if sess is None or sess["status"] != "running" or sess["task_id"] != task_id:
            raise ConflictError("session_not_running", "Session is not active for this task.")
        open_kids = tx.fetchone(
            "SELECT COUNT(*) AS c FROM tasks WHERE parent_task_id = ? "
            "AND status NOT IN ('done', 'failed', 'cancelled')",
            (task_id,),
        )
        if open_kids is not None and int(str(open_kids["c"])) > 0:
            return MergeGateResult(
                status="unresolved_children",
                message="Cannot submit while child tasks are still active.",
            )
        latest_seq = int(str(task["latest_update_seq"]))
        if expected_seq != latest_seq:
            return MergeGateResult(
                status="stale_context",
                latest_update_seq=latest_seq,
                missed_updates=self._missed_updates(task, expected_seq),
                message="Stale expected_update_seq; read missed_updates and resubmit.",
            )
        return policy, task, agent, sess

    def _verify_approved_proposal_tx(
        self, tx: ReadSqlTx, proposal_id: str, task_id: str, checked_sha: str
    ) -> tuple[dict[str, object], dict[str, object]]:
        self._company.require_active_company(tx)
        prop = tx.fetchone("SELECT * FROM proposals WHERE proposal_id = ?", (proposal_id,))
        if prop is None:
            raise NotFoundError("proposal_not_found", f"Proposal not found: {proposal_id}")
        if (
            prop["action_kind"] != "gated_merge"
            or prop["status"] != "approved"
            or prop["fulfillment_status"] != "pending"
            or prop["task_id"] != task_id
        ):
            raise ConflictError(
                "proposal_not_fulfillable",
                f"Proposal {proposal_id} is not an approved pending gated_merge for {task_id}.",
            )
        payload = json.loads(str(prop["payload_json"]))
        if not isinstance(payload, dict) or payload.get("checked_sha") != checked_sha:
            raise ConflictError("proposal_sha_mismatch", "Proposal checked_sha does not match.")
        task = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
        if task is None or task["status"] != "blocked_proposal":
            raise ConflictError("task_not_blocked_proposal", "Task is not awaiting proposal merge.")
        self._require_active_agent(tx, str(task["agent_id"]))
        return prop, task

    def _check_static_tree_gates(
        self, checked_sha: str, changed_paths: Sequence[str], writable_globs: Sequence[str]
    ) -> list[dict[str, object]]:
        failures: list[dict[str, object]] = []
        unwritable = kp.find_unwritable_paths(changed_paths, writable_globs)
        if unwritable:
            failures.append(
                {
                    "name": "writable_path_globs",
                    "passed": False,
                    "stderr": f"Paths outside writable_path_globs: {', '.join(unwritable)}",
                }
            )
        for path in changed_paths:
            try:
                raw_bytes = self._company.git_ws.read_blob_at_ref(checked_sha, path)
            except NotFoundError:
                continue
            except ValidationError as exc:
                failures.append({"name": "blob_read", "passed": False, "stderr": exc.message})
                continue
            if self._company.scrubber.contains_secret_bytes(raw_bytes):
                msg = f"Potential secret detected in {path}; remove before submitting."
                failures.append({"name": "secret_leak_scan", "passed": False, "stderr": msg})
            low = path.lower()
            if low == ".sourdough/checks.json":
                try:
                    kp.parse_checks_config(raw_bytes.decode("utf-8"))
                except (UnicodeDecodeError, ValidationError) as exc:
                    failures.append({"name": "checks_config", "passed": False, "stderr": str(exc)})
            elif low.startswith("skills/") and low.endswith("/skill.md"):
                try:
                    kp.validate_skill_frontmatter(path, raw_bytes.decode("utf-8"))
                except (UnicodeDecodeError, ValidationError) as exc:
                    failures.append(
                        {"name": "skill_frontmatter", "passed": False, "stderr": str(exc)}
                    )
        return failures

    async def _run_standing_checks(
        self, checked_sha: str, main_sha: str
    ) -> tuple[list[dict[str, object]], bool]:
        """Run pinned `main` checks in fresh per-check clones; return `(failures, conflict)`."""
        gws = self._company.git_ws
        try:
            raw_cfg = await asyncio.to_thread(
                gws.read_file_at_ref, main_sha, ".sourdough/checks.json"
            )
        except NotFoundError:
            return [], False
        try:
            specs = kp.parse_checks_config(raw_cfg)
        except ValidationError as exc:
            return [{"name": "checks_config", "passed": False, "stderr": exc.message}], False
        failures: list[dict[str, object]] = []
        had_conflict = False
        for spec in specs:
            check_dir: pathlib.Path | None = None
            try:
                check_dir = await asyncio.to_thread(
                    gws.prepare_check_worktree, checked_sha=checked_sha, main_sha=main_sha
                )
                res = await self._sandbox.run_airgapped_command(
                    work_dir=check_dir, command=spec.command, timeout_seconds=spec.timeout_seconds
                )
                if res.exit_code != 0 or res.timed_out:
                    scrub = self._company.scrubber.scrub_text
                    failures.append(
                        {
                            "name": spec.name,
                            "passed": False,
                            "exit_code": res.exit_code,
                            "timed_out": res.timed_out,
                            "stdout": scrub(res.stdout)[:_MAX_CHECK_DIAG_CHARS],
                            "stderr": scrub(res.stderr)[:_MAX_CHECK_DIAG_CHARS],
                        }
                    )
            except ConflictError as exc:
                had_conflict = True
                failures.append({"name": "merge_conflict", "passed": False, "stderr": exc.message})
                break
            finally:
                if check_dir is not None:
                    await asyncio.to_thread(shutil.rmtree, check_dir, ignore_errors=True)
        return failures, had_conflict

    def _has_peer_approval_tx(
        self, tx: ReadSqlTx, task_id: str, author_agent_id: str, checked_sha: str
    ) -> bool:
        seen_reviewers: set[str] = set()
        c_upd, c_fid = "", ""
        while True:
            rows, trunc = tx.fetch_bounded(
                "SELECT f.finding_id, f.updated_at, f.agent_id, f.evidence_json "
                "FROM findings f JOIN tasks rt ON rt.task_id = f.task_id "
                "JOIN agents a ON a.agent_id = f.agent_id "
                "WHERE rt.parent_task_id = ? AND rt.mode = 'review' AND rt.target_sha = ? "
                "AND f.agent_id = rt.agent_id AND f.agent_id != ? "
                "AND a.status = 'active' AND f.status != 'dismissed' "
                "AND (? = '' OR f.updated_at < ? OR (f.updated_at = ? AND f.finding_id < ?)) "
                "ORDER BY f.updated_at DESC, f.finding_id DESC",
                (task_id, checked_sha, author_agent_id, c_upd, c_upd, c_upd, c_fid),
                limit=200,
            )
            for row in rows:
                c_upd, c_fid = str(row["updated_at"]), str(row["finding_id"])
                reviewer_id = str(row["agent_id"])
                if reviewer_id in seen_reviewers:
                    continue
                try:
                    ev = json.loads(str(row["evidence_json"]))
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict) or ev.get("reviewed_sha") != checked_sha:
                    continue
                outcome = ev.get("outcome")
                if outcome in {"approved", "changes_requested"}:
                    seen_reviewers.add(reviewer_id)
                    if outcome == "approved":
                        return True
            if not rows or not trunc:
                return False

    def _has_peer_approval(self, task_id: str, author_agent_id: str, checked_sha: str) -> bool:
        with self._company.db.read_tx() as tx:
            return self._has_peer_approval_tx(tx, task_id, author_agent_id, checked_sha)

    def _undo_body(
        self, task_id: str, rev_sha: object, undone_at: object, *, already: bool
    ) -> dict[str, object]:
        return {
            "task_id": task_id,
            "reverted_sha": rev_sha,
            "undone_at": undone_at,
            "already_undone": already,
        }

    def _insert_gated_merge_proposal_tx(
        self, tx: SqlTx, req: _GatedReq, agent_id: str, title: str
    ) -> str:
        payload: dict[str, object] = {
            "task_id": req.task_id,
            "checked_sha": req.checked_sha,
            "base_main_sha": req.main_sha,
            "changed_paths": list(req.changed_paths),
            "protected_paths": list(req.gated_paths),
            "expected_update_seq": req.expected_update_seq,
            "summary": req.summary,
        }
        pid = self._company.ids.new_id("proposal")
        now = now_utc_str(self._company.clock)
        tx.execute(
            "INSERT INTO proposals (proposal_id, task_id, session_id, agent_id, "
            "external_action_id, stop_kind, action_kind, title, summary, base_main_sha, "
            "payload_sha256, payload_json, status, resolution_note, fulfillment_status, "
            "created_at, resolved_at) VALUES (?, ?, ?, ?, NULL, 'authority_expansion', "
            "'gated_merge', ?, ?, ?, ?, ?, 'pending', '', 'none', ?, NULL)",
            (
                pid,
                req.task_id,
                req.session_id,
                agent_id,
                title,
                req.summary,
                req.main_sha,
                kp.compute_proposal_payload_sha256(payload),
                json.dumps(payload, sort_keys=True),
                now,
            ),
        )
        tx.execute(
            "UPDATE tasks SET status = 'blocked_proposal', base_sha = ?, head_sha = ?, "
            "updated_at = ? WHERE task_id = ?",
            (req.checked_sha, req.checked_sha, now, req.task_id),
        )
        self._company.record_audit(
            tx,
            actor_type="agent",
            actor_id=agent_id,
            event_type="proposal.opened",
            resource_type="proposal",
            resource_id=pid,
            detail={"stop_kind": "authority_expansion", "checked_sha": req.checked_sha},
        )
        return pid

    async def _open_gated_merge_proposal(self, req: _GatedReq, title: str) -> MergeGateResult:
        async with self._company.workspace_git_lock:
            with self._company.db.write_tx() as tx:
                guarded = self._verify_live_worker_tx(
                    tx, req.task_id, req.session_id, req.expected_update_seq
                )
                if isinstance(guarded, MergeGateResult):
                    return guarded
                pid = self._insert_gated_merge_proposal_tx(
                    tx, req, str(guarded[1]["agent_id"]), title
                )
        self._company.emit_event("proposal.opened", {"proposal_id": pid, "task_id": req.task_id})
        return MergeGateResult(
            status="proposal_opened",
            checked_sha=req.checked_sha,
            proposal_id=pid,
            message="Protected paths require founder Proposal approval.",
        )

    async def _spawn_peer_review_or_proposal(self, req: _GatedReq) -> MergeGateResult:
        proposal_id: str | None = None
        review_task_id: str | None = None
        async with self._company.workspace_git_lock:
            with self._company.db.write_tx() as tx:
                guarded = self._verify_live_worker_tx(
                    tx, req.task_id, req.session_id, req.expected_update_seq
                )
                if isinstance(guarded, MergeGateResult):
                    return guarded
                policy, task, _, _ = guarded
                agent_id = str(task["agent_id"])
                depth, priority = int(str(task["depth"])), int(str(task["priority"]))
                kids = tx.fetchone(
                    "SELECT COUNT(*) AS c FROM tasks WHERE parent_task_id = ?", (req.task_id,)
                )
                kid_cnt = int(str(kids["c"])) if kids is not None else 0
                peer = tx.fetchone(
                    "SELECT agent_id FROM agents WHERE status = 'active' AND agent_id != ? "
                    "ORDER BY created_at ASC LIMIT 1",
                    (agent_id,),
                )
                if peer is None or depth >= 3 or kid_cnt >= policy.max_children_per_task:
                    title = f"Approve peer-review-gated changes for {task['title']}"
                    proposal_id = self._insert_gated_merge_proposal_tx(tx, req, agent_id, title)
                else:
                    review_task_id = self._company.ids.new_id("task")
                    now = now_utc_str(self._company.clock)
                    instr = (
                        f"Review commit {req.checked_sha} touching {', '.join(req.gated_paths)}. "
                        f"Record a Finding with evidence {{reviewed_sha: '{req.checked_sha}', "
                        "outcome: 'approved' | 'changes_requested'}."
                    )
                    tx.execute(
                        "INSERT INTO tasks (task_id, parent_task_id, agent_id, trigger_id, title, "
                        "instructions, updates_json, latest_update_seq, mode, priority, depth, "
                        "status, target_sha, base_sha, head_sha, created_at, updated_at) "
                        "VALUES (?, ?, ?, NULL, ?, ?, '[]', 0, 'review', ?, ?, 'queued', "
                        "?, ?, NULL, ?, ?)",
                        (
                            review_task_id,
                            req.task_id,
                            str(peer["agent_id"]),
                            f"Clean-room review for {task['title']}",
                            instr,
                            priority,
                            depth + 1,
                            req.checked_sha,
                            req.checked_sha,
                            now,
                            now,
                        ),
                    )
                    tx.execute(
                        "UPDATE tasks SET status = 'waiting_children', base_sha = ?, head_sha = ?, "
                        "updated_at = ? WHERE task_id = ?",
                        (req.checked_sha, req.checked_sha, now, req.task_id),
                    )
                    self._company.record_audit(
                        tx,
                        actor_type="system",
                        actor_id="merge_gate",
                        event_type="task.review_spawned",
                        resource_type="task",
                        resource_id=review_task_id,
                        detail={"parent_task_id": req.task_id, "checked_sha": req.checked_sha},
                    )
        if proposal_id is not None:
            self._company.emit_event(
                "proposal.opened", {"proposal_id": proposal_id, "task_id": req.task_id}
            )
            return MergeGateResult(
                status="proposal_opened",
                checked_sha=req.checked_sha,
                proposal_id=proposal_id,
                message="No distinct active peer/slot available; opened founder Proposal.",
            )
        return MergeGateResult(
            status="review_requested",
            checked_sha=req.checked_sha,
            review_task_id=review_task_id,
            message="Spawned clean-room peer review task.",
        )

    async def _await_shielded[T](self, coro: Coroutine[object, object, T]) -> tuple[T, bool]:
        task = asyncio.create_task(coro)
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        return task.result(), cancelled

    def _revalidate_live_path_gates_tx(
        self,
        tx: ReadSqlTx,
        policy: CompanyPolicy,
        agent: dict[str, object],
        task: dict[str, object],
        req: _PublishReq,
    ) -> MergeGateResult | None:
        globs = tuple(str(g) for g in json.loads(str(agent["writable_path_globs_json"])))
        unwritable = kp.find_unwritable_paths(req.changed_paths, globs)
        if unwritable:
            return _reject(
                "writable_path_globs",
                str(unwritable),
                "Agent writable_path_globs tightened during checks; resubmit.",
                checked_sha=req.checked_sha,
            )
        protected = kp.find_protected_paths(req.changed_paths, policy)
        if protected:
            return _reject(
                "policy_changed",
                str(protected),
                "Protected path policy tightened during checks; resubmit.",
                checked_sha=req.checked_sha,
            )
        peer_paths = kp.find_peer_review_paths(req.changed_paths, policy)
        if peer_paths and not self._has_peer_approval_tx(
            tx, str(task["task_id"]), str(task["agent_id"]), req.checked_sha
        ):
            return _reject(
                "peer_review_required",
                str(peer_paths),
                "Peer review policy tightened during checks; resubmit.",
                checked_sha=req.checked_sha,
            )
        return None

    def _phase_a_intent_tx(
        self, tx: SqlTx, req: _PublishReq, merge_id: str, now_a: str
    ) -> MergeGateResult | None:
        if req.proposal_id is not None:
            _, task = self._verify_approved_proposal_tx(
                tx, req.proposal_id, req.task_id, req.checked_sha
            )
            if (
                req.expected_update_seq is not None
                and int(str(task["latest_update_seq"])) != req.expected_update_seq
            ):
                return MergeGateResult(
                    status="stale_context",
                    checked_sha=req.checked_sha,
                    latest_update_seq=int(str(task["latest_update_seq"])),
                    missed_updates=self._missed_updates(task, req.expected_update_seq),
                    message="Task received updates after proposal was opened.",
                )
        else:
            if req.session_id is None or req.expected_update_seq is None:
                raise InvariantError("missing_session", "session_id & seq required.")
            guarded = self._verify_live_worker_tx(
                tx, req.task_id, req.session_id, req.expected_update_seq
            )
            if isinstance(guarded, MergeGateResult):
                return guarded
            reval = self._revalidate_live_path_gates_tx(tx, guarded[0], guarded[2], guarded[1], req)
            if reval is not None:
                return reval
        tx.execute(
            "UPDATE tasks SET pending_merge_id = ?, head_sha = ?, updated_at = ? WHERE task_id = ?",
            (merge_id, req.checked_sha, now_a, req.task_id),
        )
        return None

    def _commit_phase_c_tx(self, req: _PublishReq, merge_id: str, merge_sha: str) -> None:
        now_c = now_utc_str(self._company.clock)
        receipt = json.dumps(
            {
                "merge_id": merge_id,
                "merge_sha": merge_sha,
                "checked_sha": req.checked_sha,
                "summary": req.summary,
            }
        )
        with self._company.db.write_tx() as tx:
            tx.execute(
                "UPDATE tasks SET status = 'done', head_sha = ?, rollback_sha = ?, "
                "pending_merge_id = NULL, merge_receipt_json = ?, completed_at = ?, "
                "updated_at = ? WHERE task_id = ?",
                (req.checked_sha, merge_sha, receipt, now_c, now_c, req.task_id),
            )
            if req.session_id is not None:
                tx.execute(
                    "UPDATE sessions SET status = 'completed', "
                    "finished_at = COALESCE(finished_at, ?) "
                    "WHERE session_id = ? AND status = 'running'",
                    (now_c, req.session_id),
                )
            if req.proposal_id is not None:
                tx.execute(
                    "UPDATE proposals SET fulfillment_status = 'completed' "
                    "WHERE proposal_id = ? AND status = 'approved'",
                    (req.proposal_id,),
                )
            self._company.record_audit(
                tx,
                actor_type="system",
                actor_id="merge_gate",
                event_type="task.merged",
                resource_type="task",
                resource_id=req.task_id,
                detail={"merge_sha": merge_sha, "checked_sha": req.checked_sha},
            )

    async def _three_phase_publish(self, req: _PublishReq) -> tuple[MergeGateResult, bool]:
        """3-phase separately committed write-ahead intent + shielded CAS Git merge + completion."""
        merge_id = self._company.ids.new_id("audit")
        async with self._company.workspace_git_lock:
            live_main = await asyncio.to_thread(self._company.git_ws.main_sha)
            if live_main != req.expected_main_sha:
                res = _reject(
                    "main_advanced",
                    "main moved.",
                    "main advanced while standing checks ran.",
                    checked_sha=req.checked_sha,
                )
                return res, False
            now_a = now_utc_str(self._company.clock)
            with self._company.db.write_tx() as tx:
                early = self._phase_a_intent_tx(tx, req, merge_id, now_a)
                if early is not None:
                    return early, False
            try:
                merge_sha, caller_cancelled = await self._await_shielded(
                    asyncio.to_thread(
                        self._company.git_ws.merge_into_main,
                        checked_sha=req.checked_sha,
                        expected_main_sha=req.expected_main_sha,
                        merge_id=merge_id,
                        task_id=req.task_id,
                        summary=req.summary,
                    )
                )
            except (ConflictError, ValidationError) as exc:
                with self._company.db.write_tx() as tx:
                    tx.execute(
                        "UPDATE tasks SET pending_merge_id = NULL, updated_at = ? "
                        "WHERE task_id = ?",
                        (now_utc_str(self._company.clock), req.task_id),
                    )
                is_conflict = isinstance(exc, ConflictError) and exc.code == "merge_conflict"
                res = _reject(exc.code, exc.message, exc.message, checked_sha=req.checked_sha)
                return res, is_conflict
            self._commit_phase_c_tx(req, merge_id, merge_sha)
            if caller_cancelled:
                raise asyncio.CancelledError
        self._company.emit_event("task.merged", {"task_id": req.task_id, "merge_sha": merge_sha})
        res = MergeGateResult(
            status="merged",
            checked_sha=req.checked_sha,
            merge_sha=merge_sha,
            message="Verified and merged into main.",
        )
        return res, False

    def _begin_submit_guard(
        self, session_id: str, task_id: str, expected_seq: int
    ) -> tuple[CompanyPolicy, dict[str, object], tuple[str, ...], str] | MergeGateResult:
        if isinstance(expected_seq, bool) or not isinstance(expected_seq, int) or expected_seq < 0:
            raise ValidationError(
                "invalid_update_seq", "expected_update_seq must be a non-negative integer."
            )
        with self._company.db.write_tx() as tx:
            guarded = self._verify_live_worker_tx(tx, task_id, session_id, expected_seq)
            if isinstance(guarded, MergeGateResult):
                return guarded
            policy, task, agent, sess = guarded
            attempts = int(str(sess["submit_attempts"]))
            if attempts >= policy.max_submit_attempts_per_session:
                raise ConflictError("submit_attempts_exceeded", "Maximum submit attempts reached.")
            tx.execute(
                "UPDATE sessions SET submit_attempts = ? WHERE session_id = ?",
                (attempts + 1, session_id),
            )
            writable_globs = tuple(json.loads(str(agent["writable_path_globs_json"])))
            return policy, task, writable_globs, str(task["base_sha"] or "")

    async def submit_from_worker(
        self,
        *,
        session_id: str,
        task_id: str,
        clone_dir: pathlib.Path,
        summary: str,
        expected_update_seq: int,
    ) -> MergeGateResult:
        """Validate, snapshot, check, and publish (or gate) one `standard` worker submission."""
        if self._company.scrubber.contains_secret(summary):
            return _reject(
                "secret_leak_scan",
                "Submission summary contains a potential secret.",
                "Secret detected in submission summary.",
            )
        clean_summary = self._company.scrubber.scrub_text(
            summary.strip() or f"task {task_id} submission"
        )
        guarded = self._begin_submit_guard(session_id, task_id, expected_update_seq)
        if isinstance(guarded, MergeGateResult):
            return guarded
        policy, task, writable_globs, base_sha = guarded
        gws = self._company.git_ws
        main_sha = await asyncio.to_thread(gws.main_sha)
        try:
            snap = await asyncio.to_thread(
                gws.stage_worker_snapshot,
                clone_dir,
                task_id=task_id,
                base_sha=base_sha or main_sha,
                message=clean_summary,
            )
        except ValidationError as exc:
            return _reject(exc.code, exc.message, exc.message)
        checked_sha = snap.commit_sha
        changed = await asyncio.to_thread(gws.list_changed_paths, main_sha, checked_sha)
        if not changed:
            return _reject(
                "empty_submission",
                "Submission has no file changes compared to main.",
                "No file changes detected compared to main.",
                checked_sha=checked_sha,
            )
        static_failures = await asyncio.to_thread(
            self._check_static_tree_gates, checked_sha, changed, writable_globs
        )
        if static_failures:
            return MergeGateResult(
                status="rejected",
                checked_sha=checked_sha,
                failed_checks=tuple(static_failures),
                message="Static policy or secret-leak checks failed.",
            )
        check_failures, _ = await self._run_standing_checks(checked_sha, main_sha)
        if check_failures:
            return MergeGateResult(
                status="rejected",
                checked_sha=checked_sha,
                failed_checks=tuple(check_failures),
                message="Standing checks failed; fix in workspace and resubmit.",
            )
        protected = kp.find_protected_paths(changed, policy)
        peer_paths = () if protected else kp.find_peer_review_paths(changed, policy)
        if protected or (
            peer_paths and not self._has_peer_approval(task_id, str(task["agent_id"]), checked_sha)
        ):
            greq = _GatedReq(
                task_id,
                session_id,
                main_sha,
                checked_sha,
                changed,
                protected or peer_paths,
                expected_update_seq,
                clean_summary,
            )
            if protected:
                return await self._open_gated_merge_proposal(
                    greq, f"Approve protected-path changes for {task['title']}"
                )
            return await self._spawn_peer_review_or_proposal(greq)
        pub, is_conflict = await self._three_phase_publish(
            _PublishReq(
                task_id,
                checked_sha,
                main_sha,
                expected_update_seq,
                clean_summary,
                changed,
                session_id,
            )
        )
        if is_conflict:
            live_main = await asyncio.to_thread(gws.main_sha)
            with self._company.db.write_tx() as tx:
                tx.execute(
                    "UPDATE tasks SET base_sha = ?, head_sha = ?, updated_at = ? "
                    "WHERE task_id = ? AND status = 'running'",
                    (live_main, checked_sha, now_utc_str(self._company.clock), task_id),
                )
        return pub

    async def fulfill_approved_gated_merge(
        self,
        *,
        proposal_id: str,
        task_id: str,
        checked_sha: str,
        expected_update_seq: int,
        summary: str,
    ) -> MergeGateResult:
        """Re-verify an approved `gated_merge` SHA against current `main` and publish or requeue."""
        with self._company.db.read_tx() as tx:
            self._verify_approved_proposal_tx(tx, proposal_id, task_id, checked_sha)
        clean_summary = self._company.scrubber.scrub_text(
            summary.strip() or f"approved proposal {proposal_id}"
        )
        gws = self._company.git_ws
        main_sha = await asyncio.to_thread(gws.main_sha)
        changed = await asyncio.to_thread(gws.list_changed_paths, main_sha, checked_sha)
        static_failures = await asyncio.to_thread(
            self._check_static_tree_gates, checked_sha, changed, ()
        )
        had_conflict = False
        if static_failures:
            check_failures = static_failures
        else:
            check_failures, had_conflict = await self._run_standing_checks(checked_sha, main_sha)
        if not check_failures:
            pub, pub_conflict = await self._three_phase_publish(
                _PublishReq(
                    task_id,
                    checked_sha,
                    main_sha,
                    expected_update_seq,
                    clean_summary,
                    proposal_id=proposal_id,
                )
            )
            if pub.status == "merged":
                return pub
            had_conflict = had_conflict or pub_conflict
            check_failures = list(pub.failed_checks) or [
                {"name": pub.status, "passed": False, "stderr": pub.message}
            ]
        next_base = main_sha if had_conflict else checked_sha
        now = now_utc_str(self._company.clock)
        with self._company.db.write_tx() as tx:
            self._company.require_active_company(tx)
            cur_p = tx.execute(
                "UPDATE proposals SET fulfillment_status = 'failed' "
                "WHERE proposal_id = ? AND status = 'approved' AND fulfillment_status = 'pending'",
                (proposal_id,),
            )
            if cur_p.rowcount == 1:
                cur_t = tx.execute(
                    "UPDATE tasks SET status = 'queued', base_sha = ?, head_sha = ?, "
                    "updated_at = ? WHERE task_id = ? AND status = 'blocked_proposal'",
                    (next_base, checked_sha, now, task_id),
                )
                if cur_t.rowcount == 1:
                    self._company.append_task_update(
                        tx,
                        task_id=task_id,
                        source="system",
                        text=(
                            f"Approved gated_merge proposal {proposal_id} could not merge against "
                            f"current main ({json.dumps(check_failures)[:2000]}). "
                            "Rebase/fix and submit a new Proposal."
                        ),
                    )
        return MergeGateResult(
            status="rejected",
            checked_sha=checked_sha,
            failed_checks=tuple(check_failures),
            message="Approved gated_merge failed against current main; task requeued.",
        )

    async def undo_task_merge(self, *, task_id: str, reason: str) -> dict[str, object]:
        """Idempotent 1-click `[Undo]` reverting a merged commit via `git revert -m 1`."""
        clean_reason = self._company.scrubber.scrub_text(
            reason.strip() or f"Founder undo {task_id}"
        )
        gws = self._company.git_ws
        async with self._company.workspace_git_lock:
            with self._company.db.read_tx() as tx:
                task = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
            if task is None:
                raise NotFoundError("task_not_found", f"Task not found: {task_id}")
            if task["reverted_sha"]:
                return self._undo_body(
                    task_id, task["reverted_sha"], task["undone_at"], already=True
                )
            if task["pending_merge_id"] is not None:
                raise ConflictError("merge_in_flight", "Task has an unrecovered pending merge.")
            rollback_sha = str(task["rollback_sha"] or "")
            if not rollback_sha:
                raise ConflictError("task_not_merged", "Task has no merged commit to undo.")
            existing_rev = await asyncio.to_thread(gws.find_revert_commit_for_merge, rollback_sha)
            caller_cancelled = False
            if existing_rev is not None:
                revert_sha = existing_rev
            else:
                main_sha = await asyncio.to_thread(gws.main_sha)
                revert_sha, caller_cancelled = await self._await_shielded(
                    asyncio.to_thread(
                        gws.revert_merge_commit,
                        merge_sha=rollback_sha,
                        expected_main_sha=main_sha,
                        reason=clean_reason,
                    )
                )
            now = now_utc_str(self._company.clock)
            with self._company.db.write_tx() as tx:
                tx.execute(
                    "UPDATE tasks SET reverted_sha = ?, undone_at = ?, updated_at = ? "
                    "WHERE task_id = ?",
                    (revert_sha, now, now, task_id),
                )
                self._company.record_audit(
                    tx,
                    actor_type="founder",
                    actor_id="founder",
                    event_type="task.undone",
                    resource_type="task",
                    resource_id=task_id,
                    detail={"rollback_sha": rollback_sha, "reverted_sha": revert_sha},
                )
            if caller_cancelled:
                raise asyncio.CancelledError
        self._company.emit_event("task.undone", {"task_id": task_id, "reverted_sha": revert_sha})
        return self._undo_body(task_id, revert_sha, now, already=False)

    def _reconcile_one_tx(self, tid: str, mid: str, checked: str, merge_sha: str | None) -> int:
        now = now_utc_str(self._company.clock)
        with self._company.db.write_tx() as tx:
            if merge_sha is None:
                tx.execute(
                    "UPDATE tasks SET pending_merge_id = NULL, updated_at = ? WHERE task_id = ?",
                    (now, tid),
                )
                return 0
            receipt = json.dumps(
                {
                    "merge_id": mid,
                    "merge_sha": merge_sha,
                    "checked_sha": checked,
                    "recovered": True,
                }
            )
            tx.execute(
                "UPDATE tasks SET status = 'done', rollback_sha = ?, pending_merge_id = NULL, "
                "merge_receipt_json = COALESCE(merge_receipt_json, ?), "
                "completed_at = COALESCE(completed_at, ?), updated_at = ? WHERE task_id = ?",
                (merge_sha, receipt, now, now, tid),
            )
            tx.execute(
                "UPDATE sessions SET status = 'completed', finished_at = COALESCE(finished_at, ?) "
                "WHERE task_id = ? AND status = 'running'",
                (now, tid),
            )
            tx.execute(
                "UPDATE proposals SET fulfillment_status = 'completed' WHERE task_id = ? "
                "AND action_kind = 'gated_merge' AND status = 'approved' "
                "AND fulfillment_status = 'pending'",
                (tid,),
            )
            self._company.record_audit(
                tx,
                actor_type="system",
                actor_id="recovery",
                event_type="task.merge_recovered",
                resource_type="task",
                resource_id=tid,
                detail={"merge_id": mid, "merge_sha": merge_sha},
            )
            return 1

    async def reconcile_pending_merges(self) -> int:
        """Converge tasks & approved gated_merge proposals interrupted between Phase B & C."""
        gws = self._company.git_ws
        if not gws.bare_dir.exists():
            return 0
        converged = 0
        async with self._company.workspace_git_lock:
            cursor = ""
            while True:
                with self._company.db.read_tx() as tx:
                    rows, trunc = tx.fetch_bounded(
                        "SELECT task_id, pending_merge_id, head_sha FROM tasks "
                        "WHERE pending_merge_id IS NOT NULL AND task_id > ? ORDER BY task_id ASC",
                        (cursor,),
                        limit=200,
                    )
                for row in rows:
                    tid, mid = str(row["task_id"]), str(row["pending_merge_id"])
                    cursor, checked = tid, str(row["head_sha"] or "")
                    merge_sha = await asyncio.to_thread(gws.find_merge_commit_by_id, mid)
                    converged += self._reconcile_one_tx(tid, mid, checked, merge_sha)
                if not rows or not trunc:
                    break
            with self._company.db.write_tx() as tx:
                cur = tx.execute(
                    "UPDATE proposals SET fulfillment_status = 'completed' "
                    "WHERE action_kind = 'gated_merge' AND status = 'approved' "
                    "AND fulfillment_status = 'pending' AND EXISTS ("
                    "  SELECT 1 FROM tasks t WHERE t.task_id = proposals.task_id "
                    "  AND t.status = 'done' AND t.rollback_sha IS NOT NULL"
                    ")"
                )
                converged += max(0, cur.rowcount)
        return converged
