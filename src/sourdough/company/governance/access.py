"""Board governance constants, exceptions, RBAC access resolution, principal binding, and agent profiles."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from sqlite3 import Connection
from time import time_ns
from typing import Any

from ...errors import AuthorizationRefused, ConflictRefused, DomainRefused
from ...storage.company_identity import read_company_identity as _identity
from ...storage.db import write_uow
from ...storage.kernel import CommandReceipt, append_audit_event
from ...storage.lease import WriterLease


AuthorizeBoard = Callable[[Connection, str, str], str | None]

CEO_CHAT_COMMAND = "ceo-chat-command-v1"

SEND_CEO_MESSAGE = "send_ceo_message"

DECISION_COMMAND = "decision-command-v1"

SUBMIT_DECISION_ANSWER = "submit_decision_answer"

RESTRICTION_COMMAND = "restriction-command-v1"

PAUSE_COMPANY = "pause_company"

RESUME_COMPANY = "resume_company"

WORK_COMMAND = "work-command-v1"

INTERRUPT_RUN = "interrupt_run"

CANCEL_WORK = "cancel_work"

CHECKPOINT_COMMAND = "checkpoint-command-v1"

CUT_CHECKPOINT = "cut_checkpoint"

RBAC_COMMAND = "rbac-command-v1"

REGISTER_OWNER = "register_owner"

RUNTIME_BINDING_COMMAND = "runtime-binding-command-v1"

UPDATE_AGENT_RUNTIME_BINDING = "update_agent_runtime_binding"

BIND_BOARD_PRINCIPAL = "bind_board_principal"

BOARD_VIEWER_ROLE = "board_viewer"

BOARD_CONTROL_ROLE = "board_control"

_VALID_ROLES = frozenset({BOARD_VIEWER_ROLE, BOARD_CONTROL_ROLE})

VALID_APPLICATION_STATUSES = frozenset(
    {"pending", "applied", "declined", "not_applicable", "failed"}
)

VALID_DELIVERY_STATUSES = frozenset({"pending", "delivered", "acknowledged"})

ALLOWED_AVATAR_VARIANTS = frozenset(
    {
        "wide-oval-top",
        "wide-oval-bottom",
        "wide-oval-right",
        "wide-oval-left",
        "low-dome-bottom",
        "low-dome-left",
        "low-dome-right",
        "round-triangle-bottom",
        "round-triangle-right",
        "round-triangle-left",
        "tall-capsule-top",
        "tall-capsule-bottom",
        "tall-capsule-right",
        "tall-capsule-left",
        "round-diamond-left",
        "round-diamond-right",
        "wide-base-top",
        "wide-base-bottom",
        "wide-base-right",
        "wide-crown-top",
        "wide-crown-left",
        "wide-crown-right",
        "tilted-oval-top",
        "tilted-oval-bottom",
        "tilted-oval-left",
        "drop-bottom",
        "drop-right",
        "drop-left",
        "round-star-right",
        "round-star-left",
        "bean-top",
        "bean-bottom",
        "bean-left",
        "round-pentagon-bottom",
        "round-pentagon-right",
        "round-pentagon-left",
        "round-heart-right",
        "round-heart-left",
    }
)

_ALLOWED_AVATAR_VARIANTS = ALLOWED_AVATAR_VARIANTS


class BoardControlRefused(DomainRefused):
    """A Board Client governance or control request was invalid or refused."""


class BoardControlForbidden(BoardControlRefused, AuthorizationRefused):
    """The caller lacks required board_control authority or targeted a disallowed entity."""


class BoardControlConflict(BoardControlRefused, ConflictRefused):
    """A command_id was reused with conflicting payload or preconditions."""


@dataclass(frozen=True)
class BoardAccess:
    bootstrap_locked: bool
    principal_id: str | None
    role: str | None
    binding_revision: int


@dataclass(frozen=True)
class BoardCommandOutcome:
    command_id: str
    command_type: str
    state: str
    disposition: str
    denial_code: str | None
    effective_revision: int
    recorded_at_ns: int
    peer_pid: int | None
    result: dict[str, Any]


@dataclass(frozen=True)
class _AuditSpec:
    domain: str
    entity_type: str
    entity_id: str
    event_type: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class _CommandExecution:
    state: str
    effective_revision: int | None = None
    denial_code: str | None = None
    applied_seq: int | None = None
    extra_result: dict[str, Any] | None = None
    audit: _AuditSpec | None = None


def _canonical_sha256(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sha256(encoded).hexdigest()


def require_text(value: Any, field: str, *, max_len: int = 256) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise BoardControlRefused(f"Invalid or missing {field}")
    return value.strip()


def _require_nonneg_int(value: Any, field: str) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise BoardControlRefused(f"Invalid {field}")
    return value


def _current_charter_revision(connection: Connection, company_id: str) -> str:
    row = connection.execute(
        "SELECT charter_revision FROM company WHERE id = ?",
        (company_id,),
    ).fetchone()
    if row is None:
        raise BoardControlRefused("Company identity not found")
    return str(row[0])


def _founder_agent_id(connection: Connection, company_id: str) -> str:
    row = connection.execute(
        "SELECT founder_id FROM founding_receipt WHERE company_id = ?",
        (company_id,),
    ).fetchone()
    if row is None:
        raise BoardControlRefused("Company founder record is missing")
    return str(row[0])


def resolve_board_access(
    connection: Connection,
    company_id: str,
    *,
    authorize_board: AuthorizeBoard | None = None,
    operation: str = "inspect",
    principal_hint: str | None = None,
) -> BoardAccess:
    """Resolve current board principal and role fail-closed inside a SQLite snapshot."""
    if _identity(connection) != company_id:
        raise BoardControlForbidden("Company identity mismatch")

    if authorize_board is not None:
        principal = authorize_board(connection, company_id, operation)
        if isinstance(principal, str) and principal.strip():
            return BoardAccess(
                bootstrap_locked=False,
                principal_id=principal.strip(),
                role=BOARD_CONTROL_ROLE,
                binding_revision=1,
            )
        return BoardAccess(
            bootstrap_locked=False,
            principal_id=None,
            role=None,
            binding_revision=0,
        )

    total_ever_bound = int(
        connection.execute(
            "SELECT COUNT(*) FROM board_binding WHERE company_id = ?",
            (company_id,),
        ).fetchone()[0]
    )
    if total_ever_bound == 0:
        return BoardAccess(
            bootstrap_locked=True,
            principal_id=None,
            role=None,
            binding_revision=0,
        )

    rows = connection.execute(
        """SELECT principal_id, role_name, binding_revision
           FROM board_binding
           WHERE company_id = ? AND revoked_at_ns IS NULL
           ORDER BY CASE role_name WHEN 'board_viewer' THEN 0 ELSE 1 END,
                    bound_at_ns ASC, principal_id ASC""",
        (company_id,),
    ).fetchall()
    if not rows:
        return BoardAccess(
            bootstrap_locked=False,
            principal_id=None,
            role=None,
            binding_revision=0,
        )
    if principal_hint is not None:
        for row in rows:
            if str(row[0]) == principal_hint:
                return BoardAccess(
                    bootstrap_locked=False,
                    principal_id=str(row[0]),
                    role=str(row[1]),
                    binding_revision=int(row[2]),
                )
        return BoardAccess(
            bootstrap_locked=False,
            principal_id=None,
            role=None,
            binding_revision=0,
        )
    # Least-privilege default when principal_hint is omitted: if a single principal
    # is bound, resolve it; if multiple roles exist, prefer board_viewer over board_control.
    top = rows[0]
    return BoardAccess(
        bootstrap_locked=False,
        principal_id=str(top[0]),
        role=str(top[1]),
        binding_revision=int(top[2]),
    )


def _require_board_control(
    connection: Connection,
    company_id: str,
    *,
    authorize_board: AuthorizeBoard | None,
    operation: str,
    principal_hint: str | None = None,
) -> str:
    access = resolve_board_access(
        connection,
        company_id,
        authorize_board=authorize_board,
        operation=operation,
        principal_hint=principal_hint,
    )
    if access.bootstrap_locked:
        raise BoardControlForbidden(
            "Company is bootstrap-locked until an initial owner is bound"
        )
    if access.role != BOARD_CONTROL_ROLE or not access.principal_id:
        raise BoardControlForbidden(
            "Current board_control authority is required for this command"
        )
    return access.principal_id


def make_board_authorizer(
    *,
    authorize_board: AuthorizeBoard | None = None,
    principal_hint: str | None = None,
) -> AuthorizeBoard:
    """Create an AuthorizeBoard callback backed by board_binding."""

    def _authorize(
        connection: Connection, company_id: str, operation: str
    ) -> str | None:
        try:
            return _require_board_control(
                connection,
                company_id,
                authorize_board=authorize_board,
                operation=operation,
                principal_hint=principal_hint,
            )
        except BoardControlForbidden:
            return None

    return _authorize


def bind_board_principal(
    writer: WriterLease,
    *,
    principal_id: str,
    role_name: str,
    scope_ref: str = "company:all",
    actor_id: str = "system",
    now_ns: int | None = None,
) -> BoardAccess:
    """Bind or update a Board principal role directly under WriterLease."""
    safe_principal = require_text(principal_id, "principal_id", max_len=128)
    safe_scope = require_text(scope_ref, "scope_ref", max_len=128)
    safe_actor = require_text(actor_id, "actor_id", max_len=128)
    if role_name not in _VALID_ROLES:
        raise BoardControlRefused("Unsupported board role")
    timestamp = time_ns() if now_ns is None else now_ns
    with write_uow(writer) as db:
        if _identity(db) != writer.company_id:
            raise BoardControlForbidden("Company identity mismatch")
        existing = db.execute(
            """SELECT binding_revision FROM board_binding
               WHERE company_id = ? AND principal_id = ?""",
            (writer.company_id, safe_principal),
        ).fetchone()
        if existing is None:
            revision = 1
            db.execute(
                """INSERT INTO board_binding (
                       principal_id, company_id, role_name, scope_ref,
                       binding_revision, bound_at_ns, revoked_at_ns
                   ) VALUES (?, ?, ?, ?, 1, ?, NULL)""",
                (safe_principal, writer.company_id, role_name, safe_scope, timestamp),
            )
        else:
            revision = int(existing[0]) + 1
            db.execute(
                """UPDATE board_binding
                   SET role_name = ?, scope_ref = ?, binding_revision = ?,
                       bound_at_ns = ?, revoked_at_ns = NULL
                   WHERE company_id = ? AND principal_id = ?""",
                (
                    role_name,
                    safe_scope,
                    revision,
                    timestamp,
                    writer.company_id,
                    safe_principal,
                ),
            )
        append_audit_event(
            db,
            company_id=writer.company_id,
            domain="governance",
            entity_type="board_binding",
            entity_id=sha256(safe_principal.encode("utf-8")).hexdigest()[:16],
            event_type="governance.board_principal_bound",
            actor_id=safe_actor,
            payload={"role_name": role_name, "binding_revision": revision},
            recorded_at_ns=timestamp,
        )
    return BoardAccess(
        bootstrap_locked=False,
        principal_id=safe_principal,
        role=role_name,
        binding_revision=revision,
    )


def upsert_agent_profile(
    writer: WriterLease,
    *,
    agent_id: str,
    display_name: str,
    role_label: str,
    avatar_variant: str = "wide-oval-top",
    monthly_budget_minor: int = 0,
    now_ns: int | None = None,
) -> None:
    """Persist display metadata and monthly operating budget for an existing agent."""
    safe_agent = require_text(agent_id, "agent_id", max_len=128)
    safe_name = require_text(display_name, "display_name", max_len=120)
    safe_role = require_text(role_label, "role_label", max_len=80)
    if avatar_variant not in _ALLOWED_AVATAR_VARIANTS:
        raise BoardControlRefused("Unsupported agent avatar variant")
    safe_budget = _require_nonneg_int(monthly_budget_minor, "monthly_budget_minor")
    timestamp = time_ns() if now_ns is None else now_ns
    with write_uow(writer) as db:
        if _identity(db) != writer.company_id:
            raise BoardControlForbidden("Company identity mismatch")
        exists = db.execute(
            "SELECT 1 FROM agent WHERE id = ? AND company_id = ?",
            (safe_agent, writer.company_id),
        ).fetchone()
        if exists is None:
            raise BoardControlRefused("Agent does not belong to this company")
        db.execute(
            """INSERT INTO agent_profile (
                   agent_id, company_id, display_name, role_label,
                   avatar_variant, monthly_budget_minor, updated_at_ns
               ) VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(agent_id) DO UPDATE SET
                   display_name = excluded.display_name,
                   role_label = excluded.role_label,
                   avatar_variant = excluded.avatar_variant,
                   monthly_budget_minor = excluded.monthly_budget_minor,
                   updated_at_ns = excluded.updated_at_ns""",
            (
                safe_agent,
                writer.company_id,
                safe_name,
                safe_role,
                avatar_variant,
                safe_budget,
                timestamp,
            ),
        )


def _fetch_command_receipt(
    db: Connection, company_id: str, command_id: str
) -> CommandReceipt | None:
    row = db.execute(
        """SELECT company_id, command_id, actor_id, peer_pid, command_type,
                  contract_version, payload_sha256, preconditions_json, state,
                  denial_code, result_json, applied_seq, created_at_ns, finalized_at_ns
           FROM command_receipt
           WHERE company_id = ? AND command_id = ?""",
        (company_id, command_id),
    ).fetchone()
    return None if row is None else CommandReceipt(*row)


def _outcome_from_receipt(receipt: CommandReceipt) -> BoardCommandOutcome:
    parsed: dict[str, Any] = {}
    if receipt.result_json:
        try:
            loaded = json.loads(receipt.result_json)
            if isinstance(loaded, dict):
                parsed = loaded
        except json.JSONDecodeError:
            parsed = {}
    default_disposition = (
        "applied"
        if receipt.state == "applied"
        else "accepted"
        if receipt.state == "accepted"
        else (receipt.denial_code or "denied")
    )
    disposition = str(parsed.get("disposition", default_disposition))
    raw_rev = parsed.get("effective_revision")
    effective_rev = (
        raw_rev if type(raw_rev) is int and raw_rev >= 0 else (receipt.applied_seq or 0)
    )
    raw_ts = parsed.get("recorded_at_ns")
    recorded_ts = (
        raw_ts
        if type(raw_ts) is int and raw_ts > 0
        else (receipt.finalized_at_ns or receipt.created_at_ns)
    )
    return BoardCommandOutcome(
        command_id=receipt.command_id,
        command_type=receipt.command_type,
        state=receipt.state,
        disposition=disposition,
        denial_code=receipt.denial_code,
        effective_revision=effective_rev,
        recorded_at_ns=recorded_ts,
        peer_pid=receipt.peer_pid,
        result={
            k: v
            for k, v in parsed.items()
            if k not in ("principal", "reason", "actor_id")
        },
    )


def _upsert_agent_runtime_binding_in_tx(
    db: Connection,
    *,
    company_id: str,
    agent_id: str,
    provider: str,
    model: str,
    revision: str,
    sandbox_backend: str,
    credential_handle_ref: str | None,
    profile_id: str,
    timestamp: int,
) -> None:
    """Persist an Agent's runtime binding inside an active governance write_uow."""
    prior = db.execute(
        """SELECT created_at_ns FROM agent_runtime_binding
           WHERE company_id = ? AND agent_id = ?""",
        (company_id, agent_id),
    ).fetchone()
    created_at = int(prior[0]) if prior is not None else timestamp
    db.execute(
        """INSERT INTO agent_runtime_binding (
               agent_id, company_id, provider, model, revision,
               sandbox_backend, credential_handle_ref, profile_id,
               created_at_ns, updated_at_ns
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(agent_id) DO UPDATE SET
               provider = excluded.provider,
               model = excluded.model,
               revision = excluded.revision,
               sandbox_backend = excluded.sandbox_backend,
               credential_handle_ref = excluded.credential_handle_ref,
               profile_id = excluded.profile_id,
               updated_at_ns = excluded.updated_at_ns""",
        (
            agent_id,
            company_id,
            provider,
            model,
            revision,
            sandbox_backend,
            credential_handle_ref,
            profile_id,
            created_at,
            timestamp,
        ),
    )
