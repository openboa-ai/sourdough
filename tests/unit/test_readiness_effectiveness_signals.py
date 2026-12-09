"""Tests for operational_signals (#22), Company Readiness L1-L5, Effectiveness v2 & RSI signals."""

from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig
from starlette.testclient import TestClient
from tests.fakes.events import FakeEventTransport
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.company import (
    BootstrapDeps,
    BootstrapRequest,
    CompanyDispatcher,
    DispatcherHooks,
    HealthWatchdog,
    HireAgentInput,
    ReadinessService,
    ReadinessServiceHooks,
    RegisterConnectorInput,
    SignalService,
    SignalServiceHooks,
    WatchdogConfig,
    load_template_bundle,
    run_bootstrap,
)
from sourdough.company.intelligence.effectiveness import COMPANY_INTENTS
from sourdough.company.intelligence.readiness import compute_maturity_summaries
from sourdough.company.intelligence.readiness_probes import (
    PILLAR_SPECS,
    CheckStatus,
    ReadinessCheckResult,
)
from sourdough.company.intelligence.signal_classifier import (
    ClassifiedShiftSignal,
    is_anomalous_shift,
    sanitize_classified_signal,
)
from sourdough.company.mission_budgets import persist_budget_pressure_signal
from sourdough.company.scorecard import compute_scorecard
from sourdough.company.work import AddWorkEntryInput, CreateWorkInput
from sourdough.foundation.contracts.execution import ShiftExecutionInput, ShiftExecutionResult
from sourdough.foundation.contracts.proxy import ActionCallRequest
from sourdough.foundation.contracts.repos import RepoWriteRequest
from sourdough.foundation.contracts.state_models import (
    AuditLogRecord,
    InboxItemRecord,
    OperationalSignalRecord,
    ShiftRecord,
    ShiftStatus,
    UsageRecord,
    WorkEntryRecord,
    WorkRelationRecord,
)
from sourdough.foundation.errors import (
    NotFoundError,
    PolicyDeniedError,
    PreconditionFailedError,
    ValidationFailedError,
)
from sourdough.foundation.storage import CORE_METADATA, SqlStateStore
from sourdough.server import ControlPlaneRuntime, build_control_plane

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
_ALEMBIC_DIR = _REPO_ROOT / "src" / "sourdough" / "foundation" / "storage" / "alembic"
_DAY_NS = 24 * 60 * 60 * 1_000_000_000


@dataclass
class _FixedClock:
    current_ns: int = 1_700_000_000_000_000_000

    def now_ns(self) -> int:
        return self.current_ns

    def advance_seconds(self, seconds: float) -> None:
        self.current_ns += int(seconds * 1_000_000_000)


class _SpyReadinessGrader:
    def __init__(self, *, should_fail: bool = False) -> None:
        self.should_fail = should_fail
        self.calls: list[dict[str, Any]] = []

    def grade(
        self,
        *,
        checks: Sequence[ReadinessCheckResult],
        context: Mapping[str, Any],
        prior_report: Mapping[str, Any] | None,
    ) -> Mapping[str, tuple[CheckStatus, str]]:
        self.calls.append(
            {
                "check_ids": [c.check_id for c in checks],
                "context": dict(context),
                "prior_report": dict(prior_report) if prior_report is not None else None,
            }
        )
        if self.should_fail:
            raise RuntimeError("semantic grader unavailable")
        return {
            c.check_id: ("passed", f"Grounded review passed (prior={prior_report is not None}).")
            for c in checks
        }


class _SpyShiftClassifier:
    def __init__(self, *, should_fail: bool = False) -> None:
        self.should_fail = should_fail
        self.bundles: list[dict[str, Any]] = []

    def classify(self, scrubbed_bundle: Mapping[str, Any]) -> Sequence[ClassifiedShiftSignal]:
        self.bundles.append(dict(scrubbed_bundle))
        if self.should_fail:
            raise RuntimeError("classifier failure")
        return ()


async def _bootstrap_runtime(tmp_path: pathlib.Path) -> ControlPlaneRuntime:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    spec, files = load_template_bundle(_REPO_ROOT / "templates" / "founding")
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
    return rt


def _commit_repo_file(rt: ControlPlaneRuntime, path: str, content: str) -> None:
    rt.repo.write_file(
        RepoWriteRequest(
            branch=rt.config_manager.get().config.repo.default_branch,
            path=path,
            content=content.encode(),
            message=f"Update {path}",
            author_name="Board",
            author_email="board@sourdough.local",
        )
    )


async def _elevate_company_to_level(rt: ControlPlaneRuntime, *, target: str) -> None:
    """Satisfy real SQLite, Git, and Config checks cleanly up to L4 or L5."""
    _commit_repo_file(
        rt,
        "CHARTER.md",
        "# Charter\nDeliver autonomous billing analytics pipeline with strict verification.\n",
    )
    _commit_repo_file(
        rt,
        ".sourdough/checks.json",
        json.dumps(
            {
                "schema_version": 1,
                "require_verification_for_merge": True,
                "checks": [{"name": "unit", "argv": ["pytest", "-q"], "timeout_seconds": 60}],
            }
        ),
    )
    _commit_repo_file(rt, "agents/ceo/AGENTS.md", "# CEO Desk Manual\nOwn company priorities.\n")
    _commit_repo_file(rt, "agents/ceo/MEMORY.md", "# CEO Institutional Memory\nLessons learned.\n")
    if len(rt.ledger.list_account_balances()) < 2:
        rt.ledger.create_account(code="1000-cash", name="Cash", account_type="asset")
        rt.ledger.create_account(code="5000-ops", name="Operations Expense", account_type="expense")
    await rt.work_board.create_item(
        CreateWorkInput(
            title="Verified baseline delivery",
            description="Complete baseline validation",
            created_by="board:owner",
            assignee_id="ceo",
            validation_spec_json=json.dumps(
                {"assertions": [{"kind": "ledger_invariant", "check": "trial_balance_zero"}]}
            ),
        )
    )
    cfg_patch: dict[str, Any] = {
        "budgets": {
            "enabled": True,
            "company_daily_usd_minor": 50_000_000,
            "company_daily_tokens": 2_000_000,
        },
        "llm": {
            "rate_cards": {
                "openai_codex:default": {
                    "input_per_1m_minor": 1_000_000,
                    "output_per_1m_minor": 3_000_000,
                    "cached_per_1m_minor": 250_000,
                }
            }
        },
    }
    rt.config_manager.patch(cfg_patch, base_hash=rt.config_manager.get().base_hash)
    if target == "L5":
        _commit_repo_file(
            rt,
            ".sourdough/oracles/baseline_oracle.json",
            json.dumps({"oracle": "baseline", "strict": True}),
        )


def _seed_shift(
    state: SqlStateStore,
    *,
    shift_id: str,
    agent_id: str = "ceo",
    work_id: str | None = None,
    status: ShiftStatus = "succeeded",
    started_at_ns: int,
    finished_at_ns: int | None = None,
    no_op: bool = False,
    error_code: str | None = None,
    session_scope: str = "work",
) -> None:
    with state.begin_write() as uow:
        uow.scheduler.insert_shift(
            ShiftRecord(
                shift_id=shift_id,
                agent_id=agent_id,
                fencing_token=1,
                execution_profile_snapshot_json="{}",
                status=status,
                started_at_ns=started_at_ns,
                finished_at_ns=finished_at_ns or (started_at_ns + 5_000_000_000),
                error_code=error_code,
                no_op=no_op,
                work_id=work_id,
                session_scope=session_scope,
            )
        )
        uow.commit()


def _seed_usage(
    state: SqlStateStore,
    *,
    usage_id: str,
    shift_id: str,
    recorded_at_ns: int,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int = 0,
    cost_minor: int = 0,
    request_count: int = 1,
    router_reason: str | None = None,
) -> None:
    with state.begin_write() as uow:
        uow.ledger.record_usage(
            UsageRecord(
                usage_id=usage_id,
                agent_id="ceo",
                shift_id=shift_id,
                provider="openai_codex",
                model="default",
                billing_mode="api_usage",
                request_count=request_count,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_tokens=cached_tokens,
                cost_minor=cost_minor,
                currency="USD",
                minor_exponent=6,
                recorded_at_ns=recorded_at_ns,
                router_reason=router_reason,
            )
        )
        uow.commit()


# ---------------------------------------------------------------------------
# 1. Core Table #22 (operational_signals), Alembic 0011 & SqlSignalStore
# ---------------------------------------------------------------------------


def test_alembic_0011_operational_signals_upgrade_downgrade_and_partial_unique_index(
    tmp_path: pathlib.Path,
) -> None:
    assert len(CORE_METADATA.tables) == 22
    assert "operational_signals" in CORE_METADATA.tables

    mig_path = _ALEMBIC_DIR / "versions" / "0011_operational_signals.py"
    mig_text = mig_path.read_text(encoding="utf-8")
    assert 'revision = "0011_operational_signals"' in mig_text
    assert len("0011_operational_signals") <= 32
    assert 'down_revision = "0010_approvals_and_validation"' in mig_text

    db_path = tmp_path / "mig0011.sqlite"
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(_ALEMBIC_DIR))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    command.upgrade(cfg, "head")
    eng = sa.create_engine(f"sqlite:///{db_path}")
    try:
        assert "operational_signals" in sa.inspect(eng).get_table_names()
        command.downgrade(cfg, "0010_approvals_and_validation")
        assert "operational_signals" not in sa.inspect(eng).get_table_names()
        command.upgrade(cfg, "head")
        assert "operational_signals" in sa.inspect(eng).get_table_names()

        with eng.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO operational_signals "
                    "(signal_id, category, severity, dedupe_key, resource_ref, status, "
                    "summary, details_json, detected_at_ns, updated_at_ns) "
                    "VALUES ('s1', 'alert', 'warning', 'dup:key', 'r1', 'open', 'a', '{}', 1, 1)"
                )
            )
            with pytest.raises(sa.exc.IntegrityError):
                conn.execute(
                    sa.text(
                        "INSERT INTO operational_signals "
                        "(signal_id, category, severity, dedupe_key, resource_ref, status, "
                        "summary, details_json, detected_at_ns, updated_at_ns) "
                        "VALUES ('s2', 'alert', 'danger', 'dup:key', 'r1', "
                        "'acked', 'b', '{}', 2, 2)"
                    )
                )
            conn.execute(
                sa.text(
                    "UPDATE operational_signals SET status='resolved', resolved_at_ns=3 "
                    "WHERE signal_id='s1'"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO operational_signals "
                    "(signal_id, category, severity, dedupe_key, resource_ref, status, "
                    "summary, details_json, detected_at_ns, updated_at_ns) "
                    "VALUES ('s3', 'alert', 'warning', 'dup:key', 'r1', 'open', 'c', '{}', 4, 4)"
                )
            )
    finally:
        eng.dispose()


def test_sql_signal_store_upsert_ack_resolve_and_filters(tmp_path: pathlib.Path) -> None:
    store = SqlStateStore.from_data_dir(tmp_path / "db")
    try:
        rec1 = OperationalSignalRecord(
            signal_id="sig-1",
            category="alert",
            severity="warning",
            dedupe_key="alert:db:lag",
            resource_ref="agent:ceo",
            status="open",
            summary="Initial warning",
            details_json='{"count":1}',
            detected_at_ns=100,
            updated_at_ns=100,
        )
        with store.begin_write() as uow:
            saved, created = uow.signals.upsert_active(rec1)
            assert created is True
            assert saved.signal_id == "sig-1"
            acked = uow.signals.ack("sig-1", acked_by="board:owner", now_ns=150)
            assert acked.status == "acked"
            assert acked.acked_by == "board:owner"
            acked_again = uow.signals.ack("sig-1", acked_by="board:other", now_ns=160)
            assert acked_again.acked_by == "board:owner"

            rec2 = OperationalSignalRecord(
                signal_id="sig-2",
                category="alert",
                severity="danger",
                dedupe_key="alert:db:lag",
                resource_ref="agent:ceo",
                status="open",
                summary="Escalated danger",
                details_json='{"count":2}',
                detected_at_ns=200,
                updated_at_ns=200,
            )
            merged, created2 = uow.signals.upsert_active(rec2)
            assert created2 is False
            assert merged.signal_id == "sig-1"
            assert merged.status == "acked"
            assert merged.severity == "danger"
            assert merged.detected_at_ns == 100
            assert merged.updated_at_ns == 200
            assert merged.acked_by == "board:owner"

            resolved = uow.signals.resolve("sig-1", resolved_by="board:owner", now_ns=300)
            assert resolved.status == "resolved"
            assert resolved.resolved_at_ns == 300
            assert (
                uow.signals.resolve("sig-1", resolved_by="board:owner", now_ns=350).resolved_at_ns
                == 300
            )
            with pytest.raises(PreconditionFailedError):
                uow.signals.ack("sig-1", acked_by="board:owner", now_ns=360)
            with pytest.raises(NotFoundError):
                uow.signals.ack("sig-missing", acked_by="board:owner", now_ns=360)
            with pytest.raises(NotFoundError):
                uow.signals.resolve("sig-missing", resolved_by="board:owner", now_ns=360)

            fresh, created3 = uow.signals.upsert_active(rec2)
            assert created3 is True
            assert fresh.signal_id == "sig-2"
            uow.commit()

        with store.begin_read() as ro:
            assert ro.signals.get("sig-2") is not None
            assert ro.signals.get_active_by_dedupe_key("alert:db:lag") is not None
            open_only = ro.signals.list(
                status="open", category="alert", severity="danger", resource_ref="agent:ceo"
            )
            assert [r.signal_id for r in open_only] == ["sig-2"]
            assert len(ro.signals.list(since_ns=150, limit=10)) == 1
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Acceptance Oracle #3: Company Readiness Engine & L5 Live-Connector Gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_readiness_eight_pillars_strict_gated_progression_and_custom_criteria(
    tmp_path: pathlib.Path,
) -> None:
    rt = await _bootstrap_runtime(tmp_path)
    try:
        assert rt.readiness is not None
        await _elevate_company_to_level(rt, target="L4")
        rep_l4 = rt.readiness.evaluate(include_custom=True, persist_report=False)
        assert [p.pillar_id for p in rep_l4.pillars] == [pid for pid, _ in PILLAR_SPECS]
        assert len(rep_l4.pillars) == 8
        assert [lv.level for lv in rep_l4.levels] == ["L1", "L2", "L3", "L4", "L5"]
        assert rep_l4.level == "L4"
        assert rep_l4.live_gate_ready is False
        assert rep_l4.coverage["status"] == "complete"
        assert rep_l4.coverage["reasons"] == []
        statuses = {c.status for c in rep_l4.checks}
        assert statuses == {"passed", "failed", "skipped"}
        assert sum(1 for c in rep_l4.checks if c.mode == "semantic") == 8

        # Custom Board criteria are scored strictly separately and never alter L1..L5.
        _commit_repo_file(
            rt,
            ".sourdough/readiness_criteria.json",
            json.dumps(
                {
                    "version": 1,
                    "criteria": [
                        {
                            "criterion_id": "board_runbook",
                            "title": "Incident runbook committed",
                            "kind": "repo_file_exists",
                            "path": "RUNBOOK.md",
                            "min_bytes": 10,
                        },
                        {
                            "criterion_id": "board_budget_on",
                            "title": "Budgets enabled",
                            "kind": "config_equals",
                            "path": "budgets.enabled",
                            "expected": True,
                        },
                        {
                            "criterion_id": "board_agents_min",
                            "title": "At least one active employee",
                            "kind": "state_metric",
                            "metric": "active_agents_gte",
                            "expected": 1,
                        },
                        {
                            "criterion_id": "board_sem",
                            "title": "Board semantic check",
                            "kind": "semantic_prompt",
                            "prompt": "Verify tone.",
                        },
                    ],
                }
            ),
        )
        await _elevate_company_to_level(rt, target="L5")
        rep_l5 = rt.readiness.evaluate(include_custom=True, persist_report=False)
        assert rep_l5.level == "L5"
        assert rep_l5.live_gate_ready is True
        assert all(c.status == "passed" for c in rep_l5.checks if c.mode == "deterministic")
        assert rep_l5.coverage["status"] == "complete"
        assert rep_l5.custom_summary.total == 4
        assert rep_l5.custom_summary.passed == 2
        assert rep_l5.custom_summary.failed == 1
        assert rep_l5.custom_summary.skipped == 1

        # A single failing L5 danger blocker prevents L5 even when score >= 0.80 (4/5).
        synth = [
            ReadinessCheckResult(
                "c1",
                "charter_authority",
                "L1",
                "company",
                "deterministic",
                "passed",
                "danger",
                "t",
                "d",
            ),
            ReadinessCheckResult(
                "c2",
                "charter_authority",
                "L2",
                "company",
                "deterministic",
                "passed",
                "danger",
                "t",
                "d",
            ),
            ReadinessCheckResult(
                "c3",
                "charter_authority",
                "L3",
                "company",
                "deterministic",
                "passed",
                "warning",
                "t",
                "d",
            ),
            ReadinessCheckResult(
                "c4",
                "charter_authority",
                "L4",
                "company",
                "deterministic",
                "passed",
                "warning",
                "t",
                "d",
            ),
            ReadinessCheckResult(
                "c5a",
                "charter_authority",
                "L5",
                "company",
                "deterministic",
                "passed",
                "danger",
                "t",
                "d",
            ),
            ReadinessCheckResult(
                "c5b",
                "charter_authority",
                "L5",
                "company",
                "deterministic",
                "passed",
                "danger",
                "t",
                "d",
            ),
            ReadinessCheckResult(
                "c5c",
                "charter_authority",
                "L5",
                "company",
                "deterministic",
                "passed",
                "danger",
                "t",
                "d",
            ),
            ReadinessCheckResult(
                "c5d",
                "charter_authority",
                "L5",
                "company",
                "deterministic",
                "passed",
                "warning",
                "t",
                "d",
            ),
            ReadinessCheckResult(
                "c5e",
                "charter_authority",
                "L5",
                "company",
                "deterministic",
                "failed",
                "danger",
                "t",
                "d",
            ),
        ]
        lvl, _, _, lv_summaries = compute_maturity_summaries(synth)
        assert lv_summaries[-1].score == 0.8
        assert lv_summaries[-1].danger_failures == 1
        assert lv_summaries[-1].unlocked is False
        assert lvl == "L4"

        # Malformed custom criteria JSON or bad field types degrade cleanly without HTTP 500.
        _commit_repo_file(rt, ".sourdough/readiness_criteria.json", "{bad json")
        rep_bad = rt.readiness.evaluate(include_custom=True, persist_report=False)
        assert rep_bad.level == "L5"
        assert rep_bad.custom_summary.failed == 1

        _commit_repo_file(
            rt,
            ".sourdough/readiness_criteria.json",
            json.dumps(
                {
                    "criteria": [
                        {
                            "criterion_id": "bad_bytes",
                            "kind": "repo_file_exists",
                            "path": "CHARTER.md",
                            "min_bytes": "not-an-int",
                        },
                        "not-an-object",
                    ]
                }
            ),
        )
        rep_bad_fields = rt.readiness.evaluate(include_custom=True, persist_report=False)
        assert rep_bad_fields.level == "L5"
        assert rep_bad_fields.custom_summary.total == 2
        assert rep_bad_fields.custom_summary.failed == 2

        # A failing L2 danger blocker (e.g. broken sandbox) blocks L5 even when L2..L5 >= 80%!
        l2_danger_fail = [
            ReadinessCheckResult(
                "l1",
                "charter_authority",
                "L1",
                "company",
                "deterministic",
                "passed",
                "danger",
                "t",
                "d",
            ),
            *[
                ReadinessCheckResult(
                    f"l2_{i}",
                    "runtime_portability",
                    "L2",
                    "company",
                    "deterministic",
                    "passed",
                    "warning",
                    "t",
                    "d",
                )
                for i in range(4)
            ],
            ReadinessCheckResult(
                "l2_sbx",
                "runtime_portability",
                "L2",
                "company",
                "deterministic",
                "failed",
                "danger",
                "t",
                "d",
            ),
            ReadinessCheckResult(
                "l3",
                "verification_review",
                "L3",
                "company",
                "deterministic",
                "passed",
                "warning",
                "t",
                "d",
            ),
            ReadinessCheckResult(
                "l4",
                "verification_review",
                "L4",
                "company",
                "deterministic",
                "passed",
                "danger",
                "t",
                "d",
            ),
            ReadinessCheckResult(
                "l5",
                "charter_authority",
                "L5",
                "company",
                "deterministic",
                "passed",
                "danger",
                "t",
                "d",
            ),
        ]
        lvl_l2_danger, _, _, lv_l2_danger = compute_maturity_summaries(l2_danger_fail)
        assert lv_l2_danger[1].score == 0.8
        assert lv_l2_danger[1].danger_failures == 1
        assert lv_l2_danger[-1].unlocked is False
        assert lvl_l2_danger == "L4"
    finally:
        rt.state.close()


@pytest.mark.asyncio
async def test_readiness_prior_report_grounded_semantic_grader_and_fail_closed(
    tmp_path: pathlib.Path,
) -> None:
    rt = await _bootstrap_runtime(tmp_path)
    try:
        assert rt.readiness is not None
        await _elevate_company_to_level(rt, target="L4")
        first = rt.readiness.evaluate(
            include_custom=False, persist_report=True, actor_id="board:owner"
        )
        assert first.report_artifact_id is not None

        spy = _SpyReadinessGrader(should_fail=False)
        grounded_svc = ReadinessService(
            state=rt.state,
            config_provider=lambda: rt.config_manager.get().config,
            repo=rt.repo,
            hooks=ReadinessServiceHooks(
                work_board=rt.work_board,
                artifacts=rt.artifacts,
                audit=rt.audit,
                semantic_grader=spy,
            ),
        )
        second = grounded_svc.evaluate(include_custom=False, persist_report=False)
        assert len(spy.calls) == 1
        assert second.prior_report_artifact_id == first.report_artifact_id
        assert spy.calls[0]["prior_report"] is not None
        assert spy.calls[0]["prior_report"]["level"] == "L4"
        assert all(c.status == "passed" for c in second.checks if c.mode == "semantic")

        broken_svc = ReadinessService(
            state=rt.state,
            config_provider=lambda: rt.config_manager.get().config,
            repo=rt.repo,
            hooks=ReadinessServiceHooks(
                artifacts=rt.artifacts,
                semantic_grader=_SpyReadinessGrader(should_fail=True),
            ),
        )
        fallback = broken_svc.evaluate(include_custom=False, persist_report=False)
        assert all(c.status == "skipped" for c in fallback.checks if c.mode == "semantic")
    finally:
        rt.state.close()


@pytest.mark.asyncio
async def test_readiness_l5_live_connector_hard_gate_service_and_http(
    tmp_path: pathlib.Path,
) -> None:
    rt = await _bootstrap_runtime(tmp_path)
    try:
        await _elevate_company_to_level(rt, target="L4")
        admin = TestClient(rt.server.admin_app)

        base_live_payload = {
            "name": "billing_live",
            "adapter_type": "http_webhook",
            "ledger_authority": "authoritative",
            "target_binding": {"account_label": "billing-prod", "resource_scopes": []},
            "auth_kind": "none",
            "inbound_mode": "none",
            "config": {"health_url": "https://api.example.test/health"},
            "call_policy": {"allowed_hosts": ["api.example.test"], "rate_limit_rpm": 60},
        }
        # Below L5 without override -> 409 precondition_failed
        blocked = admin.post("/v1/admin/connectors", json=base_live_payload)
        assert blocked.status_code == 409
        assert "Readiness L4" in blocked.json()["detail"]

        # Register as non-authoritative -> 201, then attempt PATCH to authoritative -> 409
        sbx_payload = {
            **base_live_payload,
            "name": "billing_promote",
            "ledger_authority": "none",
        }
        assert admin.post("/v1/admin/connectors", json=sbx_payload).status_code == 201
        blocked_patch = admin.patch(
            "/v1/admin/connectors/billing_promote", json={"ledger_authority": "authoritative"}
        )
        assert blocked_patch.status_code == 409

        # Non-Board actor attempting override -> 403 PolicyDeniedError
        with pytest.raises(PolicyDeniedError):
            rt.connectors.register_connector(
                RegisterConnectorInput(
                    name="billing_live",
                    adapter_type="http_webhook",
                    ledger_authority="authoritative",
                    target_binding={"account_label": "billing-prod"},
                    config={"health_url": "https://api.example.test/health"},
                    call_policy={"allowed_hosts": ["api.example.test"], "rate_limit_rpm": 60},
                    override_readiness_gate=True,
                    override_reason="Agent attempting unauthorized override",
                    actor_id="agent:ceo",
                )
            )

        # Board override with missing/short reason -> 422
        short_reason = admin.post(
            "/v1/admin/connectors",
            json={**base_live_payload, "override_readiness_gate": True, "override_reason": "no"},
        )
        assert short_reason.status_code == 422

        # Board override with valid reason -> 201 + audit_log + readiness signal + clean config
        overridden = admin.post(
            "/v1/admin/connectors",
            json={
                **base_live_payload,
                "override_readiness_gate": True,
                "override_reason": "Board approved controlled launch at L4",
            },
        )
        assert overridden.status_code == 201
        with rt.state.begin_read() as ro:
            conn_rec = ro.connectors.get_connector("billing_live")
            assert conn_rec is not None
            assert conn_rec.ledger_authority == "authoritative"
            stored_cfg = json.loads(conn_rec.config_json)
            assert "override_readiness_gate" not in stored_cfg
            assert "override_reason" not in stored_cfg
            audits = ro.audit.list_by_action("connector.authoritative_readiness_override", limit=10)
            assert len(audits) == 1
            assert audits[0].resource == "connector:billing_live"
            sig = ro.signals.get_active_by_dedupe_key(
                "readiness:authoritative_override:billing_live"
            )
            assert sig is not None
            assert sig.category == "readiness"
            assert sig.severity == "warning"

        # Reaching L5 allows promotion to authoritative cleanly WITHOUT override!
        await _elevate_company_to_level(rt, target="L5")
        promoted = admin.patch(
            "/v1/admin/connectors/billing_promote", json={"ledger_authority": "authoritative"}
        )
        assert (
            promoted.status_code == 200 and promoted.json()["ledger_authority"] == "authoritative"
        )

        # Patching an already-authoritative connector's config works without override below L5.
        with rt.state.begin_write() as uow:
            uow.signals.upsert_active(
                OperationalSignalRecord(
                    signal_id="sig-demote-l4",
                    category="alert",
                    severity="danger",
                    dedupe_key="alert:demote:l4",
                    resource_ref="company:all",
                    status="open",
                    summary="Temp alert to drop readiness below L5",
                    detected_at_ns=1_700_000_000_000_000_000,
                    updated_at_ns=1_700_000_000_000_000_000,
                )
            )
            uow.commit()
        patched_live = admin.patch(
            "/v1/admin/connectors/billing_promote",
            json={"config": {"health_url": "https://api.example.test/healthz"}},
        )
        assert (
            patched_live.status_code == 200
            and patched_live.json()["ledger_authority"] == "authoritative"
        )

        # Promoting non-authoritative -> authoritative via PATCH with Board override succeeds.
        sbx2 = {**base_live_payload, "name": "billing_patch_ovr", "ledger_authority": "none"}
        assert admin.post("/v1/admin/connectors", json=sbx2).status_code == 201
        patched_ovr = admin.patch(
            "/v1/admin/connectors/billing_patch_ovr",
            json={
                "ledger_authority": "authoritative",
                "override_readiness_gate": True,
                "override_reason": "Board approved PATCH promotion",
            },
        )
        assert (
            patched_ovr.status_code == 200
            and patched_ovr.json()["ledger_authority"] == "authoritative"
        )

        # Smuggling override_* keys inside connector config is rejected (422).
        smuggled = admin.post(
            "/v1/admin/connectors",
            json={
                **sbx2,
                "name": "billing_smuggle",
                "config": {
                    "health_url": "https://api.example.test/health",
                    "override_readiness_gate": True,
                },
            },
        )
        assert smuggled.status_code == 422
    finally:
        rt.state.close()


@pytest.mark.asyncio
async def test_readiness_core_action_and_assign_fix_http_idempotency(
    tmp_path: pathlib.Path,
) -> None:
    rt = await _bootstrap_runtime(tmp_path)
    try:
        await _elevate_company_to_level(rt, target="L4")
        action_res = await rt.gateway.call_action(
            ActionCallRequest("board:owner", "company.readiness", {"include_custom": True})
        )
        assert action_res.data["level"] == "L4"
        assert len(action_res.data["pillars"]) == 8

        admin = TestClient(rt.server.admin_app)
        resp = admin.get("/v1/admin/readiness")
        assert resp.status_code == 200
        body = resp.json()
        assert body["level"] == "L4"
        assert body["live_gate_ready"] is False

        fix1 = admin.post(
            "/v1/admin/readiness/assign-fix",
            json={"check_id": "held_out_oracles_or_strict_validation"},
        )
        assert fix1.status_code == 200
        data1 = fix1.json()
        assert data1["deduplicated"] is False
        assert data1["assignee_id"] == "ceo"

        fix2 = admin.post(
            "/v1/admin/readiness/assign-fix",
            json={"check_id": "held_out_oracles_or_strict_validation"},
        )
        assert fix2.status_code == 200
        assert fix2.json()["work_id"] == data1["work_id"]
        assert fix2.json()["deduplicated"] is True

        # After prior remediation reaches a terminal state (done/cancelled), assigning a fix
        # again schedules a NEW active remediation work item and deduplicates against it!
        with rt.state.begin_write() as uow:
            assert uow._conn is not None
            uow._conn.execute(
                sa.text("UPDATE work_items SET status='done' WHERE work_id=:w"),
                {"w": data1["work_id"]},
            )
            uow.commit()
        fix3 = admin.post(
            "/v1/admin/readiness/assign-fix",
            json={"check_id": "held_out_oracles_or_strict_validation"},
        )
        assert fix3.status_code == 200
        data3 = fix3.json()
        assert data3["work_id"] != data1["work_id"]
        assert data3["status"] == "open"
        assert data3["deduplicated"] is False

        fix4 = admin.post(
            "/v1/admin/readiness/assign-fix",
            json={"check_id": "held_out_oracles_or_strict_validation"},
        )
        assert fix4.status_code == 200
        assert fix4.json()["work_id"] == data3["work_id"]
        assert fix4.json()["deduplicated"] is True

        assert (
            admin.post(
                "/v1/admin/readiness/assign-fix", json={"check_id": "charter_present"}
            ).status_code
            == 409
        )
        assert (
            admin.post(
                "/v1/admin/readiness/assign-fix", json={"check_id": "nonexistent_check"}
            ).status_code
            == 404
        )
    finally:
        rt.state.close()


# ---------------------------------------------------------------------------
# 3. Acceptance Oracle #4: Double-Count-Free Attribution & Effectiveness v2
# ---------------------------------------------------------------------------


async def _seed_effectiveness_fixture(rt: ControlPlaneRuntime, t0: int) -> str:
    """Seed an initiative subtree, overlapping shifts, usage, and all 8 intents."""
    _commit_repo_file(
        rt,
        "CHARTER.md",
        "# Charter\nBuild an autonomous billing analytics pipeline with strict quality.\n",
    )
    init_w, _ = await rt.work_board.create_item(
        CreateWorkInput(
            title="Billing analytics pipeline initiative",
            description="Core billing analytics delivery",
            kind="initiative",
            created_by="board:owner",
            assignee_id="ceo",
        )
    )
    child_a, _ = await rt.work_board.create_item(
        CreateWorkInput(
            title="Billing analytics ingestion task",
            description="Pipeline ingestion implementation",
            parent_id=init_w.work_id,
            created_by="ceo",
            assignee_id="ceo",
        )
    )
    grandchild_b, _ = await rt.work_board.create_item(
        CreateWorkInput(
            title="Verify billing pipeline test suite",
            description="Quality verification suite",
            parent_id=child_a.work_id,
            created_by="ceo",
            assignee_id="ceo",
        )
    )
    missed_c, _ = await rt.work_board.create_item(
        CreateWorkInput(
            title="Ops maintenance sync job",
            description="Periodic sync",
            created_by="ceo",
            assignee_id="ceo",
        )
    )
    hotfix_d, _ = await rt.work_board.create_item(
        CreateWorkInput(
            title="Hotfix rollback for sync job",
            description="Incident recovery hotfix",
            created_by="ceo",
            assignee_id="ceo",
        )
    )
    research_e, _ = await rt.work_board.create_item(
        CreateWorkInput(
            title="Research pricing experiment prototype",
            description="Exploration spike",
            created_by="ceo",
            assignee_id="ceo",
        )
    )
    gov_f, _ = await rt.work_board.create_item(
        CreateWorkInput(
            title="Policy compliance audit readiness",
            description="Governance check",
            created_by="ceo",
            assignee_id="ceo",
        )
    )
    with rt.state.begin_write() as uow:
        conn = uow._conn
        assert conn is not None
        for wid, created, completed, status, outcome in (
            (init_w.work_id, t0, None, "in_progress", "none"),
            (child_a.work_id, t0, t0 + 3600_000_000_000, "done", "exceeded"),
            (grandchild_b.work_id, t0, t0 + 7200_000_000_000, "done", "met"),
            (missed_c.work_id, t0, t0 + 1800_000_000_000, "done", "missed"),
            (hotfix_d.work_id, t0 + 2 * _DAY_NS, None, "open", "none"),
            (research_e.work_id, t0, None, "open", "none"),
            (gov_f.work_id, t0, None, "open", "none"),
        ):
            conn.execute(
                sa.text(
                    "UPDATE work_items SET created_at_ns=:c, updated_at_ns=:u, "
                    "completed_at_ns=:d, status=:s, outcome_status=:o WHERE work_id=:wid"
                ),
                {
                    "c": created,
                    "u": completed or created,
                    "d": completed,
                    "s": status,
                    "o": outcome,
                    "wid": wid,
                },
            )
        uow.collab.add_relation(
            WorkRelationRecord(
                source_work_id=hotfix_d.work_id,
                target_work_id=missed_c.work_id,
                relation_kind="follows_up",
                created_at_ns=t0 + 2 * _DAY_NS,
            )
        )
        uow.commit()

    await _seed_effectiveness_shifts_and_entries(
        rt,
        t0,
        ids=(
            init_w.work_id,
            child_a.work_id,
            grandchild_b.work_id,
            missed_c.work_id,
            hotfix_d.work_id,
            research_e.work_id,
            gov_f.work_id,
        ),
    )
    return init_w.work_id


async def _seed_effectiveness_shifts_and_entries(
    rt: ControlPlaneRuntime,
    t0: int,
    *,
    ids: tuple[str, str, str, str, str, str, str],
) -> None:
    init_id, child_id, grand_id, missed_id, hotfix_id, research_id, gov_id = ids
    _seed_shift(rt.state, shift_id="sh-plan", work_id=init_id, started_at_ns=t0 + 100)
    _seed_usage(
        rt.state,
        usage_id="u1",
        shift_id="sh-plan",
        recorded_at_ns=t0 + 110,
        input_tokens=1000,
        output_tokens=200,
        cached_tokens=500,
        cost_minor=100,
        router_reason="planning",
    )
    _seed_shift(rt.state, shift_id="sh-child", work_id=child_id, started_at_ns=t0 + 200)
    _seed_usage(
        rt.state,
        usage_id="u2",
        shift_id="sh-child",
        recorded_at_ns=t0 + 210,
        input_tokens=2000,
        output_tokens=400,
        cached_tokens=1000,
        cost_minor=250,
        router_reason="execution",
    )
    _seed_shift(
        rt.state, shift_id="sh-retry", work_id=child_id, status="failed", started_at_ns=t0 + 300
    )
    _seed_usage(
        rt.state,
        usage_id="u3",
        shift_id="sh-retry",
        recorded_at_ns=t0 + 310,
        input_tokens=500,
        output_tokens=100,
        cached_tokens=0,
        cost_minor=60,
        router_reason="retry",
    )
    _seed_shift(rt.state, shift_id="sh-review", work_id=grand_id, started_at_ns=t0 + 400)
    _seed_usage(
        rt.state,
        usage_id="u4",
        shift_id="sh-review",
        recorded_at_ns=t0 + 410,
        input_tokens=1000,
        output_tokens=200,
        cached_tokens=500,
        cost_minor=150,
        router_reason="review",
    )
    for target_wid in (init_id, child_id, grand_id):
        await rt.work_board.add_entry(
            AddWorkEntryInput(
                work_id=target_wid,
                author_id="agent:ceo",
                kind="comment",
                body="Cross-tree review note",
                shift_id="sh-review",
            )
        )
    _seed_shift(
        rt.state,
        shift_id="sh-dream",
        work_id=None,
        session_scope="consolidation",
        started_at_ns=t0 + 500,
    )
    _seed_usage(
        rt.state,
        usage_id="u5",
        shift_id="sh-dream",
        recorded_at_ns=t0 + 510,
        input_tokens=500,
        output_tokens=100,
        cached_tokens=250,
        cost_minor=40,
        router_reason="consolidation",
    )
    await rt.work_board.add_entry(
        AddWorkEntryInput(
            work_id=init_id,
            author_id="agent:ceo",
            kind="comment",
            body="Consolidation takeaway",
            shift_id="sh-dream",
        )
    )
    _seed_shift(rt.state, shift_id="sh-ops", work_id=missed_id, started_at_ns=t0 + 600)
    _seed_shift(rt.state, shift_id="sh-inc", work_id=hotfix_id, started_at_ns=t0 + 700)
    _seed_shift(rt.state, shift_id="sh-res", work_id=research_id, started_at_ns=t0 + 800)
    _seed_shift(rt.state, shift_id="sh-gov", work_id=gov_id, started_at_ns=t0 + 900)
    _seed_shift(rt.state, shift_id="sh-noop", work_id=None, no_op=True, started_at_ns=t0 + 1000)
    _seed_usage(
        rt.state,
        usage_id="u6",
        shift_id="sh-ops",
        recorded_at_ns=t0 + 610,
        input_tokens=400,
        output_tokens=100,
        cached_tokens=0,
        cost_minor=50,
        router_reason=None,
    )
    for idx in range(2):
        await rt.work_board.add_entry(
            AddWorkEntryInput(
                work_id=init_id,
                author_id="agent:ceo",
                kind="elicitation",
                body=f"Board question {idx}",
                target_id="board:owner",
                await_input=False,
            )
        )
    with rt.state.begin_write() as uow:
        conn = uow._conn
        assert conn is not None
        conn.execute(sa.text("UPDATE work_entries SET created_at_ns=:ts"), {"ts": t0 + 1000})
        uow.commit()


@pytest.mark.asyncio
async def test_effectiveness_v2_anti_double_count_attribution_and_all_four_views(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = await _bootstrap_runtime(tmp_path)
    try:
        t0 = 1_700_000_000_000_000_000
        clock = _FixedClock(t0 + 5 * _DAY_NS)
        init_work_id = await _seed_effectiveness_fixture(rt, t0)

        sc = compute_scorecard(
            rt.state,
            window_days=7,
            clock=clock,
            repo=rt.repo,
            default_branch=rt.config_manager.get().config.repo.default_branch,
        )

        # 1. Exact double-count-free initiative attribution!
        attr = sc["attribution"]
        assert attr["daily_cash_spend_minor"] == 650
        init_row = next(r for r in attr["initiatives"] if r["work_id"] == init_work_id)
        assert init_row["unique_shift_count"] == 5
        assert init_row["api_cost_minor"] == 600  # 100+250+60+150+40 (sh-review counted ONCE!)
        assert init_row["tokens_total"] == 6000
        assert init_row["children_done"] == 2
        assert init_row["children_total"] == 2
        assert attr["coverage"]["status"] == "complete"

        # 2. Throughput view
        tp = sc["throughput"]
        assert tp["cycle_time_p50_s"] == 3600.0
        assert tp["cycle_time_p90_s"] is not None and tp["cycle_time_p90_s"] >= 6000.0
        assert tp["board_elicitations"] == 2
        assert tp["autonomy_ratio"] == round(9 / 2, 4)
        assert tp["verified_outcomes"] == 2
        assert tp["cost_per_verified_outcome_minor"] == 325.0
        assert tp["deliverable_shelf_life_days"] is not None

        # 3. Strategic output (8 Company Intents)
        so = sc["strategic_output"]
        assert tuple(so["by_intent"].keys()) == COMPANY_INTENTS
        for intent_name in COMPANY_INTENTS:
            assert so["by_intent"][intent_name]["count"] >= 1, f"Missing intent {intent_name}"
        assert so["noise_ratio"] == round(2 / 10, 4)
        assert "CHARTER.md" in so["charter_alignment_note"]

        # 4. Router & cache breakdown
        rc = sc["router_and_cache"]
        assert rc["total_input_tokens"] == 5400
        assert rc["total_cached_tokens"] == 2250
        assert rc["cache_hit_ratio"] == round(2250 / 5400, 4)
        assert set(rc["by_router_reason"].keys()) == {
            "consolidation",
            "default",
            "execution",
            "planning",
            "retry",
            "review",
        }

        # 5. Honest partial coverage when bounded limit is reached
        monkeypatch.setattr("sourdough.company.scorecard._SHIFTS_QUERY_LIMIT", 2)
        sc_partial = compute_scorecard(rt.state, window_days=7, clock=clock)
        assert sc_partial["coverage"]["status"] == "partial"
        assert sc_partial["attribution"]["coverage"]["status"] == "partial"
    finally:
        rt.state.close()


# ---------------------------------------------------------------------------
# 4. Acceptance Oracle #5: Qualitative Signals & 7-Day RSI Loop + API
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_signal_anomaly_gate_zero_cost_on_clean_shifts_and_delight_recovery(
    tmp_path: pathlib.Path,
) -> None:
    rt = await _bootstrap_runtime(tmp_path)
    try:
        clock = _FixedClock()
        spy = _SpyShiftClassifier(should_fail=False)
        sig_svc = SignalService(
            state=rt.state,
            work_board=rt.work_board,
            config_provider=lambda: rt.config_manager.get().config,
            audit=rt.audit,
            semantic_classifier=spy,
            clock=clock,
        )
        work, _ = await rt.work_board.create_item(
            CreateWorkInput(title="Clean delivery", description="Routine", created_by="board:owner")
        )
        # Clean shift -> strictly $0, anomalous=False, zero classifier calls, zero signals.
        _seed_shift(
            rt.state, shift_id="sh-clean", work_id=work.work_id, started_at_ns=clock.now_ns()
        )
        _seed_usage(
            rt.state,
            usage_id="u-clean",
            shift_id="sh-clean",
            recorded_at_ns=clock.now_ns(),
            input_tokens=500,
            output_tokens=100,
            request_count=2,
        )
        check = is_anomalous_shift(rt.state, "sh-clean")
        assert check is not None and check.anomalous is False
        res_clean = await sig_svc.record_shift_signals_and_cluster("sh-clean")
        assert res_clean.anomalous is False
        assert res_clean.signals_recorded == ()
        assert len(spy.bundles) == 0

        # Failed shift followed by clean succeeded shift -> error_recovery delight candidate!
        work2, _ = await rt.work_board.create_item(
            CreateWorkInput(
                title="Recovery task", description="Recover cleanly", created_by="board:owner"
            )
        )
        _seed_shift(
            rt.state,
            shift_id="sh-fail-1",
            work_id=work2.work_id,
            status="failed",
            error_code="tool_timeout",
            started_at_ns=clock.now_ns(),
        )
        clock.advance_seconds(10)
        _seed_shift(
            rt.state,
            shift_id="sh-recover-2",
            work_id=work2.work_id,
            status="succeeded",
            started_at_ns=clock.now_ns(),
        )
        res_delight = await sig_svc.record_shift_signals_and_cluster("sh-recover-2")
        assert res_delight.anomalous is True
        assert len(res_delight.delight_signals) == 1
        assert res_delight.clusters_triggered == ()
        delight = res_delight.delight_signals[0]
        assert delight.category == "delight"
        assert json.loads(delight.details_json)["crystallize_skill_candidate"] is True
        assert len(spy.bundles) == 1

        # Failing semantic classifier degrades safely (fail-closed to deterministic).
        broken_svc = SignalService(
            state=rt.state,
            work_board=rt.work_board,
            semantic_classifier=_SpyShiftClassifier(should_fail=True),
            clock=clock,
        )
        res_fallback = await broken_svc.record_shift_signals_and_cluster("sh-fail-1")
        assert res_fallback.anomalous is True
    finally:
        rt.state.close()


def _seed_anomalous_connector_shift(
    state: SqlStateStore, *, sid: str, now_ns: int, secret_tok: str
) -> None:
    _seed_shift(state, shift_id=sid, status="succeeded", started_at_ns=now_ns)
    with state.begin_write() as uow:
        uow.audit.append(
            AuditLogRecord(
                audit_id=f"aud-{sid}",
                occurred_at_ns=now_ns,
                actor_id="agent:ceo",
                shift_id=sid,
                action="connector.crm.search",
                resource=f"connector:crm?token={secret_tok}",
                outcome="denied",
                reason_code="schema_drift",
                trace_id="",
                metadata_redacted_json="{}",
            )
        )
        uow.commit()


@pytest.mark.asyncio
async def test_signal_seven_day_friction_cluster_spawns_single_remediation_work(
    tmp_path: pathlib.Path,
) -> None:
    rt = await _bootstrap_runtime(tmp_path)
    try:
        clock = _FixedClock()
        sig_svc = SignalService(
            state=rt.state,
            work_board=rt.work_board,
            config_provider=lambda: rt.config_manager.get().config,
            audit=rt.audit,
            clock=clock,
        )
        secret_tok = "sk-live-secret-token-999999999999"

        # Shifts 1 & 2 record samples without spawning cluster or remediation work.
        for idx in (1, 2):
            clock.advance_seconds(60)
            _seed_anomalous_connector_shift(
                rt.state, sid=f"sh-fric-{idx}", now_ns=clock.now_ns(), secret_tok=secret_tok
            )
            r = await sig_svc.record_shift_signals_and_cluster(f"sh-fric-{idx}")
            assert r.anomalous is True
            assert r.clusters_triggered == ()
            assert r.remediation_work_ids == ()

        # Shift 3 hits threshold (>= 3 in 7d) -> 1 deduplicated cluster + 1 remediation WorkItem!
        clock.advance_seconds(60)
        _seed_anomalous_connector_shift(
            rt.state, sid="sh-fric-3", now_ns=clock.now_ns(), secret_tok=secret_tok
        )
        r3 = await sig_svc.record_shift_signals_and_cluster("sh-fric-3")
        assert len(r3.clusters_triggered) == 1
        assert len(r3.remediation_work_ids) == 1
        cluster = r3.clusters_triggered[0]
        work_id = r3.remediation_work_ids[0]
        details3 = json.loads(cluster.details_json)
        assert details3["shift_count"] == 3
        assert details3["remediation_work_id"] == work_id
        assert secret_tok not in (cluster.summary + cluster.resource_ref + cluster.details_json)

        # Shift 4 updates existing cluster count -> 4 WITHOUT spawning a duplicate WorkItem!
        clock.advance_seconds(60)
        _seed_anomalous_connector_shift(
            rt.state, sid="sh-fric-4", now_ns=clock.now_ns(), secret_tok=secret_tok
        )
        r4 = await sig_svc.record_shift_signals_and_cluster("sh-fric-4")
        assert len(r4.clusters_triggered) == 1
        assert r4.clusters_triggered[0].signal_id == cluster.signal_id
        assert r4.remediation_work_ids == (work_id,)
        assert json.loads(r4.clusters_triggered[0].details_json)["shift_count"] == 4

        with rt.state.begin_read() as ro:
            rem_work = ro.collab.get_work_item(work_id)
            assert rem_work is not None
            assert rem_work.assignee_id == "ceo"
            assert secret_tok not in rem_work.description

        # Resolve cluster -> fresh 3 shifts form a brand-new cluster!
        clock.advance_seconds(60)
        sig_svc.resolve_signal(cluster.signal_id, actor_id="board:owner", note="Fixed schema")
        for idx in (5, 6, 7):
            clock.advance_seconds(60)
            _seed_anomalous_connector_shift(
                rt.state, sid=f"sh-fric-{idx}", now_ns=clock.now_ns(), secret_tok=secret_tok
            )
            rn = await sig_svc.record_shift_signals_and_cluster(f"sh-fric-{idx}")
        assert len(rn.clusters_triggered) == 1
        assert rn.clusters_triggered[0].signal_id != cluster.signal_id
        assert rn.remediation_work_ids[0] != work_id
    finally:
        rt.state.close()


@pytest.mark.asyncio
async def test_signals_http_api_watchdog_and_budget_signal_persistence(
    tmp_path: pathlib.Path,
) -> None:
    rt = await _bootstrap_runtime(tmp_path)
    try:
        assert rt.signals is not None
        clock = _FixedClock()
        # 1. Watchdog dead-letter persistence -> operational_signals(alert/danger)
        with rt.state.begin_write() as uow:
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    item_id="dlq-1",
                    agent_id="ceo",
                    event_id="evt-dlq-1",
                    topic="work.assigned",
                    event_payload_json="{}",
                    priority=1,
                    state="dead_letter",
                    attempt_count=5,
                    next_attempt_at_ns=clock.now_ns(),
                    last_error="repeated crash",
                    created_at_ns=clock.now_ns(),
                    updated_at_ns=clock.now_ns(),
                )
            )
            uow.commit()
        wd = HealthWatchdog(
            state=rt.state,
            repo=rt.repo,
            transport=FakeEventTransport(),
            config=WatchdogConfig(interval_seconds=0.0),
            clock=clock,
        )
        alerts = await wd.check_if_due()
        assert any(a.kind == "dead_letter_inbox" for a in alerts)

        # 2. 80% Budget soft wrap-up signal persistence -> operational_signals(category="budget")
        budget_rec = persist_budget_pressure_signal(
            rt.state,
            {
                "scope": "mission",
                "work_id": "W-BUDGET-1",
                "utilization": 0.85,
                "peak_dimension": "budget_usd_minor",
                "message": "Mission budget at 85% utilization.",
            },
            clock=clock,
        )
        assert budget_rec is not None
        assert budget_rec.category == "budget"
        assert budget_rec.severity == "warning"

        # 3. :8080 GET /v1/admin/signals, POST /ack, POST /resolve & auth boundaries
        admin = TestClient(rt.server.admin_app)
        listed_alerts = admin.get("/v1/admin/signals?status=open&category=alert&severity=danger")
        assert listed_alerts.status_code == 200
        alert_items = listed_alerts.json()["items"]
        assert len(alert_items) == 1
        sig_id = alert_items[0]["signal_id"]

        listed_budget = admin.get("/v1/admin/signals?category=budget")
        assert listed_budget.status_code == 200
        assert len(listed_budget.json()["items"]) == 1

        acked = admin.post(f"/v1/admin/signals/{sig_id}/ack")
        assert acked.status_code == 200
        assert acked.json()["status"] == "acked"
        assert acked.json()["acked_by"] == "board:owner"

        resolved = admin.post(
            f"/v1/admin/signals/{sig_id}/resolve", json={"note": "Cleared dead-letter item"}
        )
        assert resolved.status_code == 200
        assert resolved.json()["status"] == "resolved"
        assert resolved.json()["resolved_at_ns"] is not None
        assert resolved.json()["details"]["resolution_note"] == "Cleared dead-letter item"

        # Resolving with an empty body succeeds cleanly.
        resolved_empty = admin.post(f"/v1/admin/signals/{budget_rec.signal_id}/resolve")
        assert resolved_empty.status_code == 200
        assert resolved_empty.json()["status"] == "resolved"

        # Acking an already resolved signal fails closed with 409 precondition_failed
        assert admin.post(f"/v1/admin/signals/{sig_id}/ack").status_code == 409

        # Non-Board actors cannot ack/resolve operational signals
        with pytest.raises(PolicyDeniedError):
            rt.signals.ack_signal(budget_rec.signal_id, actor_id="agent:ceo")
        with pytest.raises(PolicyDeniedError):
            rt.signals.resolve_signal(budget_rec.signal_id, actor_id="agent:ceo")
        with pytest.raises(ValidationFailedError):
            rt.signals.emit_signal(category="alert", severity="info", dedupe_key="", summary="")
    finally:
        rt.state.close()


class _FailingTestRunner:
    async def run_shift(self, shift: ShiftExecutionInput) -> ShiftExecutionResult:
        return ShiftExecutionResult(
            shift_id=shift.shift_id,
            status="failed",
            error_code="connector_schema_drift",
            summary="Simulated connector failure",
        )

    async def interrupt_shift(self, agent_id: str, shift_id: str) -> bool:
        del agent_id, shift_id
        return True


@pytest.mark.asyncio
async def test_signal_recovery_non_repetition_escalation_sanitizer_and_window_bounds(
    tmp_path: pathlib.Path,
) -> None:
    rt = await _bootstrap_runtime(tmp_path)
    try:
        clock = _FixedClock()
        spy = _SpyShiftClassifier(should_fail=False)
        sig_svc = SignalService(
            state=rt.state,
            work_board=rt.work_board,
            config_provider=lambda: rt.config_manager.get().config,
            audit=rt.audit,
            semantic_classifier=spy,
            clock=clock,
        )
        work, _ = await rt.work_board.create_item(
            CreateWorkInput(title="One-shot recovery", description="Recover once", created_by="ceo")
        )
        _seed_shift(
            rt.state,
            shift_id="sh-r1-fail",
            work_id=work.work_id,
            status="failed",
            started_at_ns=clock.now_ns(),
        )
        clock.advance_seconds(10)
        _seed_shift(
            rt.state,
            shift_id="sh-r2-ok",
            work_id=work.work_id,
            status="succeeded",
            started_at_ns=clock.now_ns(),
        )
        r2 = await sig_svc.record_shift_signals_and_cluster("sh-r2-ok")
        assert len(r2.delight_signals) == 1
        assert len(spy.bundles) == 1

        # A 3rd clean shift on the same work item MUST stay $0 (no infinite delight loop!).
        clock.advance_seconds(10)
        _seed_shift(
            rt.state,
            shift_id="sh-r3-clean",
            work_id=work.work_id,
            status="succeeded",
            started_at_ns=clock.now_ns(),
        )
        r3 = await sig_svc.record_shift_signals_and_cluster("sh-r3-clean")
        assert r3.anomalous is False
        assert r3.delight_signals == ()
        assert len(spy.bundles) == 1

        # A shift that itself posts an escalation is friction, NOT error_recovery delight!
        work_esc, _ = await rt.work_board.create_item(
            CreateWorkInput(title="Escalating task", description="Stuck", created_by="ceo")
        )
        t_esc = clock.now_ns() + 10_000_000_000
        _seed_shift(
            rt.state,
            shift_id="sh-esc-1",
            work_id=work_esc.work_id,
            status="succeeded",
            started_at_ns=t_esc,
            finished_at_ns=t_esc + 10_000_000_000,
        )
        with rt.state.begin_write() as uow:
            uow.collab.add_work_entry(
                WorkEntryRecord(
                    entry_id=0,
                    work_id=work_esc.work_id,
                    author_id="agent:ceo",
                    kind="escalation",
                    body="Blocked on external spec",
                    shift_id="sh-esc-1",
                    created_at_ns=t_esc + 5_000_000_000,
                )
            )
            uow.commit()
        esc_check = is_anomalous_shift(rt.state, "sh-esc-1")
        assert esc_check is not None
        assert esc_check.is_error_recovery is False
        assert "work_escalated" in esc_check.reasons

        # Rogue classifier outputs with invalid category or severity are safely sanitized.
        assert (
            sanitize_classified_signal(
                ClassifiedShiftSignal(
                    category="bogus",  # type: ignore[arg-type]
                    kind="context_churn",
                    root_cause="x",
                    resource_ref="r",
                    summary="s",
                )
            )
            is None
        )
        clamped = sanitize_classified_signal(
            ClassifiedShiftSignal(
                category="friction",
                kind="policy_stall",
                root_cause="bad",
                resource_ref="r",
                summary="s",
                severity="critical",  # type: ignore[arg-type]
            )
        )
        assert clamped is not None and clamped.severity == "warning"

        # Shifts older than 7 days must not cluster into today's rolling 7-day window.
        now_t = clock.now_ns()
        old_t = now_t - 10 * _DAY_NS
        _seed_anomalous_connector_shift(rt.state, sid="sh-old-1", now_ns=old_t, secret_tok="x")
        _seed_anomalous_connector_shift(rt.state, sid="sh-now-2", now_ns=now_t, secret_tok="x")
        _seed_anomalous_connector_shift(rt.state, sid="sh-now-3", now_ns=now_t, secret_tok="x")
        await sig_svc.record_shift_signals_and_cluster("sh-old-1")
        await sig_svc.record_shift_signals_and_cluster("sh-now-2")
        res_recent = await sig_svc.record_shift_signals_and_cluster("sh-now-3")
        assert res_recent.clusters_triggered == ()
    finally:
        rt.state.close()


@pytest.mark.asyncio
async def test_dispatcher_settle_shift_triggers_rsi_cluster_and_isolates_errors(
    tmp_path: pathlib.Path,
) -> None:
    rt = await _bootstrap_runtime(tmp_path)
    try:
        assert rt.signals is not None
        clock = _FixedClock()
        sig_svc = SignalService(
            state=rt.state,
            work_board=rt.work_board,
            config_provider=lambda: rt.config_manager.get().config,
            audit=rt.audit,
            clock=clock,
        )
        work, _ = await rt.work_board.create_item(
            CreateWorkInput(
                title="Recurring connector job",
                description="Triggers repeated failures",
                created_by="board:owner",
                assignee_id="ceo",
            )
        )
        dispatcher = CompanyDispatcher(
            state=rt.state,
            config_provider=lambda: rt.config_manager.get().config,
            runner=_FailingTestRunner(),
            tokens=rt.tokens,
            hooks=DispatcherHooks(
                pause_guard=rt.pause,
                transport=FakeEventTransport(),
                repo=rt.repo,
                on_shift_settled_async=sig_svc.record_shift_signals_and_cluster,
                clock=clock,
            ),
        )
        for idx in range(3):
            clock.advance_seconds(30)
            with rt.state.begin_write() as uow:
                uow.scheduler.enqueue_inbox_idempotent(
                    InboxItemRecord(
                        item_id=f"in-disp-{idx}",
                        agent_id="ceo",
                        event_id=f"ev-disp-{idx}",
                        topic="work.assigned",
                        event_payload_json=json.dumps({"work_id": work.work_id}),
                        priority=1,
                        state="queued",
                        attempt_count=0,
                        next_attempt_at_ns=clock.now_ns(),
                        created_at_ns=clock.now_ns(),
                        updated_at_ns=clock.now_ns(),
                    )
                )
                uow.commit()
            outcome = await dispatcher.dispatch_agent("ceo", authorized_actions=("work.list",))
            assert outcome.dispatched is True

        with rt.state.begin_read() as ro:
            clusters = ro.signals.list(category="friction", status="open", limit=10)
        assert len(clusters) == 1
        meta = json.loads(clusters[0].details_json)
        assert meta["shift_count"] == 3
        assert meta.get("remediation_work_id")

        # Hook errors are isolated and never fail shift settlement.
        async def _boom(_shift_id: str) -> None:
            raise RuntimeError("signal sink offline")

        clock.advance_seconds(30)
        with rt.state.begin_write() as uow:
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    item_id="in-disp-boom",
                    agent_id="ceo",
                    event_id="ev-disp-boom",
                    topic="work.assigned",
                    event_payload_json=json.dumps({"work_id": work.work_id}),
                    priority=1,
                    state="queued",
                    attempt_count=0,
                    next_attempt_at_ns=clock.now_ns(),
                    created_at_ns=clock.now_ns(),
                    updated_at_ns=clock.now_ns(),
                )
            )
            uow.commit()
        broken_disp = CompanyDispatcher(
            state=rt.state,
            config_provider=lambda: rt.config_manager.get().config,
            runner=_FailingTestRunner(),
            tokens=rt.tokens,
            hooks=DispatcherHooks(
                pause_guard=rt.pause,
                transport=FakeEventTransport(),
                repo=rt.repo,
                on_shift_settled_async=_boom,
                clock=clock,
            ),
        )
        isolated = await broken_disp.dispatch_agent("ceo", authorized_actions=("work.list",))
        assert isolated.dispatched is True
    finally:
        rt.state.close()


@pytest.mark.asyncio
async def test_scorecard_agent_scope_isolation_and_signal_store_race_fallbacks(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = await _bootstrap_runtime(tmp_path)
    try:
        t0 = 1_700_000_000_000_000_000
        clock = _FixedClock(t0 + 2 * _DAY_NS)
        rt.agents.hire(
            HireAgentInput("analyst", "Analyze", "default", "board:owner", name="Analyst")
        )
        w_ceo, _ = await rt.work_board.create_item(
            CreateWorkInput(title="CEO work", description="d", created_by="ceo", assignee_id="ceo")
        )
        w_an, _ = await rt.work_board.create_item(
            CreateWorkInput(
                title="Analyst work", description="d", created_by="ceo", assignee_id="analyst"
            )
        )
        with rt.state.begin_write() as uow:
            assert uow._conn is not None
            for wid in (w_ceo.work_id, w_an.work_id):
                uow._conn.execute(
                    sa.text(
                        "UPDATE work_items SET created_at_ns=:c, updated_at_ns=:d, "
                        "completed_at_ns=:d, status='done', outcome_status='met' WHERE work_id=:w"
                    ),
                    {"c": t0, "d": t0 + 3600_000_000_000, "w": wid},
                )
            uow.commit()
        _seed_shift(
            rt.state, shift_id="sh-ceo", agent_id="ceo", work_id=w_ceo.work_id, started_at_ns=t0
        )
        _seed_usage(
            rt.state,
            usage_id="u-ceo",
            shift_id="sh-ceo",
            recorded_at_ns=t0 + 10,
            input_tokens=100,
            output_tokens=50,
            cost_minor=100,
        )
        sc_ceo = compute_scorecard(rt.state, agent_id="ceo", window_days=7, clock=clock)
        assert sc_ceo["throughput"]["verified_outcomes"] == 1
        assert sc_ceo["throughput"]["cost_per_verified_outcome_minor"] == 100.0
        assert sc_ceo["attribution"]["outcome_attribution"]["met"]["work_count"] == 1

        # SqlSignalStore.upsert_active handles IntegrityError race and mid-update resolution.
        rec_a = OperationalSignalRecord(
            signal_id="sig-race-a",
            category="alert",
            severity="warning",
            dedupe_key="race:key",
            summary="First",
            detected_at_ns=10,
            updated_at_ns=10,
        )
        rec_b = OperationalSignalRecord(
            signal_id="sig-race-b",
            category="alert",
            severity="danger",
            dedupe_key="race:key",
            summary="Second",
            detected_at_ns=20,
            updated_at_ns=20,
        )
        with rt.state.begin_write() as uow:
            uow.signals.upsert_active(rec_a)
            orig_get_active = uow.signals.get_active_by_dedupe_key
            first_call = True

            def _sim_race(key: str) -> OperationalSignalRecord | None:
                nonlocal first_call
                if first_call:
                    first_call = False
                    return None
                return orig_get_active(key)

            monkeypatch.setattr(uow.signals, "get_active_by_dedupe_key", _sim_race)
            merged, created = uow.signals.upsert_active(rec_b)
            assert created is False
            assert merged.signal_id == "sig-race-a"
            assert merged.severity == "danger"
            monkeypatch.setattr(uow.signals, "get_active_by_dedupe_key", orig_get_active)

            # Mid-update concurrent resolution (rowcount == 0) inserts fresh active signal.
            orig_upd = uow.signals._update_existing_active

            def _sim_resolved(
                existing: OperationalSignalRecord, record: OperationalSignalRecord
            ) -> OperationalSignalRecord | None:
                uow.signals.resolve(existing.signal_id, resolved_by="board:owner", now_ns=25)
                return orig_upd(existing, record)

            monkeypatch.setattr(uow.signals, "_update_existing_active", _sim_resolved)
            fresh, created_fresh = uow.signals.upsert_active(rec_b)
            assert created_fresh is True
            assert fresh.signal_id == "sig-race-b"
            uow.commit()
    finally:
        rt.state.close()


@pytest.mark.asyncio
async def test_l5_live_gate_evaluates_proposed_connector_and_exact_signal_counts(
    tmp_path: pathlib.Path,
) -> None:
    rt = await _bootstrap_runtime(tmp_path)
    try:
        await _elevate_company_to_level(rt, target="L5")
        admin = TestClient(rt.server.admin_app)
        assert admin.get("/v1/admin/readiness").json()["level"] == "L5"

        # 1. Sandbox connector with allow_http/allow_private_ips is valid while sandbox,
        #    but promoting it to live MUST fail closed (409) against proposed connector state!
        sbx_insecure = {
            "name": "insecure_promote",
            "adapter_type": "http_webhook",
            "ledger_authority": "none",
            "target_binding": {"account_label": "insecure-acct", "resource_scopes": []},
            "auth_kind": "none",
            "inbound_mode": "none",
            "config": {"health_url": "http://127.0.0.1:9999/health"},
            "call_policy": {
                "allowed_hosts": ["127.0.0.1"],
                "allow_http": True,
                "allow_private_ips": True,
                "rate_limit_rpm": 60,
            },
        }
        assert admin.post("/v1/admin/connectors", json=sbx_insecure).status_code == 201
        assert admin.get("/v1/admin/readiness").json()["level"] == "L5"
        blocked_promote = admin.patch(
            "/v1/admin/connectors/insecure_promote", json={"ledger_authority": "authoritative"}
        )
        assert blocked_promote.status_code == 409
        assert "connector_egress_safe" in blocked_promote.json()["detail"]

        # 2. Brand-new authoritative registration with insecure egress MUST also fail closed at L5!
        blocked_new = admin.post(
            "/v1/admin/connectors",
            json={
                **sbx_insecure,
                "name": "insecure_new_live",
                "ledger_authority": "authoritative",
            },
        )
        assert blocked_new.status_code == 409
        assert "connector_egress_safe" in blocked_new.json()["detail"]

        # 3. Older open alert/danger signal buried behind >200 newer open delight signals
        #    MUST still be counted exactly and block L5 live promotion!
        base_ts = 1_700_000_000_000_000_000
        with rt.state.begin_write() as uow:
            uow.signals.upsert_active(
                OperationalSignalRecord(
                    signal_id="sig-old-alert",
                    category="alert",
                    severity="danger",
                    dedupe_key="alert:old:buried",
                    resource_ref="company:all",
                    status="open",
                    summary="Old buried danger alert",
                    detected_at_ns=base_ts,
                    updated_at_ns=base_ts,
                )
            )
            for idx in range(205):
                ts = base_ts + (idx + 1) * 1_000_000
                uow.signals.upsert_active(
                    OperationalSignalRecord(
                        signal_id=f"sig-delight-{idx}",
                        category="delight",
                        severity="info",
                        dedupe_key=f"delight:flood:{idx}",
                        resource_ref=f"work:w-{idx}",
                        status="open",
                        summary=f"Delight {idx}",
                        detected_at_ns=ts,
                        updated_at_ns=ts,
                    )
                )
            uow.commit()
        assert rt.readiness is not None
        rep = rt.readiness.evaluate(include_custom=False)
        assert rep.level != "L5"
        checks_by_id = {c.check_id: c for c in rep.checks}
        assert checks_by_id["zero_open_danger_signals"].status == "failed"
        assert checks_by_id["zero_unresolved_friction_or_alerts"].status == "failed"
        blocked_secure = admin.post(
            "/v1/admin/connectors",
            json={
                "name": "secure_live_blocked",
                "adapter_type": "http_webhook",
                "ledger_authority": "authoritative",
                "target_binding": {"account_label": "secure-prod", "resource_scopes": []},
                "config": {"health_url": "https://api.example.test/health"},
                "call_policy": {"allowed_hosts": ["api.example.test"], "rate_limit_rpm": 60},
            },
        )
        assert blocked_secure.status_code == 409
    finally:
        rt.state.close()


@pytest.mark.asyncio
async def test_effectiveness_verdict_shelf_life_word_boundary_intents_and_recent_entries(
    tmp_path: pathlib.Path,
) -> None:
    rt = await _bootstrap_runtime(tmp_path)
    try:
        t0 = 1_700_000_000_000_000_000
        clock = _FixedClock(t0 + 6 * _DAY_NS)
        w_price, _ = await rt.work_board.create_item(
            CreateWorkInput(
                title="Build pricing page",
                description="Implement financial reporting and ship latest release",
                created_by="ceo",
                assignee_id="ceo",
            )
        )
        w_ci, _ = await rt.work_board.create_item(
            CreateWorkInput(
                title="Fix CI pipeline",
                description="Stabilize build runner",
                created_by="ceo",
                assignee_id="ceo",
            )
        )
        w_qa, _ = await rt.work_board.create_item(
            CreateWorkInput(
                title="Add unit tests and QA suite",
                description="Verify release",
                created_by="ceo",
                assignee_id="ceo",
            )
        )
        done_ns = t0 + 1 * _DAY_NS
        met_ns = t0 + 2 * _DAY_NS
        missed_ns = t0 + 5 * _DAY_NS
        with rt.state.begin_write() as uow:
            assert uow._conn is not None
            uow._conn.execute(
                sa.text(
                    "UPDATE work_items SET created_at_ns=:c, updated_at_ns=:d, "
                    "completed_at_ns=:d, status='done', outcome_status='missed' WHERE work_id=:w"
                ),
                {"c": t0, "d": done_ns, "w": w_price.work_id},
            )
            uow.collab.add_work_entry(
                WorkEntryRecord(
                    entry_id=0,
                    work_id=w_price.work_id,
                    author_id="board:owner",
                    kind="outcome",
                    body="Initial outcome met",
                    meta_json=json.dumps({"verdict": "met"}),
                    created_at_ns=met_ns,
                )
            )
            uow.collab.add_work_entry(
                WorkEntryRecord(
                    entry_id=0,
                    work_id=w_price.work_id,
                    author_id="board:owner",
                    kind="outcome",
                    body="Later outcome missed",
                    meta_json=json.dumps({"verdict": "missed"}),
                    created_at_ns=missed_ns,
                )
            )
            uow.commit()
        _seed_shift(rt.state, shift_id="sh-price", work_id=w_price.work_id, started_at_ns=t0 + 10)
        _seed_shift(rt.state, shift_id="sh-ci", work_id=w_ci.work_id, started_at_ns=t0 + 20)
        _seed_shift(rt.state, shift_id="sh-qa", work_id=w_qa.work_id, started_at_ns=t0 + 30)

        sc = compute_scorecard(rt.state, window_days=7, clock=clock)
        # Shelf life uses verdict='missed' at t+5d minus done at t+1d = 4.0 days (not met at t+2d!).
        assert sc["throughput"]["deliverable_shelf_life_days"] == 4.0
        intents = sc["strategic_output"]["by_intent"]
        assert intents["core_value_delivery"]["count"] == 1
        assert intents["org_and_tooling"]["count"] == 1
        assert intents["quality_and_verification"]["count"] == 1

        # Work with >200 historical entries still surfaces recent review_feedback anomalies!
        w_many, _ = await rt.work_board.create_item(
            CreateWorkInput(
                title="Long-running initiative",
                description="d",
                created_by="ceo",
                assignee_id="ceo",
            )
        )
        with rt.state.begin_write() as uow:
            for idx in range(210):
                uow.collab.add_work_entry(
                    WorkEntryRecord(
                        entry_id=0,
                        work_id=w_many.work_id,
                        author_id="agent:ceo",
                        kind="comment",
                        body=f"Historical note {idx}",
                        created_at_ns=t0 + idx * 1_000,
                    )
                )
            uow.commit()
        _seed_shift(
            rt.state,
            shift_id="sh-many-ok",
            work_id=w_many.work_id,
            status="succeeded",
            started_at_ns=t0 + 500_000,
            finished_at_ns=t0 + 600_000,
        )
        with rt.state.begin_write() as uow:
            for idx in range(2):
                uow.collab.add_work_entry(
                    WorkEntryRecord(
                        entry_id=0,
                        work_id=w_many.work_id,
                        author_id="agent:reviewer",
                        kind="review_feedback",
                        body=f"Recent feedback {idx}",
                        created_at_ns=t0 + 700_000 + idx * 1_000,
                    )
                )
            uow.commit()
        _seed_shift(
            rt.state,
            shift_id="sh-many-latest",
            work_id=w_many.work_id,
            status="succeeded",
            started_at_ns=t0 + 800_000,
            finished_at_ns=t0 + 900_000,
        )
        check = is_anomalous_shift(rt.state, "sh-many-latest")
        assert check is not None
        assert check.anomalous is True
        assert "repeated_review_feedback" in check.reasons
    finally:
        rt.state.close()


@pytest.mark.asyncio
async def test_cluster_resolution_cutoff_by_key_semantic_prompt_and_grounded_recovery(
    tmp_path: pathlib.Path,
) -> None:
    rt = await _bootstrap_runtime(tmp_path)
    try:
        # 1. Custom semantic_prompt preserves its prompt in both check detail and grader context.
        _commit_repo_file(
            rt,
            ".sourdough/readiness_criteria.json",
            json.dumps(
                {
                    "criteria": [
                        {
                            "id": "custom_sem_prompt",
                            "kind": "semantic_prompt",
                            "title": "Board Risk Review",
                            "prompt": "Confirm incident escalation contacts are listed in CHARTER.",
                        }
                    ]
                }
            ),
        )
        spy_grader = _SpyReadinessGrader()
        r_svc = ReadinessService(
            state=rt.state,
            config_provider=lambda: rt.config_manager.get().config,
            repo=rt.repo,
            hooks=ReadinessServiceHooks(semantic_grader=spy_grader),
        )
        r_svc.evaluate(include_custom=True, persist_report=False)
        assert len(spy_grader.calls) == 2
        custom_call = spy_grader.calls[1]
        assert custom_call["context"]["custom_semantic_prompts"]["custom_sem_prompt"] == (
            "Confirm incident escalation contacts are listed in CHARTER."
        )
        _commit_repo_file(
            rt,
            ".sourdough/readiness_criteria.json",
            json.dumps(
                {
                    "criteria": [
                        {
                            "id": "custom_sem_prompt",
                            "kind": "semantic_prompt",
                            "title": "Board Risk Review",
                            "prompt": "Confirm quarterly disaster-recovery drills are documented.",
                        }
                    ]
                }
            ),
        )
        r_svc.evaluate(include_custom=True, persist_report=False)
        assert spy_grader.calls[3]["context"]["custom_semantic_prompts"]["custom_sem_prompt"] == (
            "Confirm quarterly disaster-recovery drills are documented."
        )

        # 2. Semantic classifier returning delight/error_recovery on a FAILED shift is rejected.
        class _UngroundedDelightClassifier:
            def classify(
                self, scrubbed_bundle: Mapping[str, Any]
            ) -> Sequence[ClassifiedShiftSignal]:
                del scrubbed_bundle
                return (
                    ClassifiedShiftSignal(
                        category="delight",
                        kind="error_recovery",
                        root_cause="hallucinated_recovery",
                        resource_ref="work:w-fail",
                        summary="Model claimed clean recovery on failed shift",
                        crystallize_skill_candidate=True,
                    ),
                )

        t0 = 1_700_000_000_000_000_000
        clock = _FixedClock(t0 + 10_000)
        events = FakeEventTransport()

        sig_svc = SignalService(
            state=rt.state,
            hooks=SignalServiceHooks(
                work_board=rt.work_board,
                config_provider=lambda: rt.config_manager.get().config,
                audit=rt.audit,
                transport=events,
                semantic_classifier=_UngroundedDelightClassifier(),
                clock=clock,
            ),
        )
        _seed_shift(
            rt.state,
            shift_id="sh-failed-ungrounded",
            status="failed",
            started_at_ns=t0,
            finished_at_ns=t0 + 100,
        )
        fail_res = await sig_svc.record_shift_signals_and_cluster("sh-failed-ungrounded")
        assert fail_res.delight_signals == ()
        with rt.state.begin_read() as ro:
            assert ro.signals.list(category="delight", limit=20) == []

        # 3. Cluster resolution cutoff uses exact dedupe_key even behind >100 resolved clusters,
        #    and cluster persistence publishes a signal.friction_cluster SSE event!
        cluster_key = "friction:cluster:tool_retry:connector:billing"
        sig_payload = ClassifiedShiftSignal(
            category="friction",
            kind="connector_friction",
            root_cause="tool_retry",
            resource_ref="connector:billing",
            summary="Billing retry friction",
        )
        for idx in range(3):
            sid = f"sh-cl-pre-{idx}"
            ts = t0 + (idx + 1) * 1_000_000
            _seed_shift(rt.state, shift_id=sid, started_at_ns=ts - 100, finished_at_ns=ts)
            clock.current_ns = ts
            await sig_svc.record_shift_signals_and_cluster(sid, explicit_signals=(sig_payload,))
        assert any(ev.topic == "signal.friction_cluster" for ev in events.events)
        with rt.state.begin_read() as ro:
            cl = ro.signals.get_active_by_dedupe_key(cluster_key)
        assert cl is not None
        clock.current_ns = t0 + 5_000_000
        sig_svc.resolve_signal(cl.signal_id, actor_id="board:owner", note="Fixed billing retries")
        # Bury the resolved cluster behind 105 newer resolved friction signals.
        with rt.state.begin_write() as uow:
            for idx in range(105):
                ts = t0 + 6_000_000 + idx * 1_000
                rec = OperationalSignalRecord(
                    signal_id=f"sig-other-res-{idx}",
                    category="friction",
                    severity="warning",
                    dedupe_key=f"friction:cluster:other:{idx}",
                    resource_ref=f"res:{idx}",
                    status="resolved",
                    summary=f"Other resolved {idx}",
                    detected_at_ns=ts,
                    updated_at_ns=ts,
                    resolved_at_ns=ts,
                )
                uow.signals.upsert_active(rec)
            uow.commit()
        # One single new sample after resolution MUST NOT reopen the resolved cluster!
        post_ts = t0 + 9_000_000
        _seed_shift(
            rt.state, shift_id="sh-cl-post-1", started_at_ns=post_ts - 100, finished_at_ns=post_ts
        )
        clock.current_ns = post_ts
        after_one = await sig_svc.record_shift_signals_and_cluster(
            "sh-cl-post-1", explicit_signals=(sig_payload,)
        )
        assert after_one.clusters_triggered == ()
        with rt.state.begin_read() as ro:
            assert ro.signals.get_active_by_dedupe_key(cluster_key) is None
    finally:
        rt.state.close()
