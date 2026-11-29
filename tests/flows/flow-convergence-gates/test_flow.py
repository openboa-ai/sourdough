"""Connected E2E flow for Wave 2: IdempotentCommandGate, ExecutionPreFlightGate, and write_uow."""

from __future__ import annotations

import ast
import json
import unittest
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time_ns
from typing import Any

from sourdough.board_control import (
    BOARD_CONTROL_ROLE,
    BoardControlConflict,
    apply_company_restriction,
    bind_board_principal,
)
from sourdough.company import FoundingTerms, found
from sourdough.connectors import (
    ConnectorAdapter,
    ConnectorAdapterRegistry,
    ConnectorManifest,
    ConnectorProxy,
    ConnectorRequest,
    ConnectorResponse,
    OperationSpec,
    grant_connector_access,
    register_connector_binding,
)
from sourdough.employment import WorkRunClaim
from sourdough.errors import CommandInProgressError
from sourdough.runtime.hybrid_execution import (
    ConnectorEffectIntent,
    DeterministicControlPlaneGate,
    EffectAdmissionDecision,
    HybridControlGateDenied,
    PlaneExecutionProposal,
)
from sourdough.runtime.work_kernel import (
    DecisionEvidence,
    claim_work_run,
    create_work_item,
    work_item_evidence_revision,
)
from sourdough.secret_vault import InMemorySecretVault
from sourdough.storage.checkpoint import checkpoint_store, restore_store
from sourdough.storage.command_gate import (
    CommandAuditSpec,
    CommandCommit,
    canonical_command_sha256,
    run_idempotent_command,
)
from sourdough.storage.db import StorageRefused, write_uow
from sourdough.storage.schema import enable_domain_v1
from sourdough.trading.commands import (
    OPEN_COMPANY_PAPER_BOOK,
    execute_execution_tier_command,
)
from sourdough.trading.plugin import TradingDomainPlugin
from sourdough.writer_lease import hold_company_writer

_SRC_ROOT = Path(__file__).resolve().parents[3] / "src" / "sourdough"


@dataclass
class _FlowGuardStub:
    read_private_desk: bool = False
    read_peer_input: bool = False


class _EchoEffectAdapter(ConnectorAdapter):
    def __init__(self) -> None:
        self.executed_requests: list[str] = []
        self._manifest = ConnectorManifest(
            connector_kind="flow_gate_echo",
            adapter_revision="echo-v1",
            requires_credential=False,
            operations=(
                OperationSpec(
                    name="dispatch",
                    mode="effectful",
                    request_schema={
                        "type": "object",
                        "required": ["qty"],
                        "properties": {"qty": {"type": "integer", "minimum": 1}},
                        "additionalProperties": False,
                    },
                ),
            ),
        )

    @property
    def manifest(self) -> ConnectorManifest:
        return self._manifest

    def execute(
        self,
        request: ConnectorRequest,
        *,
        secret: Any = None,
        timeout_seconds: float = 15.0,
    ) -> ConnectorResponse:
        self.executed_requests.append(request.idempotency_key)
        return ConnectorResponse(
            status="observed",
            payload={"qty": request.payload["qty"], "accepted": True},
        )

    def lookup(
        self,
        *,
        binding: Any,
        operation: str,
        idempotency_key: str,
        payload: Any,
        secrets: Any,
        timeout_seconds: float,
    ) -> ConnectorResponse:
        return ConnectorResponse(status="unknown", payload={}, indeterminate=True)


class ConnectedFlow(unittest.TestCase):
    def test_end_to_end(self) -> None:
        with TemporaryDirectory(prefix="sd-flow-convergence-gates-") as tmp:
            root = Path(tmp)
            store = root / "company.sqlite"
            leases = root / "leases"
            founded = found(
                store,
                FoundingTerms("flow-gates", "charter-g1", "paper", "profile-v1"),
            )
            cid = founded.company_id
            agent_id = founded.founder_id

            # 1. Board command through Tier-2 run_board_command + write_uow
            with hold_company_writer(store, cid, lease_directory=leases) as writer:
                with write_uow(writer) as db:
                    enable_domain_v1(db, "trading", company_id=cid, actor_id="setup")
                bind_board_principal(
                    writer, principal_id="chair", role_name=BOARD_CONTROL_ROLE
                )
                first = execute_execution_tier_command(
                    writer,
                    command_id="cmd-open-book-1",
                    command_type=OPEN_COMPANY_PAPER_BOOK,
                    preconditions={"charter_revision": "charter-g1"},
                    payload={
                        "account_id": "paper-main",
                        "book_name": "Main Paper Book",
                        "starting_minor_units": 5_000_000,
                        "exposure_limit_minor_units": 2_000_000,
                    },
                    principal_hint="chair",
                )
                replay = execute_execution_tier_command(
                    writer,
                    command_id="cmd-open-book-1",
                    command_type=OPEN_COMPANY_PAPER_BOOK,
                    preconditions={"charter_revision": "charter-g1"},
                    payload={
                        "account_id": "paper-main",
                        "book_name": "Main Paper Book",
                        "starting_minor_units": 5_000_000,
                        "exposure_limit_minor_units": 2_000_000,
                    },
                    principal_hint="chair",
                )
                self.assertEqual(first.state, "applied")
                self.assertEqual(replay.result, first.result)
                with self.assertRaises(BoardControlConflict):
                    execute_execution_tier_command(
                        writer,
                        command_id="cmd-open-book-1",
                        command_type=OPEN_COMPANY_PAPER_BOOK,
                        preconditions={"charter_revision": "charter-g1"},
                        payload={
                            "account_id": "paper-other",
                            "book_name": "Conflicting Book",
                            "starting_minor_units": 5_000_000,
                            "exposure_limit_minor_units": 2_000_000,
                        },
                        principal_hint="chair",
                    )

                # 2. Tier-1 two-phase accept crash -> fail-closed -> idempotent reconcile
                sha = canonical_command_sha256({"step": "sync"})
                with self.assertRaises(RuntimeError):
                    run_idempotent_command(
                        writer,
                        command_id="cmd-2p-crash",
                        command_type="ops.sync",
                        contract_version="ops-v1",
                        payload_sha256=sha,
                        preconditions={},
                        authorize=lambda _db: "chair",
                        prepare_outside_tx=lambda _actor: (_ for _ in ()).throw(
                            RuntimeError("network reset")
                        ),
                        execute=lambda _db, _a, _ts, _p: CommandCommit(state="applied"),
                        on_replay=lambda _db, r: json.loads(r.result_json or "{}"),
                        two_phase_accept=True,
                    )
                with self.assertRaises(CommandInProgressError):
                    run_idempotent_command(
                        writer,
                        command_id="cmd-2p-crash",
                        command_type="ops.sync",
                        contract_version="ops-v1",
                        payload_sha256=sha,
                        preconditions={},
                        authorize=lambda _db: "chair",
                        execute=lambda _db, _a, _ts: CommandCommit(state="applied"),
                        on_replay=lambda _db, r: json.loads(r.result_json or "{}"),
                    )
                final = run_idempotent_command(
                    writer,
                    command_id="cmd-2p-crash",
                    command_type="ops.sync",
                    contract_version="ops-v1",
                    payload_sha256=sha,
                    preconditions={},
                    authorize=lambda _db: "chair",
                    execute=lambda _db, _a, _ts: CommandCommit(state="applied"),
                    on_replay=lambda _db, r: json.loads(r.result_json or "{}"),
                    reconcile_accepted=lambda _db, _r, _a, _ts: CommandCommit(
                        state="applied",
                        result={"status": "recovered"},
                        audit=CommandAuditSpec(
                            domain="ops",
                            entity_type="company",
                            entity_id=cid,
                            event_type="ops.sync_recovered",
                            payload={"status": "recovered"},
                        ),
                        value={"status": "recovered"},
                    ),
                )
                self.assertEqual(final, {"status": "recovered"})

                # 3. HybridControlGate + ExecutionPreFlightGate + ConnectorProxy.preflight
                adapter = _EchoEffectAdapter()
                registry = ConnectorAdapterRegistry()
                registry.register(adapter)
                proxy = ConnectorProxy(
                    registry, secret_vault=InMemorySecretVault({}), loopback_only=True
                )
                binding = register_connector_binding(
                    writer,
                    company_id=cid,
                    binding_id="conn-echo-1",
                    connector_kind="flow_gate_echo",
                    environment="paper",
                    endpoint_url="http://127.0.0.1:18082/echo",
                    allowed_hosts=("127.0.0.1",),
                    credential_handle_ref=None,
                    operations=adapter.manifest.operations,
                    actor_id="chair",
                    allow_loopback=True,
                )
                grant_connector_access(
                    writer,
                    company_id=cid,
                    agent_id=agent_id,
                    standing_grant_id=founded.grant_id,
                    binding_id=binding.binding_id,
                    binding_revision=binding.revision,
                    allowed_operations=("dispatch",),
                    granted_by_actor_id="chair",
                )
                now = time_ns()
                with write_uow(writer) as db:
                    item, _ = create_work_item(
                        db,
                        company_id=cid,
                        owner_agent_id=agent_id,
                        duty_kind="agent.shift",
                        source_kind="flow_gates",
                        source_id="hybrid-1",
                        payload={},
                        now_ns=now,
                    )
                    run = claim_work_run(
                        db,
                        company_id=cid,
                        work_item_id=item.work_item_id,
                        lease_owner="flow-worker",
                        lease_ttl_ns=60_000_000_000,
                        now_ns=now,
                    )
                    claim = WorkRunClaim(
                        company_id=cid,
                        founder_id=agent_id,
                        duty_id=item.work_item_id,
                        run_id=run.run_id,
                        fencing_token=run.fencing_token,
                        grant_id=founded.grant_id,
                        grant_scope="paper",
                        purpose="paper",
                    )

                gate = DeterministicControlPlaneGate(
                    connector_proxy=proxy,
                    effect_authorizers={
                        "flow_gate_echo": lambda _db, _c, _a, _b, _op, payload, _prop: (
                            EffectAdmissionDecision(
                                issued_by_service="flow_gate.service",
                                authoritative_notional_minor_units=int(payload["qty"])
                                * 100,
                            )
                        )
                    },
                    max_notional_minor_units=10_000,
                )

                item_ev = DecisionEvidence(
                    kind="work_item",
                    resource_id=item.work_item_id,
                    revision=work_item_evidence_revision(
                        item.work_item_id,
                        company_id=cid,
                        owner_agent_id=agent_id,
                        duty_kind=item.duty_kind,
                        source_kind=item.source_kind,
                        source_id=item.source_id,
                        payload_json=item.payload_json,
                        created_at_ns=item.created_at_ns,
                    ),
                    observed_at_ns=now,
                    available_at_ns=now,
                )

                # Tainted shift blocked by ExecutionPreFlightGate
                tainted_guard = _FlowGuardStub(read_private_desk=True)
                with self.assertRaisesRegex(
                    HybridControlGateDenied, "shift_flow_guard_private_desk_taint"
                ):
                    gate.commit(
                        writer,
                        claim,
                        PlaneExecutionProposal(
                            proposal_id="prop-tainted",
                            plane="code",
                            engine_id="code-eng-1",
                            engine_revision="r1",
                            decision_at_ns=now,
                            action_kind="proceed",
                            rationale="should be blocked by private desk taint",
                            evidence=(item_ev,),
                            target_scope_ref="execution:paper",
                            proposed_notional_minor_units=100,
                            connector_effect=ConnectorEffectIntent(
                                binding_id=binding.binding_id,
                                operation="dispatch",
                                request_id="req-tainted",
                                payload={"qty": 1},
                                expected_environment="paper",
                            ),
                        ),
                        flow_guard=tainted_guard,
                        now_ns=now,
                    )
                self.assertEqual(adapter.executed_requests, [])

                # Clean authorized proposal dispatches through ConnectorProxy
                clean_commit = gate.commit(
                    writer,
                    claim,
                    PlaneExecutionProposal(
                        proposal_id="prop-clean",
                        plane="code",
                        engine_id="code-eng-1",
                        engine_revision="r1",
                        decision_at_ns=now,
                        action_kind="proceed",
                        rationale="authorized paper dispatch",
                        evidence=(item_ev,),
                        target_scope_ref="execution:paper",
                        proposed_notional_minor_units=200,
                        connector_effect=ConnectorEffectIntent(
                            binding_id=binding.binding_id,
                            operation="dispatch",
                            request_id="req-clean",
                            payload={"qty": 2},
                            expected_environment="paper",
                        ),
                    ),
                    flow_guard=_FlowGuardStub(),
                    now_ns=now,
                )
                assert clean_commit.connector_response is not None
                self.assertEqual(
                    clean_commit.connector_response.status,
                    "observed",
                    repr(clean_commit.connector_response),
                )
                self.assertIsNotNone(clean_commit.admission_id)
                self.assertEqual(len(adapter.executed_requests), 1)

                # Active execution:all restriction blocks execution:paper proposal
                apply_company_restriction(
                    writer,
                    command_id="cmd-pause-exec",
                    restriction_id="pause-all-exec",
                    charter_revision="charter-g1",
                    cause_category="operator_pause",
                    scope_ref="execution:all",
                    expected_restriction_revision=0,
                    reason="maintenance pause",
                    principal_hint="chair",
                    restriction_guards=(TradingDomainPlugin().restriction_guard(),),
                )
                with self.assertRaisesRegex(HybridControlGateDenied, "pause-all-exec"):
                    gate.commit(
                        writer,
                        claim,
                        PlaneExecutionProposal(
                            proposal_id="prop-paused",
                            plane="code",
                            engine_id="code-eng-1",
                            engine_revision="r1",
                            decision_at_ns=now,
                            action_kind="proceed",
                            rationale="should be blocked by execution:all",
                            evidence=(item_ev,),
                            target_scope_ref="execution:paper",
                            proposed_notional_minor_units=100,
                            connector_effect=ConnectorEffectIntent(
                                binding_id=binding.binding_id,
                                operation="dispatch",
                                request_id="req-paused",
                                payload={"qty": 1},
                                expected_environment="paper",
                            ),
                        ),
                        flow_guard=_FlowGuardStub(),
                        now_ns=now,
                    )
                self.assertEqual(len(adapter.executed_requests), 1)

            # 4. Retired store fails closed on write_uow / open_writer
            archive = root / "snap.sd"
            restored = root / "restored.sqlite"
            checkpoint_store(store, cid, archive, lease_directory=leases)
            restore_store(store, cid, archive, restored, lease_directory=leases)
            from sourdough.storage.db import open_writer

            with self.assertRaisesRegex(StorageRefused, "retired"):
                open_writer(store)

            # 5. AST gate invariants hold across src/sourdough
            for py in sorted(_SRC_ROOT.rglob("*.py")):
                rel = str(py.relative_to(_SRC_ROOT))
                tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
                for node in ast.walk(tree):
                    if (
                        isinstance(node, ast.Attribute)
                        and node.attr == "_adapters"
                        and not (
                            isinstance(node.value, ast.Name) and node.value.id == "self"
                        )
                    ):
                        self.assertTrue(
                            rel.startswith("connectors/"),
                            f"Private ._adapters access outside connectors/: {rel}:{node.lineno}",
                        )
                    if isinstance(node, ast.FunctionDef) and node.name == "_connect":
                        self.assertEqual(
                            rel,
                            "trading/nautilus_paper.py",
                            f"Forbidden company._connect definition: {rel}:{node.lineno}",
                        )


if __name__ == "__main__":
    unittest.main()
