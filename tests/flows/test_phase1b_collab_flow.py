"""Connected Phase 1B flow: :8080 Board -> :8000 Sandbox Proxy -> EventRouter -> Reviewer Inbox."""

from __future__ import annotations

import pathlib

from starlette.testclient import TestClient
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.foundation.contracts.proxy import ShiftPrincipal
from sourdough.foundation.contracts.state_models import ShiftRecord
from sourdough.foundation.contracts.types import SystemClock
from sourdough.runtime.events import SqlEventTransport
from sourdough.server import build_control_plane


def _setup_board_agents(admin: TestClient) -> None:
    pol_res = admin.post(
        "/v1/admin/actions/call",
        json={
            "action": "policy.upsert",
            "args": {
                "name": "collab-work",
                "description": "Collab & Work",
                "statements": [
                    {"effect": "allow", "action_pattern": "work.*"},
                    {"effect": "allow", "action_pattern": "collab.*"},
                ],
            },
        },
    )
    assert pol_res.status_code == 200
    pid = pol_res.json()["data"]["policy_id"]
    for aid, name in [("ceo", "Executive"), ("reviewer", "Independent Auditor")]:
        h_res = admin.post(
            "/v1/admin/actions/call",
            json={
                "action": "agent.hire",
                "args": {
                    "agent_id": aid,
                    "display_name": name,
                    "mission": f"Mission for {aid}",
                    "grant_policy_ids": [pid],
                },
            },
        )
        assert h_res.status_code == 200


async def test_connected_dual_listener_collab_work_review_and_thrashing_guard(
    tmp_path: pathlib.Path,
) -> None:
    data_dir = tmp_path / "inst-collab"
    sandbox = FakeSandboxRuntime(tmp_path / "sbx")
    rt = build_control_plane(data_dir, sandbox_override=sandbox)
    try:
        admin = TestClient(rt.server.admin_app)
        proxy = TestClient(rt.server.sandbox_app)

        # 1. Board sets up policy & hires ceo + reviewer via :8080 /v1/admin/actions/call.
        _setup_board_agents(admin)

        # 2. Record running shift & mint ShiftToken for ceo; invoke :8000 sandbox_proxy!
        with rt.state.begin_write() as uow:
            uow.scheduler.insert_shift(ShiftRecord("sh-ceo-1", "ceo", 1, "{}", "running", 10))
            uow.commit()
        tok = rt.tokens.mint(
            ShiftPrincipal("sourdough-main", "ceo", "sh-ceo-1", 1, expires_at_ns=10**19)
        )
        headers = {"Authorization": f"Bearer {tok}"}

        # Partial evaluation on :8000 GET /v1/actions exposes ONLY authorized 8 collab/work actions.
        listed = proxy.get("/v1/actions", headers=headers)
        assert listed.status_code == 200
        assert len(listed.json()["data"]["actions"]) == 8

        w_res = proxy.post(
            "/v1/actions/call",
            headers=headers,
            json={
                "action": "work.create",
                "args": {"title": "Audit Q1 Financials", "reviewer_id": "reviewer"},
            },
        )
        assert w_res.status_code == 200
        wid = w_res.json()["data"]["work_id"]

        rev_res = proxy.post(
            "/v1/actions/call",
            headers=headers,
            json={
                "action": "work.update",
                "args": {"work_id": wid, "expected_version": 1, "status": "in_review"},
            },
        )
        assert rev_res.status_code == 200

        # 3. Drain Port 5 SqlEventTransport through EventRouter -> wakes reviewer's Inbox!
        assert isinstance(rt.events, SqlEventTransport)
        drained = await rt.events.drain_once(
            consumer_name="sourdough-router",
            topic_filter=">",
            batch_size=16,
            handler=rt.event_router.handle_batch,
        )
        assert drained >= 2  # work.created + work.review_requested

        now_ns = SystemClock().now_ns()
        with rt.state.begin_write() as uow:
            _, batch = uow.scheduler.claim_next_batch(
                "reviewer",
                shift_id="sh-rev-1",
                now_ns=now_ns,
                lease_expires_at_ns=now_ns + 60_000_000_000,
                max_batch_size=10,
            )
            uow.commit()
        assert len(batch) == 1
        assert batch[0].topic == "work.review_requested"

        # 4. 3 identical consecutive calls from ceo's shift trigger HTTP 429 thrashing_detected!
        for _ in range(2):
            ok_call = proxy.post("/v1/actions/call", headers=headers, json={"action": "work.list"})
            assert ok_call.status_code == 200
        thrash = proxy.post("/v1/actions/call", headers=headers, json={"action": "work.list"})
        assert thrash.status_code == 429
        assert thrash.json()["error"]["code"] == "thrashing_detected"
    finally:
        rt.state.close()
        if isinstance(rt.events, SqlEventTransport):
            rt.events.close()
