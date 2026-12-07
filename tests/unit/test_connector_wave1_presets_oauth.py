"""Wave 1 tests for REQ-CONN-01 (Presets + Write-Only Secrets) & REQ-CONN-02 (OAuth 2.1)."""

from __future__ import annotations

import asyncio
import json
import pathlib
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from external.connectors.loader import discover_declarative_presets as discover_connector_presets
from starlette.testclient import TestClient
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.company.connectors.auth import SecretStoreAuthContext
from sourdough.company.connectors.http_client import (
    PinnedSsrfHttpClient,
    SsrfPolicy,
)
from sourdough.company.connectors.oauth_tokens import (
    OAuthTokenManager,
    discover_oauth_metadata,
)
from sourdough.foundation.contracts.connector import OAuthConfig
from sourdough.runtime.secrets.file import FileSecretStore
from sourdough.server import build_control_plane


class _MockOAuthState:
    def __init__(self) -> None:
        self.token_calls = 0
        self.refresh_calls = 0
        self.last_body: dict[str, list[str]] = {}
        self.lock = threading.Lock()


def _start_mock_oauth_server(state: _MockOAuthState) -> tuple[HTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            addr = self.server.server_address
            port = int(addr[1]) if isinstance(addr, tuple) else 0
            base = f"http://127.0.0.1:{port}"
            if self.path == "/mcp/":
                self.send_response(401)
                self.send_header(
                    "WWW-Authenticate",
                    f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource/mcp/"',
                )
                self.end_headers()
                return
            if self.path == "/.well-known/oauth-protected-resource/mcp/":
                body = json.dumps(
                    {
                        "resource": f"{base}/mcp/",
                        "authorization_servers": [f"{base}/as"],
                        "scopes_supported": ["repo", "read:user"],
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/as/.well-known/oauth-authorization-server":
                body = json.dumps(
                    {
                        "issuer": f"{base}/as",
                        "authorization_endpoint": f"{base}/oauth/authorize",
                        "token_endpoint": f"{base}/oauth/token",
                        "scopes_supported": ["repo"],
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            parsed = parse_qs(raw)
            if self.path == "/oauth/token":
                time.sleep(0.05)  # amplify concurrency overlap for single-flight lock proof
                with state.lock:
                    state.token_calls += 1
                    state.last_body = parsed
                    grant = (parsed.get("grant_type") or [""])[0]
                    if grant == "refresh_token":
                        state.refresh_calls += 1
                        tok_num = state.refresh_calls
                        payload = {
                            "access_token": f"fresh-access-{tok_num}",
                            "refresh_token": f"fresh-refresh-{tok_num}",
                            "token_type": "Bearer",
                            "expires_in": 3600,
                        }
                    else:
                        payload = {
                            "access_token": "exchanged-access-token",
                            "refresh_token": "exchanged-refresh-token",
                            "token_type": "Bearer",
                            "expires_in": 3600,
                        }
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def test_prebuilt_preset_catalog_ships_exact_four_wave1_presets(tmp_path: pathlib.Path) -> None:
    presets = discover_connector_presets()
    ids = [p.preset_id for p in presets]
    assert ids == ["github", "nautilus_trader", "mcp", "http_webhook"]
    assert all(p.preset_id != "slack" for p in presets)

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    runtime = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        admin = TestClient(runtime.server.admin_app)
        resp = admin.get("/v1/admin/connectors/catalog")
        assert resp.status_code == 200
        body = resp.json()
        assert [p["preset_id"] for p in body["presets"]] == [
            "github",
            "nautilus_trader",
            "mcp",
            "http_webhook",
        ]
    finally:
        runtime.state.close()


def test_write_only_secrets_file_store_never_echoes(tmp_path: pathlib.Path) -> None:
    sec_dir = tmp_path / "secrets"
    sec_dir.mkdir(mode=0o700)
    data_dir = tmp_path / "data_file"
    data_dir.mkdir()
    (data_dir / "config.json").write_text(
        json.dumps({"secrets": {"backend": "file", "secrets_dir": str(sec_dir)}}),
        encoding="utf-8",
    )
    runtime = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx1"))
    try:
        admin = TestClient(runtime.server.admin_app)
        raw_secret = "ghp_SUPER_SECRET_RAW_TOKEN_987654"
        put_res = admin.put("/v1/admin/secrets/github_pat", json={"value": raw_secret})
        assert put_res.status_code == 200
        put_body = put_res.json()
        assert put_body == {
            "key": "github_pat",
            "secret_ref": "file:github_pat",
            "stored": True,
            "persistent": True,
        }
        assert raw_secret not in put_res.text
        assert (sec_dir / "github_pat").read_text(encoding="utf-8").strip() == raw_secret

        with runtime.state.begin_read() as ro:
            audits = ro.audit.list_entries(limit=20)
        assert any(a.action == "secret.put" and a.resource == "secret:github_pat" for a in audits)
        assert all(raw_secret not in repr(a) for a in audits)

        del_res = admin.delete("/v1/admin/secrets/github_pat")
        assert del_res.status_code == 200 and del_res.json() == {
            "key": "github_pat",
            "deleted": True,
        }
        assert not (sec_dir / "github_pat").exists()
    finally:
        runtime.state.close()


def test_write_only_secrets_falls_back_to_writable_data_dir_when_mount_readonly(
    tmp_path: pathlib.Path,
) -> None:
    ro_dir = tmp_path / "ro_secrets"
    ro_dir.mkdir(mode=0o700)
    (ro_dir / "operator_oauth").write_text("operator-seed-token", encoding="utf-8")
    ro_dir.chmod(0o500)
    rw_dir = tmp_path / "data_secrets"
    try:
        store = FileSecretStore(ro_dir, write_dir=rw_dir)
        assert store.resolve_secret("file:operator_oauth").reveal() == "operator-seed-token"
        ref = store.put_secret("nautilus_api_key", "paper-secret-123")
        assert ref == "file:nautilus_api_key"
        assert store.resolve_secret(ref).reveal() == "paper-secret-123"
        assert (rw_dir / "nautilus_api_key").is_file()
        assert store.delete_secret("nautilus_api_key") is True
        assert not (rw_dir / "nautilus_api_key").exists()
    finally:
        ro_dir.chmod(0o700)


def test_write_only_secrets_guards_ephemeral_env_backend(tmp_path: pathlib.Path) -> None:
    data_env = tmp_path / "data_env"
    data_env.mkdir()
    (data_env / "config.json").write_text(
        json.dumps({"secrets": {"backend": "env"}}), encoding="utf-8"
    )
    rt_env = build_control_plane(data_env, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx2"))
    try:
        admin_env = TestClient(rt_env.server.admin_app)
        assert admin_env.put("/v1/admin/secrets/temp_key", json={"value": "val"}).status_code in {
            409,
            412,
        }
        allowed = admin_env.put(
            "/v1/admin/secrets/temp_key", json={"value": "val", "allow_ephemeral": True}
        )
        assert allowed.status_code == 200 and allowed.json()["persistent"] is False
        admin_env.delete("/v1/admin/secrets/temp_key")
    finally:
        rt_env.state.close()


def test_auth_context_injects_only_access_token_from_oauth_json(tmp_path: pathlib.Path) -> None:
    sec_dir = tmp_path / "sec"
    sec_dir.mkdir(mode=0o700)
    store = FileSecretStore(sec_dir)
    envelope = {
        "access_token": "tok-access-only-123",
        "refresh_token": "tok-refresh-NEVER-LEAK-999",
        "token_type": "Bearer",
        "expires_at_ns": time.time_ns() + 3600 * 1_000_000_000,
    }
    ref = store.put_secret("oauth_github", json.dumps(envelope))
    auth = SecretStoreAuthContext(auth_kind="oauth2", secret_store=store, secret_ref=ref)
    headers: dict[str, str] = {}
    auth.apply_outbound_headers(headers)
    assert headers["Authorization"] == "Bearer tok-access-only-123"
    assert "NEVER-LEAK" not in headers["Authorization"]


@pytest.mark.asyncio
async def test_oauth_discovery_and_single_flight_refresh(tmp_path: pathlib.Path) -> None:
    mock_state = _MockOAuthState()
    srv, base_url = _start_mock_oauth_server(mock_state)
    try:
        http = PinnedSsrfHttpClient(
            SsrfPolicy(allowed_hosts=("127.0.0.1",), allow_http=True, allow_private_ips=True)
        )
        discovered = await discover_oauth_metadata(f"{base_url}/mcp/", http=http)
        assert discovered is not None
        assert discovered.authorize_url == f"{base_url}/oauth/authorize"
        assert discovered.token_url == f"{base_url}/oauth/token"
        assert discovered.resource == f"{base_url}/mcp/" and "repo" in discovered.scopes

        sec_dir = tmp_path / "sec"
        sec_dir.mkdir(mode=0o700)
        store = FileSecretStore(sec_dir)
        ref = store.put_secret(
            "oauth_conn",
            json.dumps(
                {
                    "access_token": "expired-access",
                    "refresh_token": "seed-refresh-token",
                    "token_type": "Bearer",
                    "expires_at_ns": time.time_ns() - 10 * 1_000_000_000,
                }
            ),
        )
        mgr = OAuthTokenManager(store)
        oauth_cfg = OAuthConfig(
            authorize_url=f"{base_url}/oauth/authorize",
            token_url=f"{base_url}/oauth/token",
            scopes=("repo",),
            client_id="sourdough-test-client",
            resource=f"{base_url}/mcp/",
        )
        results = await asyncio.gather(
            *[mgr.ensure_fresh_token(secret_ref=ref, oauth=oauth_cfg, http=http) for _ in range(5)]
        )
        assert results.count(True) == 1 and mock_state.refresh_calls == 1
        updated = json.loads(store.resolve_secret(ref).reveal())
        assert updated["access_token"] == "fresh-access-1"
        assert updated["refresh_token"] == "fresh-refresh-1"
    finally:
        srv.shutdown()
        srv.server_close()


def test_admin_oauth_start_and_callback_persists_envelope(tmp_path: pathlib.Path) -> None:
    mock_state = _MockOAuthState()
    srv, base_url = _start_mock_oauth_server(mock_state)
    sec_dir = tmp_path / "sec"
    sec_dir.mkdir(mode=0o700)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "config.json").write_text(
        json.dumps({"secrets": {"backend": "file", "secrets_dir": str(sec_dir)}}),
        encoding="utf-8",
    )
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        admin = TestClient(rt.server.admin_app)
        reg = admin.post(
            "/v1/admin/connectors",
            json={
                "name": "github_oauth",
                "adapter_type": "mcp",
                "environment": "sandbox",
                "auth_kind": "oauth2",
                "inbound_mode": "none",
                "call_policy": {
                    "allowed_hosts": ["127.0.0.1"],
                    "allow_http": True,
                    "allow_private_ips": True,
                },
                "config": {
                    "server_url": f"{base_url}/mcp/",
                    "oauth_client_id": "sourdough-cli",
                },
                "auto_sync": False,
            },
        )
        assert reg.status_code == 201
        redir = "http://127.0.0.1:8080/oauth/callback?connector=github_oauth"
        start_data = admin.post(
            "/v1/admin/connectors/github_oauth/oauth/start", json={"redirect_uri": redir}
        ).json()
        qs = parse_qs(urlparse(start_data["authorize_url"]).query)
        assert qs["code_challenge_method"] == ["S256"] and qs["resource"] == [f"{base_url}/mcp/"]

        cb = admin.post(
            "/v1/admin/connectors/github_oauth/oauth/callback",
            json={"code": "auth-code-xyz", "state": start_data["state"], "redirect_uri": redir},
        )
        assert cb.status_code == 200 and cb.json()["connected"] is True
        assert "exchanged-access-token" not in cb.text
        gh = next(
            c
            for c in admin.get("/v1/admin/connectors").json()["connectors"]
            if c["name"] == "github_oauth"
        )
        assert gh["secret_present"] is True
    finally:
        rt.state.close()
        srv.shutdown()
        srv.server_close()
