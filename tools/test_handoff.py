"""A read-only handoff cannot authorize work or turn local evidence into a release."""

import json
import unittest
from contextlib import chdir
from unittest.mock import patch

import check_context
import handoff
import test_delegation as grant
import test_design as fixture
import verify


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.repo = fixture.DesignTests()
        self.addCleanup(self.repo.doCleanups)
        self.repo.setUp()
        self.root = self.repo.root
        self.base = self.repo.commit({"docs/architecture.md": grant.ARCH, ".github/CODEOWNERS": grant.OWNERS,
                                      "docs/README.md": grant.INDEX})

    def inspect(self, base=None, report=None):
        with chdir(self.root), patch.object(check_context, "catalog", return_value={}):
            return handoff.inspect(self.root, "import-items", base, report, verify.budget)

    def plan(self):
        return self.repo.commit({fixture.SPEC: grant.PLAN, fixture.CASES: grant.TEST})

    def test_history_keeps_a_restored_path_and_the_authoritative_design(self):
        self.plan()
        start = self.repo.commit({fixture.SPEC: grant.ACTIVE, grant.PRODUCT: "original"})
        bad = self.repo.commit({grant.PRODUCT: "regression", "other.txt": "unrelated"})
        tip = self.repo.commit({grant.PRODUCT: "original"})
        with chdir(self.root):
            report = verify.history(start)
            self.assertEqual(report["net_paths"], ["other.txt"])
            self.assertEqual(report["restored_paths"], [grant.PRODUCT])
            self.assertEqual([step["revision"] for step in report["commits"]], [bad, tip])
            for snapshot in report["endpoint_designs"].values():
                self.assertEqual(snapshot[grant.PRODUCT], [fixture.SPEC])
                self.assertEqual(snapshot["other.txt"], [])
            self.assertIn("Hold submission", verify.history(tip)["next"])
            with self.assertRaisesRegex(ValueError, "ancestor"):
                verify.history(tip, start)

    def test_new_proposal_approved_plan_and_unobserved_product(self):
        self.assertEqual(self.inspect()["source"], "no_plan")
        plan = self.plan()
        proposal = self.inspect(self.base)
        self.assertEqual((proposal["source"], proposal["authority"]), ("proposal", "candidate_only"))
        self.assertIn("--preview", proposal["next"])
        self.assertEqual(self.inspect(plan)["source"], "plan_on_base")
        head = self.repo.commit({fixture.SPEC: grant.ACTIVE, grant.PRODUCT: "raise RuntimeError('do not run')"})
        self.assertEqual(self.inspect(plan)["source"], "unchecked")
        self.assertEqual(self.inspect(self.base)["authority"], "review_required")
        report = self.root.parent / (self.root.name + ".json")
        self.addCleanup(report.unlink, missing_ok=True)
        row = dict(revision=head, change="import-items", cases=["happy", "retry"],
                   inputs={}, failures=[], verdict="PASS")
        report.write_text(json.dumps(row))
        result = self.inspect(plan, report)
        self.assertEqual((result["source"], result["destination"]), ("reported_pass", "unobserved"))
        self.assertEqual(result["qualification"], "release_check_needed")
        report.write_text(json.dumps(dict(row, failures=["retry"], verdict="FAIL")))
        self.assertIn("Repair", self.inspect(plan, report)["next"])
        for diff in (dict(revision=plan), dict(cases=["happy"]), dict(verdict="UNKNOWN"), dict(failures=["retry"])):
            report.write_text(json.dumps({**row, **diff}))
            with self.assertRaises(ValueError):
                self.inspect(plan, report)
        self.assertEqual(self.repo.git("status", "--porcelain"), "")

    def test_starter_owner_patterns_do_not_intercept_an_unrelated_component(self):
        defaults = "/.gitleaks* @maintainer\nAGENTS.md @maintainer\nCLAUDE.md @maintainer\n"
        base = self.repo.commit({".github/CODEOWNERS": defaults + grant.OWNERS})
        self.plan()
        self.assertEqual(self.inspect(base)["authority"], "candidate_only")
        for rule in ("*.py", "/s*/", "importer.py", "items/", "/src/", "*", "unsupported[pattern]"):
            with self.subTest(rule=rule):
                self.assertTrue(list(handoff.owner_conflicts(rule + " @maintainer", [grant.PRODUCT])))
        for path in (".gitleaks.toml", "src/items/AGENTS.md", "CLAUDE.md"):
            self.assertTrue(list(handoff.owner_conflicts(defaults, [path])))

    def test_changed_files_and_extra_owners_hold_their_own_review(self):
        owner = "/src/ @component\n" + grant.OWNERS
        protected = self.repo.commit({".github/CODEOWNERS": owner})
        self.plan()
        self.assertIn("/src/", str(self.inspect(protected)["review"]))
        self.repo.commit({"src/other.py": "pass", "tools/add.py": "pass"})
        result = self.inspect(self.base)
        self.assertEqual((result["tier_floor"], result["authority"]), (3, "review_required"))
        self.assertIn("src/other.py", str(result["review"]))
        (self.root / "local").touch()
        self.assertEqual(self.inspect()["source"], "working_changes")

    def test_another_changed_plan_inherits_the_stricter_floor_on_either_side(self):
        self.plan()
        path = fixture.SPEC.replace("import-items", "second-plan")
        suite = fixture.CASES.replace("import-items", "second-plan")
        sensitive = fixture.BARE.replace(fixture.PRODUCT, "src/billing/rate.py")
        old = self.repo.commit({path: sensitive, suite: fixture.ACCEPTANCE})
        self.assertEqual(self.inspect(self.base)["tier_floor"], 3)
        self.repo.commit({path: fixture.BARE})
        self.assertEqual(self.inspect(old)["tier_floor"], 3)

    def test_suspension_and_previous_paths(self):
        arch = grant.ARCH.replace("[import]", "[import]\nsuspended = true")
        owners = grant.PROTECTED + "# starter:delegated-changes\n# /starter:delegated-changes\n"
        base = self.repo.commit({"docs/architecture.md": arch, ".github/CODEOWNERS": owners})
        self.plan()
        self.assertEqual(self.inspect(base)["authority"], "review_required")
        with chdir(verify.ROOT):
            row = handoff.adoption(self.root)
        self.assertEqual(row["existing_prefixes"], ["import"])
        self.assertIn("tools/check_design.py", row["differing_sources"])
        self.assertEqual(self.repo.git("status", "--porcelain"), "")

    def test_no_inherited_access_to_other_components_or_unpinned_base(self):
        self.repo.commit({fixture.SPEC: grant.PLAN.replace(grant.PRODUCT, "src/other/module.py"),
                          fixture.CASES: grant.TEST})
        for base in (self.base, "HEAD", ""):
            with self.assertRaises(ValueError):
                self.inspect(base)
