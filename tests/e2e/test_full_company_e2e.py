"""Live dual-listener `SourdoughServer` E2E with `$0` scripted workers over real `/mcp`."""

from __future__ import annotations

import asyncio
import datetime as dt
import http.server
import json
import subprocess
import sys
import threading
from dataclasses import asdict
from typing import TYPE_CHECKING

import httpx
import pytest

from sourdough.domain.types import OperationRule
from sourdough.server import ServerConfig, SourdoughServer

if TYPE_CHECKING:
    import pathlib


def _init_git_repo(repo_dir: pathlib.Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.name", "Founder"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.email", "founder@sourdough.local"],
        check=True,
        capture_output=True,
    )
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "app.py").write_text("ANSWER = 0\n", encoding="utf-8")
    checks = {
        "checks": [
            {
                "name": "syntax_ok",
                "command": [sys.executable, "-m", "py_compile", "src/app.py"],
                "timeout_seconds": 15,
            }
        ]
    }
    (repo_dir / ".sourdough").mkdir(parents=True, exist_ok=True)
    (repo_dir / ".sourdough" / "checks.json").write_text(
        json.dumps(checks, indent=2), encoding="utf-8"
    )
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-m", "initial"], check=True, capture_output=True
    )


def _start_ext_stub() -> tuple[http.server.ThreadingHTTPServer, str]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"status": "healthy", "path": self.path}).encode("utf-8")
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
    return srv, f"http://127.0.0.1:{port}"


async def _wait_work_status(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    work_id: str,
    wanted: set[str],
    *,
    timeout: float = 15.0,
) -> dict[str, object]:
    deadline = asyncio.get_running_loop().time() + timeout
    last: dict[str, object] = {}
    while asyncio.get_running_loop().time() < deadline:
        resp = await client.get(f"/api/v1/work/{work_id}", headers=headers)
        assert resp.status_code == 200
        raw = resp.json()
        assert isinstance(raw, dict)
        last = dict(raw)
        work = last["work"]
        if isinstance(work, dict) and str(work.get("status")) in wanted:
            return last
        await asyncio.sleep(0.05)
    raise AssertionError(f"Work {work_id} did not reach {wanted}; last={last}")


@pytest.mark.asyncio
async def test_full_company_live_e2e_dual_plane_mcp_wait_proposal_undo_and_restart(
    tmp_path: pathlib.Path,
) -> None:
    """Exercise full Company OS live over real HTTP Control + Worker Planes and server restart."""
    cdir = tmp_path / "e2e_node"
    product_repo = tmp_path / "product_repo"
    _init_git_repo(product_repo)
    ext_srv, ext_url = _start_ext_stub()

    srv = SourdoughServer(
        ServerConfig(
            company_dir=cdir,
            control_port=0,
            worker_port=0,
            sandbox="host",
            allow_dev_loopback=True,
            allow_private_hosts=True,
            poll_interval_seconds=0.05,
            log_level="warning",
        )
    )
    await srv.start()
    headers = {"Authorization": f"Bearer {srv.host_token}"}
    try:
        async with httpx.AsyncClient(base_url=srv.control_url, timeout=30.0) as client:
            # 1) Init company, attach external Git repo, add scripted agent & HTTP connector
            assert (
                await client.post(
                    "/api/v1/company/init", headers=headers, json={"name": "E2E Bakehouse"}
                )
            ).status_code == 201
            ws = (
                await client.post(
                    "/api/v1/workspaces",
                    headers=headers,
                    json={"slug": "product", "root_path": str(product_repo)},
                )
            ).json()
            assert ws["kind"] == "attached_git"

            assert (
                await client.post(
                    "/api/v1/connectors",
                    headers=headers,
                    json={
                        "slug": "crm",
                        "kind": "http",
                        "base_url": ext_url,
                        "allowed_methods": ["GET"],
                        "allowed_paths": ["/v1/**"],
                        "operation_rules": [
                            asdict(
                                OperationRule(
                                    action_risk="read", methods=("GET",), path_prefix="/v1/"
                                )
                            )
                        ],
                    },
                )
            ).status_code == 201

            ag = (
                await client.post(
                    "/api/v1/agents",
                    headers=headers,
                    json={
                        "slug": "builder",
                        "name": "Builder",
                        "mandate": "Ship code",
                        "harness": "scripted",
                        "model": "scripted-v1",
                        "writable_paths": ["product:**", "company:memory/agents/builder/**"],
                        "allowed_connectors": ["crm"],
                    },
                )
            ).json()

            # 2) Scripted worker calls live /mcp external_call + submit -> standing check -> merge
            script_deliver = json.dumps(
                {
                    "scripted": True,
                    "edits": {"src/app.py": "ANSWER = 42\n"},
                    "mcp_calls": [
                        {
                            "tool": "sourdough_external_call",
                            "arguments": {
                                "connector_slug": "crm",
                                "client_call_id": "health-1",
                                "method": "GET",
                                "path": "/v1/ping",
                            },
                        },
                        {
                            "tool": "sourdough_submit",
                            "arguments": {
                                "action": "complete",
                                "expected_update_seq": 0,
                                "summary": "Set ANSWER=42",
                            },
                        },
                    ],
                }
            )
            w1 = (
                await client.post(
                    "/api/v1/work",
                    headers=headers,
                    json={
                        "title": "Deliver ANSWER=42",
                        "instructions": script_deliver,
                        "agent_id": ag["agent_id"],
                        "workspace_slug": "product",
                    },
                )
            ).json()
            detail1 = await _wait_work_status(client, headers, w1["work_id"], {"done"})
            changesets1 = detail1["changesets"]
            assert isinstance(changesets1, list)
            assert len(changesets1) == 1
            chg1_id = str(changesets1[0]["changeset_id"])

            f_res = await client.get(
                "/api/v1/workspaces/product/file", headers=headers, params={"path": "src/app.py"}
            )
            assert f_res.status_code == 200
            assert f_res.json()["content"] == "ANSWER = 42\n"

            # Verify external action recorded + 1-click [Undo] reverts attached_git cleanly
            ext_actions = (await client.get("/api/v1/external-actions", headers=headers)).json()[
                "items"
            ]
            assert len(ext_actions) == 1
            assert ext_actions[0]["status"] == "succeeded"

            undo_res = await client.post(
                f"/api/v1/changesets/{chg1_id}/undo",
                headers=headers,
                json={"reason": "E2E rollback check"},
            )
            assert undo_res.status_code == 200
            assert undo_res.json()["already_reverted"] is False
            f_after = await client.get(
                "/api/v1/workspaces/product/file", headers=headers, params={"path": "src/app.py"}
            )
            assert f_after.json()["content"] == "ANSWER = 0\n"

            # 3) Scripted worker calls live /mcp sourdough_wait -> signal wakes it cleanly
            future_wake = (dt.datetime.now(dt.UTC) + dt.timedelta(hours=2)).strftime(
                "%Y-%m-%dT%H:%M:%S.%fZ"
            )
            script_wait = json.dumps(
                {
                    "scripted": True,
                    "mcp_calls": [
                        {
                            "tool": "sourdough_wait",
                            "arguments": {
                                "wake_at": future_wake,
                                "connector_slug": "crm",
                                "correlation_key": "ticket-99",
                            },
                        }
                    ],
                }
            )
            w_wait = (
                await client.post(
                    "/api/v1/work",
                    headers=headers,
                    json={
                        "title": "Await ticket reply",
                        "instructions": script_wait,
                        "agent_id": ag["agent_id"],
                    },
                )
            ).json()
            await _wait_work_status(client, headers, w_wait["work_id"], {"waiting"})
            sig_res = await client.post(
                "/api/v1/signals",
                headers=headers,
                json={
                    "connector_slug": "crm",
                    "external_event_id": "reply-99",
                    "correlation_key": "ticket-99",
                    "payload": {"reply": "approved"},
                },
            )
            assert sig_res.status_code == 201
            assert sig_res.json()["signal"]["routed_work_id"] == w_wait["work_id"]

            # 4) Scripted worker opens Proposal -> Founder resolves -> Taste Anchor mirrored
            script_dec = json.dumps(
                {
                    "scripted": True,
                    "mcp_calls": [
                        {
                            "tool": "sourdough_request_decision",
                            "arguments": {
                                "title": "Choose pricing tier",
                                "summary": "Should starter plan be $19 or $29?",
                                "options": ["$19", "$29"],
                            },
                        }
                    ],
                }
            )
            w_dec = (
                await client.post(
                    "/api/v1/work",
                    headers=headers,
                    json={
                        "title": "Pricing choice",
                        "instructions": script_dec,
                        "agent_id": ag["agent_id"],
                    },
                )
            ).json()
            await _wait_work_status(client, headers, w_dec["work_id"], {"blocked"})
            props = (
                await client.get("/api/v1/proposals", headers=headers, params={"status": "pending"})
            ).json()["items"]
            assert len(props) == 1
            prop = props[0]
            res_prop = await client.post(
                f"/api/v1/proposals/{prop['proposal_id']}/resolve",
                headers=headers,
                json={
                    "action": "approve",
                    "expected_payload_sha256": prop["payload_sha256"],
                    "resolution_note": "Keep starter pricing simple at $19.",
                },
            )
            assert res_prop.status_code == 200
            dec_md = (
                await client.get(
                    "/api/v1/workspaces/company/file",
                    headers=headers,
                    params={"path": "memory/company/founder-decisions.md"},
                )
            ).json()["content"]
            assert "Keep starter pricing simple at $19." in dec_md
    finally:
        await srv.stop()

    # 5) Brand-new server restart on same company_dir (`start == recover`) preserves full state
    srv2 = SourdoughServer(
        ServerConfig(
            company_dir=cdir,
            control_port=0,
            worker_port=0,
            sandbox="host",
            allow_dev_loopback=True,
            log_level="warning",
        )
    )
    await srv2.start()
    try:
        async with httpx.AsyncClient(base_url=srv2.control_url, timeout=30.0) as client2:
            h2 = {"Authorization": f"Bearer {srv2.host_token}"}
            co = (await client2.get("/api/v1/company", headers=h2)).json()
            assert co["name"] == "E2E Bakehouse"
            assert co["status"] == "active"
            changesets = (await client2.get("/api/v1/changesets", headers=h2)).json()["items"]
            assert any(c["status"] == "reverted" for c in changesets)
            audit = (await client2.get("/api/v1/audit", headers=h2)).json()["items"]
            assert len(audit) >= 8
    finally:
        await srv2.stop()
        ext_srv.shutdown()
