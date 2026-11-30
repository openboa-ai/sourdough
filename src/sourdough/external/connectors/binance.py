"""Secret-less Binance REST Connector (zero Vault ownership, zero redirects/POST retries)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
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

QTY_SCALE = 100_000_000
_QTY_SCALE_DEC = Decimal(QTY_SCALE)
_MINOR_SCALE_DEC = Decimal(100)
_USD_QUOTE_ASSETS = frozenset({"USD", "USDT", "USDC", "FDUSD", "BUSD", "TUSD"})
_KNOWN_QUOTES = (
    "USDT",
    "USDC",
    "FDUSD",
    "BUSD",
    "TUSD",
    "USD",
    "BTC",
    "ETH",
    "BNB",
)
_BINANCE_ORDER_NOT_FOUND_CODE = -2013
_BINANCE_CLIENT_ORDER_ID_RE = re.compile(r"^[.A-Z:/a-z0-9_-]{1,36}$")
AssetUsdPriceLookup = Callable[[str], Decimal | None]


def _binance_client_order_id(idempotency_key: str) -> str:
    """Derive a collision-free Binance clientOrderId (<=36 valid chars) from the complete idempotency_key."""
    clean = (idempotency_key or "").strip()
    if (
        clean
        and not clean.startswith("sd_")
        and _BINANCE_CLIENT_ORDER_ID_RE.fullmatch(clean) is not None
    ):
        return clean
    digest = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:33]
    return f"sd_{digest}"


def _parse_decimal(raw: Any) -> Decimal:
    if raw is None or raw == "":
        return Decimal("0")
    try:
        dec = raw if isinstance(raw, Decimal) else Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return Decimal("0")
    return dec if dec.is_finite() else Decimal("0")


def _decimal_to_scaled(dec: Decimal, scale: Decimal = _QTY_SCALE_DEC) -> int:
    if dec <= 0:
        return 0
    return int((dec * scale).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _split_base_quote(instrument_id: str, symbol: str) -> tuple[str, str]:
    clean_inst = (instrument_id or "").strip().upper()
    for sep in ("-", "/", "_"):
        if sep in clean_inst:
            base, quote = clean_inst.split(sep, 1)
            if base and quote:
                return (base, quote)
    clean_sym = (symbol or clean_inst).strip().upper()
    for q in _KNOWN_QUOTES:
        if clean_sym.endswith(q) and len(clean_sym) > len(q):
            return (clean_sym[: -len(q)], q)
    return (clean_sym, "")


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
    connector_id: str = "",
    environment: str = "",
    asset_price_lookup: AssetUsdPriceLookup | None = None,
) -> ConnectorResult:
    raw_status = str(body.get("status") or "FILLED").upper()
    order_id = str(order_meta.get("order_id") or "")
    book_id = str(order_meta.get("book_id") or "")
    symbol = str(body.get("symbol") or order_meta.get("symbol") or "").upper()
    instrument_id = str(order_meta.get("instrument_id") or symbol).upper()
    side = str(body.get("side") or order_meta.get("side") or "").lower()
    executed_qty_dec = _parse_decimal(body.get("executedQty"))
    executed_qty_scaled = _decimal_to_scaled(executed_qty_dec)
    is_terminal_cancel_or_expire = raw_status in (
        "REJECTED",
        "EXPIRED",
        "CANCELED",
        "EXPIRED_IN_MATCH",
    )

    if is_terminal_cancel_or_expire and executed_qty_scaled <= 0:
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
        # Terminal CANCELED/EXPIRED order with nonzero executedQty: settle ONLY the exact executed portion.
        gross_qty_scaled = executed_qty_scaled
    else:
        gross_qty_scaled = executed_qty_scaled
        if gross_qty_scaled <= 0:
            gross_qty_scaled = _decimal_to_scaled(
                _parse_decimal(body.get("origQty") or order_meta.get("quantity"))
            )
        if gross_qty_scaled <= 0:
            return ConnectorResult(
                status="outcome_unknown",
                external_ref=str(body.get("orderId") or "") or None,
                payload={"order_id": order_id, "idempotency_key": idempotency_key},
                error_code="binance_zero_executed_qty",
            )

    gross_qty_dec = Decimal(gross_qty_scaled) / _QTY_SCALE_DEC
    cumm_quote_dec = _parse_decimal(body.get("cummulativeQuoteQty"))
    fills = body.get("fills") if isinstance(body.get("fills"), list) else []

    if cumm_quote_dec > 0:
        gross_notional_minor = max(
            1,
            int(
                (cumm_quote_dec * _MINOR_SCALE_DEC).quantize(
                    Decimal("1"), rounding=ROUND_HALF_UP
                )
            ),
        )
        fill_price_minor = max(
            1,
            int(
                ((cumm_quote_dec / gross_qty_dec) * _MINOR_SCALE_DEC).quantize(
                    Decimal("1"), rounding=ROUND_HALF_UP
                )
            ),
        )
    elif _parse_decimal(body.get("price")) > 0:
        price_dec = _parse_decimal(body.get("price"))
        fill_price_minor = max(
            1,
            int(
                (price_dec * _MINOR_SCALE_DEC).quantize(
                    Decimal("1"), rounding=ROUND_HALF_UP
                )
            ),
        )
        gross_notional_minor = max(
            1,
            int(
                (price_dec * gross_qty_dec * _MINOR_SCALE_DEC).quantize(
                    Decimal("1"), rounding=ROUND_HALF_UP
                )
            ),
        )
    elif (
        fills
        and isinstance(fills[0], Mapping)
        and _parse_decimal(fills[0].get("price")) > 0
    ):
        price_dec = _parse_decimal(fills[0].get("price"))
        fill_price_minor = max(
            1,
            int(
                (price_dec * _MINOR_SCALE_DEC).quantize(
                    Decimal("1"), rounding=ROUND_HALF_UP
                )
            ),
        )
        gross_notional_minor = max(
            1,
            int(
                (price_dec * gross_qty_dec * _MINOR_SCALE_DEC).quantize(
                    Decimal("1"), rounding=ROUND_HALF_UP
                )
            ),
        )
    elif order_meta.get("limit_price_minor") is not None:
        fill_price_minor = max(1, int(order_meta["limit_price_minor"]))
        gross_notional_minor = max(
            1,
            int(
                (
                    Decimal(fill_price_minor)
                    * Decimal(gross_qty_scaled)
                    / _QTY_SCALE_DEC
                ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            ),
        )
    else:
        return ConnectorResult(
            status="outcome_unknown",
            external_ref=str(body.get("orderId") or "") or None,
            payload={"order_id": order_id, "idempotency_key": idempotency_key},
            error_code="binance_missing_fill_price",
        )

    # Asset-aware commission accounting: respect commissionAsset (quote/USD, base asset, or third-party asset like BNB).
    base_asset, quote_asset = _split_base_quote(instrument_id, symbol)
    book_currency = str(order_meta.get("book_currency") or "USD").strip().upper()
    if (book_currency == "USD" and quote_asset not in _USD_QUOTE_ASSETS) or (
        book_currency != "USD" and quote_asset != book_currency
    ):
        return ConnectorResult(
            status="failed",
            external_ref=str(body.get("orderId") or "") or None,
            payload={
                "order_id": order_id,
                "idempotency_key": idempotency_key,
                "quote_asset": quote_asset,
                "book_currency": book_currency,
            },
            error_code="quote_currency_mismatch",
        )
    quote_fee_dec = Decimal("0")
    base_fee_scaled = 0
    third_party_fees: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    commission_breakdown: list[dict[str, Any]] = []
    for fill in fills:
        if not isinstance(fill, Mapping):
            continue
        comm_dec = _parse_decimal(fill.get("commission"))
        if comm_dec <= 0:
            continue
        comm_asset = (
            str(fill.get("commissionAsset") or quote_asset or "USD").strip().upper()
        )
        comm_scaled = _decimal_to_scaled(comm_dec)
        entry: dict[str, Any] = {
            "asset": comm_asset,
            "amount": format(comm_dec.normalize(), "f"),
            "amount_scaled": comm_scaled,
        }
        if comm_asset == quote_asset or comm_asset in _USD_QUOTE_ASSETS:
            quote_fee_dec += comm_dec
            entry["category"] = "quote"
        elif base_asset and comm_asset == base_asset:
            base_fee_scaled += comm_scaled
            entry["category"] = "base"
        else:
            third_party_fees[comm_asset] += comm_dec
            entry["category"] = "external_asset"
        commission_breakdown.append(entry)

    quote_fee_minor = (
        int(
            (quote_fee_dec * _MINOR_SCALE_DEC).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        if quote_fee_dec > 0
        else 0
    )

    net_qty_scaled = gross_qty_scaled
    notional_minor = gross_notional_minor
    fee_minor = quote_fee_minor
    external_fee_assets: list[dict[str, Any]] = []

    if base_fee_scaled > 0:
        # Valuation of base-asset commission in USD minor units at fill price.
        base_fee_minor = max(
            1,
            int(
                (
                    Decimal(gross_notional_minor)
                    * Decimal(base_fee_scaled)
                    / Decimal(gross_qty_scaled)
                ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            ),
        )
        if side == "buy":
            # On BUY, Binance deducts base-asset commission directly from the received inventory:
            # cash paid stays gross_notional_minor (+ quote_fee_minor), inventory receives net_qty_scaled
            # valued at gross_notional_minor - base_fee_minor, and base_fee_minor is recorded as fee expense.
            if base_fee_scaled >= gross_qty_scaled:
                return ConnectorResult(
                    status="outcome_unknown",
                    external_ref=str(body.get("orderId") or "") or None,
                    payload={"order_id": order_id, "idempotency_key": idempotency_key},
                    error_code="binance_commission_exceeds_fill",
                )
            net_qty_scaled = gross_qty_scaled - base_fee_scaled
            capped_base_fee = min(base_fee_minor, max(0, gross_notional_minor - 1))
            notional_minor = gross_notional_minor - capped_base_fee
            fee_minor = quote_fee_minor + capped_base_fee
        else:
            # On SELL, base-asset commission reduces base asset separately from quote cash proceeds.
            external_fee_assets.append(
                {
                    "asset": base_asset,
                    "amount": format(
                        (Decimal(base_fee_scaled) / _QTY_SCALE_DEC).normalize(), "f"
                    ),
                    "amount_scaled": base_fee_scaled,
                    "usd_minor": base_fee_minor,
                }
            )

    for ext_asset, ext_dec in sorted(third_party_fees.items()):
        usd_minor: int | None = None
        if asset_price_lookup is not None:
            px = asset_price_lookup(ext_asset)
            if px is not None and px > 0:
                usd_minor = max(
                    1,
                    int(
                        (ext_dec * px * _MINOR_SCALE_DEC).quantize(
                            Decimal("1"), rounding=ROUND_HALF_UP
                        )
                    ),
                )
        external_fee_assets.append(
            {
                "asset": ext_asset,
                "amount": format(ext_dec.normalize(), "f"),
                "amount_scaled": _decimal_to_scaled(ext_dec),
                "usd_minor": usd_minor,
            }
        )

    raw_order_id = str(body.get("orderId") or "").strip()
    scope_parts = [
        part
        for part in (
            "binance",
            connector_id.strip(),
            environment.strip(),
            symbol.strip().upper(),
        )
        if part
    ]
    ext_id = f"{':'.join(scope_parts)}:{raw_order_id or idempotency_key}"
    normalized: dict[str, Any] = dict(body)
    normalized.update(
        {
            "fill_id": ext_id,
            "venue_order_id": raw_order_id or None,
            "order_id": order_id,
            "book_id": book_id,
            "instrument_id": instrument_id,
            "side": side,
            "quantity": net_qty_scaled // QTY_SCALE,
            "quantity_scaled": net_qty_scaled,
            "quantity_scale": QTY_SCALE,
            "gross_quantity_scaled": gross_qty_scaled,
            "fill_price_minor": fill_price_minor,
            "notional_minor": notional_minor,
            "fee_minor": fee_minor,
            "currency": book_currency,
            "idempotency_key": idempotency_key,
            "binance_status": raw_status,
            "partial_terminal": is_terminal_cancel_or_expire,
            "commission_breakdown": commission_breakdown,
            "external_fee_assets": external_fee_assets,
        }
    )
    return ConnectorResult(
        status="settled",
        external_ref=ext_id,
        payload=normalized,
        fee_minor=fee_minor,
        currency=book_currency,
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
        "book_currency": str(payload.get("book_currency") or "USD").strip().upper(),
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
        asset_price_lookup: AssetUsdPriceLookup | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._opener = urllib.request.build_opener(_NoRedirectHandler)
        self._meta_path = meta_path.resolve() if meta_path is not None else None
        self._asset_price_lookup = asset_price_lookup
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
            book_currency = str(payload.get("book_currency") or "USD").strip().upper()
            _base_a, quote_a = _split_base_quote(
                str(payload.get("instrument_id") or symbol).upper(), symbol
            )
            if (book_currency == "USD" and quote_a not in _USD_QUOTE_ASSETS) or (
                book_currency != "USD" and quote_a != book_currency
            ):
                return ConnectorResult(
                    status="failed",
                    external_ref=None,
                    payload={
                        "order_id": str(payload.get("order_id") or ""),
                        "idempotency_key": idempotency_key,
                        "quote_asset": quote_a,
                        "book_currency": book_currency,
                    },
                    error_code="quote_currency_mismatch",
                )
            order_meta = {
                "symbol": symbol,
                "order_id": str(payload.get("order_id") or ""),
                "book_id": str(payload.get("book_id") or ""),
                "instrument_id": str(payload.get("instrument_id") or symbol).upper(),
                "book_currency": book_currency,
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

            if order_meta["side"] == "sell" and bool(payload.get("is_short_opening")):
                # Binance Spot SELL orders only set a minimum price floor (never a maximum short-notional cap).
                return ConnectorResult(
                    status="failed",
                    external_ref=None,
                    payload={
                        "order_id": order_meta["order_id"],
                        "idempotency_key": idempotency_key,
                    },
                    error_code="binance_spot_short_not_capped",
                )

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
                "newClientOrderId": _binance_client_order_id(idempotency_key),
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
                    connector_id=ctx.connector_id,
                    environment=ctx.environment,
                    asset_price_lookup=self._asset_price_lookup,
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

    def _fetch_order_trades(
        self,
        *,
        ctx: VerifiedCallContext,
        symbol: str,
        order_id: Any,
        api_key: str,
        api_secret: str,
    ) -> list[dict[str, Any]] | None:
        """Fetch executed trade fills & commissions from GET /api/v3/myTrades for a reconciled order."""
        trades_url = f"{self._base_url}/api/v3/myTrades"
        _assert_host_allowlisted(trades_url, ctx.endpoint_allowlist)
        t_params = {
            "symbol": symbol,
            "orderId": str(order_id),
            "timestamp": str(int(time() * 1000)),
        }
        t_qs = urllib.parse.urlencode(t_params)
        t_sig = hmac.new(
            api_secret.encode("utf-8"), t_qs.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        t_req = urllib.request.Request(
            f"{trades_url}?{t_qs}&signature={t_sig}",
            headers={"X-MBX-APIKEY": api_key},
            method="GET",
        )
        try:
            with self._opener.open(t_req, timeout=self._timeout_seconds) as resp:
                raw_trades = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None
        if not isinstance(raw_trades, list):
            return None
        fills: list[dict[str, Any]] = []
        for tr in raw_trades:
            if not isinstance(tr, Mapping):
                continue
            fills.append(
                {
                    "price": tr.get("price"),
                    "qty": tr.get("qty"),
                    "commission": tr.get("commission"),
                    "commissionAsset": tr.get("commissionAsset"),
                }
            )
        return fills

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
            "origClientOrderId": _binance_client_order_id(idempotency_key),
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
            if isinstance(body, dict):
                raw_status = str(body.get("status") or "FILLED").upper()
                executed_scaled = _decimal_to_scaled(
                    _parse_decimal(body.get("executedQty"))
                )
                has_fills = isinstance(body.get("fills"), list) and bool(body["fills"])
                is_terminal_with_exec = (
                    raw_status not in ("NEW", "PENDING_NEW", "PARTIALLY_FILLED")
                    and executed_scaled > 0
                )
                if (
                    is_terminal_with_exec
                    and not has_fills
                    and body.get("orderId") is not None
                ):
                    # GET /api/v3/order omits fills/commissions; fetch execution trades before settling.
                    fetched_fills = self._fetch_order_trades(
                        ctx=ctx,
                        symbol=str(body.get("symbol") or order_meta["symbol"]),
                        order_id=body["orderId"],
                        api_key=api_key,
                        api_secret=api_secret,
                    )
                    if not fetched_fills:
                        return ConnectorResult(
                            status="outcome_unknown",
                            external_ref=str(body.get("orderId") or "") or None,
                            payload={
                                "order_id": order_meta["order_id"],
                                "idempotency_key": idempotency_key,
                            },
                            error_code="binance_reconcile_trades_unavailable",
                        )
                    body = dict(body)
                    body["fills"] = fetched_fills
            return _normalize_binance_order_result(
                body=body,
                order_meta=order_meta,
                idempotency_key=idempotency_key,
                connector_id=ctx.connector_id,
                environment=ctx.environment,
                asset_price_lookup=self._asset_price_lookup,
            )
        except urllib.error.HTTPError as exc:
            binance_code: int | None = None
            try:
                raw_err = exc.read().decode("utf-8", errors="replace")
                parsed_err = json.loads(raw_err)
                if isinstance(parsed_err, dict) and isinstance(
                    parsed_err.get("code"), int
                ):
                    binance_code = int(parsed_err["code"])
            except (OSError, ValueError, json.JSONDecodeError):
                binance_code = None

            # Only Binance code -2013 ("Order does not exist") confirms non-execution.
            # All other 4xx errors (e.g. -1021 timestamp drift, -1022 bad signature) are lookup
            # failures and MUST stay outcome_unknown so reconciliation retries safely.
            if exc.code in (400, 404) and binance_code == _BINANCE_ORDER_NOT_FOUND_CODE:
                return ConnectorResult(
                    status="failed",
                    external_ref=None,
                    payload={
                        "order_id": order_meta["order_id"],
                        "idempotency_key": idempotency_key,
                        "http_status": exc.code,
                        "binance_error_code": binance_code,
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
                    "binance_error_code": binance_code,
                },
                error_code=(
                    f"binance_http_{exc.code}_code_{binance_code}"
                    if binance_code is not None
                    else f"http_{exc.code}"
                ),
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
