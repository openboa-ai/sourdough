"""Wave 1 convergence foundation tests: zero-SCC DAG, SourdoughError, RestrictionPolicy, and 6 live bug regressions."""

from __future__ import annotations

import ast
import json
import sqlite3
import unittest
from collections import defaultdict
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time_ns
from unittest.mock import patch

from sourdough.desk.workspace import (
    _active_scratch_run_ids,
    allocate_run_scratch,
    scratch_directory,
)
from sourdough.agent_runtime.broker_bridge import fatal_broker_exceptions
from sourdough.agent_runtime.protocol import (
    AgentRuntimeRefused,
    AgentTransportInterrupted,
    _is_fatal_tool_exception,
    _is_recoverable_tool_exception,
)
from sourdough.company.governance import (
    BoardControlConflict,
    BoardControlRefused,
    apply_company_restriction,
    bind_board_principal,
)
from sourdough.company.governance.access import (
    _CommandExecution,
    _outcome_from_receipt,
)
from sourdough.company.governance.commands import _run_idempotent_board_command
from sourdough.cli import main as cli_main
from sourdough.company.founding import FoundingTerms, found
from sourdough.connectors.protocol import (
    ConnectorIndeterminate,
    ConnectorManifest,
    ConnectorRequest,
    ConnectorResponse,
    ConnectorUnauthorized,
    OperationSpec,
)
from sourdough.connectors.proxy import ConnectorProxy
from sourdough.connectors.registry import (
    ConnectorAdapterRegistry,
    grant_connector_access,
    issue_connector_admission,
    register_connector_binding,
)
from sourdough.work.claims import WorkRunClaim
from sourdough.errors import (
    AuthorizationRefused,
    ConflictRefused,
    DomainRefused,
    FatalSystemError,
    SourdoughError,
    TransientTransportError,
)
from sourdough.ops.change_review.rules import ReviewRuleRefused
from sourdough.learning.models import MethodRefused
from sourdough.runtime.hybrid import (
    DeterministicControlPlaneGate,
    HybridControlGateDenied,
    PlaneExecutionProposal,
)
from sourdough.work import (
    DecisionEvidence,
    RunFenced,
    WorkKernelRefused,
    claim_work_run,
    create_work_item,
)
from sourdough.security.vault import InMemorySecretVault
from sourdough.storage.db import StorageRefused, scoped_reader, write_uow
from sourdough.storage.kernel import CommandReceipt, admit_command_receipt
from sourdough.storage.restrictions import (
    find_blocking_restrictions,
    find_connector_blocking_restrictions,
    find_environment_blocking_restrictions,
)
from sourdough.storage.schema import (
    canonical_domain_name,
    discovered_domains,
    enable_domain_v1,
    load_domain_pack,
    verify_v1_schema,
)
from sourdough.trading.commands import (
    RECONCILE_TRADING_BOOKS,
    execute_execution_tier_command,
)
from sourdough.trading.domain import ENV_LIVE, ENV_PAPER
from sourdough.trading.external_venue import ExternalOrderReplyUnknown
from sourdough.trading.plugin import (
    DUTY_TRADING_DECISION,
    TradingDomainPlugin,
    _no_trading_risk_restriction,
)
from sourdough.storage.lease import hold_company_writer

_SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "sourdough"


def _find_sccs(*, include_lazy: bool) -> list[list[str]]:
    mods: dict[str, Path] = {}
    for py_file in sorted(_SRC_ROOT.rglob("*.py")):
        rel = py_file.relative_to(_SRC_ROOT).with_suffix("")
        parts = rel.parts[:-1] if rel.name == "__init__" else rel.parts
        mods[".".join(parts)] = py_file

    edges: dict[str, set[str]] = defaultdict(set)
    for mod, path in mods.items():
        pkg_parts = list(path.relative_to(_SRC_ROOT).parent.parts)
        tree = ast.parse(path.read_text(encoding="utf-8"))

        def _walk(node: ast.AST):
            if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test):
                for branch in node.orelse:
                    yield from _walk(branch)
                return
            if not include_lazy and isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                return
            yield node
            for child in ast.iter_child_nodes(node):
                yield from _walk(child)

        for node in _walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    up = node.level - 1
                    base = (
                        pkg_parts[: len(pkg_parts) - up] if up <= len(pkg_parts) else []
                    )
                    tgt = ".".join(base + ([node.module] if node.module else []))
                    if tgt in mods and tgt != mod:
                        edges[mod].add(tgt)
                    else:
                        for alias in node.names:
                            cand = ".".join(([tgt] if tgt else []) + [alias.name])
                            if cand in mods and cand != mod:
                                edges[mod].add(cand)
                elif node.module and node.module.startswith("sourdough."):
                    tgt = node.module[len("sourdough.") :]
                    if tgt in mods and tgt != mod:
                        edges[mod].add(tgt)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("sourdough."):
                        tgt = alias.name[len("sourdough.") :]
                        if tgt in mods and tgt != mod:
                            edges[mod].add(tgt)

    index = [0]
    stack: list[str] = []
    on_stack: set[str] = set()
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        indices[v] = lowlink[v] = index[0]
        index[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(edges[v]):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                sccs.append(sorted(comp))

    for mod in sorted(mods):
        if mod not in indices:
            strongconnect(mod)
    return sccs


class _StubConnectorAdapter:
    max_cost_per_call_minor_units = 10

    def __init__(
        self, *, kind: str = "stub_ext", requires_credential: bool = True
    ) -> None:
        self.execute_calls: list[ConnectorRequest] = []
        self.lookup_calls: list[ConnectorRequest] = []
        self.next_execute: ConnectorResponse | None = None
        self._manifest = ConnectorManifest(
            connector_kind=kind,
            adapter_revision="stub-v1",
            operations=(
                OperationSpec(name="read_data", mode="read", idempotent=True),
                OperationSpec(
                    name="write_order",
                    mode="effectful",
                    supports_lookup=True,
                    idempotent=False,
                ),
            ),
            supports_lookup=True,
            requires_credential=requires_credential,
        )

    @property
    def manifest(self) -> ConnectorManifest:
        return self._manifest

    def execute(
        self, request: ConnectorRequest, *, secret, timeout_seconds: float
    ) -> ConnectorResponse:
        del secret, timeout_seconds
        self.execute_calls.append(request)
        if self.next_execute is not None:
            return self.next_execute
        return ConnectorResponse(
            status="observed",
            payload={"ok": True, "request_id": request.request_id},
            source_ref=f"exec:{request.request_id}",
            cost_minor_units=10,
        )

    def lookup(
        self, request: ConnectorRequest, *, secret, timeout_seconds: float
    ) -> ConnectorResponse:
        del secret, timeout_seconds
        self.lookup_calls.append(request)
        return ConnectorResponse(
            status="observed",
            payload={"reconciled": True, "request_id": request.request_id},
            source_ref=f"lookup:{request.request_id}",
            cost_minor_units=0,
        )


class ArchitectureDagAndErrorTaxonomyTests(unittest.TestCase):
    def test_zero_sccs_top_level_and_all_imports(self) -> None:
        self.assertEqual(
            _find_sccs(include_lazy=False),
            [],
            "Top-level circular imports detected in src/sourdough/",
        )
        self.assertEqual(
            _find_sccs(include_lazy=True),
            [],
            "All-imports (lazy-included) circular imports detected in src/sourdough/",
        )

    def test_sourdough_error_hierarchy_and_classification(self) -> None:
        self.assertTrue(issubclass(StorageRefused, FatalSystemError))
        self.assertTrue(issubclass(BoardControlRefused, SourdoughError))
        self.assertTrue(issubclass(AgentRuntimeRefused, FatalSystemError))
        self.assertTrue(issubclass(RunFenced, FatalSystemError))
        self.assertTrue(issubclass(RunFenced, WorkKernelRefused))
        self.assertTrue(issubclass(WorkKernelRefused, DomainRefused))
        self.assertTrue(issubclass(MethodRefused, DomainRefused))
        self.assertTrue(issubclass(MethodRefused, ValueError))
        self.assertTrue(issubclass(ReviewRuleRefused, DomainRefused))
        self.assertTrue(issubclass(ReviewRuleRefused, ValueError))
        self.assertTrue(issubclass(AgentTransportInterrupted, TransientTransportError))
        self.assertTrue(issubclass(ConnectorIndeterminate, TransientTransportError))
        self.assertTrue(issubclass(ExternalOrderReplyUnknown, TransientTransportError))
        self.assertTrue(issubclass(ConnectorUnauthorized, AuthorizationRefused))
        self.assertTrue(issubclass(BoardControlConflict, ConflictRefused))

        # RunFenced is fatal even though it also subclasses WorkKernelRefused.
        fenced = RunFenced("stale run")
        self.assertTrue(_is_fatal_tool_exception(fenced))
        self.assertFalse(_is_recoverable_tool_exception(fenced, ()))
        self.assertTrue(_is_recoverable_tool_exception(WorkKernelRefused("bad"), ()))
        self.assertTrue(_is_fatal_tool_exception(AgentTransportInterrupted("net")))
        self.assertEqual(
            fatal_broker_exceptions(), (FatalSystemError, TransientTransportError)
        )

        # Every custom *Refused/*Conflict/*Forbidden exception in src/sourdough subclasses SourdoughError.
        uncovered: list[str] = []
        for py_file in sorted(_SRC_ROOT.rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            for node in tree.body:
                if isinstance(node, ast.ClassDef) and node.bases:
                    bases = [ast.unparse(b) for b in node.bases]
                    if (
                        all(b in ("Exception", "ValueError") for b in bases)
                        and node.name != "SourdoughError"
                    ):
                        uncovered.append(
                            f"{py_file.relative_to(_SRC_ROOT)}:{node.name}"
                        )
        self.assertEqual(uncovered, [], f"Unrooted exceptions found: {uncovered}")

    def test_l0_schema_pack_discovery_and_v1_compat(self) -> None:
        self.assertIn("core", discovered_domains())
        self.assertIn("trading", discovered_domains())
        self.assertEqual(canonical_domain_name("paper"), "trading")
        self.assertEqual(canonical_domain_name("TRADING"), "trading")
        self.assertTrue(load_domain_pack("core").files)
        self.assertTrue(load_domain_pack("trading").files)

        with TemporaryDirectory(prefix="sd-schema-ep-") as tmp:
            store = Path(tmp) / "company.sqlite"
            founding = found(
                store, FoundingTerms("Schema Co", "charter-v1", "manage-company", "p1")
            )
            with hold_company_writer(
                store, founding.company_id, lease_directory=Path(tmp) / "leases"
            ) as w:
                with write_uow(w) as db:
                    self.assertTrue(enable_domain_v1(db, "paper"))
                    active = verify_v1_schema(db)
                    self.assertEqual(active, frozenset({"core", "trading"}))


class LiveBugRegressionTests(unittest.TestCase):
    def test_bug1_active_scratch_run_ids_preserves_live_runs_and_does_not_swallow_db_errors(
        self,
    ) -> None:
        with TemporaryDirectory(prefix="sd-bug1-") as tmp:
            root = Path(tmp)
            store = root / "company.sqlite"
            leases = root / "leases"
            founding = found(
                store, FoundingTerms("Scratch Co", "charter-v1", "manage-company", "p1")
            )
            now = time_ns()
            with hold_company_writer(
                store, founding.company_id, lease_directory=leases
            ) as w:
                with write_uow(w) as db:
                    item, _ = create_work_item(
                        db,
                        company_id=founding.company_id,
                        owner_agent_id=founding.founder_id,
                        duty_kind="work.assessment_review",
                        source_kind="unit",
                        source_id="src-scratch",
                        now_ns=now,
                    )
                    run = claim_work_run(
                        db,
                        company_id=founding.company_id,
                        work_item_id=item.work_item_id,
                        lease_owner="worker-1",
                        lease_ttl_ns=3_600_000_000_000,
                        now_ns=now + 1,
                    )
            live_dir = allocate_run_scratch(store, founding.founder_id, run.run_id)
            marker = live_dir / "keep.txt"
            marker.write_text("in-flight", encoding="utf-8")

            # Allocating another scratch dir must keep the active run's scratch intact.
            allocate_run_scratch(store, founding.founder_id, "run-new")
            self.assertTrue(marker.is_file())
            self.assertIn(
                run.run_id, _active_scratch_run_ids(store, founding.founder_id)
            )

            # A real sqlite3.Error while querying an open store must NOT collapse to set().
            with patch(
                "sourdough.desk.paths._has_table",
                side_effect=sqlite3.OperationalError("simulated disk I/O error"),
            ):
                with self.assertRaises(sqlite3.OperationalError):
                    _active_scratch_run_ids(store, founding.founder_id)
            self.assertTrue(
                scratch_directory(store, founding.founder_id, run.run_id).is_dir()
            )

    def test_bug2_board_prepare_outside_tx_toctou_and_accepted_replay_disposition(
        self,
    ) -> None:
        with TemporaryDirectory(prefix="sd-bug2-") as tmp:
            root = Path(tmp)
            store = root / "company.sqlite"
            leases = root / "leases"
            founding = found(
                store, FoundingTerms("Board Co", "charter-v1", "manage-company", "p1")
            )
            with hold_company_writer(
                store, founding.company_id, lease_directory=leases
            ) as w:
                bind_board_principal(
                    w, principal_id="owner-1", role_name="board_control"
                )
                executed_count = 0

                def _concurrent_commit() -> None:
                    # Simulate another caller committing the exact same command_id
                    # between Phase 1 pre-check and Phase 2 write_uow.
                    _run_idempotent_board_command(
                        w,
                        command_id="cmd-toctou-1",
                        command_type="pause_company",
                        contract_version="board-command-v1",
                        payload={"reason": "same"},
                        preconditions={"charter_revision": "charter-v1"},
                        expected_charter_revision="charter-v1",
                        authorize=None,
                        principal_hint="owner-1",
                        peer_pid=101,
                        now_ns=None,
                        execute=lambda _db, _p, _ts: _CommandExecution(
                            state="applied",
                            extra_result={"winner": "first"},
                        ),
                    )

                def _second_execute(_db, _p, _ts):
                    nonlocal executed_count
                    executed_count += 1
                    return _CommandExecution(
                        state="applied",
                        extra_result={"winner": "second"},
                    )

                outcome = _run_idempotent_board_command(
                    w,
                    command_id="cmd-toctou-1",
                    command_type="pause_company",
                    contract_version="board-command-v1",
                    payload={"reason": "same"},
                    preconditions={"charter_revision": "charter-v1"},
                    expected_charter_revision="charter-v1",
                    authorize=None,
                    principal_hint="owner-1",
                    peer_pid=102,
                    now_ns=None,
                    prepare_outside_tx=_concurrent_commit,
                    execute=_second_execute,
                )
                self.assertEqual(executed_count, 0)
                self.assertEqual(outcome.result.get("winner"), "first")

                # Conflicting payload committed during prepare_outside_tx must raise BoardControlConflict.
                def _concurrent_conflict() -> None:
                    _run_idempotent_board_command(
                        w,
                        command_id="cmd-toctou-2",
                        command_type="pause_company",
                        contract_version="board-command-v1",
                        payload={"reason": "different"},
                        preconditions={"charter_revision": "charter-v1"},
                        expected_charter_revision="charter-v1",
                        authorize=None,
                        principal_hint="owner-1",
                        peer_pid=103,
                        now_ns=None,
                        execute=lambda _db, _p, _ts: _CommandExecution(
                            state="applied",
                            extra_result={"winner": "conflict"},
                        ),
                    )

                with self.assertRaises(BoardControlConflict):
                    _run_idempotent_board_command(
                        w,
                        command_id="cmd-toctou-2",
                        command_type="pause_company",
                        contract_version="board-command-v1",
                        payload={"reason": "original"},
                        preconditions={"charter_revision": "charter-v1"},
                        expected_charter_revision="charter-v1",
                        authorize=None,
                        principal_hint="owner-1",
                        peer_pid=104,
                        now_ns=None,
                        prepare_outside_tx=_concurrent_conflict,
                        execute=_second_execute,
                    )

        # Bug #2b: state=='accepted' receipt must map to disposition=='accepted', never 'denied'.
        accepted_receipt = CommandReceipt(
            company_id="c1",
            command_id="cmd-acc",
            actor_id="owner-1",
            peer_pid=10,
            command_type="pause_company",
            contract_version="board-command-v1",
            payload_sha256="a" * 64,
            preconditions_json="{}",
            state="accepted",
            denial_code=None,
            result_json=None,
            applied_seq=None,
            created_at_ns=100,
            finalized_at_ns=None,
        )
        mapped = _outcome_from_receipt(accepted_receipt)
        self.assertEqual(mapped.state, "accepted")
        self.assertEqual(mapped.disposition, "accepted")

    def test_bug3_reconcile_trading_books_rechecks_charter_and_replay_in_phase2(
        self,
    ) -> None:
        with TemporaryDirectory(prefix="sd-bug3-") as tmp:
            root = Path(tmp)
            store = root / "company.sqlite"
            leases = root / "leases"
            founding = found(
                store,
                FoundingTerms("Reconcile Co", "charter-v1", "manage-company", "p1"),
            )
            with hold_company_writer(
                store, founding.company_id, lease_directory=leases
            ) as w:
                with write_uow(w) as db:
                    enable_domain_v1(db, "trading")
                bind_board_principal(
                    w, principal_id="owner-1", role_name="board_control"
                )

                def _mutate_charter_during_reconcile(*_args, **_kwargs):
                    with write_uow(w) as db:
                        db.execute(
                            "UPDATE company SET charter_revision = 'charter-v2' WHERE id = ?",
                            (founding.company_id,),
                        )
                    return {
                        "books_marked": 0,
                        "live_actions_reconciled": 0,
                        "live_fills_booked": 0,
                        "drift_detected": False,
                        "restrictions_applied": 0,
                    }

                with patch(
                    "sourdough.trading.commands.reconcile_trading_books",
                    side_effect=_mutate_charter_during_reconcile,
                ):
                    outcome = execute_execution_tier_command(
                        w,
                        command_id="cmd-rec-toctou",
                        command_type=RECONCILE_TRADING_BOOKS,
                        preconditions={"charter_revision": "charter-v1"},
                        payload={"max_quote_age_seconds": 60},
                        principal_hint="owner-1",
                        peer_pid=200,
                    )
                self.assertEqual(outcome.state, "denied")
                self.assertEqual(outcome.denial_code, "conflicting_revision")

                # Replaying an 'accepted' receipt returns disposition=='accepted'.
                with write_uow(w) as db:
                    admit_command_receipt(
                        db,
                        company_id=founding.company_id,
                        command_id="cmd-rec-acc",
                        actor_id="owner-1",
                        peer_pid=200,
                        command_type=RECONCILE_TRADING_BOOKS,
                        contract_version="execution-tier-command-v1",
                        payload_sha256="b" * 64,
                        preconditions={"charter_revision": "charter-v2"},
                        state="accepted",
                    )
                with self.assertRaises(BoardControlConflict):
                    execute_execution_tier_command(
                        w,
                        command_id="cmd-rec-acc",
                        command_type=RECONCILE_TRADING_BOOKS,
                        preconditions={"charter_revision": "charter-v2"},
                        payload={"max_quote_age_seconds": 60},
                        principal_hint="owner-1",
                        peer_pid=200,
                    )

    def test_bug4_restriction_policy_hybrid_plugin_and_connector_proxy(self) -> None:
        with TemporaryDirectory(prefix="sd-bug4-") as tmp:
            root = Path(tmp)
            store = root / "company.sqlite"
            leases = root / "leases"
            founding = found(
                store,
                FoundingTerms("Restrict Co", "charter-v1", "manage-company", "p1"),
            )
            now = time_ns()
            with hold_company_writer(
                store, founding.company_id, lease_directory=leases
            ) as w:
                with write_uow(w) as db:
                    enable_domain_v1(db, "trading")
                    item, _ = create_work_item(
                        db,
                        company_id=founding.company_id,
                        owner_agent_id=founding.founder_id,
                        duty_kind=DUTY_TRADING_DECISION,
                        source_kind="unit",
                        source_id="src-r1",
                        now_ns=now,
                    )
                    run = claim_work_run(
                        db,
                        company_id=founding.company_id,
                        work_item_id=item.work_item_id,
                        lease_owner="worker-1",
                        lease_ttl_ns=3_600_000_000_000,
                        now_ns=now + 1,
                    )
                claim = WorkRunClaim(
                    company_id=founding.company_id,
                    founder_id=founding.founder_id,
                    duty_id=item.work_item_id,
                    run_id=run.run_id,
                    fencing_token=run.fencing_token,
                    grant_id=founding.grant_id,
                    grant_scope="manage-company",
                    purpose="manage-company",
                )
                bind_board_principal(
                    w, principal_id="owner-1", role_name="board_control"
                )

                # 1. execution:all MUST block execution:paper & execution:live in RestrictionPolicy & HybridExecution.
                trading_guard = TradingDomainPlugin().restriction_guard()
                assert trading_guard is not None
                apply_company_restriction(
                    w,
                    command_id="cmd-r-all",
                    restriction_id="r-exec-all",
                    expected_restriction_revision=0,
                    cause_category="trading_risk_pause",
                    scope_ref="EXECUTION:ALL",
                    reason="Risk drill",
                    charter_revision="charter-v1",
                    principal_hint="owner-1",
                    restriction_guards=(trading_guard,),
                )
                with scoped_reader(store) as db:
                    self.assertTrue(
                        find_blocking_restrictions(
                            db, founding.company_id, target_scope_ref="execution:paper"
                        )
                    )
                    self.assertTrue(
                        find_environment_blocking_restrictions(
                            db, founding.company_id, ENV_PAPER
                        )
                    )
                    self.assertTrue(
                        find_environment_blocking_restrictions(
                            db, founding.company_id, ENV_LIVE
                        )
                    )
                    ok_duty, reason_duty = _no_trading_risk_restriction(db, item)
                    self.assertFalse(ok_duty)
                    self.assertIsNotNone(reason_duty)

                gate = DeterministicControlPlaneGate()
                proposal = PlaneExecutionProposal(
                    proposal_id="prop-1",
                    plane="code",
                    engine_id="rule-1",
                    engine_revision="rev-1",
                    action_kind="trial_decision",
                    rationale="Test execution:all hierarchical block",
                    decision_at_ns=now + 2,
                    evidence=(
                        DecisionEvidence(
                            kind="work_item",
                            resource_id=item.work_item_id,
                            revision="rev-1",
                            observed_at_ns=now + 1,
                            available_at_ns=now + 1,
                        ),
                    ),
                    target_scope_ref="execution:paper",
                    proposed_notional_minor_units=100,
                )
                with self.assertRaises(HybridControlGateDenied) as ctx_err:
                    gate.commit(w, claim, proposal, now_ns=now + 2)
                self.assertIn("active_restriction:", str(ctx_err.exception))

                # 2. ConnectorProxy: blocks new external effectful execute under company:all,
                #    while permitting lookup/replay reconciliation AND internal llm_inference!
                ext_adapter = _StubConnectorAdapter(kind="stub_ext")
                int_adapter = _StubConnectorAdapter(
                    kind="stub_internal", requires_credential=False
                )
                vault = InMemorySecretVault({"envref:STUB_KEY": "stub-secret-value"})
                adapter_reg = ConnectorAdapterRegistry()
                adapter_reg.register(ext_adapter)
                adapter_reg.register(int_adapter)
                proxy = ConnectorProxy(adapter_reg, secret_vault=vault)
                ext_binding = register_connector_binding(
                    w,
                    company_id=founding.company_id,
                    binding_id="ext-paper",
                    connector_kind="stub_ext",
                    environment="paper",
                    endpoint_url="https://api.example.com",
                    allowed_hosts=("api.example.com",),
                    operations=ext_adapter.manifest.operations,
                    credential_handle_ref="envref:STUB_KEY",
                    actor_id="owner-1",
                    now_ns=now + 3,
                )
                grant_connector_access(
                    w,
                    company_id=founding.company_id,
                    agent_id=founding.founder_id,
                    standing_grant_id=founding.grant_id,
                    binding_id=ext_binding.binding_id,
                    binding_revision=ext_binding.revision,
                    allowed_operations=("read_data", "write_order"),
                    granted_by_actor_id="owner-1",
                    now_ns=now + 4,
                )
                int_binding = register_connector_binding(
                    w,
                    company_id=founding.company_id,
                    binding_id="int-llm",
                    connector_kind="stub_internal",
                    environment="internal",
                    endpoint_url="https://internal.local",
                    allowed_hosts=("internal.local",),
                    operations=int_adapter.manifest.operations,
                    credential_handle_ref=None,
                    actor_id="owner-1",
                    now_ns=now + 5,
                )
                grant_connector_access(
                    w,
                    company_id=founding.company_id,
                    agent_id=founding.founder_id,
                    standing_grant_id=founding.grant_id,
                    binding_id=int_binding.binding_id,
                    binding_revision=int_binding.revision,
                    allowed_operations=("read_data", "write_order"),
                    granted_by_actor_id="owner-1",
                    now_ns=now + 6,
                )

                # Clear execution:all first so we can establish an unknown external write,
                # then pause company:all and verify lookup STILL succeeds while new execute is blocked!
                with write_uow(w) as db:
                    db.execute(
                        "UPDATE restriction_cause SET active = 0 WHERE company_id = ?",
                        (founding.company_id,),
                    )
                adm_1 = issue_connector_admission(
                    w,
                    company_id=founding.company_id,
                    binding_id=ext_binding.binding_id,
                    binding_revision=ext_binding.revision,
                    operation="write_order",
                    request_id="ext-key-1",
                    payload={"qty": 1},
                    issued_by_service="trading.execution_service",
                    actor_id=founding.founder_id,
                    now_ns=now + 8,
                )
                adm_2 = issue_connector_admission(
                    w,
                    company_id=founding.company_id,
                    binding_id=ext_binding.binding_id,
                    binding_revision=ext_binding.revision,
                    operation="write_order",
                    request_id="ext-key-new",
                    payload={"qty": 2},
                    issued_by_service="trading.execution_service",
                    actor_id=founding.founder_id,
                    now_ns=now + 8,
                )
                adm_3 = issue_connector_admission(
                    w,
                    company_id=founding.company_id,
                    binding_id=int_binding.binding_id,
                    binding_revision=int_binding.revision,
                    operation="write_order",
                    request_id="int-key-1",
                    payload={"prompt": "ping"},
                    issued_by_service="runtime.llm_service",
                    actor_id=founding.founder_id,
                    now_ns=now + 8,
                )
                ext_adapter.next_execute = ConnectorResponse(
                    status="unknown",
                    payload={"reason": "timeout"},
                    indeterminate=True,
                )
                unknown_resp = proxy.invoke(
                    w,
                    claim,
                    binding_id="ext-paper",
                    operation="write_order",
                    request_id="ext-key-1",
                    payload={"qty": 1},
                    admission_id=adm_1.admission_id,
                    now_ns=now + 10,
                )
                self.assertEqual(unknown_resp.status, "unknown")
                ext_adapter.next_execute = None

                # Pause entire company:all
                apply_company_restriction(
                    w,
                    command_id="cmd-pause-co",
                    restriction_id="r-co-all",
                    expected_restriction_revision=0,
                    cause_category="operator_pause",
                    scope_ref="company:all",
                    reason="Emergency company pause",
                    charter_revision="charter-v1",
                    principal_hint="owner-1",
                )
                # (a) New external effectful execute MUST be blocked by company:all
                with self.assertRaises(ConnectorUnauthorized):
                    proxy.invoke(
                        w,
                        claim,
                        binding_id="ext-paper",
                        operation="write_order",
                        request_id="ext-key-new",
                        payload={"qty": 2},
                        admission_id=adm_2.admission_id,
                        now_ns=now + 11,
                    )
                # (b) Reconciliation lookup for prior unknown write MUST succeed during company:all pause!
                rec_resp = proxy.invoke(
                    w,
                    claim,
                    binding_id="ext-paper",
                    operation="write_order",
                    request_id="ext-key-1",
                    payload={"qty": 1},
                    admission_id=adm_1.admission_id,
                    now_ns=now + 12,
                )
                self.assertEqual(rec_resp.status, "observed")
                self.assertEqual(len(ext_adapter.lookup_calls), 1)
                # (c) Internal binding (e.g. llm_inference) MUST still execute during company:all pause!
                int_resp = proxy.invoke(
                    w,
                    claim,
                    binding_id="int-llm",
                    operation="write_order",
                    request_id="int-key-1",
                    payload={"prompt": "ping"},
                    admission_id=adm_3.admission_id,
                    now_ns=now + 13,
                )
                self.assertEqual(int_resp.status, "observed")
                # (d) Explicit connector:{binding_id} restriction MUST block even internal binding!
                apply_company_restriction(
                    w,
                    command_id="cmd-r-int",
                    restriction_id="r-int-llm",
                    expected_restriction_revision=0,
                    cause_category="connector_pause",
                    scope_ref="connector:int-llm",
                    reason="Disable internal binding",
                    charter_revision="charter-v1",
                    principal_hint="owner-1",
                )
                with scoped_reader(store) as db:
                    self.assertTrue(
                        find_connector_blocking_restrictions(
                            db,
                            founding.company_id,
                            binding_id="int-llm",
                            environment="internal",
                            operation_mode="read",
                        )
                    )
                with self.assertRaises(ConnectorUnauthorized):
                    proxy.invoke(
                        w,
                        claim,
                        binding_id="int-llm",
                        operation="read_data",
                        request_id="int-key-2",
                        payload={},
                        now_ns=now + 14,
                    )

    def test_bug6_arm_trading_schedule_rearm_cancels_prior_timer_cleanly(self) -> None:
        with TemporaryDirectory(prefix="sd-bug6-") as tmp:
            root = Path(tmp)
            store = root / "company.sqlite"
            leases = root / "leases"
            founding = found(
                store, FoundingTerms("Sched Co", "charter-v1", "manage-company", "p1")
            )
            with hold_company_writer(
                store, founding.company_id, lease_directory=leases
            ) as w:
                with write_uow(w) as db:
                    enable_domain_v1(db, "trading")

            def _run_arm(delay: str) -> dict:
                buf = StringIO()
                argv = [
                    "sourdough",
                    "arm-trading-schedule",
                    str(store),
                    "--company-id",
                    founding.company_id,
                    "--lease-dir",
                    str(leases),
                    "--agent-id",
                    founding.founder_id,
                    "--decision-delay",
                    delay,
                    "--reconcile-delay",
                    "30",
                ]
                with patch("sys.stdout", buf), patch("sys.argv", argv):
                    rc = cli_main()
                self.assertEqual(rc, 0)
                return json.loads(buf.getvalue())

            first = _run_arm("120")
            second = _run_arm("240")
            self.assertEqual(len(first["armed_conditions"]), 2)
            self.assertEqual(len(second["armed_conditions"]), 2)
            with scoped_reader(store) as db:
                armed = int(
                    db.execute(
                        "SELECT COUNT(*) FROM work_conditions WHERE company_id = ? AND status = 'armed'",
                        (founding.company_id,),
                    ).fetchone()[0]
                )
                cancelled = int(
                    db.execute(
                        "SELECT COUNT(*) FROM work_conditions WHERE company_id = ? AND status = 'cancelled'",
                        (founding.company_id,),
                    ).fetchone()[0]
                )
            self.assertEqual(armed, 2)
            self.assertEqual(cancelled, 2)


if __name__ == "__main__":
    unittest.main()
