"""Verify that review drafts contain observed facts and cannot approve themselves."""

import unittest
from argparse import Namespace
from unittest.mock import patch

import documents
import verify


class ReviewTests(unittest.TestCase):
    def test_only_relevant_contracts_and_no_invented_decision(self):
        designs = {key: Namespace(paths={key + ".py"}) for key in ("start", "other")}
        changed = {"start.py": 8, "docs/changes/stop/test_stop.py": 12}
        body = "\n".join(verify.draft("b" * 40, "c" * 40, changed, designs))
        fields = verify.budget.read_fields(body)
        self.assertEqual(fields["Tier"], "2")
        self.assertEqual(set(verify.budget.REFERENCE.findall(fields["Design"])),
                         {"docs/changes/start/spec.md", "docs/changes/stop/spec.md"})
        self.assertIn("b" * 40, fields["Command"])
        self.assertIn("c" * 40, fields["Observed"])
        self.assertEqual(fields["Revision"], "c" * 40)
        self.assertTrue(verify.budget.valid_observation(fields["Observed"]))
        self.assertTrue(verify.budget.body_errors(body, 2))

    def test_changed_inputs_and_failed_checks_suppress_report(self):
        args = Namespace(implement=None, preview=None, staged=False, base="main", pr=True, release=False)
        with patch.object(verify, "report") as report, patch.object(verify, "run") as run, \
                patch.object(verify.design, "git", return_value="base"), patch.object(verify.subprocess, "run"), \
                patch.object(verify, "snapshot", side_effect=[("old", "a"), ("new", "a"), ("new", "b")]):
            with self.assertRaisesRegex(ValueError, "Inputs changed"):
                verify.verify(args)
            run.side_effect = ValueError("Checks failed")
            with self.assertRaisesRegex(ValueError, "Checks failed"):
                verify.verify(args)
            report.assert_not_called()

    def test_preview_runs_all_working_file_checks_without_touching_the_index(self):
        with patch.object(verify, "snapshot") as snapshot, patch.object(verify, "run") as run, \
                patch.object(verify, "preview_floor", return_value=2), patch.object(verify.design, "activation") as check:
            verify.verify(Namespace(implement=None, preview="cart"))
            check.assert_called_once_with("cart")
            snapshot.assert_not_called()
            self.assertEqual([call.args for call in run.call_args_list], [
                ("tools/check_context.py",), ("tools/check_design.py", "--preview", "cart"),
                ("tools/check_quality.py", "--preview"),
            ])

    def test_implement_is_explicit_and_cannot_publish_or_change_the_index(self):
        with patch.object(verify, "implement") as finish, patch.object(verify, "snapshot") as snapshot, \
                patch.object(verify, "report") as report, \
                patch.object(verify.sys, "argv", ["verify.py", "--implement", "cart"]):
            verify.main()
            finish.assert_called_once_with("cart")
            snapshot.assert_not_called()
            report.assert_not_called()
            for extra in ["--pr", "--staged", "--release", "--preview=cart"]:
                with patch.object(verify.sys, "argv", [*verify.sys.argv, extra]), \
                        patch.object(verify.sys, "stderr"), self.assertRaises(SystemExit) as rejected:
                    verify.main()
                self.assertEqual(rejected.exception.code, 2)
            finish.assert_called_once()

    def test_plan_and_test_drafts_include_the_risk_of_declared_work(self):
        plan = (documents.ROOT / "templates/design/example/spec.md").read_text()
        target = next(iter(verify.design.parse(plan, "cart").paths))
        for risk, path in [(2, "src/items/run.py"), (3, "src/auth/run.py")]:
            with patch.object(verify.Path, "read_text", return_value=plan.replace(target, path)):
                self.assertEqual(verify.preview_floor("cart"), risk)
            for leaf in ("spec.md", "test_order.py"):
                changes = {f"docs/changes/cart/{leaf}": 1}
                body = "\n".join(verify.draft("b" * 40, "c" * 40, changes, {"cart": Namespace(paths={path})}))
                self.assertEqual(verify.budget.read_fields(body)["Tier"], str(risk))

    def test_an_active_design_cannot_remain_a_draft(self):
        path = documents.ROOT / "templates/design/example/spec.md"
        template = (documents.ROOT / "templates/docs/change.md").read_text()
        text = path.read_text().replace('state = "planned"', 'state = "active"')
        with self.assertRaisesRegex(ValueError, "accepted plan"):
            documents.check_text("change", template, text, path)
        approved = text.replace("**Status** Draft", "**Status** Accepted").replace("Pending owner review", "Review R1")
        documents.check_text("change", template, approved, path)
