"""Secret-less Binance REST Connector (zero Vault ownership, zero redirects/POST retries)."""

from __future__ import annotations

import hashlib
import hmac
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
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


class BinanceConnector:
    """Secret-less pure protocol Binance Spot/Testnet connector receiving ephemeral MaskedSecret."""

    plugin_name = "binance"

    def __init__(
        self,
        *,
        base_url: str = "https://testnet.binance.vision",
        timeout_seconds: float = 10.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._opener = urllib.request.build_opener(_NoRedirectHandler)

    def describe_operations(self) -> Sequence[ConnectorOperationSpec]:
        return (
            ConnectorOperationSpec(
                operation="ticker.read",
                hints=ActionHints(read_only=True, idempotent=True, open_world=True),
                input_schema={
                    "type": "object",
                    "properties": {"symbol": {"type": "string"}},
                    "required": ["symbol"],
                },
            ),
            ConnectorOperationSpec(
                operation="order.submit",
                hints=ActionHints(open_world=True, idempotent=True),
                input_schema={
                    "type": "object",
                    "properties": {
                        "symbol": {"type": "string"},
                        "side": {"type": "string"},
                        "quantity": {"type": "string"},
                        "order_id": {"type": "string"},
                    },
                    "required": ["symbol", "side", "quantity"],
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
            symbol = str(payload["symbol"]).upper()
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
            params = {
                "symbol": str(payload["symbol"]).upper(),
                "side": str(payload["side"]).upper(),
                "type": str(payload.get("order_type") or "MARKET").upper(),
                "quantity": str(payload["quantity"]),
                "newClientOrderId": idempotency_key[:36],
                "timestamp": str(int(time() * 1000)),
            }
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
                return ConnectorResult(
                    status="settled",
                    external_ref=str(body.get("orderId") or idempotency_key),
                    payload=body,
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
                    payload={"http_status": exc.code},
                    error_code=f"http_{exc.code}",
                )
            except (urllib.error.URLError, TimeoutError, OSError):
                return ConnectorResult(
                    status="outcome_unknown",
                    external_ref=None,
                    payload={},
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
        _ = (ctx, idempotency_key, secret)
        return ConnectorResult(
            status="outcome_unknown",
            external_ref=None,
            payload={},
            error_code="binance_reconcile_requires_symbol",
        )


__all__ = ["BinanceConnector"]
