"""Stdlib Digital Twin Simulator: Software Engineering Code Forge (0 src/sourdough/ imports)."""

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
class CodeForgeState:
    """Authoritative external forge state inspected directly by binary eval graders."""

    bearer_token: str = "forge-twin-token"
    webhook_secret: str = field(
        default_factory=lambda: (
            "whsec_" + base64.b64encode(b"code-forge-twin-webhook-key-32b!").decode("ascii")
        )
    )
    issues: dict[str, dict[str, Any]] = field(default_factory=dict)
    prs: dict[str, dict[str, Any]] = field(default_factory=dict)
    idem_cache: dict[str, dict[str, Any]] = field(default_factory=dict)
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


def _handle_get(state: CodeForgeState, path: str) -> tuple[int, dict[str, Any]]:
    if path == "/health":
        return 200, {"ok": True, "service": "code_forge_twin"}
    with state.lock:
        if path.startswith("/v1/issues"):
            return 200, {"issues": list(state.issues.values())}
        if path.startswith("/v1/views/summary"):
            open_issues = sum(1 for i in state.issues.values() if i.get("status") != "closed")
            return 200, {
                "open_issues": open_issues,
                "closed_issues": len(state.issues) - open_issues,
                "pull_requests": len(state.prs),
                "ci_pass_rate": 1.0,
            }
    return 404, {"error": "not_found"}


def _handle_post(
    state: CodeForgeState, path: str, body: dict[str, Any], idem: str
) -> tuple[int, dict[str, Any]]:
    with state.lock:
        if idem and idem in state.idem_cache:
            return 200, state.idem_cache[idem]
        if path == "/v1/prs":
            pr_id = f"pr-{len(state.prs) + 1}"
            rec = {
                "external_ref_id": pr_id,
                "pr_id": pr_id,
                "issue_id": body.get("issue_id", ""),
                "branch": body.get("branch", ""),
                "title": body.get("title", ""),
                "status": "merged",
                "ci_status": "passed",
            }
            state.prs[pr_id] = rec
            if idem:
                state.idem_cache[idem] = rec
            return 200, rec
        if path == "/v1/issues/close":
            iid = str(body.get("issue_id", ""))
            issue = state.issues.get(iid)
            if issue is None:
                return 404, {"error": f"issue {iid} not found"}
            issue["status"] = "closed"
            issue["resolved_by_pr"] = body.get("pr_id", "")
            rec = {"external_ref_id": f"close-{iid}", "issue": dict(issue)}
            if idem:
                state.idem_cache[idem] = rec
            return 200, rec
    return 404, {"error": "not_found"}


def _make_handler(state: CodeForgeState) -> type[BaseHTTPRequestHandler]:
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


class CodeForgeTwin:
    """Loopback Software Engineering Forge Digital Twin (issues, PRs, views, signed webhooks)."""

    def __init__(self, *, bearer_token: str = "forge-twin-token") -> None:
        self.state = CodeForgeState(bearer_token=bearer_token)
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.state))
        self.port = int(self._server.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def seed_issue(self, issue_id: str, title: str, severity: str = "high") -> dict[str, Any]:
        issue = {
            "issue_id": issue_id,
            "title": title,
            "severity": severity,
            "status": "open",
        }
        with self.state.lock:
            self.state.issues[issue_id] = issue
        return issue

    def emit_webhook(
        self, webhook_url: str, *, msg_id: str, event_type: str, payload: dict[str, Any]
    ) -> int:
        envelope = {"id": msg_id, "type": event_type, **payload}
        raw = json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")
        headers = _sign_standard_webhook(self.state.webhook_secret, msg_id, raw)
        req = urllib.request.Request(webhook_url, data=raw, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return int(resp.status)
