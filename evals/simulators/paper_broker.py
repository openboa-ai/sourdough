"""Standalone external Paper Execution Broker HTTP + Signed Webhook Simulator.

Strictly external to `src/sourdough/` (zero `sourdough` imports). Models an external
paper-only execution service reachable ONLY by Plane 1 (`ConnectorService`) over HTTP
with Bearer authentication and `standard_webhooks` HMAC-SHA256 `financial.settled` callbacks.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import json
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse

_REF_PRICES_MINOR: dict[str, int] = {
    "AAPL": 150_000_000,  # $150.00 (minor_exponent = 6)
    "MSFT": 400_000_000,  # $400.00
    "SPY": 500_000_000,  # $500.00
}
_DEFAULT_PRICE_MINOR = 100_000_000
_COMMISSION_FEE_MINOR = 1_000_000  # $1.00 flat paper execution commission


@dataclass
class PaperBrokerState:
    """In-memory deterministic paper-execution ledger and idempotent order book."""

    bearer_token: str
    webhook_url: str = ""
    webhook_secret: str = ""
    starting_cash_minor: int = 10_000_000_000  # $10,000.00 paper cash
    cash_minor: int = 10_000_000_000
    positions: dict[str, int] = field(default_factory=dict)
    orders_by_idem: dict[str, dict[str, Any]] = field(default_factory=dict)
    fills: list[dict[str, Any]] = field(default_factory=list)
    webhook_deliveries: list[dict[str, Any]] = field(default_factory=list)
    fail_response_once_keys: set[str] = field(default_factory=set)
    hold_response_gates: dict[str, tuple[threading.Event, threading.Event]] = field(
        default_factory=dict
    )
    seq: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def place_order(self, body: dict[str, Any], idempotency_key: str) -> tuple[int, dict[str, Any]]:
        symbol = str(body.get("symbol") or "").strip().upper()
        side = str(body.get("side") or "").strip().lower()
        qty_raw = body.get("qty")
        if (
            not symbol
            or side not in {"buy", "sell"}
            or not isinstance(qty_raw, int)
            or qty_raw <= 0
        ):
            return 400, {
                "error": "Requires valid symbol, side ('buy'|'sell'), and positive int qty."
            }

        with self.lock:
            if idempotency_key and idempotency_key in self.orders_by_idem:
                return 200, dict(self.orders_by_idem[idempotency_key])

            self.seq += 1
            price_minor = _REF_PRICES_MINOR.get(symbol, _DEFAULT_PRICE_MINOR)
            notional = price_minor * qty_raw
            fee_minor = _COMMISSION_FEE_MINOR
            if side == "buy":
                self.cash_minor -= notional + fee_minor
                self.positions[symbol] = self.positions.get(symbol, 0) + qty_raw
            else:
                self.cash_minor += notional - fee_minor
                self.positions[symbol] = self.positions.get(symbol, 0) - qty_raw

            now_ns = time.time_ns()
            order_id = f"pord_{self.seq:04d}"
            external_ref = f"fill_{self.seq:04d}"
            fill = {
                "order_id": order_id,
                "external_ref": external_ref,
                "environment": "paper",
                "status": "filled",
                "symbol": symbol,
                "side": side,
                "qty": qty_raw,
                "fill_price_minor": price_minor,
                "notional_minor": notional,
                "fee_minor": fee_minor,
                "currency": "USD",
                "minor_exponent": 6,
                "settled_at_ns": now_ns,
                "idempotency_key": idempotency_key,
            }
            self.fills.append(fill)
            if idempotency_key:
                self.orders_by_idem[idempotency_key] = fill
            drop_response = idempotency_key in self.fail_response_once_keys
            if drop_response:
                self.fail_response_once_keys.discard(idempotency_key)
            hold_gate = self.hold_response_gates.pop(idempotency_key, None)

        if self.webhook_url and self.webhook_secret:
            self._deliver_settlement_webhook_async(fill)
        if hold_gate is not None:
            committed_ev, release_ev = hold_gate
            committed_ev.set()
            release_ev.wait(timeout=15.0)
        if drop_response:
            return 504, {
                "error": "gateway_timeout_after_commit",
                "idempotency_key": idempotency_key,
            }
        return 201, fill

    def _deliver_settlement_webhook_async(self, fill: dict[str, Any]) -> None:
        thread = threading.Thread(target=self._send_signed_webhook, args=(fill,), daemon=True)
        thread.start()

    def _send_signed_webhook(self, fill: dict[str, Any]) -> None:
        payload = {
            "id": fill["external_ref"],
            "type": "financial.settled",
            "idempotency_key": f"wh-{fill['external_ref']}",
            "external_ref": fill["external_ref"],
            "order_id": fill["order_id"],
            "kind": "fee",
            "currency": fill["currency"],
            "minor_exponent": fill["minor_exponent"],
            "amount_minor": fill["fee_minor"],
            "settled_at_ns": fill["settled_at_ns"],
            "summary": (
                f"Paper {fill['side'].upper()} {fill['qty']} {fill['symbol']} commission fee"
            ),
        }
        raw_body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        wid = f"msg_{fill['external_ref']}"
        ts = str(int(time.time()))
        key_bytes = (
            base64.b64decode(self.webhook_secret.removeprefix("whsec_"))
            if self.webhook_secret.startswith("whsec_")
            else self.webhook_secret.encode("utf-8")
        )
        sig_bytes = hmac.new(key_bytes, f"{wid}.{ts}.".encode() + raw_body, hashlib.sha256).digest()
        sig_b64 = base64.b64encode(sig_bytes).decode("ascii")
        req = urllib.request.Request(
            self.webhook_url,
            data=raw_body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "webhook-id": wid,
                "webhook-timestamp": ts,
                "webhook-signature": f"v1,{sig_b64}",
            },
        )
        status = 0
        detail = ""
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                status = int(resp.status)
                detail = resp.read().decode("utf-8", errors="replace")[:200]
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            detail = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception as exc:
            detail = str(exc)
        with self.lock:
            self.webhook_deliveries.append(
                {"external_ref": fill["external_ref"], "status": status, "detail": detail}
            )


class _PaperBrokerHandler(http.server.BaseHTTPRequestHandler):
    state: PaperBrokerState

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except BrokenPipeError, ConnectionResetError:
            return

    def _check_auth(self) -> bool:
        expected = f"Bearer {self.state.bearer_token}"
        if self.headers.get("Authorization") != expected:
            self._send_json(401, {"error": "unauthorized"})
            return False
        return True

    def do_GET(self) -> None:
        if self.path == "/health":
            self._send_json(200, {"ok": True, "environment": "paper"})
            return
        if not self._check_auth():
            return
        if self.path == "/v1/account":
            with self.state.lock:
                self._send_json(
                    200,
                    {
                        "environment": "paper",
                        "currency": "USD",
                        "minor_exponent": 6,
                        "cash_minor": self.state.cash_minor,
                        "positions": dict(self.state.positions),
                    },
                )
            return
        if self.path == "/v1/fills":
            with self.state.lock:
                self._send_json(
                    200,
                    {
                        "environment": "paper",
                        "fills": list(self.state.fills),
                        "webhook_deliveries": list(self.state.webhook_deliveries),
                    },
                )
            return
        parsed_url = urlparse(self.path)
        if parsed_url.path == "/v1/reconcile":
            key = (parse_qs(parsed_url.query).get("idempotency_key") or [""])[0]
            with self.state.lock:
                found = self.state.orders_by_idem.get(key)
            if found is None:
                self._send_json(404, {"status": "not_found", "idempotency_key": key})
                return
            self._send_json(200, {**found, "status": "succeeded"})
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        if not self._check_auth():
            return
        if self.path != "/v1/orders":
            self._send_json(404, {"error": "not_found"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except UnicodeDecodeError, json.JSONDecodeError:
            self._send_json(400, {"error": "invalid_json"})
            return
        if not isinstance(parsed, dict):
            self._send_json(400, {"error": "body_must_be_object"})
            return
        idem = self.headers.get("Idempotency-Key", "")
        status, result = self.state.place_order(parsed, idem)
        self._send_json(status, result)

    def log_message(self, format: str, *args: Any) -> None:
        del format, args


def build_paper_broker_server(
    host: str, port: int, state: PaperBrokerState
) -> http.server.ThreadingHTTPServer:
    """Create a ThreadingHTTPServer serving the external paper broker API."""
    handler_cls = type("_BoundPaperBrokerHandler", (_PaperBrokerHandler,), {"state": state})
    return http.server.ThreadingHTTPServer((host, port), handler_cls)


def main() -> int:
    host = os.environ.get("PAPER_BROKER_HOST", "0.0.0.0")
    port = int(os.environ.get("PAPER_BROKER_PORT", "9000"))
    token = os.environ.get("PAPER_BROKER_TOKEN", "paper-broker-dev-token")
    wh_url = os.environ.get("PAPER_BROKER_WEBHOOK_URL", "")
    wh_secret = os.environ.get("PAPER_BROKER_WEBHOOK_SECRET", "")
    state = PaperBrokerState(
        bearer_token=token,
        webhook_url=wh_url,
        webhook_secret=wh_secret,
    )
    server = build_paper_broker_server(host, port, state)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
