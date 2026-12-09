"""Wave 2 deterministic $0 contract & boundary oracles (REQ-CW2-01..REQ-CW2-05)."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
from typing import Any

import httpx
import pytest
from external.drivers.mcp import McpConnectorAdapter, McpConnectorConfig
from starlette.testclient import TestClient
from tests.fakes.events import FakeEventTransport
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.company import (
    BindPolicyInput,
    BootstrapDeps,
    BootstrapRequest,
    CreateWorkInput,
    HealthWatchdog,
    HireAgentInput,
    RegisterConnectorInput,
    UpdateWorkInput,
    WatchdogConfig,
    load_template_bundle,
    run_bootstrap,
)
from sourdough.company.admin.recovery import RepoAdminContext, read_repo_file
from sourdough.company.dispatch import (
    build_sync_conflict_spec,
    build_wake_context_options,
)
from sourdough.company.dispatch.context_vm import SessionDecision
from sourdough.company.scheduler.timers import ScheduleTimerInput
from sourdough.foundation.config import GitHubRepoConfig
from sourdough.foundation.contracts.connector import (
    MAX_AGENT_GUIDE_BYTES,
    SelfDescribingConnectorAdapter,
)
from sourdough.foundation.contracts.events import EventEnvelope
from sourdough.foundation.contracts.execution import ShiftExecutionResult
from sourdough.foundation.contracts.proxy import ActionCallRequest
from sourdough.foundation.contracts.repos import RepoWriteRequest
from sourdough.foundation.contracts.state_models import (
    InboxItemRecord,
    PolicyStatementRecord,
)
from sourdough.foundation.errors import (
    NotFoundError,
    PausedError,
    PolicyDeniedError,
    PreconditionFailedError,
    ValidationFailedError,
    VersionConflictError,
)
from sourdough.foundation.scrubbing import REDACTED_SENTINEL
from sourdough.runtime.events.sql import SqlEventTransport
from sourdough.runtime.repos.github import GitHubRepoStore
from sourdough.runtime.repos.local_git import LocalGitRepoStore
from sourdough.runtime.secrets import EnvSecretStore
from sourdough.server import build_control_plane

_FOUNDING_DIR = pathlib.Path(__file__).resolve().parents[2] / "templates" / "founding"


async def _bootstrap_founding(rt: Any, *, start: bool = False) -> dict[str, Any]:
    spec, files = load_template_bundle(_FOUNDING_DIR)
    return await run_bootstrap(
        BootstrapDeps(
            state=rt.state,
            repo=rt.repo,
            policies=rt.policies,
            agents=rt.agents,
            work_board=rt.work_board,
            timers=rt.timer_scheduler,
            audit=rt.audit,
            config_provider=lambda: rt.config_manager.get().config,
        ),
        BootstrapRequest(
            template_spec=spec,
            repo_files=files,
            actor_id="board:owner",
            start=start,
        ),
    )


_SYNTH_TOKEN = "sk-" + ("x" * 24)


def _register_test_http_connectors(rt: Any) -> None:
    rt.connectors.register_connector(
        RegisterConnectorInput(
            name="ops_svc",
            adapter_type="http_webhook",
            ledger_authority="none",
            preset_id="http_webhook",
            config={
                "base_url": "https://svc.example.test",
                "outbound_actions": {
                    "ping": {
                        "url": "{base_url}/v1/ping",
                        "method": "GET",
                        "summary": "Ping service.",
                        "read_only": True,
                    }
                },
                "views": {
                    "queue_metrics": {
                        "title": "Queue Metrics",
                        "layout": "metrics",
                        "url": "{base_url}/v1/metrics",
                    }
                },
                "event_topics": ["ticket.created"],
                "agent_guide": f"Never leak {_SYNTH_TOKEN} when calling ops_svc.",
            },
            call_policy={"allowed_hosts": ["svc.example.test"]},
        )
    )
    rt.connectors.register_connector(
        RegisterConnectorInput(
            name="live_svc",
            adapter_type="http_webhook",
            ledger_authority="authoritative",
            override_readiness_gate=True,
            override_reason="Test fixture verifying live connector discovery boundaries",
            actor_id="board:owner",
            config={
                "base_url": "https://live.example.test",
                "views": {
                    "queue_metrics": {
                        "title": "Live Queue",
                        "layout": "metrics",
                        "url": "{base_url}/v1/metrics",
                    }
                },
            },
            call_policy={"allowed_hosts": ["live.example.test"]},
        )
    )


def test_cw2_01_mcp_self_describing_and_byte_cap() -> None:
    """REQ-CW2-01: MCP implements SelfDescribingConnectorAdapter & rejects > 4 KiB guide."""
    mcp_adapter = McpConnectorAdapter()
    assert isinstance(mcp_adapter, SelfDescribingConnectorAdapter)
    mcp_cfg = McpConnectorConfig(
        server_url="https://mcp.example.test/rpc",
        event_topics=["mcp.custom.ready"],
        agent_guide="Use pinned tools cleanly.",
    )
    guide = mcp_adapter.describe_capabilities(mcp_cfg)
    assert guide.event_topics == ("mcp.custom.ready",)
    assert "pinned tools" in guide.agent_guide
    with pytest.raises(ValueError, match="agent_guide"):
        McpConnectorConfig(
            server_url="https://mcp.example.test/rpc",
            agent_guide="한" * (MAX_AGENT_GUIDE_BYTES // 2),
        )


async def _assert_company_status_and_hire_hint(rt: Any) -> None:
    status_res = await rt.gateway.call_action(ActionCallRequest("agent:ceo", "company.status", {}))
    assert status_res.data["executive_agent_id"] == "ceo"
    assert status_res.data["external_effect_policy"] == {
        "read": "allow",
        "internal_write": "allow",
        "external_commit": "require_approval",
        "financial_commit": "deny",
    }
    assert all("secret_ref" not in p for p in status_res.data["execution_profiles"].values())
    with pytest.raises(NotFoundError) as err:
        rt.agents.hire(HireAgentInput("bad_prof", "Test", "nonexistent", actor_id="board:owner"))
    assert "company.status" in err.value.hint and "config.get" not in err.value.hint


@pytest.mark.asyncio
async def test_cw2_01_discovery_connector_view_and_company_status(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-CW2-01: connector.list(detail=true), connector.view framing/pause/env, company.status."""

    def _mock_http(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/metrics":
            return httpx.Response(
                200,
                json={"items": [{"label": "Q", "value": 7, "api_key": _SYNTH_TOKEN}]},
            )
        return httpx.Response(404, json={"error": "not_found"})

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    rt.connectors._http_transport = httpx.MockTransport(_mock_http)
    rt.connectors._resolver = lambda _host, _port: ("93.184.216.34",)
    try:
        await _bootstrap_founding(rt)
        _register_test_http_connectors(rt)
        compact = await rt.gateway.call_action(ActionCallRequest("agent:ceo", "connector.list", {}))
        names = {c["name"]: c for c in compact.data["connectors"]}
        assert "ops_svc" in names and "actions" not in names["ops_svc"]

        detailed = await rt.gateway.call_action(
            ActionCallRequest("agent:ceo", "connector.list", {"detail": True})
        )
        ops_entry = next(c for c in detailed.data["connectors"] if c["name"] == "ops_svc")
        assert ops_entry["actions"][0]["action"] == "connector.ops_svc.ping"
        assert ops_entry["views"][0]["view_id"] == "queue_metrics"
        assert {"ticket.created", "webhook.received"}.issubset(set(ops_entry["event_topics"]))
        assert ops_entry["permission_presets"][0]["action_patterns"] == ["connector.ops_svc.*"]
        assert ops_entry["guide_trust"] == "untrusted_external"
        assert REDACTED_SENTINEL in ops_entry["agent_guide"]

        view_req = ActionCallRequest(
            "agent:ceo", "connector.view", {"connector_name": "ops_svc", "view_id": "queue_metrics"}
        )
        view_res = await rt.gateway.call_action(view_req)
        assert view_res.data["trust"] == "untrusted_external"
        assert view_res.data["result"]["data"]["items"][0]["value"] == 7
        assert view_res.data["result"]["data"]["items"][0]["api_key"] == REDACTED_SENTINEL

        rt.pause.engage("connector:ops_svc", reason="maint", actor_id="board:owner")
        with pytest.raises(PausedError):
            await rt.gateway.call_action(view_req)
        rt.pause.resume("connector:ops_svc", reason="done", actor_id="board:owner")

        with pytest.raises(PolicyDeniedError):
            await rt.gateway.call_action(
                ActionCallRequest(
                    "agent:ceo",
                    "connector.view",
                    {"connector_name": "live_svc", "view_id": "queue_metrics"},
                )
            )
        await _assert_company_status_and_hire_hint(rt)
    finally:
        rt.state.close()


@pytest.mark.asyncio
async def test_cw2_02_is_self_abac_and_sandbox_only_delegation(tmp_path: pathlib.Path) -> None:
    """REQ-CW2-02: is_self ABAC on timers/subscriptions/usage & CEO sandbox-only delegation."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        await _bootstrap_founding(rt)
        for aid in ("spec_a", "spec_b"):
            rt.agents.hire(
                HireAgentInput(
                    agent_id=aid,
                    mission=f"Specialist {aid}",
                    execution_profile_ref="default",
                    actor_id="agent:ceo",
                    grant_policy_ids=("specialist-contributor-policy",),
                    boundary_policy_ids=("specialist-contributor-boundary",),
                )
            )
        rt.agents.hire(
            HireAgentInput(
                agent_id="rev",
                mission="Independent reviewer",
                execution_profile_ref="default",
                actor_id="agent:ceo",
                grant_policy_ids=("independent-reviewer-policy",),
                boundary_policy_ids=("independent-reviewer-boundary",),
            )
        )
        own_t = await rt.gateway.call_action(
            ActionCallRequest(
                "agent:spec_a",
                "timer.set",
                {"mode": "once", "label": "self-r", "due_at_ns": 4_000_000_000_000_000_000},
            )
        )
        peer_t = await rt.gateway.call_action(
            ActionCallRequest(
                "agent:spec_b",
                "timer.set",
                {"mode": "once", "label": "peer-r", "due_at_ns": 4_000_000_000_000_000_000},
            )
        )
        await rt.gateway.call_action(
            ActionCallRequest(
                "agent:spec_a", "timer.set", {"mode": "cancel", "timer_id": own_t.data["timer_id"]}
            )
        )
        for bad_tid in (peer_t.data["timer_id"], "tmr_unknown"):
            with pytest.raises(PolicyDeniedError):
                await rt.gateway.call_action(
                    ActionCallRequest(
                        "agent:spec_a", "timer.set", {"mode": "cancel", "timer_id": bad_tid}
                    )
                )
        await rt.gateway.call_action(
            ActionCallRequest(
                "agent:spec_a",
                "subscription.set",
                {"mode": "upsert", "label": "pool", "topic_pattern": "work.ready_unassigned"},
            )
        )
        with pytest.raises(PolicyDeniedError):
            await rt.gateway.call_action(
                ActionCallRequest(
                    "agent:spec_a",
                    "subscription.set",
                    {
                        "mode": "upsert",
                        "agent_id": "spec_b",
                        "label": "hijack",
                        "topic_pattern": "work.ready_unassigned",
                    },
                )
            )
        for ok_args in ({"agent_id": "self"}, {"agent_id": "spec_a"}):
            res = await rt.gateway.call_action(
                ActionCallRequest("agent:spec_a", "usage.report", ok_args)
            )
            assert res.data["mode"] == "summary"
        for bad_args in ({}, {"agent_id": "spec_b"}):
            with pytest.raises(PolicyDeniedError):
                await rt.gateway.call_action(
                    ActionCallRequest("agent:spec_a", "usage.report", bad_args)
                )

        # CEO delegates non-authoritative connector policy; authoritative/wildcard denied.
        sandbox_pol = rt.policies.upsert_policy(
            name="spec-a-sandbox-svc",
            description="Non-authoritative connector grant",
            statements=[
                PolicyStatementRecord(
                    "",
                    "",
                    "allow",
                    "connector.ops_svc.*",
                    "connector:ops_svc",
                    '{"ledger_authority": "none"}',
                )
            ],
            actor_id="agent:ceo",
        )
        rt.policies.bind_policy(
            BindPolicyInput(
                subject_id="agent:spec_a",
                policy_id=sandbox_pol.policy_id,
                binding_kind="grant",
                actor_id="agent:ceo",
                resource_scope="connector:ops_svc",
            )
        )
        assert rt.policies.authorize(
            actor_id="agent:spec_a",
            action="connector.ops_svc.ping",
            resource="connector:ops_svc",
            context={"ledger_authority": "none", "effect_class": "read"},
        ).allowed
        assert not rt.policies.authorize(
            actor_id="agent:spec_a",
            action="connector.ops_svc.ping",
            resource="connector:ops_svc",
            context={"ledger_authority": "authoritative", "effect_class": "read"},
        ).allowed
        with pytest.raises(PolicyDeniedError):
            rt.policies.upsert_policy(
                name="ceo-live-escalation",
                description="Authoritative escalation",
                statements=[
                    PolicyStatementRecord(
                        "",
                        "",
                        "allow",
                        "connector.ops_svc.*",
                        "connector:ops_svc",
                        json.dumps({"ledger_authority": "authoritative"}),
                    )
                ],
                actor_id="agent:ceo",
            )
        assert rt.policies.authorize(
            actor_id="agent:rev",
            action="connector.view",
            resource="connector:ops_svc",
            context={"ledger_authority": "none", "effect_class": "read"},
        ).allowed
        assert not rt.policies.authorize(
            actor_id="agent:rev",
            action="connector.view",
            resource="connector:ops_svc",
            context={"ledger_authority": "authoritative", "effect_class": "read"},
        ).allowed
    finally:
        rt.state.close()


def test_cw2_03_github_repo_store_fails_closed_on_direct_write(tmp_path: pathlib.Path) -> None:
    """REQ-CW2-03: remote GitHubRepoStore rejects direct Board file write fail-closed."""
    gh_store = GitHubRepoStore(
        bare_mirror_path=tmp_path / "gh_mirror.git",
        config=GitHubRepoConfig(org="openboa-ai", repo="demo", auth_secret_ref="envref:GH_TOK"),
        secret_store=EnvSecretStore(),
    )
    with pytest.raises(PreconditionFailedError, match="GitHub RepoStore"):
        gh_store.write_file(RepoWriteRequest(path="CHARTER.md", content=b"# Remote\n"))


@pytest.mark.asyncio
async def test_cw2_03_direct_repo_file_write_cas_and_lifecycle_events(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-CW2-03: GET blob_sha, PUT CAS write, charter_updated & connector.ready/updated."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        await _bootstrap_founding(rt)
        with TestClient(rt.server.admin_app) as client:
            r_get = client.get("/v1/admin/repos/file", params={"path": "CHARTER.md"})
            assert r_get.status_code == 200
            initial_blob = r_get.json()["blob_sha"]
            assert len(initial_blob) == 40

            r_put = client.put(
                "/v1/admin/repos/file",
                json={
                    "path": "CHARTER.md",
                    "content": "# Updated Charter\nDeliver domain-agnostic excellence.\n",
                    "expected_blob_sha": initial_blob,
                    "message": "Board charter update",
                },
            )
            assert r_put.status_code == 200 and r_put.json()["blob_sha"] != initial_blob
            assert (
                client.put(
                    "/v1/admin/repos/file",
                    json={
                        "path": "CHARTER.md",
                        "content": "# Stale\n",
                        "expected_blob_sha": initial_blob,
                    },
                ).status_code
                == 409
            )
            assert (
                client.put(
                    "/v1/admin/repos/file", json={"path": "../outside.md", "content": "bad"}
                ).status_code
                == 422
            )
            assert (
                client.post(
                    "/v1/admin/connectors",
                    json={
                        "name": "hook_a",
                        "adapter_type": "http_webhook",
                        "ledger_authority": "none",
                        "config": {"webhook_preset": "standard_webhooks"},
                    },
                ).status_code
                == 201
            )
            assert (
                client.patch("/v1/admin/connectors/hook_a", json={"status": "disabled"}).status_code
                == 200
            )
            assert (
                client.patch("/v1/admin/connectors/hook_a", json={"status": "active"}).status_code
                == 200
            )

        with rt.state.begin_read() as ro:
            assert any(
                a.action == "repo.file_write" and a.resource == "repo:CHARTER.md"
                for a in ro.audit.list_entries(limit=50)
            )
        delivered: list[EventEnvelope] = []

        async def _capture(batch: Any) -> None:
            delivered.extend(batch)

        assert isinstance(rt.events, SqlEventTransport)
        await rt.events.drain_once(
            consumer_name="cw2-test", topic_filter=">", batch_size=100, handler=_capture
        )
        assert any(
            ev.topic == "company.charter_updated" and ev.target_ids == ("ceo",) for ev in delivered
        )
        assert (
            sum(ev.topic == "connector.ready" and ev.target_ids == ("ceo",) for ev in delivered)
            >= 2
        )
        assert sum(ev.topic == "connector.updated" for ev in delivered) >= 2
    finally:
        rt.state.close()


@pytest.mark.asyncio
async def test_cw2_04_configurable_executive_agent_id_without_ceo(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-CW2-04: company.executive_agent_id='chief' routes all events with zero 'ceo' agent."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        snap = rt.config_manager.get()
        rt.config_manager.patch(
            {"company": {"executive_agent_id": "chief"}}, base_hash=snap.base_hash
        )
        rt.repo.ensure_repo(initial_files={"CHARTER.md": b"# Custom Exec Charter\n"})
        chief = rt.agents.hire(HireAgentInput("chief", "Lead", "default", actor_id="board:owner"))
        worker = rt.agents.hire(
            HireAgentInput("worker", "Build", "default", actor_id="board:owner")
        )
        await rt.work_board.create_item(
            CreateWorkInput(title="Needs triage", created_by="board:owner", status="triage")
        )
        with TestClient(rt.server.admin_app) as client:
            assert (
                client.put(
                    "/v1/admin/repos/file",
                    json={"path": "CHARTER.md", "content": "# Revised for Chief\n"},
                ).status_code
                == 200
            )
        with rt.state.begin_write() as uow:
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    "inb_dl",
                    "worker",
                    "ev_dl",
                    "work.assigned",
                    "{}",
                    1,
                    "dead_letter",
                    5,
                    0,
                    10,
                    10,
                )
            )
            uow.commit()
        fake_tr = FakeEventTransport()
        wd = HealthWatchdog(
            state=rt.state,
            transport=fake_tr,
            repo=rt.repo,
            config=WatchdogConfig(config_provider=lambda: rt.config_manager.get().config),
        )
        assert await wd.check_if_due(force=True)
        assert fake_tr.events[-1].target_ids == ("chief",)

        stats = rt.event_router.route_batch(
            [
                EventEnvelope(
                    "ev_l",
                    "work.commented",
                    "core.collab",
                    "agent:worker",
                    "work:w1",
                    ("worker",),
                    "loop-test",
                    loop_depth=99,
                    occurred_at_ns=100,
                )
            ]
        )
        assert stats.escalations and stats.escalations[0].target_ids == ("chief",)
        assert build_wake_context_options(
            chief,
            SessionDecision("ops", False),
            is_cons=False,
            authorized_actions=(),
            executive_agent_id="chief",
        ).include_org_radar
        conflict = build_sync_conflict_spec(
            agent_id=worker.agent_id,
            shift_id="sh_1",
            finished_ns=200,
            result=ShiftExecutionResult(
                "sh_1",
                "succeeded",
                error_code="sync_conflict",
                sync_conflict_branch="conflict/worker/sh_1",
            ),
            executive_agent_id="chief",
        )
        assert conflict is not None and conflict.target_ids == ("worker", "chief")
        await rt.work_board.create_item(
            CreateWorkInput(title="Orphan", created_by="board:owner", assignee_id="worker")
        )
        ret = rt.agents.retire("worker", actor_id="board:owner", reason="reorg")
        assert ret.executive_agent_id == "chief" and ret.ceo_active

        streamed: list[EventEnvelope] = []

        async def _collect(batch: Any) -> None:
            streamed.extend(batch)

        assert isinstance(rt.events, SqlEventTransport)
        await rt.events.drain_once(
            consumer_name="cw2-exec", topic_filter=">", batch_size=100, handler=_collect
        )
        assert any(e.topic == "work.triaged_in" and e.target_ids == ("chief",) for e in streamed)
        assert any(
            e.topic == "company.charter_updated" and e.target_ids == ("chief",) for e in streamed
        )
    finally:
        rt.state.close()


@pytest.mark.asyncio
async def test_cw2_05_stigmergic_atomic_pull_claim_and_founding_subscriptions(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-CW2-05: race-free CAS claim=True on open unassigned work & founding executive subs."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        await _bootstrap_founding(rt)
        with rt.state.begin_read() as ro:
            ceo_subs = {s.topic_pattern for s in ro.scheduler.list_subscriptions(agent_id="ceo")}
        assert {"company.charter_updated", "connector.ready"}.issubset(ceo_subs)

        for aid in ("spec_a", "spec_b"):
            rt.agents.hire(
                HireAgentInput(
                    agent_id=aid,
                    mission=f"Worker {aid}",
                    execution_profile_ref="default",
                    actor_id="agent:ceo",
                    grant_policy_ids=("specialist-contributor-policy",),
                    boundary_policy_ids=("specialist-contributor-boundary",),
                )
            )
        work, _ = await rt.work_board.create_item(
            CreateWorkInput(title="Pullable pool item", created_by="agent:ceo")
        )
        with pytest.raises(PreconditionFailedError):
            await rt.work_board.update_item(
                UpdateWorkInput(work.work_id, 1, "board:owner", claim=True)
            )
        claimed, _ = await rt.work_board.update_item(
            UpdateWorkInput(work.work_id, 1, "agent:spec_a", claim=True)
        )
        assert claimed.status == "in_progress" and claimed.assignee_id == "spec_a"
        with pytest.raises(VersionConflictError):
            await rt.work_board.update_item(
                UpdateWorkInput(work.work_id, 1, "agent:spec_b", claim=True)
            )
        assigned_work, _ = await rt.work_board.create_item(
            CreateWorkInput(title="Assigned to A", created_by="agent:ceo", assignee_id="spec_a")
        )
        with pytest.raises(PreconditionFailedError, match="already assigned"):
            await rt.work_board.update_item(
                UpdateWorkInput(
                    assigned_work.work_id, assigned_work.version, "agent:spec_b", claim=True
                )
            )
    finally:
        rt.state.close()


def test_cw2_03_direct_write_rejects_symlinks_and_pins_immutable_read_ref(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-CW2-03: direct write rejects symlinks; read_repo_file reads content+SHA at 1 commit."""
    store = LocalGitRepoStore(tmp_path / "repo.git")
    store.ensure_repo(initial_files={"CHARTER.md": b"# V1\n"})
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("KEEP_ME", encoding="utf-8")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()

    wt = tmp_path / "seed_wt"
    env = {**os.environ, "SOURDOUGH_BYPASS_HOOK": "1", "GIT_TERMINAL_PROMPT": "0"}
    subprocess.run(["git", "clone", str(store.bare_repo_path), str(wt)], check=True, env=env)
    (wt / "link.txt").symlink_to(outside_file)
    (wt / "symdir").symlink_to(outside_dir)
    subprocess.run(["git", "add", "link.txt", "symdir"], cwd=wt, check=True, env=env)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "add symlinks"],
        cwd=wt,
        check=True,
        env=env,
    )
    subprocess.run(["git", "push", "origin", "main"], cwd=wt, check=True, env=env)

    for bad_path in ("link.txt", "symdir/pwn.txt"):
        with pytest.raises(ValidationFailedError, match="symbolic link"):
            store.write_file(RepoWriteRequest(path=bad_path, content=b"OVERWRITTEN"))
    assert outside_file.read_text(encoding="utf-8") == "KEEP_ME"
    assert not (outside_dir / "pwn.txt").exists()

    class _RacingRepo:
        def __init__(self, inner: LocalGitRepoStore) -> None:
            self._inner = inner
            self.refs_seen: list[str] = []

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        def read_file(self, path: str, *, ref: str = "main") -> bytes:
            self.refs_seen.append(ref)
            data = self._inner.read_file(path, ref=ref)
            self._inner.write_file(RepoWriteRequest(path="CHARTER.md", content=b"# V2\n"))
            return data

        def get_blob_sha(self, path: str, *, ref: str = "main") -> str | None:
            self.refs_seen.append(ref)
            return self._inner.get_blob_sha(path, ref=ref)

    racing = _RacingRepo(store)
    ctx = RepoAdminContext(state=None, repo=racing, clock=None, ids=None)  # type: ignore[arg-type]
    dto = read_repo_file(ctx, "CHARTER.md", ref="main")
    assert dto.content == "# V1\n"
    assert len(racing.refs_seen) == 2 and racing.refs_seen[0] == racing.refs_seen[1]
    assert dto.blob_sha != store.get_blob_sha("CHARTER.md", ref="main")
    with pytest.raises(VersionConflictError):
        store.write_file(
            RepoWriteRequest(
                path="CHARTER.md", content=b"# Stale\n", expected_blob_sha=dto.blob_sha
            )
        )


@pytest.mark.asyncio
async def test_cw2_02_non_cancel_timer_update_blocks_cross_agent_hijack(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-CW2-02: self-scoped agent cannot overwrite another agent's timer via non-cancel mode."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        await _bootstrap_founding(rt)
        for aid in ("spec_a", "spec_b"):
            rt.agents.hire(
                HireAgentInput(
                    agent_id=aid,
                    mission=f"Specialist {aid}",
                    execution_profile_ref="default",
                    actor_id="agent:ceo",
                    grant_policy_ids=("specialist-contributor-policy",),
                    boundary_policy_ids=("specialist-contributor-boundary",),
                )
            )
        peer_t = await rt.gateway.call_action(
            ActionCallRequest(
                "agent:spec_b",
                "timer.set",
                {"mode": "once", "label": "peer-keep", "due_at_ns": 4_000_000_000_000_000_000},
            )
        )
        peer_tid = str(peer_t.data["timer_id"])
        with pytest.raises(PolicyDeniedError):
            await rt.gateway.call_action(
                ActionCallRequest(
                    "agent:spec_a",
                    "timer.set",
                    {
                        "mode": "once",
                        "agent_id": "spec_a",
                        "timer_id": peer_tid,
                        "label": "hijacked",
                        "due_at_ns": 4_100_000_000_000_000_000,
                    },
                )
            )
        with pytest.raises(PolicyDeniedError):
            rt.timer_scheduler.create_timer(
                ScheduleTimerInput(
                    agent_id="spec_a",
                    kind="once",
                    label="direct-hijack",
                    actor_id="agent:spec_a",
                    due_at_ns=4_100_000_000_000_000_000,
                    timer_id=peer_tid,
                )
            )
        with rt.state.begin_read() as ro:
            unchanged = ro.scheduler.get_timer(peer_tid)
        assert unchanged is not None
        assert unchanged.agent_id == "spec_b" and unchanged.label == "peer-keep"
    finally:
        rt.state.close()
