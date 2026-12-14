"""Real-ASGI contract tests for L3 `interface/http_common.py` and `interface/http_worker.py`."""

from __future__ import annotations

import asyncio
import concurrent.futures
import stat
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING

import httpx
import pytest

from sourdough.boundary.db import CompanyDatabase
from sourdough.boundary.egress import OutboundGateway
from sourdough.boundary.git_cli import GitWorkspace
from sourdough.boundary.llm_proxy import LlmBudgetProxy
from sourdough.boundary.secrets import LocalAesGcmSecretStore, SecretScrubber
from sourdough.interface.http_common import (
    EventHub,
    ensure_host_token,
    is_loopback_host,
    is_loopback_origin,
    read_host_token,
    read_session_log_bounded,
)
from sourdough.interface.http_worker import build_worker_plane_app
from sourdough.kernel.clock import FixedClock, now_utc_str
from sourdough.kernel.errors import AuthError, ForbiddenError, NotFoundError
from sourdough.kernel.ids import Uuid7IdGenerator
from sourdough.kernel.types import SandboxCommandResult
from sourdough.os.company import CompanyService
from sourdough.os.mcp_tools import McpToolServer
from sourdough.os.merge_gate import MergeGate
from sourdough.os.proposals import ProposalService

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Mapping, Sequence

    from starlette.types import Message, Scope


class _LocalSubprocessSandbox:
    """Portable subprocess sandbox for CI environments without Linux `bwrap`."""

    async def run_airgapped_command(
        self,
        *,
        work_dir: pathlib.Path,
        command: Sequence[str],
        timeout_seconds: int,
        env: Mapping[str, str] | None = None,
    ) -> SandboxCommandResult:
        _ = env
        proc = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(work_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
        return SandboxCommandResult(
            exit_code=proc.returncode if proc.returncode is not None else -1,
            stdout=out_b.decode("utf-8", errors="replace"),
            stderr=err_b.decode("utf-8", errors="replace"),
            duration_ms=1,
            timed_out=False,
        )

    async def reap_orphans(self) -> int:
        return 0


def test_http_common_tokens_loopback_parsers_and_event_hub(tmp_path: pathlib.Path) -> None:
    missing = tmp_path / "absent"
    with pytest.raises(NotFoundError):
        read_host_token(missing)
    assert not missing.exists()

    tok_dir = tmp_path / "co"
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: ensure_host_token(tok_dir), range(16)))
    t1 = results[0]
    assert len(t1) == 64
    assert all(tok == t1 for tok in results)
    assert read_host_token(tok_dir) == t1
    st = (tok_dir / "host.token").stat()
    assert stat.S_IMODE(st.st_mode) == 0o600
    assert st.st_nlink == 1

    (tok_dir / "host.token").chmod(0o644)
    with pytest.raises(ForbiddenError):
        read_host_token(tok_dir)
    (tok_dir / "host.token").chmod(0o600)

    sym_dir = tmp_path / "sym"
    sym_dir.mkdir()
    (sym_dir / "host.token").symlink_to(tok_dir / "host.token")
    with pytest.raises(ForbiddenError):
        read_host_token(sym_dir)
    with pytest.raises(ForbiddenError):
        ensure_host_token(sym_dir)

    assert is_loopback_host("127.0.0.1:4310")
    assert is_loopback_host("localhost")
    assert is_loopback_host("[::1]:4310")
    assert not is_loopback_host("evil.com")
    assert not is_loopback_host("localhost?")
    assert not is_loopback_host("127.0.0.1#")
    assert not is_loopback_host("127.0.0.1:0")
    assert not is_loopback_host("user@localhost")

    assert is_loopback_origin(None)
    assert is_loopback_origin("http://127.0.0.1:4310")
    assert is_loopback_origin("https://localhost")
    assert not is_loopback_origin("http://evil.com")
    assert not is_loopback_origin("http://localhost#")
    assert not is_loopback_origin("http://127.0.0.1/path")


async def test_event_hub_close_all_drains_full_queue_immediately() -> None:
    hub = EventHub(max_subscribers=2)
    entry = hub.subscribe()
    _, q = entry
    for i in range(q.maxsize):
        q.put_nowait(("ev", {"i": i}))
    assert q.full()
    hub.close_all()
    await asyncio.sleep(0)
    # Late in-flight publish callback must never evict or follow the None sentinel.
    hub._push_if_open(q, ("late", {"i": 999}))
    assert await asyncio.wait_for(q.get(), timeout=1.0) is None
    assert q.empty()
    hub.unsubscribe(entry)


async def test_worker_plane_isolation_auth_mcp_and_llm_proxy_guards(
    tmp_path: pathlib.Path,
) -> None:
    hub = EventHub(max_subscribers=1)
    sub1 = hub.subscribe()
    hub.publish("ping", {"ok": True})
    ev_item = await asyncio.wait_for(sub1[1].get(), timeout=1.0)
    assert ev_item == ("ping", {"ok": True})
    hub.close_all()
    assert await asyncio.wait_for(sub1[1].get(), timeout=1.0) is None
    hub.unsubscribe(sub1)
    clock = FixedClock(datetime(2026, 7, 1, 10, 0, 0, tzinfo=UTC))
    ids = Uuid7IdGenerator(clock)
    db = CompanyDatabase(tmp_path)
    gw = OutboundGateway(scrubber=SecretScrubber(), is_production=False, allow_dev_loopback=True)
    try:
        ws = GitWorkspace(tmp_path)
        vault = LocalAesGcmSecretStore(tmp_path)
        scrubber = SecretScrubber()
        svc = CompanyService(
            db=db, git_ws=ws, secret_store=vault, scrubber=scrubber, clock=clock, ids=ids
        )
        gate = MergeGate(company=svc, sandbox=_LocalSubprocessSandbox())
        props = ProposalService(company=svc, merge_gate=gate, egress=gw)
        mcp = McpToolServer(company=svc, merge_gate=gate, proposals=props)
        proxy = LlmBudgetProxy(secret_store=vault, scrubber=scrubber)
        await svc.init_company(name="Worker Co", charter_md="# Worker Co\n")
        ag = svc.create_agent(
            slug="dev", name="Dev", harness="scripted", model="m", writable_path_globs=("src/**",)
        )
        aid = str(ag["agent_id"])
        base = ws.main_sha()
        now = now_utc_str(clock)
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "base_sha, status, created_at, updated_at) "
                "VALUES ('tsk_w', ?, 'standard', 2, 0, 'T', 'I', ?, 'running', ?, ?)",
                (aid, base, now, now),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                "status, started_at, cost_basis, log_path) "
                "VALUES ('ses_w', 'tsk_w', ?, 'scripted', 'm', 'standard', 'running', ?, "
                "'exact_proxy', '/tmp/s')",
                (aid, now),
            )
        clone = ws.prepare_worker_clone("ses_w", mode="standard", ref_sha=base)
        mcp_tok = mcp.issue_session_token(
            session_id="ses_w", task_id="tsk_w", agent_id=aid, mode="standard", clone_dir=clone
        )
        app = build_worker_plane_app(mcp_server=mcp, llm_proxy=proxy, scrubber=scrubber)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:4311") as cli:
            # Control routes MUST return 404 on Worker Plane!
            assert (await cli.get("/healthz")).status_code == 404
            assert (await cli.get("/api/v1/briefing")).status_code == 404
            assert (await cli.get("/api/v1/secrets")).status_code == 404

            # Missing or bad bearer token fails closed BEFORE body buffering!
            assert (await cli.post("/mcp", content=b"{}")).status_code == 401
            assert (
                await cli.post("/mcp", headers={"Authorization": "Bearer wrong"}, content=b"{}")
            ).status_code == 401
            assert (
                await cli.post(
                    "/llm-proxy/openai/v1/responses",
                    headers={"Authorization": "Bearer wrong"},
                    content=b"{}",
                )
            ).status_code == 401

            # Oversized Content-Length rejected cleanly with 413.
            assert (
                await cli.post(
                    "/mcp",
                    headers={
                        "Authorization": f"Bearer {mcp_tok}",
                        "Content-Length": "9" * 5000,
                    },
                    content=b"{}",
                )
            ).status_code == 413

            # Valid MCP initialize + tools/list works end-to-end.
            init_r = await cli.post(
                "/mcp",
                headers={"Authorization": f"Bearer {mcp_tok}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            )
            assert init_r.status_code == 200
            assert init_r.json()["result"]["protocolVersion"] == "2025-03-26"

            # Revoking token denies immediately at 0ms.
            mcp.revoke_session("ses_w")
            assert (
                await cli.post(
                    "/mcp",
                    headers={"Authorization": f"Bearer {mcp_tok}"},
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                )
            ).status_code == 401

        # Long (1,615-char) secret read strictly from its interior (offset=700, limit=64)
        # MUST fail closed across the chunk because context dynamically spans max_variant_bytes!
        long_secret = "tok-" + ("Z" * 1607) + "-end"
        assert len(long_secret) == 1615
        scrubber.register(long_secret)
        (tmp_path / "logs").mkdir(exist_ok=True)
        (tmp_path / "logs" / "ses_w.jsonl").write_text(
            f"head-{long_secret}-tail\nplain-safe-line\n", encoding="utf-8"
        )
        chunk_mid = read_session_log_bounded(svc, session_id="ses_w", offset=700, limit=64)
        assert chunk_mid["content"] == "[REDACTED]"
        chunk_wide = read_session_log_bounded(svc, session_id="ses_w", offset=10, limit=1400)
        assert chunk_wide["content"] == "[REDACTED]"
        safe_off = len(f"head-{long_secret}-tail\n")
        chunk_safe = read_session_log_bounded(svc, session_id="ses_w", offset=safe_off, limit=64)
        assert chunk_safe["content"] == "plain-safe-line\n"

        # Non-ASCII UTF-8 secret split right inside a multi-byte sequence MUST still fail closed!
        utf8_secret = "비밀키-secret-αβγ"
        scrubber.register(utf8_secret)
        raw_utf8_log = f"ok-{utf8_secret}-done\n".encode()
        (tmp_path / "logs" / "ses_w.jsonl").write_bytes(raw_utf8_log)
        # Offset 4 splits the first 3-byte Hangul character ('비' starts at byte 3).
        chunk_utf8 = read_session_log_bounded(svc, session_id="ses_w", offset=4, limit=12)
        assert chunk_utf8["content"] == "[REDACTED]"
    finally:
        gw.close()
        db.close()


async def test_worker_plane_asgi_streaming_headers_and_0ms_pause_abort(
    tmp_path: pathlib.Path,
) -> None:
    class _SlowSseHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            if b"stalled_json" in raw:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b'{"partial": true}')
                self.wfile.flush()
                time.sleep(1.5)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b'data: {"usage":{"input_tokens":500,"output_tokens":10}}\n\n')
            self.wfile.flush()
            time.sleep(2.0)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SlowSseHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    clock = FixedClock(datetime(2026, 7, 1, 10, 0, 0, tzinfo=UTC))
    db = CompanyDatabase(tmp_path)
    gw = OutboundGateway(scrubber=SecretScrubber(), is_production=False, allow_dev_loopback=True)
    try:
        ws = GitWorkspace(tmp_path)
        vault = LocalAesGcmSecretStore(tmp_path)
        vault.put("sec_oa", "sk-" + "live-asgi-stream-key-123456")
        scrubber = SecretScrubber()
        svc = CompanyService(
            db=db,
            git_ws=ws,
            secret_store=vault,
            scrubber=scrubber,
            clock=clock,
            ids=Uuid7IdGenerator(clock),
        )
        gate = MergeGate(company=svc, sandbox=_LocalSubprocessSandbox())
        props = ProposalService(company=svc, merge_gate=gate, egress=gw)
        mcp = McpToolServer(company=svc, merge_gate=gate, proposals=props)
        proxy = LlmBudgetProxy(secret_store=vault, scrubber=scrubber)
        try:
            tok = proxy.issue_token(
                session_id="ses_asgi",
                task_id="tsk_asgi",
                agent_id="agt_asgi",
                provider="openai",
                pinned_model="gpt-6-luna",
                secret_store_ref="sec_oa",
                upstream_base_url=f"http://127.0.0.1:{port}",
            )
            app = build_worker_plane_app(mcp_server=mcp, llm_proxy=proxy, scrubber=scrubber)
            sent_messages: list[Message] = []
            first_body_seen = asyncio.Event()
            body_sent = False
            disconnect_ev = asyncio.Event()

            async def _receive() -> Message:
                nonlocal body_sent
                if not body_sent:
                    body_sent = True
                    return {"type": "http.request", "body": b"{}", "more_body": False}
                await disconnect_ev.wait()
                return {"type": "http.disconnect"}

            async def _send(msg: Message) -> None:
                sent_messages.append(msg)
                if msg.get("type") == "http.response.body" and msg.get("body"):
                    first_body_seen.set()

            scope: Scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/llm-proxy/openai/v1/responses",
                "raw_path": b"/llm-proxy/openai/v1/responses",
                "query_string": b"",
                "headers": [
                    (b"authorization", f"Bearer {tok}".encode("ascii")),
                    (b"content-type", b"application/json"),
                ],
                "client": ("127.0.0.1", 55555),
                "server": ("127.0.0.1", 4311),
            }
            req_task = asyncio.create_task(app(scope, _receive, _send))
            await asyncio.wait_for(first_body_seen.wait(), timeout=2.0)
            proxy.revoke_all()
            with pytest.raises(RuntimeError) as exc_info:
                await asyncio.wait_for(req_task, timeout=1.5)
            assert isinstance(exc_info.value.__cause__, AuthError)

            start_msg = next(m for m in sent_messages if m.get("type") == "http.response.start")
            raw_headers = start_msg["headers"]
            assert isinstance(raw_headers, list)
            hdrs = {k.lower(): v for k, v in raw_headers}
            assert hdrs[b"cache-control"] == b"no-store"
            assert hdrs[b"x-content-type-options"] == b"nosniff"
            # Pure ASGI middleware MUST NOT fabricate a clean EOF frame after 0ms pause abort!
            assert not any(
                m.get("type") == "http.response.body" and m.get("more_body") is False
                for m in sent_messages
            )
            # Non-SSE body timeout fails BEFORE headers are sent -> canonical 504 JSON envelope!
            short_proxy = LlmBudgetProxy(
                secret_store=vault, scrubber=scrubber, http_timeout_seconds=0.25
            )
            try:
                tok_j = short_proxy.issue_token(
                    session_id="ses_j504",
                    task_id="tsk_j504",
                    agent_id="agt_asgi",
                    provider="openai",
                    pinned_model="gpt-6-luna",
                    secret_store_ref="sec_oa",
                    upstream_base_url=f"http://127.0.0.1:{port}",
                )
                j_app = build_worker_plane_app(
                    mcp_server=mcp, llm_proxy=short_proxy, scrubber=scrubber
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=j_app), base_url="http://127.0.0.1:4311"
                ) as cli:
                    r504 = await cli.post(
                        "/llm-proxy/openai/v1/responses",
                        headers={"Authorization": f"Bearer {tok_j}"},
                        content=b'{"stalled_json": true}',
                    )
                assert r504.status_code == 504
                assert r504.json()["error"]["code"] == "llm_upstream_timeout"
            finally:
                await short_proxy.aclose()
        finally:
            await proxy.aclose()
    finally:
        srv.shutdown()
        srv.server_close()
        gw.close()
        db.close()
