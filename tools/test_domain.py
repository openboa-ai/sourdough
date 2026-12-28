"""Check enumerable promises through the public review and proposal commands."""

import json
import subprocess
import sys
import unittest
from contextlib import chdir
from pathlib import Path

import check_design
import documents
import test_design as fixture

BLOCK = """
[domain]
bounds = [0, 24]
[domain.inputs]
happy = [[6, 15]]
retry = [[0, 5], [16, 24]]
"""
METHODS = '''
import unittest
from pathlib import Path
import runpy


class Routing(unittest.TestCase):
    def route(self, value):
        self.assertTrue(Path("src/importer.py").exists())
        return runpy.run_path("src/importer.py")["route"](value)

    def test_happy(self, value):
        self.assertEqual(self.route(value), "hold")

    def test_retry(self, value):
        self.assertEqual(self.route(value), "stow")
'''
SPEC = fixture.PLANNED.replace("\n```\n", "\n" + BLOCK + "```\n").replace(
    "Keep distinct item IDs in arrival order.", "Hold the inclusive interior."
).replace("A repeated delivery must not add a second copy.", "Stow the rest.")


class DomainTests(unittest.TestCase):
    def setUp(self):
        self.repo = fixture.DesignTests()
        self.addCleanup(self.repo.doCleanups)
        self.repo.setUp()

    def test_both_ends_and_each_neighbor_detect_wrong_implementations(self):
        base = self.repo.commit({fixture.SPEC: SPEC, fixture.CASES: METHODS})
        self.repo.check(self.repo.initial, accepted=True)
        for wrong in (None, 5, 6, 15, 16):
            values = ["hold" if (6 <= n <= 15) != (n == wrong) else "stow" for n in range(25)]
            code = f"def route(n):\n    return {values!r}[n]\n"
            self.repo.commit({fixture.SPEC: check_design.activated_text(SPEC), fixture.PRODUCT: code})
            with self.subTest(wrong=wrong):
                row = self.repo.review("PASS" if wrong is None else "FAIL")
                self.assertEqual(row["inputs"], {"happy": 10, "retry": 15})
                if wrong is not None:
                    self.assertEqual(row["failures"], ["happy" if 6 <= wrong <= 15 else "retry"])
                self.repo.check(base, accepted=wrong is None)

    def test_reject_missing_overlap_extra_inverted_unregistered_and_boolean_inputs(self):
        for change in ("[7, 15]", "[5, 15]", "[15, 6]", "[true, 15]", "[6, 25]"):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check_design.parse(SPEC.replace("[6, 15]", change), "bins")
        for before, after in (("happy = [[", "absent = [["), ("16, 24", "16, 23")):
            with self.assertRaises(ValueError):
                check_design.parse(SPEC.replace(before, after), "bins")

    def test_strings_require_a_partition_and_real_observations(self):
        enum = """
[domain]
values = ["plain", "fragile", "cold"]
[domain.inputs]
happy = ["fragile"]
retry = ["plain", "cold"]
"""
        plan = SPEC.replace(BLOCK, enum)
        self.assertEqual(check_design.parse(plan, "bins").inputs["happy"], [["fragile"]])
        for values in ('"cold", "cold"', '"hot"', 'true'):
            with self.assertRaises(ValueError):
                check_design.parse(plan.replace('retry = ["plain", "cold"', f'retry = ["plain", {values}'), "bins")
        self.repo.commit({fixture.SPEC: check_design.activated_text(plan), fixture.CASES: fixture.ACCEPTANCE,
                          fixture.PRODUCT: fixture.IMPLEMENTATION})
        self.repo.review("UNKNOWN")
        suite = METHODS.replace("self.route(value)", '"hold" if value == "fragile" else "stow"')
        self.repo.commit({fixture.CASES: suite})
        self.assertEqual(self.repo.review("PASS")["inputs"], {"happy": 1, "retry": 2})

    def test_generated_skeleton_reports_setup_error(self):
        self.repo.commit({fixture.SPEC: SPEC.replace("Accepted", "Draft")})
        with chdir(self.repo.root):
            path = documents.seed_cases(Path.cwd(), "import-items")
            self.assertIn("test_happy(self, value)", path.read_text())
            result = subprocess.run([sys.executable, "-IB", str(fixture.CHECKER), "--preview", "import-items"],
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 1)
            self.assertIn("NotImplementedError", result.stderr)
            self.assertNotIn("Baseline failure observed", result.stdout)

    def test_require_the_actual_case_and_input_counts(self):
        design = check_design.parse(SPEC, "bins")
        row = dict(change="bins", cases=["happy", "retry"], failures=[])
        for extra in ({}, {"inputs": {}}, {"inputs": {"happy": 9, "retry": 15}},
                      {"inputs": {"happy": 10, "retry": 15}, "failures": ["other"]}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                check_design.observation(json.dumps(row | extra), "bins", design)
