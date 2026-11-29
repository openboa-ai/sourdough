"""Company pause/resume restrictions, work cancellation/interruption, and checkpoint commands."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Sequence
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from time import time_ns
from typing import Any

from ...desk.paths import desks_root
from ...storage.checkpoint import CheckpointRefused, checkpoint_store
from ...storage.company_identity import read_company_identity as _identity
from ...storage.contracts import (
    RestrictionClearContext,
    RestrictionClearHook,
    RestrictionGuard,
)
from ...storage.db import write_uow
from ...storage.kernel import append_audit_event
from ...storage.lease import WriterLease
from ...work import (
    WorkKernelRefused,
    cancel_work_item,
    interrupt_all_active_work_runs,
    interrupt_work_run,
)
from .access import (
    CANCEL_WORK,
    CHECKPOINT_COMMAND,
    CUT_CHECKPOINT,
    EMERGENCY_SHUTDOWN,
    INTERRUPT_RUN,
    PAUSE_COMPANY,
    RESTRICTION_COMMAND,
    RESUME_COMPANY,
    SYSTEM_CONTROL_COMMAND,
    WORK_COMMAND,
    AuthorizeBoard,
    BoardCommandOutcome,
    BoardControlForbidden,
    BoardControlRefused,
    _AuditSpec,
    _CommandExecution,
    _current_charter_revision,
    _require_nonneg_int,
    require_text,
)
from .commands import _run_idempotent_board_command


def _upsert_active_restriction_in_tx(
    db: Connection,
    *,
    exists: bool,
    company_id: str,
    restriction_id: str,
    cause_category: str,
    scope_ref: str,
    next_revision: int,
    operator_releasable: bool,
    reason: str,
    timestamp: int,
    last_command_id: str | None,
) -> None:
    if not exists:
        db.execute(
            """INSERT INTO restriction_cause (
                   restriction_id, company_id, cause_category, scope_ref,
                   restriction_revision, active, operator_releasable, reason,
                   recorded_at_ns, cleared_at_ns, last_command_id
               ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, NULL, ?)""",
            (
                restriction_id,
                company_id,
                cause_category,
                scope_ref,
                next_revision,
                int(operator_releasable),
                reason,
                timestamp,
                last_command_id,
            ),
        )
    else:
        db.execute(
            """UPDATE restriction_cause
               SET cause_category = ?, scope_ref = ?, restriction_revision = ?,
                   active = 1, operator_releasable = ?, reason = ?,
                   recorded_at_ns = ?, cleared_at_ns = NULL, last_command_id = ?
               WHERE company_id = ? AND restriction_id = ?""",
            (
                cause_category,
                scope_ref,
                next_revision,
                int(operator_releasable),
                reason,
                timestamp,
                last_command_id,
                company_id,
                restriction_id,
            ),
        )


def apply_company_restriction(
    writer: WriterLease,
    *,
    command_id: str,
    restriction_id: str,
    charter_revision: str,
    expected_restriction_revision: int,
    cause_category: str,
    scope_ref: str,
    reason: str,
    operator_releasable: bool = True,
    authorize: AuthorizeBoard | None = None,
    principal_hint: str | None = None,
    peer_pid: int | None = None,
    now_ns: int | None = None,
    restriction_guards: Sequence[RestrictionGuard] = (),
) -> BoardCommandOutcome:
    """Activate a distinct cause-scoped restriction without altering other active stops."""
    safe_cmd = require_text(command_id, "command_id", max_len=128)
    safe_rid = require_text(restriction_id, "restriction_id", max_len=128)
    safe_charter = require_text(charter_revision, "charter_revision", max_len=128)
    safe_rev = _require_nonneg_int(
        expected_restriction_revision, "expected_restriction_revision"
    )
    safe_cat = require_text(cause_category, "cause_category", max_len=64).lower()
    safe_scope = require_text(scope_ref, "scope_ref", max_len=128).lower()
    safe_reason = require_text(reason, "reason", max_len=2000)
    if not isinstance(operator_releasable, bool):
        raise BoardControlRefused("operator_releasable must be a boolean")

    def _execute(db: Connection, _principal: str, timestamp: int) -> _CommandExecution:
        current_charter = _current_charter_revision(db, writer.company_id)
        existing = db.execute(
            """SELECT restriction_revision, active
               FROM restriction_cause
               WHERE company_id = ? AND restriction_id = ?""",
            (writer.company_id, safe_rid),
        ).fetchone()
        current_rev = 0 if existing is None else int(existing[0])
        if current_charter != safe_charter or current_rev != safe_rev:
            return _CommandExecution(
                state="denied",
                denial_code="conflicting_revision",
                effective_revision=current_rev,
            )

        next_rev = current_rev + 1
        matching_guards = [
            guard for guard in restriction_guards if guard.handles_scope(safe_scope)
        ]
        if (
            safe_scope.startswith("execution:") or safe_cat == "trading_risk_pause"
        ) and not matching_guards:
            raise BoardControlRefused(
                f"No domain guard registered for scoped restriction '{safe_scope}'"
            )
        for guard in matching_guards:
            guard.validate_apply(
                db,
                company_id=writer.company_id,
                scope_ref=safe_scope,
                cause_category=safe_cat,
            )

        _upsert_active_restriction_in_tx(
            db,
            exists=existing is not None,
            company_id=writer.company_id,
            restriction_id=safe_rid,
            cause_category=safe_cat,
            scope_ref=safe_scope,
            next_revision=next_rev,
            operator_releasable=operator_releasable,
            reason=safe_reason,
            timestamp=timestamp,
            last_command_id=safe_cmd,
        )
        return _CommandExecution(
            state="applied",
            effective_revision=next_rev,
            extra_result={"restriction_id": safe_rid},
            audit=_AuditSpec(
                domain="governance",
                entity_type="restriction_cause",
                entity_id=safe_rid,
                event_type="governance.restriction_applied",
                payload={
                    "cause_category": safe_cat,
                    "scope_ref": safe_scope,
                    "effective_revision": next_rev,
                },
            ),
        )

    return _run_idempotent_board_command(
        writer,
        command_id=safe_cmd,
        command_type=PAUSE_COMPANY,
        contract_version=RESTRICTION_COMMAND,
        preconditions={
            "charter_revision": safe_charter,
            "restriction_id": safe_rid,
            "expected_restriction_revision": safe_rev,
        },
        payload={
            "cause_category": safe_cat,
            "scope_ref": safe_scope,
            "reason": safe_reason,
            "operator_releasable": operator_releasable,
        },
        authorize=authorize,
        principal_hint=principal_hint,
        peer_pid=peer_pid,
        now_ns=now_ns,
        execute=_execute,
    )


def record_system_restriction(
    writer: WriterLease,
    *,
    restriction_id: str,
    cause_category: str,
    scope_ref: str,
    reason: str,
    operator_releasable: bool = True,
    actor_id: str = "system_safety",
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Idempotently activate a system-owned safety restriction (e.g., live venue drift).

    Records `last_command_id = NULL` and explicit system `actor_id` without spoofing
    a Board principal, surfacing immediately in Board Client Controls until cleared.
    """
    writer.verify()
    safe_rid = require_text(restriction_id, "restriction_id", max_len=128)
    safe_cat = require_text(cause_category, "cause_category", max_len=64)
    safe_scope = require_text(scope_ref, "scope_ref", max_len=128)
    safe_reason = require_text(reason, "reason", max_len=1000)
    safe_actor = require_text(actor_id, "actor_id", max_len=128)
    timestamp = time_ns() if now_ns is None else now_ns

    with write_uow(writer) as db:
        if _identity(db) != writer.company_id:
            raise BoardControlRefused("Company identity mismatch")
        existing = db.execute(
            """SELECT restriction_revision, active, cause_category, scope_ref, reason
               FROM restriction_cause
               WHERE company_id = ? AND restriction_id = ?""",
            (writer.company_id, safe_rid),
        ).fetchone()
        if existing is not None and int(existing[1]) == 1:
            return {
                "restriction_id": safe_rid,
                "effective_revision": int(existing[0]),
                "active": True,
                "replayed": True,
                "scope_ref": str(existing[3]),
                "reason": str(existing[4]),
            }
        next_rev = (int(existing[0]) if existing is not None else 0) + 1
        _upsert_active_restriction_in_tx(
            db,
            exists=existing is not None,
            company_id=writer.company_id,
            restriction_id=safe_rid,
            cause_category=safe_cat,
            scope_ref=safe_scope,
            next_revision=next_rev,
            operator_releasable=operator_releasable,
            reason=safe_reason,
            timestamp=timestamp,
            last_command_id=None,
        )
        append_audit_event(
            db,
            company_id=writer.company_id,
            domain="governance",
            entity_type="restriction_cause",
            entity_id=safe_rid,
            event_type="governance.system_restriction_applied",
            actor_id=safe_actor,
            payload={
                "cause_category": safe_cat,
                "scope_ref": safe_scope,
                "effective_revision": next_rev,
                "reason": safe_reason,
            },
            recorded_at_ns=timestamp,
        )
        return {
            "restriction_id": safe_rid,
            "effective_revision": next_rev,
            "active": True,
            "replayed": False,
            "scope_ref": safe_scope,
            "reason": safe_reason,
        }


def clear_company_restriction(
    writer: WriterLease,
    *,
    command_id: str,
    restriction_id: str,
    charter_revision: str,
    expected_restriction_revision: int,
    reason: str,
    authorize: AuthorizeBoard | None = None,
    principal_hint: str | None = None,
    peer_pid: int | None = None,
    now_ns: int | None = None,
    restriction_guards: Sequence[RestrictionGuard] = (),
    pre_clear_hooks: Sequence[RestrictionClearHook] = (),
    engine_directory: Path | None = None,
) -> BoardCommandOutcome:
    """Clear strictly one restriction_id, leaving all other active stops untouched."""
    safe_cmd = require_text(command_id, "command_id", max_len=128)
    safe_rid = require_text(restriction_id, "restriction_id", max_len=128)
    safe_charter = require_text(charter_revision, "charter_revision", max_len=128)
    safe_rev = _require_nonneg_int(
        expected_restriction_revision, "expected_restriction_revision"
    )
    safe_reason = require_text(reason, "reason", max_len=2000)

    def _execute(db: Connection, _principal: str, timestamp: int) -> _CommandExecution:
        current_charter = _current_charter_revision(db, writer.company_id)
        existing = db.execute(
            """SELECT restriction_revision, active, operator_releasable,
                      cause_category, scope_ref
               FROM restriction_cause
               WHERE company_id = ? AND restriction_id = ?""",
            (writer.company_id, safe_rid),
        ).fetchone()
        if existing is None:
            raise BoardControlRefused("Restriction cause not found")
        current_rev, active, releasable = (
            int(existing[0]),
            int(existing[1]),
            int(existing[2]),
        )
        cause_cat = str(existing[3]).strip().lower()
        scope_ref = str(existing[4]).strip().lower()
        if releasable == 0:
            raise BoardControlForbidden(
                "This restriction cause is system-held and cannot be cleared directly"
            )
        if current_charter != safe_charter or active != 1 or current_rev != safe_rev:
            return _CommandExecution(
                state="denied",
                denial_code="conflicting_revision",
                effective_revision=current_rev,
            )

        matching_guards = [
            guard for guard in restriction_guards if guard.handles_scope(scope_ref)
        ]
        if (
            (scope_ref.startswith("execution:") or cause_cat == "trading_risk_pause")
            and not matching_guards
            and not pre_clear_hooks
        ):
            raise BoardControlRefused(
                f"No domain guard loaded for scoped restriction '{scope_ref}'"
            )
        for guard in matching_guards:
            guard.validate_clear(
                db,
                company_id=writer.company_id,
                scope_ref=scope_ref,
                cause_category=cause_cat,
                now_ns=timestamp,
                engine_directory=engine_directory,
            )
        if pre_clear_hooks:
            ctx = RestrictionClearContext(
                connection=db,
                company_id=writer.company_id,
                restriction_id=safe_rid,
                cause_category=cause_cat,
                scope_ref=scope_ref,
                engine_directory=engine_directory,
                now_ns=timestamp,
            )
            for hook in pre_clear_hooks:
                hook(ctx)

        next_rev = current_rev + 1
        db.execute(
            """UPDATE restriction_cause
               SET active = 0, restriction_revision = ?,
                   cleared_at_ns = ?, last_command_id = ?
               WHERE company_id = ? AND restriction_id = ? AND active = 1""",
            (next_rev, timestamp, safe_cmd, writer.company_id, safe_rid),
        )
        remaining_active = int(
            db.execute(
                """SELECT COUNT(*) FROM restriction_cause
                   WHERE company_id = ? AND active = 1""",
                (writer.company_id,),
            ).fetchone()[0]
        )
        return _CommandExecution(
            state="applied",
            effective_revision=next_rev,
            extra_result={
                "restriction_id": safe_rid,
                "remaining_active_causes": remaining_active,
            },
            audit=_AuditSpec(
                domain="governance",
                entity_type="restriction_cause",
                entity_id=safe_rid,
                event_type="governance.restriction_cleared",
                payload={
                    "effective_revision": next_rev,
                    "remaining_active_causes": remaining_active,
                },
            ),
        )

    return _run_idempotent_board_command(
        writer,
        command_id=safe_cmd,
        command_type=RESUME_COMPANY,
        contract_version=RESTRICTION_COMMAND,
        preconditions={
            "charter_revision": safe_charter,
            "restriction_id": safe_rid,
            "expected_restriction_revision": safe_rev,
        },
        payload={"reason": safe_reason},
        authorize=authorize,
        principal_hint=principal_hint,
        peer_pid=peer_pid,
        now_ns=now_ns,
        execute=_execute,
    )


def execute_work_control_command(
    writer: WriterLease,
    *,
    command_id: str,
    command_type: str,
    preconditions: dict[str, Any],
    payload: dict[str, Any],
    authorize: AuthorizeBoard | None = None,
    principal_hint: str | None = None,
    peer_pid: int | None = None,
    now_ns: int | None = None,
) -> BoardCommandOutcome:
    """Interrupt a running work_run or cancel a pending work_item via work_kernel."""
    safe_cmd = require_text(command_id, "command_id", max_len=128)
    safe_reason = require_text(payload.get("reason"), "reason", max_len=2000)
    if command_type == INTERRUPT_RUN:
        if set(preconditions.keys()) != {"run_id", "expected_fencing_token"}:
            raise BoardControlRefused(
                "interrupt_run requires strictly run_id and expected_fencing_token preconditions"
            )
        canonical_pre: dict[str, Any] = {
            "run_id": require_text(preconditions.get("run_id"), "run_id", max_len=128),
            "expected_fencing_token": _require_nonneg_int(
                preconditions.get("expected_fencing_token"),
                "expected_fencing_token",
            ),
        }
    elif command_type == CANCEL_WORK:
        if set(preconditions.keys()) != {"work_item_id", "expected_state"}:
            raise BoardControlRefused(
                "cancel_work requires strictly work_item_id and expected_state preconditions"
            )
        canonical_pre = {
            "work_item_id": require_text(
                preconditions.get("work_item_id"), "work_item_id", max_len=128
            ),
            "expected_state": require_text(
                preconditions.get("expected_state"), "expected_state", max_len=32
            ),
        }
    else:
        raise BoardControlRefused("Unsupported work control command")

    def _execute(db: Connection, principal: str, timestamp: int) -> _CommandExecution:
        try:
            if command_type == INTERRUPT_RUN:
                run_id = str(canonical_pre["run_id"])
                token = int(canonical_pre["expected_fencing_token"])
                applied, effective = interrupt_work_run(
                    db,
                    company_id=writer.company_id,
                    run_id=run_id,
                    expected_fencing_token=token,
                    actor_id=principal,
                    reason=safe_reason,
                    command_id=safe_cmd,
                    now_ns=timestamp,
                )
                result_extra: dict[str, Any] = {"run_id": run_id}
            else:
                work_item_id = str(canonical_pre["work_item_id"])
                expected_state = str(canonical_pre["expected_state"])
                applied, current_state = cancel_work_item(
                    db,
                    company_id=writer.company_id,
                    work_item_id=work_item_id,
                    expected_state=expected_state,
                    actor_id=principal,
                    reason=safe_reason,
                    command_id=safe_cmd,
                    now_ns=timestamp,
                )
                effective = 1 if applied else 0
                result_extra = {
                    "work_item_id": work_item_id,
                    "work_state": current_state,
                }
        except WorkKernelRefused as error:
            raise BoardControlRefused(str(error)) from error

        if not applied:
            return _CommandExecution(
                state="denied",
                denial_code="conflicting_revision",
                effective_revision=effective,
                extra_result=result_extra,
            )
        seq = int(
            db.execute(
                "SELECT COALESCE(MAX(event_seq), 1) FROM audit_event WHERE company_id = ?",
                (writer.company_id,),
            ).fetchone()[0]
        )
        return _CommandExecution(
            state="applied",
            effective_revision=max(effective, 1),
            applied_seq=seq,
            extra_result=result_extra,
        )

    return _run_idempotent_board_command(
        writer,
        command_id=safe_cmd,
        command_type=command_type,
        contract_version=WORK_COMMAND,
        preconditions=canonical_pre,
        payload={"reason": safe_reason},
        authorize=authorize,
        principal_hint=principal_hint,
        peer_pid=peer_pid,
        now_ns=now_ns,
        execute=_execute,
    )


def execute_cut_checkpoint_command(
    writer: WriterLease,
    *,
    command_id: str,
    charter_revision: str,
    reason: str,
    authorize: AuthorizeBoard | None = None,
    principal_hint: str | None = None,
    peer_pid: int | None = None,
    now_ns: int | None = None,
) -> BoardCommandOutcome:
    """Cut a verified checkpoint under <store.parent>/checkpoints/ with receipt tracking."""
    safe_cmd = require_text(command_id, "command_id", max_len=128)
    safe_charter = require_text(charter_revision, "charter_revision", max_len=128)
    safe_reason = require_text(reason, "reason", max_len=2000)

    archive_path: Path | None = None
    manifest: Any = None

    def _prepare_checkpoint() -> None:
        nonlocal archive_path, manifest
        checkpoints_dir = writer.store.resolve(strict=False).parent / "checkpoints"
        if os.path.lexists(checkpoints_dir):
            st = os.lstat(checkpoints_dir)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise BoardControlRefused(
                    "Checkpoints directory must be a regular directory"
                )
        else:
            checkpoints_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        safe_name = sha256(safe_cmd.encode("utf-8")).hexdigest()[:16]
        archive_path = checkpoints_dir / f"checkpoint-{safe_name}.zip"
        if os.path.lexists(archive_path) and stat.S_ISLNK(
            os.lstat(archive_path).st_mode
        ):
            raise BoardControlRefused("Refusing to write checkpoint through symlink")
        try:
            desks = desks_root(writer.store)
            manifest = checkpoint_store(
                writer.store,
                writer.company_id,
                archive_path,
                desk_root=desks if os.path.lexists(desks) else None,
                writer=writer,
            )
        except CheckpointRefused as error:
            raise BoardControlRefused(str(error)) from error

    def _execute(
        _db: Connection, _principal: str, _timestamp: int
    ) -> _CommandExecution:
        assert archive_path is not None and manifest is not None
        cut_payload = {
            "archive_name": archive_path.name,
            "sha256": manifest.sha256,
            "cut_id": manifest.cut_id,
        }
        return _CommandExecution(
            state="applied",
            effective_revision=None,
            extra_result=cut_payload,
            audit=_AuditSpec(
                domain="ops",
                entity_type="checkpoint",
                entity_id=manifest.cut_id,
                event_type="ops.checkpoint_cut",
                payload=cut_payload,
            ),
        )

    return _run_idempotent_board_command(
        writer,
        command_id=safe_cmd,
        command_type=CUT_CHECKPOINT,
        contract_version=CHECKPOINT_COMMAND,
        preconditions={"charter_revision": safe_charter},
        payload={"reason": safe_reason},
        authorize=authorize,
        principal_hint=principal_hint,
        peer_pid=peer_pid,
        now_ns=now_ns,
        expected_charter_revision=safe_charter,
        prepare_outside_tx=_prepare_checkpoint,
        execute=_execute,
    )


def execute_emergency_shutdown(
    writer: WriterLease,
    *,
    command_id: str,
    charter_revision: str,
    restriction_id: str,
    reason: str,
    authorize: AuthorizeBoard | None = None,
    principal_hint: str | None = None,
    peer_pid: int | None = None,
    now_ns: int | None = None,
    on_fresh_apply: Callable[[], None] | None = None,
) -> BoardCommandOutcome:
    """Atomically pause company:all, interrupt all active work runs, and record shutdown audit."""
    safe_cmd = require_text(command_id, "command_id", max_len=128)
    safe_charter = require_text(charter_revision, "charter_revision", max_len=128)
    safe_rid = require_text(restriction_id, "restriction_id", max_len=128)
    safe_reason = require_text(reason, "reason", max_len=1000)
    freshly_applied = False

    def _execute(db: Connection, principal: str, timestamp: int) -> _CommandExecution:
        nonlocal freshly_applied
        current_charter = _current_charter_revision(db, writer.company_id)
        if current_charter != safe_charter:
            return _CommandExecution(
                state="denied",
                denial_code="conflicting_revision",
                effective_revision=0,
                extra_result={"current_charter_revision": current_charter},
            )
        existing = db.execute(
            """SELECT restriction_revision
               FROM restriction_cause
               WHERE company_id = ? AND restriction_id = ?""",
            (writer.company_id, safe_rid),
        ).fetchone()
        next_rev = (int(existing[0]) if existing is not None else 0) + 1
        _upsert_active_restriction_in_tx(
            db,
            exists=existing is not None,
            company_id=writer.company_id,
            restriction_id=safe_rid,
            cause_category="emergency_shutdown",
            scope_ref="company:all",
            next_revision=next_rev,
            operator_releasable=True,
            reason=safe_reason,
            timestamp=timestamp,
            last_command_id=safe_cmd,
        )
        append_audit_event(
            db,
            company_id=writer.company_id,
            domain="governance",
            entity_type="restriction_cause",
            entity_id=safe_rid,
            event_type="governance.restriction_applied",
            actor_id=principal,
            command_id=safe_cmd,
            payload={
                "cause_category": "emergency_shutdown",
                "scope_ref": "company:all",
                "effective_revision": next_rev,
            },
            recorded_at_ns=timestamp,
        )
        interrupted_ids = interrupt_all_active_work_runs(
            db,
            company_id=writer.company_id,
            actor_id=principal,
            reason=safe_reason,
            command_id=safe_cmd,
            now_ns=timestamp,
        )
        shutdown_payload = {
            "restriction_id": safe_rid,
            "effective_revision": next_rev,
            "interrupted_run_ids": list(interrupted_ids),
            "interrupted_count": len(interrupted_ids),
            "reason": safe_reason,
        }
        freshly_applied = True
        return _CommandExecution(
            state="applied",
            effective_revision=next_rev,
            extra_result=shutdown_payload,
            audit=_AuditSpec(
                domain="governance",
                entity_type="company",
                entity_id=writer.company_id,
                event_type="governance.emergency_shutdown_initiated",
                payload=shutdown_payload,
            ),
        )

    outcome = _run_idempotent_board_command(
        writer,
        command_id=safe_cmd,
        command_type=EMERGENCY_SHUTDOWN,
        contract_version=SYSTEM_CONTROL_COMMAND,
        preconditions={
            "charter_revision": safe_charter,
            "restriction_id": safe_rid,
        },
        payload={"reason": safe_reason},
        authorize=authorize,
        principal_hint=principal_hint,
        peer_pid=peer_pid,
        now_ns=now_ns,
        execute=_execute,
    )
    if freshly_applied and outcome.state == "applied" and on_fresh_apply is not None:
        on_fresh_apply()
    return outcome
