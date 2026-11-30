"""Secret-less deterministic sandbox venue Connector for offline testing & sandbox execution."""

from __future__ import annotations

import json
import os
import stat
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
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
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _serialize_result(result: ConnectorResult) -> dict[str, Any]:
    return {
        "status": result.status,
        "external_ref": result.external_ref,
        "payload": dict(result.payload),
        "fee_minor": int(result.fee_minor),
        "currency": str(result.currency),
        "error_code": result.error_code,
    }


def _deserialize_result(raw: Mapping[str, Any]) -> ConnectorResult:
    status = str(raw.get("status") or "outcome_unknown")
    if status not in ("settled", "failed", "outcome_unknown"):
        status = "outcome_unknown"
    return ConnectorResult(
        status=status,  # type: ignore[arg-type]
        external_ref=str(raw["external_ref"])
        if raw.get("external_ref") is not None
        else None,
        payload=dict(raw.get("payload") or {}),
        fee_minor=int(raw.get("fee_minor") or 0),
        currency=str(raw.get("currency") or "USD"),
        error_code=str(raw["error_code"])
        if raw.get("error_code") is not None
        else None,
    )


class SandboxVenueConnector:
    """Secret-less sandbox trading venue connector supporting deterministic fills and reconcile().

    When ``receipts_path`` is supplied, execution receipts are persisted atomically on disk
    independently of Gateway settlement so Resident restarts can reconcile previously filled
    orders accurately. When ``receipts_path`` is omitted (ephemeral process-local cache),
    absent entries during ``reconcile()`` return ``outcome_unknown`` rather than falsely
    inferring permanent venue rejection.
    """

    plugin_name = "trading_venue"

    def __init__(
        self,
        *,
        price_lookup: PriceLookupFn | None = None,
        fee_bps: int = 10,
        simulate_unknown_keys: set[str] | None = None,
        receipts_path: Path | None = None,
    ) -> None:
        self._price_lookup = price_lookup or (lambda _inst: 5_000_000)
        self._fee_bps = max(0, int(fee_bps))
        self._simulate_unknown_keys: set[str] = set(simulate_unknown_keys or ())
        self._receipts_path: Path | None = (
            receipts_path.absolute() if receipts_path is not None else None
        )
        self._receipts: dict[str, ConnectorResult] = {}
        self._lock = threading.Lock()
        self.last_revealed_secret_seen: bool = False
        if self._receipts_path is not None:
            self._receipts.update(self._load_persisted_receipts())

    def _load_persisted_receipts(self) -> dict[str, ConnectorResult]:
        if self._receipts_path is None or not self._receipts_path.exists():
            return {}
        info = os.lstat(self._receipts_path)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise RuntimeError(
                f"Sandbox receipts path must be a non-symlink regular file: {self._receipts_path}"
            )
        fd = os.open(self._receipts_path, os.O_RDONLY | _O_NOFOLLOW)
        try:
            chunks: list[bytes] = []
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                chunks.append(chunk)
            raw_bytes = b"".join(chunks)
        finally:
            os.close(fd)
        if not raw_bytes:
            return {}
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(parsed, dict):
            return {}
        loaded: dict[str, ConnectorResult] = {}
        for key, val in parsed.items():
            if isinstance(key, str) and isinstance(val, Mapping):
                loaded[key] = _deserialize_result(val)
        return loaded

    def _persist_receipts(self) -> None:
        if self._receipts_path is None:
            return
        parent = self._receipts_path.parent
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self._receipts_path.is_symlink():
            raise RuntimeError(
                f"Refused to write sandbox receipts through symlink: {self._receipts_path}"
            )
        encoded = json.dumps(
            {k: _serialize_result(v) for k, v in sorted(self._receipts.items())},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        tmp = parent / (
            f".{self._receipts_path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
        )
        if tmp.is_symlink():
            tmp.unlink()
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | _O_NOFOLLOW, 0o600)
        try:
            os.write(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self._receipts_path)
        os.chmod(self._receipts_path, 0o600)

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

        receipt_key = f"{ctx.company_id}:{idempotency_key}"
        with self._lock:
            if self._receipts_path is not None and receipt_key not in self._receipts:
                self._receipts.update(self._load_persisted_receipts())
            existing = self._receipts.get(receipt_key) or self._receipts.get(
                idempotency_key
            )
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
            # Enforce admitted price collar / total cost cap so market orders never exceed book headroom.
            enforce_collar = side == "buy" or bool(payload.get("is_short_opening"))
            if enforce_collar:
                raw_max_price = payload.get("max_price_minor")
                raw_max_cost = payload.get("max_total_cost_minor")
                collar_err: str | None = None
                if raw_max_price is not None and fill_price > int(raw_max_price):
                    collar_err = "price_collar_exceeded"
                elif raw_max_cost is not None and (notional_minor + fee_minor) > int(
                    raw_max_cost
                ):
                    collar_err = "headroom_cap_exceeded"
                if collar_err is not None:
                    rejected = ConnectorResult(
                        status="failed",
                        external_ref=None,
                        payload={
                            "order_id": order_id,
                            "book_id": book_id,
                            "instrument_id": instrument_id,
                            "idempotency_key": idempotency_key,
                            "fill_price_minor": fill_price,
                            "notional_minor": notional_minor,
                            "fee_minor": fee_minor,
                        },
                        error_code=collar_err,
                    )
                    self._receipts[receipt_key] = rejected
                    self._persist_receipts()
                    return rejected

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
            self._receipts[receipt_key] = settled
            self._persist_receipts()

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
        if secret is not None:
            _ = secret.reveal_once()
        receipt_key = f"{ctx.company_id}:{idempotency_key}"
        with self._lock:
            if self._receipts_path is not None:
                self._receipts.update(self._load_persisted_receipts())
            found = self._receipts.get(receipt_key) or self._receipts.get(
                idempotency_key
            )
            if found is not None:
                return found
            if self._receipts_path is None:
                return ConnectorResult(
                    status="outcome_unknown",
                    external_ref=None,
                    payload={"idempotency_key": idempotency_key},
                    error_code="sandbox_receipt_store_ephemeral",
                )
            # Persist a durable rejection tombstone so a delayed execute() for the same
            # idempotency_key cannot subsequently create a fill after reconciliation rejected it.
            rejected = ConnectorResult(
                status="failed",
                external_ref=None,
                payload={"idempotency_key": idempotency_key},
                error_code="order_not_found_at_venue",
            )
            self._receipts[receipt_key] = rejected
            self._persist_receipts()
            return rejected


__all__ = ["PriceLookupFn", "SandboxVenueConnector"]
