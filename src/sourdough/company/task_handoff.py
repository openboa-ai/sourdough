"""L4 coordinated single-owner `Task` update and atomic one-step owner handoff."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sourdough.company.agents import get_agent
from sourdough.company.task_attestations import TaskRecord, get_task
from sourdough.company.task_steer import wake_for_input
from sourdough.company.tasks import (
    WaitOutput,
    _default_task_prompt,
    ensure_no_unresolved_task_blockers,
)
from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import ConflictError, SourdoughError, ValidationError
from sourdough.platform.sovereignty import get_company
from sourdough.runtime.runner_rollover import _collect_handoff_context
from sourdough.runtime.sessions import (
    append_session_event,
    create_session,
    get_session,
    park_session_queued,
    task_has_untrusted_external,
    transition_session_terminal,
)
from sourdough.security.audit import append_audit_event
from sourdough.security.policy import classify_workspace_path

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sourdough.foundation.ports import GitDiffResult, GitProvider
    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.foundation.types import AgentPolicy, JsonValue, PriorityLane, Provenance
    from sourdough.platform.db.runtime import CompanyDatabase, SqlReadHandle, SqlWriteHandle

_PENDING_INPUT_PAGE_SIZE = 100
_MAX_HANDOFF_PENDING_INPUTS = 1_000
_MAX_HANDOFF_TASK_SESSIONS = 500
_ROLLOVER_CHECKPOINT_KEYS: tuple[str, ...] = (
    "steering_notes",
    "recent_progress",
    "blob_refs",
    "child_results",
    "open_work",
    "open_work_coverage_complete",
    "open_work_has_more_proposals",
    "open_work_has_more_external_actions",
    "open_work_truncated_note",
)


@dataclass(frozen=True, slots=True)
class PreparedHandoffSnapshot:
    """Off-lock branch snapshot prepared while active writers are fenced before handoff."""

    git_branch: str
    branch_exists: bool
    branch_head_sha: str | None
    diff: GitDiffResult | None


def prepare_handoff_branch_snapshot(
    git: GitProvider, *, company_id: str, git_branch: str
) -> PreparedHandoffSnapshot:
    """Compute branch existence, pinned head SHA, and three-dot diff OUTSIDE SQLite write locks."""
    head_sha = git.head_sha(company_id, git_branch)
    if head_sha is None:
        return PreparedHandoffSnapshot(
            git_branch=git_branch, branch_exists=False, branch_head_sha=None, diff=None
        )
    diff = git.diff(company_id, "main", git_branch)
    return PreparedHandoffSnapshot(
        git_branch=git_branch, branch_exists=True, branch_head_sha=head_sha, diff=diff
    )


def _normalize_provenance(raw_prov: str) -> Provenance:
    if raw_prov == "human_judgment":
        return "human_judgment"
    if raw_prov == "untrusted_external":
        return "untrusted_external"
    if raw_prov == "trusted_charter":
        return "trusted_charter"
    return "internal_workspace"


def _extract_latest_progress(tx: SqlReadHandle | SqlWriteHandle, *, task_id: str) -> str:
    prog_rows = tx.fetch_bounded(
        "SELECT se.payload_json FROM session_events se "
        "JOIN sessions s ON s.session_id = se.session_id "
        "WHERE s.task_id = ? AND s.parent_session_id IS NULL "
        "AND se.event_type IN ('llm_output', 'compaction') "
        "ORDER BY se.created_at DESC, se.rowid DESC;",
        (task_id,),
        max_rows=5,
    ).items
    for row in prog_rows:
        if isinstance(row["payload_json"], str):
            parsed = json.loads(row["payload_json"])
            if isinstance(parsed, dict):
                text = parsed.get("text") or parsed.get("summary") or parsed.get("prior_progress")
                if isinstance(text, str) and text.strip():
                    return text.strip()[:2048]
                recent = parsed.get("recent_progress")
                if isinstance(recent, list):
                    joined = "\n".join(
                        item.strip() for item in recent if isinstance(item, str) and item.strip()
                    )
                    if joined:
                        return joined[:2048]
    return ""


def _extract_latest_compaction_checkpoint(
    tx: SqlReadHandle | SqlWriteHandle, *, task_id: str
) -> dict[str, object]:
    """Carry forward structured shift-rollover/handoff checkpoint fields across owner handoff."""
    row = tx.fetchone(
        "SELECT se.payload_json FROM session_events se "
        "JOIN sessions s ON s.session_id = se.session_id "
        "WHERE s.task_id = ? AND s.parent_session_id IS NULL AND se.event_type = 'compaction' "
        "ORDER BY se.created_at DESC, se.rowid DESC LIMIT 1;",
        (task_id,),
    )
    if row is None or not isinstance(row["payload_json"], str):
        return {}
    parsed = json.loads(row["payload_json"])
    if not isinstance(parsed, dict):
        return {}
    carried: dict[str, object] = {}
    for key in _ROLLOVER_CHECKPOINT_KEYS:
        if key not in parsed:
            continue
        val = parsed[key]
        if val is None or val == [] or val == "":
            continue
        if key == "open_work_coverage_complete" and val is True:
            continue
        if (
            key in {"open_work_has_more_proposals", "open_work_has_more_external_actions"}
            and val is False
        ):
            continue
        carried[key] = val
    return carried


def _collect_durable_human_steering(
    tx: SqlReadHandle | SqlWriteHandle, *, task_id: str
) -> list[str]:
    """Collect durable human steering & proposal resolutions across top-level sessions."""
    notes: list[str] = []
    seen: set[str] = set()
    cursor_rowid = 0
    while True:
        page = tx.fetch_bounded(
            "SELECT se.rowid, se.payload_json FROM session_events se "
            "JOIN sessions s ON s.session_id = se.session_id "
            "WHERE s.task_id = ? AND s.parent_session_id IS NULL "
            "AND ((se.event_type = 'turn_input' AND se.provenance = 'human_judgment') "
            "     OR se.event_type = 'proposal_resolution') "
            "AND se.rowid > ? ORDER BY se.rowid ASC;",
            (task_id, cursor_rowid),
            max_rows=_PENDING_INPUT_PAGE_SIZE,
        )
        if not page.items:
            break
        for row in page.items:
            cursor_rowid = int(row["rowid"] or cursor_rowid)
            raw = row["payload_json"]
            if not isinstance(raw, str):
                continue
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                continue
            note = str(parsed.get("text") or parsed.get("resolution_note") or "").strip()
            if note:
                clipped = note[:512]
                if clipped not in seen:
                    seen.add(clipped)
                    notes.append(clipped)
        if not page.has_more:
            break
    return notes[-10:]


def _merge_steering_notes(checkpoint: dict[str, object], durable_steering: list[str]) -> None:
    if not durable_steering:
        return
    existing_raw = checkpoint.get("steering_notes")
    merged: list[str] = []
    seen: set[str] = set()
    if isinstance(existing_raw, list):
        for item in existing_raw:
            if isinstance(item, str) and item.strip() and item not in seen:
                seen.add(item)
                merged.append(item)
    for note in durable_steering:
        if note not in seen:
            seen.add(note)
            merged.append(note)
    checkpoint["steering_notes"] = merged[-10:]


def _merge_latest_session_handoff_context(
    tx: SqlWriteHandle, *, session_id: str, checkpoint: dict[str, object]
) -> None:
    """Merge child wait targets, blob refs, and open work from the latest session before cancel."""
    ses = get_session(tx, session_id)
    (
        steering_notes,
        progress_notes,
        blob_refs,
        child_results,
        open_work,
        open_work_complete,
        has_more_proposals,
        has_more_external_actions,
    ) = _collect_handoff_context(tx, ses=ses)
    _merge_steering_notes(checkpoint, steering_notes)
    if progress_notes and "recent_progress" not in checkpoint:
        checkpoint["recent_progress"] = progress_notes
    if blob_refs:
        existing_blobs = checkpoint.get("blob_refs")
        merged_blobs: list[str] = (
            [str(b) for b in existing_blobs if isinstance(b, str) and b.strip()]
            if isinstance(existing_blobs, list)
            else []
        )
        for bid in blob_refs:
            if bid not in merged_blobs:
                merged_blobs.append(bid)
        checkpoint["blob_refs"] = merged_blobs[-10:]
    if child_results:
        checkpoint["child_results"] = child_results[-10:]
    if open_work or not open_work_complete:
        checkpoint["open_work"] = open_work
        checkpoint["open_work_coverage_complete"] = open_work_complete
        if has_more_proposals:
            checkpoint["open_work_has_more_proposals"] = True
        if has_more_external_actions:
            checkpoint["open_work_has_more_external_actions"] = True
        if not open_work_complete:
            checkpoint["open_work_truncated_note"] = (
                "Open work list was truncated at 20 items per kind; query task/session state "
                "for remaining pending proposals or external actions."
            )


def _extract_prior_handoff_state(
    tx: SqlWriteHandle, *, task_id: str
) -> tuple[str, dict[str, object], list[tuple[Provenance, dict[str, JsonValue]]]]:
    """Extract prior progress, structured compaction checkpoint, and pending `turn_input`s."""
    progress = _extract_latest_progress(tx, task_id=task_id)
    checkpoint = _extract_latest_compaction_checkpoint(tx, task_id=task_id)
    _merge_steering_notes(checkpoint, _collect_durable_human_steering(tx, task_id=task_id))
    pending_inputs: list[tuple[Provenance, dict[str, JsonValue]]] = []
    latest_ses = tx.fetchone(
        "SELECT session_id FROM sessions WHERE task_id = ? AND parent_session_id IS NULL "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1;",
        (task_id,),
    )
    if latest_ses is None:
        return progress, checkpoint, pending_inputs
    lsid = str(latest_ses["session_id"])
    _merge_latest_session_handoff_context(tx, session_id=lsid, checkpoint=checkpoint)
    last_llm = tx.fetchone(
        "SELECT MAX(event_seq) AS m FROM session_events "
        "WHERE session_id = ? AND event_type = 'llm_output';",
        (lsid,),
    )
    cursor_seq = int(last_llm["m"] or 0) if (last_llm and last_llm["m"] is not None) else 0
    while True:
        page = tx.fetch_bounded(
            "SELECT event_seq, provenance, payload_json FROM session_events "
            "WHERE session_id = ? AND event_type = 'turn_input' AND event_seq > ? "
            "ORDER BY event_seq ASC;",
            (lsid, cursor_seq),
            max_rows=_PENDING_INPUT_PAGE_SIZE,
        )
        for r in page.items:
            cursor_seq = int(r["event_seq"] or cursor_seq)
            payload = json.loads(str(r["payload_json"] or "{}"))
            if isinstance(payload, dict):
                pending_inputs.append((_normalize_provenance(str(r["provenance"])), payload))
        if not page.has_more:
            break
        if len(pending_inputs) >= _MAX_HANDOFF_PENDING_INPUTS:
            raise ConflictError(
                "handoff_pending_inputs_overflow",
                "Pending turn inputs exceed handoff carryover bound; cannot drop instructions.",
            )
    return progress, checkpoint, pending_inputs


def _extract_applicable_handoff_schedule(
    tx: SqlReadHandle | SqlWriteHandle,
    *,
    task_id: str,
    prior_task_lane: PriorityLane,
    eff_lane: PriorityLane,
) -> tuple[PriorityLane, str | None, str | None]:
    """Preserve company-level deferrals and anti-starvation priority promotions across handoff."""
    row = tx.fetchone(
        "SELECT priority_lane, not_before_at, wait_spec_json FROM sessions "
        "WHERE task_id = ? AND parent_session_id IS NULL "
        "AND status IN ('queued', 'running', 'waiting_proposal', 'waiting_async') "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1;",
        (task_id,),
    )
    if row is None:
        return eff_lane, None, None
    old_lane_raw = int(row["priority_lane"] or eff_lane)
    old_lane: PriorityLane = 1 if old_lane_raw == 1 else (3 if old_lane_raw == 3 else 2)
    was_promoted = old_lane < prior_task_lane
    preserved_lane: PriorityLane = (
        old_lane if (was_promoted and eff_lane == prior_task_lane) else eff_lane
    )
    raw_nb = str(row["not_before_at"]) if row["not_before_at"] is not None else None
    raw_ws = str(row["wait_spec_json"]) if row["wait_spec_json"] is not None else None
    if raw_ws:
        try:
            parsed = json.loads(raw_ws)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and parsed.get("deferral_kind") == "agent_daily_exhausted":
            return preserved_lane, None, None
    return preserved_lane, raw_nb, raw_ws


def _seed_handoff_session_events_in_tx(
    tx: SqlWriteHandle,
    *,
    new_session_id: str,
    task: TaskRecord,
    new_agent_slug: str,
    eff_title: str,
    eff_description: str,
    branch_head_sha: str | None,
    has_untrusted: bool,
    prior_progress: str,
    prior_checkpoint: Mapping[str, object],
    pending_inputs: list[tuple[Provenance, dict[str, JsonValue]]],
    clock: Clock,
    scrubber: SecretScrubber | None,
) -> None:
    carry_prov: Provenance = "untrusted_external" if has_untrusted else "internal_workspace"
    has_branch_commits = branch_head_sha is not None and branch_head_sha != task.base_commit_sha
    if has_untrusted or prior_progress or prior_checkpoint or pending_inputs or has_branch_commits:
        carryover_payload: dict[str, object] = {
            "kind": "shift_handoff",
            "handoff_reason": "owner_handoff",
            "task_id": task.task_id,
            "task_title": eff_title[:512],
            "task_description": eff_description[:4096],
            "acceptance_criteria": (task.acceptance_criteria or "")[:2048],
            "git_branch": task.git_branch,
            "head_commit_sha": branch_head_sha or task.base_commit_sha,
            "prior_progress": prior_progress,
            **prior_checkpoint,
        }
        append_session_event(
            tx,
            session_id=new_session_id,
            event_type="compaction",
            provenance=carry_prov,
            payload=carryover_payload,
            clock=clock,
            scrubber=scrubber,
        )
    if pending_inputs:
        for prov, payload in pending_inputs:
            append_session_event(
                tx,
                session_id=new_session_id,
                event_type="turn_input",
                provenance=prov,
                payload=payload,
                clock=clock,
                scrubber=scrubber,
            )
    else:
        append_session_event(
            tx,
            session_id=new_session_id,
            event_type="turn_input",
            provenance="internal_workspace",
            payload={
                "text": _default_task_prompt(
                    title=eff_title[:512],
                    description=eff_description[:4096],
                    acceptance_criteria=task.acceptance_criteria,
                    review_branch=task.review_branch,
                ),
            },
            clock=clock,
            scrubber=scrubber,
        )
    append_session_event(
        tx,
        session_id=new_session_id,
        event_type="system_notice",
        provenance="internal_workspace",
        payload={
            "message": f"Task handed off to `{new_agent_slug}`. Continue on `{task.git_branch}`."
        },
        clock=clock,
        scrubber=scrubber,
    )


def _validate_handoff_branch_ownership_in_tx(
    tx: SqlWriteHandle,
    *,
    handoff_snapshot: PreparedHandoffSnapshot,
    new_agent_slug: str,
    new_agent_policy: AgentPolicy,
) -> None:
    if not handoff_snapshot.branch_exists:
        return
    if handoff_snapshot.diff is None:
        raise ValidationError(
            "handoff_diff_required", "PreparedHandoffSnapshot must include diff when branch exists."
        )
    company = get_company(tx)
    conflicting = [
        e.path
        for e in handoff_snapshot.diff.entries
        if classify_workspace_path(
            normalized_path=e.path,
            acting_agent_slug=new_agent_slug,
            company_policy=company.policy,
            agent_policy=new_agent_policy,
            is_delete=(e.status == "deleted"),
        )
        == "hard_denied"
    ]
    if conflicting:
        raise ConflictError(
            "handoff_branch_ownership_conflict",
            "Existing branch commits touch paths outside the new owner's write boundary.",
            details={"conflicting_paths": conflicting},
        )


def _perform_owner_handoff(
    tx: SqlWriteHandle,
    *,
    task: TaskRecord,
    eff_title: str,
    eff_description: str,
    eff_lane: PriorityLane,
    new_owner_agent_id: str,
    handoff_snapshot: PreparedHandoffSnapshot,
    trace_id: str,
    clock: Clock,
    scrubber: SecretScrubber | None = None,
) -> list[str]:
    if task.status == "waiting_human":
        raise ConflictError(
            "task_waiting_human", "Resolve human stop before handing off a waiting_human task."
        )
    if handoff_snapshot.git_branch != task.git_branch:
        raise ConflictError(
            "handoff_snapshot_mismatch", "PreparedHandoffSnapshot branch mismatches target task."
        )
    if (
        tx.fetchone(
            "SELECT 1 FROM sessions WHERE task_id = ? AND status = 'running' LIMIT 1;",
            (task.task_id,),
        )
        is not None
    ):
        raise ConflictError(
            "handoff_requires_fenced_session",
            "Fence running task sessions via handoff_task_coordinated before taking branch diff.",
        )
    new_agent = get_agent(tx, new_owner_agent_id)
    if new_agent.status != "active":
        raise ConflictError(
            "agent_not_active", f"Target agent '{new_owner_agent_id}' is not active."
        )
    ensure_no_unresolved_task_blockers(tx, task.task_id)
    _validate_handoff_branch_ownership_in_tx(
        tx,
        handoff_snapshot=handoff_snapshot,
        new_agent_slug=new_agent.slug,
        new_agent_policy=new_agent.policy,
    )
    if task.status == "blocked":
        return []

    preserved_lane, preserved_nb, preserved_ws = _extract_applicable_handoff_schedule(
        tx, task_id=task.task_id, prior_task_lane=task.priority_lane, eff_lane=eff_lane
    )
    has_untrusted = task_has_untrusted_external(tx, task.task_id)
    prior_progress, prior_checkpoint, pending_inputs = _extract_prior_handoff_state(
        tx, task_id=task.task_id
    )

    sandboxes: list[str] = []
    active_rows = tx.fetch_bounded(
        "SELECT session_id FROM sessions WHERE task_id = ? AND parent_session_id IS NULL "
        "AND status IN ('queued', 'running', 'waiting_proposal', 'waiting_async');",
        (task.task_id,),
        max_rows=10,
    ).items
    for row in active_rows:
        _, sbx = transition_session_terminal(
            tx,
            session_id=str(row["session_id"]),
            target_status="cancelled",
            trace_id=trace_id,
            clock=clock,
            scrubber=scrubber,
        )
        sandboxes.extend(sbx)

    new_ses = create_session(
        tx,
        task_id=task.task_id,
        agent_id=new_owner_agent_id,
        priority_lane=preserved_lane,
        isolation_scope="standard",
        not_before_at=preserved_nb,
        clock=clock,
    )
    if preserved_ws is not None:
        tx.execute(
            "UPDATE sessions SET wait_spec_json = ? WHERE session_id = ?;",
            (preserved_ws, new_ses.session_id),
        )
    _seed_handoff_session_events_in_tx(
        tx,
        new_session_id=new_ses.session_id,
        task=task,
        new_agent_slug=new_agent.slug,
        eff_title=eff_title,
        eff_description=eff_description,
        branch_head_sha=handoff_snapshot.branch_head_sha,
        has_untrusted=has_untrusted,
        prior_progress=prior_progress,
        prior_checkpoint=prior_checkpoint,
        pending_inputs=pending_inputs,
        clock=clock,
        scrubber=scrubber,
    )
    return sandboxes


def _snapshot_task_session_epochs(
    tx: SqlReadHandle | SqlWriteHandle, *, task_id: str
) -> dict[str, int]:
    """Return exact `{session_id: lease_epoch}` map across all task sessions."""
    page = tx.fetch_bounded(
        "SELECT session_id, lease_epoch FROM sessions WHERE task_id = ? ORDER BY session_id ASC;",
        (task_id,),
        max_rows=_MAX_HANDOFF_TASK_SESSIONS,
    )
    if page.has_more:
        raise ConflictError(
            "handoff_session_history_overflow",
            "Task session history exceeds handoff epoch verification bound.",
        )
    return {str(r["session_id"]): int(r["lease_epoch"] or 0) for r in page.items}


def _verify_handoff_session_epochs_in_tx(
    tx: SqlWriteHandle,
    *,
    task_id: str,
    expected_session_epochs: Mapping[str, int] | None,
    expected_max_session_epoch: int | None,
) -> None:
    if expected_session_epochs is not None:
        if _snapshot_task_session_epochs(tx, task_id=task_id) != dict(expected_session_epochs):
            raise ConflictError(
                "handoff_branch_head_stale",
                "A session ran while computing the handoff diff; retry handoff.",
            )
    elif expected_max_session_epoch is not None:
        ep_row = tx.fetchone(
            "SELECT COALESCE(MAX(lease_epoch), 0) AS m FROM sessions WHERE task_id = ?;",
            (task_id,),
        )
        if (int(ep_row["m"] or 0) if ep_row is not None else 0) != expected_max_session_epoch:
            raise ConflictError(
                "handoff_branch_head_stale",
                "A session ran while computing the handoff diff; retry handoff.",
            )


def _notify_task_edit(
    tx: SqlWriteHandle,
    *,
    task: TaskRecord,
    changed: list[str],
    clock: Clock,
    scrubber: SecretScrubber | None,
    wait_output: WaitOutput | None,
) -> None:
    row = tx.fetchone(
        "SELECT session_id FROM sessions WHERE task_id=? AND parent_session_id IS NULL "
        "AND status IN ('queued','running','waiting_async','waiting_proposal');",
        (task.task_id,),
    )
    if not row:
        return
    owner = get_session(tx, str(row["session_id"]))
    if owner.status == "waiting_async":
        wake_for_input(
            tx,
            ses=owner,
            clock=clock,
            scrubber=scrubber,
            output=wait_output or WaitOutput(RuntimeConfig(), None, None),
        )
    append_session_event(
        tx,
        session_id=owner.session_id,
        event_type="turn_input",
        provenance="internal_workspace",
        payload={
            "text": f"Task updated ({', '.join(changed)}). "
            f"Current assignment available through task_query(task_id='{task.task_id}').",
            "changed_fields": ", ".join(changed),
        },
        clock=clock,
        input_kind="assignment_edit",
        scrubber=scrubber,
    )


def update_or_handoff_task(
    tx: SqlWriteHandle,
    *,
    task_id: str,
    expected_version: int,
    actor_id: str,
    device_id: str | None,
    trace_id: str,
    clock: Clock,
    title: str | None = None,
    description: str | None = None,
    priority_lane: PriorityLane | None = None,
    new_owner_agent_id: str | None = None,
    wait_output: WaitOutput | None = None,
    handoff_snapshot: PreparedHandoffSnapshot | None = None,
    expected_max_session_epoch: int | None = None,
    expected_session_epochs: Mapping[str, int] | None = None,
    scrubber: SecretScrubber | None = None,
) -> tuple[TaskRecord, tuple[str, ...]]:
    """Update task metadata or execute one-step atomic handoff using a fenced off-lock snapshot."""
    current = get_task(tx, task_id)
    if current.status in {"done", "cancelled"}:
        raise ConflictError("task_terminal", f"Task '{task_id}' is already '{current.status}'.")
    if current.version != expected_version:
        raise ConflictError("version_conflict", "Task version mismatch.")
    if title is not None and not title.strip():
        raise ValidationError("invalid_task_title", "Task title must not be empty.")

    eff_title = title.strip() if title is not None else current.title
    eff_desc = description.strip() if description is not None else current.description
    eff_lane = priority_lane if priority_lane is not None else current.priority_lane
    sandboxes: list[str] = []
    now_iso = format_utc(clock.now_utc())
    owner_id = current.owner_agent_id

    if new_owner_agent_id is not None and new_owner_agent_id != current.owner_agent_id:
        if handoff_snapshot is None:
            raise ValidationError(
                "handoff_snapshot_required",
                "Owner handoff requires an off-lock PreparedHandoffSnapshot.",
            )
        _verify_handoff_session_epochs_in_tx(
            tx,
            task_id=task_id,
            expected_session_epochs=expected_session_epochs,
            expected_max_session_epoch=expected_max_session_epoch,
        )
        sandboxes.extend(
            _perform_owner_handoff(
                tx,
                task=current,
                eff_title=eff_title,
                eff_description=eff_desc,
                eff_lane=eff_lane,
                new_owner_agent_id=new_owner_agent_id,
                handoff_snapshot=handoff_snapshot,
                trace_id=trace_id,
                clock=clock,
                scrubber=scrubber,
            )
        )
        owner_id = new_owner_agent_id
    elif priority_lane is not None and priority_lane != current.priority_lane:
        tx.execute(
            "UPDATE sessions SET priority_lane = ?, updated_at = ? WHERE task_id = ? "
            "AND status IN ('queued', 'running', 'waiting_proposal', 'waiting_async');",
            (eff_lane, now_iso, task_id),
        )

    updated = tx.execute(
        "UPDATE tasks SET title = ?, description = ?, priority_lane = ?, owner_agent_id = ?, "
        "version = version + 1, updated_at = ? WHERE task_id = ? AND version = ?;",
        (eff_title, eff_desc, eff_lane, owner_id, now_iso, task_id, expected_version),
    )
    if updated != 1:
        raise ConflictError("version_conflict", "Task version mismatch.")
    changes = [
        key
        for key, old, new in (
            ("title", current.title, eff_title),
            ("description", current.description, eff_desc),
            ("priority", current.priority_lane, eff_lane),
        )
        if old != new
    ]
    if owner_id == current.owner_agent_id and changes:
        _notify_task_edit(
            tx,
            task=current,
            changed=changes,
            clock=clock,
            scrubber=scrubber,
            wait_output=wait_output,
        )
    append_audit_event(
        tx,
        actor_type="member",
        actor_id=actor_id,
        device_id=device_id,
        event_name="task.updated",
        target_ref=task_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
        details={"owner_agent_id": owner_id, "priority_lane": eff_lane},
    )
    return get_task(tx, task_id), tuple(sandboxes)


def handoff_task_coordinated(
    db: CompanyDatabase,
    *,
    company_id: str,
    git: GitProvider,
    task_id: str,
    expected_version: int,
    actor_id: str,
    device_id: str | None,
    trace_id: str,
    clock: Clock,
    new_owner_agent_id: str,
    title: str | None = None,
    description: str | None = None,
    priority_lane: PriorityLane | None = None,
    scrubber: SecretScrubber | None = None,
    sandboxes_to_destroy: list[str] | None = None,
) -> tuple[TaskRecord, tuple[str, ...]]:
    """Two-phase fenced handoff: park live writers -> off-lock Git diff -> atomic CAS handoff."""
    fenced_sandboxes: list[str] = []
    with db.write_tx() as tx:
        task = get_task(tx, task_id)
        if task.status in {"done", "cancelled"}:
            raise ConflictError("task_terminal", f"Task '{task_id}' is already '{task.status}'.")
        if task.version != expected_version:
            raise ConflictError("version_conflict", "Task version mismatch.")
        target_agent = get_agent(tx, new_owner_agent_id)
        if target_agent.status != "active":
            raise ConflictError(
                "agent_not_active", f"Target agent '{new_owner_agent_id}' is not active."
            )
        ensure_no_unresolved_task_blockers(tx, task_id)
        running_rows = tx.fetch_bounded(
            "SELECT session_id, lease_epoch, sandbox_id FROM sessions "
            "WHERE task_id = ? AND status = 'running';",
            (task_id,),
            max_rows=50,
        ).items
        for row in running_rows:
            if row["sandbox_id"] is not None:
                fenced_sandboxes.append(str(row["sandbox_id"]))
            park_session_queued(
                tx,
                session_id=str(row["session_id"]),
                expected_lease_epoch=int(row["lease_epoch"] or 0),
                clock=clock,
            )
        fenced_epochs = _snapshot_task_session_epochs(tx, task_id=task_id)
        git_branch = task.git_branch

    if sandboxes_to_destroy is not None and fenced_sandboxes:
        sandboxes_to_destroy.extend(fenced_sandboxes)

    try:
        snapshot = prepare_handoff_branch_snapshot(
            git, company_id=company_id, git_branch=git_branch
        )
        with db.write_tx() as tx:
            updated_task, handoff_sbx = update_or_handoff_task(
                tx,
                task_id=task_id,
                expected_version=expected_version,
                actor_id=actor_id,
                device_id=device_id,
                trace_id=trace_id,
                clock=clock,
                title=title,
                description=description,
                priority_lane=priority_lane,
                new_owner_agent_id=new_owner_agent_id,
                handoff_snapshot=snapshot,
                expected_session_epochs=fenced_epochs,
                scrubber=scrubber,
            )
    except SourdoughError as exc:
        if fenced_sandboxes:
            exc.details["sandboxes_to_destroy"] = list(dict.fromkeys(fenced_sandboxes))
        raise
    if sandboxes_to_destroy is not None and handoff_sbx:
        sandboxes_to_destroy.extend(handoff_sbx)
    return updated_task, (*fenced_sandboxes, *handoff_sbx)
