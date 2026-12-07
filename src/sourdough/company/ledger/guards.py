"""Ledger governance guards (REQ-CONN-05: Paper / Sandbox vs Corporate Finance isolation)."""

from __future__ import annotations

from sourdough.foundation.contracts.state import UnitOfWork
from sourdough.foundation.errors import PolicyDeniedError


def assert_live_connector_for_ledger(
    uow: UnitOfWork,
    *,
    outbox_id: str | None = None,
    source_ref: str = "",
    idempotency_key: str = "",
    connector_name: str | None = None,
) -> None:
    """Block sandbox/test connector references from polluting Corporate Ledger (REQ-CONN-05)."""
    candidates: list[str] = []
    if connector_name:
        candidates.append(connector_name)
    if outbox_id:
        ob = uow.connectors.get_outbox(outbox_id)
        if ob is not None:
            conn_by_id = uow.connectors.get_connector_by_id(ob.connector_id)
            if conn_by_id is not None and conn_by_id.environment != "live":
                raise PolicyDeniedError(
                    f"Non-live connector '{conn_by_id.name}' ({conn_by_id.environment}) "
                    "outbox cannot post to Corporate Ledger (non_live_connector_ledger_denied).",
                    hint="Promote the connector to environment='live' before posting to Finance.",
                )
    if ":" in source_ref:
        parts = source_ref.split(":")
        candidates.append(parts[1] if parts[0] == "connector" and len(parts) > 1 else parts[0])
    if idempotency_key.startswith("ext:"):
        ext_parts = idempotency_key.split(":")
        if len(ext_parts) >= 2 and ext_parts[1]:
            candidates.append(ext_parts[1])
    for name in dict.fromkeys(c.strip() for c in candidates if c.strip()):
        conn = uow.connectors.get_connector(name)
        if conn is not None and conn.environment != "live":
            raise PolicyDeniedError(
                f"Non-live connector '{conn.name}' ({conn.environment}) "
                "cannot post entries into Corporate Ledger (non_live_connector_ledger_denied).",
                hint="Keep sandbox/paper PnL inside app widgets until Board promotes to live.",
            )
