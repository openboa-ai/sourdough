"""Unit tests for stdlib Plane 2 SourdoughClient and `sd` CLI over loopback HTTP."""

from __future__ import annotations

import http.server
import io
import json
import pathlib
import threading
from collections.abc import Iterator
from contextlib import redirect_stderr, redirect_stdout
from typing import Any, ClassVar

import pytest

from sourdough.sdk.cli import main as sd_main
from sourdough.sdk.client import ActionClientError, SourdoughClient, project_fields


class _StubGatewayHandler(http.server.BaseHTTPRequestHandler):
    expected_token: ClassVar[str] = "shift-secret-token"
    last_request: ClassVar[dict[str, Any]] = {}

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _check_auth(self) -> bool:
        if self.headers.get("Authorization") != f"Bearer {self.expected_token}":
            self._send_json(
                401,
                {
                    "ok": False,
                    "error": {
                        "code": "unauthorized",
                        "message": "Invalid shift token.",
                        "hint": "Refresh shift.",
                        "retryable": False,
                    },
                    "meta": {"trace_id": "trace-401"},
                },
            )
            return False
        return True

    def do_GET(self) -> None:
        if not self._check_auth():
            return
        if self.path.startswith("/v1/actions/"):
            name = self.path.removeprefix("/v1/actions/")
            self._send_json(
                200,
                {"ok": True, "action": name, "data": {"name": name, "input_schema": {}}},
            )
            return
        if self.path.startswith("/v1/actions"):
            self._send_json(
                200,
                {"ok": True, "data": {"actions": [{"name": "work.list"}], "path": self.path}},
            )
            return
        self._send_json(404, {"ok": False, "error": {"code": "not_found", "message": "missing"}})

    def do_POST(self) -> None:
        if not self._check_auth():
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        _StubGatewayHandler.last_request = body
        if body.get("action") == "work.conflict":
            self._send_json(
                409,
                {
                    "ok": False,
                    "error": {
                        "code": "version_conflict",
                        "message": "Stale version.",
                        "hint": "Call work.get first.",
                        "retryable": True,
                    },
                    "meta": {"trace_id": "trace-409"},
                },
            )
            return
        self._send_json(
            200,
            {
                "ok": True,
                "action": body["action"],
                "data": {
                    "work_id": "W-1",
                    "status": "in_progress",
                    "nested": {"owner": "ceo", "extra": "drop-me"},
                },
                "meta": {"trace_id": "trace-200", "truncated": False},
            },
        )


@pytest.fixture()
def stub_gateway() -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StubGatewayHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


def test_client_lists_describes_and_calls_with_field_projection(stub_gateway: str) -> None:
    client = SourdoughClient(
        gateway_url=stub_gateway,
        shift_token=_StubGatewayHandler.expected_token,
    )
    listed = client.list_actions(query="work", namespace="work")
    assert listed["ok"] is True
    assert "q=work" in listed["data"]["path"]

    desc = client.describe("work.update")
    assert desc["data"]["name"] == "work.update"

    res = client.call(
        "work.update",
        {"work_id": "W-1"},
        idempotency_key="idem-1",
        dry_run=True,
        fields=["work_id", "nested.owner"],
    )
    assert res["data"] == {"work_id": "W-1", "nested": {"owner": "ceo"}}
    assert _StubGatewayHandler.last_request["idempotency_key"] == "idem-1"
    assert _StubGatewayHandler.last_request["dry_run"] is True


def test_client_raises_structured_error_on_http_failure(stub_gateway: str) -> None:
    client = SourdoughClient(
        gateway_url=stub_gateway,
        shift_token=_StubGatewayHandler.expected_token,
    )
    with pytest.raises(ActionClientError) as exc_info:
        client.call("work.conflict", {})
    err = exc_info.value
    assert err.code == "version_conflict"
    assert err.retryable is True
    assert err.trace_id == "trace-409"
    assert err.status_code == 409


def test_sd_cli_pure_json_stdout_and_structured_stderr(
    stub_gateway: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setenv("SOURDOUGH_GATEWAY_URL", stub_gateway)
    monkeypatch.setenv("SOURDOUGH_SHIFT_TOKEN", _StubGatewayHandler.expected_token)

    args_file = tmp_path / "args.json"
    args_file.write_text('{"work_id": "W-1"}', encoding="utf-8")

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = sd_main(["call", "work.update", "--file", str(args_file), "--fields", "work_id"])
    assert rc == 0
    assert err.getvalue() == ""
    assert json.loads(out.getvalue())["data"] == {"work_id": "W-1"}

    out2 = io.StringIO()
    err2 = io.StringIO()
    with redirect_stdout(out2), redirect_stderr(err2):
        rc2 = sd_main(["call", "work.conflict", "--json", "{}"])
    assert rc2 == 1
    assert out2.getvalue() == ""
    err_payload = json.loads(err2.getvalue())
    assert err_payload["ok"] is False
    assert err_payload["error"]["code"] == "version_conflict"


def test_project_fields_handles_lists() -> None:
    items = [{"id": 1, "secret": "x"}, {"id": 2, "secret": "y"}]
    assert project_fields(items, ["id"]) == [{"id": 1}, {"id": 2}]
