"""Full-stack deterministic `$0` E2E tests spanning L0 kernel through L3 split HTTP listeners."""

from __future__ import annotations

import asyncio
import contextlib
import json
import pathlib
import sys
from typing import TYPE_CHECKING

import httpx

from sourdough.domain.types import WorkerSessionRequest, WorkerSessionResult
from sourdough.server import SourdoughRuntime, build_runtime

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

_SECRET_VAL = "sk-" + "e2e-connector-secret-never-leak-7777"


class _LoopbackVenue:
    """Async loopback HTTP test venue recording injected auth headers and simulating drops."""

    def __init__(self) -> None:
        self.received_auth: list[str] = []
        self.drop_next = False
        self._server: asyncio.Server | None = None
        self.base_url = ""

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        sock = self._server.sockets[0]
        port = int(sock.getsockname()[1])
        self.base_url = f"http://127.0.0.1:{port}"

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
            headers_txt = raw.decode("latin-1")
            auth_val = ""
            content_len = 0
            for line in headers_txt.split("\r\n")[1:]:
                low = line.lower()
                if low.startswith("authorization:"):
                    auth_val = line.split(":", 1)[1].strip()
                elif low.startswith("content-length:"):
                    content_len = int(line.split(":", 1)[1].strip())
            if content_len > 0:
                await asyncio.wait_for(reader.readexactly(content_len), timeout=5.0)
            self.received_auth.append(auth_val)
            if self.drop_next:
                self.drop_next = False
                writer.close()
                await writer.wait_closed()
                return
            body = json.dumps({"ok": True, "order_id": "ord_123"}).encode("utf-8")
            resp = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n".encode("ascii")
                + b"Connection: close\r\n\r\n"
                + body
            )
            writer.write(resp)
            await writer.drain()
        except asyncio.IncompleteReadError, TimeoutError, OSError:
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()


async def _mcp_call(
    work: httpx.AsyncClient,
    token: str,
    tool_name: str,
    arguments: dict[str, object],
) -> tuple[int, dict[str, object]]:
    resp = await work.post(
        "/mcp",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        },
    )
    if resp.status_code != 200:
        return resp.status_code, {}
    payload = resp.json()
    result = payload.get("result", {})
    content = result.get("content", [])
    if isinstance(content, list) and content and isinstance(content[0], dict):
        parsed = json.loads(str(content[0].get("text", "{}")))
        if isinstance(parsed, dict):
            return 200, parsed
    return 200, payload if isinstance(payload, dict) else {}


async def _current_seq(work: httpx.AsyncClient, token: str) -> int:
    rc, state = await _mcp_call(work, token, "sourdough_company_state", {})
    assert rc == 200
    task_obj = state["task"]
    assert isinstance(task_obj, dict)
    return int(str(task_obj["latest_update_seq"]))


async def _run_until_idle(rt: SourdoughRuntime, *, ticks: int = 8) -> None:
    for _ in range(ticks):
        res = await rt.scheduler.tick_once()
        await rt.scheduler.wait_idle(timeout_seconds=15.0)
        if res["sessions_launched"] == 0 and res["triggers_fired"] == 0:
            break


async def _build_clients(
    company_dir: pathlib.Path,
    handler: Callable[[WorkerSessionRequest], Awaitable[WorkerSessionResult]],
) -> tuple[SourdoughRuntime, httpx.AsyncClient, httpx.AsyncClient, dict[str, str]]:
    rt = build_runtime(
        company_dir,
        control_url="http://127.0.0.1:4310",
        worker_url="http://127.0.0.1:4311",
        sandbox_mode="host",
        allow_dev_loopback=True,
        scripted_handler=handler,
    )
    ctrl = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rt.control_app), base_url="http://127.0.0.1:4310"
    )
    work = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rt.worker_app), base_url="http://127.0.0.1:4311"
    )
    return rt, ctrl, work, {"Authorization": f"Bearer {rt.host_token}"}


async def _handle_delivery_task(
    req: WorkerSessionRequest,
    *,
    work: httpx.AsyncClient,
    ctrl: httpx.AsyncClient,
    auth: dict[str, str],
    steered_flag: list[bool],
    critical_outcomes: list[str],
) -> WorkerSessionResult:
    clone = pathlib.Path(req.clone_dir)
    if req.mode == "review":
        detail = (await ctrl.get(f"/api/v1/tasks/{req.task_id}", headers=auth)).json()
        target_sha = str(detail["task"]["target_sha"])
        rc, out = await _mcp_call(
            work,
            req.mcp_token,
            "sourdough_record_finding",
            {
                "title": "Clean-room review passed",
                "summary": "Verified src/critical/spec.md",
                "severity": "info",
                "reviewed_sha": target_sha,
                "outcome": "approved",
                "evidence": {
                    "observations": [{"source": "src/critical/spec.md", "excerpt": "verified"}]
                },
            },
        )
        assert rc == 200
        assert out.get("finding_id")
        return WorkerSessionResult(exit_code=0, summary="Reviewed cleanly")

    if "Deliver JSON" in req.prompt:
        (clone / "src").mkdir(parents=True, exist_ok=True)
        (clone / "src" / "deliverable.json").write_text('{"ok": false}', encoding="utf-8")
        rc1, r1 = await _mcp_call(
            work,
            req.mcp_token,
            "sourdough_submit",
            {"summary": "Bad draft", "expected_update_seq": 0},
        )
        assert rc1 == 200
        assert r1["status"] == "rejected"
        (clone / "src" / "deliverable.json").write_text('{"ok": true}', encoding="utf-8")
        rc2, r2 = await _mcp_call(
            work,
            req.mcp_token,
            "sourdough_submit",
            {"summary": "Fixed deliverable", "expected_update_seq": 0},
        )
        assert rc2 == 200
        assert r2["status"] == "merged"
        return WorkerSessionResult(exit_code=0, summary="Recovered and merged")

    if "Steered task" in req.prompt:
        (clone / "src").mkdir(parents=True, exist_ok=True)
        (clone / "src" / "steered.txt").write_text("v1", encoding="utf-8")
        if not steered_flag:
            steered_flag.append(True)
            r_st = await ctrl.post(
                f"/api/v1/tasks/{req.task_id}/steer",
                headers=auth,
                json={"note": "Include final token v2"},
            )
            assert r_st.status_code == 200
        rc1, r1 = await _mcp_call(
            work,
            req.mcp_token,
            "sourdough_submit",
            {"summary": "Stale attempt", "expected_update_seq": 0},
        )
        assert rc1 == 200
        assert r1["status"] == "stale_context"
        assert r1["latest_update_seq"] == 1
        (clone / "src" / "steered.txt").write_text("v2", encoding="utf-8")
        rc2, r2 = await _mcp_call(
            work,
            req.mcp_token,
            "sourdough_submit",
            {"summary": "Steered v2", "expected_update_seq": 1},
        )
        assert rc2 == 200
        assert r2["status"] == "merged"
        return WorkerSessionResult(exit_code=0, summary="Incorporated steering")

    (clone / "src" / "critical").mkdir(parents=True, exist_ok=True)
    (clone / "src" / "critical" / "spec.md").write_text("# Spec v1\n", encoding="utf-8")
    seq = await _current_seq(work, req.mcp_token)
    rc, res = await _mcp_call(
        work,
        req.mcp_token,
        "sourdough_submit",
        {"summary": "Critical spec", "expected_update_seq": seq},
    )
    assert rc == 200
    expected = "review_requested" if seq == 0 else "merged"
    assert res["status"] == expected
    critical_outcomes.append(str(res["status"]))
    return WorkerSessionResult(exit_code=0, summary=f"Critical submit: {res['status']}")


async def test_e2e_delivery_check_recovery_steering_peer_review_and_undo(
    tmp_path: pathlib.Path,
) -> None:
    """Verify standing-check recovery, mid-task steering, clean-room peer review, and [Undo]."""
    cdir = tmp_path / "e2e_delivery"
    work_box: list[httpx.AsyncClient] = []
    ctrl_box: list[httpx.AsyncClient] = []
    auth_box: list[dict[str, str]] = []
    steered_flag: list[bool] = []
    critical_outcomes: list[str] = []

    async def _handler(req: WorkerSessionRequest) -> WorkerSessionResult:
        return await _handle_delivery_task(
            req,
            work=work_box[0],
            ctrl=ctrl_box[0],
            auth=auth_box[0],
            steered_flag=steered_flag,
            critical_outcomes=critical_outcomes,
        )

    rt, ctrl, work, auth = await _build_clients(cdir, _handler)
    work_box.append(work)
    ctrl_box.append(ctrl)
    auth_box.append(auth)
    try:
        checks = {
            "checks": [
                {
                    "name": "verify_json",
                    "command": [
                        sys.executable,
                        "-c",
                        (
                            "import json, pathlib; "
                            "p = pathlib.Path('src/deliverable.json'); "
                            "assert (not p.exists()) or json.loads(p.read_text()).get('ok') is True"
                        ),
                    ],
                    "timeout_seconds": 15,
                }
            ]
        }
        assert (
            await ctrl.post(
                "/api/v1/company/init",
                headers=auth,
                json={
                    "name": "E2E Delivery Co",
                    "charter_md": "# E2E Charter\n",
                    "checks_json": json.dumps(checks),
                },
            )
        ).status_code == 201
        assert (
            await ctrl.put(
                "/api/v1/company/policy",
                headers=auth,
                json={"require_non_author_review_paths": ["src/critical/**"]},
            )
        ).status_code == 200
        for slug, globs in (("builder", ["src/**"]), ("reviewer", [])):
            assert (
                await ctrl.post(
                    "/api/v1/agents",
                    headers=auth,
                    json={
                        "slug": slug,
                        "name": slug.title(),
                        "harness": "scripted",
                        "model": "test-model",
                        "writable_path_globs": globs,
                    },
                )
            ).status_code == 201

        # 1. Standing-check rejection + in-session self-recovery.
        t1 = (
            await ctrl.post(
                "/api/v1/tasks",
                headers=auth,
                json={
                    "agent_slug": "builder",
                    "title": "Deliver JSON",
                    "instructions": "Deliver JSON",
                },
            )
        ).json()["task_id"]
        await _run_until_idle(rt)
        assert (await ctrl.get(f"/api/v1/tasks/{t1}", headers=auth)).json()["task"][
            "status"
        ] == "done"
        f1 = (
            await ctrl.get(
                "/api/v1/workspace/file", headers=auth, params={"path": "src/deliverable.json"}
            )
        ).json()
        assert json.loads(f1["content"]) == {"ok": True}

        # 2. Mid-task founder steering (`stale_context` -> incorporate -> merge).
        t2 = (
            await ctrl.post(
                "/api/v1/tasks",
                headers=auth,
                json={
                    "agent_slug": "builder",
                    "title": "Steered task",
                    "instructions": "Steered task",
                },
            )
        ).json()["task_id"]
        await _run_until_idle(rt)
        assert (await ctrl.get(f"/api/v1/tasks/{t2}", headers=auth)).json()["task"][
            "status"
        ] == "done"
        f2 = (
            await ctrl.get(
                "/api/v1/workspace/file", headers=auth, params={"path": "src/steered.txt"}
            )
        ).json()
        assert f2["content"] == "v2"

        # 3. Clean-room peer review + auto-wake + merge + idempotent 1-click [Undo].
        t3 = (
            await ctrl.post(
                "/api/v1/tasks",
                headers=auth,
                json={
                    "agent_slug": "builder",
                    "title": "Critical spec",
                    "instructions": "Critical spec",
                },
            )
        ).json()["task_id"]
        await _run_until_idle(rt, ticks=12)
        t3_task = (await ctrl.get(f"/api/v1/tasks/{t3}", headers=auth)).json()["task"]
        assert critical_outcomes == ["review_requested", "merged"]
        assert t3_task["status"] == "done"
        assert t3_task["rollback_sha"]
        all_tasks = (await ctrl.get("/api/v1/tasks", headers=auth)).json()["tasks"]
        review_children = [
            row
            for row in all_tasks
            if row["parent_task_id"] == t3 and row["mode"] == "review" and row["status"] == "done"
        ]
        assert len(review_children) == 1
        assert review_children[0]["agent_id"] != t3_task["agent_id"]
        assert review_children[0]["target_sha"] == t3_task["head_sha"]
        all_findings = (await ctrl.get("/api/v1/findings", headers=auth)).json()["findings"]
        assert any(
            f["task_id"] == review_children[0]["task_id"]
            and f["agent_id"] == review_children[0]["agent_id"]
            and json.loads(str(f["evidence_json"])).get("outcome") == "approved"
            and json.loads(str(f["evidence_json"])).get("reviewed_sha") == t3_task["head_sha"]
            for f in all_findings
        )
        u1 = (
            await ctrl.post(
                f"/api/v1/tasks/{t3}/undo", headers=auth, json={"reason": "Revert critical spec"}
            )
        ).json()
        assert u1["already_undone"] is False
        assert u1["reverted_sha"]
        u2 = (
            await ctrl.post(
                f"/api/v1/tasks/{t3}/undo", headers=auth, json={"reason": "Idempotent repeat"}
            )
        ).json()
        assert u2["already_undone"] is True
        assert u2["reverted_sha"] == u1["reverted_sha"]
        assert (
            await ctrl.get(
                "/api/v1/workspace/file", headers=auth, params={"path": "src/critical/spec.md"}
            )
        ).status_code == 404
    finally:
        await ctrl.aclose()
        await work.aclose()
        await rt.shutdown()


async def _handle_trade_task(
    req: WorkerSessionRequest, *, work: httpx.AsyncClient, venue: _LoopbackVenue
) -> WorkerSessionResult:
    clone = pathlib.Path(req.clone_dir)
    seq = await _current_seq(work, req.mcp_token)
    if seq == 0:
        rc, res = await _mcp_call(
            work,
            req.mcp_token,
            "sourdough_external_call",
            {
                "connector_slug": "venue",
                "client_call_id": "order-high-1",
                "method": "POST",
                "path": "/orders",
                "body": {"qty": 10},
                "claimed_amount_micros": 5_000_000,
            },
        )
        assert rc == 200
        assert res["status"] == "held_for_approval"
        return WorkerSessionResult(exit_code=0, summary="Held for financial stop")
    if seq == 1:
        venue.drop_next = True
        rc, res = await _mcp_call(
            work,
            req.mcp_token,
            "sourdough_external_call",
            {
                "connector_slug": "venue",
                "client_call_id": "order-ambig-2",
                "method": "POST",
                "path": "/orders",
                "body": {"qty": 1},
                "claimed_amount_micros": 500_000,
            },
        )
        assert rc == 200
        assert res["status"] == "unknown"
        return WorkerSessionResult(exit_code=0, summary="Hit unknown drop")
    (clone / "src").mkdir(parents=True, exist_ok=True)
    (clone / "src" / "trade_report.txt").write_text("reconciled", encoding="utf-8")
    rc, res = await _mcp_call(
        work,
        req.mcp_token,
        "sourdough_submit",
        {"summary": "Trade report", "expected_update_seq": seq},
    )
    assert rc == 200
    assert res["status"] == "merged"
    return WorkerSessionResult(exit_code=0, summary="Finished trade task")


async def _spawn_and_sigkill_running_session(company_dir: pathlib.Path) -> tuple[str, str]:
    """Run a child SourdoughRuntime, let one session reach running + write WIP, then SIGKILL it."""
    script = """
import asyncio, pathlib, sys
import httpx
from sourdough.server import build_runtime
from sourdough.domain.types import WorkerSessionRequest, WorkerSessionResult

async def main() -> None:
    cdir = pathlib.Path(sys.argv[1])
    entered = asyncio.Event()

    async def _hang(req: WorkerSessionRequest) -> WorkerSessionResult:
        clone = pathlib.Path(req.clone_dir)
        (clone / "src").mkdir(parents=True, exist_ok=True)
        (clone / "src" / "wip_note.txt").write_text("wip-before-crash", encoding="utf-8")
        entered.set()
        await asyncio.Future()
        return WorkerSessionResult(exit_code=0, summary="unreachable")

    rt = build_runtime(
        cdir,
        control_url="http://127.0.0.1:4310",
        worker_url="http://127.0.0.1:4311",
        sandbox_mode="host",
        allow_dev_loopback=True,
        scripted_handler=_hang,
    )
    auth = {"Authorization": f"Bearer {rt.host_token}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rt.control_app), base_url="http://127.0.0.1:4310"
    ) as ctrl:
        t_row = (
            await ctrl.post(
                "/api/v1/tasks",
                headers=auth,
                json={"agent_slug": "ops", "title": "Crashable", "instructions": "Crashable"},
            )
        ).json()
        tid = str(t_row["task_id"])
        await rt.scheduler.tick_once()
        await asyncio.wait_for(entered.wait(), timeout=10.0)
        detail = (await ctrl.get(f"/api/v1/tasks/{tid}", headers=auth)).json()
    sid = str(detail["sessions"][0]["session_id"])
    sys.stdout.write(f"READY {tid} {sid}\\n")
    sys.stdout.flush()
    await asyncio.Future()

asyncio.run(main())
"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        str(company_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert proc.stdout is not None
        raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=15.0)
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line.startswith("READY "):
            if proc.returncode is None:
                proc.kill()
            stderr_txt = ""
            if proc.stderr is not None:
                raw_err = await asyncio.wait_for(proc.stderr.read(), timeout=5.0)
                stderr_txt = raw_err.decode("utf-8", errors="replace")
            raise AssertionError(f"Child crash fixture failed: {line!r} | stderr={stderr_txt}")
        _, tid, sid = line.split(" ", 2)
    finally:
        if proc.returncode is None:
            proc.kill()
        await asyncio.wait_for(proc.wait(), timeout=10.0)
    return tid, sid


async def test_e2e_human_stops_financial_reconciliation_pause_and_crash_recovery(
    tmp_path: pathlib.Path,
) -> None:
    """Verify gated_merge, financial stop, unknown drop reconciliation, 0ms pause, and SIGKILL."""
    cdir = tmp_path / "e2e_stops"
    venue = _LoopbackVenue()
    await venue.start()
    work_box: list[httpx.AsyncClient] = []
    pause_gate = asyncio.Event()
    pause_cancel_observed = asyncio.Event()
    pause_cleanup_gate = asyncio.Event()
    session_entered = asyncio.Event()
    captured_token: list[str] = []

    async def _handler(req: WorkerSessionRequest) -> WorkerSessionResult:
        work = work_box[0]
        clone = pathlib.Path(req.clone_dir)
        if "Update Charter" in req.prompt:
            (clone / "COMPANY.md").write_text("# Updated Charter v2\n", encoding="utf-8")
            rc, res = await _mcp_call(
                work,
                req.mcp_token,
                "sourdough_submit",
                {"summary": "Charter edit", "expected_update_seq": 0},
            )
            assert rc == 200
            assert res["status"] == "proposal_opened"
            return WorkerSessionResult(exit_code=0, summary="Awaiting charter approval")
        if "Execute Trade" in req.prompt:
            return await _handle_trade_task(req, work=work, venue=venue)
        if "Crashable" in req.prompt:
            (clone / "src").mkdir(parents=True, exist_ok=True)
            (clone / "src" / "crashed_recovered.txt").write_text(
                "crash-converged", encoding="utf-8"
            )
            seq = await _current_seq(work, req.mcp_token)
            rc, res = await _mcp_call(
                work,
                req.mcp_token,
                "sourdough_submit",
                {"summary": "Recovered after crash", "expected_update_seq": seq},
            )
            assert rc == 200
            assert res["status"] == "merged"
            return WorkerSessionResult(exit_code=0, summary="Recovered after crash")
        if not pause_gate.is_set():
            captured_token.append(req.mcp_token)
            session_entered.set()
            try:
                await pause_gate.wait()
            except asyncio.CancelledError:
                pause_cancel_observed.set()
                while not pause_cleanup_gate.is_set():
                    with contextlib.suppress(asyncio.CancelledError):
                        await pause_cleanup_gate.wait()
                raise
            return WorkerSessionResult(exit_code=-9, summary="Killed on pause", killed=True)
        (clone / "src").mkdir(parents=True, exist_ok=True)
        (clone / "src" / "resumed.txt").write_text("recovered", encoding="utf-8")
        seq = await _current_seq(work, req.mcp_token)
        rc, res = await _mcp_call(
            work,
            req.mcp_token,
            "sourdough_submit",
            {"summary": "Resumed after restart", "expected_update_seq": seq},
        )
        assert rc == 200
        assert res["status"] == "merged"
        return WorkerSessionResult(exit_code=0, summary="Completed after restart")

    rt, ctrl, work, auth = await _build_clients(cdir, _handler)
    work_box.append(work)
    try:
        assert (
            await ctrl.post(
                "/api/v1/company/init",
                headers=auth,
                json={"name": "E2E Stops Co", "charter_md": "# Initial Charter\n"},
            )
        ).status_code == 201
        assert (
            await ctrl.put(
                "/api/v1/company/policy",
                headers=auth,
                json={
                    "financial_auto_approve_micros": 1_000_000,
                    "financial_monthly_limit_micros": 10_000_000,
                },
            )
        ).status_code == 200
        assert (
            await ctrl.post(
                "/api/v1/agents",
                headers=auth,
                json={
                    "slug": "ops",
                    "name": "Ops",
                    "harness": "scripted",
                    "model": "test-model",
                    "writable_path_globs": ["src/**", "COMPANY.md"],
                },
            )
        ).status_code == 201
        sec_id = (
            await ctrl.post(
                "/api/v1/secrets",
                headers=auth,
                json={"slug": "venue-key", "scope": "connector", "plaintext": _SECRET_VAL},
            )
        ).json()["secret_id"]
        assert (
            await ctrl.post(
                "/api/v1/connectors",
                headers=auth,
                json={
                    "slug": "venue",
                    "kind": "http",
                    "base_url": venue.base_url,
                    "allowed_hosts": ["127.0.0.1"],
                    "allowed_methods": ["POST"],
                    "allowed_paths": ["/orders"],
                    "operation_rules": [
                        {
                            "methods": ["POST"],
                            "path_globs": ["/orders"],
                            "action_risk": "financial",
                            "requires_approval": False,
                        }
                    ],
                    "secret_id": sec_id,
                    "auth_injection": {"kind": "bearer"},
                },
            )
        ).status_code == 201

        # 1. Protected-path gated_merge Proposal (wrong SHA fails closed 409, exact SHA merges).
        t_ch = (
            await ctrl.post(
                "/api/v1/tasks",
                headers=auth,
                json={
                    "agent_slug": "ops",
                    "title": "Update Charter",
                    "instructions": "Update Charter",
                },
            )
        ).json()["task_id"]
        await _run_until_idle(rt)
        p_ch = (
            await ctrl.get("/api/v1/proposals", headers=auth, params={"status": "pending"})
        ).json()["proposals"][0]
        assert p_ch["action_kind"] == "gated_merge"
        assert (
            await ctrl.post(
                f"/api/v1/proposals/{p_ch['proposal_id']}/resolve",
                headers=auth,
                json={"action": "approve", "expected_payload_sha256": "0" * 64},
            )
        ).status_code == 409
        assert (
            await ctrl.post(
                f"/api/v1/proposals/{p_ch['proposal_id']}/resolve",
                headers=auth,
                json={"action": "approve", "expected_payload_sha256": p_ch["payload_sha256"]},
            )
        ).status_code == 200
        assert (await ctrl.get(f"/api/v1/tasks/{t_ch}", headers=auth)).json()["task"][
            "status"
        ] == "done"
        assert (
            await ctrl.get("/api/v1/workspace/file", headers=auth, params={"path": "COMPANY.md"})
        ).json()["content"] == "# Updated Charter v2\n"

        # 2. Financial stop -> approve -> secret injected server-side -> unknown drop -> reconcile.
        t_tr = (
            await ctrl.post(
                "/api/v1/tasks",
                headers=auth,
                json={
                    "agent_slug": "ops",
                    "title": "Execute Trade",
                    "instructions": "Execute Trade",
                },
            )
        ).json()["task_id"]
        await _run_until_idle(rt)
        p_fin = (
            await ctrl.get("/api/v1/proposals", headers=auth, params={"status": "pending"})
        ).json()["proposals"][0]
        assert p_fin["stop_kind"] == "financial_threshold"
        assert (
            await ctrl.post(
                f"/api/v1/proposals/{p_fin['proposal_id']}/resolve",
                headers=auth,
                json={"action": "approve", "expected_payload_sha256": p_fin["payload_sha256"]},
            )
        ).status_code == 200
        assert venue.received_auth[0] == f"Bearer {_SECRET_VAL}"

        await _run_until_idle(rt)
        p_unk = (
            await ctrl.get("/api/v1/proposals", headers=auth, params={"status": "pending"})
        ).json()["proposals"][0]
        assert p_unk["stop_kind"] == "unresolvable_deadlock"
        assert (
            await ctrl.post(
                f"/api/v1/proposals/{p_unk['proposal_id']}/resolve",
                headers=auth,
                json={
                    "action": "reconcile",
                    "expected_payload_sha256": p_unk["payload_sha256"],
                    "reconcile_outcome": "failed",
                },
            )
        ).status_code == 200
        await _run_until_idle(rt)
        assert (await ctrl.get(f"/api/v1/tasks/{t_tr}", headers=auth)).json()["task"][
            "status"
        ] == "done"

        # 3. 0ms Company Pause mid-session -> immediate token revocation before teardown -> resume!
        t_ps = (
            await ctrl.post(
                "/api/v1/tasks",
                headers=auth,
                json={"agent_slug": "ops", "title": "Pausable", "instructions": "Pausable"},
            )
        ).json()["task_id"]
        await rt.scheduler.tick_once()
        await asyncio.wait_for(session_entered.wait(), timeout=5.0)
        pause_task = asyncio.create_task(
            ctrl.post("/api/v1/company/pause", headers=auth, json={"reason": "E2E pause"})
        )
        await asyncio.wait_for(pause_cancel_observed.wait(), timeout=5.0)
        # Verify 0ms revocation while the worker session is still mid-cancellation (pre-settlement).
        assert rt.scheduler.active_session_ids()
        assert not pause_task.done()
        revoked_code, _ = await _mcp_call(work, captured_token[0], "sourdough_company_state", {})
        assert revoked_code == 401
        pause_gate.set()
        pause_cleanup_gate.set()
        pause_resp = await asyncio.wait_for(pause_task, timeout=10.0)
        assert pause_resp.status_code == 200
        await rt.scheduler.wait_idle(timeout_seconds=10.0)
        assert (await ctrl.get(f"/api/v1/tasks/{t_ps}", headers=auth)).json()["task"][
            "status"
        ] == "queued"
        assert (await ctrl.post("/api/v1/company/resume", headers=auth)).status_code == 200
        await _run_until_idle(rt)
        assert (await ctrl.get(f"/api/v1/tasks/{t_ps}", headers=auth)).json()["task"][
            "status"
        ] == "done"
    finally:
        pause_gate.set()
        pause_cleanup_gate.set()
        await ctrl.aclose()
        await work.aclose()
        await rt.shutdown()

    # 4. Real OS-level SIGKILL of a child SourdoughRuntime mid-session -> recover_on_startup!
    t_cr, orphan_sid = await _spawn_and_sigkill_running_session(cdir)

    # Boot brand-new SourdoughRuntime on same <company_dir> (`start == recover`), recover & finish!
    rt2, ctrl2, work2, auth2 = await _build_clients(cdir, _handler)
    work_box[0] = work2
    try:
        # Before recovery, durable crash state (running task + running session) is still persisted.
        before_rec = (await ctrl2.get(f"/api/v1/tasks/{t_cr}", headers=auth2)).json()
        assert before_rec["task"]["status"] == "running"
        assert before_rec["sessions"][0]["status"] == "running"
        await rt2.scheduler.recover_on_startup()
        after_rec = (await ctrl2.get(f"/api/v1/tasks/{t_cr}", headers=auth2)).json()
        assert after_rec["task"]["status"] == "queued"
        assert any(
            s["session_id"] == orphan_sid and s["status"] == "interrupted"
            for s in after_rec["sessions"]
        )
        await _run_until_idle(rt2)
        br = (await ctrl2.get("/api/v1/briefing", headers=auth2)).json()
        assert br["presence"] == "quiet"
        assert (
            await ctrl2.get(
                "/api/v1/workspace/file", headers=auth2, params={"path": "src/resumed.txt"}
            )
        ).json()["content"] == "recovered"
        assert (
            await ctrl2.get(
                "/api/v1/workspace/file",
                headers=auth2,
                params={"path": "src/crashed_recovered.txt"},
            )
        ).json()["content"] == "crash-converged"
        assert (
            await ctrl2.get(
                "/api/v1/workspace/file", headers=auth2, params={"path": "src/wip_note.txt"}
            )
        ).json()["content"] == "wip-before-crash"
        audit_text = (await ctrl2.get("/api/v1/audit", headers=auth2)).text
        assert _SECRET_VAL not in audit_text
    finally:
        await ctrl2.aclose()
        await work2.aclose()
        await rt2.shutdown()
        await venue.close()
