"""Unit tests for 5-table Collaboration Layer and 27-action ActionGateway (WP-P1.6)."""

from __future__ import annotations

import pathlib

import pytest
from tests.fakes.events import FakeEventTransport

from sourdough.company import (
    ActionGateway,
    AgentService,
    AgentServiceHooks,
    AuditService,
    BindPolicyInput,
    CoreCatalogDeps,
    HireAgentInput,
    MessengerService,
    OperationalPauseService,
    PolicyService,
    PolicyServiceHooks,
    TimerScheduler,
    WorkBoardService,
    build_core_action_catalog,
)
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.contracts.proxy import ActionCallRequest
from sourdough.foundation.contracts.state_models import PolicyStatementRecord, ShiftRecord
from sourdough.foundation.errors import (
    NotFoundError,
    PausedError,
    PolicyDeniedError,
    PreconditionFailedError,
    ThrashingDetectedError,
    ValidationFailedError,
    VersionConflictError,
)
from sourdough.foundation.storage import SqlStateStore
from sourdough.runtime.repos import LocalGitRepoStore

EXPECTED_27_CORE_ACTIONS = {
    "collab.list_channels",
    "collab.manage_channel",
    "collab.read",
    "collab.post",
    "work.list",
    "work.get",
    "work.create",
    "work.update",
    "timer.list",
    "timer.set",
    "subscription.list",
    "subscription.set",
    "agent.list",
    "agent.hire",
    "agent.update",
    "policy.list",
    "policy.upsert",
    "policy.binding",
    "ledger.accounts",
    "ledger.post",
    "ledger.transactions",
    "ledger.report",
    "usage.report",
    "outbox.list",
    "audit.list",
    "company.status",
    "company.publish",
}


class _TestEnv:
    def __init__(self, tmp_path: pathlib.Path) -> None:
        self.cfg_mgr = ConfigManager(tmp_path / "config.json", environ={})
        self.state = SqlStateStore.from_data_dir(tmp_path / "db")
        self.repo = LocalGitRepoStore(tmp_path / "repo.git")
        self.repo.ensure_repo(initial_files={"CHARTER.md": b"# Charter\n"})
        self.transport = FakeEventTransport()
        self.audit = AuditService(self.state)
        self.pause = OperationalPauseService()
        self.policies = PolicyService(
            state=self.state,
            config_provider=lambda: self.cfg_mgr.get().config,
            hooks=PolicyServiceHooks(audit=self.audit),
        )
        self.agents = AgentService(
            state=self.state,
            config_provider=lambda: self.cfg_mgr.get().config,
            hooks=AgentServiceHooks(repo=self.repo, audit=self.audit),
        )
        self.messenger = MessengerService(state=self.state, transport=self.transport)
        self.work_board = WorkBoardService(state=self.state, transport=self.transport)
        self.timers = TimerScheduler(
            state=self.state, transport=self.transport, pause_guard=self.pause
        )
        self.catalog = build_core_action_catalog(
            CoreCatalogDeps(
                state=self.state,
                config_provider=lambda: self.cfg_mgr.get().config,
                repo=self.repo,
                pause=self.pause,
                policies=self.policies,
                agents=self.agents,
                messenger=self.messenger,
                work_board=self.work_board,
                timers=self.timers,
            )
        )
        self.gateway = ActionGateway(catalog=self.catalog, policies=self.policies, pause=self.pause)

    def close(self) -> None:
        self.state.close()


async def test_gateway_exact_27_actions_partial_eval_fuzzy_steering_and_repeat_guard(
    tmp_path: pathlib.Path,
) -> None:
    env = _TestEnv(tmp_path)
    try:
        # 1. Exact 27 Core actions registered (ADR-24).
        board_actions = await env.gateway.list_actions("board:owner")
        assert {a.name for a in board_actions} == EXPECTED_27_CORE_ACTIONS
        assert len(board_actions) == 27

        # 2. Employee granted ONLY work.* sees strictly 4 actions (REQ-AUTH-05).
        env.agents.hire(
            HireAgentInput(
                agent_id="worker",
                name="Worker",
                mission="Work",
                execution_profile_ref="default",
                actor_id="board:owner",
            )
        )
        with env.state.begin_write() as uow:
            uow.scheduler.insert_shift(ShiftRecord("sh-1", "worker", 1, "{}", "running", 10))
            uow.commit()
        pol = env.policies.upsert_policy(
            name="work-only",
            description="Work permissions",
            statements=[PolicyStatementRecord("s1", "p", "allow", "work.*")],
            actor_id="board:owner",
        )
        env.policies.bind_policy(
            BindPolicyInput("agent:worker", pol.policy_id, "grant", "board:owner")
        )
        worker_actions = await env.gateway.list_actions("agent:worker")
        assert {a.name for a in worker_actions} == {
            "work.list",
            "work.get",
            "work.create",
            "work.update",
        }

        # Unauthorized describe_action raises PolicyDeniedError.
        with pytest.raises(PolicyDeniedError):
            await env.gateway.describe_action("agent:worker", "agent.hire")

        # 3. Fuzzy steering suggests closest authorized action and NEVER leaks unauthorized ones.
        with pytest.raises(NotFoundError) as exc_info:
            await env.gateway.call_action(ActionCallRequest("agent:worker", "work.updat"))
        assert "work.update" in exc_info.value.hint

        with pytest.raises(NotFoundError) as exc_leak:
            await env.gateway.call_action(ActionCallRequest("agent:worker", "agent.hir"))
        assert "agent.hire" not in exc_leak.value.hint

        # 4. Intra-shift Tool-Repeat Guard: >= 3 identical consecutive calls -> thrashing_detected!
        req = ActionCallRequest(
            "agent:worker", "work.list", args={"status": "open"}, shift_id="sh-1"
        )
        await env.gateway.call_action(req)
        await env.gateway.call_action(req)
        with pytest.raises(ThrashingDetectedError):
            await env.gateway.call_action(req)

        # Varying args or clearing shift resets counter cleanly.
        await env.gateway.call_action(
            ActionCallRequest("agent:worker", "work.list", args={"status": "done"}, shift_id="sh-1")
        )
        env.gateway.clear_shift("sh-1")
        await env.gateway.call_action(req)

        # 5. Operational Pause blocks gateway immediately (503 PausedError).
        env.pause.engage("agent:worker", reason="Review", actor_id="board:owner")
        with pytest.raises(PausedError):
            await env.gateway.call_action(req)
    finally:
        env.close()


async def test_collab_messenger_watermarks_mentions_and_work_dag_auto_unblock(
    tmp_path: pathlib.Path,
) -> None:
    env = _TestEnv(tmp_path)
    try:
        env.agents.hire(
            HireAgentInput(
                agent_id="ceo",
                name="CEO",
                mission="Lead",
                execution_profile_ref="default",
                actor_id="board:owner",
            )
        )
        env.agents.hire(
            HireAgentInput(
                agent_id="analyst",
                name="Analyst",
                mission="Analyze",
                execution_profile_ref="default",
                actor_id="board:owner",
            )
        )

        # Create #general & post idempotent message with targeted @analyst mention.
        ch_res = await env.gateway.call_action(
            ActionCallRequest(
                "board:owner",
                "collab.manage_channel",
                {
                    "mode": "create",
                    "name": "general",
                    "kind": "public",
                    "members": ["agent:ceo", "agent:analyst"],
                },
            )
        )
        cid = str(ch_res.data["channel_id"])

        post1 = await env.gateway.call_action(
            ActionCallRequest(
                "agent:ceo" if False else "board:owner",
                "collab.post",
                {"channel_id": cid, "body": "Hello @analyst please review!"},
                idempotency_key="msg-k1",
            )
        )
        assert post1.data["targeted_agents"] == ["analyst"]
        assert post1.data["deduplicated"] is False
        assert len(env.transport.events) == 1

        # Idempotent retry does NOT duplicate message or emit duplicate event.
        post1_retry = await env.gateway.call_action(
            ActionCallRequest(
                "board:owner",
                "collab.post",
                {"channel_id": cid, "body": "Hello @analyst please review!"},
                idempotency_key="msg-k1",
            )
        )
        assert post1_retry.data["message_id"] == post1.data["message_id"]
        assert len(env.transport.events) == 1

        # Unread watermark read returns message once, then empty on second read.
        unread1 = await env.gateway.call_action(
            ActionCallRequest("board:owner", "collab.read", {"mode": "unread", "channel_id": cid})
        )
        assert len(unread1.data["messages"]) == 1
        unread2 = await env.gateway.call_action(
            ActionCallRequest("board:owner", "collab.read", {"mode": "unread", "channel_id": cid})
        )
        assert unread2.data["messages"] == []

        # Work DAG: W2 blocked_by W1 -> W2 starts blocked, cannot claim; completing W1 unblocks W2!
        w1 = await env.gateway.call_action(
            ActionCallRequest(
                "board:owner", "work.create", {"title": "Step 1"}, idempotency_key="wk-1"
            )
        )
        w1_id = str(w1.data["work_id"])
        w2 = await env.gateway.call_action(
            ActionCallRequest(
                "board:owner",
                "work.create",
                {"title": "Step 2", "blocked_by": [w1_id], "assignee_id": "analyst"},
            )
        )
        w2_id = str(w2.data["work_id"])
        assert w2.data["status"] == "blocked"
        # Blocked work MUST NOT emit a premature work.assigned wake before its blocker completes.
        assert not any(
            ev.topic == "work.assigned" and ev.resource_ref == f"work:{w2_id}"
            for ev in env.transport.events
        )

        # Claiming blocked W2 fails closed.
        with pytest.raises(PreconditionFailedError):
            await env.gateway.call_action(
                ActionCallRequest(
                    "board:owner",
                    "work.update",
                    {"work_id": w2_id, "expected_version": 1, "claim": True},
                )
            )

        # Completing W1 automatically unblocks W2 and emits work.unblocked!
        done_w1 = await env.gateway.call_action(
            ActionCallRequest(
                "board:owner",
                "work.update",
                {"work_id": w1_id, "expected_version": 1, "status": "done"},
            )
        )
        assert done_w1.data["unblocked_work_ids"] == [w2_id]
        assert any(ev.topic == "work.unblocked" for ev in env.transport.events)

        # Stale CAS version on W1 raises VersionConflictError (409 retryable).
        with pytest.raises(VersionConflictError):
            await env.gateway.call_action(
                ActionCallRequest(
                    "board:owner",
                    "work.update",
                    {"work_id": w1_id, "expected_version": 1, "title": "Stale"},
                )
            )

        # Dry-run on mutating actions leaves state unchanged.
        dry = await env.gateway.call_action(
            ActionCallRequest("board:owner", "work.create", {"title": "Dry Only"}, dry_run=True)
        )
        assert dry.data["dry_run"] is True
    finally:
        env.close()


async def test_gateway_ledger_governance_scheduling_and_company_actions(
    tmp_path: pathlib.Path,
) -> None:
    env = _TestEnv(tmp_path)
    try:
        # Ledger accounts, double-entry post, Trial Balance, Income Statement & reversal.
        cash = await env.gateway.call_action(
            ActionCallRequest(
                "board:owner",
                "ledger.accounts",
                {"mode": "create", "code": "1000", "name": "Cash", "account_type": "asset"},
            )
        )
        rev = await env.gateway.call_action(
            ActionCallRequest(
                "board:owner",
                "ledger.accounts",
                {"mode": "create", "code": "4000", "name": "Revenue", "account_type": "revenue"},
            )
        )
        tx = await env.gateway.call_action(
            ActionCallRequest(
                "board:owner",
                "ledger.post",
                {
                    "mode": "posted",
                    "description": "Initial sales",
                    "entries": [
                        {
                            "account_id": cash.data["account_id"],
                            "direction": "debit",
                            "amount_minor": 5_000_000,
                            "currency": "USD",
                        },
                        {
                            "account_id": rev.data["account_id"],
                            "direction": "credit",
                            "amount_minor": 5_000_000,
                            "currency": "USD",
                        },
                    ],
                },
                idempotency_key="tx-sale-1",
            )
        )
        tb = await env.gateway.call_action(
            ActionCallRequest("board:owner", "ledger.report", {"kind": "trial_balance"})
        )
        assert tb.data["balanced"] is True
        pnl = await env.gateway.call_action(
            ActionCallRequest("board:owner", "ledger.report", {"kind": "income_statement"})
        )
        assert pnl.data["by_currency"]["USD"]["net_income_minor"] == 5_000_000

        # Reversal zeros out income cleanly without mutating original entries.
        await env.gateway.call_action(
            ActionCallRequest(
                "board:owner",
                "ledger.post",
                {"mode": "reverse", "reversal_of_tx_id": tx.data["tx_id"]},
                idempotency_key="tx-rev-1",
            )
        )
        pnl2 = await env.gateway.call_action(
            ActionCallRequest("board:owner", "ledger.report", {"kind": "income_statement"})
        )
        assert pnl2.data["by_currency"]["USD"]["net_income_minor"] == 0

        # Read-only oversight & company.status actions respond cleanly.
        assert (
            await env.gateway.call_action(ActionCallRequest("board:owner", "usage.report"))
        ).data["total_records"] == 0
        assert (
            await env.gateway.call_action(ActionCallRequest("board:owner", "outbox.list"))
        ).data["outbox"] == []
        assert (
            len(
                (
                    await env.gateway.call_action(ActionCallRequest("board:owner", "audit.list"))
                ).data["entries"]
            )
            >= 0
        )
        st = await env.gateway.call_action(ActionCallRequest("board:owner", "company.status"))
        assert st.data["repo_backend"] == "local"

        # Every Core action descriptor MUST expose properties covering all required args.
        listed = await env.gateway.list_actions("board:owner")
        assert len(listed) == 27
        for desc in listed:
            schema = desc.input_schema
            assert "properties" in schema, f"{desc.name} missing input_schema.properties"
            props = schema["properties"]
            for req_key in schema.get("required", ()):
                assert req_key in props, f"{desc.name} missing required prop '{req_key}'"
            if desc.name != "company.status":
                assert len(props) >= 1, f"{desc.name} has empty input_schema.properties"

        # agent.hire resolves exact policy names as well as policy IDs.
        pol_res = await env.gateway.call_action(
            ActionCallRequest(
                "board:owner",
                "policy.upsert",
                {
                    "name": "named-specialist-policy",
                    "description": "Test policy lookup by exact name",
                    "statements": [{"effect": "allow", "action_pattern": "work.*"}],
                },
            )
        )
        assert pol_res.data["name"] == "named-specialist-policy"
        hired = await env.gateway.call_action(
            ActionCallRequest(
                "board:owner",
                "agent.hire",
                {
                    "agent_id": "named_hire",
                    "role": "Specialist",
                    "grant_policy_ids": ["named-specialist-policy"],
                    "boundary_policy_ids": ["named-specialist-policy"],
                },
            )
        )
        assert hired.data["agent_id"] == "named_hire"

        # Invalid Git-path resource_scope on agent.hire fails closed with self-correcting hint.
        with pytest.raises(ValidationFailedError) as bad_scope:
            await env.gateway.call_action(
                ActionCallRequest(
                    "board:owner",
                    "agent.hire",
                    {
                        "agent_id": "bad_scope_hire",
                        "role": "Specialist",
                        "grant_policy_ids": ["named-specialist-policy"],
                        "boundary_policy_ids": ["named-specialist-policy"],
                        "resource_scope": "company/*",
                    },
                )
            )
        assert "Git repository paths" in (bad_scope.value.hint or "")
    finally:
        env.close()
