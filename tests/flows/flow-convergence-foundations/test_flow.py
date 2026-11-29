"""Connected Flow: Architecture Convergence Foundations (Wave 1)."""

from __future__ import annotations

import ast
import json
import unittest
from collections import defaultdict
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time_ns
from unittest.mock import patch

from sourdough.agent_desk import allocate_run_scratch
from sourdough.board_control import apply_company_restriction, bind_board_principal
from sourdough.cli import main as cli_main
from sourdough.company import FoundingTerms, found
from sourdough.connectors.protocol import (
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
from sourdough.duty_run import WorkRunClaim
from sourdough.runtime.hybrid_execution import (
    DeterministicControlPlaneGate,
    HybridControlGateDenied,
    PlaneExecutionProposal,
)
from sourdough.runtime.kernel import (
    DecisionEvidence,
    claim_work_run,
    create_work_item,
)
from sourdough.secret_vault import InMemorySecretVault
from sourdough.storage.db import scoped_reader, write_uow
from sourdough.storage.schema import (
    canonical_domain_name,
    discovered_domains,
    enable_domain_v1,
    verify_v1_schema,
)
from sourdough.trading.plugin import TradingDomainPlugin
from sourdough.writer_lease import hold_company_writer

_SRC_ROOT = Path(__file__).resolve().parents[3] / "src" / "sourdough"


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
    idx = [0]
    stack: list[str] = []
    on_stack: set[str] = set()
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        indices[v] = lowlink[v] = idx[0]
        idx[0] += 1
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


class _FlowAdapter:
    max_cost_per_call_minor_units = 5

    def __init__(self) -> None:
        self.fail_indeterminate = False
        self.lookups = 0
        self._manifest = ConnectorManifest(
            connector_kind="flow_ext",
            adapter_revision="flow-v1",
            operations=(
                OperationSpec(
                    name="dispatch",
                    mode="effectful",
                    supports_lookup=True,
                ),
            ),
            supports_lookup=True,
            requires_credential=True,
        )

    @property
    def manifest(self) -> ConnectorManifest:
        return self._manifest

    def execute(
        self, request: ConnectorRequest, *, secret, timeout_seconds: float
    ) -> ConnectorResponse:
        del secret, timeout_seconds
        if self.fail_indeterminate:
            return ConnectorResponse(
                status="unknown", payload={"reason": "timeout"}, indeterminate=True
            )
        return ConnectorResponse(
            status="observed",
            payload={"ok": True, "request_id": request.request_id},
            source_ref=f"exec:{request.request_id}",
            cost_minor_units=5,
        )

    def lookup(
        self, request: ConnectorRequest, *, secret, timeout_seconds: float
    ) -> ConnectorResponse:
        del secret, timeout_seconds
        self.lookups += 1
        return ConnectorResponse(
            status="observed",
            payload={"reconciled": True, "request_id": request.request_id},
            source_ref=f"lookup:{request.request_id}",
            cost_minor_units=0,
        )


class ConnectedFlow(unittest.TestCase):
    def test_end_to_end(self) -> None:
        # 1. Zero circular dependencies across the entire src/sourdough/ package.
        self.assertEqual(_find_sccs(include_lazy=False), [])
        self.assertEqual(_find_sccs(include_lazy=True), [])

        # 2. L0 schema-pack entry points discover Core + Trading with v1 compatibility.
        self.assertIn("core", discovered_domains())
        self.assertIn("trading", discovered_domains())
        self.assertEqual(canonical_domain_name("paper"), "trading")

        with TemporaryDirectory(prefix="sd-flow-conv1-") as tmp:
            root = Path(tmp)
            store = root / "company.sqlite"
            leases = root / "leases"
            founding = found(
                store,
                FoundingTerms("Convergence Co", "charter-v1", "manage-company", "p1"),
            )
            now = time_ns()
            with hold_company_writer(
                store, founding.company_id, lease_directory=leases
            ) as w:
                with write_uow(w) as db:
                    self.assertTrue(enable_domain_v1(db, "trading"))
                    self.assertEqual(
                        verify_v1_schema(db), frozenset({"core", "trading"})
                    )
                    item, _ = create_work_item(
                        db,
                        company_id=founding.company_id,
                        owner_agent_id=founding.founder_id,
                        duty_kind="trading.decision",
                        source_kind="flow",
                        source_id="src-flow-1",
                        now_ns=now,
                    )
                    run = claim_work_run(
                        db,
                        company_id=founding.company_id,
                        work_item_id=item.work_item_id,
                        lease_owner="flow-worker",
                        lease_ttl_ns=3_600_000_000_000,
                        now_ns=now + 1,
                    )
                # 3. Live scratch preservation across concurrent allocation.
                live_scratch = allocate_run_scratch(
                    store, founding.founder_id, run.run_id
                )
                marker = live_scratch / "active.dat"
                marker.write_text("alive", encoding="utf-8")
                allocate_run_scratch(store, founding.founder_id, "other-run")
                self.assertTrue(marker.is_file())

                bind_board_principal(
                    w, principal_id="board-owner", role_name="board_control"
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

                # 4. ConnectorProxy indeterminate -> company pause -> lookup allowed, new execute blocked.
                adapter = _FlowAdapter()
                adapter_reg = ConnectorAdapterRegistry()
                adapter_reg.register(adapter)
                proxy = ConnectorProxy(
                    adapter_reg,
                    secret_vault=InMemorySecretVault(
                        {"envref:FLOW_KEY": "flow-secret"}
                    ),
                )
                binding = register_connector_binding(
                    w,
                    company_id=founding.company_id,
                    binding_id="flow-paper",
                    connector_kind="flow_ext",
                    environment="paper",
                    endpoint_url="https://api.example.com",
                    allowed_hosts=("api.example.com",),
                    operations=adapter.manifest.operations,
                    credential_handle_ref="envref:FLOW_KEY",
                    actor_id="board-owner",
                    now_ns=now + 1,
                )
                grant_connector_access(
                    w,
                    company_id=founding.company_id,
                    agent_id=founding.founder_id,
                    standing_grant_id=founding.grant_id,
                    binding_id=binding.binding_id,
                    binding_revision=binding.revision,
                    allowed_operations=("dispatch",),
                    granted_by_actor_id="board-owner",
                    now_ns=now + 1,
                )
                adm_1 = issue_connector_admission(
                    w,
                    company_id=founding.company_id,
                    binding_id=binding.binding_id,
                    binding_revision=binding.revision,
                    operation="dispatch",
                    request_id="flow-k1",
                    payload={"x": 1},
                    issued_by_service="trading.execution_service",
                    actor_id=founding.founder_id,
                    now_ns=now + 2,
                )
                adm_2 = issue_connector_admission(
                    w,
                    company_id=founding.company_id,
                    binding_id=binding.binding_id,
                    binding_revision=binding.revision,
                    operation="dispatch",
                    request_id="flow-k2",
                    payload={"x": 2},
                    issued_by_service="trading.execution_service",
                    actor_id=founding.founder_id,
                    now_ns=now + 2,
                )
                adapter.fail_indeterminate = True
                unknown_resp = proxy.invoke(
                    w,
                    claim,
                    binding_id="flow-paper",
                    operation="dispatch",
                    request_id="flow-k1",
                    payload={"x": 1},
                    admission_id=adm_1.admission_id,
                    now_ns=now + 2,
                )
                self.assertEqual(unknown_resp.status, "unknown")
                adapter.fail_indeterminate = False

                trading_guard = TradingDomainPlugin().restriction_guard()
                assert trading_guard is not None
                apply_company_restriction(
                    w,
                    command_id="cmd-exec-all",
                    restriction_id="r-flow-exec-all",
                    expected_restriction_revision=0,
                    cause_category="trading_risk_pause",
                    scope_ref="execution:all",
                    reason="Flow pause",
                    charter_revision="charter-v1",
                    principal_hint="board-owner",
                    restriction_guards=(trading_guard,),
                )
                # HybridExecution blocks execution:paper under execution:all
                gate = DeterministicControlPlaneGate()
                with self.assertRaises(HybridControlGateDenied) as ctx_err:
                    gate.commit(
                        w,
                        claim,
                        PlaneExecutionProposal(
                            proposal_id="flow-prop-1",
                            plane="code",
                            engine_id="flow-rule",
                            engine_revision="rev-1",
                            action_kind="trial_decision",
                            rationale="Blocked by execution:all",
                            decision_at_ns=now + 3,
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
                            proposed_notional_minor_units=10,
                        ),
                        now_ns=now + 3,
                    )
                self.assertIn("active_restriction:", str(ctx_err.exception))

                # ConnectorProxy blocks new execute under execution:all, permits lookup reconciliation!
                with self.assertRaises(ConnectorUnauthorized):
                    proxy.invoke(
                        w,
                        claim,
                        binding_id="flow-paper",
                        operation="dispatch",
                        request_id="flow-k2",
                        payload={"x": 2},
                        admission_id=adm_2.admission_id,
                        now_ns=now + 4,
                    )
                reconciled = proxy.invoke(
                    w,
                    claim,
                    binding_id="flow-paper",
                    operation="dispatch",
                    request_id="flow-k1",
                    payload={"x": 1},
                    admission_id=adm_1.admission_id,
                    now_ns=now + 5,
                )
                self.assertEqual(reconciled.status, "observed")
                self.assertEqual(adapter.lookups, 1)

            # 5. arm-trading-schedule re-arm cancels prior armed timers cleanly.
            for delay in ("120", "180"):
                out = StringIO()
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
                with patch("sys.stdout", out), patch("sys.argv", argv):
                    rc = cli_main()
                self.assertEqual(rc, 0)
                self.assertEqual(len(json.loads(out.getvalue())["armed_conditions"]), 2)
            with scoped_reader(store) as db:
                self.assertEqual(
                    int(
                        db.execute(
                            "SELECT COUNT(*) FROM work_conditions WHERE company_id = ? AND status = 'armed'",
                            (founding.company_id,),
                        ).fetchone()[0]
                    ),
                    2,
                )


if __name__ == "__main__":
    unittest.main()
