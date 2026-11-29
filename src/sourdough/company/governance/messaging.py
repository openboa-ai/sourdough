"""Board-to-CEO direct messaging, replies, and delivery state transitions."""

from __future__ import annotations

from sqlite3 import Connection
from time import time_ns
from uuid import uuid4

from ...storage.company_identity import read_company_identity as _identity
from ...storage.db import write_uow
from ...storage.kernel import append_audit_event
from ...storage.lease import WriterLease
from .access import (
    CEO_CHAT_COMMAND,
    SEND_CEO_MESSAGE,
    AuthorizeBoard,
    BoardCommandOutcome,
    BoardControlForbidden,
    _AuditSpec,
    _CommandExecution,
    _founder_agent_id,
    require_text,
)
from .commands import _run_idempotent_board_command


def _mark_inbound_ceo_message_delivered_in_tx(
    db: Connection,
    *,
    company_id: str,
    message_id: str,
    timestamp: int,
    founder_id: str | None = None,
) -> bool:
    cursor = db.execute(
        """UPDATE ceo_message
           SET delivery_state = 'delivered'
           WHERE company_id = ? AND message_id = ?
             AND sender_kind = 'board' AND delivery_state != 'delivered'""",
        (company_id, message_id),
    )
    updated = cursor.rowcount > 0
    if updated:
        actor = _founder_agent_id(db, company_id) if founder_id is None else founder_id
        append_audit_event(
            db,
            company_id=company_id,
            domain="messages",
            entity_type="ceo_message",
            entity_id=message_id,
            event_type="ceo.message_delivered",
            actor_id=actor,
            payload={"message_id": message_id},
            recorded_at_ns=timestamp,
        )
    return updated


def post_ceo_message(
    writer: WriterLease,
    *,
    command_id: str,
    target_agent_id: str,
    charter_revision: str,
    body: str,
    expected_ceo_agent_id: str | None = None,
    authorize: AuthorizeBoard | None = None,
    principal_hint: str | None = None,
    peer_pid: int | None = None,
    context_kind: str | None = None,
    context_id: str | None = None,
    context_label: str | None = None,
    now_ns: int | None = None,
) -> BoardCommandOutcome:
    """Record an advisory Board -> CEO 1:1 message. Strictly refuses non-CEO targets."""
    safe_cmd = require_text(command_id, "command_id", max_len=128)
    safe_target = require_text(target_agent_id, "target_agent_id", max_len=128)
    safe_expected_ceo = (
        require_text(expected_ceo_agent_id, "ceo_agent_id", max_len=128)
        if expected_ceo_agent_id is not None
        else safe_target
    )
    if safe_expected_ceo != safe_target:
        raise BoardControlForbidden(
            "Precondition ceo_agent_id must match payload target_agent_id"
        )
    safe_charter = require_text(charter_revision, "charter_revision", max_len=128)
    safe_body = require_text(body, "body", max_len=4000)
    safe_ctx_kind = (
        require_text(context_kind, "context_kind", max_len=64)
        if context_kind is not None
        else None
    )
    safe_ctx_id = (
        require_text(context_id, "context_id", max_len=128)
        if context_id is not None
        else None
    )
    safe_ctx_label = (
        require_text(context_label, "context_label", max_len=240)
        if context_label is not None
        else None
    )

    def _require_ceo_target(db: Connection, _principal: str) -> None:
        if safe_target != _founder_agent_id(db, writer.company_id):
            raise BoardControlForbidden(
                "Advisory messages may only target the designated CEO agent"
            )

    def _execute(db: Connection, principal: str, timestamp: int) -> _CommandExecution:
        message_id = f"msg-{uuid4().hex[:16]}"
        db.execute(
            """INSERT INTO ceo_message (
                   message_id, company_id, sender_kind, sender_id, target_agent_id,
                   body, context_kind, context_id, context_label, command_id,
                   delivery_state, recorded_at_ns
               ) VALUES (?, ?, 'board', ?, ?, ?, ?, ?, ?, ?, 'recorded', ?)""",
            (
                message_id,
                writer.company_id,
                principal,
                safe_target,
                safe_body,
                safe_ctx_kind,
                safe_ctx_id,
                safe_ctx_label,
                safe_cmd,
                timestamp,
            ),
        )
        msg_count = int(
            db.execute(
                "SELECT COUNT(*) FROM ceo_message WHERE company_id = ?",
                (writer.company_id,),
            ).fetchone()[0]
        )
        return _CommandExecution(
            state="applied",
            effective_revision=msg_count,
            extra_result={"message_id": message_id},
            audit=_AuditSpec(
                domain="messages",
                entity_type="ceo_message",
                entity_id=message_id,
                event_type="board.ceo_message_sent",
                payload={
                    "message_id": message_id,
                    "target_agent_id": safe_target,
                    "has_context": safe_ctx_id is not None,
                },
            ),
        )

    return _run_idempotent_board_command(
        writer,
        command_id=safe_cmd,
        command_type=SEND_CEO_MESSAGE,
        contract_version=CEO_CHAT_COMMAND,
        preconditions={
            "ceo_agent_id": safe_target,
            "charter_revision": safe_charter,
        },
        payload={
            "target_agent_id": safe_target,
            "body": safe_body,
            "context_kind": safe_ctx_kind,
            "context_id": safe_ctx_id,
            "context_label": safe_ctx_label,
        },
        authorize=authorize,
        principal_hint=principal_hint,
        peer_pid=peer_pid,
        now_ns=now_ns,
        expected_charter_revision=safe_charter,
        before_replay=_require_ceo_target,
        execute=_execute,
    )


def record_ceo_reply(
    writer: WriterLease,
    *,
    body: str,
    context_kind: str | None = None,
    context_id: str | None = None,
    context_label: str | None = None,
    command_id: str | None = None,
    inbound_message_id: str | None = None,
    now_ns: int | None = None,
) -> str:
    """Record a CEO reply in the Board <-> CEO direct thread (idempotently when command_id is set)."""
    safe_body = require_text(body, "body", max_len=4000)
    safe_command_id = (
        None
        if command_id is None
        else require_text(command_id, "command_id", max_len=128)
    )
    safe_inbound_id = (
        None
        if inbound_message_id is None
        else require_text(inbound_message_id, "inbound_message_id", max_len=128)
    )
    timestamp = time_ns() if now_ns is None else now_ns
    message_id = f"msg-{uuid4().hex[:16]}"
    with write_uow(writer) as db:
        if _identity(db) != writer.company_id:
            raise BoardControlForbidden("Company identity mismatch")
        founder_id = _founder_agent_id(db, writer.company_id)
        if safe_command_id is not None:
            existing = db.execute(
                """SELECT message_id FROM ceo_message
                   WHERE company_id = ? AND command_id = ? AND sender_kind = 'ceo'
                   LIMIT 1""",
                (writer.company_id, safe_command_id),
            ).fetchone()
            if existing is not None:
                if safe_inbound_id is not None:
                    _mark_inbound_ceo_message_delivered_in_tx(
                        db,
                        company_id=writer.company_id,
                        message_id=safe_inbound_id,
                        timestamp=timestamp,
                        founder_id=founder_id,
                    )
                return str(existing[0])
        db.execute(
            """INSERT INTO ceo_message (
                   message_id, company_id, sender_kind, sender_id, target_agent_id,
                   body, context_kind, context_id, context_label, command_id,
                   delivery_state, recorded_at_ns
               ) VALUES (?, ?, 'ceo', ?, ?, ?, ?, ?, ?, ?, 'delivered', ?)""",
            (
                message_id,
                writer.company_id,
                founder_id,
                founder_id,
                safe_body,
                context_kind,
                context_id,
                context_label,
                safe_command_id,
                timestamp,
            ),
        )
        append_audit_event(
            db,
            company_id=writer.company_id,
            domain="messages",
            entity_type="ceo_message",
            entity_id=message_id,
            event_type="ceo.message_replied",
            actor_id=founder_id,
            payload={"message_id": message_id},
            recorded_at_ns=timestamp,
        )
        if safe_inbound_id is not None:
            _mark_inbound_ceo_message_delivered_in_tx(
                db,
                company_id=writer.company_id,
                message_id=safe_inbound_id,
                timestamp=timestamp,
                founder_id=founder_id,
            )
    return message_id


def mark_ceo_message_delivered(
    writer: WriterLease,
    *,
    message_id: str,
    now_ns: int | None = None,
) -> bool:
    """Mark an inbound Board -> CEO message as delivered once the CEO shift has handled it."""
    safe_mid = require_text(message_id, "message_id", max_len=128)
    timestamp = time_ns() if now_ns is None else now_ns
    with write_uow(writer) as db:
        if _identity(db) != writer.company_id:
            raise BoardControlForbidden("Company identity mismatch")
        return _mark_inbound_ceo_message_delivered_in_tx(
            db,
            company_id=writer.company_id,
            message_id=safe_mid,
            timestamp=timestamp,
        )
