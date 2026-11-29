"""Trading domain Board commands contributed to CompanyDaemon."""

from __future__ import annotations

import json
from collections.abc import Callable
from sqlite3 import Connection
from typing import Any

from ..company.governance import (
    AuthorizeBoard,
    BoardCommandOutcome,
    BoardControlConflict,
    BoardControlForbidden,
    BoardControlRefused,
    make_board_authorizer,
    require_text as _require_text,
    run_board_command,
)
from ..errors import AuthorizationRefused, ConflictRefused
from ..storage.command_gate import CommandAuditSpec, CommandCommit
from ..storage.kernel import CommandReceipt
from ..storage.schema import is_domain_installed
from ..storage.lease import WriterLease
from .accounts import (
    demote_live_environment,
    promote_execution_environment,
    register_company_paper_tier_in_tx,
)
from .domain import (
    DEMOTE_LIVE_ENVIRONMENT,
    EXECUTION_TIER_COMMAND,
    PROMOTE_EXECUTION_ENVIRONMENT,
    ExecutionTierRefused,
    _sha256_json,
)
from .external_venue import ExternalVenueAdapter
from .quotes import MarketQuoteProvider
from .reconcile import reconcile_trading_books
from .strategy_comparison import (
    StrategyComparisonRefused,
    activate_strategy_release,
    rollback_strategy_deployment,
)

STRATEGY_COMMAND = "strategy-command-v1"
ACTIVATE_STRATEGY_RELEASE = "activate_strategy_release"
ROLLBACK_STRATEGY_DEPLOYMENT = "rollback_strategy_deployment"
ACTIVATE_PRECONDITION_KEYS = frozenset(
    {"binding_revision", "expected_active_deployment_id"}
)
ROLLBACK_PRECONDITION_KEYS = frozenset({"expected_active_deployment_id"})

OPEN_COMPANY_PAPER_BOOK = "open_company_paper_book"
RECONCILE_TRADING_BOOKS = "reconcile_trading_books"
OPEN_PAPER_BOOK_PRECONDITION_KEYS = frozenset({"charter_revision"})
RECONCILE_TRADING_PRECONDITION_KEYS = frozenset({"charter_revision"})

PROMOTE_PRECONDITION_KEYS = frozenset(
    {
        "charter_revision",
        "target_binding_id",
        "qualification_receipt_id",
        "expected_payload_hash",
    }
)
DEMOTE_PRECONDITION_KEYS = frozenset({"charter_revision", "target_binding_id"})


def execute_strategy_command(
    writer: WriterLease,
    *,
    command_id: str,
    command_type: str,
    preconditions: dict[str, Any],
    payload: dict[str, Any],
    authorize: AuthorizeBoard | None = None,
    principal_hint: str | None = None,
    peer_pid: int | None = None,
) -> BoardCommandOutcome:
    """Delegate strategy activation or forward rollback to strategy_comparison.py."""
    safe_cmd = _require_text(command_id, "command_id", max_len=128)
    auth_fn = make_board_authorizer(
        authorize_board=authorize, principal_hint=principal_hint
    )

    def _deploy_auth(
        db: Connection, company_id: str, op: str, _release_id: str
    ) -> str | None:
        return auth_fn(db, company_id, op)

    try:
        if command_type == ACTIVATE_STRATEGY_RELEASE:
            if not set(preconditions.keys()).issubset(ACTIVATE_PRECONDITION_KEYS):
                raise BoardControlRefused(
                    "Command preconditions contain unsupported or missing fields"
                )
            release_id = _require_text(
                payload.get("release_id"), "release_id", max_len=128
            )
            binding_rev = _require_text(
                preconditions.get("binding_revision"), "binding_revision", max_len=128
            )
            comparison_id = payload.get("comparison_id")
            expected_active = preconditions.get("expected_active_deployment_id")
            if expected_active is not None:
                expected_active = _require_text(
                    expected_active, "expected_active_deployment_id", max_len=128
                )
            deployment = activate_strategy_release(
                writer,
                command_id=safe_cmd,
                release_id=release_id,
                binding_revision=binding_rev,
                authorize_deploy=_deploy_auth,
                comparison_id=comparison_id,
                expected_active_deployment_id=expected_active,
                contract_version=STRATEGY_COMMAND,
                peer_pid=peer_pid,
            )
        elif command_type == ROLLBACK_STRATEGY_DEPLOYMENT:
            target_release = _require_text(
                payload.get("target_release_id"), "target_release_id", max_len=128
            )
            expected_active = _require_text(
                preconditions.get("expected_active_deployment_id"),
                "expected_active_deployment_id",
                max_len=128,
            )
            deployment = rollback_strategy_deployment(
                writer,
                command_id=safe_cmd,
                target_release_id=target_release,
                expected_active_deployment_id=expected_active,
                authorize_deploy=_deploy_auth,
                contract_version=STRATEGY_COMMAND,
                peer_pid=peer_pid,
            )
        else:
            raise BoardControlRefused("Unsupported strategy command")
    except StrategyComparisonRefused as error:
        msg = str(error)
        if isinstance(error, AuthorizationRefused):
            raise BoardControlForbidden(msg) from error
        if isinstance(error, ConflictRefused):
            raise BoardControlConflict(msg) from error
        low = msg.lower()
        if (
            "authority" in low
            or "authorized" in low
            or "grant is required" in low
            or "cannot self-activate" in low
        ):
            raise BoardControlForbidden(msg) from error
        if (
            "already in use" in low
            or "conflict" in low
            or "does not match expected precondition" in low
            or "does not match expected rollback target" in low
        ):
            raise BoardControlConflict(msg) from error
        raise BoardControlRefused(msg) from error

    return BoardCommandOutcome(
        command_id=safe_cmd,
        command_type=command_type,
        state="applied",
        disposition="applied",
        denial_code=None,
        effective_revision=1,
        recorded_at_ns=deployment.activated_at_ns,
        peer_pid=peer_pid,
        result={
            "deployment_id": deployment.deployment_id,
            "release_id": deployment.release_id,
            "status": deployment.status,
        },
    )


def _outcome_disposition(state: str) -> str:
    if state == "applied":
        return "applied"
    if state == "accepted":
        return "accepted"
    return "denied"


def _trading_board_outcome_from_receipt(receipt: CommandReceipt) -> BoardCommandOutcome:
    saved_result = json.loads(receipt.result_json) if receipt.result_json else {}
    return BoardCommandOutcome(
        command_id=receipt.command_id,
        command_type=receipt.command_type,
        state=receipt.state,
        disposition=_outcome_disposition(receipt.state),
        denial_code=receipt.denial_code,
        effective_revision=int(receipt.applied_seq or 0),
        recorded_at_ns=receipt.created_at_ns,
        peer_pid=receipt.peer_pid,
        result=saved_result,
    )


def _require_trading_domain(
    db: Connection, _actor_id: str, _ts: int
) -> CommandCommit | None:
    if not is_domain_installed(db, "trading"):
        raise BoardControlRefused("Trading domain is not installed on this store")
    return None


def _trading_charter_conflict_commit(
    company_id: str, command_type: str, provided_charter: str
) -> Callable[[Connection, str, str, int], CommandCommit]:
    def _build(
        _db: Connection, _actor_id: str, current_charter: str, _ts: int
    ) -> CommandCommit:
        denied_result = {
            "expected_charter_revision": current_charter,
            "provided_charter_revision": provided_charter,
        }
        return CommandCommit(
            state="denied",
            denial_code="conflicting_revision",
            result=denied_result,
            audit=CommandAuditSpec(
                domain="trading",
                entity_type="company",
                entity_id=company_id,
                event_type=f"trading.{command_type}_denied_conflict",
                payload=denied_result,
            ),
        )

    return _build


def execute_execution_tier_command(
    writer: WriterLease,
    *,
    command_id: str,
    command_type: str,
    preconditions: dict[str, Any],
    payload: dict[str, Any],
    authorize: AuthorizeBoard | None = None,
    principal_hint: str | None = None,
    peer_pid: int | None = None,
    quote_provider: MarketQuoteProvider | None = None,
    live_venue_resolver: Callable[[str], ExternalVenueAdapter | None] | None = None,
) -> BoardCommandOutcome:
    """Delegate execution-tier and Day-2 desk Board commands."""
    try:
        if command_type == PROMOTE_EXECUTION_ENVIRONMENT:
            return promote_execution_environment(
                writer,
                command_id=command_id,
                charter_revision=preconditions.get("charter_revision"),
                target_binding_id=preconditions.get("target_binding_id"),
                qualification_receipt_id=preconditions.get("qualification_receipt_id"),
                expected_payload_hash=preconditions.get("expected_payload_hash"),
                reason=payload.get("reason"),
                authorize=authorize,
                principal_hint=principal_hint,
                peer_pid=peer_pid,
            )
        if command_type == DEMOTE_LIVE_ENVIRONMENT:
            return demote_live_environment(
                writer,
                command_id=command_id,
                charter_revision=preconditions.get("charter_revision"),
                target_binding_id=preconditions.get("target_binding_id"),
                action=payload.get("action"),
                reason=payload.get("reason"),
                authorize=authorize,
                principal_hint=principal_hint,
                peer_pid=peer_pid,
            )
        if command_type == OPEN_COMPANY_PAPER_BOOK:
            cmd_id = _require_text(command_id, "command_id", max_len=128)
            charter = _require_text(
                preconditions.get("charter_revision"), "charter_revision", max_len=128
            )
            account_id = _require_text(
                payload.get("account_id"), "account_id", max_len=128
            )
            book_name = _require_text(
                payload.get("book_name"), "book_name", max_len=128
            )
            starting_minor = payload.get("starting_minor_units")
            exposure_minor = payload.get("exposure_limit_minor_units")
            if type(starting_minor) is not int or starting_minor <= 0:
                raise BoardControlRefused(
                    "starting_minor_units must be a positive integer"
                )
            if type(exposure_minor) is not int or exposure_minor <= 0:
                raise BoardControlRefused(
                    "exposure_limit_minor_units must be a positive integer"
                )
            currency = _require_text(
                payload.get("currency", "USD"), "currency", max_len=32
            )
            raw_release = payload.get("strategy_release_id")
            strategy_release_id = (
                _require_text(raw_release, "strategy_release_id", max_len=128)
                if raw_release is not None and str(raw_release).strip()
                else None
            )
            inst_digest = _require_text(
                payload.get("instrument_rules_digest", "btc-usdt-spot-v1"),
                "instrument_rules_digest",
                max_len=128,
            )
            fee_bps = payload.get("fee_bps", 4)
            slippage_bps = payload.get("slippage_bps", 2)
            if type(fee_bps) is not int or type(slippage_bps) is not int:
                raise BoardControlRefused("fee_bps and slippage_bps must be integers")
            reason = (
                _require_text(payload.get("reason"), "reason", max_len=500)
                if payload.get("reason") is not None
                else f"Board opened paper book '{book_name}'"
            )
            norm_pre = {"charter_revision": charter}
            norm_payload = {
                "account_id": account_id,
                "book_name": book_name,
                "starting_minor_units": starting_minor,
                "exposure_limit_minor_units": exposure_minor,
                "currency": currency,
                "strategy_release_id": strategy_release_id,
                "instrument_rules_digest": inst_digest,
                "fee_bps": fee_bps,
                "slippage_bps": slippage_bps,
                "reason": reason,
            }
            payload_sha = _sha256_json(
                {
                    "command_type": command_type,
                    "preconditions": norm_pre,
                    "payload": norm_payload,
                }
            )

            def _open_paper_book(
                db: Connection, _actor_id: str, now: int
            ) -> CommandCommit:
                binding = register_company_paper_tier_in_tx(
                    db,
                    company_id=writer.company_id,
                    account_id=account_id,
                    destination_id="company-paper-sim",
                    connector_revision="company-paper-sim-v1",
                    instrument_rules_digest=inst_digest,
                    currency=currency,
                    starting_minor_units=starting_minor,
                    exposure_limit_minor_units=exposure_minor,
                    fee_bps=fee_bps,
                    slippage_bps=slippage_bps,
                    book_name=book_name,
                    strategy_release_id=strategy_release_id,
                    now_ns=now,
                )
                result = {
                    "binding_id": binding.binding_id,
                    "account_id": binding.account_id,
                    "book_name": binding.book_name,
                    "strategy_release_id": binding.strategy_release_id,
                    "starting_minor_units": binding.starting_minor_units,
                    "exposure_limit_minor_units": binding.exposure_limit_minor_units,
                    "currency": binding.currency,
                    "reason": reason,
                }
                return CommandCommit(
                    state="applied",
                    result=result,
                    audit=CommandAuditSpec(
                        domain="trading",
                        entity_type="execution_environment_binding",
                        entity_id=binding.binding_id,
                        event_type="trading.paper_book_opened_by_board",
                        payload=result,
                    ),
                )

            return run_board_command(
                writer,
                command_id=cmd_id,
                command_type=command_type,
                contract_version=EXECUTION_TIER_COMMAND,
                payload_sha256=payload_sha,
                preconditions=norm_pre,
                authorize=authorize,
                principal_hint=principal_hint,
                peer_pid=peer_pid,
                expected_charter_revision=charter,
                on_charter_conflict=_trading_charter_conflict_commit(
                    writer.company_id, command_type, charter
                ),
                pre_check=_require_trading_domain,
                execute=_open_paper_book,
                on_receipt=_trading_board_outcome_from_receipt,
            )
        if command_type == RECONCILE_TRADING_BOOKS:
            cmd_id = _require_text(command_id, "command_id", max_len=128)
            charter = _require_text(
                preconditions.get("charter_revision"), "charter_revision", max_len=128
            )
            max_age = payload.get("max_quote_age_seconds", 60)
            if type(max_age) is not int or not 1 <= max_age <= 86400:
                raise BoardControlRefused(
                    "max_quote_age_seconds must be an integer between 1 and 86400"
                )
            reason = (
                _require_text(payload.get("reason"), "reason", max_len=500)
                if payload.get("reason") is not None
                else "Board requested on-demand trading mark-to-market and reconciliation"
            )
            norm_pre = {"charter_revision": charter}
            norm_payload = {
                "max_quote_age_seconds": max_age,
                "reason": reason,
            }
            payload_sha = _sha256_json(
                {
                    "command_type": command_type,
                    "preconditions": norm_pre,
                    "payload": norm_payload,
                }
            )

            def _run_reconcile_io(_actor_id: str) -> dict[str, Any]:
                return reconcile_trading_books(
                    writer,
                    quote_provider=quote_provider,
                    live_venue_resolver=live_venue_resolver,
                    max_quote_age_ns=max_age * 10**9,
                )

            def _commit_reconcile(
                _db: Connection, _actor_id: str, _now: int, summary: dict[str, Any]
            ) -> CommandCommit:
                result = summary | {"reason": reason}
                return CommandCommit(
                    state="applied",
                    result=result,
                    audit=CommandAuditSpec(
                        domain="trading",
                        entity_type="company",
                        entity_id=writer.company_id,
                        event_type="trading.reconciled_by_board",
                        payload=result,
                    ),
                )

            return run_board_command(
                writer,
                command_id=cmd_id,
                command_type=command_type,
                contract_version=EXECUTION_TIER_COMMAND,
                payload_sha256=payload_sha,
                preconditions=norm_pre,
                authorize=authorize,
                principal_hint=principal_hint,
                peer_pid=peer_pid,
                expected_charter_revision=charter,
                on_charter_conflict=_trading_charter_conflict_commit(
                    writer.company_id, command_type, charter
                ),
                pre_check=_require_trading_domain,
                prepare_outside_tx=_run_reconcile_io,
                execute=_commit_reconcile,
                on_receipt=_trading_board_outcome_from_receipt,
            )
    except ExecutionTierRefused as error:
        raise BoardControlRefused(str(error)) from error
    raise BoardControlRefused("Unsupported execution tier command")


__all__ = [
    "ACTIVATE_STRATEGY_RELEASE",
    "DEMOTE_LIVE_ENVIRONMENT",
    "DEMOTE_PRECONDITION_KEYS",
    "EXECUTION_TIER_COMMAND",
    "OPEN_COMPANY_PAPER_BOOK",
    "OPEN_PAPER_BOOK_PRECONDITION_KEYS",
    "PROMOTE_EXECUTION_ENVIRONMENT",
    "PROMOTE_PRECONDITION_KEYS",
    "RECONCILE_TRADING_BOOKS",
    "RECONCILE_TRADING_PRECONDITION_KEYS",
    "ROLLBACK_STRATEGY_DEPLOYMENT",
    "STRATEGY_COMMAND",
    "execute_execution_tier_command",
    "execute_strategy_command",
]
