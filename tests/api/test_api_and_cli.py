"""Split-listener HTTP/SSE API, security boundary, `llm-proxy`, and CLI integration tests."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import http.server
import json
import stat
import threading
from typing import TYPE_CHECKING

import httpx
import pytest

from sourdough.api.auth import load_or_create_host_token
from sourdough.api.control_app import create_control_app
from sourdough.api.worker_app import create_worker_app
from sourdough.cli import main as cli_main
from sourdough.company.events import EventBroker
from sourdough.company.runtime import ActiveRunContext, CompanyRuntime
from sourdough.domain.clock import FakeClock
from sourdough.domain.errors import ForbiddenError
from sourdough.domain.ids import new_ephemeral_token
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.egress.llm_proxy import LlmBudgetProxy, RegisteredProxyGrant
from sourdough.platform.egress.ssrf import SsrfPolicy
from sourdough.platform.harnesses.runner import HarnessWorker, build_default_registry
from sourdough.platform.sandbox.host_os import HostOsSandboxProvider
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber
from sourdough.server import ServerConfig, SourdoughServer, build_sandbox_provider

if TYPE_CHECKING:
    import pathlib


def _make_apps(
    tmp_path: pathlib.Path,
    *,
    llm_overrides: dict[str, str] | None = None,
) -> tuple[CompanyRuntime, str, httpx.AsyncClient, httpx.AsyncClient]:
    cdir = tmp_path / "node"
    cdir.mkdir(parents=True, exist_ok=True)
    token = load_or_create_host_token(cdir)
    mode = stat.S_IMODE((cdir / "host.token").stat().st_mode)
    assert mode == 0o600
    db = CompanyDatabase(cdir)
    scrubber = SecretScrubber()
    secrets = LocalAesGcmSecretStore(cdir)
    ssrf = SsrfPolicy(is_production=False, allow_dev_loopback=True, allow_private_hosts=True)
    sandbox = HostOsSandboxProvider(company_dir=cdir, is_production=False)
    llm_proxy = LlmBudgetProxy(
        ssrf_policy=ssrf, scrubber=scrubber, base_url_overrides=llm_overrides
    )
    worker = HarnessWorker(
        sandbox=sandbox,
        scrubber=scrubber,
        registry=build_default_registry(),
        llm_proxy=llm_proxy,
    )
    rt = CompanyRuntime(
        company_dir=cdir,
        db=db,
        clock=FakeClock(dt.datetime(2026, 7, 1, 12, 0, 0, tzinfo=dt.UTC)),
        secret_store=secrets,
        scrubber=scrubber,
        sandbox=sandbox,
        worker=worker,
        llm_proxy=llm_proxy,
        ssrf_policy=ssrf,
        events=EventBroker(),
    )
    ctrl_app = create_control_app(rt, host_token=token)
    wrk_app = create_worker_app(rt)
    ctrl_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=ctrl_app),
        base_url="http://127.0.0.1:4310",
    )
    wrk_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=wrk_app),
        base_url="http://127.0.0.1:4311",
    )
    return rt, token, ctrl_client, wrk_client


def _start_stub_llm() -> tuple[http.server.ThreadingHTTPServer, str, list[dict[str, str]]]:
    seen_headers: list[dict[str, str]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            seen_headers.append(dict(self.headers.items()))
            body = json.dumps(
                {
                    "id": "resp_1",
                    "usage": {"input_tokens": 100, "output_tokens": 50},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{port}", seen_headers


@pytest.mark.asyncio
async def test_split_listeners_auth_host_origin_hmac_and_sse(tmp_path: pathlib.Path) -> None:
    """Verify split-listener isolation, Host/Origin/Bearer checks, raw-body HMAC, and SSE replay."""
    rt, token, ctrl, wrk = _make_apps(tmp_path)
    auth = {"Authorization": f"Bearer {token}"}
    try:
        # 1) Healthz works; missing/wrong auth rejected; Host/Origin denied
        assert (await ctrl.get("/healthz")).status_code == 200
        assert (await ctrl.get("/api/v1/briefing")).status_code == 401
        assert (
            await ctrl.get("/api/v1/briefing", headers={"Authorization": "Bearer wrong"})
        ).status_code == 401
        assert (
            await ctrl.get("/api/v1/briefing", headers={**auth, "Host": "evil.example:4310"})
        ).status_code == 403
        assert (
            await ctrl.get("/api/v1/briefing", headers={**auth, "Origin": "https://evil.example"})
        ).status_code == 403

        # 2) Worker Plane strictly denies Control Plane endpoints with 404
        assert (await wrk.get("/api/v1/briefing", headers=auth)).status_code == 404
        assert (await wrk.get("/healthz")).status_code == 404
        assert (await wrk.get("/openapi.json")).status_code == 404

        # 3) StrictModel extra="forbid" returns 422
        r_bad = await ctrl.post(
            "/api/v1/company/init", headers=auth, json={"name": "Acme", "unknown_field": 1}
        )
        assert r_bad.status_code == 422

        # 4) Company lifecycle + duplicate 409 + Agent + Work + Steer + Cancel
        r_init = await ctrl.post("/api/v1/company/init", headers=auth, json={"name": "Acme"})
        assert r_init.status_code == 201
        assert (
            await ctrl.post("/api/v1/company/init", headers=auth, json={"name": "Acme 2"})
        ).status_code == 409

        r_ag = await ctrl.post(
            "/api/v1/agents",
            headers=auth,
            json={
                "slug": "lead",
                "name": "Lead",
                "mandate": "Own shipping",
                "harness": "scripted",
                "model": "scripted-v1",
            },
        )
        assert r_ag.status_code == 201
        ag_id = r_ag.json()["agent_id"]

        r_wk = await ctrl.post(
            "/api/v1/work",
            headers=auth,
            json={"title": "Ship v1", "instructions": "Build", "agent_id": ag_id},
        )
        assert r_wk.status_code == 201
        wk_id = r_wk.json()["work_id"]
        assert (
            await ctrl.post(f"/api/v1/work/{wk_id}/steer", headers=auth, json={"note": "Use v2"})
        ).status_code == 200
        assert (await ctrl.get(f"/api/v1/work/{wk_id}", headers=auth)).status_code == 200
        assert (
            await ctrl.post(f"/api/v1/work/{wk_id}/cancel", headers=auth, json={"reason": "Done"})
        ).status_code == 200

        # 5) Raw-body HMAC-verified POST /api/v1/signals + dedup
        assert (
            await ctrl.post(
                "/api/v1/secrets",
                headers=auth,
                json={"slug": "wh_sec", "scope": "connector", "plaintext": "top-hmac-key"},
            )
        ).status_code == 201
        assert (
            await ctrl.post(
                "/api/v1/connectors",
                headers=auth,
                json={
                    "slug": "github",
                    "kind": "http",
                    "base_url": "https://api.github.com",
                    "webhook_secret_slug": "wh_sec",
                },
            )
        ).status_code == 201
        raw_sig_body = b'{"connector_slug":"github","external_event_id":"gh-1","payload":{"ok":1}}'
        # Missing signature -> 401
        r_no_sig = await ctrl.post(
            "/api/v1/signals",
            headers={**auth, "Content-Type": "application/json"},
            content=raw_sig_body,
        )
        assert r_no_sig.status_code == 401
        ts = str(int(rt.clock.now().timestamp()))
        mac = hmac.new(
            b"top-hmac-key", f"{ts}.".encode() + raw_sig_body, hashlib.sha256
        ).hexdigest()
        r_ok_sig = await ctrl.post(
            "/api/v1/signals",
            headers={
                **auth,
                "Content-Type": "application/json",
                "X-Sourdough-Timestamp": ts,
                "X-Sourdough-Signature": f"sha256={mac}",
            },
            content=raw_sig_body,
        )
        assert r_ok_sig.status_code == 201
        assert r_ok_sig.json()["duplicate"] is False

        # 6) SSE Last-Event-ID replay via sse-starlette
        r_sse = await ctrl.get(
            "/api/v1/events?max_events=2",
            headers={**auth, "Last-Event-ID": "0"},
        )
        assert r_sse.status_code == 200
        assert "event:" in r_sse.text
        assert "id: 1" in r_sse.text
    finally:
        await ctrl.aclose()
        await wrk.aclose()
        rt.db.close()


@pytest.mark.asyncio
async def test_worker_plane_mcp_and_llm_proxy_zero_ms_revocation(tmp_path: pathlib.Path) -> None:
    """Verify Worker Plane `/mcp` JSON-RPC and `/llm-proxy` injection + `0ms` revocation."""
    stub_srv, stub_url, seen_headers = _start_stub_llm()
    rt, token, ctrl, wrk = _make_apps(tmp_path, llm_overrides={"openai": stub_url})
    auth = {"Authorization": f"Bearer {token}"}
    try:
        assert (
            await ctrl.post("/api/v1/company/init", headers=auth, json={"name": "Proxy Co"})
        ).status_code == 201
        ag = (
            await ctrl.post(
                "/api/v1/agents",
                headers=auth,
                json={
                    "slug": "dev",
                    "name": "Dev",
                    "mandate": "Code",
                    "harness": "codex",
                    "model": "gpt-4o-mini",
                },
            )
        ).json()
        wk = (
            await ctrl.post(
                "/api/v1/work",
                headers=auth,
                json={"title": "Test proxy", "instructions": "Run", "agent_id": ag["agent_id"]},
            )
        ).json()

        # Register ephemeral MCP + LLM proxy grants
        mcp_tok = new_ephemeral_token()
        proxy_tok = new_ephemeral_token()
        rt.mcp_tokens.register(
            ActiveRunContext(
                token=mcp_tok,
                run_id="run_test_1",
                work_id=wk["work_id"],
                agent_id=ag["agent_id"],
                agent_slug="dev",
                workspace_id=str(wk["workspace_id"]),
                workspace_slug="company",
                mode="execute",
                base_sha="a" * 40,
                work_clone_dir=tmp_path,
                company_clone_dir=None,
                trace_id="0" * 32,
            )
        )
        rt.llm_proxy.register_run(
            RegisteredProxyGrant(
                token=proxy_tok,
                run_id="run_test_1",
                work_id=wk["work_id"],
                agent_id=ag["agent_id"],
                provider="openai",
                model="gpt-4o-mini",
                secret_plaintext="sk-real-server-secret",
                budget_remaining_micros=5_000_000,
            )
        )

        # /mcp initialize + notifications/initialized (202) + ping + tools/list
        r_init = await wrk.post(
            "/mcp",
            headers={"Authorization": f"Bearer {mcp_tok}"},
            json={"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}},
        )
        assert r_init.status_code == 200
        assert r_init.json()["result"]["serverInfo"]["name"] == "sourdough"

        r_notif = await wrk.post(
            "/mcp",
            headers={"Authorization": f"Bearer {mcp_tok}"},
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert r_notif.status_code == 202
        assert r_notif.content == b""

        r_unauth_notif = await wrk.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert r_unauth_notif.status_code == 401

        r_ping = await wrk.post(
            "/mcp",
            headers={"Authorization": f"Bearer {mcp_tok}"},
            json={"jsonrpc": "2.0", "id": 99, "method": "ping"},
        )
        assert r_ping.status_code == 200
        assert r_ping.json() == {"jsonrpc": "2.0", "id": 99, "result": {}}

        r_mcp = await wrk.post(
            "/mcp",
            headers={"Authorization": f"Bearer {mcp_tok}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert r_mcp.status_code == 200
        names = {t["name"] for t in r_mcp.json()["result"]["tools"]}
        assert "sourdough_submit" not in names
        assert "sourdough_wait" in names

        # Worker Plane Git Smart-HTTP requires Bearer token and enforces 0ms pause
        assert (
            await wrk.get("/git/company.git/info/refs?service=git-upload-pack")
        ).status_code == 401
        r_git = await wrk.get(
            "/git/company.git/info/refs?service=git-upload-pack",
            headers={"Authorization": f"Bearer {mcp_tok}"},
        )
        assert r_git.status_code == 200
        assert b"service=git-upload-pack" in r_git.content

        # /llm-proxy forwards allowlisted inference path and injects real server secret
        r_ok = await wrk.post(
            "/llm-proxy/openai/v1/responses",
            headers={"Authorization": f"Bearer {proxy_tok}"},
            json={"model": "gpt-4o-mini", "input": "hi"},
        )
        assert r_ok.status_code == 200
        assert seen_headers
        assert seen_headers[0].get("Authorization") == "Bearer sk-real-server-secret"

        # Non-inference path (/v1/files) blocked with 403
        r_forbid = await wrk.post(
            "/llm-proxy/openai/v1/files",
            headers={"Authorization": f"Bearer {proxy_tok}"},
            json={},
        )
        assert r_forbid.status_code == 403

        # 0ms Company Pause revokes BOTH MCP and LLM proxy tokens immediately
        assert (
            await ctrl.post("/api/v1/company/pause", headers=auth, json={"reason": "Stop now"})
        ).status_code == 200
        assert (
            await wrk.post(
                "/mcp",
                headers={"Authorization": f"Bearer {mcp_tok}"},
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
        ).status_code == 401
        assert (
            await wrk.post(
                "/llm-proxy/openai/v1/responses",
                headers={"Authorization": f"Bearer {proxy_tok}"},
                json={"model": "gpt-4o-mini", "input": "hi"},
            )
        ).status_code == 401
    finally:
        stub_srv.shutdown()
        await ctrl.aclose()
        await wrk.aclose()
        rt.db.close()


def test_production_sandbox_fail_closed(tmp_path: pathlib.Path) -> None:
    """`ENV=production` rejects `host` and `container` sandboxes unconditionally."""
    with pytest.raises(ForbiddenError):
        build_sandbox_provider(
            ServerConfig(company_dir=tmp_path, sandbox="host", is_production=True),
            company_tag="prod",
        )
    with pytest.raises(ForbiddenError):
        build_sandbox_provider(
            ServerConfig(
                company_dir=tmp_path,
                sandbox="container",
                worker_user="nobody",
                is_production=True,
            ),
            company_tag="prod",
        )


@pytest.mark.asyncio
async def test_live_server_and_cli_roundtrip(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Start live dual-listener `SourdoughServer` on ephemeral ports and drive via `cli.main`."""
    cdir = tmp_path / "live_node"
    srv = SourdoughServer(
        ServerConfig(
            company_dir=cdir,
            control_port=0,
            worker_port=0,
            sandbox="host",
            allow_dev_loopback=True,
            log_level="warning",
        )
    )
    await srv.start()
    try:
        base_args = ["--company-dir", str(cdir), "--url", srv.control_url]
        rc_init = await asyncio.to_thread(cli_main, [*base_args, "init", "--name", "CLI Bakery"])
        assert rc_init == 0
        out_init = json.loads(capsys.readouterr().out)
        assert out_init["name"] == "CLI Bakery"

        rc_ag = await asyncio.to_thread(
            cli_main,
            [
                *base_args,
                "agent",
                "add",
                "--slug",
                "baker",
                "--mandate",
                "Bake",
                "--harness",
                "scripted",
                "--model",
                "scripted-v1",
            ],
        )
        assert rc_ag == 0
        capsys.readouterr()

        rc_br = await asyncio.to_thread(cli_main, [*base_args, "briefing"])
        assert rc_br == 0
        brief = json.loads(capsys.readouterr().out)
        assert brief["company_name"] == "CLI Bakery"
        assert brief["status"] == "active"

        # Piped non-TTY stdin works cleanly for `sourdough secret set`
        import io
        import sys as _sys

        orig_stdin = _sys.stdin
        _sys.stdin = io.StringIO("sk-piped-test-key\n")
        try:
            rc_sec = await asyncio.to_thread(
                cli_main,
                [*base_args, "secret", "set", "--slug", "openai", "--scope", "llm_provider"],
            )
        finally:
            _sys.stdin = orig_stdin
        assert rc_sec == 0
        sec_out = json.loads(capsys.readouterr().out)
        assert sec_out["slug"] == "openai"
        assert sec_out["scope"] == "llm_provider"

        # HTTP connector CLI exposes and forwards --allow-method and --allow-path
        rc_conn = await asyncio.to_thread(
            cli_main,
            [
                *base_args,
                "connector",
                "add",
                "--slug",
                "ext-http",
                "--kind",
                "http",
                "--base-url",
                "https://api.example.com",
                "--allow-host",
                "api.example.com",
                "--allow-method",
                "GET",
                "--allow-path",
                "/v1/**",
            ],
        )
        assert rc_conn == 0
        conn_out = json.loads(capsys.readouterr().out)
        assert conn_out["allowed_methods"] == ["GET"]
        assert conn_out["allowed_paths"] == ["/v1/**"]

        rc_pa = await asyncio.to_thread(cli_main, [*base_args, "pause", "--reason", "Lunch"])
        assert rc_pa == 0
        assert json.loads(capsys.readouterr().out)["status"] == "paused"

        rc_rs = await asyncio.to_thread(cli_main, [*base_args, "resume"])
        assert rc_rs == 0
        assert json.loads(capsys.readouterr().out)["status"] == "active"
    finally:
        await srv.stop()


@pytest.mark.asyncio
async def test_run_prompt_modes_and_verification_skill_frontmatter(tmp_path: pathlib.Path) -> None:
    """Prompt dispatches all 3 WorkModes cleanly and `verification` skill passes frontmatter."""
    import dataclasses

    from sourdough.company.company import DEFAULT_VERIFICATION_SKILL
    from sourdough.company.memory import validate_skill_frontmatter
    from sourdough.company.runtime import row_to_agent, row_to_work
    from sourdough.company.scheduler import _build_run_prompt
    from sourdough.platform.egress.ssrf import SsrfPolicy, build_pinned_async_client

    validate_skill_frontmatter("skills/verification/SKILL.md", DEFAULT_VERIFICATION_SKILL)
    async with build_pinned_async_client(
        allowed_hosts=("mcp.example.com",),
        policy=SsrfPolicy(is_production=False),
        timeout_seconds=90.0,
        connect_timeout_seconds=20.0,
    ) as client:
        assert client.timeout.connect == 20.0
        assert client.timeout.read == 90.0

    rt, token, ctrl, wrk = _make_apps(tmp_path)
    auth = {"Authorization": f"Bearer {token}"}
    try:
        assert (
            await ctrl.post("/api/v1/company/init", headers=auth, json={"name": "Prompt Co"})
        ).status_code == 201
        ag = (
            await ctrl.post(
                "/api/v1/agents",
                headers=auth,
                json={
                    "slug": "dev",
                    "name": "Dev",
                    "mandate": "Ship verified work.",
                    "harness": "codex",
                    "model": "gpt-6.2-sol",
                },
            )
        ).json()
        wk = (
            await ctrl.post(
                "/api/v1/work",
                headers=auth,
                json={
                    "title": "Inspect records",
                    "instructions": "Inspect records",
                    "agent_id": ag["agent_id"],
                },
            )
        ).json()
        ag_row = rt.db.fetchone("SELECT * FROM agents WHERE agent_id = ?", (ag["agent_id"],))
        wk_row = rt.db.fetchone("SELECT * FROM work WHERE work_id = ?", (wk["work_id"],))
        assert ag_row is not None
        assert wk_row is not None
        ag_rec = row_to_agent(dict(ag_row))
        wk_rec = row_to_work(dict(wk_row))

        exec_prompt = await _build_run_prompt(rt, work=wk_rec, agent=ag_rec)
        assert "# Operating Discipline" in exec_prompt

        audit_prompt = await _build_run_prompt(
            rt, work=dataclasses.replace(wk_rec, mode="audit"), agent=ag_rec
        )
        assert "# Clean-Room Audit Mode" in audit_prompt
        assert "# Operating Discipline" not in audit_prompt

        iso_prompt = await _build_run_prompt(
            rt, work=dataclasses.replace(wk_rec, mode="isolated_research"), agent=ag_rec
        )
        assert "# Isolated Research Mode" in iso_prompt
        assert "sourdough_record_finding" in iso_prompt
        assert "# Operating Discipline" not in iso_prompt

        scripted_prompt = await _build_run_prompt(
            rt, work=wk_rec, agent=dataclasses.replace(ag_rec, harness="scripted")
        )
        assert scripted_prompt == "Inspect records"
    finally:
        await ctrl.aclose()
        await wrk.aclose()
        rt.db.close()


@pytest.mark.asyncio
async def test_worker_plane_ext_mcp_unwraps_clean_content_and_propagates_errors(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ext__*` returns clean scrubbed MCP content & isError while persisting full SQLite ledger."""
    from sourdough.company.mcp_tools import _format_ext_mcp_result
    from sourdough.company.outbound import create_connector
    from sourdough.domain.errors import ExternalGatewayError

    rt, token, ctrl, wrk = _make_apps(tmp_path)
    auth = {"Authorization": f"Bearer {token}"}
    try:
        assert (
            await ctrl.post("/api/v1/company/init", headers=auth, json={"name": "MCP Co"})
        ).status_code == 201
        ag = (
            await ctrl.post(
                "/api/v1/agents",
                headers=auth,
                json={
                    "slug": "dev",
                    "name": "Dev",
                    "mandate": "Ship verified work.",
                    "harness": "codex",
                    "model": "gpt-6.2-sol",
                },
            )
        ).json()
        wk = (
            await ctrl.post(
                "/api/v1/work",
                headers=auth,
                json={
                    "title": "Query data",
                    "instructions": "Inspect records",
                    "agent_id": ag["agent_id"],
                },
            )
        ).json()

        create_connector(
            rt,
            slug="demo",
            kind="mcp",
            base_url="https://mcp.example.com/mcp",
            allowed_hosts=("mcp.example.com",),
            allowed_tools=("query", "approve_write"),
            operation_rules=(
                {"tool_name": "query", "action_risk": "read", "requires_approval": False},
                {
                    "tool_name": "approve_write",
                    "action_risk": "external_write",
                    "requires_approval": True,
                },
            ),
        )
        rt.scrubber.register_secret("sec_live", "top-secret-token-xyz")
        mcp_tok = new_ephemeral_token()
        rt.mcp_tokens.register(
            ActiveRunContext(
                token=mcp_tok,
                run_id="run_ext_1",
                work_id=wk["work_id"],
                agent_id=ag["agent_id"],
                agent_slug="dev",
                workspace_id=str(wk["workspace_id"]),
                workspace_slug="company",
                mode="execute",
                base_sha="a" * 40,
                work_clone_dir=tmp_path,
                company_clone_dir=None,
                trace_id="0" * 32,
            )
        )
        with rt.db.write_tx() as tx:
            tx.execute(
                "UPDATE work SET status = 'running' WHERE work_id = ?",
                (wk["work_id"],),
            )
            tx.execute(
                """
                INSERT INTO runs
                  (run_id, work_id, agent_id, harness, model, mode, status,
                   trace_id, started_at, cost_basis)
                VALUES (?, ?, ?, 'codex', 'gpt-6.2-sol', 'execute', 'running', ?, ?, ?)
                """,
                (
                    "run_ext_1",
                    wk["work_id"],
                    ag["agent_id"],
                    "0" * 32,
                    rt.now_iso(),
                    "unpriced_tokens",
                ),
            )

        mode_state = {"case": "ok"}

        async def _fake_call_mcp(*_a: object, **_kw: object) -> dict[str, object]:
            if mode_state["case"] == "ok":
                return {
                    "is_error": False,
                    "content": ['{"rows":[1,2]} top-secret-token-xyz'],
                }
            if mode_state["case"] == "upstream_err":
                return {"is_error": True, "content": ["upstream syntax error"]}
            if mode_state["case"] == "blank_err":
                return {"is_error": True, "content": ["   "]}
            raise ExternalGatewayError("mcp_call_failed", "gateway timeout")

        monkeypatch.setattr("sourdough.company.outbound.call_mcp_tool", _fake_call_mcp)
        hdrs = {"Authorization": f"Bearer {mcp_tok}"}

        # 1) Succeeded call unwraps content directly, scrubs secrets, and persists full SQLite row
        r_ok = await wrk.post(
            "/mcp",
            headers=hdrs,
            json={
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "ext__demo__query", "arguments": {"sql": "SELECT 1"}},
            },
        )
        assert r_ok.status_code == 200
        res_ok = r_ok.json()["result"]
        assert res_ok["isError"] is False
        assert res_ok["content"] == [{"type": "text", "text": '{"rows":[1,2]} [REDACTED]'}]
        row_ok = rt.db.fetchone("SELECT status, path FROM external_actions WHERE path = 'query'")
        assert row_ok is not None
        assert row_ok["status"] == "succeeded"

        # 2) Upstream MCP isError=True propagates isError=True with clean text
        mode_state["case"] = "upstream_err"
        r_uerr = await wrk.post(
            "/mcp",
            headers=hdrs,
            json={
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "ext__demo__query", "arguments": {"sql": "BAD"}},
            },
        )
        assert r_uerr.status_code == 200
        assert r_uerr.json()["result"] == {
            "content": [{"type": "text", "text": "upstream syntax error"}],
            "isError": True,
        }

        # 3) Blank upstream error falls back to structured envelope with external_action_id
        mode_state["case"] = "blank_err"
        r_berr = await wrk.post(
            "/mcp",
            headers=hdrs,
            json={
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {"name": "ext__demo__query", "arguments": {"sql": "BLANK"}},
            },
        )
        berr_res = r_berr.json()["result"]
        assert berr_res["isError"] is True
        assert json.loads(berr_res["content"][0]["text"])["external_action_id"].startswith("act_")

        # 4) Gateway transport failure returns compact error envelope with isError=True
        mode_state["case"] = "gateway_err"
        r_gerr = await wrk.post(
            "/mcp",
            headers=hdrs,
            json={
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {"name": "ext__demo__query", "arguments": {"sql": "SLOW"}},
            },
        )
        res_gerr = r_gerr.json()["result"]
        assert res_gerr["isError"] is True
        gerr_body = json.loads(res_gerr["content"][0]["text"])
        assert gerr_body["status"] == "failed"
        assert "gateway timeout" in gerr_body["error"]

        # 5) Approval-gated write returns compact `held` envelope with isError=False
        r_held = await wrk.post(
            "/mcp",
            headers=hdrs,
            json={
                "jsonrpc": "2.0",
                "id": 14,
                "method": "tools/call",
                "params": {"name": "ext__demo__approve_write", "arguments": {"x": 1}},
            },
        )
        res_held = r_held.json()["result"]
        assert res_held["isError"] is False
        held_body = json.loads(res_held["content"][0]["text"])
        assert held_body["status"] == "held"
        assert held_body["external_action_id"].startswith("act_")

        # 6) Non-success terminal/uncertain statuses propagate isError accurately
        base_env = {"external_action_id": "act_1", "idempotency_key": "k1"}
        assert _format_ext_mcp_result(rt, {**base_env, "status": "unknown"})["isError"] is True
        assert _format_ext_mcp_result(rt, {**base_env, "status": "cancelled"})["isError"] is True
        assert (
            _format_ext_mcp_result(
                rt, {**base_env, "status": "reconciled", "reconcile_probe_status": "matched_failed"}
            )["isError"]
            is True
        )
        assert (
            _format_ext_mcp_result(
                rt,
                {**base_env, "status": "reconciled", "reconcile_probe_status": "matched_committed"},
            )["isError"]
            is False
        )
    finally:
        await ctrl.aclose()
        await wrk.aclose()
        rt.db.close()
