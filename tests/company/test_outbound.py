"""Real-substrate contract tests for L2 `company/outbound.py` OutboundExecutor."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import TYPE_CHECKING

import pytest

from sourdough.company.briefing import build_briefing
from sourdough.company.company import CompanyService
from sourdough.company.connectors import ConnectorRegistry
from sourdough.company.merge_gate import MergeGate
from sourdough.company.outbound import OutboundExecutor
from sourdough.company.proposals import ProposalService
from sourdough.domain.clock import FixedClock, now_utc_str
from sourdough.domain.errors import PolicyDeniedError, ValidationError
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.egress import OutboundGateway
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber
from tests.sandbox_helpers import LocalSubprocessSandbox as _LocalSubprocessSandbox

if TYPE_CHECKING:
    import pathlib


class _OrderServer:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.mode = "ok"
        parent = self

        def _handle_post(handler: BaseHTTPRequestHandler) -> None:
            length = int(handler.headers.get("Content-Length", "0"))
            raw = handler.rfile.read(length).decode("utf-8", errors="replace")
            parent.calls.append(
                {"path": handler.path, "auth": handler.headers.get("Authorization"), "body": raw}
            )
            if parent.mode == "drop":
                handler.connection.close()
                return
            body = json.dumps({"ok": True, "order_id": f"ord_{len(parent.calls)}"}).encode()
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)

        def _log_message(handler: BaseHTTPRequestHandler, fmt: str, *args: object) -> None:
            _ = (handler, fmt, args)

        handler_cls = type(
            "_OrderHandler",
            (BaseHTTPRequestHandler,),
            {"do_POST": _handle_post, "log_message": _log_message},
        )
        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = self._srv.server_address[1]
        self._thread = Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


async def test_outbound_executor_idempotency_financial_stop_unknown_and_pause(
    tmp_path: pathlib.Path,
) -> None:
    srv = _OrderServer()
    clock = FixedClock(datetime(2026, 6, 3, 12, 0, 0, tzinfo=UTC))
    ids = Uuid7IdGenerator()
    db = CompanyDatabase(tmp_path)
    secret_tok = "broker-live-" + "token-77665544"
    scrubber = SecretScrubber((secret_tok,))
    gw = OutboundGateway(scrubber=scrubber, is_production=False, allow_dev_loopback=True)
    try:
        ws = GitWorkspace(tmp_path)
        vault = LocalAesGcmSecretStore(tmp_path)
        svc = CompanyService(
            db=db, git_ws=ws, secret_store=vault, scrubber=scrubber, clock=clock, ids=ids
        )
        ex = OutboundExecutor(company=svc, egress=gw)
        await svc.init_company(
            name="Trade Co",
            charter_md="# Trade Co\n",
            policy={
                "financial_auto_approve_micros": 1_000_000,
                "financial_monthly_limit_micros": 20_000_000,
            },
        )
        ag = svc.create_agent(slug="trader", name="Trader", harness="scripted", model="test-model")
        aid = str(ag["agent_id"])
        connectors = ConnectorRegistry(company=svc)
        sec = connectors.set_secret(slug="broker-key", scope="connector", plaintext=secret_tok)
        connectors.create_connector(
            slug="broker",
            kind="http",
            base_url=f"http://127.0.0.1:{srv.port}",
            allowed_hosts=("127.0.0.1",),
            allowed_methods=("POST",),
            allowed_paths=("/orders/*",),
            operation_rules=(
                {
                    "methods": ["POST"],
                    "path_globs": ["/orders/*"],
                    "action_risk": "financial",
                    "amount_field": "amount_micros",
                },
            ),
            secret_id=str(sec["secret_id"]),
            auth_injection={"kind": "bearer"},
        )
        now = now_utc_str(clock)
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "base_sha, status, created_at, updated_at) "
                "VALUES ('tsk_1', ?, 'standard', 1, 0, 'Trade', 'Buy', ?, 'running', ?, ?)",
                (aid, ws.main_sha(), now, now),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                "status, started_at, cost_basis, log_path) "
                "VALUES ('ses_1', 'tsk_1', ?, 'scripted', 'test-model', 'standard', 'running', "
                "?, 'unknown_killed', '/tmp/o.jsonl')",
                (aid, now),
            )

        # 1. Under threshold ($0.50 <= $1.00): executes once with injected secret, idempotent!
        r1 = await ex.execute_outbound_action(
            session_id="ses_1",
            task_id="tsk_1",
            agent_id=aid,
            connector_slug="broker",
            client_call_id="call-small-1",
            method="POST",
            path="/orders/create",
            body={"amount_micros": 500_000},
        )
        assert r1["status"] == "succeeded"
        assert len(srv.calls) == 1
        assert srv.calls[0]["auth"] == f"Bearer {secret_tok}"
        r1_dup = await ex.execute_outbound_action(
            session_id="ses_1",
            task_id="tsk_1",
            agent_id=aid,
            connector_slug="broker",
            client_call_id="call-small-1",
            method="POST",
            path="/orders/create",
            body={"amount_micros": 500_000},
        )
        assert r1_dup["status"] == "succeeded"
        assert len(srv.calls) == 1  # No duplicate dispatch!

        # 2. Disallowed path fails closed BEFORE creating held proposal!
        with pytest.raises(PolicyDeniedError):
            await ex.execute_outbound_action(
                session_id="ses_1",
                task_id="tsk_1",
                agent_id=aid,
                connector_slug="broker",
                client_call_id="call-bad-path",
                method="POST",
                path="/admin/wipe",
                body={"amount_micros": 50_000_000},
            )

        # 3. Non-finite float rejected 422!
        with pytest.raises(ValidationError):
            await ex.execute_outbound_action(
                session_id="ses_1",
                task_id="tsk_1",
                agent_id=aid,
                connector_slug="broker",
                client_call_id="call-nan",
                method="POST",
                path="/orders/create",
                body={"amount_micros": float("nan")},
            )

        # 4. Over threshold ($2.00 > $1.00): held for founder Financial Stop!
        held = await ex.execute_outbound_action(
            session_id="ses_1",
            task_id="tsk_1",
            agent_id=aid,
            connector_slug="broker",
            client_call_id="call-big-1",
            method="POST",
            path="/orders/create",
            body={"amount_micros": 2_000_000},
        )
        assert held["status"] == "held_for_approval"
        assert len(srv.calls) == 1

        # 5. Dropped upstream connection settles fail-closed as 'unknown' and blocks task!
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = 'tsk_1'")
        srv.mode = "drop"
        unk = await ex.execute_outbound_action(
            session_id="ses_1",
            task_id="tsk_1",
            agent_id=aid,
            connector_slug="broker",
            client_call_id="call-drop-1",
            method="POST",
            path="/orders/create",
            body={"amount_micros": 250_000},
        )
        assert unk["status"] == "unknown"
        assert build_briefing(db, clock)["presence"] == "waiting_on_you"

        # 6. Verify unknown action opened reconcile_unknown_action proposal & pause hook drains.
        with db.read_tx() as rtx:
            unk_prop = rtx.fetchone(
                "SELECT action_kind, stop_kind, status FROM proposals "
                "WHERE action_kind = 'external_action' AND stop_kind = 'unresolvable_deadlock'"
            )
        assert unk_prop is not None
        assert unk_prop["status"] == "pending"
        await ex.cancel_and_drain_inflight_egress()
        await asyncio.sleep(0)
    finally:
        srv.close()
        await gw.aclose()
        db.close()


async def test_connector_rate_limit_policy_patch_and_commons_enforcement(
    tmp_path: pathlib.Path,
) -> None:
    srv = _OrderServer()
    clock = FixedClock(datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC))
    ids = Uuid7IdGenerator()
    db = CompanyDatabase(tmp_path)
    scrubber = SecretScrubber()
    gw = OutboundGateway(scrubber=scrubber, is_production=False, allow_dev_loopback=True)
    try:
        svc = CompanyService(
            db=db,
            git_ws=GitWorkspace(tmp_path),
            secret_store=LocalAesGcmSecretStore(tmp_path),
            scrubber=scrubber,
            clock=clock,
            ids=ids,
        )
        await svc.init_company(name="Quota Co", charter_md="# Quota Co\n")
        a1 = str(svc.create_agent(slug="a1", name="A1", harness="scripted", model="m")["agent_id"])
        a2 = str(svc.create_agent(slug="a2", name="A2", harness="scripted", model="m")["agent_id"])
        connectors = ConnectorRegistry(company=svc)
        con = connectors.create_connector(
            slug="api",
            kind="http",
            base_url=f"http://127.0.0.1:{srv.port}",
            allowed_hosts=("127.0.0.1",),
            allowed_methods=("POST",),
            allowed_paths=("/items",),
            operation_rules=(
                {
                    "methods": ["POST"],
                    "path_globs": ["/items"],
                    "action_risk": "external_write",
                    "requires_approval": False,
                },
            ),
            rate_limit_policy={
                "window_seconds": 60,
                "max_calls_total": 3,
                "per_agent_max_calls": 2,
                "p1_reserved_calls": 1,
            },
        )
        cid = str(con["connector_id"])
        with pytest.raises(ValidationError):
            connectors.patch_connector(cid)

        now = now_utc_str(clock)
        with db.write_tx() as tx:
            for tid, sid, aid, prio in (
                ("tsk_a1_p2", "ses_a1_p2", a1, 2),
                ("tsk_a2_p2", "ses_a2_p2", a2, 2),
                ("tsk_a2_p1", "ses_a2_p1", a2, 1),
            ):
                tx.execute(
                    "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, "
                    "instructions, status, created_at, updated_at) "
                    "VALUES (?, ?, 'standard', ?, 0, 'T', 'I', 'running', ?, ?)",
                    (tid, aid, prio, now, now),
                )
                tx.execute(
                    "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                    "status, started_at, cost_basis, log_path) VALUES (?, ?, ?, 'scripted', 'm', "
                    "'standard', 'running', ?, 'unknown_killed', 'l.jsonl')",
                    (sid, tid, aid, now),
                )
        ex = OutboundExecutor(company=svc, egress=gw)
        # Agent a1 consumes 2 routine calls (reaches non-P1 cap = 2 and per-agent cap = 2).
        for call_id in ("c1", "c2"):
            r = await ex.execute_outbound_action(
                session_id="ses_a1_p2",
                task_id="tsk_a1_p2",
                agent_id=a1,
                connector_slug="api",
                client_call_id=call_id,
                method="POST",
                path="/items",
                body={"k": call_id},
            )
            assert r["status"] == "succeeded"
        # Agent a2 P2 call is denied because final slot is reserved for P1!
        with pytest.raises(PolicyDeniedError) as exc_res:
            await ex.execute_outbound_action(
                session_id="ses_a2_p2",
                task_id="tsk_a2_p2",
                agent_id=a2,
                connector_slug="api",
                client_call_id="c3-p2",
                method="POST",
                path="/items",
                body={"k": "c3"},
            )
        assert exc_res.value.code == "commons_reserved_for_p1"
        # Agent a2 P1 emergency call succeeds into the reserved slot!
        r_p1 = await ex.execute_outbound_action(
            session_id="ses_a2_p1",
            task_id="tsk_a2_p1",
            agent_id=a2,
            connector_slug="api",
            client_call_id="c3-p1",
            method="POST",
            path="/items",
            body={"k": "p1"},
        )
        assert r_p1["status"] == "succeeded"
        # Clearing rate_limit_policy via patch_connector({}) lifts the limit cleanly.
        patched = connectors.patch_connector(cid, rate_limit_policy={})
        assert patched["rate_limit_policy_json"] == "{}"
        r_unlim = await ex.execute_outbound_action(
            session_id="ses_a2_p2",
            task_id="tsk_a2_p2",
            agent_id=a2,
            connector_slug="api",
            client_call_id="c4-unlim",
            method="POST",
            path="/items",
            body={"k": "c4"},
        )
        assert r_unlim["status"] == "succeeded"
    finally:
        srv.close()
        await gw.aclose()
        db.close()


async def test_agent_allowed_connectors_enforced_on_dispatch_and_proposal_approval(
    tmp_path: pathlib.Path,
) -> None:
    clock = FixedClock(datetime(2026, 6, 15, 13, 0, 0, tzinfo=UTC))
    db = CompanyDatabase(tmp_path)
    scrubber = SecretScrubber()
    gw = OutboundGateway(scrubber=scrubber, is_production=False, allow_dev_loopback=True)
    srv = _OrderServer()
    try:
        svc = CompanyService(
            db=db,
            git_ws=GitWorkspace(tmp_path),
            secret_store=LocalAesGcmSecretStore(tmp_path),
            scrubber=scrubber,
            clock=clock,
            ids=Uuid7IdGenerator(),
        )
        await svc.init_company(name="Scope Co", charter_md="# Scope Co\n")
        researcher = str(
            svc.create_agent(
                slug="researcher",
                name="Researcher",
                harness="scripted",
                model="m",
                allowed_connectors=("data", "data"),
            )["agent_id"]
        )
        hermit = str(
            svc.create_agent(
                slug="hermit",
                name="Hermit",
                harness="scripted",
                model="m",
                allowed_connectors=(),
            )["agent_id"]
        )
        connectors = ConnectorRegistry(company=svc)
        for slug, req_app in (("data", False), ("broker", True)):
            connectors.create_connector(
                slug=slug,
                kind="http",
                base_url=f"http://127.0.0.1:{srv.port}",
                allowed_hosts=("127.0.0.1",),
                allowed_methods=("POST",),
                allowed_paths=("/call",),
                operation_rules=(
                    {
                        "methods": ["POST"],
                        "path_globs": ["/call"],
                        "action_risk": "external_write",
                        "requires_approval": req_app,
                    },
                ),
            )
        now = now_utc_str(clock)
        with db.write_tx() as tx:
            for tid, sid, aid in (
                ("tsk_res", "ses_res", researcher),
                ("tsk_her", "ses_her", hermit),
            ):
                tx.execute(
                    "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, "
                    "instructions, status, created_at, updated_at) "
                    "VALUES (?, ?, 'standard', 2, 0, 'T', 'I', 'running', ?, ?)",
                    (tid, aid, now, now),
                )
                tx.execute(
                    "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                    "status, started_at, cost_basis, log_path) VALUES (?, ?, ?, 'scripted', 'm', "
                    "'standard', 'running', ?, 'unknown_killed', 'l.jsonl')",
                    (sid, tid, aid, now),
                )
        ex = OutboundExecutor(company=svc, egress=gw)
        props = ProposalService(
            company=svc,
            merge_gate=MergeGate(company=svc, sandbox=_LocalSubprocessSandbox()),
            outbound=ex,
        )
        # Researcher can call allowed connector `data`.
        ok = await ex.execute_outbound_action(
            session_id="ses_res",
            task_id="tsk_res",
            agent_id=researcher,
            connector_slug="data",
            client_call_id="c1",
            method="POST",
            path="/call",
            body={"q": 1},
        )
        assert ok["status"] == "succeeded"
        # Researcher denied both enabled `broker` and nonexistent `unknown-con` (no side channel).
        for denied_slug in ("broker", "unknown-con"):
            with pytest.raises(PolicyDeniedError) as exc_d:
                await ex.execute_outbound_action(
                    session_id="ses_res",
                    task_id="tsk_res",
                    agent_id=researcher,
                    connector_slug=denied_slug,
                    client_call_id=f"deny-{denied_slug}",
                    method="POST",
                    path="/call",
                    body={},
                )
            assert exc_d.value.code == "connector_not_permitted_for_agent"
        # Hermit (`[]`) cannot call even `data`.
        with pytest.raises(PolicyDeniedError) as exc_h:
            await ex.execute_outbound_action(
                session_id="ses_her",
                task_id="tsk_her",
                agent_id=hermit,
                connector_slug="data",
                client_call_id="h1",
                method="POST",
                path="/call",
                body={},
            )
        assert exc_h.value.code == "connector_not_permitted_for_agent"
        # Grant `broker`, open a held proposal, then revoke `broker` -> approval MUST fail closed.
        svc.update_agent(researcher, allowed_connectors=("data", "broker"))
        held = await ex.execute_outbound_action(
            session_id="ses_res",
            task_id="tsk_res",
            agent_id=researcher,
            connector_slug="broker",
            client_call_id="b1",
            method="POST",
            path="/call",
            body={"order": 1},
        )
        assert held["status"] == "held_for_approval"
        prop_id = str(held["proposal_id"])
        with db.read_tx() as rtx:
            prow = rtx.fetchone(
                "SELECT payload_sha256 FROM proposals WHERE proposal_id = ?", (prop_id,)
            )
        assert prow is not None
        svc.update_agent(researcher, allowed_connectors=("data",))
        with pytest.raises(PolicyDeniedError) as exc_revoked:
            await props.resolve_proposal(
                proposal_id=prop_id,
                action="approve",
                expected_payload_sha256=str(prow["payload_sha256"]),
                resolution_note="stale approval",
            )
        assert exc_revoked.value.code == "connector_not_permitted_for_agent"
    finally:
        srv.close()
        await gw.aclose()
        db.close()
