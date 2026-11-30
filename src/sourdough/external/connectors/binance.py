"""Secret-less Binance REST Connector (zero Vault ownership, zero redirects/POST retries)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path
from time import time
from typing import Any

from ...foundation.contracts import (
    ActionHints,
    ConnectorOperationSpec,
    ConnectorResult,
    MaskedSecret,
    VerifiedCallContext,
)
from .http_connector import _NoRedirectHandler, _assert_host_allowlisted


def _to_binance_symbol(payload: Mapping[str, Any]) -> str:
    raw = str(payload.get("symbol") or payload.get("instrument_id") or "").strip()
    if not raw:
        raise ValueError("Binance order/ticker requires 'symbol' or 'instrument_id'")
    return raw.upper().replace("-", "").replace("/", "")


def _normalize_binance_order_result(
    *,
    body: Mapping[str, Any],
    order_meta: Mapping[str, Any],
    idempotency_key: str,
) -> ConnectorResult:
    raw_status = str(body.get("status") or "FILLED").upper()
    order_id = str(order_meta.get("order_id") or "")
    book_id = str(order_meta.get("book_id") or "")
    instrument_id = str(
        order_meta.get("instrument_id") or body.get("symbol") or ""
    ).upper()
    side = str(body.get("side") or order_meta.get("side") or "").lower()
    executed_qty_float = float(body.get("executedQty") or 0.0)
    is_terminal_cancel_or_expire = raw_status in (
        "REJECTED",
        "EXPIRED",
        "CANCELED",
        "EXPIRED_IN_MATCH",
    )

    if is_terminal_cancel_or_expire and executed_qty_float <= 0.0:
        return ConnectorResult(
            status="failed",
            external_ref=str(body.get("orderId") or "") or None,
            payload={
                "order_id": order_id,
                "idempotency_key": idempotency_key,
                "binance_status": raw_status,
            },
            error_code=f"binance_{raw_status.lower()}",
        )

    if raw_status in ("NEW", "PENDING_NEW", "PARTIALLY_FILLED"):
        return ConnectorResult(
            status="outcome_unknown",
            external_ref=str(body.get("orderId") or "") or None,
            payload={
                "order_id": order_id,
                "idempotency_key": idempotency_key,
                "binance_status": raw_status,
            },
            error_code=f"binance_{raw_status.lower()}",
        )

    if is_terminal_cancel_or_expire:
        # Terminal CANCELED/EXPIRED order with nonzero executedQty: settle ONLY the executed portion.
        qty_float = executed_qty_float
        quantity = max(1, int(round(qty_float)))
    else:
        raw_qty = (
            body.get("executedQty")
            or body.get("origQty")
            or order_meta.get("quantity")
            or 0
        )
        qty_float = float(raw_qty)
        quantity = (
            max(1, int(round(qty_float)))
            if qty_float > 0
            else int(order_meta.get("quantity") or 1)
        )

    cumm_quote = float(body.get("cummulativeQuoteQty") or 0.0)
    fills = body.get("fills") if isinstance(body.get("fills"), list) else []
    fee_minor = 0
    if fills:
        fee_total = sum(
            float(f.get("commission") or 0.0) for f in fills if isinstance(f, Mapping)
        )
        fee_minor = max(0, int(round(fee_total * 100)))

    if cumm_quote > 0 and qty_float > 0:
        notional_minor = max(1, int(round(cumm_quote * 100)))
        fill_price_minor = max(1, int(round((cumm_quote / qty_float) * 100)))
    elif body.get("price") and float(body["price"]) > 0:
        fill_price_minor = max(1, int(round(float(body["price"]) * 100)))
        notional_minor = fill_price_minor * quantity
    elif fills and float(fills[0].get("price") or 0.0) > 0:
        fill_price_minor = max(1, int(round(float(fills[0]["price"]) * 100)))
        notional_minor = fill_price_minor * quantity
    elif order_meta.get("limit_price_minor") is not None:
        fill_price_minor = max(1, int(order_meta["limit_price_minor"]))
        notional_minor = fill_price_minor * quantity
    else:
        return ConnectorResult(
            status="outcome_unknown",
            external_ref=str(body.get("orderId") or "") or None,
            payload={"order_id": order_id, "idempotency_key": idempotency_key},
            error_code="binance_missing_fill_price",
        )

    ext_id = str(body.get("orderId") or idempotency_key)
    normalized: dict[str, Any] = dict(body)
    normalized.update(
        {
            "fill_id": ext_id,
            "order_id": order_id,
            "book_id": book_id,
            "instrument_id": instrument_id,
            "side": side,
            "quantity": quantity,
            "fill_price_minor": fill_price_minor,
            "notional_minor": notional_minor,
            "fee_minor": fee_minor,
            "currency": "USD",
            "idempotency_key": idempotency_key,
            "binance_status": raw_status,
            "partial_terminal": is_terminal_cancel_or_expire,
        }
    )
    return ConnectorResult(
        status="settled",
        external_ref=ext_id,
        payload=normalized,
        fee_minor=fee_minor,
        currency="USD",
    )


def _order_meta_from_payload(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    try:
        symbol = _to_binance_symbol(payload)
    except ValueError:
        return None
    raw_side = str(payload.get("side") or "").strip().lower()
    raw_qty = payload.get("quantity")
    try:
        qty = int(raw_qty) if raw_qty is not None else 0
    except (TypeError, ValueError):
        qty = 0
    raw_limit = payload.get("limit_price_minor")
    try:
        limit_minor = int(raw_limit) if raw_limit is not None else None
    except (TypeError, ValueError):
        limit_minor = None
    return {
        "symbol": symbol,
        "order_id": str(payload.get("order_id") or ""),
        "book_id": str(payload.get("book_id") or ""),
        "instrument_id": str(payload.get("instrument_id") or symbol).upper(),
        "side": raw_side,
        "quantity": qty,
        "limit_price_minor": limit_minor,
    }


class BinanceConnector:
    """Secret-less pure protocol Binance Spot/Testnet connector receiving ephemeral MaskedSecret."""

    plugin_name = "binance"

    def __init__(
        self,
        *,
        base_url: str = "https://testnet.binance.vision",
        timeout_seconds: float = 10.0,
        meta_path: Path | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._opener = urllib.request.build_opener(_NoRedirectHandler)
        self._meta_path = meta_path.resolve() if meta_path is not None else None
        self._submitted_meta: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        if self._meta_path is not None and self._meta_path.is_file():
            self._load_persisted_meta()

    def _load_persisted_meta(self) -> None:
        if self._meta_path is None:
            return
        try:
            raw = json.loads(self._meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(k, str) and isinstance(v, dict):
                    self._submitted_meta[k] = dict(v)

    def _persist_meta_locked(self) -> None:
        if self._meta_path is None:
            return
        self._meta_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = self._meta_path.with_name(f".{self._meta_path.name}.tmp.{os.getpid()}")
        encoded = json.dumps(
            self._submitted_meta, sort_keys=True, separators=(",", ":")
        )
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        try:
            os.write(fd, encoded.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self._meta_path)

    def describe_operations(self) -> Sequence[ConnectorOperationSpec]:
        return (
            ConnectorOperationSpec(
                operation="ticker.read",
                hints=ActionHints(read_only=True, idempotent=True, open_world=True),
                input_schema={
                    "type": "object",
                    "properties": {
                        "symbol": {"type": "string"},
                        "instrument_id": {"type": "string"},
                    },
                },
            ),
            ConnectorOperationSpec(
                operation="order.submit",
                hints=ActionHints(open_world=True, idempotent=True),
                input_schema={
                    "type": "object",
                    "properties": {
                        "symbol": {"type": "string"},
                        "instrument_id": {"type": "string"},
                        "book_id": {"type": "string"},
                        "side": {"type": "string"},
                        "quantity": {"type": ["integer", "string"]},
                        "limit_price_minor": {"type": "integer"},
                        "order_id": {"type": "string"},
                    },
                    "required": ["side", "quantity"],
                },
            ),
        )

    def _split_credentials(self, secret: MaskedSecret | None) -> tuple[str, str]:
        if secret is None:
            raise ValueError(
                "Binance signed operation requires MaskedSecret ('api_key:api_secret')"
            )
        raw = secret.reveal_once()
        if ":" not in raw:
            raise ValueError(
                "Binance credential must be formatted as 'api_key:api_secret'"
            )
        api_key, api_secret = raw.split(":", 1)
        return api_key.strip(), api_secret.strip()

    def execute(
        self,
        ctx: VerifiedCallContext,
        operation: str,
        payload: Mapping[str, Any],
        secret: MaskedSecret | None,
        idempotency_key: str,
    ) -> ConnectorResult:
        if operation == "ticker.read":
            symbol = _to_binance_symbol(payload)
            url = f"{self._base_url}/api/v3/ticker/price?{urllib.parse.urlencode({'symbol': symbol})}"
            _assert_host_allowlisted(url, ctx.endpoint_allowlist)
            req = urllib.request.Request(url, method="GET")
            try:
                with self._opener.open(req, timeout=self._timeout_seconds) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                return ConnectorResult(
                    status="settled", external_ref=symbol, payload=body
                )
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                return ConnectorResult(
                    status="outcome_unknown",
                    external_ref=None,
                    payload={},
                    error_code=type(exc).__name__,
                )

        if operation == "order.submit":
            url = f"{self._base_url}/api/v3/order"
            _assert_host_allowlisted(url, ctx.endpoint_allowlist)
            api_key, api_secret = self._split_credentials(secret)
            symbol = _to_binance_symbol(payload)
            order_meta = {
                "symbol": symbol,
                "order_id": str(payload.get("order_id") or ""),
                "book_id": str(payload.get("book_id") or ""),
                "instrument_id": str(payload.get("instrument_id") or symbol).upper(),
                "side": str(payload["side"]).lower(),
                "quantity": int(payload["quantity"]),
                "limit_price_minor": (
                    int(payload["limit_price_minor"])
                    if payload.get("limit_price_minor") is not None
                    else None
                ),
            }
            with self._lock:
                self._submitted_meta[f"{ctx.company_id}:{idempotency_key}"] = order_meta
                self._persist_meta_locked()

            explicit_type = payload.get("order_type")
            limit_price = order_meta["limit_price_minor"]
            raw_max_price = payload.get("max_price_minor")
            max_price_collar = (
                int(raw_max_price)
                if raw_max_price is not None and int(raw_max_price) > 0
                else None
            )
            use_collared_ioc = (
                not explicit_type
                and limit_price is None
                and max_price_collar is not None
                and (
                    order_meta["side"] == "buy" or bool(payload.get("is_short_opening"))
                )
            )
            if explicit_type:
                order_type = str(explicit_type).upper()
            elif limit_price is not None or use_collared_ioc:
                order_type = "LIMIT"
            else:
                order_type = "MARKET"
            params: dict[str, str] = {
                "symbol": symbol,
                "side": str(payload["side"]).upper(),
                "type": order_type,
                "quantity": str(payload["quantity"]),
                "newClientOrderId": idempotency_key[:36],
                "timestamp": str(int(time() * 1000)),
            }
            if order_type == "LIMIT" and limit_price is not None:
                params["timeInForce"] = str(payload.get("time_in_force") or "GTC")
                params["price"] = f"{limit_price / 100:.2f}"
            elif use_collared_ioc and max_price_collar is not None:
                # Cap unpriced market buys/shorts on Binance with an IOC price collar matching admitted headroom.
                params["timeInForce"] = "IOC"
                params["price"] = f"{max_price_collar / 100:.2f}"
            qs = urllib.parse.urlencode(params)
            sig = hmac.new(
                api_secret.encode("utf-8"), qs.encode("utf-8"), hashlib.sha256
            ).hexdigest()
            full_url = f"{url}?{qs}&signature={sig}"
            req = urllib.request.Request(
                full_url,
                headers={"X-MBX-APIKEY": api_key},
                method="POST",
            )
            try:
                with self._opener.open(req, timeout=self._timeout_seconds) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                return _normalize_binance_order_result(
                    body=body,
                    order_meta=order_meta,
                    idempotency_key=idempotency_key,
                )
            except urllib.error.HTTPError as exc:
                status = (
                    "outcome_unknown"
                    if exc.code in (408, 429, 500, 502, 503, 504)
                    else "failed"
                )
                return ConnectorResult(
                    status=status,
                    external_ref=None,
                    payload={
                        "http_status": exc.code,
                        "order_id": order_meta["order_id"],
                        "idempotency_key": idempotency_key,
                    },
                    error_code=f"http_{exc.code}",
                )
            except (urllib.error.URLError, TimeoutError, OSError):
                return ConnectorResult(
                    status="outcome_unknown",
                    external_ref=None,
                    payload={
                        "order_id": order_meta["order_id"],
                        "idempotency_key": idempotency_key,
                    },
                    error_code="transport_ambiguous",
                )

        return ConnectorResult(
            status="failed",
            external_ref=None,
            payload={},
            error_code=f"unsupported_operation:{operation}",
        )

    def reconcile(
        self,
        ctx: VerifiedCallContext,
        idempotency_key: str,
        secret: MaskedSecret | None,
    ) -> ConnectorResult:
        with self._lock:
            order_meta = self._submitted_meta.get(f"{ctx.company_id}:{idempotency_key}")
        if order_meta is None and ctx.reconcile_payload:
            order_meta = _order_meta_from_payload(ctx.reconcile_payload)
        if order_meta is None:
            return ConnectorResult(
                status="outcome_unknown",
                external_ref=None,
                payload={"idempotency_key": idempotency_key},
                error_code="binance_reconcile_requires_symbol",
            )
        url = f"{self._base_url}/api/v3/order"
        _assert_host_allowlisted(url, ctx.endpoint_allowlist)
        api_key, api_secret = self._split_credentials(secret)
        params = {
            "symbol": str(order_meta["symbol"]),
            "origClientOrderId": idempotency_key[:36],
            "timestamp": str(int(time() * 1000)),
        }
        qs = urllib.parse.urlencode(params)
        sig = hmac.new(
            api_secret.encode("utf-8"), qs.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        req = urllib.request.Request(
            f"{url}?{qs}&signature={sig}",
            headers={"X-MBX-APIKEY": api_key},
            method="GET",
        )
        try:
            with self._opener.open(req, timeout=self._timeout_seconds) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            return _normalize_binance_order_result(
                body=body,
                order_meta=order_meta,
                idempotency_key=idempotency_key,
            )
        except urllib.error.HTTPError as exc:
            if exc.code == 400:
                return ConnectorResult(
                    status="failed",
                    external_ref=None,
                    payload={
                        "order_id": order_meta["order_id"],
                        "idempotency_key": idempotency_key,
                        "http_status": exc.code,
                    },
                    error_code="binance_order_not_found",
                )
            return ConnectorResult(
                status="outcome_unknown",
                external_ref=None,
                payload={
                    "order_id": order_meta["order_id"],
                    "idempotency_key": idempotency_key,
                    "http_status": exc.code,
                },
                error_code=f"http_{exc.code}",
            )
        except (urllib.error.URLError, TimeoutError, OSError):
            return ConnectorResult(
                status="outcome_unknown",
                external_ref=None,
                payload={
                    "order_id": order_meta["order_id"],
                    "idempotency_key": idempotency_key,
                },
                error_code="transport_ambiguous",
            )


__all__ = ["BinanceConnector"]
