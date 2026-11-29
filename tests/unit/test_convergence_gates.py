"""Unit tests and AST architectural guards for Wave 2 convergence gates."""

from __future__ import annotations

import ast
import json
import unittest
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time_ns
from typing import Any

from sourdough.board_control import (
    BOARD_CONTROL_ROLE,
    BoardControlConflict,
    BoardControlForbidden,
    bind_board_principal,
    run_board_command,
)
from sourdough.company import FoundingTerms, found
from sourdough.connectors import (
    ConnectorAdapter,
    ConnectorAdapterRegistry,
    ConnectorManifest,
    ConnectorProxy,
    ConnectorRequest,
    ConnectorResponse,
    ConnectorUnauthorized,
    OperationSpec,
    grant_connector_access,
    register_connector_binding,
    verify_fenced_actor,
)
from sourdough.employment import WorkRunClaim
from sourdough.errors import CommandInProgressError
from sourdough.runtime.work_kernel import claim_work_run, create_work_item
from sourdough.secret_vault import InMemorySecretVault
from sourdough.storage.command_gate import (
    CommandAuditSpec,
    CommandCommit,
    canonical_command_sha256,
    run_idempotent_command,
)
from sourdough.storage.db import open_reader, read_tx, scoped_reader
from sourdough.storage.kernel import CommandConflict, CommandReceipt
from sourdough.writer_lease import hold_company_writer

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC_ROOT = _REPO_ROOT / "src" / "sourdough"


@dataclass
class _StubFlowGuard:
    read_private_desk: bool = False
    read_peer_input: bool = False


class _DummyAdapter(ConnectorAdapter):
    def __init__(self) -> None:
        self._manifest = ConnectorManifest(
            connector_kind="dummy_gate_test",
            adapter_revision="dummy-v1",
            requires_credential=False,
            operations=(
                OperationSpec(
                    name="submit",
                    mode="write",
                    request_schema={
                        "type": "object",
                        "required": ["amount"],
                        "properties": {"amount": {"type": "integer", "minimum": 1}},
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
        return ConnectorResponse(status="observed", payload={"ok": True})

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


def _find_sccs(include_lazy: bool) -> list[list[str]]:
    modules: dict[str, Path] = {}
    for py in sorted(_SRC_ROOT.rglob("*.py")):
        rel = py.relative_to(_SRC_ROOT)
        parts = list(rel.with_suffix("").parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        mod = "sourdough" if not parts else "sourdough." + ".".join(parts)
        modules[mod] = py

    adj: dict[str, set[str]] = {m: set() for m in modules}
    for mod, py in modules.items():
        pkg_parts = mod.split(".") if py.name == "__init__.py" else mod.split(".")[:-1]
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))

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
            if isinstance(node, ast.Import):
                for alias in node.names:
                    target = alias.name
                    while target and target not in modules:
                        if "." not in target:
                            target = ""
                            break
                        target = target.rsplit(".", 1)[0]
                    if target and target != mod:
                        adj[mod].add(target)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    up = node.level - 1
                    base = pkg_parts[: len(pkg_parts) - up] if up else list(pkg_parts)
                    if node.module:
                        base.extend(node.module.split("."))
                    prefix = ".".join(base)
                else:
                    prefix = node.module or ""
                if not prefix.startswith("sourdough"):
                    continue
                if prefix in modules and prefix != mod:
                    adj[mod].add(prefix)
                else:
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        cand = f"{prefix}.{alias.name}"
                        if cand in modules and cand != mod:
                            adj[mod].add(cand)

    index = 0
    stack: list[str] = []
    on_stack: set[str] = set()
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index
        indices[v] = lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(adj[v]):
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

    for m in sorted(modules):
        if m not in indices:
            strongconnect(m)
    return sccs


class ConvergenceGatesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory(prefix="sd-wave2-gates-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.store = self.root / "company.sqlite"
        self.leases = self.root / "leases"
        self.founded = found(
            self.store,
            FoundingTerms("wave2-test", "charter-v1", "paper", "profile-v1"),
        )

    def test_tier1_single_tx_audit_redaction_after_commit_replay_and_conflict(
        self,
    ) -> None:
        cid = self.founded.company_id
        calls = 0
        after_commit_seen: list[str] = []

        with hold_company_writer(
            self.store, cid, lease_directory=self.leases
        ) as writer:

            def _run(payload: dict[str, Any]) -> dict[str, Any]:
                nonlocal calls

                def _exec(db: Any, actor: str, ts: int) -> CommandCommit:
                    nonlocal calls
                    calls += 1
                    return CommandCommit(
                        state="applied",
                        result={"secret_method": "raw-private-id", "count": calls},
                        audit=CommandAuditSpec(
                            domain="learning",
                            entity_type="test_cmd",
                            entity_id="opaque-id",
                            event_type="learning.test_redacted",
                            payload={"secret_method": "opaque-hash", "count": calls},
                        ),
                        after_commit=lambda _c, rcpt: after_commit_seen.append(
                            rcpt.command_id
                        ),
                        value={"secret_method": "raw-private-id", "count": calls},
                    )

                return run_idempotent_command(
                    writer,
                    command_id="cmd-t1-1",
                    command_type="test.redacted_cmd",
                    contract_version="test-v1",
                    payload_sha256=canonical_command_sha256(payload),
                    preconditions={"k": "v1"},
                    authorize=lambda _db: "actor-1",
                    execute=_exec,
                    on_replay=lambda _db, rcpt: json.loads(rcpt.result_json or "{}"),
                )

            first = _run({"x": 1})
            replay = _run({"x": 1})
            self.assertEqual(first, {"secret_method": "raw-private-id", "count": 1})
            self.assertEqual(replay, first)
            self.assertEqual(calls, 1)
            self.assertEqual(after_commit_seen, ["cmd-t1-1"])

            with self.assertRaises(CommandConflict):
                _run({"x": 2})

        with scoped_reader(self.store) as db:
            audit_payload = json.loads(
                db.execute(
                    "SELECT payload_json FROM audit_event WHERE command_id = 'cmd-t1-1'"
                ).fetchone()[0]
            )
            rcpt_payload = json.loads(
                db.execute(
                    "SELECT result_json FROM command_receipt WHERE command_id = 'cmd-t1-1'"
                ).fetchone()[0]
            )
            self.assertEqual(audit_payload["secret_method"], "opaque-hash")
            self.assertEqual(rcpt_payload["secret_method"], "raw-private-id")

    def test_tier1_two_phase_accept_crash_fails_closed_and_reconciles_once(
        self,
    ) -> None:
        cid = self.founded.company_id
        payload_sha = canonical_command_sha256({"op": "slow-io"})

        with hold_company_writer(
            self.store, cid, lease_directory=self.leases
        ) as writer:
            with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                run_idempotent_command(
                    writer,
                    command_id="cmd-crash-1",
                    command_type="test.two_phase_accept",
                    contract_version="test-v1",
                    payload_sha256=payload_sha,
                    preconditions={},
                    authorize=lambda _db: "actor-1",
                    prepare_outside_tx=lambda _actor: (_ for _ in ()).throw(
                        RuntimeError("simulated crash")
                    ),
                    execute=lambda _db, _actor, _ts, _prep: CommandCommit(
                        state="applied", result={"done": True}
                    ),
                    on_replay=lambda _db, rcpt: json.loads(rcpt.result_json or "{}"),
                    two_phase_accept=True,
                )

            # Default replay MUST fail closed with CommandInProgressError
            with self.assertRaises(CommandInProgressError):
                run_idempotent_command(
                    writer,
                    command_id="cmd-crash-1",
                    command_type="test.two_phase_accept",
                    contract_version="test-v1",
                    payload_sha256=payload_sha,
                    preconditions={},
                    authorize=lambda _db: "actor-1",
                    execute=lambda _db, _actor, _ts: CommandCommit(state="applied"),
                    on_replay=lambda _db, rcpt: json.loads(rcpt.result_json or "{}"),
                )

            # Explicit reconcile_accepted finalizes 'accepted' -> 'applied' exactly once
            reconcile_calls = 0

            def _reconcile(
                _db: Any, prior: CommandReceipt, _actor: str, _ts: int
            ) -> CommandCommit:
                nonlocal reconcile_calls
                reconcile_calls += 1
                self.assertEqual(prior.state, "accepted")
                return CommandCommit(
                    state="applied",
                    result={"reconciled": True},
                    value={"reconciled": True},
                )

            recovered = run_idempotent_command(
                writer,
                command_id="cmd-crash-1",
                command_type="test.two_phase_accept",
                contract_version="test-v1",
                payload_sha256=payload_sha,
                preconditions={},
                authorize=lambda _db: "actor-1",
                execute=lambda _db, _actor, _ts: CommandCommit(state="applied"),
                on_replay=lambda _db, rcpt: json.loads(rcpt.result_json or "{}"),
                reconcile_accepted=_reconcile,
            )
            self.assertEqual(recovered, {"reconciled": True})
            self.assertEqual(reconcile_calls, 1)

            # Subsequent replay returns finalized result without re-running reconcile
            replayed = run_idempotent_command(
                writer,
                command_id="cmd-crash-1",
                command_type="test.two_phase_accept",
                contract_version="test-v1",
                payload_sha256=payload_sha,
                preconditions={},
                authorize=lambda _db: "actor-1",
                execute=lambda _db, _actor, _ts: CommandCommit(state="applied"),
                on_replay=lambda _db, rcpt: json.loads(rcpt.result_json or "{}"),
                reconcile_accepted=_reconcile,
            )
            self.assertEqual(replayed, {"reconciled": True})
            self.assertEqual(reconcile_calls, 1)

    def test_tier2_board_command_rbac_toctou_charter_recheck_and_conflict(self) -> None:
        cid = self.founded.company_id
        with hold_company_writer(
            self.store, cid, lease_directory=self.leases
        ) as writer:
            with self.assertRaises(BoardControlForbidden):
                run_board_command(
                    writer,
                    command_id="cmd-board-unauth",
                    command_type="test.board_op",
                    contract_version="board-v1",
                    payload_sha256=canonical_command_sha256({"a": 1}),
                    preconditions={"charter_revision": "charter-v1"},
                    authorize=None,
                    principal_hint="stranger",
                    peer_pid=None,
                    execute=lambda _db, _actor, _ts: CommandCommit(state="applied"),
                )

            bind_board_principal(
                writer, principal_id="chair-1", role_name=BOARD_CONTROL_ROLE
            )

            # Simulate charter changing during lock-free prepare_outside_tx
            executed = 0

            def _mutate_charter_midflight(_actor: str) -> str:
                import sqlite3

                with closing(sqlite3.connect(self.store)) as raw, raw:
                    raw.execute(
                        "UPDATE company SET charter_revision = 'charter-v2' WHERE id = ?",
                        (cid,),
                    )
                return "prepared"

            def _exec(_db: Any, _actor: str, _ts: int, _prep: str) -> CommandCommit:
                nonlocal executed
                executed += 1
                return CommandCommit(state="applied", result={"ok": True})

            outcome = run_board_command(
                writer,
                command_id="cmd-board-toctou",
                command_type="test.board_op",
                contract_version="board-v1",
                payload_sha256=canonical_command_sha256({"a": 1}),
                preconditions={"charter_revision": "charter-v1"},
                authorize=None,
                principal_hint="chair-1",
                peer_pid=1234,
                expected_charter_revision="charter-v1",
                prepare_outside_tx=_mutate_charter_midflight,
                execute=_exec,
            )
            self.assertEqual(outcome.state, "denied")
            self.assertEqual(outcome.denial_code, "conflicting_revision")
            self.assertEqual(executed, 0)

            # Reusing command_id with different payload raises BoardControlConflict
            with self.assertRaises(BoardControlConflict):
                run_board_command(
                    writer,
                    command_id="cmd-board-toctou",
                    command_type="test.board_op",
                    contract_version="board-v1",
                    payload_sha256=canonical_command_sha256({"a": 999}),
                    preconditions={"charter_revision": "charter-v1"},
                    authorize=None,
                    principal_hint="chair-1",
                    peer_pid=1234,
                    expected_charter_revision="charter-v1",
                    execute=lambda _db, _actor, _ts: CommandCommit(state="applied"),
                )

    def test_execution_preflight_gate_and_connector_proxy_preflight(self) -> None:
        cid = self.founded.company_id
        agent_id = self.founded.founder_id
        registry = ConnectorAdapterRegistry()
        registry.register(_DummyAdapter())
        proxy = ConnectorProxy(
            registry, secret_vault=InMemorySecretVault({}), loopback_only=True
        )

        with hold_company_writer(
            self.store, cid, lease_directory=self.leases
        ) as writer:
            binding = register_connector_binding(
                writer,
                company_id=cid,
                binding_id="conn-dummy-1",
                connector_kind="dummy_gate_test",
                environment="paper",
                endpoint_url="http://127.0.0.1:18081/api",
                allowed_hosts=("127.0.0.1",),
                credential_handle_ref=None,
                operations=(
                    OperationSpec(
                        name="submit",
                        mode="write",
                        request_schema={
                            "type": "object",
                            "required": ["amount"],
                            "properties": {"amount": {"type": "integer", "minimum": 1}},
                            "additionalProperties": False,
                        },
                    ),
                ),
                actor_id="chair",
                allow_loopback=True,
            )
            from sourdough.storage.db import write_uow

            now = time_ns()
            with write_uow(writer) as db:
                item, _ = create_work_item(
                    db,
                    company_id=cid,
                    owner_agent_id=agent_id,
                    duty_kind="agent.shift",
                    source_kind="test",
                    source_id="preflight-1",
                    payload={},
                    now_ns=now,
                )
                run = claim_work_run(
                    db,
                    company_id=cid,
                    work_item_id=item.work_item_id,
                    lease_owner="test-worker",
                    lease_ttl_ns=60_000_000_000,
                    now_ns=now,
                )
                claim = WorkRunClaim(
                    company_id=cid,
                    founder_id=agent_id,
                    duty_id=item.work_item_id,
                    run_id=run.run_id,
                    fencing_token=run.fencing_token,
                    grant_id=self.founded.grant_id,
                    grant_scope="paper",
                    purpose="paper",
                )
                verify_fenced_actor(db, claim, expected_company_id=cid)

                # Missing grant
                validated, denial = proxy.preflight(
                    db,
                    company_id=cid,
                    claim=claim,
                    binding_id=binding.binding_id,
                    operation="submit",
                    payload={"amount": 10},
                )
                self.assertIsNone(validated)
                assert denial is not None
                self.assertTrue(denial.code.startswith("connector_grant_missing:"))

            grant_connector_access(
                writer,
                company_id=cid,
                agent_id=agent_id,
                standing_grant_id=self.founded.grant_id,
                binding_id=binding.binding_id,
                binding_revision=binding.revision,
                allowed_operations=("submit",),
                granted_by_actor_id="chair",
            )

            with closing(open_reader(self.store)) as db, read_tx(db):
                # Schema violation
                _, denial_schema = proxy.preflight(
                    db,
                    company_id=cid,
                    claim=claim,
                    binding_id=binding.binding_id,
                    operation="submit",
                    payload={"amount": -5},
                )
                assert denial_schema is not None
                self.assertEqual(denial_schema.code, "connector_payload_invalid:submit")

                # Environment mismatch
                _, denial_env = proxy.preflight(
                    db,
                    company_id=cid,
                    claim=claim,
                    binding_id=binding.binding_id,
                    operation="submit",
                    payload={"amount": 5},
                    expected_environment="live",
                )
                assert denial_env is not None
                self.assertEqual(
                    denial_env.code, "connector_environment_mismatch:paper"
                )

                # FlowGuard private desk taint on external paper binding
                fg_desk = _StubFlowGuard(read_private_desk=True)
                _, denial_desk = proxy.preflight(
                    db,
                    company_id=cid,
                    claim=claim,
                    binding_id=binding.binding_id,
                    operation="submit",
                    payload={"amount": 5},
                    flow_guard=fg_desk,
                )
                assert denial_desk is not None
                self.assertEqual(
                    denial_desk.code, "shift_flow_guard_private_desk_taint"
                )

                # FlowGuard peer input taint on write operation
                fg_peer = _StubFlowGuard(read_peer_input=True)
                _, denial_peer = proxy.preflight(
                    db,
                    company_id=cid,
                    claim=claim,
                    binding_id=binding.binding_id,
                    operation="submit",
                    payload={"amount": 5},
                    flow_guard=fg_peer,
                )
                assert denial_peer is not None
                self.assertEqual(denial_peer.code, "shift_flow_guard_peer_input_taint")

                # Clean authorized call passes
                ok_call, ok_denial = proxy.preflight(
                    db,
                    company_id=cid,
                    claim=claim,
                    binding_id=binding.binding_id,
                    operation="submit",
                    payload={"amount": 5},
                    expected_environment="paper",
                    flow_guard=_StubFlowGuard(),
                )
                self.assertIsNone(ok_denial)
                assert ok_call is not None
                self.assertEqual(ok_call.binding.binding_id, binding.binding_id)
                self.assertEqual(ok_call.manifest_op.name, "submit")

                # Company mismatch fails verify_fenced_actor
                with self.assertRaises(ConnectorUnauthorized):
                    verify_fenced_actor(db, claim, expected_company_id="wrong-company")

    def test_ast_guards_enforce_gates_uow_no_connect_and_zero_sccs(self) -> None:
        admit_allowed = {"storage/kernel.py", "storage/command_gate.py"}
        open_writer_allowed = {
            "storage/db.py",
            "storage/checkpoint.py",
            "storage/migration.py",
            "company.py",
            "first_duty.py",
            "work.py",
        }

        admit_violations: list[str] = []
        open_writer_violations: list[str] = []
        connect_violations: list[str] = []
        adapters_violations: list[str] = []

        for py in sorted(_SRC_ROOT.rglob("*.py")):
            rel = str(py.relative_to(_SRC_ROOT))
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name == "_connect":
                    if rel != "trading/nautilus_paper.py":
                        connect_violations.append(f"{rel}:{node.lineno} def _connect")
                elif isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        if alias.name == "_connect":
                            connect_violations.append(
                                f"{rel}:{node.lineno} import _connect"
                            )
                elif isinstance(node, ast.Call):
                    func = node.func
                    if isinstance(func, ast.Name):
                        if (
                            func.id == "admit_command_receipt"
                            and rel not in admit_allowed
                        ):
                            admit_violations.append(f"{rel}:{node.lineno}")
                        if func.id == "open_writer" and rel not in open_writer_allowed:
                            open_writer_violations.append(f"{rel}:{node.lineno}")
                        if func.id == "_connect":
                            connect_violations.append(f"{rel}:{node.lineno} _connect()")
                    elif isinstance(func, ast.Attribute):
                        if (
                            func.attr == "admit_command_receipt"
                            and rel not in admit_allowed
                        ):
                            admit_violations.append(f"{rel}:{node.lineno}")
                        if (
                            func.attr == "open_writer"
                            and rel not in open_writer_allowed
                        ):
                            open_writer_violations.append(f"{rel}:{node.lineno}")
                elif (
                    isinstance(node, ast.Attribute)
                    and node.attr == "_adapters"
                    and not (
                        isinstance(node.value, ast.Name) and node.value.id == "self"
                    )
                    and not rel.startswith("connectors/")
                ):
                    adapters_violations.append(f"{rel}:{node.lineno}")

        self.assertEqual(
            admit_violations,
            [],
            f"Direct admit_command_receipt calls outside command_gate: {admit_violations}",
        )
        self.assertEqual(
            open_writer_violations,
            [],
            f"Disallowed direct open_writer calls: {open_writer_violations}",
        )
        self.assertEqual(
            connect_violations,
            [],
            f"Forbidden company._connect references: {connect_violations}",
        )
        self.assertEqual(
            adapters_violations,
            [],
            f"Cross-package private ._adapters access: {adapters_violations}",
        )
        self.assertEqual(_find_sccs(include_lazy=False), [])
        self.assertEqual(_find_sccs(include_lazy=True), [])


if __name__ == "__main__":
    unittest.main()
