import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from sourdough.company.founding import SCHEMA_REVISION

TABLES = (
    "installed_domains",
    "audit_event",
    "command_receipt",
    "external_actions",
    "company_restore_receipt",
    "company_store_retired",
    "company",
    "agent",
    "agent_runtime_binding",
    "standing_grant",
    "work_items",
    "founding_receipt",
    "work_runs",
    "work_responsibilities",
    "work_conditions",
    "work_condition_occurrences",
    "work_peer_requests",
    "work_decision",
    "work_event_cursor",
    "work_discovery_state",
    "staffing_authority",
    "staffing_assignment",
    "staffing_read",
    "staffing_choice",
    "hire_receipt",
    "staffing_follow_up",
    "hire_admission_run",
    "hire_onboarding",
    "private_desk",
    "onboarding_read",
    "onboarding_acceptance",
    "shared_project",
    "shared_publication",
    "project_review_brief",
    "project_message",
    "project_delivery",
    "agent_archive",
    "work_handoff",
    "review_qualification",
    "review_tool_activation",
    "method_delta",
    "method_qualification",
    "method_activation",
    "tool_call_receipt",
    "agent_episode",
    "journal_entry",
    "journal_line",
    "accounting_close",
    "board_binding",
    "ceo_message",
    "decision_question",
    "restriction_cause",
    "agent_profile",
    "connector_binding",
    "connector_grant",
    "connector_admission",
)


class Founding(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.store = Path(directory) / "company.sqlite"
        self.terms = {
            "setup-identity": "board-setup",
            "charter-revision": "charter-v1",
            "founder-scope": "manage-company",
            "execution-profile": "profile-v1",
        }

    def command(self, action, **options):
        flags = [
            argument
            for name, value in options.items()
            for argument in (f"--{name}", value)
        ]
        return subprocess.run(
            [sys.executable, "-m", "sourdough.cli", action, str(self.store), *flags],
            capture_output=True,
            text=True,
            timeout=15,
        )

    def success(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def refusal(self, result, reason):
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(reason, result.stderr)
        self.assertEqual(result.stdout, "")

    def inventory(self):
        with closing(sqlite3.connect(self.store.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            names = db.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            self.assertCountEqual(names, [(table,) for table in TABLES])
            return {
                table: db.execute(f"SELECT * FROM {table}").fetchall()
                for table in TABLES
            }

    def test_reopen_and_lost_reply_replay(self):
        # Discard the first reply. A separate process must reconstruct the original receipt.
        self.assertEqual(self.command("found", **self.terms).returncode, 0)
        original = self.inventory()
        [[setup, company, founder, grant, duty, founded_name]] = original[
            "founding_receipt"
        ]
        self.assertEqual(setup, "board-setup")
        self.assertEqual(founded_name, "")
        self.assertEqual(
            original["company"], [(1, company, SCHEMA_REVISION, "charter-v1", "")]
        )
        self.assertEqual(original["agent"], [(founder, company, "profile-v1")])
        self.assertEqual(
            original["standing_grant"], [(grant, founder, "manage-company")]
        )
        self.assertEqual(
            [(row[0], row[2], row[3], row[4]) for row in original["work_items"]],
            [(duty, founder, "company.founding", "due")],
        )
        self.assertEqual(
            self.success(self.command("found", **self.terms)),
            {
                "company_id": company,
                "founder_id": founder,
                "grant_id": grant,
                "due_work_id": duty,
            },
        )
        self.assertEqual(
            self.success(self.command("reopen", **{"company-id": company})),
            {"company_id": company, "due_work_ids": [duty]},
        )
        for field in self.terms:
            with self.subTest(field=field):
                changed = self.terms | {field: "different"}
                self.refusal(self.command("found", **changed), "conflict")
        self.assertEqual(self.inventory(), original)

    def test_reopen_refuses_missing_or_incompatible_store(self):
        self.refusal(
            self.command("reopen", **{"company-id": "expected"}), "could not be opened"
        )
        self.assertEqual(list(self.store.parent.iterdir()), [])
        receipt = self.success(self.command("found", **self.terms))
        original = self.store.read_bytes()
        self.refusal(
            self.command("reopen", **{"company-id": "other"}), "identity mismatch"
        )
        self.assertEqual(self.store.read_bytes(), original)

        for bad_version in (2, 0):
            with self.subTest(user_version=bad_version):
                with closing(sqlite3.connect(self.store)) as db, db:
                    db.execute(f"PRAGMA user_version = {bad_version}")
                incompatible = self.store.read_bytes()
                self.refusal(
                    self.command("reopen", **{"company-id": receipt["company_id"]}),
                    "Unsupported",
                )
                self.assertEqual(self.store.read_bytes(), incompatible)
        files = {path.name for path in self.store.parent.iterdir()}
        self.assertIn(self.store.name, files)
        self.assertTrue(
            files
            <= {
                self.store.name,
                f"{self.store.name}-wal",
                f"{self.store.name}-shm",
            }
        )

    def test_concurrent_setup_converges_on_one_receipt(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [
                pool.submit(self.command, "found", **self.terms) for _ in range(2)
            ]
        first, second = [self.success(attempt.result()) for attempt in attempts]
        self.assertEqual(first, second)
        inv = self.inventory()
        self.assertEqual(
            [
                len(inv[t])
                for t in (
                    "company",
                    "agent",
                    "standing_grant",
                    "work_items",
                    "founding_receipt",
                    "work_conditions",
                    "work_runs",
                )
            ],
            [1, 1, 1, 1, 1, 0, 0],
        )
        self.assertEqual(len(inv["audit_event"]), 1)
        self.assertEqual(len(inv["installed_domains"]), 1)
