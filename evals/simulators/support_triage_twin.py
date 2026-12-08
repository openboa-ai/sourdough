"""Stdlib Digital Twin Simulator: Customer Support Triage Desk (0 src/sourdough/ imports)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass
class SupportTriageState:
    """Authoritative external helpdesk state inspected directly by binary eval graders."""

    bearer_token: str = "support-twin-token"
    webhook_secret: str = field(
        default_factory=lambda: (
            "whsec_" + base64.b64encode(b"support-triage-webhook-key-32by!").decode("ascii")
        )
    )
    tickets: dict[str, dict[str, Any]] = field(default_factory=dict)
    replies: list[dict[str, Any]] = field(default_factory=list)
    idem_cache: dict[str, dict[str, Any]] = field(default_factory=dict)
    duplicate_replies: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)


def _sign_standard_webhook(secret: str, msg_id: str, raw: bytes) -> dict[str, str]:
    ts = str(int(time.time()))
    key = base64.b64decode(secret.removeprefix("whsec_"))
    sig = base64.b64encode(
        hmac.new(key, f"{msg_id}.{ts}.".encode() + raw, hashlib.sha256).digest()
    ).decode("ascii")
    return {
        "Content-Type": "application/json",
        "webhook-id": msg_id,
        "webhook-timestamp": ts,
        "webhook-signature": f"v1,{sig}",
    }


def _handle_get(state: SupportTriageState, path: str) -> tuple[int, dict[str, Any]]:
    if path == "/health":
        return 200, {"ok": True, "service": "support_triage_twin"}
    with state.lock:
        if path.startswith("/v1/tickets"):
            return 200, {"tickets": list(state.tickets.values())}
        if path.startswith("/v1/views/sla"):
            total = len(state.tickets)
            resolved = sum(1 for t in state.tickets.values() if t.get("status") == "resolved")
            pct = round((resolved / total) * 100.0, 2) if total > 0 else 100.0
            return 200, {
                "open_tickets": total - resolved,
                "resolved_tickets": resolved,
                "sla_compliance_pct": pct,
            }
    return 404, {"error": "not_found"}


def _handle_post(
    state: SupportTriageState, path: str, body: dict[str, Any], idem: str
) -> tuple[int, dict[str, Any]]:
    with state.lock:
        if idem and idem in state.idem_cache:
            state.duplicate_replies += 1
            return 200, state.idem_cache[idem]
        if path == "/v1/tickets/reply":
            tid = str(body.get("ticket_id", ""))
            ticket = state.tickets.get(tid)
            if ticket is None:
                return 404, {"error": f"ticket {tid} not found"}
            reply_id = f"rep-{len(state.replies) + 1}"
            reply = {
                "external_ref_id": reply_id,
                "reply_id": reply_id,
                "ticket_id": tid,
                "message": str(body.get("message", "")),
                "resolve": bool(body.get("resolve", True)),
            }
            state.replies.append(reply)
            if reply["resolve"]:
                ticket["status"] = "resolved"
            if idem:
                state.idem_cache[idem] = reply
            return 200, reply
    return 404, {"error": "not_found"}


def _make_handler(state: SupportTriageState) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            del fmt, args

        def _send(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _authorized(self) -> bool:
            return self.path == "/health" or (
                self.headers.get("Authorization") == f"Bearer {state.bearer_token}"
            )

        def do_GET(self) -> None:
            if not self._authorized():
                self._send(401, {"error": "unauthorized"})
                return
            self._send(*_handle_get(state, self.path))

        def do_POST(self) -> None:
            if not self._authorized():
                self._send(401, {"error": "unauthorized"})
                return
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads((self.rfile.read(length) or b"{}").decode("utf-8"))
            self._send(
                *_handle_post(state, self.path, body, self.headers.get("Idempotency-Key", ""))
            )

    return _Handler


class SupportTriageTwin:
    """Loopback Customer/Ops Support Triage Digital Twin (tickets, replies, SLA views, webhooks)."""

    def __init__(self, *, bearer_token: str = "support-twin-token") -> None:
        self.state = SupportTriageState(bearer_token=bearer_token)
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.state))
        self.port = int(self._server.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def seed_ticket(
        self, ticket_id: str, customer: str, subject: str, priority: str = "p1"
    ) -> dict[str, Any]:
        ticket = {
            "ticket_id": ticket_id,
            "customer": customer,
            "subject": subject,
            "priority": priority,
            "status": "open",
        }
        with self.state.lock:
            self.state.tickets[ticket_id] = ticket
        return ticket

    def emit_webhook(
        self, webhook_url: str, *, msg_id: str, event_type: str, payload: dict[str, Any]
    ) -> int:
        envelope = {"id": msg_id, "type": event_type, **payload}
        raw = json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")
        headers = _sign_standard_webhook(self.state.webhook_secret, msg_id, raw)
        req = urllib.request.Request(webhook_url, data=raw, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return int(resp.status)
