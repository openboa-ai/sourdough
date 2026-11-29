"""Idempotent Board command runner, owner bootstrap registration, and command receipt readers."""

from __future__ import annotations

import hmac
import json
import os
import re
import stat
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from typing import Any

from ...security.vault import CredentialRefused, parse_secret_handle
from ...storage.command_gate import (
    CommandAuditSpec,
    CommandCommit,
    run_idempotent_command,
)
from ...storage.company_identity import read_company_identity as _identity
from ...storage.db import scoped_reader
from ...storage.kernel import (
    CommandConflict,
    CommandReceipt,
    CommandUnauthorized,
    read_command_receipt,
)
from ...storage.lease import WriterLease
from ..staffing import update_agent_execution_profile_in_tx
from .access import (
    BOARD_CONTROL_ROLE,
    RBAC_COMMAND,
    REGISTER_OWNER,
    RUNTIME_BINDING_COMMAND,
    UPDATE_AGENT_RUNTIME_BINDING,
    AuthorizeBoard,
    BoardCommandOutcome,
    BoardControlConflict,
    BoardControlForbidden,
    BoardControlRefused,
    _AuditSpec,
    _canonical_sha256,
    _CommandExecution,
    _current_charter_revision,
    _fetch_command_receipt,
    _outcome_from_receipt,
    _require_board_control,
    _upsert_agent_runtime_binding_in_tx,
    require_text,
    resolve_board_access,
)

_SAFE_RUNTIME_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_LOCAL_CLI_PROVIDERS = frozenset({"codex_cli", "gemini_cli"})
_REMOTE_API_PROVIDERS = frozenset({"openai", "gemini", "anthropic"})
_DEFAULT_SANDBOX_BY_PROVIDER: dict[str, str] = {
    "codex_cli": "codex-confinement",
    "gemini_cli": "gemini-isolated-home",
    "openai": "https-broker",
    "gemini": "https-broker",
    "anthropic": "https-broker",
}


def _execution_to_commit(execution: _CommandExecution) -> CommandCommit:
    audit = (
        None
        if execution.audit is None
        else CommandAuditSpec(
            domain=execution.audit.domain,
            entity_type=execution.audit.entity_type,
            entity_id=execution.audit.entity_id,
            event_type=execution.audit.event_type,
            payload=execution.audit.payload,
        )
    )
    disposition = (
        "applied"
        if execution.state == "applied"
        else (execution.denial_code or "denied")
    )

    def _build_result(applied_seq: int | None, ts: int) -> dict[str, Any]:
        effective_revision = (
            (applied_seq or 0)
            if execution.effective_revision is None
            else execution.effective_revision
        )
        res: dict[str, Any] = {
            "disposition": disposition,
            "effective_revision": effective_revision,
            "recorded_at_ns": ts,
        }
        if execution.extra_result:
            res.update(execution.extra_result)
        return res

    return CommandCommit(
        state="applied" if execution.state == "applied" else "denied",
        denial_code=execution.denial_code,
        result_factory=_build_result,
        audit=audit,
        applied_seq=execution.applied_seq,
    )


def run_board_command(
    writer: WriterLease,
    *,
    command_id: str,
    command_type: str,
    contract_version: str,
    payload_sha256: str,
    preconditions: dict[str, Any],
    authorize: AuthorizeBoard | None,
    principal_hint: str | None,
    peer_pid: int | None,
    execute: Callable[..., CommandCommit],
    now_ns: int | None = None,
    expected_charter_revision: str | None = None,
    on_charter_conflict: Callable[[Connection, str, str, int], CommandCommit]
    | None = None,
    before_replay: Callable[[Connection, str], None] | None = None,
    pre_check: Callable[[Connection, str, int], CommandCommit | None] | None = None,
    prepare_outside_tx: Callable[[str], Any] | None = None,
    two_phase_accept: bool = False,
    allow_accepted: bool = False,
    reconcile_accepted: Callable[[Connection, CommandReceipt, str, int], CommandCommit]
    | None = None,
    on_receipt: Callable[[CommandReceipt], BoardCommandOutcome] | None = None,
) -> BoardCommandOutcome:
    """Tier-2 Board control-plane gate: RBAC, charter preconditions, idempotent receipts, and outcome marshaling."""
    receipt_mapper = _outcome_from_receipt if on_receipt is None else on_receipt

    def _authorize(db: Connection) -> str:
        return _require_board_control(
            db,
            writer.company_id,
            authorize_board=authorize,
            operation=command_type,
            principal_hint=principal_hint,
        )

    def _combined_pre_check(
        db: Connection, principal: str, ts: int
    ) -> CommandCommit | None:
        if pre_check is not None:
            decision = pre_check(db, principal, ts)
            if decision is not None:
                return decision
        if expected_charter_revision is not None:
            current_charter = _current_charter_revision(db, writer.company_id)
            if current_charter != expected_charter_revision:
                if on_charter_conflict is not None:
                    return on_charter_conflict(db, principal, current_charter, ts)
                return _execution_to_commit(
                    _CommandExecution(
                        state="denied",
                        denial_code="conflicting_revision",
                        effective_revision=0,
                    )
                )
        return None

    def _map_conflict(error: CommandConflict) -> Exception:
        return BoardControlConflict(
            "Command ID is already in use with conflicting terms"
        )

    return run_idempotent_command(
        writer,
        command_id=command_id,
        command_type=command_type,
        contract_version=contract_version,
        payload_sha256=payload_sha256,
        preconditions=preconditions,
        authorize=_authorize,
        execute=execute,
        on_replay=lambda _db, receipt: receipt_mapper(receipt),
        on_commit=receipt_mapper,
        peer_pid=peer_pid,
        now_ns=now_ns,
        on_conflict=_map_conflict,
        before_replay=before_replay,
        pre_check=(
            _combined_pre_check
            if (pre_check is not None or expected_charter_revision is not None)
            else None
        ),
        prepare_outside_tx=prepare_outside_tx,
        two_phase_accept=two_phase_accept,
        allow_accepted=allow_accepted,
        reconcile_accepted=reconcile_accepted,
    )


def _run_idempotent_board_command(
    writer: WriterLease,
    *,
    command_id: str,
    command_type: str,
    contract_version: str,
    preconditions: dict[str, Any],
    payload: dict[str, Any],
    authorize: AuthorizeBoard | None,
    principal_hint: str | None,
    peer_pid: int | None,
    now_ns: int | None,
    execute: Callable[[Connection, str, int], _CommandExecution],
    expected_charter_revision: str | None = None,
    before_replay: Callable[[Connection, str], None] | None = None,
    prepare_outside_tx: Callable[[], None] | None = None,
) -> BoardCommandOutcome:
    """Authorize, check idempotent replay/conflicts, execute, audit, and record a Board command."""
    payload_hash = _canonical_sha256(payload)
    if prepare_outside_tx is None:
        return run_board_command(
            writer,
            command_id=command_id,
            command_type=command_type,
            contract_version=contract_version,
            payload_sha256=payload_hash,
            preconditions=preconditions,
            authorize=authorize,
            principal_hint=principal_hint,
            peer_pid=peer_pid,
            now_ns=now_ns,
            expected_charter_revision=expected_charter_revision,
            before_replay=before_replay,
            execute=lambda db, principal, ts: _execution_to_commit(
                execute(db, principal, ts)
            ),
        )
    return run_board_command(
        writer,
        command_id=command_id,
        command_type=command_type,
        contract_version=contract_version,
        payload_sha256=payload_hash,
        preconditions=preconditions,
        authorize=authorize,
        principal_hint=principal_hint,
        peer_pid=peer_pid,
        now_ns=now_ns,
        expected_charter_revision=expected_charter_revision,
        before_replay=before_replay,
        prepare_outside_tx=lambda _actor: prepare_outside_tx(),
        execute=lambda db, principal, ts, _prepared: _execution_to_commit(
            execute(db, principal, ts)
        ),
    )


def register_owner_command(
    writer: WriterLease,
    *,
    command_id: str,
    principal_id: str,
    challenge: str,
    proof: str,
    expected_challenge: str,
    peer_pid: int | None = None,
    now_ns: int | None = None,
) -> BoardCommandOutcome:
    """Bind the initial board_control owner while the company is bootstrap_locked."""
    safe_cmd = require_text(command_id, "command_id", max_len=128)
    safe_principal = require_text(principal_id, "principal_id", max_len=128)
    safe_challenge = require_text(challenge, "challenge", max_len=128)
    safe_proof = require_text(proof, "proof", max_len=128)
    expected_proof = sha256(
        f"{expected_challenge}:{writer.company_id}".encode("utf-8")
    ).hexdigest()
    if not hmac.compare_digest(
        safe_challenge, expected_challenge
    ) or not hmac.compare_digest(safe_proof, expected_proof):
        raise BoardControlForbidden("Owner bootstrap proof verification failed")

    preconditions = {"bootstrap_state": "locked"}
    payload_hash = _canonical_sha256({"principal_id": safe_principal})

    def _authorize_bootstrap(db: Connection) -> str:
        if _identity(db) != writer.company_id:
            raise BoardControlForbidden("Company identity mismatch")
        return safe_principal

    def _execute_register(
        db: Connection, _actor_id: str, timestamp: int
    ) -> CommandCommit:
        bound_count = int(
            db.execute(
                "SELECT COUNT(*) FROM board_binding WHERE company_id = ?",
                (writer.company_id,),
            ).fetchone()[0]
        )
        if bound_count > 0:
            raise BoardControlForbidden("Company owner is already registered")

        db.execute(
            """INSERT INTO board_binding (
                   principal_id, company_id, role_name, scope_ref,
                   binding_revision, bound_at_ns, revoked_at_ns
               ) VALUES (?, ?, 'board_control', 'company:all', 1, ?, NULL)""",
            (safe_principal, writer.company_id, timestamp),
        )
        return _execution_to_commit(
            _CommandExecution(
                state="applied",
                effective_revision=1,
                extra_result={"role_name": BOARD_CONTROL_ROLE},
                audit=_AuditSpec(
                    domain="governance",
                    entity_type="board_binding",
                    entity_id=sha256(safe_principal.encode("utf-8")).hexdigest()[:16],
                    event_type="governance.owner_registered",
                    payload={"role_name": BOARD_CONTROL_ROLE, "binding_revision": 1},
                ),
            )
        )

    return run_idempotent_command(
        writer,
        command_id=safe_cmd,
        command_type=REGISTER_OWNER,
        contract_version=RBAC_COMMAND,
        payload_sha256=payload_hash,
        preconditions=preconditions,
        authorize=_authorize_bootstrap,
        execute=_execute_register,
        on_replay=lambda _db, receipt: _outcome_from_receipt(receipt),
        on_commit=_outcome_from_receipt,
        peer_pid=peer_pid,
        now_ns=now_ns,
        on_conflict=lambda _e: BoardControlConflict(
            "Command ID is already in use with conflicting terms"
        ),
    )


def read_scoped_command_receipt(
    store: Path,
    company_id: str,
    command_id: str,
    *,
    operation: str | None = None,
    authorize: AuthorizeBoard | None = None,
    principal_hint: str | None = None,
) -> dict[str, Any]:
    """Read a redacted command receipt strictly scoped to (principal, operation)."""
    safe_cmd = require_text(command_id, "command_id", max_len=128)
    with scoped_reader(store) as db:
        if _identity(db) != company_id:
            raise BoardControlForbidden("Company identity mismatch")
        access = resolve_board_access(
            db,
            company_id,
            authorize_board=authorize,
            operation=operation or "read_receipt",
            principal_hint=principal_hint,
        )
        if operation is not None and access.principal_id is not None:
            try:
                receipt = read_command_receipt(
                    db,
                    company_id,
                    safe_cmd,
                    principal=access.principal_id,
                    operation=operation,
                )
            except CommandUnauthorized as error:
                raise BoardControlForbidden(str(error)) from error
        else:
            receipt = _fetch_command_receipt(db, company_id, safe_cmd)
            if receipt is not None:
                # Fail closed: an existing receipt MUST NOT be disclosed to an
                # unauthorized/unbound principal or without an explicit operation match.
                if access.principal_id is None or operation is None:
                    raise BoardControlForbidden(
                        "Authenticated principal and matching operation are required to inspect a command receipt"
                    )
                if (receipt.actor_id, receipt.command_type) != (
                    access.principal_id,
                    operation,
                ):
                    raise BoardControlForbidden(
                        "Command receipt does not belong to this principal and operation"
                    )
    if receipt is None:
        return {
            "status": "not_found",
            "company_id": company_id,
            "command_id": safe_cmd,
            "operation": operation,
        }
    outcome = _outcome_from_receipt(receipt)
    return {
        "status": "found",
        "company_id": company_id,
        "command_id": outcome.command_id,
        "command_type": outcome.command_type,
        "state": outcome.state,
        "disposition": outcome.disposition,
        "denial_code": outcome.denial_code,
        "effective_revision": outcome.effective_revision,
        "recorded_at_ns": outcome.recorded_at_ns,
        "peer_pid": outcome.peer_pid,
    }


def read_local_command_receipt_status(
    store: Path,
    company_id: str,
    command_id: str,
    *,
    operation: str | None = None,
) -> dict[str, object]:
    """Read a board command receipt status read-only without disclosing actor or private reason."""
    safe_cmd = require_text(command_id, "command_id", max_len=128)
    safe_op = (
        require_text(operation, "operation", max_len=128)
        if operation is not None
        else None
    )
    try:
        initial = store.stat(follow_symlinks=False)
    except OSError as error:
        raise BoardControlRefused("Company store is unavailable") from error
    if not stat.S_ISREG(initial.st_mode) or initial.st_uid != os.geteuid():
        raise BoardControlRefused(
            "Only the local company store owner can inspect command receipts"
        )
    with scoped_reader(store) as connection:
        if _identity(connection) != company_id:
            raise BoardControlRefused("Company identity mismatch")
        receipt = _fetch_command_receipt(connection, company_id, safe_cmd)
        if receipt is None:
            response: dict[str, object] = {
                "status": "not_found",
                "company_id": company_id,
                "command_id": safe_cmd,
            }
        else:
            if safe_op is not None and receipt.command_type != safe_op:
                raise BoardControlRefused(
                    "Command receipt does not match the requested operation"
                )
            effective_revision: int | None = None
            if receipt.state in ("applied", "denied"):
                effective_revision = _outcome_from_receipt(receipt).effective_revision
            elif receipt.state != "accepted":
                raise BoardControlRefused("Unsupported board command receipt state")
            response = {
                "status": "found",
                "company_id": company_id,
                "command_id": safe_cmd,
                "command_type": receipt.command_type,
                "state": receipt.state,
                "denial_code": receipt.denial_code,
                "effective_revision": effective_revision,
                "applied_seq": receipt.applied_seq,
                "created_at_ns": int(receipt.created_at_ns),
                "finalized_at_ns": (
                    None
                    if receipt.finalized_at_ns is None
                    else int(receipt.finalized_at_ns)
                ),
            }
        try:
            current = store.stat(follow_symlinks=False)
        except OSError as error:
            raise BoardControlRefused(
                "Company store changed while inspecting command receipt"
            ) from error
        if (initial.st_dev, initial.st_ino, initial.st_uid) != (
            current.st_dev,
            current.st_ino,
            current.st_uid,
        ):
            raise BoardControlRefused(
                "Company store changed while inspecting command receipt"
            )
    return response


def _compute_runtime_profile_id(
    *,
    provider: str,
    model: str,
    revision: str,
    sandbox_backend: str,
    credential_handle_ref: str | None,
) -> str:
    payload = json.dumps(
        {
            "provider": provider,
            "model": model,
            "revision": revision,
            "sandbox_backend": sandbox_backend,
            "credential_handle_ref": credential_handle_ref,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = sha256(payload).hexdigest()[:12]
    return f"adapter-v1:{provider}:{model}:{digest}"


def execute_update_agent_runtime_binding(
    writer: WriterLease,
    *,
    command_id: str,
    charter_revision: str,
    agent_id: str,
    provider: str,
    model: str,
    revision: str = "2026-11",
    sandbox_backend: str | None = None,
    credential_handle_ref: str | None = None,
    authorize: AuthorizeBoard | None = None,
    principal_hint: str | None = None,
    peer_pid: int | None = None,
    now_ns: int | None = None,
) -> BoardCommandOutcome:
    """Atomically rebind an Agent's runtime provider/model/credential handle and execution_profile."""
    safe_cmd = require_text(command_id, "command_id", max_len=128)
    safe_charter = require_text(charter_revision, "charter_revision", max_len=128)
    safe_agent = require_text(agent_id, "agent_id", max_len=128)
    safe_provider = require_text(provider, "provider", max_len=64)
    if safe_provider not in _DEFAULT_SANDBOX_BY_PROVIDER:
        raise BoardControlRefused(f"Unsupported runtime provider '{safe_provider}'")
    safe_model = require_text(model, "model", max_len=128)
    safe_revision = require_text(revision, "revision", max_len=64)
    default_sandbox = _DEFAULT_SANDBOX_BY_PROVIDER[safe_provider]
    safe_sandbox = (
        require_text(sandbox_backend, "sandbox_backend", max_len=64)
        if sandbox_backend is not None and str(sandbox_backend).strip()
        else default_sandbox
    )
    for val, label in (
        (safe_model, "model"),
        (safe_revision, "revision"),
        (safe_sandbox, "sandbox_backend"),
    ):
        if _SAFE_RUNTIME_SEGMENT_RE.fullmatch(val) is None:
            raise BoardControlRefused(f"Invalid {label} in runtime binding")

    safe_handle: str | None = None
    if credential_handle_ref is not None and str(credential_handle_ref).strip():
        safe_handle = require_text(
            str(credential_handle_ref), "credential_handle_ref", max_len=160
        )
        try:
            parse_secret_handle(safe_handle)
        except CredentialRefused as error:
            raise BoardControlRefused(str(error)) from error
    if safe_provider in _LOCAL_CLI_PROVIDERS and safe_handle is not None:
        raise BoardControlRefused(
            f"Local CLI provider '{safe_provider}' must not bind a remote credential_handle_ref"
        )
    if safe_provider in _REMOTE_API_PROVIDERS and safe_handle is None:
        raise BoardControlRefused(
            f"Remote API provider '{safe_provider}' requires an opaque credential_handle_ref"
        )

    new_profile_id = _compute_runtime_profile_id(
        provider=safe_provider,
        model=safe_model,
        revision=safe_revision,
        sandbox_backend=safe_sandbox,
        credential_handle_ref=safe_handle,
    )

    def _execute(db: Connection, _principal: str, timestamp: int) -> _CommandExecution:
        exists = db.execute(
            "SELECT 1 FROM agent WHERE id = ? AND company_id = ?",
            (safe_agent, writer.company_id),
        ).fetchone()
        if exists is None:
            raise BoardControlRefused("Agent does not belong to this company")
        updated = update_agent_execution_profile_in_tx(
            db,
            company_id=writer.company_id,
            agent_id=safe_agent,
            execution_profile=new_profile_id,
        )
        if not updated:
            raise BoardControlRefused("Agent execution profile could not be updated")
        _upsert_agent_runtime_binding_in_tx(
            db,
            company_id=writer.company_id,
            agent_id=safe_agent,
            provider=safe_provider,
            model=safe_model,
            revision=safe_revision,
            sandbox_backend=safe_sandbox,
            credential_handle_ref=safe_handle,
            profile_id=new_profile_id,
            timestamp=timestamp,
        )
        result_payload = {
            "agent_id": safe_agent,
            "provider": safe_provider,
            "model": safe_model,
            "revision": safe_revision,
            "sandbox_backend": safe_sandbox,
            "credential_handle_ref": safe_handle,
            "profile_id": new_profile_id,
        }
        return _CommandExecution(
            state="applied",
            effective_revision=None,
            extra_result=result_payload,
            audit=_AuditSpec(
                domain="governance",
                entity_type="agent",
                entity_id=safe_agent,
                event_type="governance.agent_runtime_binding_updated",
                payload=result_payload,
            ),
        )

    return _run_idempotent_board_command(
        writer,
        command_id=safe_cmd,
        command_type=UPDATE_AGENT_RUNTIME_BINDING,
        contract_version=RUNTIME_BINDING_COMMAND,
        preconditions={
            "charter_revision": safe_charter,
            "agent_id": safe_agent,
        },
        payload={
            "provider": safe_provider,
            "model": safe_model,
            "revision": safe_revision,
            "sandbox_backend": safe_sandbox,
            "credential_handle_ref": safe_handle,
        },
        authorize=authorize,
        principal_hint=principal_hint,
        peer_pid=peer_pid,
        now_ns=now_ns,
        expected_charter_revision=safe_charter,
        execute=_execute,
    )
