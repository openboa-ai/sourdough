"""Bounded-context SQLAlchemy Core ApprovalStore (approval_requests table)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, Unpack

import sqlalchemy as sa
from sqlalchemy.engine import Connection, RowMapping

from sourdough.foundation.contracts.state import (
    ApprovalConsumeOptions,
    ApprovalDecisionOptions,
    HumanGateQueryOptions,
)
from sourdough.foundation.contracts.state_models import ApprovalRequestRecord, ApprovalStatus
from sourdough.foundation.errors import NotFoundError, PreconditionFailedError
from sourdough.foundation.storage.dialect import MAX_STORAGE_ROWS
from sourdough.foundation.storage.schema import approval_requests_table


def _row_to_approval(row: RowMapping) -> ApprovalRequestRecord:
    return ApprovalRequestRecord(
        approval_id=str(row["approval_id"]),
        requester_id=str(row["requester_id"]),
        action=str(row["action"]),
        resource=str(row["resource"]),
        args_redacted_json=str(row["args_redacted_json"] or "{}"),
        payload_json=str(row["payload_json"]) if row["payload_json"] is not None else None,
        args_hash=str(row["args_hash"]),
        preview_json=str(row["preview_json"] or "{}"),
        work_id=str(row["work_id"]) if row["work_id"] is not None else None,
        required_approver=str(row["required_approver"] or "board"),
        status=row["status"],
        decided_by=str(row["decided_by"]) if row["decided_by"] is not None else None,
        decision_note=str(row["decision_note"] or ""),
        expires_at_ns=int(row["expires_at_ns"]) if row["expires_at_ns"] is not None else None,
        consumed_at_ns=int(row["consumed_at_ns"]) if row["consumed_at_ns"] is not None else None,
        executed_at_ns=int(row["executed_at_ns"]) if row["executed_at_ns"] is not None else None,
        created_at_ns=int(row["created_at_ns"]),
    )


class SqlApprovalStore:
    """SQLAlchemy 2.0 Core ApprovalStore enforcing atomic decide and single-use consume."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def create(self, record: ApprovalRequestRecord) -> ApprovalRequestRecord:
        self._conn.execute(
            sa.insert(approval_requests_table).values(
                approval_id=record.approval_id,
                requester_id=record.requester_id,
                action=record.action,
                resource=record.resource,
                args_redacted_json=record.args_redacted_json,
                payload_json=record.payload_json,
                args_hash=record.args_hash,
                preview_json=record.preview_json,
                work_id=record.work_id,
                required_approver=record.required_approver,
                status=record.status,
                decided_by=record.decided_by,
                decision_note=record.decision_note,
                expires_at_ns=record.expires_at_ns,
                consumed_at_ns=record.consumed_at_ns,
                executed_at_ns=record.executed_at_ns,
                created_at_ns=record.created_at_ns,
            )
        )
        return record

    def get(self, approval_id: str) -> ApprovalRequestRecord | None:
        row = (
            self._conn.execute(
                sa.select(approval_requests_table).where(
                    approval_requests_table.c.approval_id == approval_id
                )
            )
            .mappings()
            .first()
        )
        return _row_to_approval(row) if row is not None else None

    def find_matching_pending(
        self,
        *,
        requester_id: str,
        action: str,
        resource: str,
        args_hash: str,
        now_ns: int,
    ) -> ApprovalRequestRecord | None:
        t = approval_requests_table
        row = (
            self._conn.execute(
                sa.select(t)
                .where(
                    t.c.requester_id == requester_id,
                    t.c.action == action,
                    t.c.resource == resource,
                    t.c.args_hash == args_hash,
                    t.c.status == "pending",
                    sa.or_(t.c.expires_at_ns.is_(None), t.c.expires_at_ns > now_ns),
                )
                .order_by(t.c.created_at_ns.desc())
                .limit(1)
            )
            .mappings()
            .first()
        )
        return _row_to_approval(row) if row is not None else None

    def find_matching_approved(
        self,
        *,
        requester_id: str,
        action: str,
        resource: str,
        args_hash: str,
        now_ns: int,
    ) -> ApprovalRequestRecord | None:
        t = approval_requests_table
        row = (
            self._conn.execute(
                sa.select(t)
                .where(
                    t.c.requester_id == requester_id,
                    t.c.action == action,
                    t.c.resource == resource,
                    t.c.args_hash == args_hash,
                    t.c.status == "approved",
                    t.c.consumed_at_ns.is_(None),
                    sa.or_(t.c.expires_at_ns.is_(None), t.c.expires_at_ns > now_ns),
                )
                .order_by(t.c.created_at_ns.asc())
                .limit(1)
            )
            .mappings()
            .first()
        )
        return _row_to_approval(row) if row is not None else None

    def list(
        self,
        *,
        status: ApprovalStatus | None = None,
        requester_id: str | None = None,
        work_id: str | None = None,
        limit: int = 50,
        now_ns: int | None = None,
    ) -> Sequence[ApprovalRequestRecord]:
        t = approval_requests_table
        stmt = sa.select(t).order_by(t.c.created_at_ns.desc())
        if status is not None:
            if now_ns is not None and status in {"pending", "approved"}:
                stmt = stmt.where(
                    t.c.status == status,
                    sa.or_(t.c.expires_at_ns.is_(None), t.c.expires_at_ns > now_ns),
                )
            elif now_ns is not None and status == "expired":
                stmt = stmt.where(
                    sa.or_(
                        t.c.status == "expired",
                        sa.and_(
                            t.c.status.in_(["pending", "approved"]),
                            t.c.expires_at_ns.is_not(None),
                            t.c.expires_at_ns <= now_ns,
                        ),
                    )
                )
            else:
                stmt = stmt.where(t.c.status == status)
        if requester_id is not None:
            stmt = stmt.where(t.c.requester_id == requester_id)
        if work_id is not None:
            stmt = stmt.where(t.c.work_id == work_id)
        stmt = stmt.limit(max(1, min(limit, MAX_STORAGE_ROWS)))
        return [_row_to_approval(r) for r in self._conn.execute(stmt).mappings()]

    def list_human_gate_candidates(
        self,
        work_id: str,
        *,
        now_ns: int,
        **opts: Unpack[HumanGateQueryOptions],
    ) -> Sequence[ApprovalRequestRecord]:
        """Return executed or unexpired approved rows for work_id with SQL-pushed SoD filters."""
        action = opts.get("action")
        exclude_deciders = opts.get("exclude_deciders", ())
        allowed_deciders = opts.get("allowed_deciders")
        limit = opts.get("limit", 200)
        if allowed_deciders is not None and not allowed_deciders:
            return []
        t = approval_requests_table
        stmt = (
            sa.select(t)
            .where(
                t.c.work_id == work_id,
                t.c.decided_by.is_not(None),
                t.c.decided_by != "",
                sa.or_(
                    t.c.status == "executed",
                    sa.and_(
                        t.c.status == "approved",
                        sa.or_(t.c.expires_at_ns.is_(None), t.c.expires_at_ns > now_ns),
                    ),
                ),
            )
            .order_by(t.c.created_at_ns.desc())
        )
        if action:
            stmt = stmt.where(t.c.action == action)
        if exclude_deciders:
            stmt = stmt.where(t.c.decided_by.not_in(list(exclude_deciders)))
        if allowed_deciders is not None:
            stmt = stmt.where(t.c.decided_by.in_(list(allowed_deciders)))
        stmt = stmt.limit(max(1, min(limit, MAX_STORAGE_ROWS)))
        return [_row_to_approval(r) for r in self._conn.execute(stmt).mappings()]

    def decide(
        self,
        approval_id: str,
        *,
        status: ApprovalStatus,
        decided_by: str,
        **opts: Unpack[ApprovalDecisionOptions],
    ) -> ApprovalRequestRecord:
        decision_note = opts.get("decision_note", "")
        consumed_at_ns = opts.get("consumed_at_ns")
        executed_at_ns = opts.get("executed_at_ns")
        t = approval_requests_table
        res = self._conn.execute(
            sa.update(t)
            .where(t.c.approval_id == approval_id, t.c.status == "pending")
            .values(
                status=status,
                decided_by=decided_by,
                decision_note=decision_note,
                consumed_at_ns=consumed_at_ns,
                executed_at_ns=executed_at_ns,
            )
        )
        if res.rowcount == 0:
            existing = self.get(approval_id)
            if existing is None:
                raise NotFoundError(f"Approval request '{approval_id}' not found.")
            raise PreconditionFailedError(
                f"Approval request '{approval_id}' is already in status '{existing.status}'."
            )
        refreshed = self.get(approval_id)
        if refreshed is None:
            raise NotFoundError(f"Approval request '{approval_id}' not found.")
        return refreshed

    def consume(
        self,
        approval_id: str,
        **opts: Unpack[ApprovalConsumeOptions],
    ) -> ApprovalRequestRecord | None:
        requester_id = opts["requester_id"]
        action = opts["action"]
        resource = opts["resource"]
        args_hash = opts["args_hash"]
        now_ns = opts["now_ns"]
        t = approval_requests_table
        res = self._conn.execute(
            sa.update(t)
            .where(
                t.c.approval_id == approval_id,
                t.c.requester_id == requester_id,
                t.c.action == action,
                t.c.resource == resource,
                t.c.args_hash == args_hash,
                t.c.status == "approved",
                t.c.consumed_at_ns.is_(None),
                sa.or_(t.c.expires_at_ns.is_(None), t.c.expires_at_ns > now_ns),
            )
            .values(consumed_at_ns=now_ns)
        )
        if res.rowcount != 1:
            return None
        return self.get(approval_id)

    def mark_execution_outcome(
        self,
        approval_id: str,
        *,
        status: Literal["executed", "failed"],
        executed_at_ns: int,
        decision_note: str | None = None,
    ) -> ApprovalRequestRecord:
        t = approval_requests_table
        values: dict[str, object] = {
            "status": status,
            "executed_at_ns": executed_at_ns,
        }
        if decision_note is not None:
            values["decision_note"] = decision_note
        res = self._conn.execute(
            sa.update(t).where(t.c.approval_id == approval_id).values(**values)
        )
        if res.rowcount == 0:
            raise NotFoundError(f"Approval request '{approval_id}' not found.")
        refreshed = self.get(approval_id)
        if refreshed is None:
            raise NotFoundError(f"Approval request '{approval_id}' not found.")
        return refreshed

    def expire_pending(self, *, now_ns: int, limit: int = 200) -> int:
        t = approval_requests_table
        stmt = (
            sa.select(t.c.approval_id)
            .where(
                t.c.status == "pending",
                t.c.expires_at_ns.is_not(None),
                t.c.expires_at_ns <= now_ns,
            )
            .limit(max(1, min(limit, MAX_STORAGE_ROWS)))
        )
        ids = [str(r) for r in self._conn.execute(stmt).scalars()]
        if not ids:
            return 0
        res = self._conn.execute(
            sa.update(t)
            .where(t.c.approval_id.in_(ids), t.c.status == "pending")
            .values(status="expired")
        )
        return int(res.rowcount or 0)
