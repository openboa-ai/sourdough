"""Wave 3B guards: Gen-1 SQLite table retirement, legacy module deletion, 0-SCC DAG, and sandbox invariants."""

from __future__ import annotations

import ast
import importlib
import os
import re
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from sourdough import cli
from sourdough.work import claims as duty_run
from sourdough.desk.workspace import desks_root, save_draft
from sourdough.agent_runtime import build_default_adapter_registry
from sourdough.company.founding import FoundingTerms, found, reopen
from sourdough.collaboration.assets import assign_project, enroll_project_participant
from sourdough.work.claims import DutyRefused, WorkRunClaim
from sourdough.runtime import domains
from sourdough import work as work_kernel
from sourdough.runtime.duties.dreaming import dreaming_precondition
from sourdough.runtime.engine import CompanyRuntime, build_default_registry
from sourdough.runtime.handlers import build_production_duty_registry
from sourdough.runtime.registry import DutyContext, DutyOutcome
from sourdough.work import (
    claim_work_run,
    create_work_item,
    list_project_peer_responders,
    revoke_responsibility,
)
from sourdough.desk.sandbox import (
    DeskCommandLimits,
    create_agent_session,
    run_desk_command_sandboxed,
)
from sourdough.company.staffing import (
    StaffingAuthority,
    StaffingNeed,
    claim_staffing,
    stage_staffing,
)
from sourdough.storage.db import open_reader, open_writer, read_tx, write_tx
from sourdough.storage.ownership import DOMAIN_TABLE_OWNERS
from sourdough.storage.lease import hold_company_writer

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "sourdough"

RETIRED_GEN1_MODULES = (
    "work_peer_response",
    "assessment_run",
    "company_assessment",
    "collaboration",
    "legacy_duty",
    "first_duty",
    "abandoned_work",
    "work",
    "hiring_run",
    "employee_process",
    "harness",
)

RETIRED_GEN1_TABLES = (
    "duty",
    "work_follow_up",
    "duty_run",
    "work_result_read",
    "work_review_decision",
    "assessment_source",
    "assessment_read",
    "assessment_publication",
)

RETIRED_CLI_COMMANDS = (
    "supervise-assessment",
    "_assessment-worker",
    "stage-assessment-source",
    "operate-hiring",
    "employee-profile",
)

_SQL_TABLE_REF_RE = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE|TABLE(?:\s+IF\s+NOT\s+EXISTS)?|ON)\s+"
    r"(?:main\.)?(" + "|".join(RETIRED_GEN1_TABLES) + r")\b",
    re.IGNORECASE,
)


def _compute_sccs(graph: dict[str, set[str]]) -> list[list[str]]:
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    sccs: list[list[str]] = []

    def strongconnect(node: str) -> None:
        nonlocal index
        indices[node] = index
        lowlink[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for dep in graph.get(node, ()):
            if dep not in indices:
                strongconnect(dep)
                lowlink[node] = min(lowlink[node], lowlink[dep])
            elif dep in on_stack:
                lowlink[node] = min(lowlink[node], indices[dep])
        if lowlink[node] == indices[node]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            if len(component) > 1 or node in graph.get(node, ()):
                sccs.append(sorted(component))

    for node in sorted(graph):
        if node not in indices:
            strongconnect(node)
    return sccs


def _iter_runtime_import_nodes(
    tree: ast.Module, *, include_local: bool
) -> list[ast.Import | ast.ImportFrom]:
    results: list[ast.Import | ast.ImportFrom] = []

    def _is_type_checking_guard(node: ast.If) -> bool:
        test = node.test
        return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
            isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
        )

    def _walk(stmts: list[ast.stmt], recurse_defs: bool) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                results.append(stmt)
            elif isinstance(stmt, ast.If):
                if not _is_type_checking_guard(stmt):
                    _walk(stmt.body, recurse_defs)
                _walk(stmt.orelse, recurse_defs)
            elif recurse_defs:
                for child in ast.iter_child_nodes(stmt):
                    if isinstance(child, (ast.Import, ast.ImportFrom)):
                        results.append(child)
                    elif isinstance(child, ast.If):
                        if not _is_type_checking_guard(child):
                            _walk(child.body, True)
                        _walk(child.orelse, True)
                    elif hasattr(child, "body") and isinstance(child.body, list):
                        _walk(child.body, True)

    _walk(tree.body, include_local)
    return results


def _build_import_graph(*, include_local: bool) -> dict[str, set[str]]:
    modules: dict[str, Path] = {}
    for py_file in SRC_ROOT.rglob("*.py"):
        rel = py_file.relative_to(SRC_ROOT.parent)
        parts = list(rel.with_suffix("").parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        modules[".".join(parts)] = py_file

    graph: dict[str, set[str]] = {mod: set() for mod in modules}
    for mod, py_file in modules.items():
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        is_pkg = py_file.name == "__init__.py"
        pkg_parts = mod.split(".") if is_pkg else mod.split(".")[:-1]
        for node in _iter_runtime_import_nodes(tree, include_local=include_local):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    target = alias.name
                    if target in graph and target != mod:
                        graph[mod].add(target)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    base = pkg_parts[: len(pkg_parts) - (node.level - 1)]
                    prefix = ".".join(base + ([node.module] if node.module else []))
                else:
                    prefix = node.module or ""
                if prefix in graph and prefix != mod:
                    graph[mod].add(prefix)
                for alias in node.names:
                    cand = f"{prefix}.{alias.name}" if prefix else alias.name
                    if cand in graph and cand != mod:
                        graph[mod].add(cand)
    return graph


class TestConvergenceLegacyTables(unittest.TestCase):
    def test_retired_gen1_modules_and_symbols_are_absent(self) -> None:
        canonical_packages = frozenset({"work", "collaboration"})
        for name in RETIRED_GEN1_MODULES:
            self.assertFalse(
                (SRC_ROOT / f"{name}.py").exists(),
                f"Gen-1 module {name}.py must be deleted",
            )
            if name in canonical_packages:
                pkg = importlib.import_module(f"sourdough.{name}")
                self.assertTrue(hasattr(pkg, "__path__"))
                self.assertFalse(hasattr(pkg, "start_duty"))
                self.assertFalse(hasattr(pkg, "complete_duty"))
            else:
                with self.assertRaises(ModuleNotFoundError):
                    importlib.import_module(f"sourdough.{name}")

        self.assertFalse(hasattr(duty_run, "DutyClaim"))
        self.assertFalse(hasattr(duty_run, "start_run"))
        self.assertFalse(hasattr(domains, "WorkDomainPolicy"))
        self.assertFalse(hasattr(domains, "MergedWorkPolicy"))
        self.assertFalse(hasattr(domains, "merge_work_policies"))
        self.assertFalse(hasattr(work_kernel, "reconcile_legacy_fenced_runs"))

    def test_retired_gen1_cli_subcommands_are_absent(self) -> None:
        parser = cli._build_parser() if hasattr(cli, "_build_parser") else None
        source = (SRC_ROOT / "cli.py").read_text(encoding="utf-8")
        for subcommand in RETIRED_CLI_COMMANDS:
            self.assertNotIn(f'"{subcommand}"', source)
            if parser is not None:
                subparsers = next(
                    a for a in parser._actions if hasattr(a, "choices") and a.choices
                )
                self.assertNotIn(subcommand, subparsers.choices)

    def test_zero_sql_references_to_dropped_gen1_tables_in_src(self) -> None:
        hits: list[str] = []
        for path in sorted(SRC_ROOT.rglob("*")):
            if path.suffix not in (".py", ".sql") or not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            for match in _SQL_TABLE_REF_RE.finditer(text):
                line_no = text.count("\n", 0, match.start()) + 1
                hits.append(f"{path.relative_to(SRC_ROOT)}:{line_no}: {match.group(0)}")
        self.assertEqual(hits, [])

    def test_core_schema_has_56_strict_tables_and_founding_anchor(self) -> None:
        with TemporaryDirectory() as tmp:
            store = Path(tmp) / "company.sqlite"
            receipt = found(
                store,
                FoundingTerms("wave3b-setup", "charter-v1", "manage-company", "p1"),
            )
            reopened = reopen(store, receipt.company_id)
            self.assertEqual(reopened.company_id, receipt.company_id)
            self.assertEqual(reopened.due_work_ids, (receipt.due_work_id,))

            with closing(open_reader(store)) as db, read_tx(db):
                tables = {
                    str(row[0]): str(row[1])
                    for row in db.execute(
                        """SELECT name, sql FROM sqlite_schema
                           WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"""
                    ).fetchall()
                }
                self.assertEqual(len(tables), 56)
                for dropped in RETIRED_GEN1_TABLES:
                    self.assertNotIn(dropped, tables)
                    self.assertNotIn(dropped, DOMAIN_TABLE_OWNERS)
                for name, ddl in tables.items():
                    self.assertIn("STRICT", ddl.upper(), f"Table {name} must be STRICT")
                anchor = db.execute(
                    """SELECT work_item_id, owner_agent_id, duty_kind, state
                       FROM work_items WHERE work_item_id = ?""",
                    (receipt.due_work_id,),
                ).fetchone()
                self.assertEqual(
                    anchor,
                    (
                        receipt.due_work_id,
                        receipt.founder_id,
                        "company.founding",
                        "due",
                    ),
                )
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_zero_import_sccs_across_src_top_level_and_all_imports(self) -> None:
        self.assertEqual(_compute_sccs(_build_import_graph(include_local=False)), [])
        self.assertEqual(_compute_sccs(_build_import_graph(include_local=True)), [])

    def test_desk_workspace_symlink_rejection_and_macos_sandbox_isolation(self) -> None:
        """Preserved private Desk 0o700/0o600 & sandbox-exec boundary guard on canonical WorkRunClaim."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "company.sqlite"
            receipt = found(
                store,
                FoundingTerms("sbx-setup", "charter-v1", "desk:exec", "profile-sbx"),
            )
            with hold_company_writer(store, receipt.company_id) as writer:
                with closing(open_writer(store, lease=writer)) as db, write_tx(db):
                    item, _ = create_work_item(
                        db,
                        company_id=receipt.company_id,
                        owner_agent_id=receipt.founder_id,
                        duty_kind="work.assessment_review",
                        source_kind="manual",
                        source_id="sbx-1",
                    )
                    run = claim_work_run(
                        db,
                        company_id=receipt.company_id,
                        work_item_id=item.work_item_id,
                        lease_owner="test-sbx",
                        lease_ttl_ns=60_000_000_000,
                    )
                claim = WorkRunClaim(
                    company_id=receipt.company_id,
                    founder_id=receipt.founder_id,
                    duty_id=item.work_item_id,
                    run_id=run.run_id,
                    fencing_token=run.fencing_token,
                    grant_id=receipt.grant_id,
                    grant_scope="desk:exec",
                    purpose="assessment_review",
                    execution_profile="profile-sbx",
                )
                session = create_agent_session(writer, claim, claim.purpose)
                draft = save_draft(
                    writer,
                    claim,
                    claim.purpose,
                    name="probe",
                    content="private-only",
                    expected_revision=None,
                )
                self.assertTrue(draft.revision)
                self.assertEqual(os.stat(session.desk_path).st_mode & 0o777, 0o700)
                draft_json = session.desk_path / ".desk" / "drafts" / "probe.json"
                self.assertEqual(os.stat(draft_json).st_mode & 0o777, 0o600)

                # Symlink escape on a tracked private Desk draft must be refused
                escape_target = root / "outside.txt"
                escape_target.write_text("secret", encoding="utf-8")
                original_bytes = draft_json.read_bytes()
                draft_json.unlink()
                draft_json.symlink_to(escape_target)
                with self.assertRaises(DutyRefused):
                    save_draft(
                        writer,
                        claim,
                        claim.purpose,
                        name="probe",
                        content="updated-private",
                        expected_revision=draft.revision,
                    )
                draft_json.unlink()
                draft_json.write_bytes(original_bytes)
                os.chmod(draft_json, 0o600)

                # Enforce sandbox boundary
                with self.assertRaises(DutyRefused):
                    run_desk_command_sandboxed(
                        session,
                        [sys.executable, "-c", "print('blocked')"],
                        store=store,
                        sandbox_backend="none",
                    )
                if sys.platform == "darwin":
                    probe = (
                        "import pathlib\n"
                        "try:\n"
                        f"    pathlib.Path({str(store)!r}).read_bytes()\n"
                        "    print('LEAK')\n"
                        "except PermissionError:\n"
                        "    print('DENIED')\n"
                    )
                    result = run_desk_command_sandboxed(
                        session,
                        [sys.executable, "-c", probe],
                        store=store,
                        sandbox_backend="local-macos",
                        limits=DeskCommandLimits(max_stdout_bytes=4096),
                    )
                    self.assertIn("DENIED", result["stdout"])
                    self.assertNotIn("LEAK", result["stdout"])
                    self.assertEqual(os.stat(desks_root(store)).st_mode & 0o777, 0o700)

    def test_staged_staffing_does_not_block_production_runtime_dispatch(self) -> None:
        """Future staffing is scheduled (never blocks dreaming); due staffing skips cleanly in prod runtime."""
        with TemporaryDirectory() as tmp:
            store = Path(tmp) / "company.sqlite"
            receipt = found(
                store,
                FoundingTerms("staff-disp", "charter-v1", "manage-company", "p1"),
            )
            with hold_company_writer(store, receipt.company_id) as writer:
                stage_staffing(
                    writer,
                    StaffingAuthority(
                        manager_grant_id=receipt.grant_id,
                        execution_profile="p1",
                        allowed_scope="assessment",
                        slots=1,
                        turns=3,
                    ),
                    StaffingNeed(
                        duty_id="future-staffing",
                        summary="Hire later",
                        backlog=2,
                        available_capacity=0,
                        assigned_capacity=1,
                        available_at=2_000_000_000,
                    ),
                )
                with closing(open_writer(store, lease=writer)) as db, write_tx(db):
                    state_row = db.execute(
                        "SELECT state FROM work_items WHERE work_item_id = 'future-staffing'"
                    ).fetchone()
                    self.assertEqual(state_row, ("scheduled",))
                    dream_item, _ = create_work_item(
                        db,
                        company_id=receipt.company_id,
                        owner_agent_id=receipt.founder_id,
                        duty_kind="work.dreaming",
                        source_kind="condition",
                        source_id="dream-check",
                    )
                    self.assertEqual(
                        dreaming_precondition(db, dream_item), (True, "idle_window")
                    )

                # Immediate staffing need (state='due') must not crash production runtime dispatch
                stage_staffing(
                    writer,
                    StaffingAuthority(
                        manager_grant_id=receipt.grant_id,
                        execution_profile="p1",
                        allowed_scope="assessment",
                        slots=1,
                        turns=3,
                    ),
                    StaffingNeed(
                        duty_id="immediate-staffing",
                        summary="Hire now",
                        backlog=2,
                        available_capacity=0,
                        assigned_capacity=1,
                        available_at=1_000_000_000,
                    ),
                )
                prod_registry = build_production_duty_registry(
                    adapter_registry=build_default_adapter_registry(),
                    profile_bindings={},
                    domain_plugins=(),
                )
                runtime = CompanyRuntime(store, receipt.company_id, prod_registry)
                summary = runtime.step_with_writer(
                    writer, max_dispatches=4, now_ns=1_000_000_000 * 1_000_000_000
                )
                self.assertEqual(summary.executed_runs, ())

                # Custom handler sees immediate staffing only once available_at is reached
                ran: list[str] = []

                def handle_staffing(ctx: DutyContext) -> DutyOutcome:
                    ran.append(ctx.work_item.work_item_id)
                    return DutyOutcome(disposition="completed", result={"ok": True})

                def handle_dream(ctx: DutyContext) -> DutyOutcome:
                    ran.append(ctx.work_item.duty_kind)
                    return DutyOutcome(disposition="completed", result={"ok": True})

                custom_rt = CompanyRuntime(
                    store,
                    receipt.company_id,
                    build_default_registry(
                        {
                            "staffing_review": handle_staffing,
                            "work.dreaming": handle_dream,
                        }
                    ),
                )
                custom_rt.step_with_writer(
                    writer, max_dispatches=4, now_ns=999_999_999 * 1_000_000_000
                )
                self.assertEqual(ran, ["work.dreaming"])
                custom_rt.step_with_writer(
                    writer, max_dispatches=4, now_ns=1_000_000_001 * 1_000_000_000
                )
                self.assertEqual(ran, ["work.dreaming", "immediate-staffing"])

                # Scheduled future staffing becomes claimable via claim_staffing once available_at passes
                self.assertIsNone(claim_staffing(writer, "p1", now=1_999_999_999))
                claimed_future = claim_staffing(writer, "p1", now=2_000_000_001)
                self.assertIsNotNone(claimed_future)
                self.assertEqual(claimed_future.duty_id, "future-staffing")

    def test_revoked_solo_project_responder_is_not_restored_on_onboarding(self) -> None:
        """Explicit revoke_responsibility clears dormant responder_enabled before first-hire enroll."""
        with TemporaryDirectory() as tmp:
            store = Path(tmp) / "company.sqlite"
            receipt = found(
                store,
                FoundingTerms("solo-rev", "charter-v1", "manage-company", "p1"),
            )
            with hold_company_writer(store, receipt.company_id) as writer:
                assign_project(
                    writer,
                    receipt.grant_id,
                    "solo-proj",
                    (receipt.founder_id,),
                    publishers=(),
                )
                with closing(open_writer(store, lease=writer)) as db, write_tx(db):
                    row = db.execute(
                        """SELECT responsibility_id FROM work_responsibilities
                           WHERE company_id = ? AND duty_kind = 'work.peer_response'""",
                        (receipt.company_id,),
                    ).fetchone()
                    self.assertIsNotNone(row)
                    resp_id = str(row[0])
                    self.assertEqual(
                        list_project_peer_responders(
                            db, company_id=receipt.company_id, project_id="solo-proj"
                        ),
                        (receipt.founder_id,),
                    )
                    revoke_responsibility(db, receipt.company_id, resp_id)
                    self.assertEqual(
                        list_project_peer_responders(
                            db, company_id=receipt.company_id, project_id="solo-proj"
                        ),
                        (),
                    )
                    db.execute(
                        "INSERT INTO agent VALUES ('hire-1', ?, 'p1')",
                        (receipt.company_id,),
                    )
                    db.execute(
                        "INSERT INTO standing_grant VALUES ('grant-h1', 'hire-1', 'assessment')"
                    )
                    enroll_project_participant(
                        db,
                        receipt.company_id,
                        receipt.grant_id,
                        "solo-proj",
                        "hire-1",
                    )
                    status = db.execute(
                        """SELECT status FROM work_responsibilities
                           WHERE company_id = ? AND responsibility_id = ?""",
                        (receipt.company_id, resp_id),
                    ).fetchone()
                    self.assertEqual(status, ("revoked",))


if __name__ == "__main__":
    unittest.main()
