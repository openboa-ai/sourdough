"""Real-substrate contract tests for L2 `company/proposals.py` (4 Human Stops & Outbound)."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING

import pytest

from sourdough.company.briefing import build_briefing
from sourdough.company.company import CompanyService
from sourdough.company.connectors import ConnectorRegistry
from sourdough.company.merge_gate import MergeGate
from sourdough.company.outbound import OutboundExecutor
from sourdough.company.proposals import ProposalService
from sourdough.domain.clock import FixedClock, now_utc_str
from sourdough.domain.errors import (
    ConflictError,
    ForbiddenError,
    PausedError,
    PolicyDeniedError,
    ValidationError,
)
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.egress import OutboundGateway
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber
from tests.sandbox_helpers import LocalSubprocessSandbox

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Iterator


from tests.sandbox_helpers import LocalSubprocessSandbox as _LocalSubprocessSandbox


def _pending_proposals(props: ProposalService) -> list[dict[str, object]]:
    page = props.list_proposals(status="pending")
    rows = page["proposals"]
    assert isinstance(rows, list)
    return [r for r in rows if isinstance(r, dict)]


@pytest.fixture
def paper_venue() -> Iterator[tuple[str, list[dict[str, object]]]]:
    calls: list[dict[str, object]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

        def do_DELETE(self) -> None:
            self.send_response(200)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            calls.append(
                {"path": self.path, "body": raw, "auth": self.headers.get("Authorization")}
            )
            if self.path == "/v1/slow-order":
                time.sleep(2.5)
            if self.path == "/mcp":
                req = json.loads(raw)
                method = req.get("method")
                if method == "initialize":
                    body = json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req.get("id"),
                            "result": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {},
                                "serverInfo": {"name": "paper-venue", "version": "1.0"},
                            },
                        }
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Mcp-Session-Id", "mcp-ses-1")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if method == "notifications/initialized":
                    self.send_response(202)
                    self.end_headers()
                    return
                body = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": req.get("id"),
                        "result": {"content": [{"type": "text", "text": "ok"}]},
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/v1/flaky-order":
                self.send_response(503)
                self.end_headers()
                self.wfile.write(b"ambiguous upstream timeout")
                return
            if self.path == "/v1/bad-order":
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"invalid ticker")
                return
            payload = json.dumps({"order_id": f"ord_{len(calls)}", "status": "filled"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", calls
    finally:
        server.shutdown()
        server.server_close()


def _seed_task(svc: CompanyService, *, agent_id: str, mode: str, base_sha: str) -> tuple[str, str]:
    now = now_utc_str(svc.clock)
    tid = svc.ids.new_id("task")
    sid = svc.ids.new_id("session")
    with svc.db.write_tx() as tx:
        tx.execute(
            "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
            "base_sha, status, created_at, updated_at) "
            "VALUES (?, ?, ?, 2, 0, 'T', 'I', ?, 'running', ?, ?)",
            (tid, agent_id, mode, base_sha, now, now),
        )
        tx.execute(
            "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, status, "
            "started_at, cost_basis, log_path) "
            "VALUES (?, ?, ?, 'scripted', 'test-model', ?, 'running', ?, 'exact_proxy', '/tmp/s')",
            (sid, tid, agent_id, mode, now),
        )
    return tid, sid


def _budget_committed(svc: CompanyService) -> int:
    budget = build_briefing(svc.db, svc.clock)["budget"]
    assert isinstance(budget, dict)
    return int(str(budget["financial_monthly_committed_micros"]))


async def test_proposals_financial_stop_reconciliation_decision_and_gated_merge(
    tmp_path: pathlib.Path,
    paper_venue: tuple[str, list[dict[str, object]]],
) -> None:
    venue_url, calls = paper_venue
    clock = FixedClock(datetime(2026, 6, 15, 10, 0, 0, tzinfo=UTC))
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
        outbound = OutboundExecutor(company=svc, egress=gw)
        props = ProposalService(company=svc, merge_gate=gate, outbound=outbound)
        await svc.init_company(
            name="Quant Co",
            charter_md="# Quant Co\n",
            policy={
                "financial_auto_approve_micros": 100_000_000,
                "financial_monthly_limit_micros": 250_000_000,
            },
        )
        trader = svc.create_agent(
            slug="trader",
            name="Trader",
            harness="scripted",
            model="test-model",
            writable_path_globs=("src/**", "COMPANY.md"),
        )
        tid_agent = str(trader["agent_id"])
        sec = ConnectorRegistry(company=svc).set_secret(
            slug="broker-key", scope="connector", plaintext="broker-" + "live-secret-7777"
        )
        ConnectorRegistry(company=svc).create_connector(
            slug="paper",
            kind="http",
            base_url=venue_url,
            allowed_hosts=("127.0.0.1",),
            allowed_methods=("POST",),
            allowed_paths=("/v1/*",),
            operation_rules=[
                {
                    "action_risk": "financial",
                    "methods": ["POST"],
                    "path_globs": ["/v1/*"],
                    "amount_field": "notional_micros",
                }
            ],
            secret_id=str(sec["secret_id"]),
            auth_injection={"kind": "bearer"},
        )
        base = ws.main_sha()
        # 1. Clean-room review mode is strictly forbidden from calling external connectors.
        rtid, rsid = _seed_task(svc, agent_id=tid_agent, mode="review", base_sha=base)
        with pytest.raises(ForbiddenError):
            await outbound.execute_outbound_action(
                session_id=rsid,
                task_id=rtid,
                agent_id=tid_agent,
                connector_slug="paper",
                client_call_id="rev-1",
                method="POST",
                path="/v1/orders",
                body={"notional_micros": 10},
            )

        # 2. Autonomous financial order succeeds, reserves exact micros, and deduplicates safely.
        tid1, sid1 = _seed_task(svc, agent_id=tid_agent, mode="standard", base_sha=base)
        with pytest.raises(ValidationError):
            await outbound.execute_outbound_action(
                session_id=sid1,
                task_id=tid1,
                agent_id=tid_agent,
                connector_slug="paper",
                client_call_id="missing-amt",
                method="POST",
                path="/v1/orders",
                body={"symbol": "SPY"},
            )
        r1 = await outbound.execute_outbound_action(
            session_id=sid1,
            task_id=tid1,
            agent_id=tid_agent,
            connector_slug="paper",
            client_call_id="ord-1",
            method="POST",
            path="/v1/orders",
            body={"symbol": "SPY", "notional_micros": 50_000_000},
        )
        assert r1["status"] == "succeeded"
        assert len(calls) == 1
        # Exact duplicate idempotency_key returns stored receipt without re-dispatching.
        r1_dup = await outbound.execute_outbound_action(
            session_id=sid1,
            task_id=tid1,
            agent_id=tid_agent,
            connector_slug="paper",
            client_call_id="ord-1",
            method="POST",
            path="/v1/orders",
            body={"symbol": "SPY", "notional_micros": 50_000_000},
        )
        assert r1_dup["deduplicated"] is True
        assert len(calls) == 1
        with pytest.raises(ConflictError):
            await outbound.execute_outbound_action(
                session_id=sid1,
                task_id=tid1,
                agent_id=tid_agent,
                connector_slug="paper",
                client_call_id="ord-1",
                method="POST",
                path="/v1/orders",
                body={"symbol": "QQQ", "notional_micros": 50_000_000},
            )
        assert _budget_committed(svc) == 50_000_000

        # 3. Deterministic 400 failure releases financial reservation cleanly.
        r_bad = await outbound.execute_outbound_action(
            session_id=sid1,
            task_id=tid1,
            agent_id=tid_agent,
            connector_slug="paper",
            client_call_id="ord-bad",
            method="POST",
            path="/v1/bad-order",
            body={"symbol": "BAD", "notional_micros": 40_000_000},
        )
        assert r_bad["status"] == "failed"
        assert _budget_committed(svc) == 50_000_000

        # 4. Over-threshold order holds without reserving quota; approving debits & dispatches!
        r_held = await outbound.execute_outbound_action(
            session_id=sid1,
            task_id=tid1,
            agent_id=tid_agent,
            connector_slug="paper",
            client_call_id="ord-big",
            method="POST",
            path="/v1/orders",
            body={"symbol": "SPY", "notional_micros": 200_000_000},
        )
        assert r_held["status"] == "held_for_approval"
        assert _budget_committed(svc) == 50_000_000
        prop_id = str(r_held["proposal_id"])
        prop_row = _pending_proposals(props)[0]
        sha = str(prop_row["payload_sha256"])
        # Wrong payload_sha256 fails closed; reconcile on held fails closed.
        with pytest.raises(ConflictError):
            await props.resolve_proposal(
                proposal_id=prop_id, action="approve", expected_payload_sha256="0" * 64
            )
        with pytest.raises(ValidationError):
            await props.resolve_proposal(
                proposal_id=prop_id,
                action="reconcile",
                expected_payload_sha256=sha,
                reconcile_outcome="failed",
            )
        # Approve while paused fails closed; resume and approve dispatches + commits 200M!
        await svc.pause_company(reason="Check")
        with pytest.raises(PausedError):
            await props.resolve_proposal(
                proposal_id=prop_id, action="approve", expected_payload_sha256=sha
            )
        await svc.resume_company()
        approved = await props.resolve_proposal(
            proposal_id=prop_id, action="approve", expected_payload_sha256=sha
        )
        assert approved["status"] == "approved"
        assert approved["fulfillment_status"] == "completed"
        assert _budget_committed(svc) == 250_000_000

        # 5. Unknown 503 keeps reservation, blocks retries, and reconciles even while paused!
        tid2, sid2 = _seed_task(svc, agent_id=tid_agent, mode="standard", base_sha=base)
        svc.update_policy(
            {
                "financial_auto_approve_micros": 500_000_000,
                "financial_monthly_limit_micros": 500_000_000,
            }
        )
        r_unk = await outbound.execute_outbound_action(
            session_id=sid2,
            task_id=tid2,
            agent_id=tid_agent,
            connector_slug="paper",
            client_call_id="ord-flaky",
            method="POST",
            path="/v1/flaky-order",
            body={"symbol": "SPY", "notional_micros": 30_000_000},
        )
        assert r_unk["status"] == "unknown"
        assert _budget_committed(svc) == 280_000_000
        # Re-open task running artificially to prove unknown_action_pending circuit stop!
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (tid2,))
        with pytest.raises(ConflictError):
            await outbound.execute_outbound_action(
                session_id=sid2,
                task_id=tid2,
                agent_id=tid_agent,
                connector_slug="paper",
                client_call_id="ord-after-unk",
                method="POST",
                path="/v1/orders",
                body={"symbol": "SPY", "notional_micros": 10_000_000},
            )
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET status = 'blocked_proposal' WHERE task_id = ?", (tid2,))
        rec_prop = _pending_proposals(props)[0]
        rec_sha = str(rec_prop["payload_sha256"])
        # Reconcile as failed while PAUSED releases the 30M reservation cleanly!
        await svc.pause_company(reason="Investigating 503")
        with pytest.raises(ValidationError):
            await props.resolve_proposal(
                proposal_id=str(rec_prop["proposal_id"]),
                action="approve",
                expected_payload_sha256=rec_sha,
            )
        reconciled = await props.resolve_proposal(
            proposal_id=str(rec_prop["proposal_id"]),
            action="reconcile",
            expected_payload_sha256=rec_sha,
            reconcile_outcome="failed",
            resolution_note="Venue confirmed order never booked",
        )
        assert reconciled["status"] == "reconciled"
        assert _budget_committed(svc) == 250_000_000
        await svc.resume_company()

        # 6. Decision proposal + gated_merge approval fulfill cleanly without update_seq mismatch!
        tid3, sid3 = _seed_task(svc, agent_id=tid_agent, mode="standard", base_sha=base)
        dec = props.request_decision(
            session_id=sid3,
            task_id=tid3,
            agent_id=tid_agent,
            title="Choose broker",
            summary="Need direction",
            options=("A", "B"),
        )
        dec_res = await props.resolve_proposal(
            proposal_id=str(dec["proposal_id"]),
            action="approve",
            expected_payload_sha256=str(dec["payload_sha256"]),
            resolution_note="Pick A",
        )
        assert dec_res["status"] == "approved"

        tid4, sid4 = _seed_task(svc, agent_id=tid_agent, mode="standard", base_sha=base)
        clone4 = ws.prepare_worker_clone(sid4, mode="standard", ref_sha=base)
        (clone4 / "COMPANY.md").write_text("# Quant Co v2\n", encoding="utf-8")
        gm = await gate.submit_from_worker(
            session_id=sid4,
            task_id=tid4,
            clone_dir=clone4,
            summary="update charter",
            expected_update_seq=0,
        )
        assert gm.status == "proposal_opened"
        assert gm.proposal_id is not None
        gm_row = _pending_proposals(props)[0]
        gm_resolved = await props.resolve_proposal(
            proposal_id=str(gm_row["proposal_id"]),
            action="approve",
            expected_payload_sha256=str(gm_row["payload_sha256"]),
        )
        assert gm_resolved["merge_status"] == "merged"
        assert ws.read_file_at_ref("main", "COMPANY.md") == "# Quant Co v2\n"
    finally:
        await gw.aclose()
        db.close()


async def test_outbound_security_pause_drain_cross_month_mcp_and_startup_recovery(
    tmp_path: pathlib.Path,
    paper_venue: tuple[str, list[dict[str, object]]],
) -> None:
    venue_url, _ = paper_venue
    clock = FixedClock(datetime(2026, 6, 30, 23, 55, 0, tzinfo=UTC))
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
        outbound = OutboundExecutor(company=svc, egress=gw)
        props = ProposalService(company=svc, merge_gate=gate, outbound=outbound)
        await svc.init_company(
            name="Hardened Co",
            charter_md="# Hardened Co\n",
            policy={
                "financial_auto_approve_micros": 100_000_000,
                "financial_monthly_limit_micros": 500_000_000,
            },
        )
        agent = svc.create_agent(
            slug="ops",
            name="Ops",
            harness="scripted",
            model="test-model",
            writable_path_globs=("src/**", "COMPANY.md"),
        )
        aid = str(agent["agent_id"])
        secret_tok = "topsecret-" + "outbound-value-9911"
        sec = ConnectorRegistry(company=svc).set_secret(
            slug="ops-key", scope="connector", plaintext=secret_tok
        )
        ConnectorRegistry(company=svc).create_connector(
            slug="paper",
            kind="http",
            base_url=venue_url,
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
            secret_id=str(sec["secret_id"]),
            auth_injection={"kind": "bearer"},
        )
        ConnectorRegistry(company=svc).create_connector(
            slug="mcp-broker",
            kind="mcp",
            base_url=f"{venue_url}/mcp",
            allowed_hosts=("127.0.0.1",),
            allowed_tools=("quote", "trade"),
            operation_rules=[
                {"action_risk": "read", "tool_names": ["quote"]},
                {"action_risk": "financial", "tool_names": ["trade"], "amount_field": "amt"},
            ],
            secret_id=str(sec["secret_id"]),
            auth_injection={"kind": "bearer"},
        )
        base = ws.main_sha()
        t1, s1 = _seed_task(svc, agent_id=aid, mode="standard", base_sha=base)

        # 1. Disallowed HTTP method/path & MCP tool fail closed BEFORE creating any held proposal.
        with pytest.raises(PolicyDeniedError):
            await outbound.execute_outbound_action(
                session_id=s1,
                task_id=t1,
                agent_id=aid,
                connector_slug="paper",
                client_call_id="bad-meth",
                method="DELETE",
                path="/v1/orders",
                body={"amt": 1},
            )
        with pytest.raises(PolicyDeniedError):
            await outbound.execute_outbound_action(
                session_id=s1,
                task_id=t1,
                agent_id=aid,
                connector_slug="paper",
                client_call_id="bad-path",
                method="POST",
                path="/admin/wipe",
                body={"amt": 1},
            )
        with pytest.raises(PolicyDeniedError):
            await outbound.execute_outbound_action(
                session_id=s1,
                task_id=t1,
                agent_id=aid,
                connector_slug="mcp-broker",
                client_call_id="bad-tool",
                tool_name="delete_all",
                arguments={},
            )
        assert _pending_proposals(props) == []

        # 2. Secret exfiltration, NaN, bool, and int64 overflow fail closed cleanly (403/422).
        with pytest.raises(ForbiddenError):
            await outbound.execute_outbound_action(
                session_id=s1,
                task_id=t1,
                agent_id=aid,
                connector_slug="paper",
                client_call_id="leak",
                method="POST",
                path="/v1/orders",
                body={"amt": 1, "note": secret_tok},
            )
        for bad_amt in (float("nan"), True, 1 << 64, -5):
            with pytest.raises(ValidationError):
                await outbound.execute_outbound_action(
                    session_id=s1,
                    task_id=t1,
                    agent_id=aid,
                    connector_slug="paper",
                    client_call_id="bad-amt",
                    method="POST",
                    path="/v1/orders",
                    body={"amt": bad_amt},
                )

        # 3. blind_research mode allowed + MCP connector works end-to-end.
        tb, sb = _seed_task(svc, agent_id=aid, mode="blind_research", base_sha=base)
        rmcp = await outbound.execute_outbound_action(
            session_id=sb,
            task_id=tb,
            agent_id=aid,
            connector_slug="mcp-broker",
            client_call_id="q1",
            tool_name="quote",
            arguments={"sym": "SPY"},
        )
        assert rmcp["status"] == "succeeded"
        rmcp_trade = await outbound.execute_outbound_action(
            session_id=sb,
            task_id=tb,
            agent_id=aid,
            connector_slug="mcp-broker",
            client_call_id="tr1",
            tool_name="trade",
            arguments={"amt": 20_000_000},
        )
        assert rmcp_trade["status"] == "succeeded"
        assert _budget_committed(svc) == 20_000_000

        # 4. 0ms Pause cancels & drains inflight HTTP call -> settles unknown + retains 2026-06!
        inflight = asyncio.create_task(
            outbound.execute_outbound_action(
                session_id=s1,
                task_id=t1,
                agent_id=aid,
                connector_slug="paper",
                client_call_id="slow-1",
                method="POST",
                path="/v1/slow-order",
                body={"amt": 30_000_000},
            )
        )
        await asyncio.sleep(0.15)
        await svc.pause_company(reason="0ms drain test")
        with pytest.raises(asyncio.CancelledError):
            await inflight
        assert _budget_committed(svc) == 50_000_000
        unk_props = _pending_proposals(props)
        assert len(unk_props) == 1
        # Advance clock into NEXT MONTH (2026-07) and reconcile failed while PAUSED!
        clock.advance(timedelta(hours=2))
        assert _budget_committed(svc) == 0
        await props.resolve_proposal(
            proposal_id=str(unk_props[0]["proposal_id"]),
            action="reconcile",
            expected_payload_sha256=str(unk_props[0]["payload_sha256"]),
            reconcile_outcome="failed",
            resolution_note="Cancelled in June before booking",
        )
        with db.read_tx() as tx:
            june = tx.fetchone(
                "SELECT financial_committed_micros FROM budget_windows "
                "WHERE window_kind = 'company_monthly' AND window_key = '2026-06'"
            )
        assert june is not None
        assert june["financial_committed_micros"] == 20_000_000
        await svc.resume_company()

        # 5. Pause x Action matrix: approve & steer fail closed when paused; reject allowed.
        t2, s2 = _seed_task(svc, agent_id=aid, mode="standard", base_sha=base)
        dec = props.request_decision(
            session_id=s2, task_id=t2, agent_id=aid, title="Q", summary="Need input"
        )
        await svc.pause_company(reason="Matrix check")
        with pytest.raises(PausedError):
            await props.resolve_proposal(
                proposal_id=str(dec["proposal_id"]),
                action="approve",
                expected_payload_sha256=str(dec["payload_sha256"]),
            )
        with pytest.raises(PausedError):
            await props.resolve_proposal(
                proposal_id=str(dec["proposal_id"]),
                action="steer",
                expected_payload_sha256=str(dec["payload_sha256"]),
            )
        rej = await props.resolve_proposal(
            proposal_id=str(dec["proposal_id"]),
            action="reject",
            expected_payload_sha256=str(dec["payload_sha256"]),
        )
        assert rej["status"] == "rejected"
        await svc.resume_company()

        # 6. Paused agent rejected on gated_merge approval (proposal stays pending, never zombied!).
        t3, s3 = _seed_task(svc, agent_id=aid, mode="standard", base_sha=base)
        c3 = ws.prepare_worker_clone(s3, mode="standard", ref_sha=base)
        (c3 / "COMPANY.md").write_text("# Hardened Co v2\n", encoding="utf-8")
        gm = await gate.submit_from_worker(
            session_id=s3, task_id=t3, clone_dir=c3, summary="charter", expected_update_seq=0
        )
        assert gm.status == "proposal_opened"
        assert gm.proposal_id is not None
        gm_row = next(p for p in _pending_proposals(props) if p["proposal_id"] == gm.proposal_id)
        svc.update_agent(aid, status="paused")
        with pytest.raises(ConflictError):
            await props.resolve_proposal(
                proposal_id=gm.proposal_id,
                action="approve",
                expected_payload_sha256=str(gm_row["payload_sha256"]),
            )
        assert any(p["proposal_id"] == gm.proposal_id for p in _pending_proposals(props))
        svc.update_agent(aid, status="active")

        # 7. Startup recovery settles orphaned executing actions, stale fulfillments, & re-blocks!
        now = now_utc_str(clock)
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "base_sha, status, created_at, updated_at) "
                "VALUES ('tsk_orph', ?, 'standard', 2, 0, 'O', 'I', ?, 'queued', ?, ?)",
                (aid, base, now, now),
            )
            conn_row = tx.fetchone("SELECT connector_id FROM connectors WHERE slug = 'paper'")
            assert conn_row is not None
            tx.execute(
                "INSERT INTO external_actions (external_action_id, task_id, session_id, agent_id, "
                "connector_id, idempotency_key, action_risk, amount_micros, budget_window_key, "
                "budget_reserved, method, path, request_sha256, request_json, status, "
                "response_summary_json, created_at, updated_at) VALUES ('ext_orph', 'tsk_orph', "
                "?, ?, ?, 'k_orph', 'financial', 1000, '2026-07', 1, 'POST', '/v1/orders', "
                "'a', '{}', 'executing', '{}', ?, ?)",
                (s3, aid, str(conn_row["connector_id"]), now, now),
            )
        assert props.reconcile_executing_actions_on_startup() == 1
        assert props.reconcile_executing_actions_on_startup() == 0
        with db.read_tx() as tx:
            t_orph = tx.fetchone("SELECT status FROM tasks WHERE task_id = 'tsk_orph'")
            e_orph = tx.fetchone(
                "SELECT status FROM external_actions WHERE external_action_id = 'ext_orph'"
            )
        assert t_orph is not None
        assert t_orph["status"] == "blocked_proposal"
        assert e_orph is not None
        assert e_orph["status"] == "unknown"
        orph_prop = next(
            p for p in _pending_proposals(props) if p["external_action_id"] == "ext_orph"
        )
        await props.resolve_proposal(
            proposal_id=str(orph_prop["proposal_id"]),
            action="reconcile",
            expected_payload_sha256=str(orph_prop["payload_sha256"]),
            reconcile_outcome="succeeded",
            resolution_note="Booked at venue",
        )
        with db.read_tx() as tx:
            e_done = tx.fetchone(
                "SELECT status, budget_reserved FROM external_actions "
                "WHERE external_action_id = 'ext_orph'"
            )
        assert e_done is not None
        assert e_done["status"] == "reconciled"
        assert e_done["budget_reserved"] == 1
    finally:
        await gw.aclose()
        db.close()


async def test_proposals_cross_task_unknown_financial_guard_and_pagination(
    tmp_path: pathlib.Path,
    paper_venue: tuple[str, list[dict[str, object]]],
) -> None:
    venue_url, _ = paper_venue
    clock = FixedClock(datetime(2026, 7, 1, 9, 0, 0, tzinfo=UTC))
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
        outbound = OutboundExecutor(company=svc, egress=gw)
        props = ProposalService(company=svc, merge_gate=gate, outbound=outbound)
        await svc.init_company(
            name="Guard Co",
            charter_md="# Guard Co\n",
            policy={
                "financial_auto_approve_micros": 100_000_000,
                "financial_monthly_limit_micros": 500_000_000,
            },
        )
        trader = svc.create_agent(slug="trader", name="Trader", harness="scripted", model="m")
        aid = str(trader["agent_id"])
        sec = ConnectorRegistry(company=svc).set_secret(
            slug="k", scope="connector", plaintext="k-secret-val-123456"
        )
        ConnectorRegistry(company=svc).create_connector(
            slug="paper",
            kind="http",
            base_url=venue_url,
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
            secret_id=str(sec["secret_id"]),
            auth_injection={"kind": "bearer"},
        )
        base = ws.main_sha()
        # Task A holds an over-threshold financial order; Task B hits 503 unknown on same connector.
        t_a, s_a = _seed_task(svc, agent_id=aid, mode="standard", base_sha=base)
        held = await outbound.execute_outbound_action(
            session_id=s_a,
            task_id=t_a,
            agent_id=aid,
            connector_slug="paper",
            client_call_id="held-a",
            method="POST",
            path="/v1/orders",
            body={"amt": 150_000_000},
        )
        assert held["status"] == "held_for_approval"
        held_prop_id = str(held["proposal_id"])

        clock.advance(timedelta(seconds=5))
        t_b, s_b = _seed_task(svc, agent_id=aid, mode="standard", base_sha=base)
        unk = await outbound.execute_outbound_action(
            session_id=s_b,
            task_id=t_b,
            agent_id=aid,
            connector_slug="paper",
            client_call_id="unk-b",
            method="POST",
            path="/v1/flaky-order",
            body={"amt": 10_000_000},
        )
        assert unk["status"] == "unknown"

        # Pagination exposes truncated metadata and walks all proposals & external actions cleanly.
        p1 = props.list_proposals(status="pending", limit=1, offset=0)
        assert p1["truncated"] is True
        assert p1["limit"] == 1
        assert p1["offset"] == 0
        rows1 = p1["proposals"]
        assert isinstance(rows1, list)
        assert len(rows1) == 1
        p2 = props.list_proposals(status="pending", limit=1, offset=1)
        assert p2["truncated"] is False
        rows2 = p2["proposals"]
        assert isinstance(rows2, list)
        assert len(rows2) == 1
        assert rows1[0]["proposal_id"] != rows2[0]["proposal_id"]

        e1 = props.list_external_actions(limit=1, offset=0)
        assert e1["truncated"] is True
        e2 = props.list_external_actions(limit=1, offset=1)
        assert e2["truncated"] is False
        with pytest.raises(ValidationError):
            props.list_proposals(limit=0)
        with pytest.raises(ValidationError):
            props.list_proposals(limit=True)
        with pytest.raises(ValidationError):
            props.list_external_actions(offset=-1)

        all_pending = _pending_proposals(props)
        held_row = next(p for p in all_pending if p["proposal_id"] == held_prop_id)
        unk_row = next(p for p in all_pending if p["proposal_id"] != held_prop_id)

        # Approving Task A's held financial order MUST fail closed while Task B's unknown persists!
        with pytest.raises(ConflictError) as exc_info:
            await props.resolve_proposal(
                proposal_id=held_prop_id,
                action="approve",
                expected_payload_sha256=str(held_row["payload_sha256"]),
            )
        assert exc_info.value.code == "unknown_action_pending"

        # Reconciling Task B's unknown unblocks approving Task A's held financial order.
        await props.resolve_proposal(
            proposal_id=str(unk_row["proposal_id"]),
            action="reconcile",
            expected_payload_sha256=str(unk_row["payload_sha256"]),
            reconcile_outcome="failed",
        )
        ok = await props.resolve_proposal(
            proposal_id=held_prop_id,
            action="approve",
            expected_payload_sha256=str(held_row["payload_sha256"]),
        )
        assert ok["status"] == "approved"
        assert ok["fulfillment_status"] == "completed"
    finally:
        await gw.aclose()
        db.close()


async def test_reject_proposal_guards_executing_actions_and_supersedes_siblings(
    tmp_path: pathlib.Path,
) -> None:
    clock = FixedClock(datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC))
    db = CompanyDatabase(tmp_path)
    gw = OutboundGateway(scrubber=SecretScrubber(), is_production=False, allow_dev_loopback=True)
    try:
        svc = CompanyService(
            db=db,
            git_ws=GitWorkspace(tmp_path),
            secret_store=LocalAesGcmSecretStore(tmp_path),
            scrubber=SecretScrubber(),
            clock=clock,
            ids=Uuid7IdGenerator(clock),
        )
        await svc.init_company(name="RejectGuardCo", charter_md="# Charter\n")
        ag = svc.create_agent(slug="lead", name="Lead", harness="scripted", model="m1")
        aid = str(ag["agent_id"])
        con = ConnectorRegistry(company=svc).create_connector(
            slug="broker",
            kind="http",
            base_url="http://127.0.0.1:9999",
            allowed_hosts=("127.0.0.1",),
            allowed_methods=("POST",),
            allowed_paths=("/orders",),
        )
        cid = str(con["connector_id"])
        now = now_utc_str(clock)
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, "
                "instructions, status, created_at, updated_at) "
                "VALUES ('tsk_r', ?, 'standard', 2, 0, 'T', 'I', 'blocked_proposal', ?, ?)",
                (aid, now, now),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                "status, started_at, cost_basis, log_path) "
                "VALUES ('ses_r', 'tsk_r', ?, 'scripted', 'm1', 'standard', 'completed', ?, "
                "'unknown_killed', 'logs/ses_r.jsonl')",
                (aid, now),
            )
            tx.execute(
                "INSERT INTO external_actions (external_action_id, idempotency_key, task_id, "
                "session_id, agent_id, connector_id, action_risk, method, path, request_sha256, "
                "request_json, status, created_at, updated_at) "
                "VALUES ('act_exec', 'k_exec', 'tsk_r', 'ses_r', ?, ?, 'external_write', 'POST', "
                "'/orders', ?, '{}', 'executing', ?, ?)",
                (aid, cid, "a" * 64, now, now),
            )
            tx.execute(
                "INSERT INTO external_actions (external_action_id, idempotency_key, task_id, "
                "session_id, agent_id, connector_id, action_risk, method, path, request_sha256, "
                "request_json, status, created_at, updated_at) "
                "VALUES ('act_held', 'k_held', 'tsk_r', 'ses_r', ?, ?, 'external_write', 'POST', "
                "'/orders', ?, '{}', 'held', ?, ?)",
                (aid, cid, "b" * 64, now, now),
            )
            tx.execute(
                "INSERT INTO proposals (proposal_id, task_id, agent_id, stop_kind, action_kind, "
                "title, summary, payload_sha256, payload_json, status, created_at) "
                "VALUES ('prp_main', 'tsk_r', ?, 'unresolvable_deadlock', 'decision', 'Main', "
                "'S', ?, '{}', 'pending', ?)",
                (aid, "c" * 64, now),
            )
            tx.execute(
                "INSERT INTO proposals (proposal_id, task_id, agent_id, external_action_id, "
                "stop_kind, action_kind, title, summary, payload_sha256, payload_json, status, "
                "created_at) VALUES ('prp_sib', 'tsk_r', ?, 'act_held', 'irreversible_external', "
                "'external_action', 'Sib', 'S', ?, '{}', 'pending', ?)",
                (aid, "d" * 64, now),
            )
        gate = MergeGate(company=svc, sandbox=LocalSubprocessSandbox())
        outbound = OutboundExecutor(company=svc, egress=gw)
        props = ProposalService(company=svc, merge_gate=gate, outbound=outbound)
        with pytest.raises(ConflictError) as exec_err:
            await props.resolve_proposal(
                proposal_id="prp_main", action="reject", expected_payload_sha256="c" * 64
            )
        assert exec_err.value.code == "external_action_executing"
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE external_actions SET status = 'succeeded' WHERE external_action_id = ?",
                ("act_exec",),
            )
            tx.execute(
                "INSERT INTO proposals (proposal_id, task_id, agent_id, stop_kind, action_kind, "
                "title, summary, payload_sha256, payload_json, status, fulfillment_status, "
                "created_at, resolved_at) VALUES ('prp_fulf', 'tsk_r', ?, 'authority_expansion', "
                "'gated_merge', 'Merge', 'S', ?, '{}', 'approved', 'pending', ?, ?)",
                (aid, "e" * 64, now, now),
            )
        with pytest.raises(ConflictError) as fulf_err:
            await props.resolve_proposal(
                proposal_id="prp_main", action="reject", expected_payload_sha256="c" * 64
            )
        assert fulf_err.value.code == "proposal_fulfillment_in_flight"
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE proposals SET fulfillment_status = 'completed' "
                "WHERE proposal_id = 'prp_fulf'"
            )
        rej = await props.resolve_proposal(
            proposal_id="prp_main", action="reject", expected_payload_sha256="c" * 64
        )
        assert rej["status"] == "rejected"
        with db.read_tx() as tx:
            sib = tx.fetchone("SELECT status FROM proposals WHERE proposal_id = 'prp_sib'")
            held = tx.fetchone(
                "SELECT status FROM external_actions WHERE external_action_id = 'act_held'"
            )
        assert sib is not None
        assert sib["status"] == "superseded"
        assert held is not None
        assert held["status"] == "cancelled"
    finally:
        await gw.aclose()
        db.close()
