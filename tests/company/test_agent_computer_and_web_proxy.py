"""Tests for persistent per-agent computers (`1 Agent = 1 Computer`) and `WebEgressProxy`."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import pathlib
import sqlite3
import stat
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import TYPE_CHECKING

import httpx
import pytest

from sourdough.cli import _build_parser
from sourdough.company.company import create_agent, init_company, pause_company, update_agent
from sourdough.company.runtime import destroy_work_sandbox, sweep_terminal_sandboxes
from sourdough.company.scheduler import _build_web_proxy_env, _claim_next_work_for_run
from sourdough.company.work import create_work
from sourdough.domain.errors import InvariantError
from sourdough.domain.types import GuestPaths, SandboxLaunchSpec, WorkerRunSpec
from sourdough.platform.db import SCHEMA_VERSION, CompanyDatabase
from sourdough.platform.egress.web_proxy import RegisteredWebProxyGrant
from sourdough.platform.harnesses.registry import HarnessInvocation
from sourdough.platform.sandbox.oci import OciSandboxProvider
from sourdough.server import ServerConfig, SourdoughServer, build_server_parser

if TYPE_CHECKING:
    from sourdough.platform.harnesses.usage import UsageAccumulator


def _basic_auth_header(token: str) -> str:
    raw = base64.b64encode(f"sd:{token}".encode()).decode("ascii")
    return f"Proxy-Authorization: Basic {raw}"


class _ShellTestDriver:
    """Deterministic shell test driver exercising real sandbox `HOME` and `HTTP_PROXY`."""

    @property
    def driver_id(self) -> str:
        return "shell_test"

    @property
    def default_provider(self) -> str | None:
        return None

    def prepare_invocation(self, spec: WorkerRunSpec, guest_paths: GuestPaths) -> HarnessInvocation:
        _ = guest_paths
        _, _, after = spec.prompt.partition("# PYCODE_BEGIN\n")
        code, _, _ = after.partition("\n# PYCODE_END")
        return HarnessInvocation(
            command=(sys.executable, "-c", code),
            env=(("SOURDOUGH_MCP_TOKEN", spec.mcp_token),),
            stdin_payload=b"",
        )

    def parse_output_line(self, line: str, acc: UsageAccumulator) -> None:
        if line.strip():
            acc.last_summary = line.strip()[:500]


def _start_echo_http_server() -> tuple[HTTPServer, int, list[dict[str, str]]]:
    seen_headers: list[dict[str, str]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            seen_headers.append(hdrs)
            body = json.dumps({"path": self.path, "headers": hdrs}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = int(srv.server_address[1])
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port, seen_headers


async def _raw_proxy_exchange(port: int, payload: bytes, *, half_close: bool = False) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(payload)
        await writer.drain()
        if half_close and writer.can_write_eof():
            writer.write_eof()
        return await asyncio.wait_for(reader.read(), timeout=5.0)
    finally:
        writer.close()
        with contextlib.suppress(OSError, RuntimeError):
            await writer.wait_closed()


@pytest.mark.asyncio
async def test_persistent_agent_computer_home_and_live_server_web_proxy(
    tmp_path: pathlib.Path,
) -> None:
    """Agent home persists across works, isolates peers, survives sweeps, and proxies web calls."""
    upstream, up_port, seen_headers = _start_echo_http_server()
    cfg = ServerConfig(
        company_dir=tmp_path / "co",
        control_port=0,
        worker_port=0,
        sandbox="host",
        allow_dev_loopback=True,
        poll_interval_seconds=0.05,
    )
    server = SourdoughServer(cfg)
    server.worker.registry.register(_ShellTestDriver())
    try:
        await server.start()
        assert server.web_proxy_url is not None
        rt = server.runtime
        await init_company(rt, name="ComputerCo")
        agent_a = create_agent(
            rt,
            slug="alpha",
            name="Alpha",
            mandate="Research",
            harness="shell_test",
            model="test-model",
            allowed_web_domains=["localhost"],
        )
        agent_b = create_agent(
            rt,
            slug="beta",
            name="Beta",
            mandate="Verify",
            harness="shell_test",
            model="test-model",
        )

        # Work 1 (Agent A): write file to $HOME AND fetch upstream explicitly through $HTTP_PROXY
        w1 = create_work(
            rt,
            title="Write tool and browse",
            instructions=(
                "# PYCODE_BEGIN\n"
                "import os, pathlib, urllib.error, urllib.request\n"
                "home = pathlib.Path(os.environ['HOME'])\n"
                "(home / 'agent_state.txt').write_text('alpha-persisted', encoding='utf-8')\n"
                "proxy_url = os.environ['HTTP_PROXY']\n"
                "orig_no_proxy = os.environ.pop('NO_PROXY', '')\n"
                "os.environ.pop('no_proxy', None)\n"
                "handler = urllib.request.ProxyHandler({'http': proxy_url})\n"
                "opener = urllib.request.build_opener(handler)\n"
                f"resp = opener.open('http://localhost:{up_port}/via-proxy', timeout=5)\n"
                "deny_code = 0\n"
                "try:\n"
                "    opener.open('http://forbidden.example/', timeout=5)\n"
                "except urllib.error.HTTPError as exc:\n"
                "    deny_code = exc.code\n"
                "print(resp.status, deny_code, proxy_url, orig_no_proxy)\n"
                "# PYCODE_END"
            ),
            agent_id=agent_a.agent_id,
        )
        for _ in range(100):
            row = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w1.work_id,))
            if row and str(row["status"]) in {"done", "failed"}:
                break
            await asyncio.sleep(0.05)
        r1 = rt.db.fetchone(
            "SELECT run_id, status, summary FROM runs WHERE work_id = ? LIMIT 1", (w1.work_id,)
        )
        assert r1 is not None
        assert str(r1["status"]) == "completed"
        assert str(r1["summary"]).startswith("200 403 ")
        assert seen_headers
        assert "proxy-authorization" not in seen_headers[-1]
        # Ephemeral web proxy token must be scrubbed from logs AND revoked after exit
        raw_log = (rt.company_dir / "logs" / f"{r1['run_id']}.jsonl").read_text(encoding="utf-8")
        assert "sd:tok_" not in raw_log
        assert "[REDACTED]" in raw_log

        # Sweeping terminal work sandboxes MUST preserve sandboxes/agents/<agent_id>/home
        await sweep_terminal_sandboxes(rt)
        await destroy_work_sandbox(rt, "agents")
        home_a = rt.sandboxes_dir / "agents" / agent_a.agent_id / "home"
        assert (home_a / "agent_state.txt").read_text(encoding="utf-8") == "alpha-persisted"

        # Work 2 (Agent A): new work sees persisted file in $HOME
        w2 = create_work(
            rt,
            title="Read persisted home",
            instructions=(
                "# PYCODE_BEGIN\n"
                "import os, pathlib\n"
                "print((pathlib.Path(os.environ['HOME']) / 'agent_state.txt').read_text())\n"
                "# PYCODE_END"
            ),
            agent_id=agent_a.agent_id,
        )
        # Work 3 (Agent B): isolated $HOME, no HTTP_PROXY, and OS sandbox denies Agent A's home
        peer_file = str((home_a / "agent_state.txt").resolve())
        w3 = create_work(
            rt,
            title="Verify isolation",
            instructions=(
                "# PYCODE_BEGIN\n"
                "import os, pathlib\n"
                "p = pathlib.Path(os.environ['HOME']) / 'agent_state.txt'\n"
                f"peer = pathlib.Path({peer_file!r})\n"
                "peer_denied = False\n"
                "try:\n"
                "    peer.read_text()\n"
                "except OSError:\n"
                "    peer_denied = True\n"
                "has_proxy = bool(os.environ.get('HTTP_PROXY'))\n"
                "print(f'exists={p.exists()} proxy={has_proxy} peer_denied={peer_denied}')\n"
                "# PYCODE_END"
            ),
            agent_id=agent_b.agent_id,
        )
        for wid in (w2.work_id, w3.work_id):
            for _ in range(100):
                row = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (wid,))
                if row and str(row["status"]) in {"done", "failed"}:
                    break
                await asyncio.sleep(0.05)

        r2 = rt.db.fetchone("SELECT summary FROM runs WHERE work_id = ? LIMIT 1", (w2.work_id,))
        r3 = rt.db.fetchone("SELECT summary FROM runs WHERE work_id = ? LIMIT 1", (w3.work_id,))
        assert r2 is not None
        assert str(r2["summary"]) == "alpha-persisted"
        assert r3 is not None
        assert str(r3["summary"]) == "exists=False proxy=False peer_denied=True"
    finally:
        await server.stop()
        upstream.shutdown()


@pytest.mark.asyncio
async def test_oci_sandbox_agent_home_shm_and_env_file_hygiene(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OCI sandbox mounts `/home/agent`, sets `--shm-size=256m`, and hides tokens in `0600` file."""
    co_dir = tmp_path / "My Company Dir" / "co"
    work_dir = co_dir / "sandboxes" / "wrk_1" / "repo"
    agent_home = co_dir / "sandboxes" / "agents" / "agt_1" / "home"
    work_dir.mkdir(parents=True)
    agent_home.mkdir(parents=True)

    provider = OciSandboxProvider(
        company_id="co-test",
        company_dir=co_dir,
        docker_bin=sys.executable,
    )
    guest = provider.resolve_guest_paths(host_work_dir=work_dir, agent_home_dir=agent_home)
    assert guest.agent_home_dir == "/home/agent"

    captured_argv: list[str] = []
    captured_env: dict[str, str] = {}
    captured_env_file: list[tuple[pathlib.Path, int, str]] = []

    class _FakeProc:
        pid = 99999
        returncode: int | None = 0
        stdin = None
        stdout = None
        stderr = None

        async def wait(self) -> int:
            return 0

    async def _fake_exec(*argv: str, **kwargs: object) -> _FakeProc:
        captured_argv.extend(argv)
        raw_env = kwargs.get("env")
        if isinstance(raw_env, dict):
            captured_env.update({str(k): str(v) for k, v in raw_env.items()})
        idx = list(argv).index("--env-file")
        ef_path = pathlib.Path(argv[idx + 1])
        mode = stat.S_IMODE(ef_path.stat().st_mode)
        captured_env_file.append((ef_path, mode, ef_path.read_text(encoding="utf-8")))
        return _FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    proc = await provider.spawn_worker(
        SandboxLaunchSpec(
            run_id="run_0123456789ab",
            work_id="wrk_1",
            work_dir=work_dir,
            command=("echo", "hi"),
            env=(("SOURDOUGH_MCP_TOKEN", "mcp-tok"),),
            writable=True,
            internal_network="sourdough-internal",
            agent_home_dir=agent_home,
            web_proxy_url="http://sd:secret-proxy-tok@172.18.0.1:4312",
            no_proxy="127.0.0.1,localhost,172.18.0.1",
        )
    )
    assert "--shm-size=256m" in captured_argv
    assert any(f"source={agent_home.resolve()},target=/home/agent" in a for a in captured_argv)
    # Secret proxy token must NOT appear in docker argv or docker CLI client env
    assert all("secret-proxy-tok" not in a for a in captured_argv)
    assert "HTTP_PROXY" not in captured_env
    assert "HTTPS_PROXY" not in captured_env
    ef_path, mode, content = captured_env_file[0]
    assert ef_path.parent == (co_dir / "clones").resolve()
    assert mode == 0o600
    assert "HOME=/home/agent" in content
    assert "HTTP_PROXY=http://sd:secret-proxy-tok@172.18.0.1:4312" in content
    assert "NO_PROXY=127.0.0.1,localhost,172.18.0.1" in content

    await proc.cleanup()
    assert not ef_path.exists()


@pytest.mark.asyncio
async def test_api_cli_allowed_web_domains_and_pause_revokes_web_proxy(
    tmp_path: pathlib.Path,
) -> None:
    """Control Plane API & CLI manage `allowed_web_domains`; `pause_company` revokes proxy."""
    cfg = ServerConfig(
        company_dir=tmp_path / "co",
        control_port=0,
        worker_port=0,
        sandbox="host",
        allow_dev_loopback=True,
    )
    server = SourdoughServer(cfg)
    try:
        await server.start()
        headers = {"Authorization": f"Bearer {server.host_token}"}
        async with httpx.AsyncClient(base_url=server.control_url, headers=headers) as client:
            r_init = await client.post("/api/v1/company/init", json={"name": "ApiCo"})
            assert r_init.status_code == 201

            r_ag = await client.post(
                "/api/v1/agents",
                json={
                    "slug": "browser-bot",
                    "name": "Browser Bot",
                    "mandate": "Browse docs",
                    "harness": "scripted",
                    "model": "scripted",
                    "allowed_web_domains": ["*.python.org", "docs.github.com"],
                },
            )
            assert r_ag.status_code == 201
            ag_data = r_ag.json()
            assert ag_data["allowed_web_domains"] == ["python.org", "docs.github.com"]

            r_patch = await client.patch(
                f"/api/v1/agents/{ag_data['agent_id']}",
                json={"allowed_web_domains": ["*"]},
            )
            assert r_patch.status_code == 200
            assert r_patch.json()["allowed_web_domains"] == ["*"]

            r_bad = await client.patch(
                f"/api/v1/agents/{ag_data['agent_id']}",
                json={"allowed_web_domains": ["https://bad.example.com"]},
            )
            assert r_bad.status_code == 422

            # PATCH revoking allowed_web_domains immediately revokes live WebEgressProxy grants
            server.web_proxy.register_run(
                RegisteredWebProxyGrant(
                    token="live-ag-tok",
                    run_id="run_ag1",
                    agent_id=str(ag_data["agent_id"]),
                    allowed_domains=("*",),
                )
            )
            r_clear = await client.patch(
                f"/api/v1/agents/{ag_data['agent_id']}",
                json={"allowed_web_domains": []},
            )
            assert r_clear.status_code == 200
            assert server.web_proxy.bound_port is not None
            clear_req = (
                "CONNECT example.com:443 HTTP/1.1\r\n"
                f"Host: example.com:443\r\n{_basic_auth_header('live-ag-tok')}\r\n\r\n"
            ).encode()
            r_revoked = await _raw_proxy_exchange(server.web_proxy.bound_port, clear_req)
            assert r_revoked.startswith(b"HTTP/1.1 407 ")

        # Register active proxy grant, pause company, confirm 0ms proxy revocation
        server.web_proxy.register_run(
            RegisteredWebProxyGrant(
                token="pause-tok", run_id="run_p1", agent_id="agt_p1", allowed_domains=("*",)
            )
        )
        await pause_company(server.runtime, reason="Kill switch check")
        assert server.web_proxy.bound_port is not None
        pause_req = (
            "CONNECT example.com:443 HTTP/1.1\r\n"
            f"Host: example.com:443\r\n{_basic_auth_header('pause-tok')}\r\n\r\n"
        ).encode()
        resp = await _raw_proxy_exchange(server.web_proxy.bound_port, pause_req)
        assert resp.startswith(b"HTTP/1.1 407 ")
    finally:
        await server.stop()

    ns_cli = _build_parser().parse_args(
        [
            "agent",
            "add",
            "--slug",
            "web",
            "--mandate",
            "Browse",
            "--harness",
            "codex",
            "--model",
            "gpt-6-luna",
            "--allow-web-domain",
            "docs.python.org",
            "--allow-web-domain",
            "*.github.com",
        ]
    )
    assert ns_cli.allow_web_domain == ["docs.python.org", "*.github.com"]
    ns_srv = build_server_parser().parse_args(["--web-proxy-port", "4399"])
    assert ns_srv.web_proxy_port == 4399


def test_schema_v6_rejects_v5_databases(tmp_path: pathlib.Path) -> None:
    """Schema v6 rejects legacy v5 databases fail-closed with `schema_version_mismatch`."""
    assert SCHEMA_VERSION == 6
    v5_dir = tmp_path / "v5_db"
    v5_dir.mkdir()
    raw = sqlite3.connect(str(v5_dir / "state.db"))
    raw.execute("PRAGMA user_version = 5")
    raw.close()
    with pytest.raises(InvariantError) as exc_v5:
        CompanyDatabase(v5_dir)
    assert exc_v5.value.code == "schema_version_mismatch"


@pytest.mark.asyncio
async def test_web_proxy_policy_registration_serialized_with_committed_agent_updates(
    tmp_path: pathlib.Path,
) -> None:
    """Grant registration blocks on uncommitted writes and strictly matches committed DB policy."""
    cfg = ServerConfig(
        company_dir=tmp_path / "co_serial",
        control_port=0,
        worker_port=0,
        sandbox="host",
        allow_dev_loopback=True,
        poll_interval_seconds=60.0,
    )
    server = SourdoughServer(cfg)
    try:
        await server.start()
        rt = server.runtime
        await init_company(rt, name="SerialCo")
        agent = create_agent(
            rt,
            slug="alpha",
            name="Alpha",
            mandate="Browse",
            harness="scripted",
            model="scripted",
            allowed_web_domains=["*"],
        )
        create_work(rt, title="Race check", instructions="noop", agent_id=agent.agent_id)
        claimed = _claim_next_work_for_run(rt)
        assert claimed is not None
        _, claimed_agent, run_id, _ = claimed

        # Rolled-back write_tx must NOT invoke after_commit hooks; nested serialized_read fails
        hook_called: list[bool] = []
        nested_code: list[str] = []

        def _rollback_with_hook() -> None:
            with rt.db.write_tx() as tx:
                tx.after_commit(lambda: hook_called.append(True))
                try:
                    with rt.db.serialized_read():
                        pass
                except InvariantError as exc:
                    nested_code.append(exc.code)
                raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            _rollback_with_hook()
        assert nested_code == ["nested_serialized_read"]
        assert hook_called == []

        # Hold an uncommitted UPDATE in write_tx(); _build_web_proxy_env MUST wait for COMMIT
        in_tx = threading.Event()
        release_tx = threading.Event()
        reg_done = threading.Event()
        reg_result: list[tuple[str | None, str | None, str | None]] = []

        def _uncommitted_narrow() -> None:
            with rt.db.write_tx() as tx:
                tx.execute(
                    "UPDATE agents SET allowed_web_domains_json = ? WHERE agent_id = ?",
                    ('["example.org"]', agent.agent_id),
                )
                tx.after_commit(
                    lambda: rt.web_proxy.sync_agent_policy(
                        agent.agent_id, active=True, allowed_domains=("example.org",)
                    )
                )
                in_tx.set()
                assert release_tx.wait(timeout=5.0)

        def _register_during_tx() -> None:
            reg_result.append(_build_web_proxy_env(rt, run_id=run_id, agent=claimed_agent))
            reg_done.set()

        t_tx = threading.Thread(target=_uncommitted_narrow)
        t_tx.start()
        assert in_tx.wait(timeout=5.0)

        t_reg = threading.Thread(target=_register_during_tx)
        t_reg.start()
        # Registration must wait for COMMIT instead of observing pre-commit ['*']
        assert not reg_done.wait(timeout=0.15)

        release_tx.set()
        t_tx.join(timeout=5.0)
        t_reg.join(timeout=5.0)
        assert reg_done.is_set()
        _, tok, _ = reg_result[0]
        assert tok is not None
        assert server.web_proxy.bound_port is not None

        # Committed ['example.org'] MUST block other domains (never stale '*')
        r_denied = await _raw_proxy_exchange(
            server.web_proxy.bound_port,
            (
                "CONNECT blocked.example.net:443 HTTP/1.1\r\n"
                f"Host: blocked.example.net:443\r\n{_basic_auth_header(tok)}\r\n\r\n"
            ).encode(),
        )
        assert r_denied.startswith(b"HTTP/1.1 403 ")

        # Subsequent update_agent clearing domains revokes the live token atomically on COMMIT
        update_agent(rt, agent.agent_id, allowed_web_domains=[])
        r_revoked = await _raw_proxy_exchange(
            server.web_proxy.bound_port,
            (
                "CONNECT example.org:443 HTTP/1.1\r\n"
                f"Host: example.org:443\r\n{_basic_auth_header(tok)}\r\n\r\n"
            ).encode(),
        )
        assert r_revoked.startswith(b"HTTP/1.1 407 ")
    finally:
        await server.stop()
