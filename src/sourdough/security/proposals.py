"""L2 4-Human-Stops `proposals` state machine, CAS resolution, non-repudiation, and expiry."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict
from pydantic import ValidationError as PydanticValidationError

from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from sourdough.foundation.ids import new_id
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import (
    CoverageResult,
    CursorPage,
    FulfillmentStatus,
    MemberRole,
    ProposalActionKind,
    ProposalStatus,
    StopKind,
    sha256_hex,
)
from sourdough.security.audit import serialize_scrubbed_json

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from sourdough.foundation.ids import EntityKind
    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle

_DEFAULT_TTL_BY_ACTION: dict[ProposalActionKind, int] = {
    "external_action": 86_400 * 7,
    "gated_merge": 86_400 * 14,
    "strategic_choice": 86_400 * 14,
    "deadlock_retry": 86_400 * 14,
    "deadlock_reconcile": 86_400 * 30,
}


@dataclass(frozen=True, slots=True)
class ProposalRecord:
    """Authoritative row from SQLite `proposals`."""

    proposal_id: str
    task_id: str
    session_id: str
    stop_kind: StopKind
    action_kind: ProposalActionKind
    required_role: MemberRole
    summary: str
    proposed_action_json: str
    payload_sha256: str
    status: ProposalStatus
    fulfillment_status: FulfillmentStatus
    fulfillment_lease_holder: str | None
    fulfillment_lease_epoch: int
    fulfillment_lease_expires_at: str | None
    fulfillment_error: str | None
    resolution_note: str | None
    resolved_by_member_id: str | None
    resolved_by_device_id: str | None
    resolution_signed_envelope_json: str | None
    resolution_signature_ed25519: str | None
    expires_at: str
    consumed_at: str | None
    created_at: str
    resolved_at: str | None


def create_proposal(
    tx: SqlWriteHandle,
    *,
    task_id: str,
    session_id: str,
    stop_kind: StopKind,
    action_kind: ProposalActionKind,
    required_role: MemberRole,
    summary: str,
    proposed_action: Mapping[str, object],
    clock: Clock,
    ttl_seconds: int | None = None,
    payload_sha256_override: str | None = None,
    scrubber: SecretScrubber | None = None,
    id_generator: Callable[[EntityKind], str] = new_id,
) -> ProposalRecord:
    """Insert a new `pending` `Proposal` with canonical `payload_sha256` and TTL."""
    if required_role == "viewer":
        raise ValidationError(
            "invalid_required_role", "Proposal required_role must be owner or operator."
        )
    if not summary.strip():
        raise ValidationError("invalid_proposal_summary", "Proposal summary must not be empty.")
    proposal_id = id_generator("proposal")
    now = clock.now_utc()
    now_iso = format_utc(now)
    default_ttl = _DEFAULT_TTL_BY_ACTION[action_kind]
    if ttl_seconds is not None:
        if ttl_seconds < 1:
            raise ValidationError(
                "invalid_proposal_ttl",
                "Proposal ttl_seconds must be a positive integer.",
            )
        effective_ttl = min(ttl_seconds, default_ttl)
    else:
        effective_ttl = default_ttl
    expires_iso = format_utc(now + timedelta(seconds=effective_ttl))

    active_scrubber = scrubber or SecretScrubber()
    scrubbed_json = serialize_scrubbed_json(
        proposed_action,
        scrubber=active_scrubber,
        separators=(",", ":"),
    )
    scrubbed_summary = active_scrubber.scrub_text(summary.strip())
    digest = payload_sha256_override or sha256_hex(scrubbed_json.encode("utf-8"))

    tx.execute(
        "INSERT INTO proposals ("
        "proposal_id, task_id, session_id, stop_kind, action_kind, required_role, "
        "summary, proposed_action_json, payload_sha256, status, fulfillment_status, "
        "fulfillment_lease_epoch, expires_at, created_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'not_applicable', 0, ?, ?);",
        (
            proposal_id,
            task_id,
            session_id,
            stop_kind,
            action_kind,
            required_role,
            scrubbed_summary,
            scrubbed_json,
            digest,
            expires_iso,
            now_iso,
        ),
    )
    return get_proposal(tx, proposal_id)


def get_proposal(handle: SqlReadHandle | SqlWriteHandle, proposal_id: str) -> ProposalRecord:
    """Fetch a single `Proposal` by ID."""
    row = handle.fetchone("SELECT * FROM proposals WHERE proposal_id = ?;", (proposal_id,))
    if row is None:
        raise NotFoundError("proposal_not_found", f"Proposal '{proposal_id}' not found.")
    return _row_to_proposal(row)


def list_proposals(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    status: ProposalStatus | None = None,
    task_id: str | None = None,
    cursor: str | None = None,
    limit: int = 50,
) -> CursorPage[ProposalRecord]:
    """List proposals newest-first with cursor pagination."""
    bounded = max(1, min(limit, 200))
    clauses: list[str] = []
    params: list[str | int] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if task_id is not None:
        clauses.append("task_id = ?")
        params.append(task_id)
    if cursor is not None:
        clauses.append("proposal_id < ?")
        params.append(cursor)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    params.append(bounded + 1)
    page = handle.fetch_bounded(
        f"SELECT * FROM proposals {where}ORDER BY proposal_id DESC LIMIT ?;",
        tuple(params),
        max_rows=bounded,
    )
    items = tuple(_row_to_proposal(r) for r in page.items)
    return CursorPage(
        items=items,
        next_cursor=items[-1].proposal_id if page.has_more and items else None,
        has_more=page.has_more,
    )


def list_recent_taste_precedents(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    limit: int = 10,
) -> CoverageResult[ProposalRecord]:
    """Return recent taste-bearing resolved proposals with honest truncation coverage."""
    bounded = max(1, min(limit, 200))
    page = handle.fetch_bounded(
        "SELECT * FROM proposals "
        "WHERE status IN ('approved', 'steered', 'rejected') "
        "AND resolution_note IS NOT NULL AND trim(resolution_note) <> '' "
        "ORDER BY "
        "CASE WHEN status IN ('steered', 'rejected') OR stop_kind = 'authority_expansion' "
        "THEN 0 ELSE 1 END ASC, "
        "resolved_at DESC "
        "LIMIT ?;",
        (bounded + 1,),
        max_rows=bounded,
    )
    return CoverageResult(
        items=tuple(_row_to_proposal(r) for r in page.items),
        has_more=page.has_more,
        coverage_complete=page.coverage_complete,
    )


def transition_proposal_human_decision(
    tx: SqlWriteHandle,
    *,
    proposal_id: str,
    decision: str,  # approved | steered | rejected
    expected_payload_sha256: str,
    caller_role: MemberRole,
    member_id: str,
    device_id: str,
    signed_envelope_json: str,
    signature_ed25519: str,
    resolution_note: str | None,
    clock: Clock,
    scrubber: SecretScrubber | None = None,
) -> ProposalRecord:
    """Apply single-use CAS human resolution enforcing `required_role` and action-kind guards."""
    if decision not in {"approved", "steered", "rejected"}:
        raise ValidationError("invalid_decision", f"Invalid proposal decision '{decision}'.")
    prop = get_proposal(tx, proposal_id)
    _enforce_role_and_action_guards(prop, decision=decision, caller_role=caller_role)
    if prop.status != "pending" or prop.consumed_at is not None:
        raise ConflictError(
            "proposal_already_resolved", f"Proposal '{proposal_id}' is already '{prop.status}'."
        )
    if prop.payload_sha256 != expected_payload_sha256.lower():
        raise ConflictError(
            "proposal_payload_mismatch",
            "Submitted payload_sha256 does not match pending proposal payload.",
        )

    now_iso = format_utc(clock.now_utc())
    if prop.expires_at <= now_iso:
        raise ConflictError("proposal_expired", f"Proposal '{proposal_id}' has expired.")

    active_scrubber = scrubber or SecretScrubber()
    clean_note = (
        active_scrubber.scrub_text(resolution_note) if resolution_note is not None else None
    )
    fulfillment: FulfillmentStatus = (
        "pending"
        if (decision == "approved" and prop.action_kind == "gated_merge")
        else "not_applicable"
    )
    updated = tx.execute(
        "UPDATE proposals SET status = ?, fulfillment_status = ?, resolution_note = ?, "
        "resolved_by_member_id = ?, resolved_by_device_id = ?, "
        "resolution_signed_envelope_json = ?, resolution_signature_ed25519 = ?, "
        "consumed_at = ?, resolved_at = ? "
        "WHERE proposal_id = ? AND status = 'pending' AND consumed_at IS NULL;",
        (
            decision,
            fulfillment,
            clean_note,
            member_id,
            device_id,
            signed_envelope_json,
            signature_ed25519,
            now_iso,
            now_iso,
            proposal_id,
        ),
    )
    if updated != 1:
        raise ConflictError("proposal_already_resolved", "Concurrent proposal resolution conflict.")
    return get_proposal(tx, proposal_id)


def transition_proposal_reconciled(
    tx: SqlWriteHandle,
    *,
    proposal_id: str,
    member_id: str,
    device_id: str,
    signed_envelope_json: str,
    signature_ed25519: str,
    resolution_note: str | None,
    clock: Clock,
    scrubber: SecretScrubber | None = None,
) -> ProposalRecord:
    """Close a `pending` `deadlock_reconcile` proposal strictly via `/reconcile`."""
    current = get_proposal(tx, proposal_id)
    now_iso = format_utc(clock.now_utc())
    if current.status != "pending" or current.action_kind != "deadlock_reconcile":
        raise ConflictError(
            "proposal_not_reconcilable", f"Proposal '{proposal_id}' is not pending reconcile."
        )
    if current.expires_at <= now_iso:
        raise ConflictError("proposal_expired", f"Proposal '{proposal_id}' has expired.")
    active_scrubber = scrubber or SecretScrubber()
    clean_note = (
        active_scrubber.scrub_text(resolution_note) if resolution_note is not None else None
    )
    updated = tx.execute(
        "UPDATE proposals SET status = 'reconciled', resolution_note = ?, "
        "resolved_by_member_id = ?, resolved_by_device_id = ?, "
        "resolution_signed_envelope_json = ?, resolution_signature_ed25519 = ?, "
        "consumed_at = ?, resolved_at = ? "
        "WHERE proposal_id = ? AND status = 'pending' AND action_kind = 'deadlock_reconcile' "
        "AND consumed_at IS NULL AND expires_at > ?;",
        (
            clean_note,
            member_id,
            device_id,
            signed_envelope_json,
            signature_ed25519,
            now_iso,
            now_iso,
            proposal_id,
            now_iso,
        ),
    )
    if updated != 1:
        raise ConflictError(
            "proposal_not_reconcilable", f"Proposal '{proposal_id}' is not pending reconcile."
        )
    return get_proposal(tx, proposal_id)


def cancel_pending_proposals_for_task(
    tx: SqlWriteHandle,
    *,
    task_id: str,
    clock: Clock,
) -> int:
    """Cancel all pending proposals for a cancelled task cleanly."""
    now_iso = format_utc(clock.now_utc())
    return tx.execute(
        "UPDATE proposals SET status = 'cancelled', resolved_at = ? "
        "WHERE task_id = ? AND status = 'pending';",
        (now_iso, task_id),
    )


def mark_expired_proposals(
    tx: SqlWriteHandle,
    *,
    clock: Clock,
    limit: int = 200,
) -> CoverageResult[ProposalRecord]:
    """Mark a bounded batch of overdue pending proposals as `expired` with honest coverage."""
    bounded = max(1, min(limit, 500))
    now_iso = format_utc(clock.now_utc())
    page = tx.fetch_bounded(
        "SELECT * FROM proposals WHERE status = 'pending' AND expires_at <= ? "
        "ORDER BY expires_at ASC LIMIT ?;",
        (now_iso, bounded + 1),
        max_rows=bounded,
    )
    expired: list[ProposalRecord] = []
    for row in page.items:
        pid = str(row["proposal_id"])
        updated = tx.execute(
            "UPDATE proposals SET status = 'expired', resolved_at = ? "
            "WHERE proposal_id = ? AND status = 'pending';",
            (now_iso, pid),
        )
        if updated == 1:
            expired.append(get_proposal(tx, pid))
    return CoverageResult(
        items=tuple(expired),
        has_more=page.has_more,
        coverage_complete=page.coverage_complete,
    )


class _ProposedExternalActionCodec(BaseModel):
    """Strict boundary codec validating persisted external-action proposal JSON."""

    model_config = ConfigDict(extra="allow", strict=True)

    action_risk: str | None = None
    amount_micros: int | None = None


def _parse_proposed_external_action(raw_json: str) -> _ProposedExternalActionCodec:
    try:
        return _ProposedExternalActionCodec.model_validate_json(raw_json)
    except PydanticValidationError as exc:
        raise ValidationError(
            "invalid_proposed_action",
            "Persisted proposed_action_json failed typed action validation.",
        ) from exc


def _enforce_role_and_action_guards(
    prop: ProposalRecord,
    *,
    decision: str,
    caller_role: MemberRole,
) -> None:
    if prop.action_kind == "deadlock_reconcile":
        raise ValidationError(
            "deadlock_requires_reconcile",
            "deadlock_reconcile proposals must use POST /external-actions/{id}/reconcile.",
        )
    if prop.action_kind == "deadlock_retry" and decision == "approved":
        raise ValidationError(
            "deadlock_requires_steer_or_reject",
            "deadlock_retry proposals only accept 'steered' or 'rejected'.",
        )
    if prop.required_role == "owner" and caller_role != "owner":
        raise AuthorizationError(
            "owner_role_required",
            f"Proposal '{prop.proposal_id}' requires 'owner' authority.",
        )
    if caller_role == "viewer":
        raise AuthorizationError("viewer_cannot_resolve", "Viewers cannot resolve proposals.")
    if decision == "approved" and prop.action_kind == "external_action":
        action = _parse_proposed_external_action(prop.proposed_action_json)
        if action.action_risk == "financial" and (
            action.amount_micros is None or action.amount_micros < 0
        ):
            raise ValidationError(
                "financial_amount_required",
                "Financial action missing non-negative amount_micros cannot be approved.",
            )


def _parse_stop_kind(raw: str) -> StopKind:
    if raw == "financial_threshold":
        return "financial_threshold"
    if raw == "authority_expansion":
        return "authority_expansion"
    if raw == "irreversible_external":
        return "irreversible_external"
    return "unresolvable_deadlock"


def _parse_proposal_action_kind(raw: str) -> ProposalActionKind:
    if raw == "gated_merge":
        return "gated_merge"
    if raw == "strategic_choice":
        return "strategic_choice"
    if raw == "deadlock_retry":
        return "deadlock_retry"
    if raw == "deadlock_reconcile":
        return "deadlock_reconcile"
    return "external_action"


def _parse_member_role(raw: str) -> MemberRole:
    if raw == "owner":
        return "owner"
    if raw == "operator":
        return "operator"
    return "viewer"


def _parse_proposal_status(raw: str) -> ProposalStatus:
    if raw == "approved":
        return "approved"
    if raw == "steered":
        return "steered"
    if raw == "rejected":
        return "rejected"
    if raw == "expired":
        return "expired"
    if raw == "reconciled":
        return "reconciled"
    if raw == "cancelled":
        return "cancelled"
    return "pending"


def _parse_fulfillment_status(raw: str) -> FulfillmentStatus:
    if raw == "pending":
        return "pending"
    if raw == "completed":
        return "completed"
    if raw == "failed":
        return "failed"
    if raw == "cancelled":
        return "cancelled"
    return "not_applicable"


def _row_to_proposal(row: Mapping[str, str | int | float | bytes | None]) -> ProposalRecord:
    return ProposalRecord(
        proposal_id=str(row["proposal_id"]),
        task_id=str(row["task_id"]),
        session_id=str(row["session_id"]),
        stop_kind=_parse_stop_kind(str(row["stop_kind"])),
        action_kind=_parse_proposal_action_kind(str(row["action_kind"])),
        required_role=_parse_member_role(str(row["required_role"])),
        summary=str(row["summary"]),
        proposed_action_json=str(row["proposed_action_json"]),
        payload_sha256=str(row["payload_sha256"]),
        status=_parse_proposal_status(str(row["status"])),
        fulfillment_status=_parse_fulfillment_status(str(row["fulfillment_status"])),
        fulfillment_lease_holder=(
            str(row["fulfillment_lease_holder"])
            if row["fulfillment_lease_holder"] is not None
            else None
        ),
        fulfillment_lease_epoch=int(row["fulfillment_lease_epoch"] or 0),
        fulfillment_lease_expires_at=(
            str(row["fulfillment_lease_expires_at"])
            if row["fulfillment_lease_expires_at"] is not None
            else None
        ),
        fulfillment_error=str(row["fulfillment_error"])
        if row["fulfillment_error"] is not None
        else None,
        resolution_note=str(row["resolution_note"]) if row["resolution_note"] is not None else None,
        resolved_by_member_id=(
            str(row["resolved_by_member_id"]) if row["resolved_by_member_id"] is not None else None
        ),
        resolved_by_device_id=(
            str(row["resolved_by_device_id"]) if row["resolved_by_device_id"] is not None else None
        ),
        resolution_signed_envelope_json=(
            str(row["resolution_signed_envelope_json"])
            if row["resolution_signed_envelope_json"] is not None
            else None
        ),
        resolution_signature_ed25519=(
            str(row["resolution_signature_ed25519"])
            if row["resolution_signature_ed25519"] is not None
            else None
        ),
        expires_at=str(row["expires_at"]),
        consumed_at=str(row["consumed_at"]) if row["consumed_at"] is not None else None,
        created_at=str(row["created_at"]),
        resolved_at=str(row["resolved_at"]) if row["resolved_at"] is not None else None,
    )
