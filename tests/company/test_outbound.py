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
from sourdough.company.outbound import OutboundExecutor
from sourdough.domain.clock import FixedClock, now_utc_str
from sourdough.domain.errors import PolicyDeniedError, ValidationError
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.egress import OutboundGateway
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber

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
    ids = Uuid7IdGenerator(clock)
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
