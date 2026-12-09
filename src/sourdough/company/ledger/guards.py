"""Ledger governance guards (explicit ledger_authority isolation for Corporate Finance)."""

from __future__ import annotations

from sourdough.foundation.contracts.state import UnitOfWork
from sourdough.foundation.errors import PolicyDeniedError

_REASON = "non_authoritative_connector_ledger_denied"


def _deny(
    detail: str,
    hint: str = "Promote the connector to ledger_authority='authoritative' first.",
) -> None:
    raise PolicyDeniedError(f"{detail} ({_REASON}).", hint=hint)


def _require_authoritative_connector(uow: UnitOfWork, name: str, *, label: str) -> None:
    clean = name.strip()
    if not clean:
        _deny(f"Empty connector name in {label} cannot post to Corporate Ledger")
    conn = uow.connectors.get_connector(clean)
    if conn is None:
        _deny(f"Unregistered connector '{clean}' in {label} cannot post to Corporate Ledger")
        return
    if conn.ledger_authority != "authoritative":
        _deny(
            f"Connector '{conn.name}' (ledger_authority='{conn.ledger_authority}') in {label} "
            "cannot post entries into Corporate Ledger",
            hint=(
                "Keep simulated or non-ledger activity outside the Corporate General Ledger "
                "until Board promotes the connector to ledger_authority='authoritative'."
            ),
        )


def _check_prefixed_ref(uow: UnitOfWork, raw: str, *, label: str) -> None:
    val = raw.strip()
    if not val:
        return
    lower = val.lower()
    if lower in {"sandbox", "simulated"} or lower.startswith(("sandbox:", "simulated:")):
        _deny(f"Simulated/sandbox reference '{val}' in {label} cannot post to Corporate Ledger")
    if lower.startswith(("ext:", "connector:")):
        parts = val.split(":")
        conn_name = parts[1] if len(parts) >= 2 else ""
        _require_authoritative_connector(uow, conn_name, label=label)
        return
    if ":" in val:
        prefix = val.split(":", 1)[0].strip().lower()
        if prefix:
            conn = uow.connectors.get_connector(prefix)
            if conn is not None and conn.ledger_authority != "authoritative":
                _deny(
                    f"Connector '{conn.name}' (ledger_authority='{conn.ledger_authority}') in "
                    f"{label} cannot post entries into Corporate Ledger",
                    hint=(
                        "Only connectors with ledger_authority='authoritative' may post "
                        "entries into the Corporate General Ledger."
                    ),
                )


def assert_authoritative_connector_for_ledger(
    uow: UnitOfWork,
    *,
    outbox_id: str | None = None,
    source_ref: str = "",
    idempotency_key: str = "",
    connector_name: str | None = None,
) -> None:
    """Fail-closed guard blocking non-authoritative/unregistered connector entries from Ledger."""
    if connector_name is not None and connector_name.strip():
        _require_authoritative_connector(uow, connector_name, label="connector_name")
    if outbox_id is not None and outbox_id.strip():
        ob = uow.connectors.get_outbox(outbox_id.strip())
        if ob is None:
            _deny(f"Unknown outbox_id '{outbox_id}' cannot post to Corporate Ledger")
            return
        conn_by_id = uow.connectors.get_connector_by_id(ob.connector_id)
        if conn_by_id is None or conn_by_id.ledger_authority != "authoritative":
            auth_desc = conn_by_id.ledger_authority if conn_by_id else "missing"
            cname = conn_by_id.name if conn_by_id else ob.connector_id
            _deny(
                f"Connector '{cname}' (ledger_authority='{auth_desc}') outbox cannot post to Ledger"
            )
    _check_prefixed_ref(uow, source_ref, label="source_ref")
    _check_prefixed_ref(uow, idempotency_key, label="idempotency_key")
