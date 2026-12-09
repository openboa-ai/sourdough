"""Tests for domain-agnostic validation, dual-direction governance, approvals, budgets & routing."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig
from pydantic import BaseModel
from starlette.testclient import TestClient
from tests.fakes.events import FakeEventTransport

from sourdough.company.admin import AdminHandlerDeps, BootstrapDeps, CompanyAdminHandler
from sourdough.company.admin.operations import AdminAuditDeps, CompanyAdminAuditOps
from sourdough.company.admin.production import AdminProductionDeps, CompanyAdminProductionOps
from sourdough.company.artifacts import ArtifactService
from sourdough.company.budgets import BudgetGuardDeps, CompanyBudgetGuard
from sourdough.company.connectors import (
    AppViewRegistry,
    AppViewRegistryDeps,
    ConnectorService,
    ConnectorServiceHooks,
    RegisterConnectorInput,
)
from sourdough.company.dispatch import (
    CompanyDispatcher,
    DispatcherHooks,
    ShiftRoutingInput,
    WakeContextOptions,
    build_wake_context_md,
    select_shift_execution_profile,
)
from sourdough.company.gateway import ActionGateway, ActionGatewayHooks
from sourdough.company.governance import (
    AccessRequest,
    AgentService,
    AgentServiceHooks,
    ApprovalRequestInput,
    ApprovalService,
    ApprovalServiceHooks,
    AuditService,
    BindPolicyInput,
    HireAgentInput,
    OperationalPauseService,
    PolicyService,
    PolicyServiceHooks,
    ResolvedBinding,
    clamp_operating_defaults,
    classify_control,
    evaluate_access,
    verify_non_escalating_delegation,
)
from sourdough.company.handlers import CoreCatalogDeps, build_core_action_catalog
from sourdough.company.ledger import LedgerService
from sourdough.company.ledger.service import LedgerLegInput, ManualTransactionInput
from sourdough.company.mission_budgets import (
    build_shift_budget_notice,
    evaluate_effective_mission_budget,
)
from sourdough.company.scheduler import TimerScheduler
from sourdough.company.work import (
    AddWorkEntryInput,
    CreateWorkInput,
    PublishCoordinator,
    PublishFlowInput,
    UpdateWorkInput,
    WorkBoardHooks,
    WorkBoardService,
    WorkValidationDeps,
    WorkValidationService,
)
from sourdough.foundation.config import ConfigManager, ExecutionProfileConfig
from sourdough.foundation.contracts.connector import (
    ActionInvokeRequest,
    AuthContext,
    ConnectorActionSpec,
    ConnectorCapabilities,
    ConnectorViewSpec,
    HealthStatus,
    HttpClient,
    InvokeSucceeded,
    NormalizedInboundEvent,
    RawWebhookRequest,
    ReconcileOutcome,
    ReconcileUnsupported,
)
from sourdough.foundation.contracts.execution import ShiftExecutionInput, ShiftExecutionResult
from sourdough.foundation.contracts.proxy import ActionCallRequest, ShiftPrincipal
from sourdough.foundation.contracts.repos import (
    BranchCheckOutcome,
    BranchVerificationReport,
    RepoWriteRequest,
)
from sourdough.foundation.contracts.state_models import (
    ApprovalRequestRecord,
    ConnectorOutboxRecord,
    InboxItemRecord,
    PolicyBindingRecord,
    PolicyStatementRecord,
    ShiftRecord,
    UsageRecord,
)
from sourdough.foundation.errors import (
    PolicyDeniedError,
    PreconditionFailedError,
    ValidationFailedError,
)
from sourdough.foundation.protected_paths import DEFAULT_PROTECTED_PATHS, ORACLE_PATH_GLOB
from sourdough.foundation.storage import CORE_METADATA, SqlStateStore
from sourdough.runtime.proxy import (
    AdminIngressDeps,
    LlmProxyOptions,
    LlmProxyService,
    ProviderEndpoint,
    SandboxProxyDeps,
    ShiftTokenRegistry,
    ShiftUsageTracker,
    create_admin_ingress_app,
    create_sandbox_proxy_app,
)
from sourdough.runtime.repos import LocalGitRepoStore
from sourdough.runtime.secrets import FileSecretStore

ALEMBIC_DIR = (
    pathlib.Path(__file__).resolve().parents[2]
    / "src"
    / "sourdough"
    / "foundation"
    / "storage"
    / "alembic"
)


class _Clock:
    def __init__(self, start_ns: int = 1_700_000_000_000_000_000) -> None:
        self.now = start_ns

    def now_ns(self) -> int:
        return self.now


class _EmptyCfg(BaseModel):
    pass


class _DemoConnectorAdapter:
    adapter_type = "demo"
    plugin_api_version = 1

    def __init__(self) -> None:
        self.capabilities = ConnectorCapabilities()
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def config_schema(self) -> type[BaseModel]:
        return _EmptyCfg

    def oauth_config(self, config: Any = None) -> None:
        del config
        return None

    async def health_check(
        self, config: Any, *, http: HttpClient, auth: AuthContext | None
    ) -> HealthStatus:
        del config, http, auth
        return HealthStatus(ok=True, detail="ok")

    async def list_actions(
        self, config: Any, *, http: HttpClient, auth: AuthContext | None
    ) -> Sequence[ConnectorActionSpec]:
        del config, http, auth
        return (
            ConnectorActionSpec(
                name="status",
                summary="Read-only status check",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                read_only_hint=True,
                destructive_hint=False,
            ),
            ConnectorActionSpec(
                name="send",
                summary="Mutating external send",
                input_schema={
                    "type": "object",
                    "properties": {"target": {"type": "string"}, "amount": {"type": "integer"}},
                    "required": ["target"],
                    "additionalProperties": False,
                },
                read_only_hint=False,
            ),
        )

    async def invoke(
        self,
        config: Any,
        request: ActionInvokeRequest,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> InvokeSucceeded:
        del config, http, auth
        self.calls.append((request.action_name, dict(request.args)))
        if request.action_name == "status":
            return InvokeSucceeded(
                data={"status": "settled", "metrics": {"cleared": 42, "tags": ["ok", "verified"]}}
            )
        return InvokeSucceeded(
            data={
                "sent": True,
                "target": request.args.get("target"),
                "amount": request.args.get("amount"),
            }
        )

    async def reconcile(
        self,
        config: Any,
        idempotency_key: str,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> ReconcileOutcome:
        del config, idempotency_key, http, auth
        return ReconcileUnsupported()

    async def parse_webhook(
        self,
        config: Any,
        raw_request: RawWebhookRequest,
        *,
        webhook_auth: AuthContext | None,
    ) -> Sequence[NormalizedInboundEvent]:
        del config, raw_request, webhook_auth
        return ()

    def list_views(self, config: Any = None) -> Sequence[ConnectorViewSpec]:
        del config
        return (
            ConnectorViewSpec(
                view_id="summary_view",
                title="Summary",
                layout="json",
                ttl_seconds=0,
                auth_mode="none",
            ),
        )

    async def fetch_view(
        self,
        config: Any,
        view_id: str,
        params: Mapping[str, Any],
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> Mapping[str, Any]:
        del config, params, http, auth
        if view_id == "summary_view":
            return {
                "status": "ready",
                "items": [{"score": 95, "tag": "alpha"}],
                "label": "non_numeric",
            }
        return {}


class _StubBranchVerifier:
    def __init__(self, *, passed: bool = True, raw_output: str = "") -> None:
        self.passed = passed
        self.raw_output = raw_output
        self.calls: list[tuple[str, str]] = []

    def verify_branch(
        self,
        *,
        branch: str,
        commit_sha: str,
        checks_manifest_raw: bytes,
        changed_files: Sequence[str],
    ) -> BranchVerificationReport:
        del checks_manifest_raw, changed_files
        self.calls.append((branch, commit_sha))
        return BranchVerificationReport(
            branch=branch,
            commit_sha=commit_sha,
            passed=self.passed,
            checks=(
                BranchCheckOutcome(
                    name="held_out_oracle",
                    passed=self.passed,
                    exit_code=0 if self.passed else 1,
                    timed_out=False,
                    duration_ms=12,
                    output_tail=self.raw_output,
                ),
            ),
            summary="Oracle passed" if self.passed else "Oracle failed",
        )


class _CapturingRunner:
    def __init__(self) -> None:
        self.inputs: list[ShiftExecutionInput] = []

    async def run_shift(self, inp: ShiftExecutionInput) -> ShiftExecutionResult:
        self.inputs.append(inp)
        return ShiftExecutionResult(shift_id=inp.shift_id, status="succeeded", summary="done")

    async def interrupt_shift(self, agent_id: str, shift_id: str) -> bool:
        del agent_id, shift_id
        return True


@dataclass
class _Harness:
    tmp_path: pathlib.Path
    clock: _Clock
    cfg_mgr: ConfigManager
    state: SqlStateStore
    repo: LocalGitRepoStore
    secrets: FileSecretStore
    transport: FakeEventTransport
    audit: AuditService
    pause: OperationalPauseService
    policies: PolicyService
    agents: AgentService
    work_board: WorkBoardService
    ledger: LedgerService
    artifacts: ArtifactService
    adapter: _DemoConnectorAdapter
    connectors: ConnectorService
    verifier: _StubBranchVerifier
    validation: WorkValidationService
    approvals: ApprovalService
    publish: PublishCoordinator
    budget_guard: CompanyBudgetGuard
    gateway: ActionGateway
    admin_prod: CompanyAdminProductionOps
    admin_audit: CompanyAdminAuditOps
    tokens: ShiftTokenRegistry
    admin_client: TestClient
    proxy_client: TestClient

    def close(self) -> None:
        self.state.close()


def _build_harness(tmp_path: pathlib.Path, *, oracle_output: str = "") -> _Harness:
    clock = _Clock()
    data_dir = tmp_path / "data"
    cfg_mgr = ConfigManager(data_dir / "config.json", environ={})
    state = SqlStateStore.from_data_dir(data_dir)
    repo = LocalGitRepoStore(data_dir / "repo.git")
    repo.ensure_repo(
        initial_files={
            "CHARTER.md": b"# Charter\n",
            ".sourdough/checks.json": json.dumps(
                {
                    "schema_version": 1,
                    "require_verification_for_merge": False,
                    "checks": [
                        {
                            "name": "held_out_oracle",
                            "argv": ["python3", ".sourdough/oracles/check.py"],
                            "paths_glob": ["**"],
                            "oracle": True,
                        }
                    ],
                }
            ).encode("utf-8"),
            ".sourdough/oracles/check.py": b"SECRET_ORACLE_EXPECTATION = 'top_secret_42'\n",
        }
    )
    secrets = FileSecretStore(data_dir / "secrets")
    transport = FakeEventTransport()
    audit = AuditService(state, clock=clock)
    pause = OperationalPauseService(state_path=data_dir / "pause.json")
    policies = PolicyService(
        state=state,
        config_provider=cfg_mgr.current_config,
        hooks=PolicyServiceHooks(audit=audit, clock=clock),
    )
    budget_guard = CompanyBudgetGuard(
        BudgetGuardDeps(
            state=state,
            config_mgr=cfg_mgr,
            pause=pause,
            transport=transport,
            audit=audit,
            clock=clock,
        )
    )
    agents = AgentService(
        state=state,
        config_provider=cfg_mgr.current_config,
        hooks=AgentServiceHooks(repo=repo, audit=audit, budget_guard=budget_guard, clock=clock),
    )
    work_board = WorkBoardService(
        state=state,
        transport=transport,
        clock=clock,
        hooks=WorkBoardHooks(
            config_provider=cfg_mgr.current_config, repo=repo, audit=audit, policies=policies
        ),
    )
    ledger = LedgerService(state=state, config_provider=cfg_mgr.current_config, clock=clock)
    artifacts = ArtifactService(state=state, data_dir=data_dir, clock=clock)
    adapter = _DemoConnectorAdapter()
    connectors = ConnectorService(
        state=state,
        secrets=secrets,
        transport=transport,
        adapters={"demo": adapter},
        hooks=ConnectorServiceHooks(
            audit=audit,
            pause_guard=pause,
            policies=policies,
            repo=repo,
            config_provider=cfg_mgr.current_config,
            clock=clock,
        ),
    )
    verifier = _StubBranchVerifier(passed=True, raw_output=oracle_output)
    validation = WorkValidationService(
        WorkValidationDeps(
            state=state,
            config_provider=cfg_mgr.current_config,
            repo=repo,
            branch_verifier=verifier,
            connectors=connectors,
            policies=policies,
            pause_guard=pause,
            audit=audit,
            clock=clock,
        )
    )
    catalog_ref: dict[str, Any] = {}

    async def _exec_local(
        action: str, args: Mapping[str, Any], approver_id: str, requester_id: str
    ) -> Mapping[str, Any]:
        del requester_id
        spec = catalog_ref[action]
        out: Mapping[str, Any] = await spec.handler(
            ActionCallRequest(actor_id=approver_id, action=action, args=dict(args))
        )
        return out

    approvals = ApprovalService(
        state=state,
        policies=policies,
        hooks=ApprovalServiceHooks(
            config_mgr=cfg_mgr,
            transport=transport,
            audit=audit,
            local_executor=_exec_local,
            clock=clock,
        ),
    )
    timers = TimerScheduler(state=state, transport=transport, pause_guard=pause, clock=clock)
    publish = PublishCoordinator(
        state=state,
        config_provider=cfg_mgr.current_config,
        repo=repo,
        work_board=work_board,
        transport=transport,
        branch_verifier=verifier,
        clock=clock,
    )
    catalog = build_core_action_catalog(
        CoreCatalogDeps(
            state=state,
            config_provider=cfg_mgr.current_config,
            repo=repo,
            pause=pause,
            policies=policies,
            agents=agents,
            work_board=work_board,
            timers=timers,
            ledger=ledger,
            publish_coordinator=publish,
            transport=transport,
            artifacts=artifacts,
            approvals=approvals,
            validation=validation,
            clock=clock,
        )
    )
    catalog_ref.update(catalog)
    gateway = ActionGateway(
        catalog=catalog,
        policies=policies,
        pause=pause,
        connector_bridge=connectors,
        hooks=ActionGatewayHooks(
            audit=audit,
            approvals=approvals,
            budget_notice_provider=lambda aid, sid: build_shift_budget_notice(
                state, budget_guard, actor_id=aid, shift_id=sid
            ),
        ),
    )
    admin_prod = CompanyAdminProductionOps(
        AdminProductionDeps(
            state=state,
            repo=repo,
            config_mgr=cfg_mgr,
            pause=pause,
            work_board=work_board,
            connectors=connectors,
            publish_coordinator=publish,
            transport=transport,
            audit=audit,
            approvals=approvals,
            validation=validation,
            clock=clock,
        )
    )
    admin_audit = CompanyAdminAuditOps(
        AdminAuditDeps(state=state, repo=repo, transport=transport, audit=audit, clock=clock)
    )
    admin_handler = CompanyAdminHandler(
        AdminHandlerDeps(
            config_mgr=cfg_mgr,
            state=state,
            repo=repo,
            pause=pause,
            connectors=connectors,
            bootstrap_deps=BootstrapDeps(
                state=state,
                repo=repo,
                policies=policies,
                agents=agents,
                work_board=work_board,
                timers=timers,
                audit=audit,
                config_provider=cfg_mgr.current_config,
            ),
            transport=transport,
            audit=audit,
        )
    )
    tokens = ShiftTokenRegistry()
    admin_app = create_admin_ingress_app(
        AdminIngressDeps(
            admin=admin_handler,
            admin_audit=admin_audit,
            admin_prod=admin_prod,
            dispatcher=gateway,
        )
    )
    proxy_app = create_sandbox_proxy_app(
        SandboxProxyDeps(
            tokens=tokens,
            dispatcher=gateway,
            bare_repo_path=data_dir / "repo.git",
            repo_write_lock=threading.Lock(),
        )
    )
    return _Harness(
        tmp_path=tmp_path,
        clock=clock,
        cfg_mgr=cfg_mgr,
        state=state,
        repo=repo,
        secrets=secrets,
        transport=transport,
        audit=audit,
        pause=pause,
        policies=policies,
        agents=agents,
        work_board=work_board,
        ledger=ledger,
        artifacts=artifacts,
        adapter=adapter,
        connectors=connectors,
        verifier=verifier,
        validation=validation,
        approvals=approvals,
        publish=publish,
        budget_guard=budget_guard,
        gateway=gateway,
        admin_prod=admin_prod,
        admin_audit=admin_audit,
        tokens=tokens,
        admin_client=TestClient(admin_app),
        proxy_client=TestClient(proxy_app),
    )


def _grant_actions(
    h: _Harness,
    *,
    subject_id: str,
    name: str,
    statements: Sequence[PolicyStatementRecord],
    binding_kind: str = "grant",
) -> str:
    pol = h.policies.upsert_policy(
        name=name, description=name, statements=list(statements), actor_id="board:owner"
    )
    h.policies.bind_policy(
        BindPolicyInput(
            subject_id=subject_id,
            policy_id=pol.policy_id,
            binding_kind=binding_kind,  # type: ignore[arg-type]
            actor_id="board:owner",
        )
    )
    return pol.policy_id


def _push_branch_commit(
    repo_path: pathlib.Path,
    branch: str,
    files: Mapping[str, str],
    *,
    agent_id: str | None = None,
    bypass_hook: bool = True,
) -> tuple[int, str, str]:
    work = repo_path.parent / f"tmp-wt-{branch.replace('/', '_')}"
    if not work.exists():
        subprocess.run(["git", "clone", str(repo_path), str(work)], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(work), "config", "user.email", "dev@example.com"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(work), "config", "user.name", "Dev"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(work), "checkout", "-b", branch], check=True, capture_output=True
        )
    for rel, content in files.items():
        fp = work / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(work), "commit", "-m", "branch edit"],
        check=True,
        capture_output=True,
    )
    sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
    env = dict(os.environ)
    if bypass_hook:
        env["SOURDOUGH_BYPASS_HOOK"] = "1"
    else:
        env.pop("SOURDOUGH_BYPASS_HOOK", None)
        env["SOURDOUGH_PUSH_AGENT_ID"] = agent_id or "worker"
        env["SOURDOUGH_PUSH_AGENT_DIR"] = f"agents/{agent_id or 'worker'}"
        env["SOURDOUGH_PUSH_ACCESS"] = "rw"
        env["SOURDOUGH_DEFAULT_BRANCH"] = "main"
    proc = subprocess.run(
        ["git", "-C", str(work), "push", "origin", branch],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    return proc.returncode, sha, proc.stderr


# ---------------------------------------------------------------------------
# 1. Alembic 0009 -> 0010 Migration & policy_statements CHECK Upgrade
# ---------------------------------------------------------------------------


def test_alembic_0010_upgrade_downgrade_and_policy_check(tmp_path: pathlib.Path) -> None:
    assert len(CORE_METADATA.tables) == 22
    assert "approval_requests" in CORE_METADATA.tables
    assert "operational_signals" in CORE_METADATA.tables
    db_path = tmp_path / "mig0010.sqlite"
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(ALEMBIC_DIR))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    # Upgrade -> downgrade to 0009 (produces genuine pre-0010 schema with allow|deny CHECK!)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0009_artifacts_table")
    eng = sa.create_engine(f"sqlite:///{db_path}")
    try:
        insp_pre = sa.inspect(eng)
        assert "approval_requests" not in insp_pre.get_table_names()
        assert "validation_spec_json" not in {c["name"] for c in insp_pre.get_columns("work_items")}
        assert "router_reason" not in {c["name"] for c in insp_pre.get_columns("usage_records")}
        with eng.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO policies (policy_id, name, description, version, created_by, "
                    "created_at_ns, updated_at_ns) VALUES ('p1', 'p1', '', 1, 'board', 1, 1)"
                )
            )
            with pytest.raises(sa.exc.IntegrityError):
                conn.execute(
                    sa.text(
                        "INSERT INTO policy_statements (statement_id, policy_id, effect, "
                        "action_pattern, resource_pattern) "
                        "VALUES ('s-bad', 'p1', 'require_approval', 'connector.*', '*')"
                    )
                )
        command.upgrade(cfg, "head")
        insp = sa.inspect(eng)
        assert "approval_requests" in insp.get_table_names()
        idx_names = {idx["name"] for idx in insp.get_indexes("approval_requests")}
        assert {
            "idx_approval_requests_status_created",
            "idx_approval_requests_requester_status",
            "idx_approval_requests_work",
        } <= idx_names
        work_cols = {c["name"] for c in insp.get_columns("work_items")}
        assert {
            "validation_spec_json",
            "validation_status",
            "budget_usd_minor",
            "budget_tokens",
            "budget_max_shifts",
        } <= work_cols
        usage_cols = {c["name"] for c in insp.get_columns("usage_records")}
        assert "router_reason" in usage_cols

        with eng.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO policy_statements (statement_id, policy_id, effect, "
                    "action_pattern, resource_pattern) "
                    "VALUES ('s-ok', 'p1', 'require_approval', 'connector.*', '*')"
                )
            )
            fk_issues = conn.execute(sa.text("PRAGMA foreign_key_check")).fetchall()
            assert fk_issues == []
            with pytest.raises(sa.exc.IntegrityError):
                conn.execute(
                    sa.text(
                        "INSERT INTO work_items (work_id, kind, title, status, created_by, "
                        "version, created_at_ns, updated_at_ns, budget_usd_minor) "
                        "VALUES ('w-neg', 'work', 'neg', 'open', 'board', 1, 1, 1, -5)"
                    )
                )
            with pytest.raises(sa.exc.IntegrityError):
                conn.execute(
                    sa.text(
                        "INSERT INTO work_items (work_id, kind, title, status, created_by, "
                        "version, created_at_ns, updated_at_ns, validation_status) "
                        "VALUES ('w-bad-vs', 'work', 'bad', 'open', 'board', 1, 1, 1, 'bogus')"
                    )
                )

        with eng.begin() as conn:
            conn.execute(sa.text("DELETE FROM policy_statements WHERE statement_id = 's-ok'"))
        command.downgrade(cfg, "0009_artifacts_table")
        assert "approval_requests" not in sa.inspect(eng).get_table_names()
        command.upgrade(cfg, "head")
        assert "approval_requests" in sa.inspect(eng).get_table_names()
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# 2. Domain-Agnostic 5-Kind AssertionVerifier & Tamper-Proof Ownership
# ---------------------------------------------------------------------------


async def _seed_non_code_evidence(h: _Harness, work_id: str, connector_id: str) -> str:
    child, _ = await h.work_board.create_item(
        CreateWorkInput(title="Child step", created_by="board:owner", parent_id=work_id)
    )
    await h.work_board.update_item(
        UpdateWorkInput(
            work_id=child.work_id,
            expected_version=child.version,
            actor_id="board:owner",
            status="done",
        )
    )
    h.artifacts.store_blob(
        b"Q1 report",
        kind="report",
        title="Q1 Report",
        created_by="agent:worker",
        media_type="text/plain",
        work_id=work_id,
    )
    with h.state.begin_write() as uow:
        uow.scheduler.insert_shift(
            ShiftRecord(
                "sh-non-code-1",
                "worker",
                1,
                "[]",
                "succeeded",
                h.clock.now_ns(),
                finished_at_ns=h.clock.now_ns(),
                work_id=work_id,
            )
        )
        uow.connectors.prepare_outbox(
            ConnectorOutboxRecord(
                outbox_id="obx-1",
                idempotency_key="ik-1",
                request_hash="h1",
                connector_id=connector_id,
                action_name="connector.demo.send",
                actor_id="agent:worker",
                shift_id="sh-non-code-1",
                state="succeeded",
                attempt_count=1,
                request_redacted_json="{}",
                created_at_ns=h.clock.now_ns(),
                updated_at_ns=h.clock.now_ns(),
            )
        )
        # Strict SoD: self-approved DB row by assignee_id MUST NOT satisfy human_gate.
        uow.approvals.create(
            ApprovalRequestRecord(
                approval_id="apr-self-sod",
                requester_id="agent:worker",
                action="work.complete",
                resource=f"work:{work_id}",
                args_redacted_json="{}",
                args_hash="h-self",
                work_id=work_id,
                status="approved",
                decided_by="agent:worker",
                created_at_ns=1,
            )
        )
        uow.commit()
    req_rec, _ = await h.approvals.request_approval(
        ApprovalRequestInput(
            requester_id="agent:worker",
            action="work.complete",
            resource=f"work:{work_id}",
            args={"work_id": work_id},
            work_id=work_id,
        )
    )
    return req_rec.approval_id


@pytest.mark.asyncio
async def test_non_code_validation_enforcement_tamper_proof_and_sod(
    tmp_path: pathlib.Path,
) -> None:
    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("worker", "Deliver", "default", "board:owner", name="Worker"))
        h.agents.hire(HireAgentInput("reviewer", "Review", "default", "board:owner", name="Rev"))
        conn_rec = h.connectors.register_connector(
            RegisterConnectorInput(
                name="demo",
                adapter_type="demo",
                ledger_authority="none",
                config={},
                call_policy={"action_policies": {"status": {"read_only": True}}},
            )
        )
        await h.connectors.sync_actions_with_pins("demo", approve=True, actor_id="board:owner")
        acct_cash = h.ledger.create_account(
            code="1000", name="Cash", account_type="asset", currency="USD", minor_exponent=2
        )
        acct_rev = h.ledger.create_account(
            code="4000", name="Revenue", account_type="revenue", currency="USD", minor_exponent=2
        )
        h.ledger.post_manual_transaction(
            ManualTransactionInput(
                status="posted",
                idempotency_key="tx-q1",
                description="Q1 close",
                actor_id="board:owner",
                source_ref="close:q1",
                entries=(
                    LedgerLegInput(acct_cash.account_id, "debit", 5000, "USD"),
                    LedgerLegInput(acct_rev.account_id, "credit", 5000, "USD"),
                ),
            )
        )
        spec = {
            "assertions": [
                {"kind": "ledger_invariant", "check": "trial_balance_zero"},
                {"kind": "ledger_invariant", "check": "tx_posted", "source_ref": "close:q1"},
                {
                    "kind": "ledger_invariant",
                    "check": "account_balance_gte",
                    "account_code": "1000",
                    "min_balance_minor": 5000,
                },
                {
                    "kind": "connector_probe",
                    "connector_name": "demo",
                    "action": "status",
                    "predicates": [
                        {"path": "status", "op": "eq", "expected": "settled"},
                        {"path": "metrics.cleared", "op": "gte", "expected": 40},
                        {"path": "metrics.tags", "op": "exists"},
                    ],
                },
                {"kind": "state_query", "query": "children_all_done"},
                {"kind": "state_query", "query": "artifact_present", "artifact_kind": "report"},
                {
                    "kind": "state_query",
                    "query": "outbox_confirmed",
                    "action": "connector.demo.send",
                    "connector_name": "demo",
                },
                {"kind": "human_gate", "required_approver": "board"},
            ]
        }
        work, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Q1 Non-Code Close",
                created_by="board:owner",
                assignee_id="worker",
                reviewer_id="reviewer",
                validation_spec_json=json.dumps(spec),
            )
        )
        assert work.validation_status == "pending"

        # Tamper-proof ownership: assignee cannot alter or clear validation_spec_json (403).
        with pytest.raises(PolicyDeniedError, match="cannot alter or clear"):
            await h.work_board.update_item(
                UpdateWorkInput(
                    work_id=work.work_id,
                    expected_version=work.version,
                    actor_id="agent:worker",
                    validation_spec_set=True,
                    validation_spec_json=None,
                )
            )

        # Forged agent verification comment does NOT satisfy the completion gate!
        await h.work_board.add_entry(
            AddWorkEntryInput(
                work_id=work.work_id,
                author_id="agent:worker",
                body="All green!",
                kind="verification",
                verification={"verified_by": "plane1", "passed": True},
            )
        )
        with pytest.raises(PreconditionFailedError, match="validation_spec_json"):
            await h.work_board.update_item(
                UpdateWorkInput(
                    work_id=work.work_id,
                    expected_version=work.version,
                    actor_id="board:owner",
                    status="done",
                )
            )
        bad_approve = h.admin_client.post(
            f"/v1/admin/work/{work.work_id}/approve",
            json={"expected_version": work.version},
        )
        assert bad_approve.status_code == 409

        # Mutating connector_probe action MUST fail closed with PolicyDeniedError.
        bad_probe_work, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Unsafe Probe",
                created_by="board:owner",
                validation_spec_json=json.dumps(
                    {
                        "assertions": [
                            {
                                "kind": "connector_probe",
                                "connector_name": "demo",
                                "action": "send",
                                "path": "sent",
                                "op": "eq",
                                "expected": True,
                            }
                        ]
                    }
                ),
            )
        )
        with pytest.raises(PolicyDeniedError, match="read_only=True"):
            await h.validation.validate_work(bad_probe_work.work_id, actor_id="board:owner")

        # Populate child done + artifact + confirmed outbox + self-approved row (rejected by SoD!).
        req_id = await _seed_non_code_evidence(h, work.work_id, conn_rec.connector_id)
        failed_val = await h.validation.validate_work(work.work_id, actor_id="board:owner")
        assert failed_val.passed is False and failed_val.validation_status == "failed"

        await h.approvals.decide_approval(
            req_id, decision="approve", actor_id="board:owner", note="Verified"
        )
        v_resp = h.admin_client.post(f"/v1/admin/work/{work.work_id}/validate", json={})
        assert v_resp.status_code == 200
        v_body = v_resp.json()
        assert v_body["passed"] is True and v_body["entry_id"] is not None

        latest = h.work_board.get_details(work.work_id).item
        done_work, _ = await h.work_board.update_item(
            UpdateWorkInput(
                work_id=work.work_id,
                expected_version=latest.version,
                actor_id="board:owner",
                status="done",
            )
        )
        assert done_work.status == "done"

        # Non-assignee reviewer may update spec & resets validation_status to pending.
        w2, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Spec Update Check",
                created_by="board:owner",
                assignee_id="worker",
                reviewer_id="reviewer",
                validation_spec_json=json.dumps(
                    {"assertions": [{"kind": "ledger_invariant", "check": "trial_balance_zero"}]}
                ),
            )
        )
        await h.validation.validate_work(w2.work_id, actor_id="board:owner")
        cur2 = h.work_board.get_details(w2.work_id).item
        assert cur2.validation_status == "passed"
        upd2, _ = await h.work_board.update_item(
            UpdateWorkInput(
                work_id=w2.work_id,
                expected_version=cur2.version,
                actor_id="agent:reviewer",
                validation_spec_set=True,
                validation_spec_json=json.dumps(
                    {
                        "assertions": [
                            {
                                "kind": "ledger_invariant",
                                "check": "tx_posted",
                                "source_ref": "close:q1",
                            }
                        ]
                    }
                ),
            )
        )
        assert upd2.validation_status == "pending"
    finally:
        h.close()


@pytest.mark.asyncio
async def test_two_way_oracle_wall_repo_check_and_publish_gate(tmp_path: pathlib.Path) -> None:
    raw_secret_stdout = "AssertionError: SECRET_ORACLE_EXPECTATION = 'top_secret_42' failed\n"
    h = _build_harness(tmp_path, oracle_output=raw_secret_stdout)
    try:
        assert ORACLE_PATH_GLOB in DEFAULT_PROTECTED_PATHS
        h.agents.hire(HireAgentInput("worker", "Code", "default", "board:owner", name="Worker"))
        h.agents.hire(HireAgentInput("reviewer", "Review", "default", "board:owner", name="Rev"))

        # 1. Non-Board read via AppViewRegistry repo_file block is DENIED (Two-Way Wall).
        h.repo.write_file(
            RepoWriteRequest(
                path="company/widgets/oracle_peek.json",
                content=json.dumps(
                    {
                        "id": "oracle_peek",
                        "title": "Peek",
                        "blocks": [
                            {
                                "id": "b1",
                                "title": "Oracle",
                                "layout": "markdown",
                                "source": {
                                    "kind": "repo_file",
                                    "path": ".sourdough/oracles/check.py",
                                },
                            }
                        ],
                    }
                ).encode("utf-8"),
                message="add widget",
            )
        )
        views = AppViewRegistry(
            AppViewRegistryDeps(
                repo=h.repo,
                state=h.state,
                config_provider=h.cfg_mgr.current_config,
                get_connector=h.connectors.get_connector,
                fetch_connector_view=h.connectors.fetch_view,
            )
        )
        rendered_emp = await views.render_view("oracle_peek", actor_id="agent:worker")
        assert rendered_emp.blocks[0].error_code == "policy_denied"
        assert "top_secret_42" not in json.dumps(rendered_emp.blocks[0].data or {})
        rendered_board = await views.render_view("oracle_peek", actor_id="board:owner")
        assert rendered_board.blocks[0].error_code is None

        # 2. Non-Board push touching .sourdough/oracles/** is rejected by real pre-receive hook!
        rc, _, stderr = _push_branch_commit(
            h.tmp_path / "data" / "repo.git",
            "work/worker/tamper-oracle",
            {".sourdough/oracles/check.py": "print('hacked')\n"},
            agent_id="worker",
            bypass_hook=False,
        )
        assert rc != 0 and "403" in stderr

        # 3. Repo check returns ONLY clustered diagnostics & publish fails closed until validated!
        branch = "work/worker/feature-a"
        rc_ok, sha1, _ = _push_branch_commit(
            h.tmp_path / "data" / "repo.git",
            branch,
            {"company/feat.txt": "v1\n"},
            bypass_hook=True,
        )
        assert rc_ok == 0
        h.verifier.passed = False
        work, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Oracle Gated Code",
                created_by="board:owner",
                assignee_id="worker",
                reviewer_id="reviewer",
                links=(branch,),
                validation_spec_json=json.dumps(
                    {
                        "assertions": [
                            {
                                "kind": "repo_check",
                                "branch": branch,
                                "check_names": ["held_out_oracle"],
                                "oracle": True,
                            }
                        ]
                    }
                ),
            )
        )
        res_fail = await h.validation.validate_work(work.work_id, actor_id="board:owner")
        assert res_fail.passed is False
        serialized = json.dumps(res_fail.to_dict())
        assert "top_secret_42" not in serialized and "clusters" in serialized

        with pytest.raises(PreconditionFailedError, match="validation_spec_json"):
            await h.publish.publish(
                PublishFlowInput(
                    mode="merge",
                    branch=branch,
                    actor_id="board:owner",
                    work_id=work.work_id,
                    complete_work=True,
                )
            )
        assert "company/feat.txt" not in {e.path for e in h.repo.list_files()}

        h.verifier.passed = True
        res_ok = await h.validation.validate_work(work.work_id, actor_id="board:owner")
        assert res_ok.passed is True and res_ok.commit_sha == sha1

        # Stale SHA protection: pushing a newer commit invalidates the prior sha1 receipt!
        rc_ok2, sha2, _ = _push_branch_commit(
            h.tmp_path / "data" / "repo.git",
            branch,
            {"company/feat.txt": "v2\n"},
            bypass_hook=True,
        )
        assert rc_ok2 == 0 and sha2 != sha1
        with pytest.raises(PreconditionFailedError, match="validation_spec_json"):
            await h.publish.publish(
                PublishFlowInput(
                    mode="merge",
                    branch=branch,
                    actor_id="board:owner",
                    work_id=work.work_id,
                    complete_work=True,
                )
            )
        res_ok2 = await h.validation.validate_work(work.work_id, actor_id="board:owner")
        assert res_ok2.passed is True and res_ok2.commit_sha == sha2
        pub_ok = await h.publish.publish(
            PublishFlowInput(
                mode="merge",
                branch=branch,
                actor_id="board:owner",
                work_id=work.work_id,
                complete_work=True,
            )
        )
        assert pub_ok.status == "merged" and pub_ok.work_status == "done"
    finally:
        h.close()


# ---------------------------------------------------------------------------
# 3. Managed Controls & Testable Policy Rules in pre-receive
# ---------------------------------------------------------------------------


def test_managed_controls_clamping_and_pre_receive_policy_tests(tmp_path: pathlib.Path) -> None:
    assert classify_control("denied_actions") == "hard_control"
    assert classify_control("execution_profile") == "operating_default"
    clamped = clamp_operating_defaults(
        {"max_turns": 99, "reasoning_effort": "high"},
        max_turns_ceiling=12,
        allowed_profiles=("default",),
    )
    assert clamped["max_turns"] == 12

    repo_path = tmp_path / "repo.git"
    repo = LocalGitRepoStore(repo_path)
    repo.ensure_repo(
        initial_files={
            "CHARTER.md": b"# Charter\n",
            ".sourdough/policies/base.json": json.dumps(
                {
                    "statements": [
                        {"effect": "allow", "action_pattern": "work.*"},
                        {"effect": "deny", "action_pattern": "agent.hire"},
                    ],
                    "hard_controls": {
                        "external_effect_policy": {
                            "external_commit": "require_approval",
                            "financial_commit": "deny",
                        },
                        "denied_actions": ["agent.hire"],
                    },
                    "expect_allow": [{"action": "work.list"}],
                    "expect_deny": [{"action": "agent.hire"}],
                }
            ).encode("utf-8"),
        }
    )

    rc_good, _, err_good = _push_branch_commit(
        repo_path,
        "work/eng/good-policy",
        {
            ".sourdough/policies/team.json": json.dumps(
                {
                    "statements": [
                        {"effect": "allow", "action_pattern": "work.*"},
                        {"effect": "require_approval", "action_pattern": "connector.demo.*"},
                        {"effect": "deny", "action_pattern": "connector.demo.delete"},
                    ],
                    "expect_allow": [{"action": "work.get"}],
                    "expect_require_approval": [{"action": "connector.demo.send"}],
                    "expect_deny": [{"action": "connector.demo.delete"}],
                }
            )
        },
        agent_id="eng",
        bypass_hook=False,
    )
    assert rc_good == 0, err_good

    rc_bad, _, err_bad = _push_branch_commit(
        repo_path,
        "work/eng/bad-assert",
        {
            ".sourdough/policies/broken.json": json.dumps(
                {
                    "statements": [{"effect": "allow", "action_pattern": "work.*"}],
                    "expect_deny": [{"action": "work.list"}],
                }
            )
        },
        agent_id="eng",
        bypass_hook=False,
    )
    assert rc_bad != 0 and "expect_deny" in err_bad

    rc_weak, _, err_weak = _push_branch_commit(
        repo_path,
        "work/eng/weaken-hc",
        {
            ".sourdough/policies/base.json": json.dumps(
                {
                    "statements": [{"effect": "allow", "action_pattern": "work.*"}],
                    "hard_controls": {
                        "external_effect_policy": {
                            "external_commit": "allow",
                            "financial_commit": "allow",
                        },
                        "denied_actions": [],
                    },
                }
            )
        },
        agent_id="eng",
        bypass_hook=False,
    )
    assert rc_weak != 0 and "Hard control" in err_weak


# ---------------------------------------------------------------------------
# 4. 6-Step Monotonic require_approval Lattice, StageConfigChanges & Replay
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_require_approval_lattice_delegation_and_external_single_use(
    tmp_path: pathlib.Path,
) -> None:
    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("emp", "Work", "default", "board:owner", name="Emp"))
        h.agents.hire(HireAgentInput("mgr", "Manage", "default", "board:owner", name="Mgr"))
        h.connectors.register_connector(
            RegisterConnectorInput(
                name="demo", adapter_type="demo", ledger_authority="none", config={}
            )
        )
        await h.connectors.sync_actions_with_pins("demo", approve=True, actor_id="board:owner")

        # Zero-grant actor gets default_deny (403) and NEVER creates an approval_requests row!
        with pytest.raises(PolicyDeniedError, match="default_deny"):
            await h.gateway.call_action(
                ActionCallRequest("agent:emp", "connector.demo.send", {"target": "x"})
            )
        assert h.approvals.list_approvals(actor_id="board:owner") == []

        # Pure 6-step precedence: deny > require_approval > allow > default_deny.
        b_req = ResolvedBinding(
            PolicyBindingRecord("b1", "agent:emp", "p1", "grant", "*", "board:owner", 1),
            (PolicyStatementRecord("s1", "p1", "require_approval", "connector.demo.*"),),
        )
        b_deny = ResolvedBinding(
            PolicyBindingRecord("b2", "agent:emp", "p2", "grant", "*", "board:owner", 1),
            (PolicyStatementRecord("s2", "p2", "deny", "connector.demo.send"),),
        )
        d_req = evaluate_access(
            AccessRequest("agent:emp", "connector.demo.send", "connector:demo"),
            (b_req,),
            now_ns=10,
        )
        assert d_req.allowed is False and d_req.requires_approval is True
        d_deny = evaluate_access(
            AccessRequest("agent:emp", "connector.demo.send", "connector:demo"),
            (b_req, b_deny),
            now_ns=10,
        )
        assert d_deny.allowed is False and d_deny.requires_approval is False
        assert d_deny.reason_code == "explicit_deny"

        # Delegation non-escalation: holder of require_approval cannot delegate allow.
        verify_non_escalating_delegation(
            delegator_bindings=(b_req,),
            candidate_statements=(
                PolicyStatementRecord("d1", "pd", "require_approval", "connector.demo.send"),
            ),
            candidate_resource_scope="*",
            now_ns=10,
        )
        with pytest.raises(PolicyDeniedError, match="requires approval"):
            verify_non_escalating_delegation(
                delegator_bindings=(b_req,),
                candidate_statements=(
                    PolicyStatementRecord("d2", "pd", "allow", "connector.demo.send"),
                ),
                candidate_resource_scope="*",
                now_ns=10,
            )

        _grant_actions(
            h,
            subject_id="agent:emp",
            name="emp-ops",
            statements=(PolicyStatementRecord("e1", "p", "require_approval", "connector.demo.*"),),
        )
        emp_actions = {a.name for a in await h.gateway.list_actions("agent:emp")}
        assert "connector.demo.send" in emp_actions and "agent.hire" not in emp_actions

        # External connector approval: payload_json=NULL, non-blocking Board HTTP, single-use!
        first = await h.gateway.call_action(
            ActionCallRequest("agent:emp", "connector.demo.send", {"target": "alice", "amount": 5})
        )
        assert first.data["status"] == "pending_approval"
        apr_id = first.data["approval_id"]
        dup = await h.gateway.call_action(
            ActionCallRequest("agent:emp", "connector.demo.send", {"target": "alice", "amount": 5})
        )
        assert dup.data["approval_id"] == apr_id and dup.data["deduplicated"] is True
        with h.state.begin_read() as ro:
            row = ro.approvals.get(apr_id)
            assert row is not None and row.payload_json is None

        with pytest.raises(PolicyDeniedError, match="Self-approval"):
            await h.approvals.decide_approval(apr_id, decision="approve", actor_id="agent:emp")
        with pytest.raises(PolicyDeniedError):
            await h.approvals.decide_approval(apr_id, decision="approve", actor_id="agent:mgr")

        dec_resp = h.admin_client.post(
            f"/v1/admin/approvals/{apr_id}/decide",
            json={"decision": "approve", "note": "Looks safe"},
        )
        assert dec_resp.status_code == 200
        assert dec_resp.json()["approval"]["status"] == "approved"
        assert len(h.adapter.calls) == 0

        with pytest.raises(PolicyDeniedError, match=r"mismatched|consumed"):
            await h.gateway.call_action(
                ActionCallRequest(
                    "agent:emp",
                    "connector.demo.send",
                    {"target": "eve", "amount": 999},
                    approval_id=apr_id,
                )
            )
        exec_res = await h.gateway.call_action(
            ActionCallRequest(
                "agent:emp",
                "connector.demo.send",
                {"target": "alice", "amount": 5},
                approval_id=apr_id,
            )
        )
        assert exec_res.data["result"]["sent"] is True and len(h.adapter.calls) == 1
        with pytest.raises(PolicyDeniedError, match=r"consumed|mismatched"):
            await h.gateway.call_action(
                ActionCallRequest(
                    "agent:emp",
                    "connector.demo.send",
                    {"target": "alice", "amount": 5},
                    approval_id=apr_id,
                )
            )
        assert len(h.adapter.calls) == 1
    finally:
        h.close()


@pytest.mark.asyncio
async def test_stage_config_changes_cas_and_approval_list_scoping(tmp_path: pathlib.Path) -> None:
    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("emp", "Work", "default", "board:owner", name="Emp"))
        h.agents.hire(HireAgentInput("other", "Work", "default", "board:owner", name="Other"))
        _grant_actions(
            h,
            subject_id="agent:emp",
            name="emp-stage",
            statements=(
                PolicyStatementRecord("e2", "p", "allow", "approval.list"),
                PolicyStatementRecord("e3", "p", "allow", "config.stage_patch"),
            ),
        )
        _grant_actions(
            h,
            subject_id="agent:other",
            name="other-stage",
            statements=(PolicyStatementRecord("o1", "p", "allow", "config.stage_patch"),),
        )
        with pytest.raises(ValidationFailedError, match="redaction sentinel"):
            await h.gateway.call_action(
                ActionCallRequest(
                    "agent:emp",
                    "config.stage_patch",
                    {"patch": {"company": {"name": "__SOURDOUGH_REDACTED__"}}},
                )
            )
        base_hash = h.cfg_mgr.get().base_hash
        staged1 = await h.gateway.call_action(
            ActionCallRequest(
                "agent:emp",
                "config.stage_patch",
                {
                    "patch": {"company": {"max_review_rounds": 5}},
                    "base_hash": base_hash,
                    "reason": "Need extra review round",
                },
            )
        )
        staged2 = await h.gateway.call_action(
            ActionCallRequest(
                "agent:other",
                "config.stage_patch",
                {
                    "patch": {"company": {"max_review_rounds": 4}},
                    "base_hash": base_hash,
                    "reason": "Competing stale patch",
                },
            )
        )
        assert staged1.data["preview"]["changed_count"] == 1
        apply1 = h.admin_client.post(
            f"/v1/admin/approvals/{staged1.data['approval_id']}/decide",
            json={"decision": "approve"},
        )
        assert apply1.status_code == 200
        assert apply1.json()["approval"]["status"] == "executed"
        assert h.cfg_mgr.current_config().company.max_review_rounds == 5

        apply2 = h.admin_client.post(
            f"/v1/admin/approvals/{staged2.data['approval_id']}/decide",
            json={"decision": "approve"},
        )
        assert apply2.status_code == 200
        assert apply2.json()["approval"]["status"] == "failed"
        assert apply2.json()["execution_error"]

        emp_list = await h.gateway.call_action(ActionCallRequest("agent:emp", "approval.list", {}))
        assert len(emp_list.data["items"]) == 1
        assert emp_list.data["items"][0]["requester_id"] == "agent:emp"
        admin_list = h.admin_client.get("/v1/admin/approvals")
        assert admin_list.status_code == 200
        assert len(admin_list.json()["items"]) == 2
    finally:
        h.close()


# ---------------------------------------------------------------------------
# 5. Per-Mission Budgets, 80% Soft Wrap-Up & Shift-Sticky Model Routing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mission_budgets_soft_wrap_up_and_hard_dispatch_cap(tmp_path: pathlib.Path) -> None:
    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("worker", "Build", "default", "board:owner", name="Worker"))
        _grant_actions(
            h,
            subject_id="agent:worker",
            name="worker-basic",
            statements=(PolicyStatementRecord("w1", "p", "allow", "work.*"),),
        )
        init, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Q2 Mission",
                kind="initiative",
                created_by="board:owner",
                assignee_id="worker",
                budget_tokens=1000,
                budget_max_shifts=2,
            )
        )
        child, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Child Deliverable",
                kind="work",
                parent_id=init.work_id,
                created_by="board:owner",
                assignee_id="worker",
            )
        )

        with pytest.raises(PolicyDeniedError, match="budget_tokens"):
            await h.work_board.update_item(
                UpdateWorkInput(
                    work_id=init.work_id,
                    expected_version=init.version,
                    actor_id="agent:worker",
                    budget_tokens_set=True,
                    budget_tokens=5000,
                )
            )

        with h.state.begin_write() as uow:
            uow.scheduler.insert_shift(
                ShiftRecord("sh-1", "worker", 1, "{}", "succeeded", 10, work_id=child.work_id)
            )
            uow.ledger.record_usage(
                UsageRecord(
                    usage_id="u-1",
                    recorded_at_ns=20,
                    agent_id="worker",
                    shift_id="sh-1",
                    provider="openai_codex",
                    model="gpt-6.1-terra",
                    billing_mode="api_usage",
                    request_count=2,
                    input_tokens=600,
                    output_tokens=250,
                    cost_minor=100,
                    currency="USD",
                    minor_exponent=6,
                )
            )
            uow.commit()

        bsnap = evaluate_effective_mission_budget(h.state, child.work_id)
        assert bsnap is not None and bsnap.work_id == init.work_id
        assert bsnap.shifts_used == 1 and bsnap.tokens_used == 850
        assert bsnap.soft_wrap_up is True and bsnap.exhausted is False

        inbox_item = InboxItemRecord(
            item_id="in-1",
            agent_id="worker",
            event_id="ev-1",
            topic="work.assigned",
            event_payload_json=json.dumps({"payload": {"work_id": child.work_id}}),
            priority=1,
            state="queued",
            attempt_count=0,
            next_attempt_at_ns=1,
            created_at_ns=1,
            updated_at_ns=1,
        )
        wake_md = build_wake_context_md(
            h.state, [inbox_item], options=WakeContextOptions(agent_id="worker")
        )
        assert "## Budget Pressure" in wake_md and init.work_id in wake_md

        tok = h.tokens.mint(
            ShiftPrincipal(
                instance_id=h.cfg_mgr.current_config().instance_id,
                agent_id="worker",
                shift_id="sh-1",
                fencing_token=1,
                expires_at_ns=10**19,
            )
        )
        act_resp = h.proxy_client.post(
            "/v1/actions/call",
            headers={"Authorization": f"Bearer {tok}"},
            json={"action": "work.list", "args": {}},
        )
        assert act_resp.status_code == 200
        assert act_resp.json()["meta"]["budget_notice"]["work_id"] == init.work_id

        with h.state.begin_write() as uow:
            uow.scheduler.insert_shift(
                ShiftRecord("sh-2", "worker", 2, "{}", "succeeded", 30, work_id=child.work_id)
            )
            uow.ledger.record_usage(
                UsageRecord(
                    usage_id="u-2",
                    recorded_at_ns=40,
                    agent_id="worker",
                    shift_id="sh-2",
                    provider="openai_codex",
                    model="gpt-6.1-terra",
                    billing_mode="api_usage",
                    request_count=1,
                    input_tokens=100,
                    output_tokens=50,
                    cost_minor=20,
                    currency="USD",
                    minor_exponent=6,
                )
            )
            uow.scheduler.enqueue_inbox_idempotent(
                replace(inbox_item, item_id="in-over-cap", event_id="ev-over-cap")
            )
            uow.commit()

        runner = _CapturingRunner()
        dispatcher = CompanyDispatcher(
            state=h.state,
            config_provider=h.cfg_mgr.current_config,
            runner=runner,
            tokens=h.tokens,
            hooks=DispatcherHooks(
                pause_guard=h.pause,
                budget_guard=h.budget_guard,
                transport=h.transport,
                repo=h.repo,
                clock=h.clock,
            ),
        )
        outcome = await dispatcher.dispatch_agent("worker", authorized_actions=("work.list",))
        assert outcome.dispatched is False
        assert outcome.reason == f"mission_budget_exceeded:{init.work_id}"
        assert len(runner.inputs) == 0
        with h.state.begin_read() as ro:
            dl = [
                it
                for it in ro.scheduler.list_inbox_items(agent_id="worker")
                if it.item_id == "in-over-cap"
            ]
            assert len(dl) == 1 and dl[0].state == "dead_letter"
            escs = ro.collab.list_work_entries(init.work_id, kind="escalation", limit=10)
            assert any(e.author_id == "system" for e in escs)
        assert any(ev.topic == "company.health_alert" for ev in h.transport.events)
    finally:
        h.close()


@pytest.mark.asyncio
async def test_shift_sticky_routing_llm_body_immutability_and_router_reason(
    tmp_path: pathlib.Path,
) -> None:
    h = _build_harness(tmp_path)
    try:
        snap = h.cfg_mgr.get()
        h.cfg_mgr.patch(
            {
                "execution_profiles": {
                    "escalation": ExecutionProfileConfig(
                        adapter="acp", provider="openai_codex", model="gpt-6.2-sol"
                    ).model_dump(mode="json")
                }
            },
            base_hash=snap.base_hash,
        )
        emp = h.agents.hire(
            HireAgentInput("worker", "Build", "default", "board:owner", name="Worker")
        )
        cfg = h.cfg_mgr.current_config()
        d_def = select_shift_execution_profile(ShiftRoutingInput(emp, cfg, work_kind="work"))
        assert d_def.profile_ref == "default" and d_def.router_reason == "default:default"
        d_esc = select_shift_execution_profile(
            ShiftRoutingInput(emp, cfg, work_kind="work", escalation_count=2)
        )
        assert d_esc.profile_ref == "escalation" and d_esc.profile.model == "gpt-6.2-sol"
        assert "escalation:count=2" in d_esc.router_reason

        captured_bodies: list[bytes] = []

        def _mock_handler(request: httpx.Request) -> httpx.Response:
            captured_bodies.append(request.content)
            return httpx.Response(
                200,
                json={
                    "model": "gpt-6.2-sol",
                    "usage": {"prompt_tokens": 100, "completion_tokens": 50},
                },
            )

        tracker = ShiftUsageTracker(usage_sink=h.ledger)
        llm_proxy = LlmProxyService(
            endpoints={
                "openai_codex": ProviderEndpoint(
                    provider="openai_codex",
                    upstream_base_url="https://mock.llm",
                    secret_ref="file:test_llm_key",
                    auth_header="Authorization",
                    auth_prefix="Bearer ",
                    billing_mode="api_usage",
                )
            },
            secret_store=h.secrets,
            usage_sink=h.ledger,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler)),
            options=LlmProxyOptions(usage_tracker=tracker, budget_guard=h.budget_guard),
        )
        h.secrets.put_secret("test_llm_key", "sk-test-key")
        llm_client = TestClient(
            create_sandbox_proxy_app(
                SandboxProxyDeps(
                    tokens=h.tokens,
                    dispatcher=h.gateway,
                    bare_repo_path=tmp_path / "data" / "repo.git",
                    repo_write_lock=threading.Lock(),
                    llm_proxy=llm_proxy,
                )
            )
        )
        with h.state.begin_write() as uow:
            uow.scheduler.insert_shift(ShiftRecord("sh-routed", "worker", 1, "{}", "running", 30))
            uow.commit()
        rtok = h.tokens.mint(
            ShiftPrincipal(
                instance_id=cfg.instance_id,
                agent_id="worker",
                shift_id="sh-routed",
                fencing_token=1,
                expires_at_ns=10**19,
                profile_ref="escalation",
                router_reason=d_esc.router_reason,
            )
        )
        raw_req_bytes = b'{"model":"gpt-6.2-sol","messages":[{"role":"user","content":"hi"}]}'
        llm_resp = llm_client.post(
            "/v1/llm/openai_codex/chat/completions",
            headers={"Authorization": f"Bearer {rtok}", "Content-Type": "application/json"},
            content=raw_req_bytes,
        )
        assert llm_resp.status_code == 200
        assert captured_bodies == [raw_req_bytes]
        llm_proxy.flush_shift_usage("sh-routed")

        tr = await h.admin_audit.get_shift_transcript("sh-routed")
        assert len(tr.usage) == 1
        assert tr.usage[0]["router_reason"] == d_esc.router_reason

        # 100% hard daily budget cap remains strictly non-bypassable in /v1/llm/* (429)!
        snap2 = h.cfg_mgr.get()
        h.cfg_mgr.patch(
            {
                "budgets": {
                    "enabled": True,
                    "company_daily_usd_minor": 100,
                    "agent_daily_usd_minor": 100,
                }
            },
            base_hash=snap2.base_hash,
        )
        h.budget_guard.record_settled_usage(
            "worker", usd_micro=150, tokens=20, recorded_at_ns=h.clock.now_ns()
        )
        blocked_llm = llm_client.post(
            "/v1/llm/openai_codex/chat/completions",
            headers={"Authorization": f"Bearer {rtok}", "Content-Type": "application/json"},
            content=raw_req_bytes,
        )
        assert blocked_llm.status_code == 429
    finally:
        h.close()
