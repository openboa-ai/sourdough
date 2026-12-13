"""L3 durable stores for `session_exports` and `task_publications` continuity state."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.types import CoverageResult

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sourdough.foundation.types import JsonValue, PriorityLane
    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle

PublicationState = Literal["settling", "settled"]


@dataclass(frozen=True, slots=True)
class TaskPublicationRecord:
    """Authoritative row from `task_publications` capturing the exact submitted assignment."""

    task_id: str
    session_id: str
    tool_call_id: str
    receipt_event_seq: int
    submitted_title: str
    submitted_description: str
    submitted_priority_lane: PriorityLane
    state: PublicationState
    created_at: str


def is_sandbox_export_call(tool_name: str, arguments: Mapping[str, object]) -> bool:
    """Return True iff `tool_name` is `sandbox_exec` requesting non-empty `export_paths`."""
    if tool_name != "sandbox_exec":
        return False
    exports = arguments.get("export_paths")
    return isinstance(exports, (list, tuple)) and any(
        isinstance(item, str) and bool(item.strip()) for item in exports
    )


def retire_session_exports(tx: SqlWriteHandle, *, session_id: str) -> None:
    """Clear any prior exported draft batch for `session_id` before a new export attempt."""
    tx.execute("DELETE FROM session_exports WHERE session_id = ?;", (session_id,))


def retire_exports_if_export_call(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    tool_name: str,
    arguments: Mapping[str, object],
) -> None:
    """Retire `session_exports` when an interrupted or deferred call requested exports."""
    if is_sandbox_export_call(tool_name, arguments):
        retire_session_exports(tx, session_id=session_id)


def record_session_exports(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    tool_call_id: str,
    event_seq: int,
    turn_start_event_seq: int,
    input_commit_sha: str,
    exports: Sequence[Mapping[str, object]],
) -> None:
    """Replace `session_exports` for `session_id` with one verified `/workspace/` export batch."""
    retire_session_exports(tx, session_id=session_id)
    if not tool_call_id:
        return
    for item in exports:
        raw_path = item.get("path")
        blob_id = item.get("blob_id")
        sha256 = item.get("sha256")
        size_raw = item.get("size_bytes")
        if (
            not isinstance(raw_path, str)
            or not raw_path.startswith("/workspace/")
            or not isinstance(blob_id, str)
            or not blob_id
            or not isinstance(sha256, str)
            or not sha256
            or not isinstance(size_raw, int)
            or isinstance(size_raw, bool)
            or size_raw < 0
        ):
            continue
        rel_path = raw_path.removeprefix("/workspace/")
        if not rel_path:
            continue
        tx.execute(
            "INSERT OR REPLACE INTO session_exports ("
            "session_id, tool_call_id, event_seq, turn_start_event_seq, "
            "workspace_path, blob_id, input_commit_sha, content_sha256, size_bytes"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);",
            (
                session_id,
                tool_call_id,
                event_seq,
                turn_start_event_seq,
                rel_path,
                blob_id,
                input_commit_sha,
                sha256,
                size_raw,
            ),
        )


def list_verified_child_exports(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    parent_session_id: str,
    task_id: str,
    agent_id: str,
    child_session_id: str,
    after_path: str | None = None,
    limit: int = 200,
) -> CoverageResult[dict[str, JsonValue]]:
    """Return one bounded keyset page of a `read_only` child's verified `/workspace/` exports."""
    bounded = max(1, min(limit, 200))
    where_cursor = "AND ex.workspace_path > ? " if after_path is not None else ""
    params: list[str] = [child_session_id, parent_session_id, task_id, agent_id]
    if after_path is not None:
        params.append(after_path)
    page = handle.fetch_bounded(
        "SELECT ex.workspace_path, ex.blob_id, ex.input_commit_sha, "
        "ex.content_sha256, ex.size_bytes "
        "FROM sessions s JOIN session_exports ex ON ex.session_id = s.session_id "
        "WHERE s.session_id = ? AND s.parent_session_id = ? "
        "AND s.task_id = ? AND s.agent_id = ? AND s.isolation_scope = 'read_only' "
        "AND (s.status = 'completed' OR (s.status = 'failed' AND s.last_event_seq = ex.event_seq)) "
        "AND ex.turn_start_event_seq >= COALESCE(("
        "  SELECT MAX(ti.event_seq) FROM session_events ti "
        "  WHERE ti.session_id = s.session_id AND ti.event_type = 'turn_input'"
        "), 0) "
        f"{where_cursor}"
        "ORDER BY ex.workspace_path ASC;",
        tuple(params),
        max_rows=bounded,
    )
    items: tuple[dict[str, JsonValue], ...] = tuple(
        {
            "path": str(row["workspace_path"]),
            "blob_id": str(row["blob_id"]),
            "input_commit_sha": str(row["input_commit_sha"]),
            "size_bytes": int(row["size_bytes"] or 0),
            "sha256": str(row["content_sha256"]),
        }
        for row in page.items
    )
    return CoverageResult(
        items=items,
        coverage_complete=page.coverage_complete,
        has_more=page.has_more,
    )


def record_task_publication_settling(
    tx: SqlWriteHandle,
    *,
    task_id: str,
    session_id: str,
    tool_call_id: str,
    receipt_event_seq: int,
    submitted_title: str,
    submitted_description: str,
    submitted_priority_lane: PriorityLane,
    clock: Clock,
) -> None:
    """Record the exact submitted assignment while an autonomous publication is settling."""
    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "INSERT OR REPLACE INTO task_publications ("
        "task_id, session_id, tool_call_id, receipt_event_seq, "
        "submitted_title, submitted_description, submitted_priority_lane, state, created_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, 'settling', ?);",
        (
            task_id,
            session_id,
            tool_call_id,
            receipt_event_seq,
            submitted_title,
            submitted_description,
            submitted_priority_lane,
            now_iso,
        ),
    )


def get_task_publication(
    handle: SqlReadHandle | SqlWriteHandle,
    task_id: str,
) -> TaskPublicationRecord | None:
    """Fetch the authoritative publication submission row for `task_id`, if any."""
    row = handle.fetchone("SELECT * FROM task_publications WHERE task_id = ?;", (task_id,))
    if row is None:
        return None
    lane_raw = int(row["submitted_priority_lane"] or 2)
    lane: PriorityLane = 1 if lane_raw == 1 else (3 if lane_raw == 3 else 2)
    state: PublicationState = "settled" if str(row["state"]) == "settled" else "settling"
    return TaskPublicationRecord(
        task_id=str(row["task_id"]),
        session_id=str(row["session_id"]),
        tool_call_id=str(row["tool_call_id"]),
        receipt_event_seq=int(row["receipt_event_seq"] or 1),
        submitted_title=str(row["submitted_title"]),
        submitted_description=str(row["submitted_description"] or ""),
        submitted_priority_lane=lane,
        state=state,
        created_at=str(row["created_at"]),
    )


def has_settling_task_publication(
    handle: SqlReadHandle | SqlWriteHandle,
    task_id: str,
) -> bool:
    """Return True iff `task_id` has an unsettled publication owned by an active session."""
    hit = handle.fetchone(
        "SELECT 1 AS hit FROM task_publications p "
        "JOIN sessions s ON s.session_id = p.session_id "
        "WHERE p.task_id = ? AND p.state = 'settling' "
        "AND s.status IN ('running', 'queued') LIMIT 1;",
        (task_id,),
    )
    return hit is not None


def mark_task_publication_settled(tx: SqlWriteHandle, *, task_id: str) -> None:
    """Mark `task_id`'s publication row settled once committed or reconciled."""
    tx.execute(
        "UPDATE task_publications SET state = 'settled' WHERE task_id = ? AND state = 'settling';",
        (task_id,),
    )


def settle_task_publication_for_call(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    tool_call_id: str | None = None,
) -> None:
    """Settle any `settling` publication on `session_id` matching `tool_call_id` (or next turn)."""
    if tool_call_id is None:
        tx.execute(
            "UPDATE task_publications SET state = 'settled' "
            "WHERE session_id = ? AND state = 'settling';",
            (session_id,),
        )
    else:
        tx.execute(
            "UPDATE task_publications SET state = 'settled' "
            "WHERE session_id = ? AND tool_call_id = ? AND state = 'settling';",
            (session_id, tool_call_id),
        )
