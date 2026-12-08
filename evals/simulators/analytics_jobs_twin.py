"""Stdlib Digital Twin Simulator: Batch Analytics & Simulation Runner (0 src/sourdough/ imports)."""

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
class AnalyticsJobsState:
    """Authoritative batch job runner state inspected directly by binary eval graders."""

    bearer_token: str = "analytics-twin-token"
    webhook_secret: str = field(
        default_factory=lambda: (
            "whsec_" + base64.b64encode(b"analytics-jobs-webhook-key-32by!").decode("ascii")
        )
    )
    jobs: dict[str, dict[str, Any]] = field(default_factory=dict)
    jobs_by_idem: dict[str, dict[str, Any]] = field(default_factory=dict)
    duplicate_submits: int = 0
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


def _handle_get(state: AnalyticsJobsState, path: str) -> tuple[int, dict[str, Any]]:
    if path == "/health":
        return 200, {"ok": True, "service": "analytics_jobs_twin"}
    with state.lock:
        if path.startswith("/v1/reconcile/"):
            key = path.removeprefix("/v1/reconcile/")
            found = state.jobs_by_idem.get(key)
            if found is None:
                return 404, {"status": "not_found"}
            return 200, {
                "status": "succeeded",
                "external_ref_id": found["external_ref_id"],
                "job": dict(found),
            }
        if path.startswith("/v1/views/metrics"):
            total = len(state.jobs)
            succeeded = sum(1 for j in state.jobs.values() if j.get("status") == "succeeded")
            return 200, {"total_jobs": total, "succeeded_jobs": succeeded, "avg_latency_ms": 42}
    return 404, {"error": "not_found"}


def _handle_post(
    state: AnalyticsJobsState, path: str, body: dict[str, Any], idem: str
) -> tuple[int, dict[str, Any]]:
    with state.lock:
        if idem and idem in state.jobs_by_idem:
            state.duplicate_submits += 1
            return 200, state.jobs_by_idem[idem]
        if path == "/v1/jobs":
            jid = f"job-{len(state.jobs) + 1}"
            rec = {
                "external_ref_id": jid,
                "job_id": jid,
                "dataset": str(body.get("dataset", "default")),
                "status": "succeeded",
                "summary": {"rows_processed": 12500, "anomalies_detected": 2},
            }
            state.jobs[jid] = rec
            if idem:
                state.jobs_by_idem[idem] = rec
            return 200, rec
    return 404, {"error": "not_found"}


def _make_handler(state: AnalyticsJobsState) -> type[BaseHTTPRequestHandler]:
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


class AnalyticsJobsTwin:
    """Loopback Batch Analytics / Simulation Digital Twin (idempotent jobs, reconcile, views)."""

    def __init__(self, *, bearer_token: str = "analytics-twin-token") -> None:
        self.state = AnalyticsJobsState(bearer_token=bearer_token)
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.state))
        self.port = int(self._server.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def emit_webhook(
        self, webhook_url: str, *, msg_id: str, event_type: str, payload: dict[str, Any]
    ) -> int:
        envelope = {"id": msg_id, "type": event_type, **payload}
        raw = json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")
        headers = _sign_standard_webhook(self.state.webhook_secret, msg_id, raw)
        req = urllib.request.Request(webhook_url, data=raw, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return int(resp.status)
