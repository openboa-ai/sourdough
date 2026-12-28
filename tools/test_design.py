"""Exercise the design check across real commits in disposable consumer repositories."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir
from unittest.mock import patch

import check_design
import verify

CHECKER = pathlib.Path(__file__).resolve().with_name("check_design.py")
SPEC = "docs/changes/import-items/spec.md"
CASES = "docs/changes/import-items/test_import.py"
PRODUCT = "src/importer.py"
PLANNED = '''# Import items once

```toml
state = "planned"
paths = ["src/importer.py"]

[cases]
happy = "Keep distinct item IDs in arrival order."
retry = "A repeated delivery must not add a second copy."
```

## Outcome

The caller receives one entry per distinct item ID in the batch.

## Design

Read the IDs in sequence and emit each ID on its first occurrence.

## Failure and recovery

After an interrupted delivery the caller may resend the same ID without duplication.

## Decision

Use the item ID as the key because delivery attempts may have different timestamps.
'''
BARE = PLANNED
APPROVAL = "**Status** Accepted · **Owner** Importer · **Review** R1\n\n**Basis** [Purpose](../../../WHITEPAPER.md)\n"
PLANNED = BARE.replace("\n\n", "\n\n" + APPROVAL + "\n", 1)
ACTIVE = PLANNED.replace('state = "planned"', 'state = "active"')
ACCEPTANCE = '''import pathlib
import runpy
import unittest


class ImportItems(unittest.TestCase):
    def load(self):
        source = pathlib.Path("src/importer.py")
        self.assertTrue(source.is_file())
        return runpy.run_path(str(source))["import_items"]

    def test_happy(self):
        self.assertEqual(self.load()(["b", "a"]), ["b", "a"])

    def test_retry(self):
        self.assertEqual(self.load()(["a", "a"]), ["a"])
'''
IMPLEMENTATION = "def import_items(items):\n    return list(dict.fromkeys(items))\n"
DUPLICATES = "def import_items(items):\n    return list(items)\n"
DRAFT = "<!-- starter:whitepaper-draft -->\n"
DECISION = "**Status** Accepted · **Owner** Product · **Review** Decision R3\n"


class DesignTests(unittest.TestCase):
    """Compare the candidate HEAD with an explicit base through the public CLI."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = pathlib.Path(folder.name).resolve()
        self.environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "openboa")
        self.git("config", "user.email", "openboa.ai@gmail.com")
        self.initial = self.commit({"WHITEPAPER.md": "# Import items\n\n" + DECISION + "\nKeep each item once.\n"})

    def git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", *args], cwd=self.root, env=self.environment, check=True,
            capture_output=True, text=True, timeout=15,
        )
        return result.stdout.strip()

    def commit(self, changes: dict[str, str | None]) -> str:
        for name, text in changes.items():
            path = self.root / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", "Record consumer revision")
        return self.git("rev-parse", "HEAD")

    def check(self, base: str, *, accepted: bool) -> None:
        result = subprocess.run(
            [sys.executable, "-I", str(CHECKER), "--base", base],
            cwd=self.root, env=self.environment, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0 if accepted else 1, result.stdout + result.stderr)

    def test_preview_checks_governing_files_but_allows_draft_support_and_background(self):
        self.commit({"facts.txt": "Independent evidence."})
        with chdir(self.root):
            folder = pathlib.Path(SPEC).parent
            folder.mkdir(parents=True)
            for name in ("facts.txt", "missing.md", "../outside.md"):
                plan = PLANNED.replace(APPROVAL, APPROVAL + f"[Desk](../../../{name})\n")
                pathlib.Path(SPEC).write_text(plan)
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "outside|governing"):
                    check_design.activation("import-items")
            pathlib.Path("docs/desk.md").write_text("# Proposed desk behavior")
            plan = PLANNED.replace(APPROVAL, APPROVAL + "[Desk](../../desk.md)\n")
            pathlib.Path(SPEC).write_text(plan + "\n[Evidence](../../../facts.txt)\n")
            check_design.activation("import-items")
            with self.assertRaisesRegex(ValueError, "accepted plan"):
                check_design.activation_inputs("import-items")

    def test_implement_requires_the_reviewed_scope_and_passing_cases_before_activation(self):
        spec, tests, source = (self.root / name for name in (SPEC, CASES, PRODUCT))
        self.commit({SPEC: PLANNED, CASES: ACCEPTANCE})
        key = "import-items"
        with chdir(self.root):
            with self.assertRaisesRegex(ValueError, "declared paths"):
                verify.implement(key)
            source.parent.mkdir()
            source.write_text(DUPLICATES)
            with self.assertRaisesRegex(ValueError, "--implement import-items"):
                check_design.activation(key)
            with patch.object(verify, "run") as run:
                with self.assertRaisesRegex(ValueError, "acceptance suite"):
                    verify.implement(key)
                self.assertEqual(spec.read_text(), PLANNED)
                source.write_text(IMPLEMENTATION)
                empty = subprocess.CompletedProcess([], 0, stdout="")
                with patch.object(check_design, "preview", return_value=empty):
                    with self.assertRaisesRegex(ValueError, "acceptance suite"):
                        verify.implement(key)
                self.assertEqual(spec.read_text(), PLANNED)
                tests.write_text(ACCEPTANCE + "\n")
                with self.assertRaisesRegex(ValueError, "Preserve the tests"):
                    verify.implement(key)
                tests.write_text(ACCEPTANCE)
                verify.implement(key)
                run.assert_called_with("tools/check_quality.py", "--preview")
                verify.implement(key)
        self.assertEqual(spec.read_text(), ACTIVE)
        self.assertEqual(tests.read_text(), ACCEPTANCE)
        self.assertFalse(self.git("diff", "--cached"))

    def test_failed_or_stale_checks_leave_the_plan_and_concurrent_edits_intact(self):
        self.commit({SPEC: PLANNED, CASES: ACCEPTANCE})
        source = self.root / PRODUCT
        source.parent.mkdir()
        source.write_text(IMPLEMENTATION)
        with chdir(self.root), patch.object(verify, "run") as run:
            run.side_effect = [None, subprocess.CalledProcessError(1, "quality")]
            with self.assertRaises(subprocess.CalledProcessError):
                verify.implement("import-items")
            run.side_effect = lambda tool, *args: source.write_text(DUPLICATES) if "quality" in tool else None
            with self.assertRaisesRegex(ValueError, "Inputs changed"):
                verify.implement("import-items")
            self.assertEqual(source.read_text(), DUPLICATES)
            run.reset_mock(side_effect=True)
            self.commit({"WHITEPAPER.md": DRAFT})
            with self.assertRaisesRegex(ValueError, "whitepaper"):
                verify.implement("import-items")
            run.assert_not_called()
        self.assertEqual((self.root / SPEC).read_text(), PLANNED)

    def finish_fixture(self, ok=True):
        # Minimal consumer fixtures lack tooling. Keep the real CLI, approval,
        # scoped diff, case subprocess and write. Observe both external checks.
        with chdir(self.root), patch.object(verify, "ROOT", self.root), patch.object(verify, "run") as run, \
                patch.object(sys, "argv", [str(CHECKER), "--activate", "import-items"]):
            if ok:
                check_design.main()
                self.assertEqual([call.args for call in run.call_args_list], [
                    ("tools/check_context.py",), ("tools/check_quality.py", "--preview"),
                ])
            else:
                with self.assertRaisesRegex(SystemExit, "Design check failed"):
                    check_design.main()

    def test_unexecuted_and_returned_cases_cannot_activate_a_plan(self):
        source = self.root / PRODUCT
        source.parent.mkdir()
        method = "def test_retry(self):"
        for replacement in ("async def test_retry(self):", method + "\n        yield False",
                            method + "\n        return False"):
            with self.subTest(method=replacement):
                self.commit({SPEC: PLANNED, CASES: ACCEPTANCE.replace(method, replacement)})
                source.write_text(DUPLICATES)
                self.finish_fixture(False)
                self.assertEqual((self.root / SPEC).read_text(), PLANNED)
                source.unlink()
        awaited = ACCEPTANCE.replace(method, "async " + method).replace(
            "unittest.TestCase", "unittest.IsolatedAsyncioTestCase")
        self.commit({CASES: awaited})
        source.write_text(DUPLICATES)
        self.finish_fixture(False)
        source.write_text(IMPLEMENTATION)
        self.finish_fixture()
        self.assertEqual((self.root / SPEC).read_text(), ACTIVE)

    def test_activation_preserves_the_approved_text_index_and_tests(self):
        run = self.finish_fixture
        self.commit({SPEC: BARE, CASES: ACCEPTANCE})
        run(False)
        header = 'Historical `state = "planned"`\n'
        self.commit({SPEC: header + PLANNED})
        spec = self.root / SPEC
        tests = self.root / CASES
        tests.write_text(ACCEPTANCE + "\n")
        run(False)
        tests.write_text(ACCEPTANCE)
        spec.write_text(header + PLANNED + "\nUnreviewed edit")
        run(False)
        self.assertIn("Unreviewed edit", spec.read_text())
        spec.write_text(header + PLANNED)
        run(False)
        source = self.root / PRODUCT
        source.parent.mkdir()
        source.write_text(DUPLICATES)
        run(False)
        self.assertEqual(spec.read_text(), header + PLANNED)
        source.write_text(IMPLEMENTATION)
        run(True)
        run(True)
        self.assertEqual(spec.read_text(), header + ACTIVE)
        self.assertFalse(self.git("diff", "--cached"))
        self.assertEqual(tests.read_text(), ACCEPTANCE)

    def test_working_preview_cannot_reclassify_a_live_failure_as_a_baseline(self):
        self.commit({SPEC: ACTIVE, CASES: ACCEPTANCE, PRODUCT: IMPLEMENTATION})
        with chdir(self.root), patch.dict(os.environ, self.environment, clear=True):
            check_design.activation("import-items")
            pathlib.Path(SPEC).write_text(PLANNED)
            pathlib.Path(PRODUCT).write_text(DUPLICATES)
            with self.assertRaisesRegex(ValueError, "cannot deactivate"):
                check_design.activation("import-items")

    def test_activation_and_preview_need_the_accepted_inputs(self):
        link = "docs/interfaces/desk.md"
        header = "**Status** Accepted · **Owner** Importer · **Review** R1\n"
        plan = PLANNED.replace(APPROVAL, APPROVAL + "[Desk](../../interfaces/desk.md)\n")
        self.commit({SPEC: plan, CASES: ACCEPTANCE, link: header})
        spec = self.root / SPEC
        with chdir(self.root), patch.dict(os.environ, self.environment, clear=True):
            for name in (link, "WHITEPAPER.md"):
                path = pathlib.Path(name)
                original = path.read_bytes()
                path.write_bytes(original + b"New rule\n")
                with self.assertRaisesRegex(ValueError, "Review .* separately"):
                    check_design.activation_inputs("import-items")
                self.assertEqual(spec.read_text(), plan)
                spec.write_text(check_design.activated_text(plan))
                with self.assertRaisesRegex(ValueError, "Review .* separately"):
                    check_design.activation("import-items")
                spec.write_text(plan)
                path.write_bytes(original)
            (self.root / PRODUCT).parent.mkdir()
            (self.root / PRODUCT).write_text(IMPLEMENTATION)
            self.finish_fixture()
            check_design.activation("import-items")
            spec.write_text(plan)
            self.commit({link: header.replace("Accepted", "Draft")})
            with self.assertRaisesRegex(ValueError, "accepted governing document"):
                check_design.activation_inputs("import-items")
            self.assertEqual(spec.read_text(), plan)

    def test_interrupted_activation_preserves_plan_and_retry(self):
        self.plan()
        spec = self.root / SPEC
        original = spec.read_bytes()
        initial_mode = spec.stat().st_mode

        def interrupted(path, data):
            with path.open("wb") as output:
                output.write(data[:32])
            raise OSError("interrupted write")

        with chdir(self.root), patch.dict(os.environ, self.environment, clear=True):
            with patch.object(pathlib.Path, "write_bytes", interrupted), self.assertRaisesRegex(OSError, "interrupted"):
                check_design.replace_plan(spec, original, ACTIVE.encode())
            self.assertEqual(spec.read_bytes(), original)
            self.assertFalse(self.git("status", "--porcelain"))
            check_design.replace_plan(spec, original, ACTIVE.encode())
            self.assertEqual(spec.read_text(), ACTIVE)
            self.assertEqual(spec.stat().st_mode, initial_mode)

    def plan(self) -> str:
        return self.commit({SPEC: PLANNED, CASES: ACCEPTANCE})

    def review(self, verdict, *keys):
        result = subprocess.run([sys.executable, "-IB", str(CHECKER), "--review", *keys],
                                cwd=self.root, env=self.environment, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, {"PASS": 0, "FAIL": 1, "UNKNOWN": 2}[verdict], result.stderr)
        row = json.loads(result.stdout)
        self.assertEqual(row["verdict"], verdict)
        self.assertEqual(row["revision"], self.git("rev-parse", "HEAD"))
        return row

    def test_review_is_bound_to_active_cases_and_clean_revision(self):
        self.plan()
        self.review("UNKNOWN")
        self.activate()
        self.assertEqual(self.review("PASS")["cases"], ["happy", "retry"])
        self.review("UNKNOWN", "different")
        self.commit({PRODUCT: DUPLICATES})
        self.assertEqual(self.review("FAIL", "import-items")["failures"], ["retry"])
        (self.root / PRODUCT).write_text(IMPLEMENTATION)
        self.review("UNKNOWN")

        self.commit({PRODUCT: IMPLEMENTATION, CASES: ACCEPTANCE.replace("def test_retry(self):",
                                                                       "def test_retry(self):\n        return missing")})
        self.review("UNKNOWN")

    def test_decision_reference_can_be_a_code_span(self):
        header = "**Status** Accepted · **Owner** Product · **Review** `R1`"
        self.assertTrue(check_design.accepted(header))
        for invalid in ("unknown", "pending", "  ", "draft"):
            self.assertFalse(check_design.accepted(header.replace("R1", invalid)))
            self.assertFalse(check_design.accepted(header.replace("Product", invalid)))

    def test_missing_pending_and_conflicting_owner_records_cannot_start_design(self):
        heading = "<!-- starter:project -->\n# Packing\n\nPack orders\n<!-- /starter:project -->\n"
        rule = "\n## First proof\nPack an order once.\n"
        pending = DECISION.replace("Accepted", "Proposed")
        for body in (heading, heading + DECISION, heading + rule, heading + rule + pending,
                     heading + DECISION + rule + pending, heading + DECISION.replace("Decision R3", "Pending") + rule,
                     heading + "Status: Draft\n" + rule, heading + "```md\n" + DECISION + "```\n" + rule):
            with self.subTest(body=body):
                self.assertFalse(check_design.has_purpose(body))
        self.assertTrue(check_design.has_purpose(heading + DECISION + rule))

    def test_purpose_reports_the_actual_base_before_any_product_writes(self):
        def inspect():
            return subprocess.run([sys.executable, "-IB", str(CHECKER), "--purpose"], cwd=self.root,
                                  env=self.environment, capture_output=True, text=True, timeout=10)

        decision = "# Packing\n" + DECISION + "The owner authorizes implementation after independent design acceptance.\n"
        head = self.commit({"WHITEPAPER.md": decision})
        result = inspect()
        self.assertEqual(result.returncode, 0)
        row = json.loads(result.stdout)
        self.assertIn("new change", row.pop("first_design"))
        self.assertEqual(row, dict(purpose="ON_FILE", revision=head, document="WHITEPAPER.md", product_files=0))
        self.commit({SPEC: PLANNED, CASES: ACCEPTANCE})
        row = json.loads(inspect().stdout)
        self.assertEqual(row["base_plans"], ["import-items"])
        self.assertIn("--implement import-items", row["implementation"])
        self.assertNotIn("first_design", row)
        self.commit({"src/app.py": "print(1)\n"})
        row = json.loads(inspect().stdout)
        self.assertEqual(row["product_files"], 1)
        self.assertNotIn("first_design", row)
        self.commit({"WHITEPAPER.md": DRAFT + decision})
        result = inspect()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["purpose"], "DRAFT")
        self.assertNotIn("implementation", json.loads(result.stdout))
        self.assertIn("user request", json.loads(result.stdout)["next_decision"])
        self.assertNotIn("first_design", json.loads(result.stdout))
        self.assertIn("observable result", json.loads(result.stdout)["next_decision"])
        (self.root / "WHITEPAPER.md").write_text(decision)
        result = inspect()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(result.stdout)
        self.assertIn("differs", result.stderr)
        self.assertEqual(self.git("status", "--porcelain"), "M WHITEPAPER.md")

    def test_review_never_picks_an_arbitrary_contract(self):
        self.plan()
        self.activate()
        self.commit({SPEC.replace("import-items", "other"): ACTIVE, CASES.replace("import-items", "other"): ACCEPTANCE})
        self.review("UNKNOWN")
        self.review("PASS", "other")
        self.commit({CASES: ACCEPTANCE.replace("def test_retry(self):", "def test_retry(self):\n"
                                              "        pathlib.Path('report.txt').write_text('effect')")})
        self.assertIn("changed", self.review("UNKNOWN", "import-items")["reason"])

    def test_manual_switch_without_base_approval_and_stale_baseline_fail(self):
        for source in (PLANNED.replace("Accepted", "Draft"), PLANNED.replace("R1", "Pending")):
            plan = self.commit({SPEC: source, CASES: ACCEPTANCE})
            self.commit({SPEC: check_design.activated_text(source), PRODUCT: IMPLEMENTATION})
            self.check(plan, accepted=False)
            self.review("UNKNOWN")
            self.commit({PRODUCT: None})
        base = self.commit({SPEC: PLANNED, PRODUCT: IMPLEMENTATION})
        self.commit({SPEC: ACTIVE, PRODUCT: IMPLEMENTATION + "\n"})
        self.check(base, accepted=False)

    def test_missing_implementation_path_blocks_partial_activation(self):
        plan = self.commit({SPEC: PLANNED.replace('"]\n', '", "src/other.py"]\n'), CASES: ACCEPTANCE})
        self.commit({SPEC: ACTIVE.replace('"]\n', '", "src/other.py"]\n'), PRODUCT: IMPLEMENTATION})
        self.check(plan, accepted=False)

    def test_new_preview_rejects_unreviewed_product_and_draft_purpose(self):
        with chdir(self.root), patch.dict(os.environ, self.environment, clear=True):
            pathlib.Path(SPEC).parent.mkdir(parents=True)
            pathlib.Path(SPEC).write_text(PLANNED)
            pathlib.Path("early.py").write_text("x = 1")
            with self.assertRaisesRegex(ValueError, "product"):
                check_design.activation("import-items")
            pathlib.Path("early.py").unlink()
            pathlib.Path("WHITEPAPER.md").write_text(DRAFT)
            with self.assertRaisesRegex(ValueError, "whitepaper|governing"):
                check_design.activation("import-items")

    def activate(self) -> str:
        return self.commit({SPEC: ACTIVE, PRODUCT: IMPLEMENTATION})

    def test_plan_then_implement_then_maintain(self) -> None:
        plan = self.plan()
        self.check(self.initial, accepted=True)
        active = self.activate()
        self.check(plan, accepted=True)
        self.commit({PRODUCT: IMPLEMENTATION.replace("list(dict.fromkeys(items))", "[*dict.fromkeys(items)]")})
        self.check(active, accepted=True)

    def test_plan_needs_a_real_failure(self) -> None:
        working = self.commit({PRODUCT: IMPLEMENTATION})
        self.plan()
        self.check(working, accepted=False)

    def test_license_metadata_does_not_require_product_approval(self) -> None:
        draft = self.commit({"WHITEPAPER.md": DRAFT})
        for name in ("LICENSE", "LICENSE.txt", "LICENSE.md", "NOTICE", "NOTICE.txt", "NOTICE.md"):
            (self.root / name).write_text("Example terms\n")
        self.git("add", ".")
        command = [sys.executable, "-IB", str(CHECKER), "--base", draft, "--staged"]
        result = subprocess.run(command, cwd=self.root, env=self.environment, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in ("LICENSE.py", "src/LICENSE", "LICENSE.md.py"):
            with self.subTest(path=path):
                self.commit({path: "print(1)\n"})
                self.check(draft, accepted=False)
                self.commit({path: None})

    def test_python_import_uses_the_submitted_snapshot(self) -> None:
        suite = ACCEPTANCE.replace("import runpy\n", "").replace(
            'return runpy.run_path(str(source))["import_items"]',
            "from src.importer import import_items\n        return import_items")
        plan = self.commit({SPEC: PLANNED, CASES: suite})
        self.check(self.initial, accepted=True)
        self.activate()
        self.check(plan, accepted=True)
        (self.root / PRODUCT).write_text(DUPLICATES, encoding="utf-8")
        command = [sys.executable, "-IB", str(CHECKER), "--base", plan, "--staged"]
        result = subprocess.run(command, cwd=self.root, env=self.environment, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.commit({PRODUCT: DUPLICATES})
        self.check(plan, accepted=False)

    def test_plan_with_one_failure_and_one_success(self) -> None:
        broken = self.commit({PRODUCT: DUPLICATES})
        self.plan()
        self.check(broken, accepted=True)

    def test_skip_error_or_missing_case_does_not_count_as_failure(self) -> None:
        for replacement in ('self.skipTest("later")', 'raise ValueError("broken")', None):
            with self.subTest(replacement=replacement):
                cases = ACCEPTANCE.partition("    def test_retry")[0]
                if replacement:
                    cases += f"    def test_retry(self):\n        {replacement}\n"
                self.commit({SPEC: PLANNED, CASES: cases})
                self.check(self.initial, accepted=False)

    def test_missing_design_section(self) -> None:
        self.commit({SPEC: PLANNED.replace("## Design", "## Notes"), CASES: ACCEPTANCE})
        self.check(self.initial, accepted=False)

    def test_draft_blocks_a_plan_but_allows_readme(self) -> None:
        draft = self.commit({"WHITEPAPER.md": DRAFT})
        self.commit({"README.md": "# Import items\n"})
        self.check(draft, accepted=True)
        self.plan()
        self.check(draft, accepted=False)

    def test_intermediate_plan_commit_is_not_a_separate_review(self) -> None:
        plan = self.plan()
        self.activate()
        self.check(self.initial, accepted=False)
        self.check(plan, accepted=True)

    def test_implementation_cannot_leave_state_planned(self) -> None:
        plan = self.plan()
        self.commit({PRODUCT: IMPLEMENTATION})
        self.check(plan, accepted=False)

    def test_reject_wrong_retry_even_if_happy_passes(self) -> None:
        plan = self.plan()
        self.commit({SPEC: ACTIVE, PRODUCT: DUPLICATES})
        self.check(plan, accepted=False)

    def test_reject_matching_but_changed_expectation(self) -> None:
        plan = self.plan()
        changed = ACCEPTANCE.replace('), ["a"])', '), ["a", "a"])')
        self.assertNotEqual(changed, ACCEPTANCE)
        self.commit({SPEC: ACTIVE, PRODUCT: DUPLICATES, CASES: changed})
        self.check(plan, accepted=False)

    def test_activation_cannot_rewrite_design(self) -> None:
        plan = self.plan()
        self.commit({SPEC: ACTIVE.replace("timestamps", "labels"), PRODUCT: IMPLEMENTATION})
        self.check(plan, accepted=False)

    def test_registered_path_does_not_cover_a_neighbour(self) -> None:
        plan = self.plan()
        self.commit({SPEC: ACTIVE, PRODUCT: IMPLEMENTATION, "src/other.py": "value = 1\n"})
        self.check(plan, accepted=False)

    def test_active_change_cannot_drop_its_checks_or_specification(self) -> None:
        self.plan()
        active = self.activate()
        self.commit({CASES: None})
        self.check(active, accepted=False)
        self.commit({CASES: ACCEPTANCE, SPEC: None})
        self.check(active, accepted=False)

    def test_active_change_must_still_pass_on_subsequent_edits(self) -> None:
        self.plan()
        active = self.activate()
        self.commit({PRODUCT: DUPLICATES})
        self.check(active, accepted=False)

    def test_characterize_an_existing_product_separately(self):
        base = self.commit({PRODUCT: IMPLEMENTATION})
        self.commit({SPEC: ACTIVE, CASES: ACCEPTANCE})
        self.check(base, accepted=True)
        self.check(self.initial, accepted=False)

    def test_an_existing_design_does_not_block_a_separate_purpose_review(self):
        self.plan()
        base = self.activate()
        self.commit({"WHITEPAPER.md": "# Import items\n\n" + DECISION.replace("R3", "R4") + "Revised purpose.\n"})
        self.check(base, accepted=True)
        self.commit({PRODUCT: IMPLEMENTATION + "\n"})
        self.check(base, accepted=False)

    def test_another_approved_path_cannot_hide_a_pending_plan(self):
        self.plan()
        base = self.activate()
        pending = self.commit({SPEC.replace("import-items", "second"): PLANNED,
                               CASES.replace("import-items", "second"):
                                   ACCEPTANCE.replace('), ["a"])', '), ["A"])')})
        self.check(base, accepted=True)
        self.commit({PRODUCT: IMPLEMENTATION + "\n"})
        self.check(pending, accepted=False)

    def test_only_a_separate_review_can_withdraw_a_pending_plan(self):
        self.plan()
        self.activate()
        spec = SPEC.replace("import-items", "second")
        cases = CASES.replace("import-items", "second")
        pending = self.commit({spec: PLANNED, cases: ACCEPTANCE.replace('), ["a"])', '), ["A"])')})
        withdrawn = self.commit({spec: None, cases: None})
        self.check(pending, accepted=True)
        fixed = self.commit({PRODUCT: IMPLEMENTATION + "\n"})
        self.check(pending, accepted=False)
        self.check(withdrawn, accepted=True)
        self.commit({SPEC: None, CASES: None})
        self.check(fixed, accepted=False)
