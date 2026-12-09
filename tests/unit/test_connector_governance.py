"""Wave 1 tests for REQ-CONN-05 (Governance, Finance Isolation, Protected Paths) & REQ-CONN-07."""

from __future__ import annotations

import json
import pathlib
import re
import time

import pytest
from starlette.testclient import TestClient
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.agent.consolidation import ConsolidationPlanner
from sourdough.agent.state_dir import render_layer1_system_md
from sourdough.company import BootstrapDeps, BootstrapRequest, load_template_bundle, run_bootstrap
from sourdough.company.handlers.work_models import WorkRecordOutcomeArgs
from sourdough.company.ledger.service import LedgerLegInput, ManualTransactionInput
from sourdough.foundation.contracts.execution import (
    ConsolidationFeedbackInput,
    ShiftExecutionInput,
)
from sourdough.foundation.contracts.repos import PublishRequest
from sourdough.foundation.contracts.sandbox import RepoMountSpec, SandboxPolicy
from sourdough.foundation.errors import PolicyDeniedError, ValidationFailedError
from sourdough.runtime.repos.local_git import LocalGitRepoStore
from sourdough.server import build_control_plane


@pytest.mark.asyncio
async def test_three_layer_sandbox_to_finance_ledger_isolation(tmp_path: pathlib.Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        spec, files = load_template_bundle(
            pathlib.Path(__file__).resolve().parents[2] / "templates" / "founding"
        )
        await run_bootstrap(
            BootstrapDeps(
                state=rt.state,
                repo=rt.repo,
                policies=rt.policies,
                agents=rt.agents,
                work_board=rt.work_board,
                timers=rt.timer_scheduler,
                audit=rt.audit,
            ),
            BootstrapRequest(template_spec=spec, repo_files=files, actor_id="board:owner"),
        )
        admin = TestClient(rt.server.admin_app)
        assert (
            admin.post(
                "/v1/admin/connectors",
                json={
                    "name": "sandbox_service",
                    "adapter_type": "http_webhook",
                    "ledger_authority": "none",
                    "target_binding": {"account_label": "sandbox-svc", "resource_scopes": []},
                    "auth_kind": "none",
                    "inbound_mode": "none",
                    "config": {"health_url": "http://127.0.0.1:19999/health"},
                    "call_policy": {
                        "allowed_hosts": ["127.0.0.1"],
                        "allow_http": True,
                        "allow_private_ips": True,
                    },
                },
            ).status_code
            == 201
        )
        assert (
            admin.post(
                "/v1/admin/connectors",
                json={
                    "name": "stripe_live",
                    "adapter_type": "http_webhook",
                    "ledger_authority": "authoritative",
                    "target_binding": {"account_label": "stripe-prod", "resource_scopes": []},
                    "override_readiness_gate": True,
                    "override_reason": "Test fixture verifying authoritative-connector guardrails",
                    "auth_kind": "none",
                    "inbound_mode": "none",
                    "config": {"health_url": "https://api.stripe.com/health"},
                    "call_policy": {"allowed_hosts": ["api.stripe.com"]},
                },
            ).status_code
            == 201
        )

        # Layer 2: post_external_settlement rejects sandbox connector fail-closed
        payload = {
            "idempotency_key": "k1",
            "external_ref": "fill-paper-01",
            "kind": "fee",
            "currency": "USD",
            "minor_exponent": 6,
            "amount_minor": 500_000,
            "settled_at_ns": time.time_ns(),
            "summary": "Paper trade fee",
        }
        with pytest.raises(PolicyDeniedError, match="non_authoritative_connector_ledger_denied"):
            rt.ledger.post_external_settlement("sandbox_service", payload, actor_id="agent:finance")

        # Layer 3: post_manual_transaction rejects sandbox source_ref & ext: idempotency_key
        accts = {a["code"]: a["account_id"] for a in rt.ledger.list_account_balances()}
        legs = [
            LedgerLegInput(accts["expense:external:fees"], "debit", 100_000, "USD"),
            LedgerLegInput(accts["asset:cash:operating"], "credit", 100_000, "USD"),
        ]
        with pytest.raises(PolicyDeniedError, match="non_authoritative_connector_ledger_denied"):
            rt.ledger.post_manual_transaction(
                ManualTransactionInput(
                    status="posted",
                    idempotency_key="manual-1",
                    description="Paper PnL leak attempt",
                    actor_id="agent:finance",
                    source_ref="sandbox_service:fill-1",
                    entries=legs,
                )
            )

        # Live connector settlement succeeds cleanly
        tx = rt.ledger.post_external_settlement("stripe_live", payload, actor_id="agent:finance")
        assert tx.status == "posted"
    finally:
        rt.state.close()


def test_protected_paths_json_blocks_peer_collusion_and_allows_board(
    tmp_path: pathlib.Path,
) -> None:
    bare = tmp_path / "company.git"
    store = LocalGitRepoStore(bare)
    store.ensure_repo(
        initial_files={
            "CHARTER.md": b"# Charter\n",
            ".sourdough/protected_paths.json": json.dumps(
                {"board_only_merge": ["CHARTER.md", ".sourdough/**", "company/engine/**"]}
            ).encode("utf-8"),
            "company/engine/runner.py": b"print('v1')\n",
        }
    )

    # Create a work/ceo/tamper branch modifying company/engine/runner.py
    import subprocess

    wt = tmp_path / "wt"
    git_env = {
        "GIT_TERMINAL_PROMPT": "0",
        "SOURDOUGH_BYPASS_HOOK": "1",
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
    }
    subprocess.run(
        ["git", "clone", str(bare), str(wt)], check=True, capture_output=True, timeout=30
    )
    subprocess.run(
        ["git", "checkout", "-b", "work/ceo/tamper-engine"],
        cwd=wt,
        check=True,
        capture_output=True,
        timeout=30,
    )
    (wt / "company/engine/runner.py").write_text("print('tampered')\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=wt, check=True, capture_output=True, timeout=30)
    subprocess.run(
        ["git", "-c", "user.name=ceo", "-c", "user.email=ceo@local", "commit", "-m", "tamper"],
        cwd=wt,
        check=True,
        capture_output=True,
        timeout=30,
    )
    subprocess.run(
        ["git", "push", "origin", "work/ceo/tamper-engine"],
        cwd=wt,
        check=True,
        capture_output=True,
        timeout=30,
        env=git_env,
    )

    # Peer reviewer (different agent!) attempting to merge protected path MUST be denied (403)
    with pytest.raises(PolicyDeniedError, match="Board-only protected paths"):
        store.publish_change(
            PublishRequest(
                branch="work/ceo/tamper-engine",
                mode="merge",
                actor_id="agent:reviewer",
                is_board_actor=False,
            )
        )

    # Board actor CAN merge cleanly!
    merged = store.publish_change(
        PublishRequest(
            branch="work/ceo/tamper-engine",
            mode="merge",
            actor_id="board:owner",
            is_board_actor=True,
        )
    )
    assert merged.status == "merged"

    # Malformed .sourdough/protected_paths.json fails closed for non-Board merges!
    bare_bad = tmp_path / "bad.git"
    bad_store = LocalGitRepoStore(bare_bad)
    bad_store.ensure_repo(
        initial_files={
            "CHARTER.md": b"# Charter\n",
            ".sourdough/protected_paths.json": b"{invalid json",
            "company/note.md": b"ok\n",
        }
    )
    wt2 = tmp_path / "wt2"
    subprocess.run(
        ["git", "clone", str(bare_bad), str(wt2)], check=True, capture_output=True, timeout=30
    )
    subprocess.run(
        ["git", "checkout", "-b", "work/ceo/note"],
        cwd=wt2,
        check=True,
        capture_output=True,
        timeout=30,
    )
    (wt2 / "company/note.md").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=wt2, check=True, capture_output=True, timeout=30)
    subprocess.run(
        ["git", "-c", "user.name=ceo", "-c", "user.email=ceo@local", "commit", "-m", "edit"],
        cwd=wt2,
        check=True,
        capture_output=True,
        timeout=30,
    )
    subprocess.run(
        ["git", "push", "origin", "work/ceo/note"],
        cwd=wt2,
        check=True,
        capture_output=True,
        timeout=30,
        env=git_env,
    )
    with pytest.raises(ValidationFailedError, match="Malformed"):
        bad_store.publish_change(
            PublishRequest(
                branch="work/ceo/note",
                mode="merge",
                actor_id="agent:reviewer",
                is_board_actor=False,
            )
        )


def test_req_conn_07_outcome_cheatsheet_consolidation_cursor_and_founding_parity(
    tmp_path: pathlib.Path,
) -> None:
    # 1. state_dir.py cheat-sheet matches WorkRecordOutcomeArgs fields ('verdict', 'summary')
    assert "verdict" in WorkRecordOutcomeArgs.model_fields
    assert "summary" in WorkRecordOutcomeArgs.model_fields
    rendered = render_layer1_system_md(
        ShiftExecutionInput(
            instance_id="test-co",
            shift_id="sh-1",
            agent_id="ceo",
            name="Kai",
            role="Executive Lead",
            mission="Lead",
            fencing_token=1,
            adapter="acp",
            provider="codex",
            model="gpt-6-luna",
            reasoning_effort="low",
            sandbox_image="sourdough-sandbox:test",
            sandbox_policy=SandboxPolicy(),
            gateway_url="http://127.0.0.1:8000",
            shift_token="tok",
            triggers=(),
            session_scope="work:w1",
            repo_mount=RepoMountSpec(
                proxy_url="http://127.0.0.1:8000/repo.git", agent_dir="agents/ceo"
            ),
            authorized_actions=("work.record_outcome",),
        )
    ).decode("utf-8")
    assert "`work.record_outcome`: `{work_id, verdict:" in rendered
    assert "outcome_status" not in rendered
    assert "outcome_summary" not in rendered

    # 2. ConsolidationPlanner tracks monotonic audit_denied_ns so $0 idle skip works after denials
    planner = ConsolidationPlanner(tmp_path)
    denial = ConsolidationFeedbackInput(
        entry_id=0,
        source_kind="audit_denied",
        work_id="",
        summary="Policy denied connector.live.call",
        body="reason=company_guardrail_effect_denied",
        created_at_ns=1_000_000,
    )
    plan1 = planner.plan("ceo", (), recent_feedback=(denial,))
    assert plan1.should_run is True
    assert plan1.newest_audit_denied_ns == 1_000_000

    planner.advance_cursor(
        "ceo",
        None,
        updated_at_ns=2_000_000,
        audit_denied_ns=plan1.newest_audit_denied_ns,
    )
    plan2 = planner.plan("ceo", (), recent_feedback=(denial,))
    assert plan2.should_run is False  # $0 idle skip preserved!

    # A strictly newer denial triggers consolidation again
    denial2 = ConsolidationFeedbackInput(
        entry_id=0,
        source_kind="audit_denied",
        work_id="",
        summary="Policy denied connector.live.call",
        body="reason=explicit_deny",
        created_at_ns=3_000_000,
    )
    plan3 = planner.plan("ceo", (), recent_feedback=(denial, denial2))
    assert plan3.should_run is True
    assert plan3.newest_audit_denied_ns == 3_000_000

    # 3. FoundingWizard.tsx policy names & empty initial timers match templates/founding/team.yaml
    repo_root = pathlib.Path(__file__).resolve().parents[2]
    team_yaml = json.loads((repo_root / "templates" / "founding" / "team.yaml").read_text("utf-8"))
    wizard_tsx = (
        repo_root / "apps" / "client" / "src" / "components" / "FoundingWizard.tsx"
    ).read_text("utf-8")
    expected_policies = [p["name"] for p in team_yaml["policies"]]
    found_policies = re.findall(r'name:\s*"([a-z0-9-]+)"', wizard_tsx)
    assert found_policies == expected_policies
    assert 'resource_filter: "agent:ceo"' in wizard_tsx
    assert "daily-operating-review" not in wizard_tsx
    assert "daily-reconciliation" not in wizard_tsx
