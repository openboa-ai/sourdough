"""L4 `TaskRecord` queries and tamper-evident peer `review_attestation` verification."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from sourdough.foundation.types import CoverageResult, JsonValue, PriorityLane, TaskStatus
from sourdough.runtime.session_store import append_session_event, get_session
from sourdough.security.audit import append_audit_event

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sourdough.foundation.clock import Clock
    from sourdough.foundation.ports import GitProvider
    from sourdough.platform.db.runtime import CompanyDatabase, SqlReadHandle, SqlWriteHandle

_JSON_OBJECT_ADAPTER: Final[TypeAdapter[dict[str, JsonValue]]] = TypeAdapter(dict[str, JsonValue])


@dataclass(frozen=True, slots=True)
class VerifiedAttestationDiff:
    """Live three-dot candidate diff verified OUTSIDE SQLite write transactions."""

    target_branch: str
    main_commit_sha: str
    head_commit_sha: str
    diff_digest_sha256: str


@dataclass(frozen=True, slots=True)
class TaskRecord:
    """Authoritative row from SQLite `tasks`."""

    task_id: str
    parent_task_id: str | None
    origin_task_id: str | None
    spinoff_depth: int
    trigger_id: str | None
    depth: int
    owner_agent_id: str
    priority_lane: PriorityLane
    title: str
    description: str
    acceptance_criteria: str | None
    status: TaskStatus
    git_branch: str
    base_commit_sha: str
    review_branch: str | None
    merge_rebase_attempts: int
    rollback_ref: str | None
    reverted_at: str | None
    revert_commit_sha: str | None
    revert_reason: str | None
    merge_receipt_json: str | None
    learning_context_json: str | None
    human_interventions_count: int
    version: int
    created_at: str
    updated_at: str
    completed_at: str | None


def get_task(handle: SqlReadHandle | SqlWriteHandle, task_id: str) -> TaskRecord:
    """Fetch a `Task` by ID."""
    row = handle.fetchone("SELECT * FROM tasks WHERE task_id = ?;", (task_id,))
    if row is None:
        raise NotFoundError("task_not_found", f"Task '{task_id}' not found.")
    return _row_to_task(row)


def list_tasks(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    status: TaskStatus | None = None,
    owner_agent_id: str | None = None,
    parent_task_id: str | None = None,
    limit: int = 100,
) -> CoverageResult[TaskRecord]:
    """List tasks newest-first with optional filters and honest truncation metadata."""
    clauses: list[str] = []
    params: list[str] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if owner_agent_id is not None:
        clauses.append("owner_agent_id = ?")
        params.append(owner_agent_id)
    if parent_task_id is not None:
        clauses.append("parent_task_id = ?")
        params.append(parent_task_id)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    bounded = max(1, min(limit, 500))
    page = handle.fetch_bounded(
        f"SELECT * FROM tasks {where}ORDER BY created_at DESC, task_id DESC;",
        tuple(params),
        max_rows=bounded,
    )
    return CoverageResult(
        items=tuple(_row_to_task(r) for r in page.items),
        has_more=page.has_more,
        coverage_complete=page.coverage_complete,
    )


def verify_attestation_candidate_diff(
    git: GitProvider,
    *,
    company_id: str,
    target_branch: str,
    reviewed_diff_digest_sha256: str,
) -> VerifiedAttestationDiff:
    """Verify live 3-dot candidate diff OUTSIDE SQLite writer locks against pinned SHAs."""
    head_sha = git.head_sha(company_id, target_branch)
    if head_sha is None:
        raise ConflictError(
            "branch_missing", f"Target branch '{target_branch}' has no branch diff."
        )
    main_sha = git.head_sha(company_id, "main")
    if main_sha is None:
        raise ConflictError("main_missing", "Company workspace 'main' branch is missing.")
    live_diff = git.diff(company_id, main_sha, head_sha)
    expected = reviewed_diff_digest_sha256.strip().lower()
    if live_diff.diff_digest_sha256 != expected:
        raise ConflictError(
            "attestation_diff_stale",
            "Target task branch changed since reviewed_diff_digest_sha256 was computed.",
            details={"live_diff_digest_sha256": live_diff.diff_digest_sha256},
        )
    return VerifiedAttestationDiff(
        target_branch=target_branch,
        main_commit_sha=main_sha,
        head_commit_sha=head_sha,
        diff_digest_sha256=live_diff.diff_digest_sha256,
    )


def record_workspace_attestation(
    tx: SqlWriteHandle,
    *,
    attester_session_id: str,
    attester_agent_id: str,
    expected_lease_epoch: int,
    target_task_id: str,
    verified_diff: VerifiedAttestationDiff,
    reviewed_diff_digest_sha256: str,
    outcome: str,
    summary: str,
    trace_id: str,
    clock: Clock,
) -> dict[str, object]:
    """Append lease-fenced, tamper-evident `review_attestation` inside SQLite (zero Git I/O)."""
    if outcome not in {"approved", "rejected"}:
        raise ValidationError(
            "invalid_attestation_outcome", "Outcome must be approved or rejected."
        )
    attester_session = get_session(tx, attester_session_id)
    if attester_session.agent_id != attester_agent_id:
        raise AuthorizationError(
            "attestation_agent_mismatch",
            f"Session '{attester_session_id}' is not owned by agent '{attester_agent_id}'.",
        )
    if attester_session.isolation_scope == "workspace_blind":
        raise AuthorizationError(
            "blind_session_cannot_attest",
            "A 'workspace_blind' session cannot record workspace review attestations.",
        )
    if attester_session.status != "running" or attester_session.lease_epoch != expected_lease_epoch:
        raise ConflictError(
            "session_lease_lost",
            f"Attester session '{attester_session_id}' is not running at expected lease epoch.",
        )

    target = get_task(tx, target_task_id)
    expected = reviewed_diff_digest_sha256.strip().lower()
    if (
        verified_diff.target_branch != target.git_branch
        or verified_diff.diff_digest_sha256 != expected
    ):
        raise ConflictError(
            "attestation_diff_stale",
            "Verified diff does not match target task branch or reviewed_diff_digest_sha256.",
            details={
                "target_branch": target.git_branch,
                "verified_branch": verified_diff.target_branch,
                "verified_diff_digest_sha256": verified_diff.diff_digest_sha256,
            },
        )
    payload: dict[str, object] = {
        "target_task_id": target_task_id,
        "attester_agent_id": attester_agent_id,
        "diff_digest_sha256": verified_diff.diff_digest_sha256,
        "head_commit_sha": verified_diff.head_commit_sha,
        "main_commit_sha": verified_diff.main_commit_sha,
        "outcome": outcome,
        "summary": summary.strip(),
    }
    ev = append_session_event(
        tx,
        session_id=attester_session_id,
        event_type="review_attestation",
        provenance="internal_workspace",
        payload=payload,
        clock=clock,
        expected_lease_epoch=expected_lease_epoch,
        require_running=True,
    )
    append_audit_event(
        tx,
        actor_type="agent",
        actor_id=attester_agent_id,
        event_name="workspace.attestation.recorded",
        target_ref=target_task_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
        details={"outcome": outcome, "diff_digest_sha256": verified_diff.diff_digest_sha256},
    )
    return {"event_seq": ev.event_seq, **payload}


def verify_and_record_workspace_attestation(
    db: CompanyDatabase,
    *,
    company_id: str,
    git: GitProvider,
    attester_session_id: str,
    attester_agent_id: str,
    expected_lease_epoch: int,
    target_task_id: str,
    reviewed_diff_digest_sha256: str,
    outcome: str,
    summary: str,
    trace_id: str,
    clock: Clock,
) -> dict[str, object]:
    """Verify candidate branch diff outside SQLite, then atomically record lease-fenced ruling."""
    with db.read_conn() as ro:
        target = get_task(ro, target_task_id)
    verified = verify_attestation_candidate_diff(
        git,
        company_id=company_id,
        target_branch=target.git_branch,
        reviewed_diff_digest_sha256=reviewed_diff_digest_sha256,
    )
    with db.write_tx() as tx:
        return record_workspace_attestation(
            tx,
            attester_session_id=attester_session_id,
            attester_agent_id=attester_agent_id,
            expected_lease_epoch=expected_lease_epoch,
            target_task_id=target_task_id,
            verified_diff=verified,
            reviewed_diff_digest_sha256=reviewed_diff_digest_sha256,
            outcome=outcome,
            summary=summary,
            trace_id=trace_id,
            clock=clock,
        )


def find_latest_distinct_peer_attestation(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    target_task_id: str,
    owner_agent_id: str,
    diff_digest_sha256: str,
) -> dict[str, object] | None:
    """Return approved attestation iff a distinct ACTIVE peer's latest ruling approves."""
    normalized_digest = diff_digest_sha256.strip().lower()
    row = handle.fetchone(
        "WITH ranked AS ("
        "  SELECT se.session_id, se.event_seq, se.payload_json, se.created_at, "
        "    se.rowid AS append_order, a.agent_id, "
        "    ROW_NUMBER() OVER ("
        "      PARTITION BY a.agent_id "
        "      ORDER BY se.created_at DESC, se.rowid DESC"
        "    ) AS rn "
        "  FROM session_events se "
        "  JOIN sessions s ON s.session_id = se.session_id "
        "  JOIN agents a ON a.agent_id = s.agent_id "
        "  WHERE se.event_type = 'review_attestation' "
        "    AND s.isolation_scope <> 'workspace_blind' "
        "    AND json_extract(se.payload_json, '$.target_task_id') = ? "
        "    AND json_extract(se.payload_json, '$.diff_digest_sha256') = ? "
        "    AND json_extract(se.payload_json, '$.attester_agent_id') = a.agent_id "
        "    AND a.status = 'active' AND a.agent_id <> ?"
        ") "
        "SELECT session_id, event_seq, payload_json, agent_id "
        "FROM ranked "
        "WHERE rn = 1 AND json_extract(payload_json, '$.outcome') = 'approved' "
        "ORDER BY created_at DESC, append_order DESC "
        "LIMIT 1;",
        (target_task_id, normalized_digest, owner_agent_id),
    )
    if row is None:
        return None
    try:
        parsed = _JSON_OBJECT_ADAPTER.validate_json(str(row["payload_json"]))
    except PydanticValidationError:
        return None
    if parsed.get("outcome") != "approved":
        return None
    return {
        "session_id": str(row["session_id"]),
        "event_seq": int(row["event_seq"] or 0),
        "attester_agent_id": str(row["agent_id"]),
        "diff_digest_sha256": normalized_digest,
    }


def _parse_task_status(raw: str) -> TaskStatus:
    if raw == "running":
        return "running"
    if raw == "waiting_human":
        return "waiting_human"
    if raw == "blocked":
        return "blocked"
    if raw == "done":
        return "done"
    if raw == "cancelled":
        return "cancelled"
    return "open"


def _row_to_task(row: Mapping[str, str | int | float | bytes | None]) -> TaskRecord:
    lane_raw = int(row["priority_lane"] or 2)
    lane: PriorityLane = 1 if lane_raw == 1 else (3 if lane_raw == 3 else 2)
    return TaskRecord(
        task_id=str(row["task_id"]),
        parent_task_id=str(row["parent_task_id"]) if row["parent_task_id"] is not None else None,
        origin_task_id=str(row["origin_task_id"]) if row["origin_task_id"] is not None else None,
        spinoff_depth=int(row["spinoff_depth"] or 0),
        trigger_id=str(row["trigger_id"]) if row["trigger_id"] is not None else None,
        depth=int(row["depth"] or 0),
        owner_agent_id=str(row["owner_agent_id"]),
        priority_lane=lane,
        title=str(row["title"]),
        description=str(row["description"] or ""),
        acceptance_criteria=(
            str(row["acceptance_criteria"]) if row["acceptance_criteria"] is not None else None
        ),
        status=_parse_task_status(str(row["status"])),
        git_branch=str(row["git_branch"]),
        base_commit_sha=str(row["base_commit_sha"]),
        review_branch=str(row["review_branch"]) if row["review_branch"] is not None else None,
        merge_rebase_attempts=int(row["merge_rebase_attempts"] or 0),
        rollback_ref=str(row["rollback_ref"]) if row["rollback_ref"] is not None else None,
        reverted_at=str(row["reverted_at"]) if row["reverted_at"] is not None else None,
        revert_commit_sha=(
            str(row["revert_commit_sha"]) if row["revert_commit_sha"] is not None else None
        ),
        revert_reason=str(row["revert_reason"]) if row["revert_reason"] is not None else None,
        merge_receipt_json=(
            str(row["merge_receipt_json"]) if row["merge_receipt_json"] is not None else None
        ),
        learning_context_json=(
            str(row["learning_context_json"]) if row["learning_context_json"] is not None else None
        ),
        human_interventions_count=int(row["human_interventions_count"] or 0),
        version=int(row["version"] or 1),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        completed_at=str(row["completed_at"]) if row["completed_at"] is not None else None,
    )
