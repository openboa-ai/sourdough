"""L4 reality `Findings` store (evidence-backed opportunities, risks, challenges, OS anomalies)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from sourdough.company.tasks import PreparedTaskGitContext, TaskRecord, create_task
from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.errors import ConflictError, NotFoundError, ValidationError
from sourdough.foundation.ids import new_id
from sourdough.foundation.types import CoverageResult, FindingKind, FindingStatus, Provenance
from sourdough.runtime.sessions import (
    get_session,
    session_has_untrusted_external,
    task_has_untrusted_external,
)
from sourdough.security.audit import append_audit_event

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle


@dataclass(frozen=True, slots=True)
class FindingRecord:
    """Authoritative row from SQLite `findings`."""

    finding_id: str
    source_session_id: str | None
    source_task_id: str | None
    kind: FindingKind
    dedupe_key: str | None
    title: str
    summary: str
    evidence_refs: tuple[str, ...]
    status: FindingStatus
    resolution_note: str | None
    resolved_by_member_id: str | None
    promoted_task_id: str | None
    created_at: str
    updated_at: str
    resolved_at: str | None


def _lookup_deduped_finding_in_tx(
    tx: SqlWriteHandle,
    *,
    norm_dedupe: str | None,
    dedupe_across_resolved: bool,
) -> FindingRecord | None:
    if norm_dedupe is None:
        return None
    existing_open = tx.fetchone(
        "SELECT * FROM findings WHERE dedupe_key = ? AND status = 'open' LIMIT 1;",
        (norm_dedupe,),
    )
    if existing_open is not None:
        return _row_to_finding(existing_open)
    if dedupe_across_resolved:
        existing_any = tx.fetchone(
            "SELECT * FROM findings WHERE dedupe_key = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1;",
            (norm_dedupe,),
        )
        if existing_any is not None:
            return _row_to_finding(existing_any)
    return None


def record_finding(
    tx: SqlWriteHandle,
    *,
    kind: FindingKind,
    title: str,
    summary: str,
    evidence_refs: Sequence[str],
    clock: Clock,
    source_session_id: str | None = None,
    source_task_id: str | None = None,
    dedupe_key: str | None = None,
    dedupe_across_resolved: bool = False,
    scrubber: SecretScrubber | None = None,
) -> FindingRecord:
    """Persist an evidence-backed `Finding` (scoped dedupe; indexed open-finding fast path)."""
    if isinstance(evidence_refs, (str, bytes, bytearray)):
        raise ValidationError(
            "invalid_evidence_refs",
            "evidence_refs must be a sequence of reference strings, not a scalar string.",
        )
    cleaned_refs = [
        scrubber.scrub_text(r.strip()) if scrubber is not None else r.strip()
        for r in evidence_refs
        if isinstance(r, str) and r.strip()
    ]
    if not cleaned_refs:
        raise ValidationError(
            "finding_evidence_required",
            "Findings require at least one concrete evidence reference.",
        )
    if not title.strip() or not summary.strip():
        raise ValidationError("invalid_finding", "Finding title and summary must not be empty.")

    resolved_task_id = source_task_id
    if source_session_id is not None:
        ses = get_session(tx, source_session_id)
        if resolved_task_id is not None and resolved_task_id != ses.task_id:
            raise ValidationError(
                "finding_source_mismatch",
                f"Session '{source_session_id}' belongs to task '{ses.task_id}', "
                f"not '{resolved_task_id}'.",
            )
        resolved_task_id = ses.task_id

    norm_dedupe = (dedupe_key.strip() or None) if dedupe_key is not None else None
    if (
        existing := _lookup_deduped_finding_in_tx(
            tx, norm_dedupe=norm_dedupe, dedupe_across_resolved=dedupe_across_resolved
        )
    ) is not None:
        return existing

    finding_id = new_id("finding")
    now_iso = format_utc(clock.now_utc())
    t_clean = scrubber.scrub_text(title.strip()) if scrubber is not None else title.strip()
    s_clean = scrubber.scrub_text(summary.strip()) if scrubber is not None else summary.strip()
    refs_json = json.dumps(cleaned_refs)
    tx.execute(
        "INSERT INTO findings ("
        "finding_id, source_session_id, source_task_id, kind, dedupe_key, title, summary, "
        "evidence_refs_json, status, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?);",
        (
            finding_id,
            source_session_id,
            resolved_task_id,
            kind,
            norm_dedupe,
            t_clean,
            s_clean,
            refs_json,
            now_iso,
            now_iso,
        ),
    )
    return get_finding(tx, finding_id)


def get_finding(handle: SqlReadHandle | SqlWriteHandle, finding_id: str) -> FindingRecord:
    """Fetch a `Finding` by ID."""
    row = handle.fetchone("SELECT * FROM findings WHERE finding_id = ?;", (finding_id,))
    if row is None:
        raise NotFoundError("finding_not_found", f"Finding '{finding_id}' not found.")
    return _row_to_finding(row)


def list_findings(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    status: FindingStatus | None = None,
    kind: FindingKind | None = None,
    after_cursor: tuple[str, str] | None = None,
    limit: int = 100,
) -> CoverageResult[FindingRecord]:
    """List findings newest-first with `(created_at, finding_id)` pagination & SQL `LIMIT`."""
    clauses: list[str] = []
    params: list[str | int] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if kind is not None:
        clauses.append("kind = ?")
        params.append(kind)
    if after_cursor is not None:
        cur_created_at, cur_id = after_cursor
        clauses.append("(created_at < ? OR (created_at = ? AND finding_id < ?))")
        params.extend((cur_created_at, cur_created_at, cur_id))
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    bounded = max(1, min(limit, 500))
    page = handle.fetch_bounded(
        f"SELECT * FROM findings {where}ORDER BY created_at DESC, finding_id DESC LIMIT ?;",
        (*params, bounded + 1),
        max_rows=bounded,
    )
    return CoverageResult(
        items=tuple(_row_to_finding(r) for r in page.items),
        has_more=page.has_more,
        coverage_complete=not page.has_more,
    )


def resolve_finding(
    tx: SqlWriteHandle,
    *,
    finding_id: str,
    status: Literal["acknowledged", "dismissed"],
    member_id: str,
    device_id: str | None,
    trace_id: str,
    clock: Clock,
    resolution_note: str | None = None,
    scrubber: SecretScrubber | None = None,
) -> FindingRecord:
    """Acknowledge or dismiss a finding (idempotent on unchanged ack; preserves notes)."""
    if status not in {"acknowledged", "dismissed"}:
        raise ValidationError("invalid_finding_status", "Status must be acknowledged or dismissed.")
    current = get_finding(tx, finding_id)
    if current.status not in {"open", "acknowledged"}:
        raise ConflictError("finding_not_open", f"Finding '{finding_id}' is already resolved.")

    clean_note = (
        scrubber.scrub_text(resolution_note.strip())
        if (resolution_note is not None and scrubber is not None)
        else (resolution_note.strip() if resolution_note is not None else None)
    )
    eff_note = clean_note if clean_note is not None else current.resolution_note
    if current.status == status and eff_note == current.resolution_note:
        return current

    now_iso = format_utc(clock.now_utc())
    updated = tx.execute(
        "UPDATE findings SET status = ?, resolution_note = ?, resolved_by_member_id = ?, "
        "resolved_at = ?, updated_at = ? "
        "WHERE finding_id = ? AND status IN ('open', 'acknowledged');",
        (status, eff_note, member_id, now_iso, now_iso, finding_id),
    )
    if updated != 1:
        raise ConflictError("finding_not_open", f"Finding '{finding_id}' is already resolved.")
    append_audit_event(
        tx,
        actor_type="member",
        actor_id=member_id,
        device_id=device_id,
        event_name=f"finding.{status}",
        target_ref=finding_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
    )
    return get_finding(tx, finding_id)


def promote_finding_to_task(
    tx: SqlWriteHandle,
    *,
    finding_id: str,
    member_id: str,
    device_id: str | None,
    trace_id: str,
    config: RuntimeConfig,
    clock: Clock,
    git_context: PreparedTaskGitContext | None = None,
    owner_agent_id: str | None = None,
    base_commit_sha_override: str | None = None,
    scrubber: SecretScrubber | None = None,
) -> tuple[FindingRecord, TaskRecord]:
    """Atomically promote an open/acknowledged `Finding` into a P1 `Task` via CAS."""
    finding = get_finding(tx, finding_id)
    if finding.status not in {"open", "acknowledged"} or finding.promoted_task_id is not None:
        raise ConflictError(
            "finding_already_promoted", f"Finding '{finding_id}' cannot be promoted."
        )
    has_untrusted = (
        finding.source_session_id is not None
        and session_has_untrusted_external(tx, finding.source_session_id)
    ) or (
        finding.source_task_id is not None
        and task_has_untrusted_external(tx, finding.source_task_id)
    )
    # Explicitly tag promoted agent-authored findings (never mislabel as human_judgment!).
    prompt_prov: Provenance = "untrusted_external" if has_untrusted else "internal_workspace"
    task, _ = create_task(
        tx,
        title=finding.title,
        description=f"{finding.summary}\n\nEvidence: {', '.join(finding.evidence_refs)}",
        clock=clock,
        config=config,
        actor_type="member",
        actor_id=member_id,
        device_id=device_id,
        trace_id=trace_id,
        git_context=git_context,
        owner_agent_id=owner_agent_id,
        priority_lane=1,
        initial_prompt_provenance=prompt_prov,
        base_commit_sha_override=base_commit_sha_override,
        scrubber=scrubber,
    )
    now_iso = format_utc(clock.now_utc())
    updated = tx.execute(
        "UPDATE findings SET status = 'promoted', promoted_task_id = ?, "
        "resolved_by_member_id = ?, resolved_at = ?, updated_at = ? "
        "WHERE finding_id = ? AND status IN ('open', 'acknowledged') AND promoted_task_id IS NULL;",
        (task.task_id, member_id, now_iso, now_iso, finding_id),
    )
    if updated != 1:
        raise ConflictError("finding_promote_race", "Concurrent finding promotion conflict.")
    append_audit_event(
        tx,
        actor_type="member",
        actor_id=member_id,
        device_id=device_id,
        event_name="finding.promoted",
        target_ref=finding_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
        details={"promoted_task_id": task.task_id},
    )
    return get_finding(tx, finding_id), task


def _parse_finding_kind(raw: str) -> FindingKind:
    if raw == "risk":
        return "risk"
    if raw == "assumption_challenge":
        return "assumption_challenge"
    if raw == "anomaly":
        return "anomaly"
    return "opportunity"


def _parse_finding_status(raw: str) -> FindingStatus:
    if raw == "promoted":
        return "promoted"
    if raw == "dismissed":
        return "dismissed"
    if raw == "acknowledged":
        return "acknowledged"
    return "open"


def _row_to_finding(row: Mapping[str, str | int | float | bytes | None]) -> FindingRecord:
    refs_loaded = json.loads(str(row["evidence_refs_json"] or "[]"))
    refs = tuple(str(r) for r in refs_loaded) if isinstance(refs_loaded, list) else ()
    return FindingRecord(
        finding_id=str(row["finding_id"]),
        source_session_id=(
            str(row["source_session_id"]) if row["source_session_id"] is not None else None
        ),
        source_task_id=str(row["source_task_id"]) if row["source_task_id"] is not None else None,
        kind=_parse_finding_kind(str(row["kind"])),
        dedupe_key=str(row["dedupe_key"]) if row["dedupe_key"] is not None else None,
        title=str(row["title"]),
        summary=str(row["summary"]),
        evidence_refs=refs,
        status=_parse_finding_status(str(row["status"])),
        resolution_note=str(row["resolution_note"]) if row["resolution_note"] is not None else None,
        resolved_by_member_id=(
            str(row["resolved_by_member_id"]) if row["resolved_by_member_id"] is not None else None
        ),
        promoted_task_id=(
            str(row["promoted_task_id"]) if row["promoted_task_id"] is not None else None
        ),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        resolved_at=str(row["resolved_at"]) if row["resolved_at"] is not None else None,
    )
