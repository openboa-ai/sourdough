"""Secret-less deterministic sandbox venue Connector for offline testing & sandbox execution."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from uuid import uuid4

from ...foundation.contracts import (
    ActionHints,
    ConnectorOperationSpec,
    ConnectorResult,
    MaskedSecret,
    VerifiedCallContext,
)

PriceLookupFn = Callable[[str], int]


class SandboxVenueConnector:
    """Secret-less sandbox trading venue connector supporting deterministic fills and reconcile()."""

    plugin_name = "trading_venue"

    def __init__(
        self,
        *,
        price_lookup: PriceLookupFn | None = None,
        fee_bps: int = 10,
        simulate_unknown_keys: set[str] | None = None,
    ) -> None:
        self._price_lookup = price_lookup or (lambda _inst: 5_000_000)
        self._fee_bps = max(0, int(fee_bps))
        self._simulate_unknown_keys: set[str] = set(simulate_unknown_keys or ())
        self._receipts: dict[str, ConnectorResult] = {}
        self._lock = threading.Lock()
        self.last_revealed_secret_seen: bool = False

    def describe_operations(self) -> Sequence[ConnectorOperationSpec]:
        return (
            ConnectorOperationSpec(
                operation="order.submit",
                hints=ActionHints(open_world=False, idempotent=True),
                input_schema={
                    "type": "object",
                    "properties": {
                        "order_id": {"type": "string"},
                        "book_id": {"type": "string"},
                        "instrument_id": {"type": "string"},
                        "side": {"type": "string", "enum": ["buy", "sell"]},
                        "quantity": {"type": "integer", "minimum": 1},
                        "limit_price_minor": {"type": "integer"},
                    },
                    "required": [
                        "order_id",
                        "book_id",
                        "instrument_id",
                        "side",
                        "quantity",
                    ],
                },
            ),
        )

    def execute(
        self,
        ctx: VerifiedCallContext,
        operation: str,
        payload: Mapping[str, Any],
        secret: MaskedSecret | None,
        idempotency_key: str,
    ) -> ConnectorResult:
        _ = ctx
        if secret is not None:
            _revealed = secret.reveal_once()
            self.last_revealed_secret_seen = bool(_revealed)
        if operation != "order.submit":
            return ConnectorResult(
                status="failed",
                external_ref=None,
                payload={"error": f"Unsupported venue operation: {operation}"},
                error_code="unsupported_operation",
            )

        with self._lock:
            existing = self._receipts.get(idempotency_key)
            if existing is not None:
                return existing

            instrument_id = str(payload["instrument_id"]).upper()
            side = str(payload["side"]).lower()
            quantity = int(payload["quantity"])
            order_id = str(payload["order_id"])
            book_id = str(payload["book_id"])
            limit_price = payload.get("limit_price_minor")
            fill_price = (
                int(limit_price)
                if limit_price is not None and int(limit_price) > 0
                else int(self._price_lookup(instrument_id))
            )
            notional_minor = fill_price * quantity
            fee_minor = (
                max(1, (notional_minor * self._fee_bps) // 10_000)
                if self._fee_bps > 0
                else 0
            )
            fill_id = f"fill-{uuid4().hex[:12]}"

            settled = ConnectorResult(
                status="settled",
                external_ref=fill_id,
                payload={
                    "fill_id": fill_id,
                    "order_id": order_id,
                    "book_id": book_id,
                    "instrument_id": instrument_id,
                    "side": side,
                    "quantity": quantity,
                    "fill_price_minor": fill_price,
                    "notional_minor": notional_minor,
                    "fee_minor": fee_minor,
                    "currency": "USD",
                },
                fee_minor=fee_minor,
                currency="USD",
            )
            self._receipts[idempotency_key] = settled

            if idempotency_key in self._simulate_unknown_keys:
                self._simulate_unknown_keys.discard(idempotency_key)
                return ConnectorResult(
                    status="outcome_unknown",
                    external_ref=None,
                    payload={"order_id": order_id},
                    error_code="simulated_transport_timeout",
                )
            return settled

    def reconcile(
        self,
        ctx: VerifiedCallContext,
        idempotency_key: str,
        secret: MaskedSecret | None,
    ) -> ConnectorResult:
        _ = ctx
        if secret is not None:
            _ = secret.reveal_once()
        with self._lock:
            found = self._receipts.get(idempotency_key)
            if found is not None:
                return found
        return ConnectorResult(
            status="failed",
            external_ref=None,
            payload={"idempotency_key": idempotency_key},
            error_code="order_not_found_at_venue",
        )


__all__ = ["PriceLookupFn", "SandboxVenueConnector"]
