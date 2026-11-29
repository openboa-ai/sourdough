"""Tier-1 idempotent command gate for single-tx and lock-free two-phase SQLite commands."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from time import time_ns
from typing import Any, Literal, TypeVar

import sourdough.storage.kernel as _storage_kernel
from ..contracts import WriterLeaseProtocol
from ..errors import CommandInProgressError
from .db import scoped_reader, write_uow
from .kernel import CommandConflict, CommandReceipt

T = TypeVar("T")


@dataclass(frozen=True)
class CommandAuditSpec:
    """Authoritative audit event payload paired with a command receipt commit."""

    domain: str
    entity_type: str
    entity_id: str
    event_type: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class CommandCommit:
    """Structured commit plan returned by a command handler.

    Separates `audit.payload` from `result` so privacy-scoped domains (such as
    `one_agent` learning records) can persist redacted audit events while
    preserving full authorized receipt results. `after_commit` runs inside the
    same `BEGIN IMMEDIATE` transaction immediately after `command_receipt` is
    admitted/finalized so foreign keys referencing `command_receipt` succeed
    atomically.
    """

    state: Literal["applied", "denied"] = "applied"
    denial_code: str | None = None
    result: dict[str, Any] | None = None
    result_factory: Callable[[int | None, int], dict[str, Any]] | None = None
    audit: CommandAuditSpec | None = None
    applied_seq: int | None = None
    after_commit: Callable[[sqlite3.Connection, CommandReceipt], Any] | None = None
    value: Any = None


def canonical_command_sha256(payload: Any) -> str:
    """Compute a deterministic SHA-256 digest over a JSON-serializable command payload."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _map_conflict(
    error: CommandConflict,
    on_conflict: Callable[[CommandConflict], Exception] | None,
) -> Exception:
    if on_conflict is not None:
        return on_conflict(error)
    return error


def check_command_replay(
    connection: sqlite3.Connection,
    *,
    company_id: str,
    command_id: str,
    actor_id: str,
    peer_pid: int | None,
    command_type: str,
    contract_version: str,
    payload_sha256: str,
    preconditions: dict[str, Any],
    on_conflict: Callable[[CommandConflict], Exception] | None = None,
    allow_accepted: bool = False,
) -> CommandReceipt | None:
    """Inspect `command_receipt` for an existing command_id and verify replay terms.

    Safe to call under either `scoped_reader` or `write_uow` because it only
    invokes `admit_command_receipt` when a row already exists (read-only replay
    verification path). Fails closed with `CommandInProgressError` when an
    existing row is still in `state == 'accepted'` unless `allow_accepted=True`.
    """
    existing = connection.execute(
        """SELECT state FROM command_receipt
           WHERE company_id = ? AND command_id = ?""",
        (company_id, command_id),
    ).fetchone()
    if existing is None:
        return None
    try:
        receipt, _ = _storage_kernel.admit_command_receipt(
            connection,
            company_id=company_id,
            command_id=command_id,
            actor_id=actor_id,
            peer_pid=peer_pid,
            command_type=command_type,
            contract_version=contract_version,
            payload_sha256=payload_sha256,
            preconditions=preconditions,
            state=str(existing[0]),
        )
    except CommandConflict as error:
        raise _map_conflict(error, on_conflict) from error
    if receipt.state == "accepted" and not allow_accepted:
        raise CommandInProgressError(
            f"Command '{command_id}' is accepted and awaiting finalization"
        )
    return receipt


def _append_commit_audit(
    connection: sqlite3.Connection,
    *,
    company_id: str,
    command_id: str,
    actor_id: str,
    commit: CommandCommit,
    timestamp: int,
) -> int | None:
    if commit.audit is None:
        return commit.applied_seq
    return _storage_kernel.append_audit_event(
        connection,
        company_id=company_id,
        domain=commit.audit.domain,
        entity_type=commit.audit.entity_type,
        entity_id=commit.audit.entity_id,
        event_type=commit.audit.event_type,
        actor_id=actor_id,
        command_id=command_id,
        payload=commit.audit.payload,
        recorded_at_ns=timestamp,
    )


def commit_command_receipt(
    connection: sqlite3.Connection,
    *,
    company_id: str,
    command_id: str,
    actor_id: str,
    peer_pid: int | None,
    command_type: str,
    contract_version: str,
    payload_sha256: str,
    preconditions: dict[str, Any],
    commit: CommandCommit,
    now_ns: int | None = None,
    on_conflict: Callable[[CommandConflict], Exception] | None = None,
    reject_replay: bool = False,
) -> tuple[CommandReceipt, bool]:
    """Append optional audit event, admit command_receipt, and run `after_commit` atomically."""
    timestamp = time_ns() if now_ns is None else now_ns
    applied_seq = _append_commit_audit(
        connection,
        company_id=company_id,
        command_id=command_id,
        actor_id=actor_id,
        commit=commit,
        timestamp=timestamp,
    )
    resolved_result = (
        commit.result_factory(applied_seq, timestamp)
        if commit.result_factory is not None
        else commit.result
    )
    try:
        receipt, replayed = _storage_kernel.admit_command_receipt(
            connection,
            company_id=company_id,
            command_id=command_id,
            actor_id=actor_id,
            peer_pid=peer_pid,
            command_type=command_type,
            contract_version=contract_version,
            payload_sha256=payload_sha256,
            preconditions=preconditions,
            state=commit.state,
            denial_code=commit.denial_code,
            result=resolved_result,
            applied_seq=applied_seq,
            now_ns=timestamp,
        )
    except CommandConflict as error:
        raise _map_conflict(error, on_conflict) from error
    if reject_replay and replayed:
        conflict = CommandConflict(
            f"Command ID '{command_id}' was already recorded in command_receipt"
        )
        raise _map_conflict(conflict, on_conflict)
    if commit.after_commit is not None and not replayed:
        commit.after_commit(connection, receipt)
    return receipt, replayed


def _finalize_accepted_commit(
    connection: sqlite3.Connection,
    *,
    company_id: str,
    command_id: str,
    actor_id: str,
    commit: CommandCommit,
    timestamp: int,
) -> CommandReceipt:
    applied_seq = _append_commit_audit(
        connection,
        company_id=company_id,
        command_id=command_id,
        actor_id=actor_id,
        commit=commit,
        timestamp=timestamp,
    )
    resolved_result = (
        commit.result_factory(applied_seq, timestamp)
        if commit.result_factory is not None
        else commit.result
    )
    receipt = _storage_kernel.finalize_command_receipt(
        connection,
        company_id,
        command_id,
        state=commit.state,
        denial_code=commit.denial_code,
        result=resolved_result,
        applied_seq=applied_seq,
        now_ns=timestamp,
    )
    if commit.after_commit is not None:
        commit.after_commit(connection, receipt)
    return receipt


def _resolve_commit_return(
    commit: CommandCommit,
    receipt: CommandReceipt,
    on_commit: Callable[[CommandReceipt], Any] | None,
) -> Any:
    if on_commit is not None:
        return on_commit(receipt)
    if commit.value is not None:
        return commit.value
    return receipt


def run_idempotent_command_in_tx(
    connection: sqlite3.Connection,
    *,
    company_id: str,
    command_id: str,
    actor_id: str,
    command_type: str,
    contract_version: str,
    payload_sha256: str,
    preconditions: dict[str, Any],
    execute: Callable[[sqlite3.Connection, str, int], CommandCommit],
    on_replay: Callable[[sqlite3.Connection, CommandReceipt], T],
    on_commit: Callable[[CommandReceipt], T] | None = None,
    peer_pid: int | None = None,
    now_ns: int | None = None,
    on_conflict: Callable[[CommandConflict], Exception] | None = None,
    before_replay: Callable[[sqlite3.Connection, str], None] | None = None,
    pre_check: Callable[[sqlite3.Connection, str, int], CommandCommit | None]
    | None = None,
    allow_accepted: bool = False,
    reconcile_accepted: Callable[
        [sqlite3.Connection, CommandReceipt, str, int], CommandCommit
    ]
    | None = None,
    reject_replay_on_commit: bool = False,
) -> T:
    """Execute an idempotent command inside an already-open `BEGIN IMMEDIATE` transaction."""
    timestamp = time_ns() if now_ns is None else now_ns
    if before_replay is not None:
        before_replay(connection, actor_id)
    prior = check_command_replay(
        connection,
        company_id=company_id,
        command_id=command_id,
        actor_id=actor_id,
        peer_pid=peer_pid,
        command_type=command_type,
        contract_version=contract_version,
        payload_sha256=payload_sha256,
        preconditions=preconditions,
        on_conflict=on_conflict,
        allow_accepted=allow_accepted or reconcile_accepted is not None,
    )
    if prior is not None:
        if prior.state == "accepted" and reconcile_accepted is not None:
            rec_commit = reconcile_accepted(connection, prior, actor_id, timestamp)
            finalized = _finalize_accepted_commit(
                connection,
                company_id=company_id,
                command_id=command_id,
                actor_id=actor_id,
                commit=rec_commit,
                timestamp=timestamp,
            )
            return _resolve_commit_return(rec_commit, finalized, on_commit)
        return on_replay(connection, prior)

    commit = (
        pre_check(connection, actor_id, timestamp) if pre_check is not None else None
    )
    if commit is None:
        commit = execute(connection, actor_id, timestamp)
    receipt, _ = commit_command_receipt(
        connection,
        company_id=company_id,
        command_id=command_id,
        actor_id=actor_id,
        peer_pid=peer_pid,
        command_type=command_type,
        contract_version=contract_version,
        payload_sha256=payload_sha256,
        preconditions=preconditions,
        commit=commit,
        now_ns=timestamp,
        on_conflict=on_conflict,
        reject_replay=reject_replay_on_commit,
    )
    return _resolve_commit_return(commit, receipt, on_commit)


def run_idempotent_command(
    writer: WriterLeaseProtocol,
    *,
    command_id: str,
    command_type: str,
    contract_version: str,
    payload_sha256: str,
    preconditions: dict[str, Any],
    authorize: Callable[[sqlite3.Connection], str],
    execute: Callable[..., CommandCommit],
    on_replay: Callable[[sqlite3.Connection, CommandReceipt], T],
    on_commit: Callable[[CommandReceipt], T] | None = None,
    peer_pid: int | None = None,
    now_ns: int | None = None,
    tx_lock: Any = None,
    on_conflict: Callable[[CommandConflict], Exception] | None = None,
    before_replay: Callable[[sqlite3.Connection, str], None] | None = None,
    pre_check: Callable[[sqlite3.Connection, str, int], CommandCommit | None]
    | None = None,
    prepare_outside_tx: Callable[[str], Any] | None = None,
    two_phase_accept: bool = False,
    allow_accepted: bool = False,
    reconcile_accepted: Callable[
        [sqlite3.Connection, CommandReceipt, str, int], CommandCommit
    ]
    | None = None,
    reject_replay_on_commit: bool = False,
) -> T:
    """Run an idempotent control-plane command with single-tx or two-phase lock-free guarantees.

    - When `prepare_outside_tx` is None: executes authorization, replay check,
      `pre_check`, `execute`, audit, and receipt admission in one `write_uow`.
    - When `prepare_outside_tx` is provided and `two_phase_accept=False`:
      Phase 1 reads under `scoped_reader` (auth + replay + `pre_check`, committing
      any deterministic precondition denial immediately without calling
      `prepare_outside_tx`), runs `prepare_outside_tx(actor_id)` outside any
      SQLite lock, then Phase 2 atomically re-verifies auth, replay, and
      `pre_check` inside `write_uow` before calling `execute(db, actor, ts, prepared)`
      and committing.
    - When `prepare_outside_tx` is provided and `two_phase_accept=True`:
      Phase 1 writes an `'accepted'` receipt inside `write_uow` (or replays /
      reconciles an existing receipt), runs `prepare_outside_tx(actor_id)` lock-free,
      and Phase 2 finalizes the `'accepted'` receipt via `finalize_command_receipt`
      inside `write_uow`.
    """
    timestamp = time_ns() if now_ns is None else now_ns
    company_id = writer.company_id

    if prepare_outside_tx is None and not two_phase_accept:
        with write_uow(writer, tx_lock=tx_lock) as db:
            actor_id = authorize(db)
            return run_idempotent_command_in_tx(
                db,
                company_id=company_id,
                command_id=command_id,
                actor_id=actor_id,
                command_type=command_type,
                contract_version=contract_version,
                payload_sha256=payload_sha256,
                preconditions=preconditions,
                execute=execute,
                on_replay=on_replay,
                on_commit=on_commit,
                peer_pid=peer_pid,
                now_ns=timestamp,
                on_conflict=on_conflict,
                before_replay=before_replay,
                pre_check=pre_check,
                allow_accepted=allow_accepted,
                reconcile_accepted=reconcile_accepted,
                reject_replay_on_commit=reject_replay_on_commit,
            )

    if two_phase_accept:
        if prepare_outside_tx is None:
            raise ValueError("two_phase_accept=True requires prepare_outside_tx")
        with write_uow(writer, tx_lock=tx_lock) as db:
            actor_id = authorize(db)
            if before_replay is not None:
                before_replay(db, actor_id)
            prior = check_command_replay(
                db,
                company_id=company_id,
                command_id=command_id,
                actor_id=actor_id,
                peer_pid=peer_pid,
                command_type=command_type,
                contract_version=contract_version,
                payload_sha256=payload_sha256,
                preconditions=preconditions,
                on_conflict=on_conflict,
                allow_accepted=allow_accepted or reconcile_accepted is not None,
            )
            if prior is not None:
                if prior.state == "accepted" and reconcile_accepted is not None:
                    rec_commit = reconcile_accepted(db, prior, actor_id, timestamp)
                    finalized = _finalize_accepted_commit(
                        db,
                        company_id=company_id,
                        command_id=command_id,
                        actor_id=actor_id,
                        commit=rec_commit,
                        timestamp=timestamp,
                    )
                    return _resolve_commit_return(rec_commit, finalized, on_commit)
                return on_replay(db, prior)
            denied_commit = (
                pre_check(db, actor_id, timestamp) if pre_check is not None else None
            )
            if denied_commit is not None:
                receipt, _ = commit_command_receipt(
                    db,
                    company_id=company_id,
                    command_id=command_id,
                    actor_id=actor_id,
                    peer_pid=peer_pid,
                    command_type=command_type,
                    contract_version=contract_version,
                    payload_sha256=payload_sha256,
                    preconditions=preconditions,
                    commit=denied_commit,
                    now_ns=timestamp,
                    on_conflict=on_conflict,
                )
                return _resolve_commit_return(denied_commit, receipt, on_commit)
            try:
                _storage_kernel.admit_command_receipt(
                    db,
                    company_id=company_id,
                    command_id=command_id,
                    actor_id=actor_id,
                    peer_pid=peer_pid,
                    command_type=command_type,
                    contract_version=contract_version,
                    payload_sha256=payload_sha256,
                    preconditions=preconditions,
                    state="accepted",
                    now_ns=timestamp,
                )
            except CommandConflict as error:
                raise _map_conflict(error, on_conflict) from error

        prepared = prepare_outside_tx(actor_id)
        finalize_ts = time_ns() if now_ns is None else now_ns
        with write_uow(writer, tx_lock=tx_lock) as db:
            verified_actor = authorize(db)
            commit = execute(db, verified_actor, finalize_ts, prepared)
            finalized = _finalize_accepted_commit(
                db,
                company_id=company_id,
                command_id=command_id,
                actor_id=verified_actor,
                commit=commit,
                timestamp=finalize_ts,
            )
            return _resolve_commit_return(commit, finalized, on_commit)

    # Lock-free two-phase read-prep mode:
    # Phase 1: short read-only pre-flight under scoped_reader (no write lock).
    assert prepare_outside_tx is not None
    writer.verify()
    pre_denial_triggered = False
    with scoped_reader(writer.store) as db:
        actor_id = authorize(db)
        if before_replay is not None:
            before_replay(db, actor_id)
        prior = check_command_replay(
            db,
            company_id=company_id,
            command_id=command_id,
            actor_id=actor_id,
            peer_pid=peer_pid,
            command_type=command_type,
            contract_version=contract_version,
            payload_sha256=payload_sha256,
            preconditions=preconditions,
            on_conflict=on_conflict,
            allow_accepted=allow_accepted,
        )
        if prior is not None:
            return on_replay(db, prior)
        if pre_check is not None and pre_check(db, actor_id, timestamp) is not None:
            pre_denial_triggered = True

    if pre_denial_triggered:
        with write_uow(writer, tx_lock=tx_lock) as db:
            verified_actor = authorize(db)
            if before_replay is not None:
                before_replay(db, verified_actor)
            prior = check_command_replay(
                db,
                company_id=company_id,
                command_id=command_id,
                actor_id=verified_actor,
                peer_pid=peer_pid,
                command_type=command_type,
                contract_version=contract_version,
                payload_sha256=payload_sha256,
                preconditions=preconditions,
                on_conflict=on_conflict,
                allow_accepted=allow_accepted,
            )
            if prior is not None:
                return on_replay(db, prior)
            assert pre_check is not None
            denied_commit = pre_check(db, verified_actor, timestamp)
            if denied_commit is not None:
                receipt, _ = commit_command_receipt(
                    db,
                    company_id=company_id,
                    command_id=command_id,
                    actor_id=verified_actor,
                    peer_pid=peer_pid,
                    command_type=command_type,
                    contract_version=contract_version,
                    payload_sha256=payload_sha256,
                    preconditions=preconditions,
                    commit=denied_commit,
                    now_ns=timestamp,
                    on_conflict=on_conflict,
                )
                return _resolve_commit_return(denied_commit, receipt, on_commit)

    prepared = prepare_outside_tx(actor_id)
    commit_ts = time_ns() if now_ns is None else now_ns
    with write_uow(writer, tx_lock=tx_lock) as db:
        verified_actor = authorize(db)
        return run_idempotent_command_in_tx(
            db,
            company_id=company_id,
            command_id=command_id,
            actor_id=verified_actor,
            command_type=command_type,
            contract_version=contract_version,
            payload_sha256=payload_sha256,
            preconditions=preconditions,
            execute=lambda conn, actor, ts: execute(conn, actor, ts, prepared),
            on_replay=on_replay,
            on_commit=on_commit,
            peer_pid=peer_pid,
            now_ns=commit_ts,
            on_conflict=on_conflict,
            before_replay=before_replay,
            pre_check=pre_check,
            allow_accepted=allow_accepted,
            reconcile_accepted=reconcile_accepted,
            reject_replay_on_commit=reject_replay_on_commit,
        )
