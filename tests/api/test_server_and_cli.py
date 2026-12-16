"""Real-substrate tests for L3 `server.py` and `cli.py`."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import shutil
import signal
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING

import httpx
import pytest

from sourdough import server as srv_mod
from sourdough.cli import main as cli_main
from sourdough.domain.clock import now_utc_str
from sourdough.domain.errors import ForbiddenError, ValidationError
from sourdough.server import build_runtime, serve_company
from tests.sandbox_helpers import LocalSubprocessSandbox

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Callable


class _PortableHostSandbox(LocalSubprocessSandbox):
    """Fallback host sandbox stub for Linux CI runners without `bwrap` installed."""

    def __init__(self, *, company_dir: pathlib.Path, is_production: bool = False) -> None:
        _ = (company_dir, is_production)


def _ensure_portable_host_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform.startswith("linux") and shutil.which("bwrap") is None:
        monkeypatch.setattr(srv_mod, "HostOsSandboxProvider", _PortableHostSandbox)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_production_env_rejects_host_os_sandbox_without_mutating_disk(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_dir = tmp_path / "prod_co"
    monkeypatch.setenv("ENV", "production")
    with pytest.raises(ForbiddenError) as exc:
        build_runtime(
            target_dir,
            control_url="http://127.0.0.1:4310",
            worker_url="http://127.0.0.1:4311",
            sandbox_mode="host",
        )
    assert exc.value.code == "production_sandbox_required"
    assert not target_dir.exists()
    assert not (target_dir / "host.token").exists()


async def test_server_rejects_wildcard_or_public_worker_host_and_invalid_ports(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_dir = tmp_path / "bad_bind"
    for bad_host in ("0.0.0.0", "8.8.8.8", "localhost", "224.0.0.1"):
        with pytest.raises(ValidationError) as exc:
            await serve_company(target_dir, worker_host=bad_host, sandbox_mode="host")
        assert exc.value.code == "invalid_worker_host"
    with pytest.raises(ValidationError) as exc_p:
        await serve_company(target_dir, control_port=70000, sandbox_mode="host")
    assert exc_p.value.code == "invalid_port"
    # OCI mode (explicit or ENV=production + auto) MUST refuse loopback worker_host/worker_url!
    with pytest.raises(ValidationError) as exc_oci:
        await serve_company(target_dir, worker_host="127.0.0.1", sandbox_mode="oci")
    assert exc_oci.value.code == "oci_worker_host_loopback"
    monkeypatch.setenv("ENV", "production")
    with pytest.raises(ValidationError) as exc_prod_oci:
        await serve_company(target_dir, worker_host="127.0.0.1", sandbox_mode="auto")
    assert exc_prod_oci.value.code == "oci_worker_host_loopback"
    with pytest.raises(ValidationError) as exc_rt_oci:
        build_runtime(
            target_dir,
            control_url="http://127.0.0.1:4310",
            worker_url="http://127.0.0.1:4311",
            sandbox_mode="auto",
        )
    assert exc_rt_oci.value.code == "oci_worker_host_loopback"
    assert srv_mod._validate_worker_host("172.18.0.1", require_non_loopback=True) == "172.18.0.1"
    assert not target_dir.exists()


async def test_runtime_shutdown_drains_inflight_egress_before_closing_db(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_portable_host_sandbox(monkeypatch)
    started = threading.Event()

    class _SlowHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length) if length else b""
            started.set()
            time.sleep(2.0)
            self.send_response(200)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    rt = build_runtime(
        tmp_path,
        control_url="http://127.0.0.1:4310",
        worker_url="http://127.0.0.1:4311",
        sandbox_mode="host",
        allow_dev_loopback=True,
    )
    try:
        await rt.company.init_company(
            name="Drain Co",
            charter_md="# Drain Co\n",
            policy={
                "financial_auto_approve_micros": 1_000_000,
                "financial_monthly_limit_micros": 10_000_000,
            },
        )
        ag = rt.company.create_agent(slug="ops", name="Ops", harness="scripted", model="m")
        aid = str(ag["agent_id"])
        rt.connectors.create_connector(
            slug="slow",
            kind="http",
            base_url=f"http://127.0.0.1:{port}",
            allowed_hosts=("127.0.0.1",),
            allowed_methods=("POST",),
            allowed_paths=("/v1/*",),
            operation_rules=[
                {
                    "action_risk": "financial",
                    "methods": ["POST"],
                    "path_globs": ["/v1/*"],
                    "amount_field": "amt",
                }
            ],
        )
        base = rt.git_ws.main_sha()
        now = now_utc_str(rt.company.clock)
        with rt.db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "base_sha, status, created_at, updated_at) "
                "VALUES ('tsk_d', ?, 'standard', 2, 0, 'D', 'I', ?, 'running', ?, ?)",
                (aid, base, now, now),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                "status, started_at, cost_basis, log_path) "
                "VALUES ('ses_d', 'tsk_d', ?, 'scripted', 'm', 'standard', 'running', ?, "
                "'exact_proxy', '/tmp/s')",
                (aid, now),
            )
        call_task = asyncio.create_task(
            rt.outbound.execute_outbound_action(
                session_id="ses_d",
                task_id="tsk_d",
                agent_id=aid,
                connector_slug="slow",
                client_call_id="slow-shutdown",
                method="POST",
                path="/v1/orders",
                body={"amt": 100},
            )
        )
        for _ in range(40):
            if started.is_set():
                break
            await asyncio.sleep(0.05)
        assert started.is_set()
        await rt.shutdown()
        with pytest.raises(asyncio.CancelledError):
            await call_task
        # Verify shutdown settled external_action to 'unknown' BEFORE db closed (re-open to check).
        rt2 = build_runtime(
            tmp_path,
            control_url="http://127.0.0.1:4310",
            worker_url="http://127.0.0.1:4311",
            sandbox_mode="host",
            allow_dev_loopback=True,
        )
        try:
            page = rt2.proposals.list_external_actions(task_id="tsk_d")
            rows = page["external_actions"]
            assert isinstance(rows, list)
            assert len(rows) == 1
            assert rows[0]["status"] == "unknown"
        finally:
            await rt2.shutdown()
    finally:
        srv.shutdown()
        srv.server_close()


def test_cli_security_read_only_token_path_injection_and_bad_env(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _run(args: list[str]) -> tuple[int, str]:
        out_buf, err_buf = io.StringIO(), io.StringIO()
        monkeypatch.setattr(sys, "stdout", out_buf)
        monkeypatch.setattr(sys, "stderr", err_buf)
        rc = cli_main(args)
        return rc, err_buf.getvalue()

    # 1. Missing directory fails closed read-only and NEVER creates directory or host.token.
    unstarted = tmp_path / "unstarted_co"
    rc, err = _run(["--company-dir", str(unstarted), "--port", "4310", "briefing"])
    assert rc == 1
    assert "not found" in err.lower()
    assert not unstarted.exists()

    # 2. Existing directory without host.token fails closed without minting host.token.
    no_tok = tmp_path / "no_tok"
    no_tok.mkdir()
    rc, _ = _run(["--company-dir", str(no_tok), "--port", "4310", "briefing"])
    assert rc == 1
    assert not (no_tok / "host.token").exists()

    # 3. Symlinked or 0644 host.token fails closed with exit code 1 (no uncaught traceback).
    bad_perm = tmp_path / "bad_perm"
    bad_perm.mkdir()
    tok_f = bad_perm / "host.token"
    tok_f.write_text("a" * 64 + "\n", encoding="ascii")
    tok_f.chmod(0o644)
    rc, err = _run(["--company-dir", str(bad_perm), "--port", "4310", "briefing"])
    assert rc == 1
    assert "0600" in err

    sym_dir = tmp_path / "sym_dir"
    sym_dir.mkdir()
    (sym_dir / "host.token").symlink_to(tok_f)
    rc, _ = _run(["--company-dir", str(sym_dir), "--port", "4310", "briefing"])
    assert rc == 1

    # 4. Invalid SOURDOUGH_PORT env and out-of-range --port return exit code 1 cleanly.
    monkeypatch.setenv("SOURDOUGH_PORT", "not-a-number")
    rc, err = _run(["--company-dir", str(no_tok), "briefing"])
    assert rc == 1
    assert "SOURDOUGH_PORT" in err
    monkeypatch.delenv("SOURDOUGH_PORT", raising=False)
    rc, _ = _run(["--company-dir", str(no_tok), "--port", "99999", "briefing"])
    assert rc == 1

    # 5. Path-injection payloads are rejected BEFORE any HTTP request or token read!
    sent_requests: list[str] = []

    def _forbid_http(*_args: object, **_kwargs: object) -> object:
        sent_requests.append("called")
        raise AssertionError("HTTP client must not be invoked on path injection.")

    monkeypatch.setattr(httpx.Client, "request", _forbid_http)
    good_dir = tmp_path / "good_dir"
    good_dir.mkdir()
    good_tok = good_dir / "host.token"
    good_tok.write_text("b" * 64 + "\n", encoding="ascii")
    good_tok.chmod(0o600)
    for bad_args in (
        ["task", "show", "../secrets"],
        ["task", "cancel", "../company/pause#"],
        ["task", "steer", "tsk_1/../../pause", "--note", "hi"],
        ["task", "undo", ".."],
        ["secret", "revoke", "../other"],
        ["proposal", "resolve", "../x?y=1", "--action", "approve", "--sha", "0" * 64],
    ):
        rc, err = _run(["--company-dir", str(good_dir), "--port", "4310", *bad_args])
        assert rc == 1
        assert "Invalid" in err
    assert sent_requests == []

    # 6. `sourdough up` under ENV=production + --sandbox host returns exit code 1 cleanly.
    monkeypatch.setenv("ENV", "production")
    rc, err = _run(["up", "--company-dir", str(tmp_path / "up_fail"), "--sandbox", "host"])
    assert rc == 1
    assert "OciSandboxProvider" in err


async def test_live_dual_listener_server_signal_cleanup_and_full_cli_roundtrip(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_portable_host_sandbox(monkeypatch)
    c_port, w_port = _free_port(), _free_port()
    loop = asyncio.get_running_loop()
    added_sigs: list[signal.Signals] = []
    removed_sigs: list[signal.Signals] = []
    sig_callbacks: dict[signal.Signals, Callable[..., object]] = {}
    orig_add = loop.add_signal_handler
    orig_remove = loop.remove_signal_handler

    def _spy_add(sig: int, callback: Callable[..., object], *args: object) -> None:
        s = signal.Signals(sig)
        added_sigs.append(s)
        sig_callbacks[s] = callback
        orig_add(sig, callback, *args)

    def _spy_remove(sig: int) -> bool:
        removed_sigs.append(signal.Signals(sig))
        return orig_remove(sig)

    monkeypatch.setattr(loop, "add_signal_handler", _spy_add)
    monkeypatch.setattr(loop, "remove_signal_handler", _spy_remove)

    srv_task = asyncio.create_task(
        serve_company(
            tmp_path,
            control_port=c_port,
            worker_host="127.0.0.1",
            worker_port=w_port,
            sandbox_mode="host",
            allow_dev_loopback=True,
            log_level="error",
        )
    )
    try:
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            for _ in range(50):
                try:
                    r = await client.get(f"http://127.0.0.1:{c_port}/healthz")
                    if r.status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.05)
            else:
                pytest.fail("Control Plane server did not become ready.")
            # Worker Plane returns 404 on /healthz & /api/v1/briefing!
            assert (await client.get(f"http://127.0.0.1:{w_port}/healthz")).status_code == 404
            assert (
                await client.get(f"http://127.0.0.1:{w_port}/api/v1/briefing")
            ).status_code == 404

        def _run_cli(args: list[str], *, stdin_text: str = "") -> tuple[int, dict[str, object]]:
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            monkeypatch.setattr(sys, "stdout", out_buf)
            monkeypatch.setattr(sys, "stderr", err_buf)
            monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_text))
            rc = cli_main(["--company-dir", str(tmp_path), "--port", str(c_port), *args])
            parsed = json.loads(out_buf.getvalue()) if out_buf.getvalue().strip() else {}
            assert isinstance(parsed, dict)
            return rc, parsed

        rc, init_out = await asyncio.to_thread(_run_cli, ["init", "--name", "CLI Co"])
        assert rc == 0
        assert init_out["name"] == "CLI Co"

        rc, br_out = await asyncio.to_thread(_run_cli, ["briefing"])
        assert rc == 0
        assert br_out["presence"] == "quiet"

        rc, ag_out = await asyncio.to_thread(
            _run_cli,
            [
                "agent",
                "add",
                "--slug",
                "lead",
                "--harness",
                "scripted",
                "--model",
                "test-model",
                "--writable",
                "src/**",
            ],
        )
        assert rc == 0
        assert ag_out["slug"] == "lead"

        secret_val = "sk-" + "cli-stdin-secret-12345678"
        rc, sec_out = await asyncio.to_thread(
            _run_cli,
            ["secret", "set", "--slug", "broker-key", "--scope", "connector"],
            stdin_text=secret_val + "\n",
        )
        assert rc == 0
        assert secret_val not in json.dumps(sec_out)
        sec_id = str(sec_out["secret_id"])

        rc, conn_out = await asyncio.to_thread(
            _run_cli,
            [
                "connector",
                "add",
                "--slug",
                "paper",
                "--kind",
                "http",
                "--base-url",
                "http://127.0.0.1:9999",
                "--allow-host",
                "127.0.0.1",
                "--allow-method",
                "POST",
                "--allow-path",
                "/v1/*",
                "--secret-id",
                sec_id,
            ],
        )
        assert rc == 0
        assert conn_out["slug"] == "paper"
        rc, conn_list = await asyncio.to_thread(_run_cli, ["connector", "list"])
        assert rc == 0
        conns = conn_list["connectors"]
        assert isinstance(conns, list)
        assert len(conns) == 1

        # Pause company so created task stays queued for show/steer/cancel roundtrip.
        rc, pause_out = await asyncio.to_thread(_run_cli, ["pause", "--reason", "Check"])
        assert rc == 0
        assert pause_out["status"] == "paused"

        rc, t_out = await asyncio.to_thread(
            _run_cli,
            [
                "task",
                "create",
                "--agent",
                "lead",
                "--title",
                "Build alpha",
                "--instructions",
                "Draft spec",
            ],
        )
        assert rc == 0
        tid = str(t_out["task_id"])

        rc, show_out = await asyncio.to_thread(_run_cli, ["task", "show", tid])
        assert rc == 0
        task_obj = show_out["task"]
        assert isinstance(task_obj, dict)
        assert task_obj["task_id"] == tid

        rc, steer_out = await asyncio.to_thread(
            _run_cli, ["task", "steer", tid, "--note", "Keep it concise"]
        )
        assert rc == 0
        assert steer_out["task_id"] == tid

        rc, cancel_out = await asyncio.to_thread(_run_cli, ["task", "cancel", tid])
        assert rc == 0
        assert cancel_out["status"] == "cancelled"

        rc, prop_list = await asyncio.to_thread(_run_cli, ["proposal", "list"])
        assert rc == 0
        assert prop_list["proposals"] == []

        rc, rev_out = await asyncio.to_thread(_run_cli, ["secret", "revoke", sec_id])
        assert rc == 0
        assert rev_out["status"] == "revoked"

        rc, res_out = await asyncio.to_thread(_run_cli, ["resume"])
        assert rc == 0
        assert res_out["status"] == "active"

        rc, aud_out = await asyncio.to_thread(_run_cli, ["audit"])
        assert rc == 0
        events = aud_out["audit"]
        assert isinstance(events, list)
        assert len(events) >= 5

        # Connected SSE stream MUST terminate promptly on SIGTERM so serve_company exits cleanly!
        token = (tmp_path / "host.token").read_text(encoding="ascii").strip()
        async with (
            httpx.AsyncClient(timeout=5.0, trust_env=False) as sse_cli,
            sse_cli.stream(
                "GET",
                f"http://127.0.0.1:{c_port}/api/v1/events",
                headers={"Authorization": f"Bearer {token}"},
            ) as sse_resp,
        ):
            assert sse_resp.status_code == 200
            lines_iter = sse_resp.aiter_lines()
            first_line = await asyncio.wait_for(lines_iter.__anext__(), timeout=2.0)
            assert first_line == "event: connected"
            # Trigger graceful SIGTERM handler while SSE client is still open!
            sig_callbacks[signal.SIGTERM]()
            await asyncio.wait_for(srv_task, timeout=4.0)
    finally:
        if not srv_task.done():
            srv_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await srv_task
    assert set(added_sigs) == set(removed_sigs)


def test_cli_up_parser_matches_server_flags(tmp_path: pathlib.Path) -> None:
    from sourdough.cli import _build_parser
    from sourdough.server import build_runtime, parse_codex_config_flags

    ns = _build_parser().parse_args(
        [
            "up",
            "--worker-host",
            "172.18.0.1",
            "--worker-port",
            "4312",
            "--sandbox",
            "container",
            "--worker-user",
            "agent",
            "--allow-private-hosts",
            "--codex-config",
            'model_reasoning_effort="low"',
            "--oci-image",
            "sourdough-agent:local",
            "--oci-network",
            "custom-net",
            "--log-level",
            "info",
        ]
    )
    assert ns.sandbox == "container"
    assert ns.worker_user == "agent"
    assert ns.allow_private_hosts is True
    assert parse_codex_config_flags(ns.codex_config) == (("model_reasoning_effort", '"low"'),)
    assert ns.oci_image == "sourdough-agent:local"
    assert ns.oci_network == "custom-net"
    assert ns.log_level == "info"

    # --worker-user rejected when sandbox_mode != container; container rejected in production.
    with pytest.raises(ValidationError):
        build_runtime(
            tmp_path / "bad_wu",
            control_url="http://127.0.0.1:4310",
            worker_url="http://127.0.0.1:4311",
            sandbox_mode="host",
            worker_user="agent",
        )
    with pytest.raises(ForbiddenError):
        build_runtime(
            tmp_path / "bad_prod",
            control_url="http://127.0.0.1:4310",
            worker_url="http://127.0.0.1:4311",
            sandbox_mode="container",
            production=True,
        )
    bad_priv_dir = tmp_path / "bad_private_prod"
    with pytest.raises(ForbiddenError, match="allow_private_hosts"):
        build_runtime(
            bad_priv_dir,
            control_url="http://127.0.0.1:4310",
            worker_url="http://127.0.0.1:4311",
            sandbox_mode="oci",
            allow_private_hosts=True,
            production=True,
        )
    assert not bad_priv_dir.exists()

    # New CLI subcommands parse cleanly: policy set, connector --allow-tool & --operation-rules.
    p_ns = _build_parser().parse_args(["policy", "set", str(tmp_path / "policy.json")])
    assert p_ns.cmd == "policy"
    assert p_ns.subcmd == "set"
    c_ns = _build_parser().parse_args(
        [
            "connector",
            "add",
            "--slug",
            "world",
            "--kind",
            "mcp",
            "--base-url",
            "http://world:8000/mcp",
            "--allow-host",
            "world",
            "--allow-tool",
            "*",
            "--operation-rules",
            str(tmp_path / "rules.json"),
        ]
    )
    assert c_ns.allow_tool == ["*"]
    assert c_ns.operation_rules == tmp_path / "rules.json"
