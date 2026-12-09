"""End-to-end tests for Slice 2A :8080 production oversight & recovery extensions."""

from __future__ import annotations

import os
import pathlib
import subprocess
from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel
from starlette.testclient import TestClient
from tests.fakes.events import FakeEventTransport
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.company.admin.overview import AdminEventHub
from sourdough.company.dispatch.dispatcher import MAX_INBOX_ATTEMPTS
from sourdough.foundation.contracts.connector import (
    ActionInvokeRequest,
    ConnectorActionSpec,
    ConnectorCapabilities,
    HealthStatus,
    InvokeOutcome,
    InvokeSucceeded,
    NormalizedInboundEvent,
    OAuthConfig,
    RawWebhookRequest,
    ReconcileOutcome,
    ReconcileUnsupported,
)
from sourdough.foundation.contracts.execution import ShiftExecutionInput, ShiftExecutionResult
from sourdough.foundation.contracts.proxy import AdminSseEvent
from sourdough.foundation.contracts.state_models import (
    ConnectorOutboxRecord,
    InboxItemRecord,
    ShiftRecord,
)
from sourdough.server import build_control_plane


class _OAuthCfg(BaseModel):
    endpoint: str = "https://api.example.test"


class _DemoOAuthAdapter:
    adapter_type = "demo_oauth"
    capabilities = ConnectorCapabilities(supports_reconcile=False)

    def config_schema(self) -> type[BaseModel]:
        return _OAuthCfg

    def oauth_config(self, config: BaseModel | None = None) -> OAuthConfig:
        return OAuthConfig(
            authorize_url="https://auth.example.test/authorize",
            token_url="https://auth.example.test/token",
            scopes=("read", "write"),
        )

    async def health_check(self, config: BaseModel, *, http: Any, auth: Any) -> HealthStatus:
        del config, http, auth
        return HealthStatus(ok=True, detail="ok")

    async def list_actions(
        self, config: BaseModel, *, http: Any, auth: Any
    ) -> Sequence[ConnectorActionSpec]:
        del config, http, auth
        return ()

    async def invoke(
        self, config: BaseModel, request: ActionInvokeRequest, *, http: Any, auth: Any
    ) -> InvokeOutcome:
        del config, request, http, auth
        return InvokeSucceeded(data={})

    async def reconcile(
        self, config: BaseModel, idempotency_key: str, *, http: Any, auth: Any
    ) -> ReconcileOutcome:
        del config, idempotency_key, http, auth
        return ReconcileUnsupported(reason="no api")

    async def parse_webhook(
        self, config: BaseModel, raw_request: RawWebhookRequest, *, webhook_auth: Any
    ) -> Sequence[NormalizedInboundEvent]:
        del config, raw_request, webhook_auth
        return ()

    def list_views(self, config: BaseModel | None = None) -> Sequence[Any]:
        return ()

    async def fetch_view(
        self, config: BaseModel, view_id: str, params: Any, *, http: Any, auth: Any
    ) -> dict[str, Any]:
        del config, view_id, params, http, auth
        return {}


def _git(args: list[str], cwd: pathlib.Path, *, bypass_hook: bool = False) -> str:
    env = {**os.environ, "SOURDOUGH_BYPASS_HOOK": "1"} if bypass_hook else None
    proc = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env
    )
    return proc.stdout.strip()


def _push_branch(
    bare_repo: pathlib.Path,
    tmp_path: pathlib.Path,
    *,
    branch: str,
    files: dict[str, str],
    message: str,
) -> str:
    clone_dir = tmp_path / f"clone_{branch.replace('/', '_')}"
    _git(["clone", str(bare_repo), str(clone_dir)], cwd=tmp_path)
    _git(["checkout", "-b", branch], cwd=clone_dir)
    for rel, content in files.items():
        fp = clone_dir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    _git(["add", "."], cwd=clone_dir)
    _git(
        [
            "-c",
            "user.name=Builder",
            "-c",
            "user.email=builder@sourdough.local",
            "commit",
            "-m",
            message,
        ],
        cwd=clone_dir,
    )
    _git(["push", "origin", branch], cwd=clone_dir, bypass_hook=True)
    return _git(["rev-parse", "HEAD"], cwd=clone_dir)


def _call(client: TestClient, action: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    res = client.post("/v1/admin/actions/call", json={"action": action, "args": args or {}})
    assert res.status_code == 200, res.text
    payload: dict[str, Any] = res.json()["data"]
    return payload


def test_overview_digest_ack_branches_and_backend_health(tmp_path: pathlib.Path) -> None:
    rt = build_control_plane(tmp_path, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        with TestClient(rt.server.admin_app, base_url="http://127.0.0.1:8080") as client:
            boot = client.post(
                "/v1/admin/bootstrap",
                json={"team": {"agents": [{"agent_id": "ceo", "name": "CEO"}]}},
            )
            assert boot.status_code == 200, boot.text
            health = client.get("/v1/admin/config").json()["backend_health"]
            assert health["state_store"]["ok"] is True
            assert health["repo_store"]["ok"] is True
            assert health["sandbox_runtime"]["ok"] is True

            _push_branch(
                tmp_path / "repo.git",
                tmp_path,
                branch="work/wrk-1/plan",
                files={"docs/plan.md": "# Plan\n"},
                message="work plan",
            )
            _push_branch(
                tmp_path / "repo.git",
                tmp_path,
                branch="conflict/ceo/sh-9",
                files={"agents/ceo/MEMORY.md": "# Conflict\n"},
                message="conflict copy",
            )
            kinds = {
                b["name"]: b["kind"]
                for b in client.get("/v1/admin/repos/branches").json()["branches"]
            }
            assert kinds["work/wrk-1/plan"] == "work"
            assert kinds["conflict/ceo/sh-9"] == "conflict"

            ov = client.get("/v1/admin/overview").json()
            assert ov["agent_count"] == 1
            assert ov["pending_branch_count"] >= 2
            assert ov["board_decision_count"] >= 1
            assert ov["board_ack_at_ns"] is None

            ack = client.post("/v1/admin/board/ack", json={"ack_at_ns": 123_456_789}).json()
            assert ack["ack_at_ns"] == 123_456_789
            digest = client.get("/v1/admin/digest").json()
            assert digest["ack_at_ns"] == 123_456_789
            assert digest["since_ns"] == 123_456_789
    finally:
        rt.state.close()


def test_briefings_rollup_and_cursor_pagination_past_100(tmp_path: pathlib.Path) -> None:
    rt = build_control_plane(tmp_path, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        with TestClient(rt.server.admin_app, base_url="http://127.0.0.1:8080") as client:
            client.post(
                "/v1/admin/bootstrap",
                json={"team": {"agents": [{"agent_id": "ceo", "name": "CEO"}]}},
            )
            init_w = _call(
                client,
                "work.create",
                {"title": "Q3 Launch", "kind": "initiative", "assignee_id": "ceo"},
            )
            wid = init_w["work_id"]
            p1 = _call(
                client,
                "work.comment",
                {
                    "work_id": wid,
                    "kind": "status_update",
                    "health": "on_track",
                    "audience": "board",
                    "body": "Briefing 1",
                },
            )
            _call(
                client,
                "work.comment",
                {
                    "work_id": wid,
                    "reply_to_entry_id": p1["entry"]["entry_id"],
                    "body": "Board reply",
                },
            )
            _call(
                client,
                "work.comment",
                {
                    "work_id": wid,
                    "kind": "status_update",
                    "health": "at_risk",
                    "audience": "board",
                    "body": "Briefing 2",
                },
            )
            _call(
                client,
                "work.comment",
                {
                    "work_id": wid,
                    "kind": "status_update",
                    "health": "on_track",
                    "audience": "internal",
                    "body": "Internal coordination note",
                },
            )
            b_page = client.get("/v1/admin/briefings?limit=1").json()
            assert len(b_page["briefings"]) == 1
            assert b_page["next_cursor"] is not None
            b_all = client.get("/v1/admin/briefings?limit=10").json()["briefings"]
            assert any(
                b["body"] == "Briefing 1" and b["reply_count"] == 1 and b["work_id"] == wid
                for b in b_all
            )
            assert not any("Internal coordination note" in b["body"] for b in b_all)

            for i in range(105):
                _call(client, "work.create", {"title": f"Task #{i}"})
            seen: list[str] = []
            cursor: str | None = None
            while True:
                args: dict[str, Any] = {"limit": 50}
                if cursor:
                    args["cursor"] = cursor
                page = _call(client, "work.list", args)
                seen.extend(item["work_id"] for item in page["items"])
                cursor = page["next_cursor"]
                if not cursor:
                    break
            assert len(seen) >= 105
    finally:
        rt.state.close()


def test_atomic_approve_resolves_agent_scoped_work_branch(tmp_path: pathlib.Path) -> None:
    rt = build_control_plane(tmp_path, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        with TestClient(rt.server.admin_app, base_url="http://127.0.0.1:8080") as client:
            client.post(
                "/v1/admin/bootstrap",
                json={"team": {"agents": [{"agent_id": "ceo", "name": "CEO"}]}},
            )
            _push_branch(
                tmp_path / "repo.git",
                tmp_path,
                branch="work/ceo/scoped-plan",
                files={"shared/scoped.md": "# Scoped\n"},
                message="add scoped plan",
            )
            w = _call(
                client,
                "work.create",
                {
                    "title": "Ship scoped plan",
                    "assignee_id": "ceo",
                    "reviewer_id": "board:owner",
                    "links": ["work/scoped-plan"],
                },
            )
            w = _call(
                client,
                "work.update",
                {"work_id": w["work_id"], "expected_version": w["version"], "status": "in_review"},
            )
            res = client.post(
                f"/v1/admin/work/{w['work_id']}/approve", json={"expected_version": w["version"]}
            )
            assert res.status_code == 200, res.text
            assert res.json()["merged_branch"] == "work/ceo/scoped-plan"
    finally:
        rt.state.close()


def test_atomic_approve_work_conflict_and_review_feedback(tmp_path: pathlib.Path) -> None:
    rt = build_control_plane(tmp_path, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        with TestClient(rt.server.admin_app, base_url="http://127.0.0.1:8080") as client:
            client.post(
                "/v1/admin/bootstrap",
                json={
                    "team": {
                        "agents": [
                            {"agent_id": "ceo", "name": "CEO"},
                            {"agent_id": "builder", "name": "Builder"},
                        ]
                    }
                },
            )
            _push_branch(
                tmp_path / "repo.git",
                tmp_path,
                branch="work/clean/feature",
                files={"shared/feature.md": "# Feature\n"},
                message="add feature",
            )
            w1 = _call(
                client,
                "work.create",
                {
                    "title": "Ship feature",
                    "assignee_id": "builder",
                    "reviewer_id": "board:owner",
                    "links": ["work/clean/feature"],
                },
            )
            w1 = _call(
                client,
                "work.update",
                {
                    "work_id": w1["work_id"],
                    "expected_version": w1["version"],
                    "status": "in_review",
                },
            )
            dep1 = _call(
                client, "work.create", {"title": "Follow-up", "blocked_by": [w1["work_id"]]}
            )
            ok = client.post(
                f"/v1/admin/work/{w1['work_id']}/approve", json={"expected_version": w1["version"]}
            )
            assert ok.status_code == 200, ok.text
            assert ok.json()["status"] == "done"
            assert ok.json()["merged_branch"] == "work/clean/feature"
            assert dep1["work_id"] in ok.json()["unblocked_work_ids"]

            _push_branch(
                tmp_path / "repo.git",
                tmp_path,
                branch="work/conflict/edit-a",
                files={"shared/conflict.md": "branch-a\n"},
                message="edit a",
            )
            _push_branch(
                tmp_path / "repo.git",
                tmp_path,
                branch="work/conflict/edit-b",
                files={"shared/conflict.md": "branch-b\n"},
                message="edit b",
            )
            _call(client, "company.publish", {"mode": "merge", "branch": "work/conflict/edit-a"})
            wc = _call(
                client,
                "work.create",
                {
                    "title": "Conflicting edit",
                    "assignee_id": "builder",
                    "reviewer_id": "board:owner",
                    "links": ["work/conflict/edit-b"],
                },
            )
            wc = _call(
                client,
                "work.update",
                {
                    "work_id": wc["work_id"],
                    "expected_version": wc["version"],
                    "status": "in_review",
                },
            )
            dep_c = _call(client, "work.create", {"title": "Dep", "blocked_by": [wc["work_id"]]})
            bad = client.post(
                f"/v1/admin/work/{wc['work_id']}/approve", json={"expected_version": wc["version"]}
            )
            assert bad.status_code == 409
            assert "rebase" in bad.json().get("hint", "").lower()
            assert _call(client, "work.get", {"work_id": wc["work_id"]})["status"] == "in_review"
            assert _call(client, "work.get", {"work_id": dep_c["work_id"]})["status"] == "blocked"

            # Retire assignee so feedback falls back cleanly to ceo and writes a work_entry.
            _call(client, "agent.update", {"agent_id": "builder", "mode": "retire"})
            _call(
                client,
                "work.update",
                {
                    "work_id": wc["work_id"],
                    "expected_version": wc["version"],
                    "status": "open",
                    "review_feedback": "Please rebase onto main.",
                },
            )
            entries = _call(client, "work.get", {"work_id": wc["work_id"]})["entries"]
            assert any(
                e["kind"] == "review_feedback"
                and "Please rebase onto main." in e["body"]
                and "ceo" in e["mentions"]
                for e in entries
            )
            listed = _call(client, "work.list", {"reviewer_id": "board:owner", "concise": False})[
                "items"
            ]
            assert any(
                i["work_id"] == wc["work_id"] and i["dependents"] == [dep_c["work_id"]]
                for i in listed
            )
    finally:
        rt.state.close()


async def test_dispatcher_backoff_dead_letter_and_sse_replay_gap(tmp_path: pathlib.Path) -> None:
    rt = build_control_plane(tmp_path, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        with TestClient(rt.server.admin_app, base_url="http://127.0.0.1:8080") as client:
            client.post(
                "/v1/admin/bootstrap",
                json={"team": {"agents": [{"agent_id": "ceo", "name": "CEO"}]}},
            )

        class _FailRunner:
            async def run_shift(self, shift_input: ShiftExecutionInput) -> ShiftExecutionResult:
                return ShiftExecutionResult(
                    shift_id=shift_input.shift_id, status="failed", error_code="boom"
                )

        rt.dispatcher._runner = _FailRunner()  # type: ignore[assignment]
        with rt.state.begin_write() as uow:
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    "inb-fail-1", "ceo", "ev-f1", "board.steer", "{}", 0, "queued", 0, 0, 1, 1
                )
            )
            uow.commit()
        assert (await rt.dispatcher.dispatch_agent("ceo")).dispatched is True
        with rt.state.begin_read() as ro:
            item = next(
                i
                for i in ro.scheduler.list_inbox_items(agent_id="ceo")
                if i.item_id == "inb-fail-1"
            )
        assert item.state == "queued"
        assert item.next_attempt_at_ns > item.updated_at_ns

        with rt.state.begin_write() as uow:
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    "inb-dl-1",
                    "ceo",
                    "ev-dl1",
                    "board.steer",
                    "{}",
                    0,
                    "queued",
                    MAX_INBOX_ATTEMPTS - 1,
                    0,
                    1,
                    1,
                )
            )
            uow.commit()
        await rt.dispatcher.dispatch_agent("ceo")

        with TestClient(rt.server.admin_app, base_url="http://127.0.0.1:8080") as client:
            dl = client.get("/v1/admin/inbox?state=dead_letter").json()["items"]
            assert any(i["item_id"] == "inb-dl-1" for i in dl)
            assert client.post("/v1/admin/inbox/inb-dl-1/retry").json()["state"] == "queued"
            assert client.post("/v1/admin/inbox/inb-dl-1/cancel").json()["state"] == "cancelled"

        hub = AdminEventHub(FakeEventTransport(), ring_size=2)
        for idx in (1, 2, 3):
            hub.publish_local(AdminSseEvent(f"ev-{idx}", "t", {}))
        first = await anext(hub.subscribe(last_event_id="ev-1"))
        assert first.event_type == "sse.replay_gap"
        await hub.stop()
    finally:
        rt.state.close()


def test_connector_patch_oauth_and_outbox_resolve(tmp_path: pathlib.Path) -> None:
    rt = build_control_plane(tmp_path, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    rt.connectors._adapters["demo_oauth"] = _DemoOAuthAdapter()
    try:
        with TestClient(rt.server.admin_app, base_url="http://127.0.0.1:8080") as client:
            client.post(
                "/v1/admin/bootstrap",
                json={"team": {"agents": [{"agent_id": "ceo", "name": "CEO"}]}},
            )
            reg = client.post(
                "/v1/admin/connectors",
                json={
                    "name": "crm",
                    "adapter_type": "demo_oauth",
                    "ledger_authority": "none",
                    "target_binding": {"account_label": "crm-dev", "resource_scopes": []},
                    "config": {"endpoint": "https://api.example.test/v1"},
                },
            )
            assert reg.status_code == 201, reg.text
            patched = client.patch(
                "/v1/admin/connectors/crm",
                json={
                    "ledger_authority": "simulated",
                    "config": {"endpoint": "https://api.example.test/v2"},
                },
            )
            assert patched.status_code == 200
            assert patched.json()["ledger_authority"] == "simulated"

            started = client.post("/v1/admin/connectors/crm/oauth/start").json()
            assert "code_challenge=" in started["authorize_url"]
            assert (
                client.get("/v1/admin/connectors/crm/oauth/callback?code=a&state=bad").status_code
                == 422
            )
            cb = client.get(
                f"/v1/admin/connectors/crm/oauth/callback?code=a&state={started['state']}"
            )
            # REQ-REF-08: PKCE state verified, but unconfigured token exchange fails closed (409).
            assert cb.status_code == 409
            assert cb.json()["code"] == "precondition_failed"
            # Replay of already-consumed OAuth state fails with 422.
            replay_cb = client.get(
                f"/v1/admin/connectors/crm/oauth/callback?code=a&state={started['state']}"
            )
            assert replay_cb.status_code == 422

            with rt.state.begin_write() as uow:
                uow.connectors.prepare_outbox(
                    ConnectorOutboxRecord(
                        outbox_id="obx-1",
                        idempotency_key="idem-1",
                        request_hash="h1",
                        connector_id=reg.json()["connector_id"],
                        action_name="connector.crm.charge",
                        actor_id="agent:ceo",
                        state="outcome_unknown",
                        attempt_count=1,
                        request_redacted_json="{}",
                        created_at_ns=1,
                        updated_at_ns=1,
                    )
                )
                uow.commit()
            res = client.post(
                "/v1/admin/outbox/obx-1/resolve",
                json={"outcome": "failed", "reason": "Confirmed not billed"},
            )
            assert res.status_code == 200 and res.json()["state"] == "failed"
    finally:
        rt.state.close()


def test_policy_inspection_shift_cursor_and_pause_aware_steer(tmp_path: pathlib.Path) -> None:
    rt = build_control_plane(tmp_path, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        with TestClient(rt.server.admin_app, base_url="http://127.0.0.1:8080") as client:
            client.post(
                "/v1/admin/bootstrap",
                json={
                    "team": {
                        "policies": [
                            {
                                "name": "ceo-base",
                                "description": "CEO baseline",
                                "statements": [
                                    {
                                        "effect": "allow",
                                        "action_pattern": "work.*",
                                        "resource_pattern": "*",
                                    }
                                ],
                            }
                        ],
                        "agents": [
                            {
                                "agent_id": "ceo",
                                "name": "CEO",
                                "grant_policies": ["ceo-base"],
                            }
                        ],
                    }
                },
            )
            pols = _call(client, "policy.list", {"include_statements": True})["policies"]
            assert pols and "statements" in pols[0]
            got = _call(client, "policy.list", {"mode": "get", "policy_id": pols[0]["policy_id"]})[
                "policy"
            ]
            assert got["policy_id"] == pols[0]["policy_id"]
            bindings = _call(
                client, "policy.list", {"mode": "bindings", "subject_id": "agent:ceo"}
            )["bindings"]
            assert bindings and "statements" in bindings[0]

            with rt.state.begin_write() as uow:
                for idx in range(5):
                    uow.scheduler.insert_shift(
                        ShiftRecord(
                            f"sh-p-{idx}",
                            "ceo",
                            1,
                            "{}",
                            "failed" if idx % 2 == 0 else "succeeded",
                            100 + idx,
                        )
                    )
                uow.commit()
            p1 = client.get("/v1/admin/shifts?status=failed&limit=2").json()
            assert len(p1["shifts"]) == 2 and p1["next_cursor"] == "2"
            p2 = client.get("/v1/admin/shifts?status=failed&limit=2&cursor=2").json()
            assert len(p2["shifts"]) == 1 and p2["next_cursor"] is None

            client.post("/v1/admin/pause", json={"scope": "company:all", "reason": "audit"})
            steered = client.post(
                "/v1/admin/agents/agent:ceo/steer",
                json={"mode": "follow_up", "message": "Resume after review"},
            )
            assert steered.status_code == 200
            assert steered.json()["agent_id"] == "ceo"
            assert steered.json()["paused"] is True
            assert steered.json()["pause_scope"] == "company:all"
    finally:
        rt.state.close()
