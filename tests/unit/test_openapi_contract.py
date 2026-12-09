"""Contract tests for :8080 FastAPI OpenAPI parity, listener split, RFC 9457 & SPA isolation."""

from __future__ import annotations

import asyncio
import json
import pathlib
import subprocess
import sys
import threading
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from typing import Any

from fastapi import FastAPI
from scripts.export_openapi import DEFAULT_OUTPUT_PATH, build_openapi_schema, render_openapi_json
from scripts.export_openapi import main as export_openapi_main
from starlette.applications import Starlette
from starlette.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

from sourdough.foundation.contracts.admin import (
    ConfigPatchResponseDto,
    ConfigResponseDto,
    HealthStatusDto,
    SystemStatusDto,
)
from sourdough.foundation.contracts.proxy import (
    ActionCallRequest,
    ActionCallResult,
    ActionDescriptor,
    AdminSseEvent,
    WebhookDispatchResult,
)
from sourdough.foundation.errors import PreconditionFailedError
from sourdough.runtime.proxy import (
    AdminIngressDeps,
    AdminSecurityConfig,
    SandboxProxyDeps,
    ShiftTokenRegistry,
    create_admin_ingress_app,
    create_sandbox_proxy_app,
)
from sourdough.runtime.proxy.admin_security import AdminBodyLimitMiddleware
from sourdough.runtime.proxy.body import MAX_ADMIN_JSON_BYTES, MAX_BOOTSTRAP_BODY_BYTES
from sourdough.runtime.repos import LocalGitRepoStore

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
EXPECTED_TAGS = frozenset(
    {"health", "company", "connectors", "secrets", "repo", "operations", "views", "webhooks"}
)
EXPECTED_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("get", "/healthz"),
        ("get", "/v1/admin/status"),
        ("get", "/v1/admin/overview"),
        ("get", "/v1/admin/digest"),
        ("get", "/v1/admin/readiness"),
        ("post", "/v1/admin/readiness/assign-fix"),
        ("get", "/v1/admin/signals"),
        ("post", "/v1/admin/signals/{signal_id}/ack"),
        ("post", "/v1/admin/signals/{signal_id}/resolve"),
        ("post", "/v1/admin/board/ack"),
        ("get", "/v1/admin/config"),
        ("patch", "/v1/admin/config"),
        ("post", "/v1/admin/bootstrap"),
        ("post", "/v1/admin/export"),
        ("post", "/v1/admin/pause"),
        ("delete", "/v1/admin/pause/{scope}"),
        ("get", "/v1/admin/connectors/catalog"),
        ("get", "/v1/admin/connectors/oauth/callback"),
        ("post", "/v1/admin/connectors/oauth/callback"),
        ("get", "/v1/admin/connectors"),
        ("post", "/v1/admin/connectors"),
        ("post", "/v1/admin/connectors/{name}/sync"),
        ("post", "/v1/admin/connectors/{name}/test"),
        ("post", "/v1/admin/connectors/{name}/reconcile"),
        ("post", "/v1/admin/connectors/{name}/oauth/start"),
        ("get", "/v1/admin/connectors/{name}/oauth/callback"),
        ("post", "/v1/admin/connectors/{name}/oauth/callback"),
        ("patch", "/v1/admin/connectors/{name}"),
        ("delete", "/v1/admin/connectors/{name}"),
        ("put", "/v1/admin/secrets/{key}"),
        ("delete", "/v1/admin/secrets/{key}"),
        ("get", "/v1/admin/repos/files"),
        ("get", "/v1/admin/repos/file"),
        ("put", "/v1/admin/repos/file"),
        ("get", "/v1/admin/repos/log"),
        ("get", "/v1/admin/repos/diff"),
        ("get", "/v1/admin/repos/branches"),
        ("post", "/v1/admin/repos/agents/{agent_id}/rollback"),
        ("get", "/v1/admin/shifts"),
        ("get", "/v1/admin/shifts/{shift_id}/transcript"),
        ("post", "/v1/admin/agents/{agent_id}/steer"),
        ("post", "/v1/admin/work/{work_id}/approve"),
        ("post", "/v1/admin/work/{work_id}/validate"),
        ("get", "/v1/admin/approvals"),
        ("post", "/v1/admin/approvals/{approval_id}/decide"),
        ("get", "/v1/admin/briefings"),
        ("get", "/v1/admin/inbox"),
        ("post", "/v1/admin/inbox/{item_id}/retry"),
        ("post", "/v1/admin/inbox/{item_id}/cancel"),
        ("post", "/v1/admin/outbox/{outbox_id}/resolve"),
        ("get", "/v1/admin/views"),
        ("get", "/v1/admin/views/{view_id}/render"),
        ("post", "/v1/admin/actions/call"),
        ("get", "/v1/admin/events/stream"),
        ("get", "/v1/connectors/{name}/views/{view_id}"),
        ("post", "/v1/webhooks/{name}"),
    }
)


class _StubAdmin:
    async def health(self) -> HealthStatusDto:
        return HealthStatusDto(ok=True, service="sourdough-server")

    async def status(self) -> SystemStatusDto:
        return SystemStatusDto(
            instance_id="contract-test",
            agent_count=0,
            active_pauses=(),
            repo_backend="local_git",
            repo_available=True,
            repo_error=None,
        )

    async def get_config(self) -> ConfigResponseDto:
        return ConfigResponseDto(
            config={}, base_hash="h1", json_schema={}, env_overrides={}, backend_health={}
        )

    async def patch_config(
        self,
        patch: Mapping[str, Any],
        *,
        base_hash: str,
        replace_paths: Sequence[str] = (),
        actor_id: str = "board:owner",
        override_readiness_gate: bool = False,
        override_reason: str | None = None,
    ) -> ConfigPatchResponseDto:
        del patch, base_hash, replace_paths, actor_id, override_readiness_gate, override_reason
        return ConfigPatchResponseDto(config={}, base_hash="h2", env_overrides={})

    async def fetch_connector_view(
        self,
        connector_name: str,
        view_id: str,
        *,
        params: Mapping[str, Any],
        refresh: bool = False,
    ) -> Mapping[str, Any]:
        del connector_name, params, refresh
        return {"view_id": view_id, "layout": "metrics", "data": {"items": []}}

    async def stream_events(
        self, *, last_event_id: str | None = None
    ) -> AsyncIterator[AdminSseEvent]:
        del last_event_id
        empty: tuple[AdminSseEvent, ...] = ()
        for item in empty:
            yield item


class _StubDispatcher:
    async def list_actions(
        self, actor_id: str, *, query: str | None = None, namespace: str | None = None
    ) -> Sequence[ActionDescriptor]:
        del actor_id, query, namespace
        return ()

    async def describe_action(self, actor_id: str, action: str) -> ActionDescriptor:
        del actor_id, action
        raise NotImplementedError

    async def call_action(self, request: ActionCallRequest) -> ActionCallResult:
        return ActionCallResult(action=request.action, data={"ok": True})


class _RecordingWebhookIngress:
    def __init__(self) -> None:
        self.received_bodies: list[bytes] = []

    async def handle_webhook(
        self,
        connector_name: str,
        *,
        headers: Mapping[str, str],
        raw_body: bytes,
        received_at_ns: int,
    ) -> WebhookDispatchResult:
        del connector_name, headers, received_at_ns
        self.received_bodies.append(raw_body)
        return WebhookDispatchResult(accepted_events=1, deduplicated_events=0)


def _make_admin_app(
    *,
    security: AdminSecurityConfig | None = None,
    webhook_ingress: _RecordingWebhookIngress | None = None,
) -> FastAPI:
    return create_admin_ingress_app(
        AdminIngressDeps(
            admin=_StubAdmin(),
            dispatcher=_StubDispatcher(),
            webhook_ingress=webhook_ingress,
            security=security,
        )
    )


def test_committed_openapi_zero_drift_and_export_script_check(tmp_path: pathlib.Path) -> None:
    """Committed apps/client/src/api/openapi.json matches live FastAPI schema byte-for-byte."""
    assert DEFAULT_OUTPUT_PATH.is_file(), "Committed apps/client/src/api/openapi.json is missing."
    committed = DEFAULT_OUTPUT_PATH.read_text(encoding="utf-8")
    live_app = _make_admin_app()
    live_serialized = json.dumps(live_app.openapi(), indent=2, sort_keys=True) + "\n"

    assert committed == live_serialized
    assert committed == render_openapi_json()
    assert export_openapi_main(["--check"]) == 0

    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "export_openapi.py"), "--check"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    # --check fails closed on missing or stale spec files.
    missing = tmp_path / "missing_openapi.json"
    assert export_openapi_main(["--check", "--output", str(missing)]) == 1
    stale = tmp_path / "stale_openapi.json"
    stale.write_text('{"openapi": "3.1.0", "paths": {}}\n', encoding="utf-8")
    assert export_openapi_main(["--check", "--output", str(stale)]) == 1
    assert export_openapi_main(["--output", str(stale)]) == 0
    assert stale.read_text(encoding="utf-8") == committed


def test_openapi_route_operation_and_response_completeness() -> None:
    """All 48 :8080 routes are declared with unique operationIds, valid tags & typed responses."""
    schema = build_openapi_schema()
    assert schema["info"]["title"] == "Sourdough Control Plane Admin API"
    assert schema["info"]["version"] == "0.1.0"

    paths: dict[str, dict[str, Any]] = schema["paths"]
    discovered: set[tuple[str, str]] = set()
    operation_ids: list[str] = []

    for path, methods in paths.items():
        for method, operation in methods.items():
            key = (method.lower(), path)
            discovered.add(key)

            op_id = operation.get("operationId")
            assert isinstance(op_id, str) and op_id.strip(), f"Missing operationId on {key}"
            operation_ids.append(op_id)

            tags = operation.get("tags") or []
            assert tags, f"Missing tags on {key}"
            assert set(tags) <= EXPECTED_TAGS, f"Unexpected tag(s) {tags} on {key}"

            responses = operation.get("responses") or {}
            success_codes = [code for code in responses if str(code).startswith("2")]
            assert success_codes, f"Missing 2xx response on {key}"
            primary = responses[success_codes[0]]
            content = primary.get("content") or {}
            if path == "/v1/admin/events/stream":
                assert "text/event-stream" in content
            else:
                json_schema = content.get("application/json", {}).get("schema")
                assert isinstance(json_schema, dict) and json_schema, (
                    f"Missing typed response schema on {key}"
                )

            assert "422" in responses, f"Missing 422 ProblemDetailsResponse on {key}"
            err_content = responses["422"].get("content", {})
            assert set(err_content) == {"application/problem+json"}, (
                f"Expected 422 media type application/problem+json only on {key}, got {err_content}"
            )
            err_ref = err_content["application/problem+json"].get("schema", {}).get("$ref")
            assert err_ref == "#/components/schemas/ProblemDetailsResponse"

    assert len(EXPECTED_OPERATIONS) == 56
    assert discovered == EXPECTED_OPERATIONS
    assert len(operation_ids) == len(set(operation_ids))
    schemas = schema.get("components", {}).get("schemas", {})
    assert "ProblemDetailsResponse" in schemas
    assert "HTTPValidationError" not in schemas


def test_listener_boundary_split_and_openapi_auth_protection(tmp_path: pathlib.Path) -> None:
    """Admin :8080 is FastAPI with protected OpenAPI; Sandbox :8000 is raw Starlette only."""
    repo = LocalGitRepoStore(tmp_path / "repo.git")
    repo.ensure_repo()
    sandbox_app = create_sandbox_proxy_app(
        SandboxProxyDeps(
            tokens=ShiftTokenRegistry(),
            dispatcher=_StubDispatcher(),
            bare_repo_path=repo.bare_repo_path,
            repo_write_lock=threading.Lock(),
        )
    )
    assert isinstance(sandbox_app, Starlette)
    assert not isinstance(sandbox_app, FastAPI)

    with TestClient(sandbox_app) as sbx_client:
        for probe in ("/openapi.json", "/v1/admin/openapi.json", "/docs", "/redoc"):
            resp = sbx_client.get(probe)
            assert resp.status_code == 404
            assert resp.headers["content-type"].startswith("application/problem+json")

    admin_app = _make_admin_app(
        security=AdminSecurityConfig(
            admin_token="contract-bearer-tok",
            allowed_admin_actors=("board:owner",),
        )
    )
    assert isinstance(admin_app, FastAPI)
    assert isinstance(admin_app, Starlette)

    with TestClient(admin_app) as admin_client:
        # /v1/admin/openapi.json requires Bearer auth and authorized actor when configured.
        unauth = admin_client.get("/v1/admin/openapi.json")
        assert unauth.status_code == 401
        assert unauth.headers["content-type"].startswith("application/problem+json")
        assert unauth.json()["code"] == "unauthorized"

        query_tok = admin_client.get("/v1/admin/openapi.json?token=contract-bearer-tok")
        assert query_tok.status_code == 401

        auth_hdr = {"Authorization": "Bearer contract-bearer-tok"}
        spoof = admin_client.get(
            "/v1/admin/openapi.json", headers={**auth_hdr, "X-Sourdough-Actor": "board:spoof"}
        )
        assert spoof.status_code == 403

        ok = admin_client.get("/v1/admin/openapi.json", headers=auth_hdr)
        assert ok.status_code == 200
        assert ok.json() == json.loads(DEFAULT_OUTPUT_PATH.read_text(encoding="utf-8"))

        # Default Swagger/ReDoc and root /openapi.json are disabled on :8080.
        for disabled in ("/openapi.json", "/docs", "/redoc"):
            res = admin_client.get(disabled, headers=auth_hdr)
            assert res.status_code == 404


def _assert_rfc9457_validation_error(resp: Any, *, forbidden_secret: str | None = None) -> None:
    assert resp.status_code == 422
    assert resp.headers["content-type"].startswith("application/problem+json")
    body = resp.json()
    assert body["status"] == 422
    assert body["code"] == "validation_error"
    assert body["retry_class"] == "change_first"
    assert body["retryable"] is False
    assert isinstance(body["detail"], str) and body["detail"].strip()
    assert "trace_id" in body
    assert "instance" in body
    if forbidden_secret is not None:
        assert forbidden_secret not in resp.text


def test_rfc9457_validation_errors_never_echo_secrets_or_caller_values() -> None:
    """Malformed JSON & invalid payloads produce RFC 9457 422 without leaking caller values."""
    app = _make_admin_app()
    secret = "SECRET_VALUE_999"

    with TestClient(app) as client:
        # 1. Malformed JSON & invalid UTF-8 carrying a secret string.
        r_malformed = client.put(
            "/v1/admin/secrets/api_key",
            headers={"Content-Type": "application/json"},
            content=f'{{"value": "{secret}"'.encode(),
        )
        _assert_rfc9457_validation_error(r_malformed, forbidden_secret=secret)

        r_bad_utf8 = client.put(
            "/v1/admin/secrets/api_key",
            headers={"Content-Type": "application/json"},
            content=b"\xff\xfe" + secret.encode() + b"x",
        )
        _assert_rfc9457_validation_error(r_bad_utf8, forbidden_secret=secret)
        assert r_bad_utf8.json()["detail"] == "Invalid JSON body."

        # 2. Schema-invalid field, invalid literal & nested dict key holding secret strings.
        r_bad_bool = client.put(
            "/v1/admin/secrets/api_key",
            json={"value": secret, "allow_ephemeral": "not-a-bool"},
        )
        _assert_rfc9457_validation_error(r_bad_bool, forbidden_secret=secret)

        r_bad_lit = client.post(
            "/v1/admin/agents/ceo/steer",
            json={"mode": secret, "message": "check"},
        )
        _assert_rfc9457_validation_error(r_bad_lit, forbidden_secret=secret)

        r_nested_dict = client.post(
            "/v1/admin/connectors/demo/sync",
            json={"expected_pins": {secret: 123}},
        )
        _assert_rfc9457_validation_error(r_nested_dict, forbidden_secret=secret)

        # 3. Non-object JSON array holding a secret string.
        r_array = client.put(
            "/v1/admin/secrets/api_key",
            json=[secret],
        )
        _assert_rfc9457_validation_error(r_array, forbidden_secret=secret)

        # 4. Forbidden extra key named after a secret string.
        r_extra = client.patch(
            "/v1/admin/connectors/demo",
            json={secret: "x"},
        )
        _assert_rfc9457_validation_error(r_extra, forbidden_secret=secret)

        # 5. Blank secret rejected with 422.
        r_blank = client.put("/v1/admin/secrets/api_key", json={"value": "   "})
        _assert_rfc9457_validation_error(r_blank)

        # 6. Missing required field, strict bool/int rejections, and invalid query int.
        r_missing = client.post("/v1/admin/pause", json={})
        _assert_rfc9457_validation_error(r_missing)
        assert "scope" in r_missing.json()["detail"]

        r_strict_int = client.post("/v1/admin/work/w1/approve", json={"expected_version": True})
        _assert_rfc9457_validation_error(r_strict_int)

        r_bad_query = client.get("/v1/admin/shifts?limit=not_an_int")
        _assert_rfc9457_validation_error(r_bad_query)


def test_body_size_cap_before_fastapi_parsing_and_raw_webhook_bytes() -> None:
    """Oversized Content-Length & chunked bodies fail closed with 422; webhooks keep raw bytes."""
    webhook = _RecordingWebhookIngress()
    app = _make_admin_app(webhook_ingress=webhook)

    with TestClient(app) as client:
        # Fast-path oversized Content-Length on standard JSON endpoint (2 MiB cap).
        r_cl = client.post(
            "/v1/admin/pause",
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(MAX_ADMIN_JSON_BYTES + 1),
            },
            content=b"{}",
        )
        _assert_rfc9457_validation_error(r_cl)
        assert str(MAX_ADMIN_JSON_BYTES) in r_cl.json()["detail"]

        # Invalid negative Content-Length fails closed.
        r_neg = client.post(
            "/v1/admin/pause",
            headers={"Content-Type": "application/json", "Content-Length": "-1"},
            content=b"{}",
        )
        _assert_rfc9457_validation_error(r_neg)
        assert "Content-Length" in r_neg.json()["detail"]

        # Oversized chunked payload without Content-Length rejected before JSON/Pydantic parsing.
        def _oversized_chunks() -> Iterator[bytes]:
            yield b'{"scope":"'
            chunk = b"a" * (512 * 1024)
            for _ in range(5):
                yield chunk
            yield b'"}'

        r_chunked = client.post(
            "/v1/admin/pause",
            headers={"Content-Type": "application/json"},
            content=_oversized_chunks(),
        )
        _assert_rfc9457_validation_error(r_chunked)
        assert "exceeds" in r_chunked.json()["detail"]

        # Bootstrap honors the larger 8 MiB ceiling.
        r_boot_big = client.post(
            "/v1/admin/bootstrap",
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(MAX_BOOTSTRAP_BODY_BYTES + 1),
            },
            content=b"{}",
        )
        _assert_rfc9457_validation_error(r_boot_big)
        assert str(MAX_BOOTSTRAP_BODY_BYTES) in r_boot_big.json()["detail"]

        # Webhook receives exact unmodified raw bytes for HMAC signature verification.
        raw_payload = b'{\n  "z": 1,  "a":   [true, false]\n}'
        wh_resp = client.post(
            "/v1/webhooks/billing",
            headers={"Content-Type": "application/json"},
            content=raw_payload,
        )
        assert wh_resp.status_code == 202
        assert wh_resp.json() == {"accepted": 1, "deduplicated": 0}
        assert webhook.received_bodies == [raw_payload]


def test_spa_catch_all_isolation_does_not_shadow_admin_or_openapi_routes(
    tmp_path: pathlib.Path,
) -> None:
    """Mounted SPA serves client routes while never shadowing /healthz, OpenAPI, or /v1/admin/*."""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html><body>Board Client SPA</body></html>", encoding="utf-8")
    (dist / "assets" / "main.js").write_text("window.__sourdough = 1;", encoding="utf-8")

    app = _make_admin_app(
        security=AdminSecurityConfig(
            admin_token="spa-secret-tok",
            client_dist_dir=dist,
        )
    )
    # Catch-all SPA route MUST NOT leak into OpenAPI paths.
    assert "/{spa_path}" not in app.openapi()["paths"]
    assert "/{spa_path:path}" not in app.openapi()["paths"]

    auth = {"Authorization": "Bearer spa-secret-tok"}
    with TestClient(app) as client:
        assert "Board Client SPA" in client.get("/").text
        assert "Board Client SPA" in client.get("/missions/wrk-123").text
        assert "window.__sourdough = 1;" in client.get("/assets/main.js").text

        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {"ok": True, "service": "sourdough-server"}

        assert client.get("/v1/admin/openapi.json").status_code == 401
        spec = client.get("/v1/admin/openapi.json", headers=auth)
        assert spec.status_code == 200
        assert spec.json()["info"]["title"] == "Sourdough Control Plane Admin API"

        assert client.get("/v1/admin/status").status_code == 401
        status = client.get("/v1/admin/status", headers=auth)
        assert status.status_code == 200
        assert status.json()["instance_id"] == "contract-test"

        missing_api = client.get("/v1/admin/nonexistent", headers=auth)
        assert missing_api.status_code == 404
        assert missing_api.headers["content-type"].startswith("application/problem+json")


async def _raw_asgi_post(
    app: Any,
    path: str,
    headers: list[tuple[bytes, bytes]],
    chunks: list[bytes],
) -> tuple[int, str, dict[str, Any]]:
    sent: list[Message] = []
    idx = 0

    async def _receive() -> Message:
        nonlocal idx
        if idx < len(chunks):
            chunk = chunks[idx]
            idx += 1
            return {"type": "http.request", "body": chunk, "more_body": idx < len(chunks)}
        return {"type": "http.disconnect"}

    async def _send(message: Message) -> None:
        sent.append(message)

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": headers,
        "server": ("127.0.0.1", 8080),
        "client": ("127.0.0.1", 12345),
    }
    await app(scope, _receive, _send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    ct = next(
        (v.decode("latin-1") for k, v in start.get("headers", ()) if k.lower() == b"content-type"),
        "",
    )
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return int(start["status"]), ct, json.loads(body.decode("utf-8"))


def test_content_length_smuggling_and_standalone_body_limit_middleware() -> None:
    """Duplicate or non-ASCII-digit Content-Length & standalone chunked overflow fail closed."""
    app = _make_admin_app()
    ct_json = (b"content-type", b"application/json")

    for bad_headers, expected_substr in (
        ([ct_json, (b"content-length", b"2"), (b"content-length", b"99999999")], "Duplicate"),
        ([ct_json, (b"content-length", b"2"), (b"content-length", b"2")], "Duplicate"),
        ([ct_json, (b"content-length", b"+2")], "Invalid Content-Length"),
        ([ct_json, (b"content-length", b"1_000")], "Invalid Content-Length"),
    ):
        status, ct, body = asyncio.run(_raw_asgi_post(app, "/v1/admin/pause", bad_headers, [b"{}"]))
        assert status == 422
        assert ct.startswith("application/problem+json")
        assert body["code"] == "validation_error"
        assert expected_substr in body["detail"]

    # Lying small Content-Length with > 2 MiB streamed body is cut off by _bounded_receive.
    big_chunks = [b'{"scope":"'] + [b"a" * (512 * 1024)] * 5 + [b'"}']
    st_lie, ct_lie, body_lie = asyncio.run(
        _raw_asgi_post(app, "/v1/admin/pause", [ct_json, (b"content-length", b"10")], big_chunks)
    )
    assert st_lie == 422
    assert ct_lie.startswith("application/problem+json")
    assert "exceeds" in body_lie["detail"]

    # Standalone AdminBodyLimitMiddleware (without FastAPI ExceptionMiddleware) still emits 422.
    async def _raw_reader(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, send
        while True:
            msg = await receive()
            if not msg.get("more_body", False):
                break

    wrapped = AdminBodyLimitMiddleware(_raw_reader)
    st_solo, ct_solo, body_solo = asyncio.run(
        _raw_asgi_post(wrapped, "/v1/admin/pause", [ct_json], big_chunks)
    )
    assert st_solo == 422
    assert ct_solo.startswith("application/problem+json")
    assert body_solo["code"] == "validation_error"


def test_wire_compat_empty_queries_nullable_optionals_and_sse_error() -> None:
    """Empty query params, explicit null optionals, slash paths & FastAPI SSE 409 stay compat."""

    class _FullSseAdmin(_StubAdmin):
        def stream_events(
            self, *, last_event_id: str | None = None
        ) -> AsyncIterator[AdminSseEvent]:
            del last_event_id
            raise PreconditionFailedError("Max subscribers reached.")

    app = create_admin_ingress_app(
        AdminIngressDeps(admin=_FullSseAdmin(), dispatcher=_StubDispatcher())
    )
    with TestClient(app) as client:
        # Empty numeric & boolean query params fall back to defaults (reaching handler, not 422).
        assert client.get("/v1/connectors/c1/views/v1?refresh=").status_code == 200
        assert client.get("/v1/connectors/c1/views/v1?refresh=  ").status_code == 200
        assert client.get("/v1/admin/digest?since_ns=").status_code == 404
        assert client.get("/v1/admin/shifts?limit=").status_code == 404
        assert client.get("/v1/admin/shifts?limit= 25 ").status_code == 404
        assert client.get("/v1/admin/inbox?limit=").status_code == 404
        assert client.get("/v1/admin/repos/log?limit=").status_code == 404
        assert client.get("/v1/admin/views/sub/dash/render?refresh=").status_code == 404
        assert client.post("/v1/admin/connectors/c1/sync?preview=&approve=").status_code == 404

        # Invalid non-empty query params still fail closed with RFC 9457 422.
        _assert_rfc9457_validation_error(client.get("/v1/admin/digest?since_ns=abc"))
        _assert_rfc9457_validation_error(client.get("/v1/connectors/c1/views/v1?refresh=maybe"))

        # Explicit null optional fields accepted by schema (reaching handler 404, not 422).
        assert (
            client.put(
                "/v1/admin/secrets/k1", json={"value": "abc", "allow_ephemeral": None}
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/v1/admin/connectors",
                json={"name": "c1", "adapter_type": "http", "config": None, "call_policy": None},
            ).status_code
            == 404
        )
        assert client.post("/v1/admin/bootstrap", json={"team": None}).status_code == 404
        assert (
            client.post(
                "/v1/admin/pause", json={"scope": "company:all", "reason": None}
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/v1/admin/work/w1/approve", json={"expected_version": 1, "title": None}
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/v1/admin/outbox/o1/resolve", json={"outcome": "failed", "reason": None}
            ).status_code
            == 404
        )

        # SSE SourdoughError through FastAPI returns RFC 9457 409 problem+json.
        sse_err = client.get("/v1/admin/events/stream")
        assert sse_err.status_code == 409
        assert sse_err.headers["content-type"].startswith("application/problem+json")
        assert sse_err.json()["code"] == "precondition_failed"
