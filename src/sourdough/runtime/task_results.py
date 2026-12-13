"""Read the recorded outcome of a task for agent queries and bounded wait responses."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from pydantic import ValidationError as PydanticValidationError

from sourdough.foundation.errors import AuthorizationError
from sourdough.foundation.types import MergeReceipt, canonical_json_dumps

if TYPE_CHECKING:
    from sourdough.foundation.types import JsonValue
    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle


def task_result_fields(
    *,
    receipt_json: str | None,
    base_commit_sha: str,
    rollback_ref: str | None,
    reverted_at: str | None,
    wait_budget: int | None = None,
) -> dict[str, JsonValue]:
    """Keep the receipt historical after undo. Only advertise a current file ref before undo."""
    result: dict[str, JsonValue] = {
        "reverted_at": reverted_at,
        "artifact_commit_sha": None,
        "merge_receipt": None,
    }
    if receipt_json is None:
        return result
    try:
        receipt = MergeReceipt.model_validate_json(receipt_json)
    except PydanticValidationError:
        # An unreadable record must not strand a waiting agent or imply zero successful checks.
        result["receipt_error"] = "invalid_merge_receipt"
        return result
    if receipt.commit_sha != rollback_ref:
        result["receipt_error"] = "commit_mismatch"
        return result
    if receipt.checks_passed != receipt.checks_executed:
        result["receipt_error"] = "failed_checks"
        return result
    available = reverted_at is None and receipt.coverage_complete
    has_file = any(ref.path for ref in receipt.artifact_refs)
    if available and (has_file or receipt.commit_sha is not None):
        revision = base_commit_sha if receipt.commit_sha is None else receipt.commit_sha
        if not re.fullmatch(r"[0-9a-f]{40}", revision):
            result["receipt_error"] = "invalid_artifact_commit"
            return result
        if has_file:
            result["artifact_commit_sha"] = revision
    if wait_budget is None:
        result["merge_receipt"] = receipt.model_dump(mode="json")
        return result

    return _bounded_wait_fields(result, receipt, available=available, wait_budget=wait_budget)


def _bounded_wait_fields(
    result: dict[str, JsonValue], receipt: MergeReceipt, *, available: bool, wait_budget: int
) -> dict[str, JsonValue]:
    """Keep an oversized or withdrawn receipt out of the parent's context."""
    result["artifact_count"] = len(receipt.artifact_refs)
    if available and wait_budget > 0:
        # Show an entire small handoff or leave the caller the task ID for an explicit query.
        result["merge_receipt"] = receipt.model_dump(
            mode="json", exclude={"attestation_ref", "diff_digest_sha256"}, exclude_none=True
        )
        if len(canonical_json_dumps(result).encode("utf-8")) <= wait_budget:
            return result
    result["merge_receipt"] = None
    result["artifacts_truncated"] = bool(receipt.artifact_refs)
    if not receipt.coverage_complete:
        result["coverage_complete"] = False
    return result


def inspect_child_task(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    parent_task_id: str,
    task_id: str,
    materialize: bool,
    single: bool,
    max_bytes: int,
) -> dict[str, JsonValue]:
    """Resolve one direct dependency without loading every receipt during a group wait."""
    row = handle.fetchone(
        "SELECT parent_task_id,status,rollback_ref,base_commit_sha,reverted_at, "
        "CASE WHEN ? AND status = 'done' THEN merge_receipt_json END AS receipt, "
        "CASE WHEN ? AND status = 'done' THEN json_array_length(merge_receipt_json, "
        "'$.artifact_refs') END AS artifact_count FROM tasks WHERE task_id = ?;",
        (int(materialize and single), int(materialize and not single), task_id),
    )
    if row is None or str(row["parent_task_id"] or "") != parent_task_id:
        raise AuthorizationError(
            "not_direct_child_task",
            f"Task '{task_id}' is not a direct child of '{parent_task_id}'.",
        )
    status = str(row["status"])
    rollback = str(row["rollback_ref"]) if row["rollback_ref"] is not None else None
    target: dict[str, JsonValue] = {
        "kind": "task",
        "id": task_id,
        "target_status": status,
        "ready": status in {"done", "cancelled", "blocked"},
        "rollback_ref": rollback,
    }
    if not materialize or status != "done":
        return target
    reverted_at = str(row["reverted_at"]) if row["reverted_at"] is not None else None
    if not single:
        count = row["artifact_count"]
        target.update(
            reverted_at=reverted_at,
            artifact_count=int(count) if count is not None else None,
            artifacts_truncated=bool(count),
        )
        return target
    # Merging two non-empty objects replaces the adjacent braces with one comma.
    budget = max_bytes - len(canonical_json_dumps(target).encode("utf-8")) + 1
    target.update(
        task_result_fields(
            receipt_json=str(row["receipt"]) if row["receipt"] is not None else None,
            base_commit_sha=str(row["base_commit_sha"]),
            rollback_ref=rollback,
            reverted_at=reverted_at,
            wait_budget=budget,
        )
    )
    return target
