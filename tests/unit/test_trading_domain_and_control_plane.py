"""Tests for Trading Domain plugin, UDS Control Plane, WebBridge, and MCP stdio-to-UDS bridge."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from time import time_ns

from sourdough.agent import (
    DirectGatewayClient,
    LocalDeskHandle,
    UdsGatewayBridgeServer,
    project_desk_files,
)
from sourdough.company import (
    ControlPlaneClient,
    InMemoryCompanyVault,
    access,
    events,
    inbox,
    timers,
)
from sourdough.foundation import desk_fs
from sourdough.foundation.contracts import CallerPrincipal
from sourdough.foundation.storage import write_tx
from sourdough.resident import ResidentCompanyService, found_company_store

_MCP_BRIDGE = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "sourdough"
    / "agent"
    / "adapters"
    / "mcp_bridge.py"
)


class TestTradingDomainAndControlPlane(unittest.TestCase):
    def test_control_plane_projections_extensions_and_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "company.sqlite"
            sock_dir = root / "s"
            lease_dir = root / "l"
            founded = found_company_store(
                store_path=store,
                company_name="Control Plane Co",
                founder_runtime_binding={
                    "provider": "scripted",
                    "model": "gpt-6-luna",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                initial_capital_minor=20_000_000,
                enable_trading_domain=True,
                grant_founder_trading=True,
                lease_dir=lease_dir,
            )
            cid = founded["company"]["principal_id"]
            founder_id = founded["founder"]["principal_id"]

            service = ResidentCompanyService(
                store_path=store,
                company_id=cid,
                vault=InMemoryCompanyVault(),
                enable_trading_domain=True,
                socket_dir=sock_dir,
                lease_dir=lease_dir,
                web_port=0,
                start_llm_proxy=False,
            )
            info = service.start(run_background_loop=False)
            try:
                client = ControlPlaneClient(Path(info.socket_path))
                meta = client.meta()
                self.assertEqual(meta["company_id"], cid)
                self.assertEqual(meta["operational_status"], "live")
                self.assertIn("trading", meta["active_domains"])
                self.assertIn("autonomous company", meta["charter_text"])

                status, etag, graph = client.projection("agents-graph")
                self.assertEqual(status, 200)
                self.assertIsNotNone(etag)
                assert graph is not None
                self.assertFalse(graph["company_control"]["per_agent_controls_allowed"])
                self.assertEqual(len(graph["nodes"]), 1)
                self.assertGreaterEqual(len(graph["timers"]), 1)
                self.assertGreaterEqual(len(graph["subscriptions"]), 2)

                # Conditional GET with ETag returns 304.
                status_304, _, body_304 = client.projection(
                    "agents-graph", if_none_match=etag
                )
                self.assertEqual(status_304, 304)
                self.assertIsNone(body_304)

                # Generic extension projection serves Trading book_summary.
                s_ext, _, ext = client.projection("extensions/trading/book_summary")
                self.assertEqual(s_ext, 200)
                assert ext is not None
                self.assertEqual(ext["domain_name"], "trading")
                self.assertIn("BTC-USDT", ext["data"]["quotes"])

                # Unsupported per-agent manual wake command is rejected.
                s_bad, bad_res = client.submit_command(
                    company_id=cid,
                    command_id="cmd-bad-wake",
                    command_type="agent.wake",
                    payload={"agent_id": founder_id},
                )
                self.assertEqual(s_bad, 400)
                self.assertEqual(bad_res["state"], "denied")

                # Whole-company Pause & Resume via Control Plane commands.
                s_pause, pause_res = client.submit_command(
                    company_id=cid,
                    command_id="cmd-pause-1",
                    command_type="company.pause",
                    payload={"reason": "operator test pause"},
                )
                self.assertEqual(s_pause, 200)
                self.assertEqual(pause_res["state"], "applied")
                self.assertEqual(client.meta()["operational_status"], "paused")

                pause_id = pause_res["result"]["pause"]["pause_id"]
                s_res, res_res = client.submit_command(
                    company_id=cid,
                    command_id="cmd-resume-1",
                    command_type="company.resume",
                    payload={"pause_id": pause_id, "expected_revision": 1},
                )
                self.assertEqual(s_res, 200)
                self.assertEqual(res_res["state"], "applied")
                self.assertEqual(client.meta()["operational_status"], "live")

                # Verify WebBridge serves /api/v1/meta & /api/host-runtime/providers via Bearer token.
                assert service.web_info is not None
                req = urllib.request.Request(
                    f"{service.web_info.url}api/v1/meta",
                    headers={
                        "Authorization": f"Bearer {service.web_info.session_token}"
                    },
                )
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    web_meta = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(web_meta["company_id"], cid)

                req_prov = urllib.request.Request(
                    f"{service.web_info.url}api/host-runtime/providers",
                    headers={
                        "Authorization": f"Bearer {service.web_info.session_token}"
                    },
                )
                with urllib.request.urlopen(req_prov, timeout=5.0) as resp:
                    prov_data = json.loads(resp.read().decode("utf-8"))
                self.assertIn("cli_runtimes", prov_data)
                self.assertIn("api_providers", prov_data)

                # Board command receipt endpoint returns Board receipts but MUST hide agent private Desk calls!
                board_rcpt = client.command_receipt("cmd-pause-1")
                self.assertEqual(board_rcpt["status"], "found")

                now_d = time_ns() + 10
                with write_tx(service.conn):
                    ev_d = events.publish_event(
                        service.conn,
                        cid,
                        topic="timer:due",
                        producer_domain="company",
                        actor_id=cid,
                        target_ids=(founder_id,),
                        occurred_at_ns=now_d,
                    )
                    inbox.enqueue_inbox_item(
                        service.conn,
                        cid,
                        agent_id=founder_id,
                        event_id=ev_d["event_id"],
                        topic="timer:due",
                        now_ns=now_d,
                    )
                    claimed_d = inbox.claim_next_inbox_item(
                        service.conn, cid, agent_id=founder_id, now_ns=now_d
                    )
                assert claimed_d is not None
                item_d, _ = claimed_d
                f_actor = CallerPrincipal(
                    cid,
                    founder_id,
                    "agent",
                    run_id=item_d.run_id,
                    fencing_token=item_d.fencing_token,
                )
                w_d = service.gateway.call(
                    f_actor,
                    "desk.write",
                    {
                        "path": "memory/topics/private-notes.md",
                        "content": "eyes-only-secret",
                    },
                    call_id="c-agent-mem-w",
                )
                self.assertTrue(w_d.ok, w_d)
                r_d = service.gateway.call(
                    f_actor,
                    "desk.read",
                    {"path": "memory/topics/private-notes.md"},
                    call_id="c-agent-mem-r",
                )
                self.assertTrue(r_d.ok, r_d)
                draft_rcpt = client.command_receipt("c-agent-mem-r")
                self.assertEqual(draft_rcpt["status"], "not_found")
                s_det, _, agent_detail = client.projection(f"agents/{founder_id}")
                self.assertEqual(s_det, 200)
                assert agent_detail is not None
                mem_sum = agent_detail["desk_workspace"]["memory_summary"]
                self.assertGreaterEqual(mem_sum["file_count"], 1)
                self.assertGreater(mem_sum["total_bytes"], 0)
                detail_blob = json.dumps(agent_detail)
                self.assertNotIn("eyes-only-secret", detail_blob)
                self.assertNotIn("private-notes.md", detail_blob)

                # WebBridge security: unauthenticated GET / NEVER issues session cookie,
                # bootstrap_url works strictly once, and POST /api/v1/session requires Bearer auth.
                class _NoRedirect(urllib.request.HTTPRedirectHandler):
                    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN202
                        return None

                no_redir = urllib.request.build_opener(_NoRedirect)
                with no_redir.open(service.web_info.url, timeout=5.0) as root_resp:
                    self.assertIsNone(root_resp.headers.get("Set-Cookie"))
                with self.assertRaises(urllib.error.HTTPError) as unauth_ctx:
                    no_redir.open(f"{service.web_info.url}api/v1/meta", timeout=5.0)
                self.assertEqual(unauth_ctx.exception.code, 401)

                # First use of single-use bootstrap_url returns 303 + Set-Cookie; second use returns 401!
                with self.assertRaises(urllib.error.HTTPError) as boot_ctx:
                    no_redir.open(service.web_info.bootstrap_url, timeout=5.0)
                self.assertEqual(boot_ctx.exception.code, 303)
                cookie_hdr = boot_ctx.exception.headers.get("Set-Cookie") or ""
                self.assertIn(f"{service.web_info.cookie_name}=", cookie_hdr)

                with self.assertRaises(urllib.error.HTTPError) as replay_ctx:
                    no_redir.open(service.web_info.bootstrap_url, timeout=5.0)
                self.assertEqual(replay_ctx.exception.code, 401)
                self.assertIsNone(replay_ctx.exception.headers.get("Set-Cookie"))

                # Cookie issued via authenticated bootstrap accesses /api/v1/meta cleanly.
                cookie_pair = cookie_hdr.split(";", 1)[0]
                cookie_req = urllib.request.Request(
                    f"{service.web_info.url}api/v1/meta",
                    headers={"Cookie": cookie_pair},
                )
                with urllib.request.urlopen(cookie_req, timeout=5.0) as cresp:
                    self.assertEqual(
                        json.loads(cresp.read().decode("utf-8"))["company_id"], cid
                    )

                # Bearer-authenticated POST /api/v1/session also issues session cookie cleanly.
                sess_req = urllib.request.Request(
                    f"{service.web_info.url}api/v1/session",
                    method="POST",
                    headers={
                        "Authorization": f"Bearer {service.web_info.session_token}"
                    },
                )
                with urllib.request.urlopen(sess_req, timeout=5.0) as sresp:
                    self.assertIn(
                        f"{service.web_info.cookie_name}=",
                        sresp.headers.get("Set-Cookie") or "",
                    )
            finally:
                service.stop()

    def test_mcp_stdio_to_uds_gateway_bridge_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "company.sqlite"
            t0 = time_ns()
            founded = found_company_store(
                store_path=store,
                company_name="MCP Bridge Co",
                founder_runtime_binding={
                    "provider": "scripted",
                    "model": "gpt-6-luna",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                lease_dir=root / "l",
                now_ns=t0,
            )
            cid = founded["company"]["principal_id"]
            founder_id = founded["founder"]["principal_id"]

            service = ResidentCompanyService(
                store_path=store,
                company_id=cid,
                vault=InMemoryCompanyVault(),
                lease_dir=root / "l",
                start_control_plane=False,
                start_llm_proxy=False,
            )
            service.start(run_background_loop=False)
            try:
                now = max(t0, time_ns()) + 1
                with write_tx(service.conn):
                    timers.TimerScheduler().tick(service.conn, cid, now_ns=now)
                    events.EventBus().route(
                        service.conn,
                        cid,
                        enqueue_fn=inbox.enqueue_inbox_item,
                        now_ns=now,
                    )
                    claimed = inbox.claim_next_inbox_item(
                        service.conn, cid, agent_id=founder_id, now_ns=now
                    )
                assert claimed is not None
                item, _ = claimed
                founder = access.get_principal(service.conn, cid, founder_id)
                desk_root = desk_fs.resolve_desk_root(
                    root, str(founder["desk_path"]), principal_id=founder_id
                )
                project_desk_files(
                    desk_root,
                    company_name="MCP Bridge Co",
                    agent_id=founder_id,
                    display_name="Founder",
                    title="CEO",
                    role_names=("founder",),
                    installed_domains=(),
                )
                desk = LocalDeskHandle.open_for_run(desk_root, item.run_id)
                actor = CallerPrincipal(
                    cid,
                    founder_id,
                    "agent",
                    run_id=item.run_id,
                    fencing_token=item.fencing_token,
                )
                gw_client = DirectGatewayClient(service.gateway, actor)

                with UdsGatewayBridgeServer(gw_client, desk) as bridge:
                    rpc_input = (
                        "\n".join(
                            [
                                json.dumps(
                                    {
                                        "jsonrpc": "2.0",
                                        "id": 1,
                                        "method": "initialize",
                                        "params": {},
                                    }
                                ),
                                json.dumps(
                                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
                                ),
                                json.dumps(
                                    {
                                        "jsonrpc": "2.0",
                                        "id": 3,
                                        "method": "tools/call",
                                        "params": {
                                            "name": "desk__read",
                                            "arguments": {
                                                "path": "skills/work-and-wakeups/SKILL.md"
                                            },
                                        },
                                    }
                                ),
                                json.dumps(
                                    {
                                        "jsonrpc": "2.0",
                                        "id": 4,
                                        "method": "tools/call",
                                        "params": {
                                            "name": "company.status",
                                            "arguments": {},
                                        },
                                    }
                                ),
                            ]
                        )
                        + "\n"
                    )
                    proc = subprocess.run(
                        [
                            sys.executable,
                            "-I",
                            str(_MCP_BRIDGE),
                            "--mcp-bridge",
                            str(bridge.socket_path),
                            str(bridge.manifest_path),
                        ],
                        input=rpc_input,
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    lines = [
                        json.loads(line)
                        for line in proc.stdout.splitlines()
                        if line.strip()
                    ]
                    self.assertEqual(len(lines), 4)
                    self.assertEqual(
                        lines[0]["result"]["serverInfo"]["name"], "sourdough-gateway"
                    )
                    tool_names = {t["name"] for t in lines[1]["result"]["tools"]}
                    self.assertIn("desk__read", tool_names)
                    self.assertNotIn("desk__read_skill", tool_names)
                    self.assertIn("company__status", tool_names)
                    self.assertTrue(
                        all("." not in name for name in tool_names),
                        f"MCP tool names must not contain dots: {tool_names}",
                    )
                    skill_res = json.loads(lines[2]["result"]["content"][0]["text"])
                    self.assertTrue(skill_res["ok"])
                    status_res = json.loads(lines[3]["result"]["content"][0]["text"])
                    self.assertTrue(status_res["ok"])
                    self.assertEqual(status_res["data"]["operational_status"], "live")
            finally:
                service.stop()


if __name__ == "__main__":
    unittest.main()
