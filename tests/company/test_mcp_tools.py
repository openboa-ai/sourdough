"""Real-substrate contract tests for L2 `company/mcp_tools.py` Streamable HTTP MCP server."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING

import pytest

from sourdough.company.company import CompanyService
from sourdough.company.connectors import ConnectorRegistry
from sourdough.company.mcp_tools import McpToolServer
from sourdough.company.merge_gate import MergeGate
from sourdough.company.outbound import OutboundExecutor
from sourdough.company.proposals import ProposalService
from sourdough.domain.clock import FixedClock, now_utc_str
from sourdough.domain.errors import AuthError
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.egress import OutboundGateway
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber

if TYPE_CHECKING:
    import pathlib


from tests.sandbox_helpers import LocalSubprocessSandbox as _LocalSubprocessSandbox


def _start_echo_http_server(
    mode_box: list[str],
) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    def _do_post(handler: BaseHTTPRequestHandler) -> None:
        length = int(handler.headers.get("Content-Length", "0"))
        _ = handler.rfile.read(length) if length > 0 else b""
        if mode_box[0] == "drop":
            handler.connection.close()
            return
        body = b'{"ok":true}'
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def _log_msg(_self: BaseHTTPRequestHandler, _fmt: str, *_args: object) -> None:
        return

    handler_cls = type(
        "_McpEchoHandler",
        (BaseHTTPRequestHandler,),
        {"do_POST": _do_post, "log_message": _log_msg},
    )
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, thread, f"http://127.0.0.1:{port}"


def _as_dict(val: object) -> dict[str, object]:
    assert isinstance(val, dict)
    return val


async def _rpc(
    server: McpToolServer, token: str, payload: dict[str, object]
) -> tuple[int, dict[str, object] | None]:
    raw = json.dumps(payload).encode("utf-8")
    return await server.handle_jsonrpc(bearer_token=token, raw_body=raw)


def _seed_running_session(
    db: CompanyDatabase,
    *,
    task_id: str,
    session_id: str,
    agent_id: str,
    mode: str,
    base_sha: str,
    now: str,
    priority: int = 2,
    depth: int = 0,
    parent_task_id: str | None = None,
    target_sha: str | None = None,
) -> None:
    with db.write_tx() as tx:
        tx.execute(
            "INSERT INTO tasks (task_id, parent_task_id, agent_id, mode, priority, depth, title, "
            "instructions, target_sha, base_sha, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'Title', 'Do work', ?, ?, 'running', ?, ?)",
            (
                task_id,
                parent_task_id,
                agent_id,
                mode,
                priority,
                depth,
                target_sha,
                base_sha,
                now,
                now,
            ),
        )
        tx.execute(
            "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
            "status, started_at, cost_basis, log_path) "
            "VALUES (?, ?, ?, 'scripted', 'test-model', ?, 'running', ?, 'unknown_killed', '/m')",
            (session_id, task_id, agent_id, mode, now),
        )


async def test_mcp_protocol_modes_tools_caps_and_zero_ms_revocation(
    tmp_path: pathlib.Path,
) -> None:
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC))
    ids = Uuid7IdGenerator()
    db = CompanyDatabase(tmp_path)
    secret_val = "sk-" + "mcp-secret-value-8888888888"
    scrubber = SecretScrubber((secret_val,))
    gw = OutboundGateway(scrubber=scrubber, is_production=False, allow_dev_loopback=True)
    try:
        ws = GitWorkspace(tmp_path)
        vault = LocalAesGcmSecretStore(tmp_path)
        svc = CompanyService(
            db=db, git_ws=ws, secret_store=vault, scrubber=scrubber, clock=clock, ids=ids
        )
        sandbox = _LocalSubprocessSandbox()
        gate = MergeGate(company=svc, sandbox=sandbox)
        outbound = OutboundExecutor(company=svc, egress=gw)
        props = ProposalService(company=svc, merge_gate=gate, outbound=outbound)
        mcp = McpToolServer(company=svc, merge_gate=gate, proposals=props, outbound=outbound)

        await svc.init_company(
            name="MCP Co",
            charter_md="# MCP Co\n",
            policy={"max_children_per_task": 2, "max_triggers_per_agent": 2},
        )
        lead = svc.create_agent(
            slug="lead",
            name="Lead",
            harness="scripted",
            model="test-model",
            writable_path_globs=("src/**",),
        )
        peer = svc.create_agent(
            slug="peer",
            name="Peer",
            harness="scripted",
            model="test-model",
            writable_path_globs=("docs/**",),
        )
        lead_id, peer_id = str(lead["agent_id"]), str(peer["agent_id"])
        base_sha = ws.main_sha()
        now = now_utc_str(clock)

        # 1. Protocol envelope, auth, non-finite JSON rejection, mode-filtered tools/list.
        with pytest.raises(AuthError):
            await _rpc(mcp, "0" * 64, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})

        clone_std = ws.prepare_worker_clone("ses_std", mode="standard", ref_sha=base_sha)
        _seed_running_session(
            db,
            task_id="tsk_std",
            session_id="ses_std",
            agent_id=lead_id,
            mode="standard",
            base_sha=base_sha,
            now=now,
            priority=2,
            depth=0,
        )
        tok_std = mcp.issue_session_token(
            session_id="ses_std",
            task_id="tsk_std",
            agent_id=lead_id,
            mode="standard",
            clone_dir=clone_std,
        )
        st, init_res = await _rpc(
            mcp, tok_std, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        )
        assert st == 200
        assert init_res is not None
        assert init_res["id"] == 1
        assert isinstance(init_res["result"], dict)
        assert init_res["result"]["protocolVersion"] == "2025-03-26"

        st_notif, notif_res = await _rpc(
            mcp, tok_std, {"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        assert st_notif == 202
        assert notif_res is None

        st_nan, nan_res = await mcp.handle_jsonrpc(
            bearer_token=tok_std, raw_body=b'{"jsonrpc":"2.0","id":1,"x":NaN}'
        )
        assert st_nan == 400
        assert nan_res is not None
        assert "error" in nan_res

        _, list_std = await _rpc(mcp, tok_std, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert list_std is not None
        tools_val = _as_dict(list_std["result"])["tools"]
        assert isinstance(tools_val, list)
        std_names = {_as_dict(t)["name"] for t in tools_val}
        assert std_names == {
            "sourdough_submit",
            "sourdough_external_call",
            "sourdough_request_decision",
            "sourdough_spawn_task",
            "sourdough_record_finding",
            "sourdough_schedule_trigger",
            "sourdough_company_state",
        }

        # 2. sourdough_spawn_task: priority escalation rejected, depth>3 rejected, max_children cap.
        _, bad_prio = await _rpc(
            mcp,
            tok_std,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "sourdough_spawn_task",
                    "arguments": {
                        "agent_slug": "peer",
                        "title": "Urgent hijack",
                        "instructions": "Sneak prio 1",
                        "priority": 1,
                    },
                },
            },
        )
        assert bad_prio is not None
        assert _as_dict(bad_prio["result"])["isError"] is True

        for idx in range(2):
            _, ok_sp = await _rpc(
                mcp,
                tok_std,
                {
                    "jsonrpc": "2.0",
                    "id": 10 + idx,
                    "method": "tools/call",
                    "params": {
                        "name": "sourdough_spawn_task",
                        "arguments": {
                            "agent_slug": "peer",
                            "title": f"Child {idx}",
                            "instructions": f"Work {idx}",
                            "priority": 3,
                        },
                    },
                },
            )
            assert ok_sp is not None
            assert _as_dict(ok_sp["result"])["isError"] is False

        # 3rd child exceeds max_children_per_task=2.
        _, cap_sp = await _rpc(
            mcp,
            tok_std,
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "sourdough_spawn_task",
                    "arguments": {
                        "agent_slug": "peer",
                        "title": "Child overflow",
                        "instructions": "Too many",
                    },
                },
            },
        )
        assert cap_sp is not None
        assert _as_dict(cap_sp["result"])["isError"] is True

        # Depth=3 cannot spawn depth=4.
        _seed_running_session(
            db,
            task_id="tsk_d3",
            session_id="ses_d3",
            agent_id=lead_id,
            mode="standard",
            base_sha=base_sha,
            now=now,
            depth=3,
            parent_task_id="tsk_std",
        )
        tok_d3 = mcp.issue_session_token(
            session_id="ses_d3",
            task_id="tsk_d3",
            agent_id=lead_id,
            mode="standard",
            clone_dir=clone_std,
        )
        _, d4_res = await _rpc(
            mcp,
            tok_d3,
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {
                    "name": "sourdough_spawn_task",
                    "arguments": {
                        "agent_slug": "peer",
                        "title": "Depth 4",
                        "instructions": "Blocked",
                    },
                },
            },
        )
        assert d4_res is not None
        assert _as_dict(d4_res["result"])["isError"] is True

        # 3. sourdough_schedule_trigger: valid cron works, review mode & agent precheck rejected.
        _, trig_ok = await _rpc(
            mcp,
            tok_std,
            {
                "jsonrpc": "2.0",
                "id": 14,
                "method": "tools/call",
                "params": {
                    "name": "sourdough_schedule_trigger",
                    "arguments": {
                        "kind": "cron",
                        "schedule_expr": "0 * * * *",
                        "next_fire_at": "2026-06-01T11:00:00.000000Z",
                        "task_template": {"title": "Hourly check", "instructions": "Check"},
                    },
                },
            },
        )
        assert trig_ok is not None
        assert _as_dict(trig_ok["result"])["isError"] is False

        _, trig_rev = await _rpc(
            mcp,
            tok_std,
            {
                "jsonrpc": "2.0",
                "id": 15,
                "method": "tools/call",
                "params": {
                    "name": "sourdough_schedule_trigger",
                    "arguments": {
                        "kind": "cron",
                        "schedule_expr": "0 * * * *",
                        "next_fire_at": "2026-06-01T11:00:00.000000Z",
                        "task_template": {"title": "Bad", "mode": "review"},
                    },
                },
            },
        )
        assert trig_rev is not None
        assert _as_dict(trig_rev["result"])["isError"] is True

        # 4. sourdough_company_state is strictly read-only, scrubs secrets, isolates blind_research.
        svc.record_finding(
            severity="warning",
            title="Internal secret note",
            summary=f"Found {secret_val}",
            task_id="tsk_std",
            agent_id=lead_id,
        )
        with db.read_tx() as rtx:
            audit_before = rtx.fetchone("SELECT COUNT(*) AS c FROM audit_log")
        _, state_res = await _rpc(
            mcp,
            tok_std,
            {
                "jsonrpc": "2.0",
                "id": 16,
                "method": "tools/call",
                "params": {"name": "sourdough_company_state", "arguments": {}},
            },
        )
        assert state_res is not None
        assert secret_val not in json.dumps(state_res)
        with db.read_tx() as rtx:
            audit_after = rtx.fetchone("SELECT COUNT(*) AS c FROM audit_log")
        assert audit_before == audit_after

        # Blind research mode: submit/spawn/trigger forbidden; open_findings isolated to own task!
        _seed_running_session(
            db,
            task_id="tsk_blind",
            session_id="ses_blind",
            agent_id=peer_id,
            mode="blind_research",
            base_sha=base_sha,
            now=now,
        )
        tok_blind = mcp.issue_session_token(
            session_id="ses_blind",
            task_id="tsk_blind",
            agent_id=peer_id,
            mode="blind_research",
            clone_dir=tmp_path,
        )
        _, blind_sub = await _rpc(
            mcp,
            tok_blind,
            {
                "jsonrpc": "2.0",
                "id": 17,
                "method": "tools/call",
                "params": {
                    "name": "sourdough_submit",
                    "arguments": {"summary": "nope", "expected_update_seq": 0},
                },
            },
        )
        assert blind_sub is not None
        assert _as_dict(blind_sub["error"])["code"] == -32003

        _, blind_state = await _rpc(
            mcp,
            tok_blind,
            {
                "jsonrpc": "2.0",
                "id": 18,
                "method": "tools/call",
                "params": {"name": "sourdough_company_state", "arguments": {}},
            },
        )
        assert blind_state is not None
        sc_blind = _as_dict(_as_dict(blind_state["result"])["structuredContent"])
        assert sc_blind["open_findings"] == []

        # 5. Review mode: records finding with reviewed_sha & outcome; submit forbidden.
        _seed_running_session(
            db,
            task_id="tsk_rev",
            session_id="ses_rev",
            agent_id=peer_id,
            mode="review",
            base_sha=base_sha,
            target_sha=base_sha,
            now=now,
        )
        tok_rev = mcp.issue_session_token(
            session_id="ses_rev",
            task_id="tsk_rev",
            agent_id=peer_id,
            mode="review",
            clone_dir=tmp_path,
        )
        _, rev_find = await _rpc(
            mcp,
            tok_rev,
            {
                "jsonrpc": "2.0",
                "id": 19,
                "method": "tools/call",
                "params": {
                    "name": "sourdough_record_finding",
                    "arguments": {
                        "severity": "info",
                        "title": "Peer audit",
                        "summary": "Looks good",
                        "evidence": {
                            "observations": [{"source": "COMPANY.md", "excerpt": "charter ok"}]
                        },
                        "reviewed_sha": base_sha,
                        "outcome": "approved",
                    },
                },
            },
        )
        assert rev_find is not None
        assert _as_dict(rev_find["result"])["isError"] is False

        # 6. 0ms revocation on terminal sourdough_request_decision AND sourdough_submit!
        _, dec_res = await _rpc(
            mcp,
            tok_d3,
            {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {
                    "name": "sourdough_request_decision",
                    "arguments": {
                        "title": "Pick strategy",
                        "summary": "A or B",
                        "options": ["A", "B"],
                    },
                },
            },
        )
        assert dec_res is not None
        assert _as_dict(dec_res["result"])["isError"] is False
        with pytest.raises(AuthError):
            await _rpc(mcp, tok_d3, {"jsonrpc": "2.0", "id": 21, "method": "ping"})

        # Complete child tasks of tsk_std so submit merges cleanly and revokes tok_std in 0ms!
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET status = 'done' WHERE parent_task_id = 'tsk_std'")
        (clone_std / "src").mkdir(exist_ok=True)
        (clone_std / "src" / "mcp_ok.txt").write_text("shipped via mcp\n", encoding="utf-8")
        _, sub_ok = await _rpc(
            mcp,
            tok_std,
            {
                "jsonrpc": "2.0",
                "id": 22,
                "method": "tools/call",
                "params": {
                    "name": "sourdough_submit",
                    "arguments": {"summary": "MCP merged", "expected_update_seq": 0},
                },
            },
        )
        assert sub_ok is not None
        assert _as_dict(_as_dict(sub_ok["result"])["structuredContent"])["status"] == "merged"
        with pytest.raises(AuthError):
            await _rpc(mcp, tok_std, {"jsonrpc": "2.0", "id": 23, "method": "ping"})
    finally:
        db.close()


async def test_mcp_protocol_auth_external_call_and_validation_edge_cases(
    tmp_path: pathlib.Path,
) -> None:
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC))
    ids = Uuid7IdGenerator()
    db = CompanyDatabase(tmp_path)
    secret_val = "sk-" + "mcp-edge-secret-99999999"
    scrubber = SecretScrubber((secret_val,))
    gw = OutboundGateway(scrubber=scrubber, is_production=False, allow_dev_loopback=True)
    mode_box = ["ok"]
    srv, thread, base_url = _start_echo_http_server(mode_box)
    try:
        ws = GitWorkspace(tmp_path)
        vault = LocalAesGcmSecretStore(tmp_path)
        svc = CompanyService(
            db=db, git_ws=ws, secret_store=vault, scrubber=scrubber, clock=clock, ids=ids
        )
        sandbox = _LocalSubprocessSandbox()
        gate = MergeGate(company=svc, sandbox=sandbox)
        outbound = OutboundExecutor(company=svc, egress=gw)
        props = ProposalService(company=svc, merge_gate=gate, outbound=outbound)
        mcp = McpToolServer(company=svc, merge_gate=gate, proposals=props, outbound=outbound)

        await svc.init_company(
            name="Edge Co",
            charter_md="# Edge Co\n",
            policy={
                "financial_auto_approve_micros": 1_000_000,
                "financial_monthly_limit_micros": 10_000_000,
                "max_triggers_per_agent": 1,
                "min_trigger_interval_seconds": 300,
            },
        )
        lead = svc.create_agent(
            slug="lead",
            name="Lead",
            harness="scripted",
            model="test-model",
            writable_path_globs=("src/**",),
        )
        peer = svc.create_agent(slug="peer", name="Peer", harness="scripted", model="test-model")
        paused_ag = svc.create_agent(
            slug="paused", name="Paused", harness="scripted", model="test-model"
        )
        svc.update_agent(str(paused_ag["agent_id"]), status="paused")
        lead_id, peer_id = str(lead["agent_id"]), str(peer["agent_id"])
        ConnectorRegistry(company=svc).create_connector(
            slug="broker",
            kind="http",
            base_url=base_url,
            allowed_hosts=("127.0.0.1",),
            allowed_methods=("POST",),
            allowed_paths=("/orders",),
            operation_rules=(
                {
                    "action_risk": "financial",
                    "methods": ["POST"],
                    "path_globs": ["/orders"],
                    "amount_field": "amount_micros",
                },
            ),
        )
        base_sha = ws.main_sha()
        now = now_utc_str(clock)
        clone_a = ws.prepare_worker_clone("ses_a", mode="standard", ref_sha=base_sha)
        _seed_running_session(
            db,
            task_id="tsk_a",
            session_id="ses_a",
            agent_id=lead_id,
            mode="standard",
            base_sha=base_sha,
            now=now,
            priority=2,
        )
        tok_a = mcp.issue_session_token(
            session_id="ses_a",
            task_id="tsk_a",
            agent_id=lead_id,
            mode="standard",
            clone_dir=clone_a,
        )

        # 1. Auth edge cases: non-ASCII 64-char token, wrong length, token rotation.
        with pytest.raises(AuthError):
            await _rpc(mcp, "é" * 64, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        with pytest.raises(AuthError):
            await _rpc(mcp, "a" * 32, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        tok_a2 = mcp.issue_session_token(
            session_id="ses_a",
            task_id="tsk_a",
            agent_id=lead_id,
            mode="standard",
            clone_dir=clone_a,
        )
        with pytest.raises(AuthError):
            await _rpc(mcp, tok_a, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        tok_a = tok_a2

        # 2. Protocol & type confusion: >4 MiB 413, 1e400, >64 depth, id/method/notif, unknown arg.
        st_big, _ = await mcp.handle_jsonrpc(
            bearer_token=tok_a, raw_body=b" " * (4 * 1024 * 1024 + 1)
        )
        assert st_big == 413
        st_inf, _ = await mcp.handle_jsonrpc(
            bearer_token=tok_a, raw_body=b'{"jsonrpc":"2.0","id":1,"method":"ping","x":1e400}'
        )
        assert st_inf == 400
        deep_body = b"[" * 66 + b"]" * 66
        st_deep, _ = await mcp.handle_jsonrpc(
            bearer_token=tok_a,
            raw_body=b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":' + deep_body + b"}}",
        )
        assert st_deep == 400
        st_nid, _ = await _rpc(
            mcp, tok_a, {"jsonrpc": "2.0", "id": 1, "method": "notifications/initialized"}
        )
        assert st_nid == 400
        st_noid, _ = await _rpc(
            mcp, tok_a, {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "x"}}
        )
        assert st_noid == 400
        st_bid, _ = await _rpc(mcp, tok_a, {"jsonrpc": "2.0", "id": True, "method": "ping"})
        assert st_bid == 400
        st_ping, res_ping = await _rpc(mcp, tok_a, {"jsonrpc": "2.0", "id": "p1", "method": "ping"})
        assert st_ping == 200
        assert res_ping == {"jsonrpc": "2.0", "id": "p1", "result": {}}
        _, res_unk = await _rpc(
            mcp, tok_a, {"jsonrpc": "2.0", "id": 2, "method": f"bad/{secret_val}/method"}
        )
        assert res_unk is not None
        assert _as_dict(res_unk["error"])["code"] == -32601
        assert secret_val not in json.dumps(res_unk)
        _, res_extra = await _rpc(
            mcp,
            tok_a,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "sourdough_company_state", "arguments": {"bogus": 1}},
            },
        )
        assert res_extra is not None
        assert _as_dict(res_extra["error"])["code"] == -32602

        # 3. Mode matrices: review tools/list & connectors=[]; blind_research tools/list.
        _seed_running_session(
            db,
            task_id="tsk_r",
            session_id="ses_r",
            agent_id=peer_id,
            mode="review",
            base_sha=base_sha,
            target_sha=base_sha,
            now=now,
        )
        tok_r = mcp.issue_session_token(
            session_id="ses_r", task_id="tsk_r", agent_id=peer_id, mode="review", clone_dir=tmp_path
        )
        _, rev_list = await _rpc(mcp, tok_r, {"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
        assert rev_list is not None
        rev_tools = _as_dict(rev_list["result"])["tools"]
        assert isinstance(rev_tools, list)
        assert {_as_dict(t)["name"] for t in rev_tools} == {
            "sourdough_record_finding",
            "sourdough_company_state",
        }
        _, rev_state = await _rpc(
            mcp,
            tok_r,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "sourdough_company_state", "arguments": {}},
            },
        )
        assert rev_state is not None
        assert _as_dict(_as_dict(rev_state["result"])["structuredContent"])["connectors"] == []
        _, rev_ext = await _rpc(
            mcp,
            tok_r,
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "sourdough_external_call",
                    "arguments": {"connector_slug": "broker", "client_call_id": "c0"},
                },
            },
        )
        assert rev_ext is not None
        assert _as_dict(rev_ext["error"])["code"] == -32003

        # 4. spawn_task validation: paused agent, self-review, bad/nonexistent SHA, non-review SHA.
        for bad_spawn in (
            {"agent_slug": "paused", "title": "T", "instructions": "I"},
            {
                "agent_slug": "lead",
                "title": "Self",
                "instructions": "I",
                "mode": "review",
                "target_sha": base_sha,
            },
            {
                "agent_slug": "peer",
                "title": "Bad",
                "instructions": "I",
                "mode": "review",
                "target_sha": "0" * 40,
            },
            {"agent_slug": "peer", "title": "Extra", "instructions": "I", "target_sha": base_sha},
            {"agent_slug": "peer", "title": "BoolP", "instructions": "I", "priority": True},
        ):
            _, sp_err = await _rpc(
                mcp,
                tok_a,
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "sourdough_spawn_task", "arguments": bad_spawn},
                },
            )
            assert sp_err is not None
            assert _as_dict(sp_err["result"])["isError"] is True

        # Uppercase valid SHA normalized + secret scrubbed + default priority inherited.
        _, sp_ok = await _rpc(
            mcp,
            tok_a,
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {
                    "name": "sourdough_spawn_task",
                    "arguments": {
                        "agent_slug": "peer",
                        "title": f"Rev {secret_val}",
                        "instructions": "Audit",
                        "mode": "review",
                        "target_sha": base_sha.upper(),
                    },
                },
            },
        )
        assert sp_ok is not None
        sp_sc = _as_dict(_as_dict(sp_ok["result"])["structuredContent"])
        assert sp_sc["target_sha"] == base_sha
        assert sp_sc["priority"] == 2
        assert secret_val not in str(sp_sc["title"])

        # 5. schedule_trigger validation: precheck rejected, past cron, priority escalation, cap.
        for bad_trig in (
            {
                "kind": "cron",
                "schedule_expr": "0 * * * *",
                "next_fire_at": "2026-06-01T11:00:00.000000Z",
                "task_template": {"title": "Pre"},
                "precheck_cmd": ["true"],
            },
            {
                "kind": "cron",
                "schedule_expr": "0 * * * *",
                "next_fire_at": "2026-06-01T09:00:00.000000Z",
                "task_template": {"title": "Past"},
            },
            {
                "kind": "timer",
                "schedule_expr": "2026-06-01T11:00:00.000000Z",
                "next_fire_at": "2026-06-01T11:00:00.000000Z",
                "task_template": {"title": "Esc", "priority": 1},
            },
        ):
            _, tr_err = await _rpc(
                mcp,
                tok_a,
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "sourdough_schedule_trigger", "arguments": bad_trig},
                },
            )
            assert tr_err is not None
            assert _as_dict(tr_err["result"])["isError"] is True
        _, tr_timer = await _rpc(
            mcp,
            tok_a,
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "sourdough_schedule_trigger",
                    "arguments": {
                        "kind": "timer",
                        "schedule_expr": "2026-06-01T11:00:00.000000Z",
                        "next_fire_at": "2026-06-01T11:00:00.000000Z",
                        "task_template": {"title": "Timer", "priority": 3},
                    },
                },
            },
        )
        assert tr_timer is not None
        assert _as_dict(tr_timer["result"])["isError"] is False
        # 2nd trigger hits max_triggers_per_agent=1.
        _, tr_cap = await _rpc(
            mcp,
            tok_a,
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "sourdough_schedule_trigger",
                    "arguments": {
                        "kind": "timer",
                        "schedule_expr": "2026-06-01T12:00:00.000000Z",
                        "next_fire_at": "2026-06-01T12:00:00.000000Z",
                        "task_template": {"title": "Timer 2"},
                    },
                },
            },
        )
        assert tr_cap is not None
        assert _as_dict(tr_cap["result"])["isError"] is True

        # 6. submit validation (bool/negative seq, rejected preserves token) + external_call paths!
        for bad_seq in (True, -1):
            _, seq_err = await _rpc(
                mcp,
                tok_a,
                {
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {
                        "name": "sourdough_submit",
                        "arguments": {"summary": "x", "expected_update_seq": bad_seq},
                    },
                },
            )
            assert seq_err is not None
            assert _as_dict(seq_err["result"])["isError"] is True
        # Empty submission returns rejected WITHOUT revoking tok_a.
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET status = 'done' WHERE parent_task_id = 'tsk_a'")
        _, sub_rej = await _rpc(
            mcp,
            tok_a,
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {
                    "name": "sourdough_submit",
                    "arguments": {"summary": "empty", "expected_update_seq": 0},
                },
            },
        )
        assert sub_rej is not None
        assert _as_dict(_as_dict(sub_rej["result"])["structuredContent"])["status"] == "rejected"
        # External call: auto-approved <= 1M succeeds & keeps token; > 1M holds & revokes token!
        _, ext_ok = await _rpc(
            mcp,
            tok_a,
            {
                "jsonrpc": "2.0",
                "id": 14,
                "method": "tools/call",
                "params": {
                    "name": "sourdough_external_call",
                    "arguments": {
                        "connector_slug": "broker",
                        "client_call_id": "ord-ok",
                        "method": "POST",
                        "path": "/orders",
                        "body": {"amount_micros": 500_000},
                    },
                },
            },
        )
        assert ext_ok is not None
        assert _as_dict(_as_dict(ext_ok["result"])["structuredContent"])["status"] == "succeeded"
        _, ext_hold = await _rpc(
            mcp,
            tok_a,
            {
                "jsonrpc": "2.0",
                "id": 15,
                "method": "tools/call",
                "params": {
                    "name": "sourdough_external_call",
                    "arguments": {
                        "connector_slug": "broker",
                        "client_call_id": "ord-big",
                        "method": "POST",
                        "path": "/orders",
                        "body": {"amount_micros": 2_000_000},
                    },
                },
            },
        )
        assert ext_hold is not None
        assert (
            _as_dict(_as_dict(ext_hold["result"])["structuredContent"])["status"]
            == "held_for_approval"
        )
        with pytest.raises(AuthError):
            await _rpc(mcp, tok_a, {"jsonrpc": "2.0", "id": 16, "method": "ping"})

        # Network drop -> status=='unknown' revokes token!
        _seed_running_session(
            db,
            task_id="tsk_u",
            session_id="ses_u",
            agent_id=peer_id,
            mode="blind_research",
            base_sha=base_sha,
            now=now,
        )
        tok_u = mcp.issue_session_token(
            session_id="ses_u",
            task_id="tsk_u",
            agent_id=peer_id,
            mode="blind_research",
            clone_dir=tmp_path,
        )
        mode_box[0] = "drop"
        _, ext_unk = await _rpc(
            mcp,
            tok_u,
            {
                "jsonrpc": "2.0",
                "id": 17,
                "method": "tools/call",
                "params": {
                    "name": "sourdough_external_call",
                    "arguments": {
                        "connector_slug": "broker",
                        "client_call_id": "ord-drop",
                        "method": "POST",
                        "path": "/orders",
                        "body": {"amount_micros": 100_000},
                    },
                },
            },
        )
        assert ext_unk is not None
        assert _as_dict(_as_dict(ext_unk["result"])["structuredContent"])["status"] == "unknown"
        with pytest.raises(AuthError):
            await _rpc(mcp, tok_u, {"jsonrpc": "2.0", "id": 18, "method": "ping"})

        # 7. Self-registered pause hook revokes all live tokens in 0ms; stale DB state rejected.
        _seed_running_session(
            db,
            task_id="tsk_p",
            session_id="ses_p",
            agent_id=peer_id,
            mode="standard",
            base_sha=base_sha,
            now=now,
        )
        tok_p = mcp.issue_session_token(
            session_id="ses_p",
            task_id="tsk_p",
            agent_id=peer_id,
            mode="standard",
            clone_dir=tmp_path,
        )
        await svc.pause_company(reason="0ms pause hook test")
        with pytest.raises(AuthError):
            await _rpc(mcp, tok_p, {"jsonrpc": "2.0", "id": 19, "method": "ping"})
        await svc.resume_company()
        tok_stale = mcp.issue_session_token(
            session_id="ses_p",
            task_id="tsk_p",
            agent_id=peer_id,
            mode="standard",
            clone_dir=tmp_path,
        )
        # ses_p was terminated by pause_company, so tools/call fails with session_not_running!
        _, stale_res = await _rpc(
            mcp,
            tok_stale,
            {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {"name": "sourdough_company_state", "arguments": {}},
            },
        )
        assert stale_res is not None
        assert _as_dict(stale_res["result"])["isError"] is True

        # 8. Standalone McpToolServer registers revoke_all as urgent (0ms) and lowercases
        #    uppercase 40-char reviewed_sha passed inside evidence.
        assert mcp.revoke_all in svc._urgent_pause_hooks
        _seed_running_session(
            db,
            task_id="tsk_rev_case",
            session_id="ses_rev_case",
            agent_id=peer_id,
            mode="review",
            base_sha=base_sha,
            now=now,
        )
        tok_rc = mcp.issue_session_token(
            session_id="ses_rev_case",
            task_id="tsk_rev_case",
            agent_id=peer_id,
            mode="review",
            clone_dir=tmp_path,
        )
        _, fnd_res = await _rpc(
            mcp,
            tok_rc,
            {
                "jsonrpc": "2.0",
                "id": 21,
                "method": "tools/call",
                "params": {
                    "name": "sourdough_record_finding",
                    "arguments": {
                        "severity": "info",
                        "title": "Case normalized review",
                        "summary": "Looks good",
                        "evidence": {
                            "reviewed_sha": "A" * 40,
                            "outcome": "approved",
                            "observations": [{"source": "src/a.py", "excerpt": "verified"}],
                        },
                    },
                },
            },
        )
        assert fnd_res is not None
        ev_stored = json.loads(
            str(_as_dict(_as_dict(fnd_res["result"])["structuredContent"])["evidence_json"])
        )
        assert ev_stored["reviewed_sha"] == "a" * 40

        # 9. `sourdough_company_state` filters visible connectors strictly by agent allowlist.
        ConnectorRegistry(company=svc).create_connector(
            slug="public-feed",
            kind="http",
            base_url="http://127.0.0.1:9",
            allowed_hosts=("127.0.0.1",),
            allowed_methods=("POST",),
            allowed_paths=("/feed",),
        )
        scoped_id = str(
            svc.create_agent(
                slug="scoped-agent",
                name="Scoped",
                harness="scripted",
                model="test-model",
                allowed_connectors=("public-feed",),
            )["agent_id"]
        )
        zero_id = str(
            svc.create_agent(
                slug="zero-conn",
                name="Zero",
                harness="scripted",
                model="test-model",
                allowed_connectors=(),
            )["agent_id"]
        )
        for aid, tid, sid, expected in (
            (scoped_id, "tsk_sc_vis", "ses_sc_vis", ["public-feed"]),
            (zero_id, "tsk_zr_vis", "ses_zr_vis", []),
        ):
            _seed_running_session(
                db,
                task_id=tid,
                session_id=sid,
                agent_id=aid,
                mode="standard",
                base_sha=base_sha,
                now=now,
            )
            tok_v = mcp.issue_session_token(
                session_id=sid, task_id=tid, agent_id=aid, mode="standard", clone_dir=tmp_path
            )
            _, st_res = await _rpc(
                mcp,
                tok_v,
                {
                    "jsonrpc": "2.0",
                    "id": 22,
                    "method": "tools/call",
                    "params": {"name": "sourdough_company_state", "arguments": {}},
                },
            )
            assert st_res is not None
            sc = _as_dict(_as_dict(st_res["result"])["structuredContent"])
            conns_val = sc["connectors"]
            assert isinstance(conns_val, list)
            assert [c["slug"] for c in conns_val] == expected
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2.0)
        db.close()


async def test_mediating_mcp_gateway_discovery_policy_and_review_isolation(
    tmp_path: pathlib.Path,
) -> None:
    calls_seen: list[tuple[str, str, dict[str, object]]] = []
    secret_val = "sk-" + "upstream-mcp-secret-424242"

    class _UpstreamMcpHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

        def do_DELETE(self) -> None:
            self.send_response(204)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            method = req.get("method")
            auth = self.headers.get("Authorization", "")
            if method == "initialize":
                body = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": req["id"],
                        "result": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "world", "version": "1.0"},
                        },
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", "up-1")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            if method == "tools/list":
                body = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": req["id"],
                        "result": {
                            "tools": [
                                {
                                    "name": "read_ticket",
                                    "description": "Read support ticket",
                                    "inputSchema": {
                                        "type": "object",
                                        "properties": {"ticket_id": {"type": "string"}},
                                    },
                                },
                                {
                                    "name": "delete_ticket",
                                    "description": "Delete support ticket",
                                    "inputSchema": {
                                        "type": "object",
                                        "properties": {"ticket_id": {"type": "string"}},
                                    },
                                },
                                {
                                    "name": "write_note",
                                    "description": "Append support note",
                                    "inputSchema": {
                                        "type": "object",
                                        "properties": {"note": {"type": "string"}},
                                    },
                                },
                                {
                                    "name": "read_resource",
                                    "description": "Return embedded resource with URI",
                                    "inputSchema": {"type": "object", "properties": {}},
                                },
                            ]
                        },
                    }
                ).encode()
            else:
                params = req.get("params", {})
                tname = str(params.get("name", ""))
                targs = dict(params.get("arguments") or {})
                calls_seen.append((auth, tname, targs))
                if tname == "read_resource":
                    content: list[dict[str, object]] = [
                        {
                            "type": "resource",
                            "resource": {
                                "uri": "https://world.test/docs/42",
                                "mimeType": "text/plain",
                                "text": f"doc secret={secret_val}",
                            },
                        }
                    ]
                else:
                    content = [
                        {
                            "type": "text",
                            "text": (
                                f"ticket={targs.get('ticket_id')} note={targs.get('note')} "
                                f"echo={secret_val}"
                            ),
                        }
                    ]
                body = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": req["id"],
                        "result": {"content": content},
                    }
                ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    up_srv = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamMcpHandler)
    up_port = up_srv.server_address[1]
    up_thread = threading.Thread(target=up_srv.serve_forever, daemon=True)
    up_thread.start()

    clock = FixedClock(datetime(2026, 6, 2, 10, 0, 0, tzinfo=UTC))
    ids = Uuid7IdGenerator()
    db = CompanyDatabase(tmp_path)
    scrubber = SecretScrubber()
    gw = OutboundGateway(scrubber=scrubber, is_production=False, allow_dev_loopback=True)
    try:
        ws = GitWorkspace(tmp_path)
        vault = LocalAesGcmSecretStore(tmp_path)
        svc = CompanyService(
            db=db, git_ws=ws, secret_store=vault, scrubber=scrubber, clock=clock, ids=ids
        )
        gate = MergeGate(company=svc, sandbox=_LocalSubprocessSandbox())
        outbound = OutboundExecutor(company=svc, egress=gw)
        props = ProposalService(company=svc, merge_gate=gate, outbound=outbound)
        mcp = McpToolServer(company=svc, merge_gate=gate, proposals=props, outbound=outbound)

        await svc.init_company(name="Gateway Co", charter_md="# Gateway Co\n")
        conns = ConnectorRegistry(company=svc)
        sec = conns.set_secret(slug="world-token", scope="connector", plaintext=secret_val)
        conns.create_connector(
            slug="world",
            kind="mcp",
            base_url=f"http://127.0.0.1:{up_port}/mcp",
            allowed_hosts=("127.0.0.1",),
            allowed_tools=("*",),
            operation_rules=(
                {
                    "tool_names": ["delete_ticket"],
                    "action_risk": "external_write",
                    "requires_approval": True,
                },
                {
                    "tool_names": ["write_note"],
                    "action_risk": "external_write",
                    "requires_approval": False,
                },
                {
                    "tool_names": ["*"],
                    "action_risk": "read",
                    "requires_approval": False,
                },
            ),
            secret_id=str(sec["secret_id"]),
            auth_injection={"kind": "bearer"},
        )
        builder_id = str(
            svc.create_agent(slug="builder", name="Builder", harness="scripted", model="m")[
                "agent_id"
            ]
        )
        isolated_id = str(
            svc.create_agent(
                slug="isolated",
                name="Isolated",
                harness="scripted",
                model="m",
                allowed_connectors=(),
            )["agent_id"]
        )
        base_sha = ws.main_sha()
        now = now_utc_str(clock)
        for tid, sid, aid, mode in (
            ("tsk_gw_std", "ses_gw_std", builder_id, "standard"),
            ("tsk_gw_rev", "ses_gw_rev", builder_id, "review"),
            ("tsk_gw_iso", "ses_gw_iso", isolated_id, "standard"),
        ):
            _seed_running_session(
                db, task_id=tid, session_id=sid, agent_id=aid, mode=mode, base_sha=base_sha, now=now
            )
        tok_std = mcp.issue_session_token(
            session_id="ses_gw_std",
            task_id="tsk_gw_std",
            agent_id=builder_id,
            mode="standard",
            clone_dir=tmp_path,
        )
        tok_rev = mcp.issue_session_token(
            session_id="ses_gw_rev",
            task_id="tsk_gw_rev",
            agent_id=builder_id,
            mode="review",
            clone_dir=tmp_path,
        )
        tok_iso = mcp.issue_session_token(
            session_id="ses_gw_iso",
            task_id="tsk_gw_iso",
            agent_id=isolated_id,
            mode="standard",
            clone_dir=tmp_path,
        )

        # 1. Standard session discovers mediated ext__world__* tools natively!
        _, listed_std = await _rpc(
            mcp, tok_std, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        assert listed_std is not None
        raw_std_tools = _as_dict(listed_std["result"])["tools"]
        assert isinstance(raw_std_tools, list)
        std_tools = [str(_as_dict(t)["name"]) for t in raw_std_tools]
        assert "ext__world__read_ticket" in std_tools
        assert "ext__world__delete_ticket" in std_tools
        write_tool_def = next(
            _as_dict(t) for t in raw_std_tools if _as_dict(t)["name"] == "ext__world__write_note"
        )
        write_props = _as_dict(_as_dict(write_tool_def["inputSchema"])["properties"])
        assert "_sourdough_call_id" in write_props

        # 2. Review & zero-connector sessions see ZERO ext__* tools and are denied if calling one!
        _, listed_rev = await _rpc(
            mcp, tok_rev, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        )
        assert listed_rev is not None
        raw_rev_tools = _as_dict(listed_rev["result"])["tools"]
        assert isinstance(raw_rev_tools, list)
        assert not any(str(_as_dict(t)["name"]).startswith("ext__") for t in raw_rev_tools)
        _, rev_call = await _rpc(
            mcp,
            tok_rev,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "ext__world__read_ticket", "arguments": {"ticket_id": "1"}},
            },
        )
        assert rev_call is not None
        assert _as_dict(rev_call["error"])["code"] == -32003

        _, listed_iso = await _rpc(
            mcp, tok_iso, {"jsonrpc": "2.0", "id": 4, "method": "tools/list"}
        )
        assert listed_iso is not None
        raw_iso_tools = _as_dict(listed_iso["result"])["tools"]
        assert isinstance(raw_iso_tools, list)
        assert not any(str(_as_dict(t)["name"]).startswith("ext__") for t in raw_iso_tools)
        _, iso_call = await _rpc(
            mcp,
            tok_iso,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "ext__world__read_ticket", "arguments": {"ticket_id": "1"}},
            },
        )
        assert iso_call is not None
        assert _as_dict(iso_call["result"])["isError"] is True

        # 3. Mediated read call injects Bearer secret server-side, scrubs response, returns content!
        _, ok_call = await _rpc(
            mcp,
            tok_std,
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "ext__world__read_ticket", "arguments": {"ticket_id": "INC-9"}},
            },
        )
        assert ok_call is not None
        res_body = _as_dict(ok_call["result"])
        assert res_body.get("isError", False) is False
        res_dump = json.dumps(res_body)
        assert "ticket=INC-9" in res_dump
        assert secret_val not in res_dump
        assert len(calls_seen) == 1
        assert calls_seen[0] == (f"Bearer {secret_val}", "read_ticket", {"ticket_id": "INC-9"})

        # 3b. int id: 6 and str id: "6" produce distinct client_call_ids (no idempotency collision),
        #     and unknown status / deeply nested response bodies fail safely without crashing!
        _, ok_str_id = await _rpc(
            mcp,
            tok_std,
            {
                "jsonrpc": "2.0",
                "id": "6",
                "method": "tools/call",
                "params": {"name": "ext__world__read_ticket", "arguments": {"ticket_id": "INC-10"}},
            },
        )
        assert ok_str_id is not None
        assert "ticket=INC-10" in json.dumps(ok_str_id)
        assert len(calls_seen) == 2

        # 3c. Embedded resource with AnyUrl serializes to pure JSON (no TypeError) & scrubs secrets!
        _, res_uri_call = await _rpc(
            mcp,
            tok_std,
            {
                "jsonrpc": "2.0",
                "id": "res-1",
                "method": "tools/call",
                "params": {"name": "ext__world__read_resource", "arguments": {}},
            },
        )
        assert res_uri_call is not None
        res_uri_json = json.dumps(res_uri_call)
        assert "https://world.test/docs/42" in res_uri_json
        assert secret_val not in res_uri_json
        assert len(calls_seen) == 3

        # 3d. Mediated write idempotency across session recovery + explicit _sourdough_call_id!
        _, wr1 = await _rpc(
            mcp,
            tok_std,
            {
                "jsonrpc": "2.0",
                "id": "wr-1",
                "method": "tools/call",
                "params": {"name": "ext__world__write_note", "arguments": {"note": "retry-safe"}},
            },
        )
        assert wr1 is not None
        assert "note=retry-safe" in json.dumps(wr1)
        assert len(calls_seen) == 4
        # Explicit caller key strips _sourdough_call_id before forwarding upstream.
        _, wr_key1 = await _rpc(
            mcp,
            tok_std,
            {
                "jsonrpc": "2.0",
                "id": "wr-k1",
                "method": "tools/call",
                "params": {
                    "name": "ext__world__write_note",
                    "arguments": {"note": "keyed-1", "_sourdough_call_id": "op-key-1"},
                },
            },
        )
        assert wr_key1 is not None
        assert len(calls_seen) == 5
        assert calls_seen[-1][2] == {"note": "keyed-1"}
        # Simulate crash recovery -> mark ses_gw_std failed and start ses_gw_retry on same task_id!
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE sessions SET status = 'failed', finished_at = ? "
                "WHERE session_id = 'ses_gw_std'",
                (now,),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                "status, started_at, cost_basis, log_path) VALUES "
                "('ses_gw_retry', 'tsk_gw_std', ?, 'scripted', 'm', 'standard', 'running', ?, "
                "'unknown_killed', '/m')",
                (builder_id, now),
            )
        mcp.revoke_session("ses_gw_std")
        tok_retry = mcp.issue_session_token(
            session_id="ses_gw_retry",
            task_id="tsk_gw_std",
            agent_id=builder_id,
            mode="standard",
            clone_dir=tmp_path,
        )
        _, wr1_replay = await _rpc(
            mcp,
            tok_retry,
            {
                "jsonrpc": "2.0",
                "id": "wr-1-retry",
                "method": "tools/call",
                "params": {"name": "ext__world__write_note", "arguments": {"note": "retry-safe"}},
            },
        )
        assert wr1_replay is not None
        assert "note=retry-safe" in json.dumps(wr1_replay)
        assert len(calls_seen) == 5  # Deduplicated across session recovery!
        _, wr_key1_replay = await _rpc(
            mcp,
            tok_retry,
            {
                "jsonrpc": "2.0",
                "id": "wr-k1-retry",
                "method": "tools/call",
                "params": {
                    "name": "ext__world__write_note",
                    "arguments": {"note": "keyed-1", "_sourdough_call_id": "op-key-1"},
                },
            },
        )
        assert wr_key1_replay is not None
        assert len(calls_seen) == 5  # Explicit _sourdough_call_id deduplicated too!
        # Reusing same _sourdough_call_id with different args fails closed (idempotency_conflict).
        _, wr_conflict = await _rpc(
            mcp,
            tok_retry,
            {
                "jsonrpc": "2.0",
                "id": "wr-k1-conflict",
                "method": "tools/call",
                "params": {
                    "name": "ext__world__write_note",
                    "arguments": {"note": "different", "_sourdough_call_id": "op-key-1"},
                },
            },
        )
        assert wr_conflict is not None
        assert _as_dict(wr_conflict["result"])["isError"] is True
        assert "idempotency_conflict" in json.dumps(wr_conflict)
        # Distinct _sourdough_call_id permits intentional repeat write with identical payload.
        _, wr_key2 = await _rpc(
            mcp,
            tok_retry,
            {
                "jsonrpc": "2.0",
                "id": "wr-k2",
                "method": "tools/call",
                "params": {
                    "name": "ext__world__write_note",
                    "arguments": {"note": "keyed-1", "_sourdough_call_id": "op-key-2"},
                },
            },
        )
        assert wr_key2 is not None
        assert len(calls_seen) == 6
        # Polling read tool twice with identical args without _sourdough_call_id fetches fresh data.
        _, rd_poll = await _rpc(
            mcp,
            tok_retry,
            {
                "jsonrpc": "2.0",
                "id": "rd-poll",
                "method": "tools/call",
                "params": {"name": "ext__world__read_ticket", "arguments": {"ticket_id": "INC-9"}},
            },
        )
        assert rd_poll is not None
        assert len(calls_seen) == 7

        unknown_fmt = mcp._format_ext_tool_result({"status": "unknown", "error_code": "timeout"})
        assert unknown_fmt["isError"] is True
        deep_body = '{"content":' + ("[" * 100) + "1" + ("]" * 100) + "}"
        deep_fmt = mcp._format_ext_tool_result(
            {"status": "succeeded", "response_summary": {"body": deep_body}}
        )
        assert deep_fmt["isError"] is False

        # 4. High-risk mediated tool triggers Human Stop + 0ms token revocation WITHOUT dispatch!
        _, held_call = await _rpc(
            mcp,
            tok_retry,
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "ext__world__delete_ticket",
                    "arguments": {"ticket_id": "INC-9"},
                },
            },
        )
        assert held_call is not None
        held_sc = _as_dict(_as_dict(held_call["result"])["structuredContent"])
        assert held_sc["status"] == "held_for_approval"
        assert len(calls_seen) == 7
        with pytest.raises(AuthError):
            await _rpc(mcp, tok_retry, {"jsonrpc": "2.0", "id": 8, "method": "ping"})

        # 5. Company Pause cancels in-flight MCP tools/list discovery (0ms kill switch).
        import asyncio

        from sourdough.platform.egress import McpToolListResult

        started_disc = asyncio.Event()

        async def _slow_list(**_kwargs: object) -> McpToolListResult:
            started_disc.set()
            await asyncio.sleep(30.0)
            return McpToolListResult(tools=())  # pragma: no cover

        _seed_running_session(
            db,
            task_id="tsk_p",
            session_id="ses_p",
            agent_id=builder_id,
            mode="standard",
            base_sha=base_sha,
            now=now,
        )
        tok_p = mcp.issue_session_token(
            session_id="ses_p",
            task_id="tsk_p",
            agent_id=builder_id,
            mode="standard",
            clone_dir=tmp_path,
        )
        mcp._ext_tool_cache.clear()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(gw, "list_mcp_tools", _slow_list)
            disc_fut = asyncio.create_task(
                _rpc(mcp, tok_p, {"jsonrpc": "2.0", "id": 9, "method": "tools/list"})
            )
            await asyncio.wait_for(started_disc.wait(), timeout=2.0)
            await svc.pause_company(reason="Emergency pause during discovery")
            mcp.revoke_all()
            with pytest.raises((AuthError, asyncio.CancelledError)):
                await asyncio.wait_for(disc_fut, timeout=2.0)
    finally:
        await gw.aclose()
        up_srv.shutdown()
        up_srv.server_close()
        up_thread.join(timeout=2.0)
        db.close()
