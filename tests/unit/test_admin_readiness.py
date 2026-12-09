"""Unit tests for WP-P3.1: :8080 auth/CORS/SPA, AdminEventHub SSE, AuthContext & webhooks."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import pathlib
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from typing import Any

import pytest
from external.sdk.webhook_verify import verify_webhook_signature
from starlette.testclient import TestClient
from tests.fakes.events import FakeEventTransport
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.cli import main as cli_main
from sourdough.company.admin.oauth import ConnectorOAuthService
from sourdough.company.admin.overview import AdminEventHub
from sourdough.company.connectors.auth import SecretStoreAuthContext
from sourdough.composition import resolve_admin_security
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.admin import (
    ConfigPatchResponseDto,
    ConfigResponseDto,
    HealthStatusDto,
    SystemStatusDto,
)
from sourdough.foundation.contracts.connector import RawWebhookRequest
from sourdough.foundation.contracts.events import EventEnvelope
from sourdough.foundation.contracts.proxy import (
    ActionCallRequest,
    ActionCallResult,
    ActionDescriptor,
    AdminSseEvent,
    ShiftPrincipal,
    WebhookDispatchResult,
)
from sourdough.foundation.contracts.secrets import MaskedSecret
from sourdough.foundation.errors import (
    NotFoundError,
    PolicyDeniedError,
    UnauthorizedError,
    ValidationFailedError,
)
from sourdough.runtime.proxy import (
    AdminIngressDeps,
    AdminSecurityConfig,
    create_admin_ingress_app,
)
from sourdough.runtime.proxy.admin_security import validate_admin_actor
from sourdough.runtime.secrets import EnvSecretStore
from sourdough.server import build_control_plane


class _DictSecretStore:
    store_name = "memory"

    def __init__(self, data: Mapping[str, str]) -> None:
        self._data = dict(data)

    def has_secret(self, secret_ref: str) -> bool:
        return secret_ref in self._data

    def resolve_secret(self, secret_ref: str) -> MaskedSecret:
        return MaskedSecret(self._data[secret_ref])

    def put_secret(self, key: str, secret: str) -> str:
        self._data[key] = secret
        return key

    def delete_secret(self, key: str) -> bool:
        return self._data.pop(key, None) is not None


class _FakeDispatcher:
    async def list_actions(
        self, actor_id: str, *, query: str | None = None, namespace: str | None = None
    ) -> Sequence[ActionDescriptor]:
        del actor_id, query, namespace
        return ()

    async def describe_action(self, actor_id: str, action: str) -> ActionDescriptor:
        del actor_id, action
        raise AssertionError("not used")

    async def call_action(self, request: ActionCallRequest) -> ActionCallResult:
        return ActionCallResult(action=request.action, data={"ok": True})


class _FakeAdmin:
    def __init__(self, hub: AdminEventHub | None = None) -> None:
        self._hub = hub

    async def health(self) -> HealthStatusDto:
        return HealthStatusDto(ok=True, service="sourdough-server")

    async def status(self) -> SystemStatusDto:
        return SystemStatusDto(
            instance_id="test",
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
        del connector_name, view_id, params, refresh
        return {"layout": "metrics", "data": {}}

    async def stream_events(
        self, *, last_event_id: str | None = None
    ) -> AsyncIterator[AdminSseEvent]:
        if self._hub is None:
            return
        async for ev in self._hub.subscribe(last_event_id=last_event_id):
            yield ev


class _FakeWebhookIngress:
    async def handle_webhook(
        self,
        connector_name: str,
        *,
        headers: Mapping[str, str],
        raw_body: bytes,
        received_at_ns: int,
    ) -> WebhookDispatchResult:
        del connector_name, headers, raw_body, received_at_ns
        return WebhookDispatchResult(accepted_events=1, deduplicated_events=0)


def test_admin_bearer_auth_cors_and_spa_hosting(tmp_path: pathlib.Path) -> None:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html><body>Sourdough Client</body></html>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")

    app = create_admin_ingress_app(
        AdminIngressDeps(
            admin=_FakeAdmin(),
            dispatcher=_FakeDispatcher(),
            webhook_ingress=_FakeWebhookIngress(),
            security=AdminSecurityConfig(
                admin_token="top-secret-admin-token",
                cors_origins=("https://board.example.com",),
                client_dist_dir=dist,
            ),
        )
    )
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        # /healthz and /v1/webhooks/* remain exempt from Admin Bearer token.
        assert client.get("/healthz").status_code == 200
        assert client.post("/v1/webhooks/billing", content=b"{}").status_code == 202

        # Missing token, wrong token, or URL query token MUST fail closed with RFC 9457 401.
        unauth = client.get("/v1/admin/status", headers={"Origin": "zero://app"})
        assert unauth.status_code == 401
        assert unauth.headers["content-type"].startswith("application/problem+json")
        assert unauth.json()["code"] == "unauthorized"
        assert unauth.headers["access-control-allow-origin"] == "zero://app"

        query_leak = client.get("/v1/admin/status?token=top-secret-admin-token")
        assert query_leak.status_code == 401

        wrong = client.get("/v1/admin/status", headers={"Authorization": "Bearer wrong"})
        assert wrong.status_code == 401

        # Valid Bearer succeeds and CORS allows zero://app, loopback, and configured origins.
        auth_headers = {"Authorization": "Bearer top-secret-admin-token"}
        ok = client.get(
            "/v1/admin/status",
            headers={**auth_headers, "Origin": "https://board.example.com"},
        )
        assert ok.status_code == 200
        assert ok.headers["access-control-allow-origin"] == "https://board.example.com"

        preflight = client.options(
            "/v1/admin/events/stream",
            headers={
                "Origin": "http://127.0.0.1:5173",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "Authorization, Last-Event-ID",
            },
        )
        assert preflight.status_code == 200
        assert preflight.headers["access-control-allow-origin"] == "http://127.0.0.1:5173"

        # SPA static assets & HTML5 fallback serve without admin token; /v1/* never falls back.
        assert "Sourdough Client" in client.get("/").text
        assert "Sourdough Client" in client.get("/work/items/123").text
        assert "console.log('ok')" in client.get("/assets/app.js").text
        assert client.get("/v1/unknown-api", headers=auth_headers).status_code == 404


async def _read_sse_heartbeat_and_live(hub: AdminEventHub, transport: FakeEventTransport) -> str:
    app = create_admin_ingress_app(
        AdminIngressDeps(
            admin=_FakeAdmin(hub=hub),
            dispatcher=_FakeDispatcher(),
            sse_heartbeat_seconds=0.04,
        )
    )
    chunks: list[str] = []
    disconnected = asyncio.Event()
    received_live = asyncio.Event()

    async def _receive() -> dict[str, Any]:
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def _send(message: Mapping[str, Any]) -> None:
        if message["type"] == "http.response.body":
            body = bytes(message.get("body", b"")).decode("utf-8")
            if body:
                chunks.append(body)
                joined = "".join(chunks)
                if joined.count(": heartbeat") >= 2 and "id: ev-live" in joined:
                    received_live.set()
                    disconnected.set()

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/v1/admin/events/stream",
        "raw_path": b"/v1/admin/events/stream",
        "query_string": b"",
        "headers": [(b"last-event-id", b"ev-1")],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8080),
    }
    task = asyncio.create_task(app(scope, _receive, _send))
    await asyncio.sleep(0.06)
    await transport.publish(
        EventEnvelope(
            event_id="ev-live",
            topic="connector.broker.fill",
            source="connector.broker",
            actor_id="system",
            resource_ref="connector:broker",
            dedupe_key="d-live",
            occurred_at_ns=300,
            payload={"authorization": "Bearer supersecretvalue123456"},
        )
    )
    await asyncio.wait_for(received_live.wait(), timeout=2.0)
    await asyncio.wait_for(task, timeout=2.0)
    return "".join(chunks)


def test_admin_event_hub_single_consumer_replay_scrubbing_and_heartbeat() -> None:
    async def _run() -> None:
        transport = FakeEventTransport()
        hub = AdminEventHub(transport, ring_size=50, subscriber_queue_size=4)
        await hub.start()
        try:
            await transport.publish(
                EventEnvelope(
                    event_id="ev-1",
                    topic="message.posted",
                    source="core.collab",
                    actor_id="agent:ceo",
                    resource_ref="channel:general",
                    dedupe_key="d1",
                    occurred_at_ns=100,
                    payload={"body": "Hello", "token": "sk-" + "0" * 24},
                )
            )
            await transport.publish(
                EventEnvelope(
                    event_id="ev-2",
                    topic="work.created",
                    source="core.collab",
                    actor_id="agent:ceo",
                    resource_ref="work:w1",
                    dedupe_key="d2",
                    occurred_at_ns=200,
                    payload={"title": "Audit"},
                )
            )
            await asyncio.sleep(0.05)

            replayed, has_gap = hub.replay_with_gap("ev-1")
            assert [ev.event_id for ev in replayed] == ["ev-2"]
            assert has_gap is False
            assert hub.replay_with_gap(None) == ([], False)
            assert hub.replay_with_gap("ev-missing") == ([], True)

            slow_iter = hub.subscribe(last_event_id="ev-1").__aiter__()
            first = await asyncio.wait_for(slow_iter.__anext__(), timeout=1.0)
            assert first.event_id == "ev-2"
            for idx in range(3, 10):
                hub.publish_local(
                    AdminSseEvent(event_id=f"ev-{idx}", event_type="work.updated", data={"i": idx})
                )
            nxt = await asyncio.wait_for(slow_iter.__anext__(), timeout=1.0)
            assert nxt.event_id == "ev-6"
            await slow_iter.aclose()  # type: ignore[attr-defined]

            stream_text = await _read_sse_heartbeat_and_live(hub, transport)
            assert ": heartbeat" in stream_text
            assert "id: ev-2" in stream_text
            assert "event: connector.broker.fill" in stream_text
            assert "supersecretvalue123456" not in stream_text
        finally:
            await hub.stop()

    asyncio.run(_run())


def test_opaque_multi_header_and_hmac_signing_auth_context() -> None:
    store = _DictSecretStore(
        {
            "file:multi": json.dumps(
                {"api_key": "PK123", "api_secret": "SK456", "signing_key": "hmac-k1"}
            ),
            "file:plain": "plain-secret-key",
        }
    )
    ctx = SecretStoreAuthContext(auth_kind="hmac", secret_store=store, secret_ref="file:multi")
    headers: dict[str, str] = {}
    ctx.apply_outbound_headers(
        headers,
        header_map={"APCA-API-KEY-ID": "api_key", "APCA-API-SECRET-KEY": "api_secret"},
    )
    assert headers == {"APCA-API-KEY-ID": "PK123", "APCA-API-SECRET-KEY": "SK456"}

    with pytest.raises(ValidationFailedError):
        ctx.apply_outbound_headers({}, header_map={"X-Missing": "nonexistent"})

    sig = ctx.sign_hmac_sha256(b"payload-bytes", secret_field="signing_key")
    expected = hmac.new(b"hmac-k1", b"payload-bytes", hashlib.sha256).hexdigest()
    assert sig == expected

    plain_ctx = SecretStoreAuthContext(
        auth_kind="hmac", secret_store=store, secret_ref="file:plain"
    )
    assert (
        plain_ctx.sign_hmac_sha256(b"abc")
        == hmac.new(b"plain-secret-key", b"abc", hashlib.sha256).hexdigest()
    )

    empty_ctx = SecretStoreAuthContext(auth_kind="none", secret_store=store, secret_ref=None)
    with pytest.raises(UnauthorizedError):
        empty_ctx.sign_hmac_sha256(b"abc")


def test_shared_webhook_verify_presets_and_replay_window() -> None:
    import base64

    fixture_key = "whsec_" + base64.b64encode(b"fixture-webhook-key").decode("ascii")
    store = _DictSecretStore({"file:wh": fixture_key})
    auth = SecretStoreAuthContext(auth_kind="hmac", secret_store=store, secret_ref="file:wh")
    body = b'{"type":"deploy.succeeded","id":"dep_1"}'
    now_s = 1_700_000_000
    now_ns = now_s * 1_000_000_000

    # github_sha256
    gh_sig = auth.sign_hmac_sha256(body)
    key = verify_webhook_signature(
        preset="github_sha256",
        raw_request=RawWebhookRequest(
            headers={"x-hub-signature-256": f"sha256={gh_sig}", "x-github-delivery": "deliv-1"},
            raw_body=body,
            received_at_ns=now_ns,
        ),
        auth=auth,
    )
    assert key == "deliv-1"

    # stripe_v1 replay window fail-closed
    old_ts = now_s - 600
    old_sig = auth.sign_hmac_sha256(f"{old_ts}.".encode() + body)
    with pytest.raises(UnauthorizedError, match="replay window"):
        verify_webhook_signature(
            preset="stripe_v1",
            raw_request=RawWebhookRequest(
                headers={"stripe-signature": f"t={old_ts},v1={old_sig}"},
                raw_body=body,
                received_at_ns=now_ns,
            ),
            auth=auth,
        )


def test_wave2_admin_actor_validation_patch_audit_and_cli_bearer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-REF-08: :8080 validates X-Sourdough-Actor, audits patch_config & CLI sends Bearer."""
    monkeypatch.setenv("SOURDOUGH_ADMIN_TOKEN", "wave2-secret-tok")
    rt = build_control_plane(tmp_path / "sec", sandbox_override=FakeSandboxRuntime(tmp_path))
    try:
        with TestClient(rt.server.admin_app, base_url="http://127.0.0.1:8080") as client:
            # CLI automatically sends Authorization: Bearer <SOURDOUGH_ADMIN_TOKEN>.
            out_buf = io.StringIO()
            with redirect_stdout(out_buf):
                rc = cli_main(["--admin-url", "http://127.0.0.1:8080", "status"], client=client)
            assert rc == 0
            assert json.loads(out_buf.getvalue())["instance_id"] == "sourdough-main"

            # Malformed or unauthorized X-Sourdough-Actor rejected cleanly (422 / 403).
            auth_hdr = {"Authorization": "Bearer wave2-secret-tok"}
            cfg_snap = client.get("/v1/admin/config", headers=auth_hdr).json()
            bad_fmt = client.patch(
                "/v1/admin/config",
                headers={**auth_hdr, "X-Sourdough-Actor": "bad actor!"},
                json={"base_hash": cfg_snap["base_hash"], "patch": {}},
            )
            assert bad_fmt.status_code == 422
            bad_spoof = client.patch(
                "/v1/admin/config",
                headers={**auth_hdr, "X-Sourdough-Actor": "board:spoof"},
                json={"base_hash": cfg_snap["base_hash"], "patch": {}},
            )
            assert bad_spoof.status_code == 403

            # Valid PATCH /v1/admin/config writes append-only audit_log entry with real actor_id.
            ok_patch = client.patch(
                "/v1/admin/config",
                headers={**auth_hdr, "X-Sourdough-Actor": "board:owner"},
                json={
                    "base_hash": cfg_snap["base_hash"],
                    "patch": {"company": {"name": "Audited Corp"}},
                },
            )
            assert ok_patch.status_code == 200
            entries = rt.audit.list_entries(actor_id="board:owner")
            assert any(e.action == "config.patch" and e.outcome == "allowed" for e in entries)

            # CLI formats RFC 9457 error response cleanly to stderr on 401.
            monkeypatch.delenv("SOURDOUGH_ADMIN_TOKEN", raising=False)
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc_unauth = cli_main(
                    ["--admin-url", "http://127.0.0.1:8080", "status"], client=client
                )
            assert rc_unauth == 1
            err_json = json.loads(err_buf.getvalue())
            assert err_json["ok"] is False and err_json["status"] == 401
    finally:
        rt.state.close()


def test_wave2_admin_token_secret_error_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """REQ-REF-08: Non-NotFoundError secret failure fails closed on admin security wiring."""
    monkeypatch.delenv("SOURDOUGH_ADMIN_TOKEN", raising=False)
    cfg = RuntimeConfig()

    class _MissingStore:
        store_name = "file"

        def has_secret(self, secret_ref: str) -> bool:
            return False

        def resolve_secret(self, secret_ref: str) -> MaskedSecret:
            raise NotFoundError(f"missing {secret_ref}")

        def put_secret(self, key: str, secret: str) -> str:
            return f"file://{key}"

        def delete_secret(self, key: str) -> bool:
            return False

    class _BrokenStore:
        store_name = "file"

        def has_secret(self, secret_ref: str) -> bool:
            return True

        def resolve_secret(self, secret_ref: str) -> MaskedSecret:
            raise RuntimeError("keychain locked")

        def put_secret(self, key: str, secret: str) -> str:
            return f"file://{key}"

        def delete_secret(self, key: str) -> bool:
            return False

    assert resolve_admin_security(cfg, _MissingStore()).admin_token is None
    with pytest.raises(RuntimeError, match="keychain locked"):
        resolve_admin_security(cfg, _BrokenStore())

    # Real EnvSecretStore (secrets.backend == "env") resolves envref:admin_token cleanly.
    env_cfg = RuntimeConfig.model_validate({"secrets": {"backend": "env"}})
    empty_env = EnvSecretStore(prefix="SD_TEST_", environ={})
    assert resolve_admin_security(env_cfg, empty_env).admin_token is None
    set_env = EnvSecretStore(prefix="SD_TEST_", environ={"SD_TEST_ADMIN_TOKEN": "tok-from-env"})
    assert resolve_admin_security(env_cfg, set_env).admin_token == "tok-from-env"

    # Empty configured admin_ids fails closed (403), never opens to arbitrary actors.
    empty_sec = AdminSecurityConfig(allowed_admin_actors=())
    with pytest.raises(PolicyDeniedError):
        validate_admin_actor(None, empty_sec)
    with pytest.raises(PolicyDeniedError):
        validate_admin_actor("board:owner", empty_sec)


@pytest.mark.asyncio
async def test_wave2_oauth_state_ttl_expires_after_600s() -> None:
    """REQ-REF-08: OAuth state past 600s TTL is rejected with ValidationFailedError (422)."""

    class _Clk:
        def __init__(self, t: int) -> None:
            self.t = t

        def now_ns(self) -> int:
            return self.t

    class _OAuthConnectors:
        def get_connector(self, name: str) -> Any:
            return type("Rec", (), {"adapter_type": "demo"})()

        def list_catalog(self) -> list[dict[str, Any]]:
            return [
                {
                    "adapter_type": "demo",
                    "oauth_config": {
                        "authorize_url": "https://id.test/auth",
                        "token_url": "https://id.test/tok",
                        "scopes": ["read"],
                        "pkce_required": True,
                    },
                }
            ]

    clk = _Clk(1_000_000_000_000)
    fake_conn: Any = _OAuthConnectors()
    oauth = ConnectorOAuthService(connectors=fake_conn, clock=clk)
    started = await oauth.start_oauth("crm")
    # Wrong connector name MUST NOT consume the valid connector's pending state token.
    with pytest.raises(ValidationFailedError):
        await oauth.finish_callback("other", code="abc", state_param=started.state)
    assert started.state in oauth._oauth_states

    clk.t += 601 * 1_000_000_000
    with pytest.raises(ValidationFailedError, match="expired"):
        await oauth.finish_callback("crm", code="abc", state_param=started.state)


def test_wave2_live_admin_ids_reload_strict_ingress_booleans_and_cli_flag(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-REF-06/08: Live admin_ids reload, actor guard, strict JSON bool/args, and CLI flag."""
    monkeypatch.setenv("SOURDOUGH_ADMIN_TOKEN", "flag-tok")
    rt = build_control_plane(tmp_path / "live", sandbox_override=FakeSandboxRuntime(tmp_path))
    try:
        auth = {"Authorization": "Bearer flag-tok"}
        with (
            TestClient(rt.server.admin_app, base_url="http://127.0.0.1:8080") as admin_c,
            TestClient(rt.server.sandbox_app, base_url="http://127.0.0.1:8000") as sbx_c,
        ):
            # GET /v1/admin/status also enforces X-Sourdough-Actor via middleware.
            assert (
                admin_c.get(
                    "/v1/admin/status", headers={**auth, "X-Sourdough-Actor": "board:spoof"}
                ).status_code
                == 403
            )
            assert (
                admin_c.get(
                    "/v1/admin/status", headers={**auth, "X-Sourdough-Actor": "bad!"}
                ).status_code
                == 422
            )

            # Live config patch adds board:cfo, then revokes board:cfo immediately on :8080.
            snap = admin_c.get("/v1/admin/config", headers=auth).json()
            upd = admin_c.patch(
                "/v1/admin/config",
                headers=auth,
                json={
                    "base_hash": snap["base_hash"],
                    "patch": {"company": {"admin_ids": ["board:owner", "board:cfo"]}},
                },
            )
            assert upd.status_code == 200
            assert (
                admin_c.get(
                    "/v1/admin/status", headers={**auth, "X-Sourdough-Actor": "board:cfo"}
                ).status_code
                == 200
            )
            rev = admin_c.patch(
                "/v1/admin/config",
                headers=auth,
                json={
                    "base_hash": upd.json()["base_hash"],
                    "patch": {"company": {"admin_ids": ["board:owner"]}},
                    "replace_paths": ["company.admin_ids"],
                },
            )
            assert rev.status_code == 200
            assert (
                admin_c.get(
                    "/v1/admin/status", headers={**auth, "X-Sourdough-Actor": "board:cfo"}
                ).status_code
                == 403
            )

            # Strict boolean & args object validation on :8080 and :8000.
            assert (
                admin_c.post(
                    "/v1/admin/bootstrap", headers=auth, json={"start": "false"}
                ).status_code
                == 422
            )
            assert (
                admin_c.post(
                    "/v1/admin/actions/call",
                    headers=auth,
                    json={"action": "company.status", "dry_run": "false"},
                ).status_code
                == 422
            )
            assert (
                admin_c.post(
                    "/v1/admin/actions/call",
                    headers=auth,
                    json={"action": "company.status", "args": []},
                ).status_code
                == 422
            )

            tok = rt.tokens.mint(
                ShiftPrincipal(
                    instance_id="sourdough-main",
                    agent_id="ceo",
                    shift_id="sh-1",
                    fencing_token=1,
                    expires_at_ns=9_999_999_999_999_999_999,
                )
            )
            sbx_hdr = {"Authorization": f"Bearer {tok}"}
            assert (
                sbx_c.post(
                    "/v1/actions/call",
                    headers=sbx_hdr,
                    json={"action": "company.status", "dry_run": "false"},
                ).status_code
                == 422
            )
            assert (
                sbx_c.post(
                    "/v1/actions/call",
                    headers=sbx_hdr,
                    json={"action": "company.status", "args": []},
                ).status_code
                == 422
            )

            # CLI --admin-token flag forwards Bearer auth even when env var is unset (incl. POST).
            monkeypatch.delenv("SOURDOUGH_ADMIN_TOKEN", raising=False)
            out_buf = io.StringIO()
            with redirect_stdout(out_buf):
                rc = cli_main(
                    [
                        "--admin-url",
                        "http://127.0.0.1:8080",
                        "--admin-token",
                        "flag-tok",
                        "pause",
                        "company:all",
                        "--reason",
                        "drill",
                    ],
                    client=admin_c,
                )
            assert rc == 0 and json.loads(out_buf.getvalue())["scope"] == "company:all"
    finally:
        rt.state.close()
