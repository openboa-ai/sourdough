"""Unit and AST invariant tests for Wave 3A (legacy shim retirement & peer-request kernel parity)."""

from __future__ import annotations

import ast
import io
import unittest
from contextlib import closing, redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sourdough import cli as sourdough_cli
from sourdough.company.founding import FoundingTerms, found
from sourdough.collaboration.assets import assign_project
from sourdough.work.claims import WorkRunClaim
from sourdough.runtime.collab_tools import build_core_collab_tool_contribution
from sourdough.work import (
    RunFenced,
    WorkKernelRefused,
    advance_peer_read_on_resume,
    cancel_closed_peer_response_item,
    claim_work_run,
    complete_work_run,
    create_work_item,
    mark_peer_request_resumed,
    open_peer_request,
    record_peer_request_read,
    resolve_peer_request,
    sync_project_peer_responsibilities,
    wake_waiting_runs,
)
from sourdough.storage.checkpoint import checkpoint_company, inspect_company_checkpoint
from sourdough.storage.db import open_reader, open_writer, read_tx, write_tx
from sourdough.storage.lease import hold_company_writer

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC_ROOT = _REPO_ROOT / "src" / "sourdough"
_TESTS_ROOT = _REPO_ROOT / "tests"

_RETIRED_MODULE_PREFIXES = (
    "sourdough.company_checkpoint",
    "sourdough.method_learning",
    "sourdough.trial_runner",
    "sourdough.trading.duty",
    "sourdough.storage.migration",
)


def _iter_python_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)


def _resolve_relative(file_path: Path, module: str | None, level: int) -> str:
    rel = file_path.relative_to(_SRC_ROOT).with_suffix("").parts
    pkg = rel[:-1]
    if level == 0:
        return module or ""
    up = level - 1
    base = pkg[: len(pkg) - up] if up <= len(pkg) else ()
    parts = ("sourdough", *base, *(module.split(".") if module else ()))
    return ".".join(p for p in parts if p)


def _find_sccs(src_root: Path) -> list[list[str]]:
    modules: dict[str, Path] = {}
    for path in _iter_python_files(src_root):
        rel = path.relative_to(src_root).with_suffix("").parts
        name = ".".join(rel[:-1]) if rel[-1] == "__init__" else ".".join(rel)
        modules[name] = path

    def _collect_edges(tree: ast.AST, path: Path, mod: str) -> set[str]:
        edges: set[str] = set()
        pkg_parts = (
            mod.split(".") if path.name == "__init__.py" else mod.split(".")[:-1]
        )

        def _visit(node: ast.AST) -> None:
            if (
                isinstance(node, ast.If)
                and isinstance(node.test, ast.Name)
                and node.test.id == "TYPE_CHECKING"
            ):
                return
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("sourdough."):
                        target = alias.name.removeprefix("sourdough.")
                        if target in modules and target != mod:
                            edges.add(target)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    up = node.level - 1
                    base = (
                        pkg_parts[: len(pkg_parts) - up] if up <= len(pkg_parts) else []
                    )
                    base_mod = ".".join(
                        [*base, *(node.module.split(".") if node.module else [])]
                    )
                elif node.module and node.module.startswith("sourdough."):
                    base_mod = node.module.removeprefix("sourdough.")
                elif node.module == "sourdough":
                    base_mod = ""
                else:
                    base_mod = None
                if base_mod is not None:
                    if base_mod in modules and base_mod != mod:
                        edges.add(base_mod)
                    for alias in node.names:
                        cand = f"{base_mod}.{alias.name}" if base_mod else alias.name
                        if cand in modules and cand != mod:
                            edges.add(cand)
            for child in ast.iter_child_nodes(node):
                _visit(child)

        _visit(tree)
        return edges

    graph: dict[str, set[str]] = {}
    for mod, path in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        graph[mod] = _collect_edges(tree, path, mod)

    index = 0
    stack: list[str] = []
    on_stack: set[str] = set()
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    sccs: list[list[str]] = []

    def _strongconnect(v: str) -> None:
        nonlocal index
        indices[v] = lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(graph.get(v, ())):
            if w not in indices:
                _strongconnect(w)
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

    for node in sorted(graph):
        if node not in indices:
            _strongconnect(node)
    return sccs


class LegacyShimsAstTests(unittest.TestCase):
    def test_retired_files_and_cli_subcommands_are_removed(self) -> None:
        for rel in (
            "apps/board",
            "src/sourdough/company_checkpoint.py",
            "src/sourdough/method_learning.py",
            "src/sourdough/trial_runner.py",
            "src/sourdough/trading/duty.py",
            "src/sourdough/storage/migration.py",
        ):
            self.assertFalse(
                (_REPO_ROOT / rel).exists(), f"Retired path still exists: {rel}"
            )
        with (
            patch("sys.argv", ["sourdough", "migrate-store"]),
            redirect_stderr(io.StringIO()) as err,
            self.assertRaises(SystemExit) as ctx,
        ):
            sourdough_cli.main()
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("invalid choice: 'migrate-store'", err.getvalue())

    def test_zero_imports_of_retired_modules_and_zero_assessment_worker_in_trading(
        self,
    ) -> None:
        violations: list[str] = []
        for root in (_SRC_ROOT, _TESTS_ROOT):
            for path in _iter_python_files(root):
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            if any(
                                alias.name == p or alias.name.startswith(p + ".")
                                for p in _RETIRED_MODULE_PREFIXES
                            ):
                                violations.append(
                                    f"{path}:{node.lineno}: import {alias.name}"
                                )
                    elif isinstance(node, ast.ImportFrom):
                        target = (
                            _resolve_relative(path, node.module, node.level)
                            if root == _SRC_ROOT
                            else (node.module or "")
                        )
                        if any(
                            target == p or target.startswith(p + ".")
                            for p in _RETIRED_MODULE_PREFIXES
                        ):
                            violations.append(f"{path}:{node.lineno}: from {target}")
        self.assertEqual(violations, [])

        trading_hits: list[str] = []
        for path in _iter_python_files(_SRC_ROOT / "trading"):
            text = path.read_text(encoding="utf-8")
            if "_assessment-worker" in text:
                trading_hits.append(str(path))
        self.assertEqual(trading_hits, [])

    def test_zero_all_imports_sccs_preserved(self) -> None:
        self.assertEqual(_find_sccs(_SRC_ROOT), [])

    def test_storage_checkpoint_exports_company_checkpoint_functions(self) -> None:
        with TemporaryDirectory(prefix="sd-wave3a-ckpt-") as tmp:
            root = Path(tmp)
            store = root / "company.sqlite"
            archive = root / "archive.tar"
            founding = found(
                store, FoundingTerms("ckpt-co", "charter", "manage", "prof")
            )
            manifest = checkpoint_company(store, founding.company_id, archive)
            inspected = inspect_company_checkpoint(archive, founding.company_id)
            self.assertEqual(manifest.company_id, founding.company_id)
            self.assertEqual(inspected, manifest)


class PeerParityKernelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="sd-peer-p1-")))
        self.store = self.root / "company.sqlite"
        self.founding = found(
            self.store, FoundingTerms("peer-p1", "charter-v1", "manage-company", "prof")
        )
        self.company_id = self.founding.company_id
        self.founder_id = self.founding.founder_id
        self.peer_b = "agent-b"
        self.peer_c = "agent-c"
        with hold_company_writer(self.store, self.company_id) as writer:
            with closing(open_writer(self.store, lease=writer)) as conn, write_tx(conn):
                for agent_id, grant_id in (
                    (self.peer_b, "grant-b"),
                    (self.peer_c, "grant-c"),
                ):
                    conn.execute(
                        "INSERT INTO agent (id, company_id, execution_profile) VALUES (?, ?, ?)",
                        (agent_id, self.company_id, "prof"),
                    )
                    conn.execute(
                        "INSERT INTO standing_grant (id, agent_id, scope) VALUES (?, ?, ?)",
                        (grant_id, agent_id, "assessment"),
                    )
                for aid in (self.founder_id, self.peer_b, self.peer_c):
                    conn.execute(
                        "INSERT INTO private_desk (agent_id, manifest_revision) VALUES (?, ?) ON CONFLICT(agent_id) DO NOTHING",
                        (aid, f"desk-{aid}"),
                    )
            assign_project(
                writer,
                self.founding.grant_id,
                "proj-1",
                (self.founder_id, self.peer_b, self.peer_c),
                publishers=(self.founder_id, self.peer_b, self.peer_c),
            )
            with closing(open_writer(self.store, lease=writer)) as conn, write_tx(conn):
                sync_project_peer_responsibilities(
                    conn,
                    company_id=self.company_id,
                    project_id="proj-1",
                    members=(self.founder_id, self.peer_b, self.peer_c),
                    active_responders=(self.founder_id, self.peer_b, self.peer_c),
                    now_ns=1_000,
                )

    def _open_item_and_run(self, conn, agent_id: str, source_id: str, now_ns: int):
        item, _ = create_work_item(
            conn,
            company_id=self.company_id,
            owner_agent_id=agent_id,
            duty_kind="work.assessment_review",
            source_kind="manual",
            source_id=source_id,
            now_ns=now_ns,
        )
        run = claim_work_run(
            conn,
            company_id=self.company_id,
            work_item_id=item.work_item_id,
            lease_owner="test-worker",
            lease_ttl_ns=60_000_000_000,
            now_ns=now_ns,
        )
        return item, run

    def test_p1_2_and_p1_3_deadline_bounds_and_waiting_requester_refusal(self) -> None:
        with hold_company_writer(self.store, self.company_id) as writer:
            with closing(open_writer(self.store, lease=writer)) as conn, write_tx(conn):
                item, run = self._open_item_and_run(conn, self.founder_id, "s1", 10_000)
                # P1-3: non-int, bool, <=0, >=2**63 rejected with WorkKernelRefused
                for bad_deadline in (True, 0, -5, 1 << 63, "999999"):
                    with self.assertRaises(WorkKernelRefused):
                        open_peer_request(
                            conn,
                            company_id=self.company_id,
                            request_id=f"req-bad-{bad_deadline}",
                            requester_work_item_id=item.work_item_id,
                            requester_run_id=run.run_id,
                            fencing_token=run.fencing_token,
                            recipient_agent_id=self.peer_b,
                            question="Q?",
                            expected_decision="A/B",
                            evidence_refs=[],
                            deadline_ns=bad_deadline,  # type: ignore[arg-type]
                            project_id="proj-1",
                            now_ns=10_000,
                        )
                # Open first blocking peer request -> requester yields to waiting
                req1, replayed = open_peer_request(
                    conn,
                    company_id=self.company_id,
                    request_id="req-first",
                    requester_work_item_id=item.work_item_id,
                    requester_run_id=run.run_id,
                    fencing_token=run.fencing_token,
                    recipient_agent_id=self.peer_b,
                    question="First Q?",
                    expected_decision="yes/no",
                    evidence_refs=[],
                    deadline_ns=100_000,
                    project_id="proj-1",
                    request_key="k1",
                    now_ns=10_000,
                )
                self.assertFalse(replayed)
                self.assertEqual(req1.state, "open")
                # P1-2: second distinct peer request while already waiting raises recoverable WorkKernelRefused (NOT RunFenced)
                with self.assertRaises(WorkKernelRefused) as ctx:
                    open_peer_request(
                        conn,
                        company_id=self.company_id,
                        request_id="req-second",
                        requester_work_item_id=item.work_item_id,
                        requester_run_id=run.run_id,
                        fencing_token=run.fencing_token,
                        recipient_agent_id=self.peer_c,
                        question="Second Q?",
                        expected_decision="yes/no",
                        evidence_refs=[],
                        deadline_ns=100_000,
                        project_id="proj-1",
                        request_key="k2",
                        now_ns=10_500,
                    )
                self.assertNotIsInstance(ctx.exception, RunFenced)

    def test_p1_1_resolve_replay_auth_strict_and_completed_run_tool_replay(
        self,
    ) -> None:
        with hold_company_writer(self.store, self.company_id) as writer:
            with closing(open_writer(self.store, lease=writer)) as conn, write_tx(conn):
                item, run = self._open_item_and_run(
                    conn, self.founder_id, "s-p1-1", 10_000
                )
                req, _ = open_peer_request(
                    conn,
                    company_id=self.company_id,
                    request_id="req-p1-1",
                    requester_work_item_id=item.work_item_id,
                    requester_run_id=run.run_id,
                    fencing_token=run.fencing_token,
                    recipient_agent_id=self.peer_b,
                    question="Approve?",
                    expected_decision="yes/no",
                    evidence_refs=[],
                    deadline_ns=100_000,
                    project_id="proj-1",
                    now_ns=10_000,
                )
                resp_run = claim_work_run(
                    conn,
                    company_id=self.company_id,
                    work_item_id=req.response_work_item_id,
                    lease_owner="worker-b",
                    lease_ttl_ns=60_000_000_000,
                    now_ns=11_000,
                )
                record_peer_request_read(
                    conn,
                    company_id=self.company_id,
                    request_id=req.request_id,
                    actor_id=self.peer_b,
                    response_run_id=resp_run.run_id,
                    response_fencing_token=resp_run.fencing_token,
                    now_ns=11_500,
                )
                resolved, applied = resolve_peer_request(
                    conn,
                    company_id=self.company_id,
                    request_id=req.request_id,
                    actor_id=self.peer_b,
                    resolution_state="answered",
                    response_payload={"answer": "approved"},
                    response_run_id=resp_run.run_id,
                    response_fencing_token=resp_run.fencing_token,
                    strict_replay=True,
                    now_ns=12_000,
                )
                self.assertTrue(applied)
                self.assertEqual(resolved.state, "answered")

                # Wrong actor on replay refused even with strict_replay=False
                with self.assertRaises(WorkKernelRefused):
                    resolve_peer_request(
                        conn,
                        company_id=self.company_id,
                        request_id=req.request_id,
                        actor_id=self.peer_c,
                        resolution_state="answered",
                        response_payload={"answer": "approved"},
                        response_run_id=resp_run.run_id,
                        response_fencing_token=resp_run.fencing_token,
                        strict_replay=False,
                        now_ns=12_500,
                    )

                # Wrong fencing token on replay raises RunFenced
                with self.assertRaises(RunFenced):
                    resolve_peer_request(
                        conn,
                        company_id=self.company_id,
                        request_id=req.request_id,
                        actor_id=self.peer_b,
                        resolution_state="answered",
                        response_payload={"answer": "approved"},
                        response_run_id=resp_run.run_id,
                        response_fencing_token=resp_run.fencing_token + 99,
                        strict_replay=False,
                        now_ns=12_600,
                    )

                # Strict replay rejects conflicting payload
                with self.assertRaisesRegex(
                    WorkKernelRefused, "conflicts with the original result"
                ):
                    resolve_peer_request(
                        conn,
                        company_id=self.company_id,
                        request_id=req.request_id,
                        actor_id=self.peer_b,
                        resolution_state="answered",
                        response_payload={"answer": "changed"},
                        response_run_id=resp_run.run_id,
                        response_fencing_token=resp_run.fencing_token,
                        strict_replay=True,
                        now_ns=12_700,
                    )

                # Complete response run, then verify tool replay of identical answer succeeds
                complete_work_run(
                    conn,
                    resp_run.run_id,
                    resp_run.fencing_token,
                    outcome={"ok": True},
                    now_ns=13_000,
                )

            claim = WorkRunClaim(
                company_id=self.company_id,
                founder_id=self.peer_b,
                duty_id=req.response_work_item_id,
                run_id=resp_run.run_id,
                fencing_token=resp_run.fencing_token,
                grant_id="grant-b",
                grant_scope="assessment",
                purpose="peer_response",
            )
            contrib = build_core_collab_tool_contribution(
                writer=writer,
                claim=claim,
                purpose="peer_response",
                include_messaging=False,
                include_peer_request=False,
                include_peer_respond=True,
                include_handoffs=False,
                include_roster=False,
            )
            handler = contrib.handlers["respond_peer_request"]
            replay_out = handler({"outcome": "answered", "answer": "approved"})
            self.assertEqual(replay_out["outcome"], "answered")
            with self.assertRaisesRegex(
                WorkKernelRefused, "conflicts with the original result"
            ):
                handler({"outcome": "declined", "answer": "different"})

    def test_p1_4_cancel_closed_settles_answered_and_cancels_declined(self) -> None:
        with hold_company_writer(self.store, self.company_id) as writer:
            with closing(open_writer(self.store, lease=writer)) as conn, write_tx(conn):
                for idx, state in enumerate(("answered", "declined"), start=1):
                    item, run = self._open_item_and_run(
                        conn, self.founder_id, f"s-p1-4-{idx}", 10_000 + idx * 100
                    )
                    req, _ = open_peer_request(
                        conn,
                        company_id=self.company_id,
                        request_id=f"req-p1-4-{idx}",
                        requester_work_item_id=item.work_item_id,
                        requester_run_id=run.run_id,
                        fencing_token=run.fencing_token,
                        recipient_agent_id=self.peer_b,
                        question=f"Q{idx}",
                        expected_decision="yes/no",
                        evidence_refs=[],
                        deadline_ns=200_000,
                        project_id="proj-1",
                        now_ns=10_000 + idx * 100,
                    )
                    # Simulate peer request resolved while response item was returned to 'due'
                    conn.execute(
                        """UPDATE work_peer_requests
                           SET state = ?, resolved_at_ns = ?
                           WHERE request_id = ?""",
                        (state, 15_000, req.request_id),
                    )
                    closed = cancel_closed_peer_response_item(
                        conn,
                        self.company_id,
                        req.response_work_item_id,
                        now_ns=16_000,
                    )
                    self.assertTrue(closed)
                    row = conn.execute(
                        "SELECT state FROM work_items WHERE work_item_id = ?",
                        (req.response_work_item_id,),
                    ).fetchone()
                    expected = "settled" if state == "answered" else "cancelled"
                    self.assertEqual(row[0], expected)

    def test_p1_5_wake_waiting_runs_emits_peer_request_expired_audit_event(
        self,
    ) -> None:
        with hold_company_writer(self.store, self.company_id) as writer:
            with closing(open_writer(self.store, lease=writer)) as conn, write_tx(conn):
                item, run = self._open_item_and_run(
                    conn, self.founder_id, "s-p1-5", 10_000
                )
                req, _ = open_peer_request(
                    conn,
                    company_id=self.company_id,
                    request_id="req-p1-5",
                    requester_work_item_id=item.work_item_id,
                    requester_run_id=run.run_id,
                    fencing_token=run.fencing_token,
                    recipient_agent_id=self.peer_b,
                    question="Timeout Q?",
                    expected_decision="yes/no",
                    evidence_refs=[],
                    deadline_ns=20_000,
                    project_id="proj-1",
                    now_ns=10_000,
                )
                woken = wake_waiting_runs(conn, self.company_id, now_ns=25_000)
                self.assertEqual(woken, (item.work_item_id,))
            with closing(open_reader(self.store)) as ro, read_tx(ro):
                audit_rows = ro.execute(
                    """SELECT event_type, entity_type, entity_id, actor_id
                       FROM audit_event
                       WHERE company_id = ? AND event_type = 'work.peer_request_expired'""",
                    (self.company_id,),
                ).fetchall()
            self.assertEqual(
                audit_rows,
                [
                    (
                        "work.peer_request_expired",
                        "peer_request",
                        req.request_id,
                        "work_scheduler",
                    )
                ],
            )

    def test_p1_6_multihop_mark_peer_request_resumed_advances_parent_read_proof(
        self,
    ) -> None:
        self.assertTrue(callable(advance_peer_read_on_resume))
        with hold_company_writer(self.store, self.company_id) as writer:
            with closing(open_writer(self.store, lease=writer)) as conn, write_tx(conn):
                # Hop 1: A -> B
                item_a, run_a = self._open_item_and_run(
                    conn, self.founder_id, "mh-a", 10_000
                )
                req_ab, _ = open_peer_request(
                    conn,
                    company_id=self.company_id,
                    request_id="req-ab",
                    requester_work_item_id=item_a.work_item_id,
                    requester_run_id=run_a.run_id,
                    fencing_token=run_a.fencing_token,
                    recipient_agent_id=self.peer_b,
                    question="AB?",
                    expected_decision="yes/no",
                    evidence_refs=[],
                    deadline_ns=200_000,
                    project_id="proj-1",
                    now_ns=10_000,
                )
                run_b1 = claim_work_run(
                    conn,
                    company_id=self.company_id,
                    work_item_id=req_ab.response_work_item_id,
                    lease_owner="worker-b",
                    lease_ttl_ns=60_000_000_000,
                    now_ns=11_000,
                )
                record_peer_request_read(
                    conn,
                    company_id=self.company_id,
                    request_id=req_ab.request_id,
                    actor_id=self.peer_b,
                    response_run_id=run_b1.run_id,
                    response_fencing_token=run_b1.fencing_token,
                    now_ns=11_100,
                )
                # Hop 2: B -> C
                req_bc, _ = open_peer_request(
                    conn,
                    company_id=self.company_id,
                    request_id="req-bc",
                    requester_work_item_id=req_ab.response_work_item_id,
                    requester_run_id=run_b1.run_id,
                    fencing_token=run_b1.fencing_token,
                    recipient_agent_id=self.peer_c,
                    question="BC?",
                    expected_decision="yes/no",
                    evidence_refs=[],
                    deadline_ns=150_000,
                    project_id="proj-1",
                    now_ns=12_000,
                )
                run_c = claim_work_run(
                    conn,
                    company_id=self.company_id,
                    work_item_id=req_bc.response_work_item_id,
                    lease_owner="worker-c",
                    lease_ttl_ns=60_000_000_000,
                    now_ns=13_000,
                )
                record_peer_request_read(
                    conn,
                    company_id=self.company_id,
                    request_id=req_bc.request_id,
                    actor_id=self.peer_c,
                    response_run_id=run_c.run_id,
                    response_fencing_token=run_c.fencing_token,
                    now_ns=13_100,
                )
                resolve_peer_request(
                    conn,
                    company_id=self.company_id,
                    request_id=req_bc.request_id,
                    actor_id=self.peer_c,
                    resolution_state="answered",
                    response_payload={"answer": "C ok"},
                    response_run_id=run_c.run_id,
                    response_fencing_token=run_c.fencing_token,
                    now_ns=14_000,
                )
                # B claims resumed run_b2 and binds req_bc resume -> automatically advances req_ab.read_run_id to run_b2
                run_b2 = claim_work_run(
                    conn,
                    company_id=self.company_id,
                    work_item_id=req_ab.response_work_item_id,
                    lease_owner="worker-b",
                    lease_ttl_ns=60_000_000_000,
                    now_ns=15_000,
                )
                mark_peer_request_resumed(
                    conn,
                    company_id=self.company_id,
                    request_id=req_bc.request_id,
                    resumed_run_id=run_b2.run_id,
                )
                # B can now answer A on run_b2 without needing a duplicate read call
                resolved_ab, applied = resolve_peer_request(
                    conn,
                    company_id=self.company_id,
                    request_id=req_ab.request_id,
                    actor_id=self.peer_b,
                    resolution_state="answered",
                    response_payload={"answer": "B+C ok"},
                    response_run_id=run_b2.run_id,
                    response_fencing_token=run_b2.fencing_token,
                    strict_replay=True,
                    now_ns=16_000,
                )
                self.assertTrue(applied)
                self.assertEqual(resolved_ab.state, "answered")
                self.assertEqual(resolved_ab.read_run_id, run_b2.run_id)
                self.assertEqual(resolved_ab.answered_run_id, run_b2.run_id)


if __name__ == "__main__":
    unittest.main()
