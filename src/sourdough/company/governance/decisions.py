"""Board decision questions, answers, and application result recording."""

from __future__ import annotations

import json
from sqlite3 import Connection
from time import time_ns
from typing import Any

from ...storage.company_identity import read_company_identity as _identity
from ...storage.db import write_uow
from ...storage.kernel import append_audit_event
from ...storage.lease import WriterLease
from .access import (
    DECISION_COMMAND,
    SUBMIT_DECISION_ANSWER,
    VALID_APPLICATION_STATUSES,
    VALID_DELIVERY_STATUSES,
    AuthorizeBoard,
    BoardCommandOutcome,
    BoardControlForbidden,
    BoardControlRefused,
    _AuditSpec,
    _canonical_sha256,
    _CommandExecution,
    _founder_agent_id,
    _require_nonneg_int,
    require_text,
)
from .commands import _run_idempotent_board_command


def record_decision_application_result(
    writer: WriterLease,
    *,
    question_id: str,
    application_status: str,
    delivery_status: str = "delivered",
    effect_summary: str = "",
    now_ns: int | None = None,
) -> None:
    """Record the durable application/delivery outcome for a resolved Board decision."""
    safe_qid = require_text(question_id, "question_id", max_len=128)
    safe_app = require_text(application_status, "application_status", max_len=64)
    safe_deliv = require_text(delivery_status, "delivery_status", max_len=64)
    if not isinstance(effect_summary, str):
        raise BoardControlRefused("effect_summary must be a string")
    if safe_app not in VALID_APPLICATION_STATUSES:
        raise BoardControlRefused(f"Unsupported application_status: {safe_app}")
    if safe_deliv not in VALID_DELIVERY_STATUSES:
        raise BoardControlRefused(f"Unsupported delivery_status: {safe_deliv}")
    timestamp = time_ns() if now_ns is None else now_ns
    with write_uow(writer) as db:
        if _identity(db) != writer.company_id:
            raise BoardControlForbidden("Company identity mismatch")
        row = db.execute(
            """SELECT state FROM decision_question
               WHERE company_id = ? AND question_id = ?""",
            (writer.company_id, safe_qid),
        ).fetchone()
        if row is None:
            raise BoardControlRefused("Decision question not found")
        db.execute(
            """UPDATE decision_question
               SET application_status = ?, delivery_status = ?
               WHERE company_id = ? AND question_id = ?""",
            (safe_app, safe_deliv, writer.company_id, safe_qid),
        )
        founder_id = _founder_agent_id(db, writer.company_id)
        append_audit_event(
            db,
            company_id=writer.company_id,
            domain="governance",
            entity_type="decision_question",
            entity_id=safe_qid,
            event_type="governance.decision_effect_applied",
            actor_id=founder_id,
            payload={
                "question_id": safe_qid,
                "application_status": safe_app,
                "delivery_status": safe_deliv,
                "effect_summary": effect_summary[:240],
            },
            recorded_at_ns=timestamp,
        )


def record_decision_question(
    writer: WriterLease,
    *,
    question_id: str,
    kind: str,
    title: str,
    summary: str,
    impact: dict[str, Any],
    options: tuple[str, ...] = ("approve", "decline"),
    created_by_agent_id: str,
    respond_by_ns: int | None = None,
    now_ns: int | None = None,
) -> str:
    """Create a pending Board decision question and return its canonical payload_hash."""
    safe_qid = require_text(question_id, "question_id", max_len=128)
    safe_kind = require_text(kind, "kind", max_len=64)
    safe_title = require_text(title, "title", max_len=240)
    safe_summary = require_text(summary, "summary", max_len=2000)
    safe_creator = require_text(created_by_agent_id, "created_by_agent_id", max_len=128)
    if not isinstance(impact, dict) or not options:
        raise BoardControlRefused(
            "Decision question requires impact object and options"
        )
    impact_json = json.dumps(impact, sort_keys=True, separators=(",", ":"))
    options_json = json.dumps(list(options), separators=(",", ":"))
    payload_hash = _canonical_sha256(
        {
            "question_id": safe_qid,
            "kind": safe_kind,
            "title": safe_title,
            "summary": safe_summary,
            "impact": impact,
            "options": list(options),
        }
    )
    timestamp = time_ns() if now_ns is None else now_ns
    with write_uow(writer) as db:
        if _identity(db) != writer.company_id:
            raise BoardControlForbidden("Company identity mismatch")
        db.execute(
            """INSERT INTO decision_question (
                   question_id, company_id, kind, title, summary, impact_json,
                   options_json, revision, payload_hash, state, respond_by_ns,
                   created_by_agent_id, created_at_ns, resolved_at_ns,
                   resolved_command_id, resolution_choice, resolution_reason,
                   application_status, delivery_status
               ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, 'open', ?, ?, ?, NULL, NULL, NULL, NULL, 'pending', 'pending')""",
            (
                safe_qid,
                writer.company_id,
                safe_kind,
                safe_title,
                safe_summary,
                impact_json,
                options_json,
                payload_hash,
                respond_by_ns,
                safe_creator,
                timestamp,
            ),
        )
        append_audit_event(
            db,
            company_id=writer.company_id,
            domain="governance",
            entity_type="decision_question",
            entity_id=safe_qid,
            event_type="governance.decision_opened",
            actor_id=safe_creator,
            payload={"kind": safe_kind, "revision": 1},
            recorded_at_ns=timestamp,
        )
    return payload_hash


def submit_decision_answer(
    writer: WriterLease,
    *,
    command_id: str,
    question_id: str,
    expected_revision: int,
    expected_payload_hash: str,
    choice: str,
    reason: str,
    authorize: AuthorizeBoard | None = None,
    principal_hint: str | None = None,
    peer_pid: int | None = None,
    now_ns: int | None = None,
) -> BoardCommandOutcome:
    """Resolve an open Board DecisionQuestion with optimistic revision & payload_hash check."""
    safe_cmd = require_text(command_id, "command_id", max_len=128)
    safe_qid = require_text(question_id, "question_id", max_len=128)
    safe_rev = _require_nonneg_int(expected_revision, "expected_revision")
    safe_hash = require_text(
        expected_payload_hash, "expected_payload_hash", max_len=128
    )
    safe_choice = require_text(choice, "choice", max_len=64)
    safe_reason = require_text(reason, "reason", max_len=2000)

    def _execute(db: Connection, _principal: str, timestamp: int) -> _CommandExecution:
        row = db.execute(
            """SELECT revision, payload_hash, state, options_json, respond_by_ns
               FROM decision_question
               WHERE company_id = ? AND question_id = ?""",
            (writer.company_id, safe_qid),
        ).fetchone()
        if row is None:
            raise BoardControlRefused("Decision question not found")
        current_rev, current_hash, state, options_json, respond_by_ns = (
            int(row[0]),
            str(row[1]),
            str(row[2]),
            str(row[3]),
            None if row[4] is None else int(row[4]),
        )
        allowed_options = json.loads(options_json)
        if safe_choice not in allowed_options:
            raise BoardControlRefused("Unsupported decision choice")

        expired = respond_by_ns is not None and timestamp > respond_by_ns
        if (
            state != "open"
            or current_rev != safe_rev
            or current_hash != safe_hash
            or expired
        ):
            denial = (
                "expired" if (state == "open" and expired) else "conflicting_revision"
            )
            if state == "open" and expired:
                db.execute(
                    """UPDATE decision_question
                       SET state = 'expired', application_status = 'not_applicable'
                       WHERE company_id = ? AND question_id = ? AND state = 'open'""",
                    (writer.company_id, safe_qid),
                )
            return _CommandExecution(
                state="denied",
                denial_code=denial,
                effective_revision=current_rev,
            )

        next_rev = current_rev + 1
        next_state = "declined" if safe_choice == "decline" else "applied"
        app_status = "declined" if safe_choice == "decline" else "applied"
        db.execute(
            """UPDATE decision_question
               SET state = ?, revision = ?, resolved_at_ns = ?,
                   resolved_command_id = ?, resolution_choice = ?,
                   resolution_reason = ?, application_status = ?,
                   delivery_status = 'delivered'
               WHERE company_id = ? AND question_id = ? AND state = 'open'
                 AND revision = ?""",
            (
                next_state,
                next_rev,
                timestamp,
                safe_cmd,
                safe_choice,
                safe_reason,
                app_status,
                writer.company_id,
                safe_qid,
                current_rev,
            ),
        )
        return _CommandExecution(
            state="applied",
            effective_revision=next_rev,
            extra_result={
                "question_id": safe_qid,
                "decision_state": next_state,
            },
            audit=_AuditSpec(
                domain="governance",
                entity_type="decision_question",
                entity_id=safe_qid,
                event_type="governance.decision_answered",
                payload={
                    "choice": safe_choice,
                    "state": next_state,
                    "effective_revision": next_rev,
                },
            ),
        )

    return _run_idempotent_board_command(
        writer,
        command_id=safe_cmd,
        command_type=SUBMIT_DECISION_ANSWER,
        contract_version=DECISION_COMMAND,
        preconditions={
            "question_id": safe_qid,
            "expected_revision": safe_rev,
            "expected_payload_hash": safe_hash,
        },
        payload={"choice": safe_choice, "reason": safe_reason},
        authorize=authorize,
        principal_hint=principal_hint,
        peer_pid=peer_pid,
        now_ns=now_ns,
        execute=_execute,
    )
