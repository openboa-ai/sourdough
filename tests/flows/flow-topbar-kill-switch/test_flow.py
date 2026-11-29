"""Connected end-to-end flow test for Top-Bar System Controls & Emergency Kill Switch."""

from __future__ import annotations

import http.client
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from sourdough.company.founding import FoundingTerms, found
from sourdough.company.governance import (
    BOARD_CONTROL_ROLE,
    BOARD_VIEWER_ROLE,
    EMERGENCY_SHUTDOWN,
    PAUSE_COMPANY,
    RESTRICTION_COMMAND,
    RESUME_COMPANY,
    SYSTEM_CONTROL_COMMAND,
    bind_board_principal,
)
from sourdough.ipc.web_bridge import ClientWebBridge
from sourdough.resident import ResidentCompanyService
from sourdough.runtime.engine import CompanyRuntime
from sourdough.runtime.registry import (
    DutyDescriptor,
    DutyOutcome,
    DutyRegistry,
)
from sourdough.storage.db import open_reader, read_tx, write_uow
from sourdough.storage.lease import hold_company_writer
from sourdough.storage.schema import enable_domain_v1
from sourdough.work import claim_work_run, create_work_item


def _bridge_request(
    base_url: str,
    method: str,
    path: str,
    *,
    cookie: str,
    body: dict | None = None,
) -> tuple[int, dict]:
    parsed = urlsplit(base_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    headers = {
        "Host": parsed.netloc,
        "Origin": origin,
        "Sec-Fetch-Site": "same-origin",
        "Cookie": cookie,
    }
    raw_body = b""
    if body is not None:
        raw_body = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
        if "command_id" in body:
            headers["Idempotency-Key"] = str(body["command_id"])
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=10.0)
    try:
        conn.request(method, path, body=raw_body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, json.loads(data.decode("utf-8")) if data else {}
    finally:
        conn.close()


def _bootstrap_cookie(bridge_url: str) -> str:
    parsed = urlsplit(bridge_url)
    target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=10.0)
    try:
        conn.request("GET", target, headers={"Host": parsed.netloc})
        resp = conn.getresponse()
        resp.read()
        set_cookie = resp.getheader("Set-Cookie", "")
        return set_cookie.split(";", 1)[0]
    finally:
        conn.close()


class ConnectedFlow(unittest.TestCase):
    def test_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ks-flow-") as raw:
            root = Path(raw)
            store = root / "co.sqlite"
            leases = root / "l"
            sock_dir = root / "s"
            leases.mkdir(mode=0o700)
            sock_dir.mkdir(mode=0o700)

            receipt = found(
                store,
                FoundingTerms(
                    "flow-ks-01",
                    "charter-v1",
                    "manage-company",
                    "profile-ks-v1",
                    company_name="Sourdough Capital",
                ),
            )
            cid = receipt.company_id
            fid = receipt.founder_id

            with hold_company_writer(store, cid, lease_directory=leases) as writer:
                bind_board_principal(
                    writer,
                    principal_id="board-owner",
                    role_name=BOARD_CONTROL_ROLE,
                )
                bind_board_principal(
                    writer,
                    principal_id="board-auditor",
                    role_name=BOARD_VIEWER_ROLE,
                )
                with write_uow(writer) as db:
                    enable_domain_v1(
                        db, "trading", company_id=cid, actor_id="board-owner"
                    )

            # 1. Verify top-bar operational_status, board_pause, resume, and viewer denial over ClientWebBridge.
            with ResidentCompanyService(
                store,
                cid,
                DutyRegistry(),
                socket_dir=sock_dir,
                lease_directory=leases,
                tick_interval_seconds=0.5,
            ) as service:
                with ClientWebBridge(
                    service.socket_path,
                    port=0,
                    principal="board-owner",
                ) as owner_bridge:
                    owner_cookie = _bootstrap_cookie(owner_bridge.info.url)
                    status, meta = _bridge_request(
                        owner_bridge.info.url,
                        "GET",
                        "/api/v1/meta",
                        cookie=owner_cookie,
                    )
                    self.assertEqual(status, 200)
                    self.assertEqual(meta["operational_status"]["state"], "running")
                    self.assertFalse(meta["operational_status"]["company_paused"])
                    self.assertEqual(
                        meta["supported_commands"][EMERGENCY_SHUTDOWN],
                        [SYSTEM_CONTROL_COMMAND],
                    )

                    # Top-bar quick pause -> operational_status flips to paused.
                    status, paused_resp = _bridge_request(
                        owner_bridge.info.url,
                        "POST",
                        "/api/v1/commands",
                        cookie=owner_cookie,
                        body={
                            "company_id": cid,
                            "command_id": "flow-pause-1",
                            "command_type": PAUSE_COMPANY,
                            "contract_version": RESTRICTION_COMMAND,
                            "preconditions": {
                                "charter_revision": "charter-v1",
                                "restriction_id": "rest-topbar-1",
                                "expected_restriction_revision": 0,
                            },
                            "payload": {
                                "cause_category": "board_pause",
                                "scope_ref": "company:all",
                                "reason": "Paused from top bar",
                            },
                        },
                    )
                    self.assertEqual(status, 200)
                    self.assertEqual(paused_resp["state"], "applied")

                    status, meta_paused = _bridge_request(
                        owner_bridge.info.url,
                        "GET",
                        "/api/v1/meta",
                        cookie=owner_cookie,
                    )
                    self.assertEqual(status, 200)
                    self.assertEqual(
                        meta_paused["operational_status"]["state"], "paused"
                    )
                    self.assertTrue(meta_paused["operational_status"]["company_paused"])
                    pauses = meta_paused["operational_status"]["active_company_pauses"]
                    self.assertEqual(len(pauses), 1)
                    self.assertEqual(pauses[0]["restriction_id"], "rest-topbar-1")

                    # Top-bar resume -> operational_status returns to running.
                    status, resume_resp = _bridge_request(
                        owner_bridge.info.url,
                        "POST",
                        "/api/v1/commands",
                        cookie=owner_cookie,
                        body={
                            "company_id": cid,
                            "command_id": "flow-resume-1",
                            "command_type": RESUME_COMPANY,
                            "contract_version": RESTRICTION_COMMAND,
                            "preconditions": {
                                "charter_revision": "charter-v1",
                                "restriction_id": "rest-topbar-1",
                                "expected_restriction_revision": 1,
                            },
                            "payload": {"reason": "Resumed from top bar"},
                        },
                    )
                    self.assertEqual(status, 200)
                    self.assertEqual(resume_resp["state"], "applied")

                    status, meta_resumed = _bridge_request(
                        owner_bridge.info.url,
                        "GET",
                        "/api/v1/meta",
                        cookie=owner_cookie,
                    )
                    self.assertEqual(status, 200)
                    self.assertEqual(
                        meta_resumed["operational_status"]["state"], "running"
                    )

                # Viewer bridge MUST be denied emergency_shutdown fail-closed.
                with ClientWebBridge(
                    service.socket_path,
                    port=0,
                    principal="board-auditor",
                ) as viewer_bridge:
                    viewer_cookie = _bootstrap_cookie(viewer_bridge.info.url)
                    status, _err = _bridge_request(
                        viewer_bridge.info.url,
                        "POST",
                        "/api/v1/commands",
                        cookie=viewer_cookie,
                        body={
                            "company_id": cid,
                            "command_id": "flow-ks-viewer-deny",
                            "command_type": EMERGENCY_SHUTDOWN,
                            "contract_version": SYSTEM_CONTROL_COMMAND,
                            "preconditions": {
                                "charter_revision": "charter-v1",
                                "restriction_id": "kill-viewer",
                            },
                            "payload": {"reason": "Viewer unauthorized kill"},
                        },
                    )
                    self.assertEqual(status, 403)

            # 2. Seed an active running work_run + a due work item, then trigger live kill switch via run-company + WebBridge.
            with hold_company_writer(store, cid, lease_directory=leases) as writer:
                with write_uow(writer) as db:
                    item_active, _ = create_work_item(
                        db,
                        company_id=cid,
                        owner_agent_id=fid,
                        duty_kind="work.discovery_review",
                        source_kind="manual",
                        source_id="flow-ks-run",
                        dedupe_key="flow-ks-run",
                    )
                    active_run = claim_work_run(
                        db,
                        company_id=cid,
                        work_item_id=item_active.work_item_id,
                        lease_owner="external-worker",
                        lease_ttl_ns=600_000_000_000,
                    )
                    create_work_item(
                        db,
                        company_id=cid,
                        owner_agent_id=fid,
                        duty_kind="ceo.respond_message",
                        source_kind="manual",
                        source_id="flow-ks-due",
                        dedupe_key="flow-ks-due",
                    )

            with subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "sourdough.cli",
                    "run-company",
                    str(store),
                    "--company-id",
                    cid,
                    "--socket-dir",
                    str(sock_dir),
                    "--lease-dir",
                    str(leases),
                    "--principal",
                    "board-owner",
                    "--web-port",
                    "0",
                    "--tick-interval",
                    "1.0",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as proc:
                try:
                    assert proc.stdout is not None
                    line = proc.stdout.readline()
                    self.assertTrue(line, "Expected run-company JSON announcement")
                    info = json.loads(line)
                    web_url = info["web_url"]
                    sock_path = Path(info["socket_path"])
                    cookie = _bootstrap_cookie(web_url)

                    status, ks_resp = _bridge_request(
                        web_url,
                        "POST",
                        "/api/v1/commands",
                        cookie=cookie,
                        body={
                            "company_id": cid,
                            "command_id": "flow-ks-apply",
                            "command_type": EMERGENCY_SHUTDOWN,
                            "contract_version": SYSTEM_CONTROL_COMMAND,
                            "preconditions": {
                                "charter_revision": "charter-v1",
                                "restriction_id": "kill-switch-flow",
                            },
                            "payload": {"reason": "End-to-end emergency kill switch"},
                        },
                    )
                    self.assertEqual(status, 200)
                    self.assertEqual(ks_resp["state"], "applied")
                    self.assertTrue(ks_resp["result"]["shutdown_scheduled"])
                    self.assertIn(
                        active_run.run_id, ks_resp["result"]["interrupted_run_ids"]
                    )

                    rc = proc.wait(timeout=10.0)
                    self.assertEqual(rc, 0)
                    self.assertFalse(sock_path.exists())
                finally:
                    if proc.poll() is None:
                        proc.terminate()
                        proc.wait(timeout=5)

            # 3. Verify safe-paused state on reopen: writer lease is free, pause persists, zero work dispatches.
            executed: list[str] = []
            registry = DutyRegistry()
            registry.register(
                DutyDescriptor(
                    duty_kind="ceo.respond_message",
                    execute=lambda _ctx: (
                        executed.append("ceo.respond_message")
                        or DutyOutcome(disposition="settled", result={"ok": True})
                    ),
                )
            )
            runtime = CompanyRuntime(store, cid, registry, lease_directory=leases)
            reopen_summary = runtime.step(max_dispatches=8)
            self.assertEqual(reopen_summary.executed_runs, ())
            self.assertEqual(executed, [])

            with closing(open_reader(store)) as db, read_tx(db):
                row = db.execute(
                    """SELECT cause_category, scope_ref, active
                       FROM restriction_cause
                       WHERE company_id = ? AND restriction_id = 'kill-switch-flow'""",
                    (cid,),
                ).fetchone()
                self.assertEqual(row, ("emergency_shutdown", "company:all", 1))
                run_row = db.execute(
                    "SELECT status FROM work_runs WHERE company_id = ? AND run_id = ?",
                    (cid, active_run.run_id),
                ).fetchone()
                self.assertEqual(run_row, ("cancelled",))


if __name__ == "__main__":
    unittest.main()
