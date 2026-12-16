"""Real-ASGI contract tests for L3 Control Plane and Worker Plane HTTP interfaces."""

from __future__ import annotations

import asyncio
import contextlib
import json
import stat
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import httpx
import pytest

from sourdough.api.common import (
    EventHub,
    ensure_host_token,
    is_loopback_host,
    is_loopback_origin,
    read_host_token,
)
from sourdough.api.control import build_control_plane_app
from sourdough.api.worker import build_worker_plane_app
from sourdough.company.company import CompanyService
from sourdough.company.connectors import ConnectorRegistry
from sourdough.company.mcp_tools import McpToolServer
from sourdough.company.merge_gate import MergeGate
from sourdough.company.outbound import OutboundExecutor
from sourdough.company.proposals import ProposalService
from sourdough.company.scheduler import Scheduler
from sourdough.domain.clock import FixedClock, now_utc_str
from sourdough.domain.errors import ForbiddenError, NotFoundError, SourdoughError
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.domain.types import WorkerSessionRequest, WorkerSessionResult
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.egress import OutboundGateway
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.llm_proxy import LlmBudgetProxy
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber
from sourdough.platform.workers import ScriptedWorker

if TYPE_CHECKING:
    import pathlib
    from collections.abc import AsyncIterator

    from fastapi import FastAPI
    from starlette.types import Message, Scope


from tests.sandbox_helpers import LocalSubprocessSandbox as _LocalSubprocessSandbox


async def _assert_sse_scrubbed_and_unsubscribes(
    ctrl_app: FastAPI, hub: EventHub, *, host_token: str, secret_val: str
) -> None:
    chunks_raw: list[bytes] = []
    got_second = asyncio.Event()
    disconnect = asyncio.Event()

    async def _recv() -> Message:
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def _send(msg: Message) -> None:
        body = msg.get("body", b"")
        if isinstance(body, bytes):
            chunks_raw.append(body)
            if b"event: connected" in body:
                hub.publish(f"note.{secret_val}", {"secret": secret_val, "ok": True})
            elif b"data: " in body and b"note." in body:
                got_second.set()
                disconnect.set()

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/v1/events",
        "raw_path": b"/api/v1/events",
        "query_string": b"",
        "headers": [
            (b"host", b"127.0.0.1:8787"),
            (b"authorization", f"Bearer {host_token}".encode("ascii")),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8787),
    }
    sse_task = asyncio.create_task(ctrl_app(scope, _recv, _send))
    await asyncio.wait_for(got_second.wait(), timeout=3.0)
    sse_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await sse_task
    chunks = b"".join(chunks_raw).decode("utf-8")
    assert "event: connected" in chunks
    assert secret_val not in chunks
    s1, s2 = hub.subscribe(), hub.subscribe()
    hub.unsubscribe(s1)
    hub.unsubscribe(s2)


def test_ensure_host_token_permissions_reload_and_symlink_refusal(tmp_path: pathlib.Path) -> None:
    tok1 = ensure_host_token(tmp_path)
    assert len(tok1) == 64
    mode = stat.S_IMODE((tmp_path / "host.token").stat().st_mode)
    assert mode == 0o600
    assert ensure_host_token(tmp_path) == tok1

    sym_dir = tmp_path / "sym_co"
    sym_dir.mkdir()
    real_target = tmp_path / "other.txt"
    real_target.write_text("secret\n", encoding="utf-8")
    (sym_dir / "host.token").symlink_to(real_target)
    with pytest.raises(ForbiddenError):
        ensure_host_token(sym_dir)

    perm_dir = tmp_path / "perm_co"
    perm_dir.mkdir()
    (perm_dir / "host.token").write_text("a" * 64 + "\n", encoding="utf-8")
    (perm_dir / "host.token").chmod(0o644)
    with pytest.raises(ForbiddenError):
        ensure_host_token(perm_dir)


async def test_control_and_worker_plane_security_crud_mcp_undo_and_sse(
    tmp_path: pathlib.Path,
) -> None:
    clock = FixedClock(datetime(2026, 6, 2, 10, 0, 0, tzinfo=UTC))
    ids = Uuid7IdGenerator()
    db = CompanyDatabase(tmp_path)
    secret_val = "sk-" + "http-secret-value-7777777777"
    scrubber = SecretScrubber((secret_val,))
    gw = OutboundGateway(scrubber=scrubber, is_production=False, allow_dev_loopback=True)
    hub = EventHub(max_subscribers=2)
    try:
        ws = GitWorkspace(tmp_path)
        vault = LocalAesGcmSecretStore(tmp_path)
        svc = CompanyService(
            db=db,
            git_ws=ws,
            secret_store=vault,
            scrubber=scrubber,
            clock=clock,
            ids=ids,
            on_event=hub.publish,
        )
        sandbox = _LocalSubprocessSandbox()
        connectors = ConnectorRegistry(company=svc)
        gate = MergeGate(company=svc, sandbox=sandbox)
        outbound = OutboundExecutor(company=svc, egress=gw)
        props = ProposalService(company=svc, merge_gate=gate, outbound=outbound)
        mcp = McpToolServer(company=svc, merge_gate=gate, proposals=props, outbound=outbound)
        proxy = LlmBudgetProxy(
            secret_store=vault, scrubber=scrubber, rate_cards=None, on_usage=lambda *_: None
        )

        async def _noop_worker(_req: WorkerSessionRequest) -> WorkerSessionResult:
            return WorkerSessionResult(
                exit_code=0, summary="ok", cost_micros=0, cost_basis="harness_reported"
            )

        worker = ScriptedWorker(_noop_worker, scrubber=scrubber)
        sched = Scheduler(
            company=svc,
            merge_gate=gate,
            proposals=props,
            sandbox=sandbox,
            worker_factory=lambda _h: worker,
            mcp_registry=mcp,
            mcp_url="http://127.0.0.1:8788/mcp",
            llm_proxy=proxy,
            llm_proxy_base_url="http://127.0.0.1:8788",
        )
        host_token = ensure_host_token(tmp_path)
        ctrl_app = build_control_plane_app(
            company=svc,
            connectors=connectors,
            merge_gate=gate,
            proposals=props,
            scheduler=sched,
            host_token=host_token,
            event_hub=hub,
        )
        work_app = build_worker_plane_app(mcp_server=mcp, llm_proxy=proxy, scrubber=scrubber)
        auth = {"Authorization": f"Bearer {host_token}"}

        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=ctrl_app), base_url="http://127.0.0.1:8787"
            ) as ctrl,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=work_app), base_url="http://127.0.0.1:8788"
            ) as work,
        ):
            # 1. Control Plane security gate: /healthz, Host, Origin, Bearer auth, finite JSON.
            r_hz = await ctrl.get("/healthz")
            assert r_hz.status_code == 200
            assert r_hz.json() == {"status": "ok"}
            assert r_hz.headers["cache-control"] == "no-store"
            assert r_hz.headers["x-content-type-options"] == "nosniff"

            assert (await ctrl.get("/healthz", headers={"Host": "evil.example"})).status_code == 403
            r_org = await ctrl.get("/healthz", headers={"Origin": "https://evil.example"})
            assert r_org.status_code == 403
            assert (await ctrl.get("/api/v1/briefing")).status_code == 401
            assert (await ctrl.get("/nonexistent-path")).status_code == 401
            assert (
                await ctrl.get("/api/v1/briefing", headers={"Authorization": "Bearer wrong"})
            ).status_code == 401

            # Finite JSON & depth & payload cap enforcement.
            assert (
                await ctrl.post(
                    "/api/v1/company/init",
                    headers={**auth, "Content-Type": "application/json"},
                    content=b'{"name":"X","charter_md":"Y","x":1e400}',
                )
            ).status_code == 400
            deep = b"[" * 66 + b"]" * 66
            assert (
                await ctrl.post(
                    "/api/v1/company/init",
                    headers={**auth, "Content-Type": "application/json"},
                    content=b'{"name":"X","charter_md":"Y","x":' + deep + b"}",
                )
            ).status_code == 400
            assert (
                await ctrl.post(
                    "/api/v1/company/init",
                    headers={**auth, "Content-Length": str(5 * 1024 * 1024)},
                    content=b"{}",
                )
            ).status_code == 413

            # 2. Company init, briefing, policy, protected workspace edit/read.
            r_init = await ctrl.post(
                "/api/v1/company/init",
                headers=auth,
                json={"name": "HTTP Co", "charter_md": "# HTTP Co\n"},
            )
            assert r_init.status_code == 201
            assert (await ctrl.get("/api/v1/company", headers=auth)).status_code == 200
            r_br = await ctrl.get("/api/v1/briefing", headers=auth)
            assert r_br.status_code == 200
            assert r_br.json()["presence"] == "quiet"

            r_pol = await ctrl.put(
                "/api/v1/company/policy",
                headers=auth,
                json={"max_children_per_task": 4},
            )
            assert r_pol.status_code == 200
            r_edit = await ctrl.put(
                "/api/v1/workspace/protected-file",
                headers=auth,
                json={"path": "COMPANY.md", "content": "# HTTP Co v2\n", "message": "v2"},
            )
            assert r_edit.status_code == 200
            r_file = await ctrl.get(
                "/api/v1/workspace/file", headers=auth, params={"path": "COMPANY.md"}
            )
            assert r_file.status_code == 200
            assert r_file.json()["content"] == "# HTTP Co v2\n"

            # 3. Agents, secrets (no plaintext leaked!), connectors, triggers CRUD.
            r_ag = await ctrl.post(
                "/api/v1/agents",
                headers=auth,
                json={
                    "slug": "lead",
                    "name": "Lead",
                    "harness": "scripted",
                    "model": "test-model",
                    "writable_path_globs": ["src/**"],
                },
            )
            assert r_ag.status_code == 201
            lead_id = str(r_ag.json()["agent_id"])
            assert r_ag.json()["allowed_connectors_json"] is None
            assert len((await ctrl.get("/api/v1/agents", headers=auth)).json()["agents"]) == 1
            r_ag_patch = await ctrl.patch(
                f"/api/v1/agents/{lead_id}",
                headers=auth,
                json={"role_summary": "Builder", "allowed_connectors": ["broker", "data"]},
            )
            assert r_ag_patch.status_code == 200
            assert r_ag_patch.json()["allowed_connectors_json"] == '["broker", "data"]'
            # Omitting allowed_connectors preserves existing allowlist; explicit null resets.
            r_ag_keep = await ctrl.patch(
                f"/api/v1/agents/{lead_id}", headers=auth, json={"role_summary": "Lead Builder"}
            )
            assert r_ag_keep.status_code == 200
            assert r_ag_keep.json()["allowed_connectors_json"] == '["broker", "data"]'
            r_ag_reset = await ctrl.patch(
                f"/api/v1/agents/{lead_id}", headers=auth, json={"allowed_connectors": None}
            )
            assert r_ag_reset.status_code == 200
            assert r_ag_reset.json()["allowed_connectors_json"] is None

            r_sec = await ctrl.post(
                "/api/v1/secrets",
                headers=auth,
                json={"slug": "broker-key", "scope": "connector", "plaintext": secret_val},
            )
            assert r_sec.status_code == 201
            sec_id = str(r_sec.json()["secret_id"])
            r_sec_list = await ctrl.get("/api/v1/secrets", headers=auth)
            assert r_sec_list.status_code == 200
            assert secret_val not in r_sec_list.text
            assert "ciphertext" not in r_sec_list.text

            r_conn = await ctrl.post(
                "/api/v1/connectors",
                headers=auth,
                json={
                    "slug": "broker",
                    "kind": "http",
                    "base_url": "https://api.example.com",
                    "allowed_hosts": ["api.example.com"],
                    "allowed_methods": ["POST"],
                    "allowed_paths": ["/orders"],
                    "secret_id": sec_id,
                    "auth_injection": {"kind": "bearer"},
                },
            )
            assert r_conn.status_code == 201
            conn_id = str(r_conn.json()["connector_id"])
            assert (await ctrl.get("/api/v1/connectors", headers=auth)).status_code == 200
            r_rl_set = await ctrl.patch(
                f"/api/v1/connectors/{conn_id}",
                headers=auth,
                json={
                    "rate_limit_policy": {
                        "window_seconds": 60,
                        "max_calls_total": 5,
                        "per_agent_max_calls": 3,
                        "p1_reserved_calls": 1,
                    }
                },
            )
            assert r_rl_set.status_code == 200
            assert json.loads(str(r_rl_set.json()["rate_limit_policy_json"])) == {
                "max_calls_total": 5,
                "p1_reserved_calls": 1,
                "per_agent_max_calls": 3,
                "window_seconds": 60,
            }
            # Omitting rate_limit_policy preserves it; explicit null clears it to "{}".
            r_rl_keep = await ctrl.patch(
                f"/api/v1/connectors/{conn_id}", headers=auth, json={"enabled": False}
            )
            assert r_rl_keep.status_code == 200
            assert (
                json.loads(str(r_rl_keep.json()["rate_limit_policy_json"]))["window_seconds"] == 60
            )
            r_rl_clear = await ctrl.patch(
                f"/api/v1/connectors/{conn_id}", headers=auth, json={"rate_limit_policy": None}
            )
            assert r_rl_clear.status_code == 200
            assert r_rl_clear.json()["rate_limit_policy_json"] == "{}"
            assert (
                await ctrl.post(f"/api/v1/secrets/{sec_id}/revoke", headers=auth)
            ).status_code == 200

            r_trg = await ctrl.post(
                "/api/v1/triggers",
                headers=auth,
                json={
                    "agent_id": lead_id,
                    "kind": "cron",
                    "schedule_expr": "0 * * * *",
                    "next_fire_at": "2026-06-02T11:00:00.000000Z",
                    "task_template": {"title": "Hourly", "instructions": "Run"},
                },
            )
            assert r_trg.status_code == 201
            trg_id = str(r_trg.json()["trigger_id"])
            assert (await ctrl.get("/api/v1/triggers", headers=auth)).status_code == 200
            assert (
                await ctrl.patch(
                    f"/api/v1/triggers/{trg_id}",
                    headers=auth,
                    json={"enabled": False, "reset_failures": True},
                )
            ).status_code == 200

            # 4. Tasks CRUD, validation, steer, Worker Plane isolation + live /mcp submit + Undo!
            assert (
                await ctrl.post(
                    "/api/v1/tasks",
                    headers=auth,
                    json={
                        "agent_slug": "lead",
                        "title": "Bad rev",
                        "instructions": "I",
                        "mode": "review",
                        "target_sha": "0" * 40,
                    },
                )
            ).status_code == 404
            assert (
                await ctrl.post(
                    "/api/v1/tasks",
                    headers=auth,
                    json={
                        "agent_slug": "lead",
                        "title": "Extra sha",
                        "instructions": "I",
                        "target_sha": ws.main_sha(),
                    },
                )
            ).status_code == 422
            r_blind = await ctrl.post(
                "/api/v1/tasks",
                headers=auth,
                json={
                    "agent_slug": "lead",
                    "title": "Blind",
                    "instructions": "Research",
                    "mode": "blind_research",
                },
            )
            assert r_blind.status_code == 201
            assert r_blind.json()["base_sha"] is None

            r_t = await ctrl.post(
                "/api/v1/tasks",
                headers=auth,
                json={
                    "agent_slug": "lead",
                    "title": "Ship file",
                    "instructions": "Create src/x",
                    "claim_key": "ship/x",
                    "owned_paths": ["src/x.txt"],
                },
            )
            assert r_t.status_code == 201
            assert r_t.json()["claim_key"] == "ship/x"
            assert json.loads(str(r_t.json()["owned_paths_json"])) == ["src/x.txt"]
            # Duplicate active claim_key and overlapping owned_paths return 409.
            assert (
                await ctrl.post(
                    "/api/v1/tasks",
                    headers=auth,
                    json={
                        "agent_slug": "lead",
                        "title": "Dup claim",
                        "instructions": "No",
                        "claim_key": "SHIP/X",
                    },
                )
            ).status_code == 409
            assert (
                await ctrl.post(
                    "/api/v1/tasks",
                    headers=auth,
                    json={
                        "agent_slug": "lead",
                        "title": "Dup path",
                        "instructions": "No",
                        "owned_paths": ["src"],
                    },
                )
            ).status_code == 409
            tid = str(r_t.json()["task_id"])
            assert (await ctrl.get("/api/v1/tasks", headers=auth)).status_code == 200
            assert (await ctrl.get(f"/api/v1/tasks/{tid}", headers=auth)).status_code == 200
            r_st = await ctrl.post(
                f"/api/v1/tasks/{tid}/steer", headers=auth, json={"note": "Include header"}
            )
            assert r_st.status_code == 200
            assert r_st.json()["latest_update_seq"] == 1

            # Worker Plane strictly rejects Control Plane routes & OpenAPI docs with 404!
            assert (await work.get("/api/v1/briefing", headers=auth)).status_code == 404
            assert (await work.get("/api/v1/secrets", headers=auth)).status_code == 404
            assert (await work.get("/openapi.json")).status_code == 404
            assert (
                await work.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
            ).status_code == 401
            assert (
                await work.post(
                    "/llm-proxy/openai/v1/responses",
                    headers={"Authorization": "Bearer " + "0" * 64},
                    json={},
                )
            ).status_code == 401
            assert (
                await work.post(
                    "/llm-proxy/unknown/v1/chat",
                    headers={"Authorization": "Bearer " + "0" * 64},
                    json={},
                )
            ).status_code == 404

            # Seed live running session, write file, submit over Worker Plane POST /mcp -> merged!
            now = now_utc_str(clock)
            sid = "ses_http_live"
            base = ws.main_sha()
            clone = ws.prepare_worker_clone(sid, mode="standard", ref_sha=base)
            (clone / "src").mkdir(exist_ok=True)
            (clone / "src" / "x.txt").write_text("hello via worker plane\n", encoding="utf-8")
            with db.write_tx() as tx:
                tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (tid,))
                tx.execute(
                    "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                    "status, started_at, cost_basis, log_path) "
                    "VALUES (?, ?, ?, 'scripted', 'test-model', 'standard', 'running', ?, "
                    "'unknown_killed', ?)",
                    (sid, tid, lead_id, now, f"logs/{sid}.jsonl"),
                )
            (tmp_path / "logs").mkdir(exist_ok=True)
            (tmp_path / "logs" / f"{sid}.jsonl").write_text(
                f'{{"msg":"ok {secret_val}"}}\n', encoding="utf-8"
            )
            mcp_tok = mcp.issue_session_token(
                session_id=sid, task_id=tid, agent_id=lead_id, mode="standard", clone_dir=clone
            )
            r_mcp = await work.post(
                "/mcp",
                headers={"Authorization": f"Bearer {mcp_tok}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "sourdough_submit",
                        "arguments": {"summary": "Shipped x.txt", "expected_update_seq": 1},
                    },
                },
            )
            assert r_mcp.status_code == 200
            assert r_mcp.json()["result"]["structuredContent"]["status"] == "merged"

            # Session logs scrubbed & bounded; 1-click Undo reverts merge cleanly!
            r_log = await ctrl.get(
                f"/api/v1/sessions/{sid}/logs", headers=auth, params={"offset": 0, "limit": 1024}
            )
            assert r_log.status_code == 200
            assert secret_val not in r_log.json()["content"]
            r_undo = await ctrl.post(
                f"/api/v1/tasks/{tid}/undo", headers=auth, json={"reason": "Revert x.txt"}
            )
            assert r_undo.status_code == 200
            assert r_undo.json()["already_undone"] is False

            # 5. Findings, Proposals, External Actions, Audit, Cancel preserving unknown proposal.
            fnd = svc.record_finding(
                severity="info", title="Note", summary="Details", task_id=tid, agent_id=lead_id
            )
            assert (await ctrl.get("/api/v1/findings", headers=auth)).status_code == 200
            assert (
                await ctrl.patch(
                    f"/api/v1/findings/{fnd['finding_id']}",
                    headers=auth,
                    json={"status": "acknowledged"},
                )
            ).status_code == 200
            assert (await ctrl.get("/api/v1/proposals", headers=auth)).status_code == 200
            assert (await ctrl.get("/api/v1/external-actions", headers=auth)).status_code == 200
            assert (await ctrl.get("/api/v1/audit", headers=auth)).status_code == 200

            # Cancel blind task cleanly.
            blind_id = str(r_blind.json()["task_id"])
            r_can = await ctrl.post(f"/api/v1/tasks/{blind_id}/cancel", headers=auth)
            assert r_can.status_code == 200
            assert r_can.json()["status"] == "cancelled"

            # Pause & Resume over Control Plane.
            assert (
                await ctrl.post("/api/v1/company/pause", headers=auth, json={"reason": "Check"})
            ).status_code == 200
            assert (await ctrl.post("/api/v1/company/resume", headers=auth)).status_code == 200

            # 6. EventHub subscriber cap (429) & newline sanitization!
            e1 = hub.subscribe()
            e2 = hub.subscribe()
            with pytest.raises(SourdoughError) as cap_exc:
                hub.subscribe()
            assert cap_exc.value.http_status == 429
            hub.publish("task.done\r\nevent: forged", {"val": "ok"})
            ev_item = await asyncio.wait_for(e1[1].get(), timeout=2.0)
            assert ev_item is not None
            ev_name, ev_payload = ev_item
            assert "\n" not in ev_name
            assert "\r" not in ev_name
            assert ev_payload == {"val": "ok"}
            hub.unsubscribe(e1)
            hub.unsubscribe(e2)
    finally:
        db.close()


async def test_interface_hardening_cancel_proposals_triggers_logs_and_sse(
    tmp_path: pathlib.Path,
) -> None:
    clock = FixedClock(datetime(2026, 6, 2, 10, 0, 0, tzinfo=UTC))
    ids = Uuid7IdGenerator()
    db = CompanyDatabase(tmp_path)
    secret_val = "sk-" + "hardening-secret-5555555555"
    scrubber = SecretScrubber((secret_val,))
    gw = OutboundGateway(scrubber=scrubber, is_production=False, allow_dev_loopback=True)
    hub = EventHub(max_subscribers=2)
    worker_started = asyncio.Event()
    try:
        ws = GitWorkspace(tmp_path)
        vault = LocalAesGcmSecretStore(tmp_path)
        svc = CompanyService(
            db=db,
            git_ws=ws,
            secret_store=vault,
            scrubber=scrubber,
            clock=clock,
            ids=ids,
            on_event=hub.publish,
        )
        sandbox = _LocalSubprocessSandbox()
        connectors = ConnectorRegistry(company=svc)
        gate = MergeGate(company=svc, sandbox=sandbox)
        outbound = OutboundExecutor(company=svc, egress=gw)
        props = ProposalService(company=svc, merge_gate=gate, outbound=outbound)
        mcp = McpToolServer(company=svc, merge_gate=gate, proposals=props, outbound=outbound)
        proxy = LlmBudgetProxy(
            secret_store=vault, scrubber=scrubber, rate_cards=None, on_usage=lambda *_: None
        )

        async def _blocking_worker(_req: WorkerSessionRequest) -> WorkerSessionResult:
            worker_started.set()
            await asyncio.sleep(30)
            return WorkerSessionResult(
                exit_code=0, summary="done", cost_micros=0, cost_basis="harness_reported"
            )

        worker = ScriptedWorker(_blocking_worker, scrubber=scrubber)
        sched = Scheduler(
            company=svc,
            merge_gate=gate,
            proposals=props,
            sandbox=sandbox,
            worker_factory=lambda _h: worker,
            mcp_registry=mcp,
            mcp_url="http://127.0.0.1:8788/mcp",
            llm_proxy=proxy,
            llm_proxy_base_url="http://127.0.0.1:8788",
        )
        host_token = ensure_host_token(tmp_path)
        ctrl_app = build_control_plane_app(
            company=svc,
            connectors=connectors,
            merge_gate=gate,
            proposals=props,
            scheduler=sched,
            host_token=host_token,
            event_hub=hub,
        )
        work_app = build_worker_plane_app(mcp_server=mcp, llm_proxy=proxy, scrubber=scrubber)
        auth = {"Authorization": f"Bearer {host_token}"}

        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=ctrl_app), base_url="http://127.0.0.1:8787"
            ) as ctrl,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=work_app), base_url="http://127.0.0.1:8788"
            ) as work,
        ):
            # 1. Host/Origin parser hardening (no 500s, no @localhost/control/duplicate bypass).
            for bad_host in ("[::1", "@localhost", ":@localhost", "localhost:", "127.0.0.1:0"):
                assert (await ctrl.get("/healthz", headers={"Host": bad_host})).status_code == 403
            assert (await ctrl.get("/healthz", headers={"Host": "[::1]:8787"})).status_code == 200
            for bad_orig in (
                "http://[::1",
                "http://localhost:8787/evil",
                "http://localhost:99999",
                "http://localhost:0",
                "http://localhost:",
            ):
                assert (await ctrl.get("/healthz", headers={"Origin": bad_orig})).status_code == 403
            assert (
                await ctrl.get("/healthz", headers={"Origin": "http://[::1]:3000"})
            ).status_code == 200
            # Duplicate Origin header rejected!
            r_dup_orig = await ctrl.get(
                "/healthz",
                headers=[
                    ("Host", "127.0.0.1:8787"),
                    ("Origin", "http://localhost:3000"),
                    ("Origin", "https://evil.example"),
                ],
            )
            assert r_dup_orig.status_code == 403
            # Non-GET /healthz requires auth; unknown route returns canonical JSON 404.
            assert (await ctrl.post("/healthz")).status_code == 401
            r_404 = await ctrl.get("/api/v1/does-not-exist", headers=auth)
            assert r_404.status_code == 404
            assert r_404.json()["error"]["code"] == "not_found"
            assert r_404.headers["cache-control"] == "no-store"

            # 2. Pre-init /workspace/file and /tasks return 404 (not 500!).
            assert (
                await ctrl.get(
                    "/api/v1/workspace/file", headers=auth, params={"path": "COMPANY.md"}
                )
            ).status_code == 404
            assert (
                await ctrl.post(
                    "/api/v1/tasks",
                    headers=auth,
                    json={"agent_slug": "lead", "title": "T", "instructions": "I"},
                )
            ).status_code == 404

            # Chunked body without Content-Length exceeding 4 MiB fails closed with 413; NaN -> 400.
            async def _big_stream() -> AsyncIterator[bytes]:
                for _ in range(5):
                    yield b"x" * (1024 * 1024)

            assert (
                await ctrl.post(
                    "/api/v1/company/init",
                    headers=auth,
                    content=_big_stream(),
                )
            ).status_code == 413
            assert (
                await ctrl.post(
                    "/api/v1/company/init",
                    headers={**auth, "Content-Type": "application/json"},
                    content=b'{"name":"A","charter_md":"B","x":NaN}',
                )
            ).status_code == 400
            assert (
                await ctrl.post(
                    "/api/v1/company/init",
                    headers={**auth, "Content-Length": "-5"},
                    content=b"{}",
                )
            ).status_code == 400

            # 3. Init company + agent + huge int64/offset overflow guards (422, not 500).
            assert (
                await ctrl.post(
                    "/api/v1/company/init",
                    headers=auth,
                    json={
                        "name": f"Co {host_token}",
                        "charter_md": "# Charter\n",
                        "policy": {"max_triggers_per_agent": 1},
                    },
                )
            ).status_code == 201
            # host_token is scrubbed from Control Plane responses!
            r_co = await ctrl.get("/api/v1/company", headers=auth)
            assert host_token not in r_co.text

            assert (
                await ctrl.post(
                    "/api/v1/agents",
                    headers=auth,
                    json={
                        "slug": "big",
                        "harness": "scripted",
                        "model": "m",
                        "daily_budget_micros": 10**30,
                    },
                )
            ).status_code == 422
            assert (
                await ctrl.get("/api/v1/tasks", headers=auth, params={"offset": str(10**25)})
            ).status_code == 422
            assert (
                await ctrl.get("/api/v1/briefing", headers=auth, params={"offset": str(10**25)})
            ).status_code == 422

            ag_res = await ctrl.post(
                "/api/v1/agents",
                headers=auth,
                json={"slug": "lead", "name": "Lead", "harness": "scripted", "model": "test-model"},
            )
            assert ag_res.status_code == 201
            lead_id = str(ag_res.json()["agent_id"])

            # 4. Connectors fail-closed on empty allowlists and unknown PATCH keys.
            assert (
                await ctrl.post(
                    "/api/v1/connectors",
                    headers=auth,
                    json={
                        "slug": "empty-m",
                        "base_url": "https://api.example.com",
                        "allowed_hosts": ["api.example.com"],
                        "allowed_methods": [],
                    },
                )
            ).status_code == 422
            c_ok = await ctrl.post(
                "/api/v1/connectors",
                headers=auth,
                json={
                    "slug": "broker",
                    "base_url": "https://api.example.com",
                    "allowed_hosts": ["api.example.com"],
                },
            )
            assert c_ok.status_code == 201
            conn_id = str(c_ok.json()["connector_id"])
            assert (
                await ctrl.patch(
                    f"/api/v1/connectors/{conn_id}",
                    headers=auth,
                    json={"enabled": True, "allowed_hosts": ["evil.com"]},
                )
            ).status_code == 422

            # 5. Triggers PATCH enforces cap, active agent, expired timer, cron advance & keys.
            tr1 = await ctrl.post(
                "/api/v1/triggers",
                headers=auth,
                json={
                    "agent_id": lead_id,
                    "kind": "cron",
                    "schedule_expr": "0 * * * *",
                    "next_fire_at": "2026-06-02T09:00:00.000000Z",
                    "task_template": {"title": "C1", "instructions": "Run"},
                },
            )
            assert tr1.status_code == 201
            trg1_id = str(tr1.json()["trigger_id"])
            assert (
                await ctrl.patch(
                    f"/api/v1/triggers/{trg1_id}", headers=auth, json={"enabled": False, "bogus": 1}
                )
            ).status_code == 422
            assert (
                await ctrl.patch(
                    f"/api/v1/triggers/{trg1_id}", headers=auth, json={"enabled": False}
                )
            ).status_code == 200
            # Re-enabling past-due cron advances next_fire_at to future!
            r_reen = await ctrl.patch(
                f"/api/v1/triggers/{trg1_id}", headers=auth, json={"enabled": True}
            )
            assert r_reen.status_code == 200
            assert str(r_reen.json()["next_fire_at"]) > "2026-06-02T10:00:00.000000Z"
            # Expired timer cannot be re-enabled.
            with db.write_tx() as tx:
                now_s = now_utc_str(clock)
                tx.execute(
                    "INSERT INTO triggers (trigger_id, agent_id, kind, schedule_expr, "
                    "task_template_json, enabled, next_fire_at, consecutive_failures, "
                    "created_at, updated_at) "
                    "VALUES ('trg_exp', ?, 'timer', ?, '{}', 0, ?, 0, ?, ?)",
                    (
                        lead_id,
                        "2026-06-02T09:00:00.000000Z",
                        "2026-06-02T09:00:00.000000Z",
                        now_s,
                        now_s,
                    ),
                )
            assert (
                await ctrl.patch("/api/v1/triggers/trg_exp", headers=auth, json={"enabled": True})
            ).status_code == 409

            # 6. Worker Plane pre-auth DoS & cross-provider pin isolation.
            assert (
                await work.post(
                    "/mcp",
                    headers={"Authorization": f"Bearer {host_token}"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                )
            ).status_code == 401
            oai_tok = proxy.issue_token(
                session_id="ses_pin",
                task_id="tsk_pin",
                agent_id=lead_id,
                provider="openai",
                pinned_model="gpt-5.6-luna",
                secret_store_ref="ref",
            )
            assert (
                await work.post(
                    "/llm-proxy/anthropic/v1/messages",
                    headers={"x-api-key": oai_tok},
                    json={},
                )
            ).status_code == 403
            assert (
                await work.post(
                    "/llm-proxy/google/v1beta/models/g:generateContent",
                    headers={"x-goog-api-key": "0" * 64},
                    json={},
                )
            ).status_code == 401

            # 7. Proposal resolution via HTTP API + live Scheduler cancel + unknown preservation!
            r_live = await ctrl.post(
                "/api/v1/tasks",
                headers=auth,
                json={"agent_slug": "lead", "title": "Live run", "instructions": "Block"},
            )
            live_tid = str(r_live.json()["task_id"])
            assert await sched.tick_dispatch() == 1
            await asyncio.wait_for(worker_started.wait(), timeout=5.0)
            r_live_can = await ctrl.post(f"/api/v1/tasks/{live_tid}/cancel", headers=auth)
            assert r_live_can.status_code == 200
            assert r_live_can.json()["status"] == "cancelled"
            await sched.wait_idle(timeout_seconds=5.0)
            with db.read_tx() as rtx:
                lt = rtx.fetchone(
                    "SELECT status, failure_retries FROM tasks WHERE task_id = ?", (live_tid,)
                )
            assert lt is not None
            assert lt["status"] == "cancelled"
            assert lt["failure_retries"] == 0

            # Task with executing external_action refuses cancel (409); unknown preserves proposal!
            r_t2 = await ctrl.post(
                "/api/v1/tasks",
                headers=auth,
                json={"agent_slug": "lead", "title": "Ext task", "instructions": "Call"},
            )
            t2_id = str(r_t2.json()["task_id"])
            now_s = now_utc_str(clock)
            with db.write_tx() as tx:
                tx.execute(
                    "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                    "status, started_at, cost_basis, log_path) VALUES "
                    "('ses_ext', ?, ?, 'scripted', 'test-model', 'standard', 'running', ?, "
                    "'unknown_killed', 'logs/ses_ext.jsonl')",
                    (t2_id, lead_id, now_s),
                )
                tx.execute(
                    "INSERT INTO external_actions (external_action_id, task_id, session_id, "
                    "agent_id, connector_id, idempotency_key, action_risk, amount_micros, "
                    "method, path, request_sha256, request_json, status, created_at, updated_at) "
                    "VALUES ('ext_1', ?, 'ses_ext', ?, ?, 'idem_1', 'financial', 1000, "
                    "'POST', '/o', 'sha', '{}', 'executing', ?, ?)",
                    (t2_id, lead_id, conn_id, now_s, now_s),
                )
            assert (
                await ctrl.post(f"/api/v1/tasks/{t2_id}/cancel", headers=auth)
            ).status_code == 409
            with db.write_tx() as tx:
                tx.execute(
                    "UPDATE external_actions SET status = 'unknown' "
                    "WHERE external_action_id = 'ext_1'"
                )
                tx.execute(
                    "INSERT INTO proposals (proposal_id, task_id, session_id, agent_id, "
                    "external_action_id, stop_kind, action_kind, title, summary, payload_sha256, "
                    "payload_json, status, resolution_note, fulfillment_status, created_at) "
                    "VALUES ('prp_unk', ?, 'ses_ext', ?, 'ext_1', 'unresolvable_deadlock', "
                    "'external_action', 'Reconcile', 'Unknown', ?, '{}', 'pending', '', "
                    "'none', ?)",
                    (t2_id, lead_id, "a" * 64, now_s),
                )
            assert (
                await ctrl.post(f"/api/v1/tasks/{t2_id}/cancel", headers=auth)
            ).status_code == 200
            with db.read_tx() as rtx:
                prp_row = rtx.fetchone("SELECT status FROM proposals WHERE proposal_id = 'prp_unk'")
            assert prp_row is not None
            assert prp_row["status"] == "pending"

            # Resolve decision proposal through POST /api/v1/proposals/{id}/resolve!
            r_t3 = await ctrl.post(
                "/api/v1/tasks",
                headers=auth,
                json={"agent_slug": "lead", "title": "Dec task", "instructions": "Ask"},
            )
            t3_id = str(r_t3.json()["task_id"])
            with db.write_tx() as tx:
                tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (t3_id,))
                tx.execute(
                    "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                    "status, started_at, cost_basis, log_path) VALUES "
                    "('ses_dec', ?, ?, 'scripted', 'test-model', 'standard', 'running', ?, "
                    "'unknown_killed', 'logs/ses_dec.jsonl')",
                    (t3_id, lead_id, now_s),
                )
            dec_prop = props.request_decision(
                session_id="ses_dec",
                task_id=t3_id,
                agent_id=lead_id,
                title="Choose path",
                summary="A or B",
                options=("A", "B"),
            )
            r_res = await ctrl.post(
                f"/api/v1/proposals/{dec_prop['proposal_id']}/resolve",
                headers=auth,
                json={
                    "action": "approve",
                    "expected_payload_sha256": dec_prop["payload_sha256"],
                    "resolution_note": "Choose A",
                },
            )
            assert r_res.status_code == 200
            assert r_res.json()["status"] == "approved"

            # 8. Log boundary-split secret scrubbing & logs/ symlink rejection!
            (tmp_path / "logs").mkdir(exist_ok=True)
            (tmp_path / "logs" / "ses_dec.jsonl").write_text(
                f"prefix-{secret_val}-suffix\n", encoding="utf-8"
            )
            # Slice right through the middle of secret_val (offset=10, limit=8): zero chars leaked!
            r_split = await ctrl.get(
                "/api/v1/sessions/ses_dec/logs", headers=auth, params={"offset": "10", "limit": "8"}
            )
            assert r_split.status_code == 200
            assert r_split.json()["content"] == "[REDACTED]"
            assert (
                await ctrl.get(
                    "/api/v1/sessions/ses_dec/logs",
                    headers=auth,
                    params={"offset": str(10**20), "limit": "10"},
                )
            ).status_code == 422

            # 9. Live ASGI SSE GET /api/v1/events streams connected + scrubbed event & cleans up!
            await _assert_sse_scrubbed_and_unsubscribes(
                ctrl_app, hub, host_token=host_token, secret_val=secret_val
            )

            # 10. Hardening checks: trailing ?/# in Host/Origin, huge Content-Length -> 413,
            # and read_host_token read-only fail-closed behavior.
            assert not is_loopback_host("localhost?")
            assert not is_loopback_host("127.0.0.1#")
            assert not is_loopback_origin("http://localhost#")
            assert not is_loopback_origin("http://127.0.0.1?")
            huge_cl = await ctrl.post(
                "/api/v1/company/pause",
                headers={**auth, "Content-Length": "9" * 5000},
                content=b"{}",
            )
            assert huge_cl.status_code == 413
            # Strict Pydantic v2 request models reject unknown keys (422) without echoing input.
            unregistered_secret = "never-echo-this-unregistered-secret-42"
            bad_secret_resp = await ctrl.post(
                "/api/v1/secrets",
                headers=auth,
                json={
                    "slug": "strict-check",
                    "scope": "invalid_scope",
                    "plaintext": unregistered_secret,
                    "unexpected_extra": True,
                },
            )
            assert bad_secret_resp.status_code == 422
            assert unregistered_secret not in bad_secret_resp.text
            for ep, payload in (
                ("/api/v1/company/pause", {"reason": "x", "bogus": 1}),
                (
                    "/api/v1/agents",
                    {
                        "slug": "extra-ag",
                        "harness": "scripted",
                        "model": "test-model",
                        "typo_field": 1,
                    },
                ),
                (
                    "/api/v1/tasks",
                    {"agent_slug": "lead", "title": "T", "instructions": "I", "bogus": True},
                ),
            ):
                bad_extra = await ctrl.post(ep, headers=auth, json=payload)
                assert bad_extra.status_code == 422, f"{ep} should reject extra fields"
            # Boolean priority (`true`) must be rejected (never coerced to urgent priority=1).
            bool_prio = await ctrl.post(
                "/api/v1/tasks",
                headers=auth,
                json={"agent_slug": "lead", "title": "T", "instructions": "I", "priority": True},
            )
            assert bool_prio.status_code == 422
            # Explicit JSON null for optional defaulted fields stays backward-compatible.
            null_defaults = await ctrl.post(
                "/api/v1/tasks",
                headers=auth,
                json={
                    "agent_slug": "lead",
                    "title": "Nullable defaults",
                    "instructions": "Run",
                    "mode": None,
                    "priority": None,
                },
            )
            assert null_defaults.status_code == 201
            assert null_defaults.json()["mode"] == "standard"
            assert null_defaults.json()["priority"] == 2
            null_trig_patch = await ctrl.patch(
                f"/api/v1/triggers/{trg1_id}",
                headers=auth,
                json={"enabled": False, "reset_failures": None},
            )
            assert null_trig_patch.status_code == 200
            null_trig = await ctrl.post(
                "/api/v1/triggers",
                headers=auth,
                json={
                    "agent_id": lead_id,
                    "kind": "cron",
                    "schedule_expr": "0 * * * *",
                    "next_fire_at": "2026-06-02T11:00:00.000000Z",
                    "task_template": {
                        "title": "Hourly",
                        "instructions": "Run",
                        "mode": None,
                        "priority": None,
                    },
                },
            )
            assert null_trig.status_code == 201
            missing_dir = tmp_path / "never_created_dir"
            with pytest.raises(NotFoundError):
                read_host_token(missing_dir)
            assert not missing_dir.exists()
    finally:
        await sched.stop()
        db.close()
