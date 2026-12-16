"""L2 Deterministic `$0`-LLM Merge Gate, isolated checks, 3-phase CAS merge, and `[Undo]`."""

from __future__ import annotations

import asyncio
import json
import shutil
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

from sourdough.company.tasks import (
    collect_foreign_active_owned_paths_tx,
    insert_task_tx,
    parse_stored_owned_paths,
)
from sourdough.company.validators import await_shielded, count_open_children_tx
from sourdough.domain import policy as kp
from sourdough.domain.clock import now_utc_str
from sourdough.domain.errors import ConflictError, InvariantError, NotFoundError, ValidationError

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Sequence

    from sourdough.company.company import CompanyService
    from sourdough.domain.ports import SandboxProvider
    from sourdough.domain.types import CompanyPolicy
    from sourdough.platform.db import ReadSqlTx, SqlTx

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


@dataclass(frozen=True, slots=True)
class _MergeProvenance:
    agent_id: str | None
    session_id: str | None
    reviewed_by: tuple[str, ...] = ()


def _fail(name: str, stderr: str) -> dict[str, object]:
    return {"name": name, "passed": False, "stderr": stderr}


def _reject(
    name: str, stderr: str, message: str, checked_sha: str | None = None
) -> MergeGateResult:
    return MergeGateResult(
        "rejected", checked_sha, failed_checks=(_fail(name, stderr),), message=message
    )


def _reject_many(
    checks: Sequence[dict[str, object]], message: str, checked_sha: str
) -> MergeGateResult:
    return MergeGateResult("rejected", checked_sha, failed_checks=tuple(checks), message=message)


def _undo_body(tid: str, sha: object, at: object, *, already: bool) -> dict[str, object]:
    return {"task_id": tid, "reverted_sha": sha, "undone_at": at, "already_undone": already}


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
        return (
            tuple(
                u for u in raw if isinstance(u, dict) and int(str(u.get("seq", 0))) > expected_seq
            )
            if isinstance(raw, list)
            else ()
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
        if task["pending_merge_id"] is not None:
            raise ConflictError("merge_in_flight", "Task has an unrecovered pending merge intent.")
        if task["mode"] != "standard":
            raise ValidationError("submit_forbidden_mode", "Only standard tasks may submit.")
        agent = self._require_active_agent(tx, str(task["agent_id"]))
        sess = tx.fetchone("SELECT * FROM sessions WHERE session_id = ?", (session_id,))
        if sess is None or sess["status"] != "running" or sess["task_id"] != task_id:
            raise ConflictError("session_not_running", "Session is not active for this task.")
        if count_open_children_tx(tx, task_id) > 0:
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
        if task["pending_merge_id"] is not None:
            raise ConflictError("merge_in_flight", "Task has an unrecovered pending merge intent.")
        self._require_active_agent(tx, str(task["agent_id"]))
        return prop, task

    def _check_static_tree_gates(
        self, checked_sha: str, changed_paths: Sequence[str], writable_globs: Sequence[str]
    ) -> list[dict[str, object]]:
        failures: list[dict[str, object]] = []
        unwritable = kp.find_unwritable_paths(changed_paths, writable_globs)
        if unwritable:
            failures.append(
                _fail(
                    "writable_path_globs",
                    f"Paths outside writable_path_globs: {', '.join(unwritable)}",
                )
            )
        for path in changed_paths:
            try:
                raw_bytes = self._company.git_ws.read_blob_at_ref(checked_sha, path)
            except NotFoundError:
                continue
            except ValidationError as exc:
                failures.append(_fail("blob_read", exc.message))
                continue
            if self._company.scrubber.contains_secret_bytes(raw_bytes):
                failures.append(
                    _fail("secret_leak_scan", f"Potential secret detected in {path}; remove.")
                )
            low = path.lower()
            if low == ".sourdough/checks.json":
                try:
                    kp.parse_checks_config(raw_bytes.decode("utf-8"))
                except (UnicodeDecodeError, ValidationError) as exc:
                    failures.append(_fail("checks_config", str(exc)))
            elif low.startswith("skills/") and low.endswith("/skill.md"):
                try:
                    kp.validate_skill_frontmatter(path, raw_bytes.decode("utf-8"))
                except (UnicodeDecodeError, ValidationError) as exc:
                    failures.append(_fail("skill_frontmatter", str(exc)))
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

    def _load_peer_approvals_tx(
        self, tx: ReadSqlTx, task_id: str, author_agent_id: str, checked_sha: str
    ) -> tuple[str, ...]:
        rows, _ = tx.fetch_bounded(
            "WITH ranked AS ("
            "  SELECT f.agent_id, f.finding_id, f.status, "
            "  json_extract(f.evidence_json, '$.outcome') AS outcome, "
            "  ROW_NUMBER() OVER ("
            "    PARTITION BY f.agent_id ORDER BY "
            "      CASE WHEN json_type(f.evidence_json, '$.verdict_seq') = 'integer' "
            "        THEN CAST(json_extract(f.evidence_json, '$.verdict_seq') AS INTEGER) "
            "        ELSE 0 END DESC, "
            "      COALESCE(json_extract(f.evidence_json, '$.verdict_recorded_at'), "
            "        f.created_at) DESC, "
            "      f.finding_id DESC"
            "  ) AS rn "
            "  FROM findings f JOIN tasks rt ON rt.task_id = f.task_id "
            "  JOIN agents a ON a.agent_id = f.agent_id "
            "  WHERE rt.parent_task_id = ? AND rt.mode = 'review' AND rt.target_sha = ? "
            "  AND f.agent_id = rt.agent_id AND f.agent_id != ? "
            "  AND a.status = 'active' "
            "  AND json_type(f.evidence_json) = 'object' "
            "  AND json_type(f.evidence_json, '$.reviewed_sha') = 'text' "
            "  AND json_extract(f.evidence_json, '$.reviewed_sha') = ? "
            "  AND json_type(f.evidence_json, '$.outcome') = 'text' "
            "  AND json_extract(f.evidence_json, '$.outcome') IN ('approved', 'changes_requested')"
            ") SELECT agent_id, finding_id FROM ranked "
            "WHERE rn = 1 AND outcome = 'approved' AND status != 'dismissed' "
            "ORDER BY agent_id ASC, finding_id ASC",
            (task_id, checked_sha, author_agent_id, checked_sha),
            limit=50,
        )
        return tuple(f"{row['agent_id']}:{row['finding_id']}" for row in rows)

    def _has_peer_approval_tx(
        self, tx: ReadSqlTx, task_id: str, author_agent_id: str, checked_sha: str
    ) -> bool:
        return bool(self._load_peer_approvals_tx(tx, task_id, author_agent_id, checked_sha))

    def _has_peer_approval(self, task_id: str, author_agent_id: str, checked_sha: str) -> bool:
        with self._company.db.read_tx() as tx:
            return self._has_peer_approval_tx(tx, task_id, author_agent_id, checked_sha)

    def _audit(
        self,
        tx: SqlTx,
        actor: tuple[Literal["founder", "agent", "system"], str],
        event_type: str,
        res: tuple[str, str],
        detail: dict[str, object],
    ) -> None:
        self._company.record_audit(
            tx,
            actor_type=actor[0],
            actor_id=actor[1],
            event_type=event_type,
            resource_type=res[0],
            resource_id=res[1],
            detail=detail,
        )

    def _complete_session_tx(
        self, tx: SqlTx, now: str, *, sid: str | None = None, tid: str | None = None
    ) -> None:
        col, val = ("session_id", sid) if sid is not None else ("task_id", tid)
        tx.execute(
            f"UPDATE sessions SET status = 'completed', finished_at = COALESCE(finished_at, ?) "
            f"WHERE {col} = ? AND status = 'running'",
            (now, val),
        )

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
        pid, now = self._company.ids.new_id("proposal"), now_utc_str(self._company.clock)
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
        self._audit(
            tx,
            ("agent", agent_id),
            "proposal.created",
            ("proposal", pid),
            {"stop_kind": "authority_expansion", "checked_sha": req.checked_sha},
        )
        return pid

    def _emit_prop(self, pid: str, tid: str, sha: str, msg: str) -> MergeGateResult:
        self._company.emit_event("proposal.created", {"proposal_id": pid, "task_id": tid})
        return MergeGateResult("proposal_opened", sha, proposal_id=pid, message=msg)

    async def _open_gated_merge_proposal(self, req: _GatedReq, title: str) -> MergeGateResult:
        async with self._company.workspace_git_lock:
            with self._company.db.write_tx() as tx:
                guarded = self._verify_live_worker_tx(
                    tx, req.task_id, req.session_id, req.expected_update_seq
                )
                if isinstance(guarded, MergeGateResult):
                    return guarded
                if owned_err := self._check_owned_path_gates_tx(
                    tx, guarded[1], req.changed_paths, req.checked_sha
                ):
                    return owned_err
                pid = self._insert_gated_merge_proposal_tx(
                    tx, req, str(guarded[1]["agent_id"]), title
                )
        return self._emit_prop(
            pid, req.task_id, req.checked_sha, "Protected paths require founder Proposal approval."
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
                policy, task, author_agent, _ = guarded
                if owned_err := self._check_owned_path_gates_tx(
                    tx, task, req.changed_paths, req.checked_sha
                ):
                    return owned_err
                agent_id = str(task["agent_id"])
                author_model = str(author_agent["model"])
                depth, priority = int(str(task["depth"])), int(str(task["priority"]))
                kid_cnt = tx.fetch_int(
                    "SELECT COUNT(*) FROM tasks WHERE parent_task_id = ?", (req.task_id,)
                )
                review_cnt = tx.fetch_int(
                    "SELECT COUNT(*) FROM tasks WHERE parent_task_id = ? AND mode = 'review'",
                    (req.task_id,),
                )
                peer = tx.fetchone(
                    "SELECT agent_id FROM agents WHERE status = 'active' AND agent_id != ? "
                    "ORDER BY CASE WHEN lower(model) != lower(?) THEN 0 ELSE 1 END ASC, "
                    "CASE WHEN allowed_connectors_json = '[]' THEN 0 ELSE 1 END ASC, "
                    "created_at ASC, agent_id ASC LIMIT 1",
                    (agent_id, author_model),
                )
                if (
                    peer is None
                    or depth >= 3
                    or kid_cnt >= policy.max_children_per_task
                    or review_cnt >= policy.max_review_rounds_per_task
                ):
                    title = f"Approve peer-review-gated changes for {task['title']}"
                    proposal_id = self._insert_gated_merge_proposal_tx(tx, req, agent_id, title)
                else:
                    review_task_id, now = (
                        self._company.ids.new_id("task"),
                        now_utc_str(self._company.clock),
                    )
                    instr = (
                        f"Review commit {req.checked_sha} touching {', '.join(req.gated_paths)}. "
                        f"Record a Finding with reviewed_sha='{req.checked_sha}', "
                        "outcome in {'approved', 'changes_requested'}, and non-empty "
                        "evidence.observations ([{source, excerpt}])."
                    )
                    insert_task_tx(
                        tx,
                        task_id=review_task_id,
                        parent_task_id=req.task_id,
                        agent_id=str(peer["agent_id"]),
                        mode="review",
                        priority=priority,
                        depth=depth + 1,
                        title=f"Clean-room review for {task['title']}",
                        instructions=instr,
                        target_sha=req.checked_sha,
                        base_sha=req.checked_sha,
                        now=now,
                    )
                    tx.execute(
                        "UPDATE tasks SET status = 'waiting_children', base_sha = ?, head_sha = ?, "
                        "updated_at = ? WHERE task_id = ?",
                        (req.checked_sha, req.checked_sha, now, req.task_id),
                    )
                    self._audit(
                        tx,
                        ("system", "merge_gate"),
                        "task.review_spawned",
                        ("task", review_task_id),
                        {"parent_task_id": req.task_id, "checked_sha": req.checked_sha},
                    )
        if proposal_id is not None:
            return self._emit_prop(
                proposal_id,
                req.task_id,
                req.checked_sha,
                "No distinct active peer/slot available; opened founder Proposal.",
            )
        if review_task_id is not None:
            self._company.emit_event(
                "task.created", {"task_id": review_task_id, "parent_task_id": req.task_id}
            )
        return MergeGateResult(
            "review_requested",
            req.checked_sha,
            review_task_id=review_task_id,
            message="Spawned clean-room peer review task.",
        )

    def _check_owned_path_gates_tx(
        self,
        tx: ReadSqlTx,
        task: dict[str, object],
        changed_paths: Sequence[str],
        checked_sha: str,
    ) -> MergeGateResult | None:
        owned = parse_stored_owned_paths(task.get("owned_paths_json"))
        if outside := kp.find_paths_outside_owned(changed_paths, owned):
            return _reject(
                "owned_paths",
                f"Paths outside task owned_paths: {', '.join(outside)}",
                "Submission modified files outside task owned_paths.",
                checked_sha,
            )
        parent_id = str(task["parent_task_id"]) if task.get("parent_task_id") else None
        foreign_leases = collect_foreign_active_owned_paths_tx(
            tx, task_id=str(task["task_id"]), parent_task_id=parent_id
        )
        foreign_paths = tuple(p for _, paths in foreign_leases for p in paths)
        if hits := kp.find_paths_hitting_owned(changed_paths, foreign_paths):
            return _reject(
                "owned_paths_conflict",
                f"Paths collide with active task lease: {', '.join(hits)}",
                "Submission modified files leased by another active task.",
                checked_sha,
            )
        return None

    def _revalidate_live_path_gates_tx(
        self,
        tx: ReadSqlTx,
        policy: CompanyPolicy,
        agent: dict[str, object],
        task: dict[str, object],
        req: _PublishReq,
    ) -> MergeGateResult | None:
        globs = tuple(str(g) for g in json.loads(str(agent["writable_path_globs_json"])))
        if unw := kp.find_unwritable_paths(req.changed_paths, globs):
            return _reject(
                "writable_path_globs", str(unw), "writable_path_globs tightened.", req.checked_sha
            )
        if owned_err := self._check_owned_path_gates_tx(
            tx, task, req.changed_paths, req.checked_sha
        ):
            return owned_err
        if prot := kp.find_protected_paths(req.changed_paths, policy):
            return _reject(
                "policy_changed", str(prot), "Protected path policy tightened.", req.checked_sha
            )
        peer = kp.find_peer_review_paths(req.changed_paths, policy)
        if peer and not self._has_peer_approval_tx(
            tx, str(task["task_id"]), str(task["agent_id"]), req.checked_sha
        ):
            return _reject(
                "peer_review_required", str(peer), "Peer review policy tightened.", req.checked_sha
            )
        return None

    def _phase_a_intent_tx(
        self, tx: SqlTx, req: _PublishReq, merge_id: str, now_a: str
    ) -> MergeGateResult | _MergeProvenance:
        if req.proposal_id is not None:
            prop, task = self._verify_approved_proposal_tx(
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
            if owned_err := self._check_owned_path_gates_tx(
                tx, task, req.changed_paths, req.checked_sha
            ):
                return owned_err
            eff_sid = str(prop["session_id"]) if prop.get("session_id") else req.session_id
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
            task = guarded[1]
            eff_sid = req.session_id
        agent_id = str(task["agent_id"])
        reviewed_by = self._load_peer_approvals_tx(tx, req.task_id, agent_id, req.checked_sha)
        cur = tx.execute(
            "UPDATE tasks SET pending_merge_id = ?, head_sha = ?, updated_at = ? "
            "WHERE task_id = ? AND pending_merge_id IS NULL",
            (merge_id, req.checked_sha, now_a, req.task_id),
        )
        if cur.rowcount != 1:
            raise ConflictError("merge_in_flight", "Task has an unrecovered pending merge intent.")
        return _MergeProvenance(agent_id=agent_id, session_id=eff_sid, reviewed_by=reviewed_by)

    def _notify_merged_child_tx(
        self, tx: SqlTx, *, task_id: str, outcome_text: str, now: str
    ) -> str | None:
        child_row = tx.fetchone(
            "SELECT task_id, parent_task_id, mode, trigger_id FROM tasks WHERE task_id = ?",
            (task_id,),
        )
        if child_row is None:
            return None
        if child_row["trigger_id"] is not None:
            tx.execute(
                "UPDATE triggers SET consecutive_failures = 0, updated_at = ? WHERE trigger_id = ?",
                (now, str(child_row["trigger_id"])),
            )
        return self._company.notify_parent_task_tx(
            tx, child_row=child_row, outcome_text=outcome_text, now=now
        )

    def _commit_phase_c_tx(
        self, req: _PublishReq, merge_id: str, merge_sha: str, prov: _MergeProvenance
    ) -> None:
        now_c = now_utc_str(self._company.clock)
        receipt = json.dumps(
            {
                "merge_id": merge_id,
                "merge_sha": merge_sha,
                "checked_sha": req.checked_sha,
                "summary": req.summary,
                "agent_id": prov.agent_id,
                "session_id": prov.session_id,
                "reviewed_by": list(prov.reviewed_by),
            }
        )
        woken_parent: str | None = None
        with self._company.db.write_tx() as tx:
            cur = tx.execute(
                "UPDATE tasks SET status = 'done', head_sha = ?, rollback_sha = ?, "
                "pending_merge_id = NULL, merge_receipt_json = ?, completed_at = ?, "
                "updated_at = ? WHERE task_id = ? AND status != 'done'",
                (req.checked_sha, merge_sha, receipt, now_c, now_c, req.task_id),
            )
            if cur.rowcount == 0:
                tx.execute(
                    "UPDATE tasks SET pending_merge_id = NULL, updated_at = ? WHERE task_id = ?",
                    (now_c, req.task_id),
                )
            tx.execute(
                "UPDATE findings SET status = 'dismissed', updated_at = ? "
                "WHERE status = 'open' AND task_id IN ("
                "  SELECT task_id FROM tasks WHERE parent_task_id = ? AND mode = 'review'"
                ") AND json_type(evidence_json) = 'object' "
                "AND json_extract(evidence_json, '$.outcome') = 'changes_requested'",
                (now_c, req.task_id),
            )
            if req.session_id is not None:
                self._complete_session_tx(tx, now_c, sid=req.session_id)
            if req.proposal_id is not None:
                tx.execute(
                    "UPDATE proposals SET fulfillment_status = 'completed' "
                    "WHERE proposal_id = ? AND status = 'approved'",
                    (req.proposal_id,),
                )
            if cur.rowcount == 1:
                woken_parent = self._notify_merged_child_tx(
                    tx, task_id=req.task_id, outcome_text=f"merged ({merge_sha[:12]})", now=now_c
                )
            self._audit(
                tx,
                ("system", "merge_gate"),
                "task.merged",
                ("task", req.task_id),
                {
                    "merge_sha": merge_sha,
                    "checked_sha": req.checked_sha,
                    "agent_id": prov.agent_id,
                    "session_id": prov.session_id,
                    "reviewed_by": list(prov.reviewed_by),
                },
            )
        if woken_parent is not None:
            self._company.emit_event("task.woken", {"task_id": woken_parent})

    async def _three_phase_publish(self, req: _PublishReq) -> tuple[MergeGateResult, bool]:
        """3-phase separately committed write-ahead intent + shielded CAS Git merge + completion."""
        merge_id = f"mrg_{self._company.ids.new_id('audit').split('_', 1)[1]}"
        async with self._company.workspace_git_lock:
            live_main = await asyncio.to_thread(self._company.git_ws.main_sha)
            if live_main != req.expected_main_sha:
                return _reject(
                    "main_advanced", "main moved.", "main advanced.", req.checked_sha
                ), False
            with self._company.db.write_tx() as tx:
                phase_a = self._phase_a_intent_tx(
                    tx, req, merge_id, now_utc_str(self._company.clock)
                )
                if isinstance(phase_a, MergeGateResult):
                    return phase_a, False
                prov = phase_a
            try:
                merge_sha, caller_cancelled = await await_shielded(
                    asyncio.to_thread(
                        self._company.git_ws.merge_into_main,
                        checked_sha=req.checked_sha,
                        expected_main_sha=req.expected_main_sha,
                        merge_id=merge_id,
                        task_id=req.task_id,
                        summary=req.summary,
                        agent_id=prov.agent_id,
                        session_id=prov.session_id,
                        reviewed_by=prov.reviewed_by,
                    )
                )
            except (ConflictError, ValidationError) as exc:
                with self._company.db.write_tx() as tx:
                    sql = (
                        "UPDATE tasks SET pending_merge_id = NULL, updated_at = ? WHERE task_id = ?"
                    )
                    tx.execute(sql, (now_utc_str(self._company.clock), req.task_id))
                is_c = isinstance(exc, ConflictError) and exc.code == "merge_conflict"
                return _reject(exc.code, exc.message, exc.message, req.checked_sha), is_c
            self._commit_phase_c_tx(req, merge_id, merge_sha, prov)
            if caller_cancelled:
                raise asyncio.CancelledError
        self._company.emit_event("task.merged", {"task_id": req.task_id, "merge_sha": merge_sha})
        return MergeGateResult(
            "merged", req.checked_sha, merge_sha, message="Verified and merged into main."
        ), False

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

    def _requeue_conflict_tx(
        self, task_id: str, session_id: str, live_main: str, checked_sha: str
    ) -> None:
        now = now_utc_str(self._company.clock)
        msg = f"Merge conflict vs main {live_main}; saved {checked_sha}. Re-apply on fresh main."
        with self._company.db.write_tx() as tx:
            cur = tx.execute(
                "UPDATE tasks SET status = 'queued', base_sha = ?, head_sha = ?, updated_at = ? "
                "WHERE task_id = ? AND status = 'running'",
                (live_main, checked_sha, now, task_id),
            )
            self._complete_session_tx(tx, now, sid=session_id)
            if cur.rowcount == 1:
                self._company.append_task_update(tx, task_id=task_id, source="system", text=msg)

    async def _run_static_and_lease_gates(
        self,
        *,
        task: dict[str, object],
        checked_sha: str,
        changed: Sequence[str],
        writable_globs: Sequence[str],
    ) -> MergeGateResult | None:
        static_failures = await asyncio.to_thread(
            self._check_static_tree_gates, checked_sha, changed, writable_globs
        )
        if static_failures:
            return _reject_many(static_failures, "Static checks failed.", checked_sha)
        with self._company.db.read_tx() as rtx:
            return self._check_owned_path_gates_tx(rtx, task, changed, checked_sha)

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
                "empty_submission", "No changes vs main.", "No file changes detected.", checked_sha
            )
        pre_err = await self._run_static_and_lease_gates(
            task=task, checked_sha=checked_sha, changed=changed, writable_globs=writable_globs
        )
        if pre_err is not None:
            return pre_err
        check_failures, check_conflict = await self._run_standing_checks(checked_sha, main_sha)
        if check_failures:
            if check_conflict:
                live_main = await asyncio.to_thread(gws.main_sha)
                self._requeue_conflict_tx(task_id, session_id, live_main, checked_sha)
            return _reject_many(check_failures, "Standing checks failed.", checked_sha)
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
            return (
                await self._open_gated_merge_proposal(
                    greq, f"Approve protected-path changes for {task['title']}"
                )
                if protected
                else await self._spawn_peer_review_or_proposal(greq)
            )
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
            self._requeue_conflict_tx(
                task_id, session_id, await asyncio.to_thread(gws.main_sha), checked_sha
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
            _, task = self._verify_approved_proposal_tx(tx, proposal_id, task_id, checked_sha)
        clean_summary = self._company.scrubber.scrub_text(
            summary.strip() or f"approved proposal {proposal_id}"
        )
        gws = self._company.git_ws
        main_sha = await asyncio.to_thread(gws.main_sha)
        changed = await asyncio.to_thread(gws.list_changed_paths, main_sha, checked_sha)
        pre_err = await self._run_static_and_lease_gates(
            task=task, checked_sha=checked_sha, changed=changed, writable_globs=()
        )
        had_conflict = False
        if pre_err is not None:
            check_failures = list(pre_err.failed_checks)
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
                    changed_paths=changed,
                    proposal_id=proposal_id,
                )
            )
            if pub.status == "merged":
                return pub
            had_conflict = had_conflict or pub_conflict
            check_failures = list(pub.failed_checks) or [_fail(pub.status, pub.message)]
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
                open_props = tx.fetchone(
                    "SELECT COUNT(*) AS c FROM proposals WHERE task_id = ? "
                    "AND (status = 'pending' OR fulfillment_status = 'pending')",
                    (task_id,),
                )
                has_other_open = open_props is not None and int(str(open_props["c"])) > 0
                next_status = "blocked_proposal" if has_other_open else "queued"
                cur_t = tx.execute(
                    "UPDATE tasks SET status = ?, base_sha = ?, head_sha = ?, "
                    "updated_at = ? WHERE task_id = ? AND status = 'blocked_proposal'",
                    (next_status, next_base, checked_sha, now, task_id),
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
        return _reject_many(
            check_failures,
            "Approved gated_merge failed against current main; requeued.",
            checked_sha,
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
                return _undo_body(task_id, task["reverted_sha"], task["undone_at"], already=True)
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
                revert_sha, caller_cancelled = await await_shielded(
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
                self._audit(
                    tx,
                    ("founder", "founder"),
                    "task.undone",
                    ("task", task_id),
                    {"rollback_sha": rollback_sha, "reverted_sha": revert_sha},
                )
            if caller_cancelled:
                raise asyncio.CancelledError
        self._company.emit_event("task.undone", {"task_id": task_id, "reverted_sha": revert_sha})
        return _undo_body(task_id, revert_sha, now, already=False)

    def _reconcile_one_tx(
        self,
        tid: str,
        mid: str,
        checked: str,
        merge_sha: str | None,
        provenance: _MergeProvenance | None = None,
    ) -> int:
        now = now_utc_str(self._company.clock)
        woken_parent: str | None = None
        with self._company.db.write_tx() as tx:
            if merge_sha is None:
                tx.execute(
                    "UPDATE tasks SET pending_merge_id = NULL, updated_at = ? WHERE task_id = ?",
                    (now, tid),
                )
                return 0
            was_row = tx.fetchone("SELECT status, agent_id FROM tasks WHERE task_id = ?", (tid,))
            was_done = was_row is not None and was_row["status"] == "done"
            eff_agent_id = (
                provenance.agent_id
                if provenance is not None and provenance.agent_id is not None
                else (str(was_row["agent_id"]) if was_row is not None else None)
            )
            eff_session_id = provenance.session_id if provenance is not None else None
            eff_reviewed = list(provenance.reviewed_by) if provenance is not None else []
            receipt = json.dumps(
                {
                    "merge_id": mid,
                    "merge_sha": merge_sha,
                    "checked_sha": checked,
                    "agent_id": eff_agent_id,
                    "session_id": eff_session_id,
                    "reviewed_by": eff_reviewed,
                    "recovered": True,
                }
            )
            tx.execute(
                "UPDATE tasks SET status = 'done', rollback_sha = ?, pending_merge_id = NULL, "
                "merge_receipt_json = COALESCE(merge_receipt_json, ?), "
                "completed_at = COALESCE(completed_at, ?), updated_at = ? WHERE task_id = ?",
                (merge_sha, receipt, now, now, tid),
            )
            self._complete_session_tx(tx, now, tid=tid)
            tx.execute(
                "UPDATE findings SET status = 'dismissed', updated_at = ? "
                "WHERE status = 'open' AND task_id IN ("
                "  SELECT task_id FROM tasks WHERE parent_task_id = ? AND mode = 'review'"
                ") AND json_type(evidence_json) = 'object' "
                "AND json_extract(evidence_json, '$.outcome') = 'changes_requested'",
                (now, tid),
            )
            tx.execute(
                "UPDATE proposals SET fulfillment_status = 'completed' WHERE task_id = ? "
                "AND action_kind = 'gated_merge' AND status = 'approved' "
                "AND fulfillment_status = 'pending'",
                (tid,),
            )
            if not was_done:
                woken_parent = self._notify_merged_child_tx(
                    tx, task_id=tid, outcome_text="done (recovered merge)", now=now
                )
            self._audit(
                tx,
                ("system", "recovery"),
                "task.merge_recovered",
                ("task", tid),
                {
                    "merge_id": mid,
                    "merge_sha": merge_sha,
                    "agent_id": eff_agent_id,
                    "session_id": eff_session_id,
                    "reviewed_by": eff_reviewed,
                },
            )
        if woken_parent is not None:
            self._company.emit_event("task.woken", {"task_id": woken_parent})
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
                    prov: _MergeProvenance | None = None
                    if merge_sha is not None:
                        aid, sid, rev = await asyncio.to_thread(
                            gws.read_merge_provenance_trailers, merge_sha
                        )
                        prov = _MergeProvenance(agent_id=aid, session_id=sid, reviewed_by=rev)
                    converged += self._reconcile_one_tx(tid, mid, checked, merge_sha, prov)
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
