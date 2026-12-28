"""Reproduce an installation, a silent duplicate and an independent recovery check."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import zipapp
from pathlib import Path

import check_delivery as delivery

SUBJECT = dict(stage="preprod", target="desk-east", revision="a" * 40, artifact="b" * 64,
               deployment="install-7", restores=None)
CASES = {"retry": {"result": "one receipt", "effects": ["issued"]}, "denied": {"result": "refused", "effects": []}}
PLAN = {**SUBJECT, "window_seconds": 60, "max_age_seconds": 120, "cases": CASES}
OBSERVED = {**SUBJECT, "operator": "installer", "observer": "desk-audit", "activated": 10, "closed": 70,
            "active_artifact": SUBJECT["artifact"], "continuous": True,
            "cases": {k: {**v, "at": 30} for k, v in CASES.items()}}


def reconcile(receipt, plan=PLAN, **args):
    job = dict(stage="preprod", target="desk-east", deployment="install-7", now=190)
    return delivery.reconcile(plan, receipt, **{**job, **args})


class DestinationTests(unittest.TestCase):
    def test_observer_rejects_valid_evidence_for_another_checkout(self):
        workflow = Path(delivery.__file__).parents[1] / ".github/workflows/observe.yml"
        script = textwrap.dedent(workflow.read_text().split("        run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            (root / "tools/check_delivery.py").write_bytes(Path(delivery.__file__).read_bytes())
            env = dict(PATH=os.environ["PATH"], GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=root, env=env, timeout=10, text=True).strip()

            git("init", "-q", "-b", "main")
            git("add", "tools/check_delivery.py")
            git("-c", "user.name=openboa", "-c", "user.email=openboa.ai@gmail.com",
                "commit", "-qm", "test: record the observer")
            head = git("rev-parse", "HEAD")
            for revision in ("c" * 40, head):
                now = int(time.time())
                plan = json.dumps({**PLAN, "revision": revision})
                receipt = json.dumps({**OBSERVED, "revision": revision, "activated": now - 60, "closed": now,
                                      "cases": {k: {**v, "at": now - 30} for k, v in CASES.items()}})
                output = root / "output"
                job = dict(env, GITHUB_SHA=head, REVISION=revision, RUNNER_TEMP=tmp, GITHUB_OUTPUT=str(output),
                           STAGE=PLAN["stage"], TARGET=PLAN["target"], DEPLOYMENT=PLAN["deployment"],
                           PLAN=plan, EXPECTED=hashlib.sha256(plan.encode()).hexdigest(),
                           RECOVERY="null", OBSERVATION=receipt)
                result = subprocess.run(["bash", "-ec", script], env=job, cwd=root,
                                        capture_output=True, text=True, timeout=10)
                if revision == head:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(output.read_text().strip(),
                                     "observation_sha256=" + hashlib.sha256(receipt.encode()).hexdigest())
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("qualified revision", result.stderr)
                    self.assertFalse(output.exists())
                    self.assertFalse(list(root.glob("evidence.*")))

    def test_window_includes_limits_and_requires_current_evidence(self):
        self.assertEqual(reconcile(OBSERVED)["cases"], 2)
        for overrides in (dict(stage="prod"), dict(target="desk-west"), dict(deployment="install-8"),
                          dict(now=191), dict(now=69)):
            with self.subTest(changed=overrides), self.assertRaises(ValueError):
                reconcile(OBSERVED, **overrides)

    def test_preserve_exact_public_results_including_terminal_line_breaks(self):
        plan, receipt = copy.deepcopy(PLAN), copy.deepcopy(OBSERVED)
        plan["cases"]["retry"]["result"] = "  one receipt\n"
        receipt["cases"]["retry"]["result"] = "  one receipt\n"
        self.assertEqual(reconcile(receipt, plan)["cases"], 2)
        receipt["cases"]["retry"]["result"] = "  one receipt"
        with self.assertRaisesRegex(ValueError, "User result"):
            reconcile(receipt, plan)

    def test_unknown_mismatched_or_ambiguous_evidence_blocks(self):
        for field, wrong in dict(stage="prod", target="west", revision="2" * 40, artifact="0" * 64,
                                 deployment="previous", restores="initial", operator="desk-audit", observer="",
                                 activated=True, closed=69, continuous=1, active_artifact="3" * 64,
                                 cases={}, extra="pass").items():
            with self.subTest(field=field), self.assertRaises(ValueError):
                reconcile({**OBSERVED, field: wrong})
        for key in OBSERVED:
            with self.subTest(missing=key), self.assertRaises(ValueError):
                reconcile({k: v for k, v in OBSERVED.items() if k != key})
        for bad in ({"result": "success"}, {"effects": ["issued", "issued", "cancelled"]},
                    {"at": 9}, {"at": 71}, {"at": True}, {"effects": None}):
            receipt = copy.deepcopy(OBSERVED)
            receipt["cases"]["retry"].update(bad)
            with self.subTest(case=bad), self.assertRaises(ValueError):
                reconcile(receipt)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            json.loads('{"cases":{"id": {}, "id": {}}}', object_pairs_hook=delivery.unique)

    def test_expected_cases_and_recovery_must_be_explicit(self):
        for bad in ({"cases": {}}, {"cases": {"retry": {"result": "x"}}},
                    {"window_seconds": True}, {"max_age_seconds": 0},
                    {"restores": SUBJECT["deployment"]}, {"revision": "main"}, {"artifact": "latest"}):
            with self.subTest(plan=bad), self.assertRaises(ValueError):
                reconcile(OBSERVED, {**PLAN, **bad})

    def test_verify_at_the_installed_entry_point_and_preserve_both_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = build(root, "good", "issued")
            bad = build(root, "bad", "issued\nissued\ncancelled")
            # Same visible result, same exit status and same final balance.
            first = observe(root, "new", bad)
            self.assertEqual(first["cases"]["retry"]["result"], "one receipt")
            self.assertEqual(verify(root, "new").returncode, 1)
            record = {"stage": "preprod", "target": "desk-east", "failed_deployment": first["deployment"],
                      "known_good_revision": SUBJECT["revision"], "known_good_artifact": hashlib.sha256(good).hexdigest()}
            recovery = observe(root, "restore", good, restores="new")
            self.assertIn("recovery record", verify(root, "restore").stderr)
            for field in record:
                with self.subTest(incorrect=field):
                    (root / "incident").write_text(json.dumps({**record, field: "different"}))
                    self.assertIn("recovery record", verify(root, "restore").stderr)
            (root / "incident").write_text(json.dumps(record))
            self.assertNotEqual(first["artifact"], recovery["artifact"])
            self.assertEqual(verify(root, "restore").returncode, 0)
            self.assertEqual(verify(root, "new").returncode, 1)
            self.assertIn("Different qualified", verify(root, "restore", revision="c" * 40).stderr)
            self.assertIn("approved digest", verify(root, "restore", "0" * 64).stderr)


def build(root, name, history):
    src = root / name
    src.mkdir()
    (src / "__main__.py").write_text(
        "from pathlib import Path\nimport sys\n"
        "if sys.argv[1] == 'retry':\n"
        f"    with Path('ledger').open('a') as out: out.write({history!r} + '\\n')\n"
        "    print('one receipt')\n"
        "else:\n    print('refused')\n"
    )
    bundle = root / (name + ".pyz")
    zipapp.create_archive(src, bundle)
    return bundle.read_bytes()


def observe(root, name, artifact, restores=None):
    run = root / name
    run.mkdir()
    subject = {**SUBJECT, "deployment": name, "restores": restores, "artifact": hashlib.sha256(artifact).hexdigest()}
    plan = {**PLAN, **subject, "window_seconds": 1}
    frozen = json.dumps(plan).encode()
    (run / "plan").write_bytes(frozen)
    (run / "pin").write_text(hashlib.sha256(frozen).hexdigest())
    installed = root / "installed.pyz"
    installed.write_bytes(artifact)
    started = int(time.time())
    cases = {}
    for key in CASES:
        desk = run / key
        desk.mkdir()
        ledger = desk / "ledger"
        ledger.write_text("")
        invoked = subprocess.run([sys.executable, "-IB", str(installed), key], cwd=desk, capture_output=True,
                                 text=True, timeout=10, check=True)
        cases[key] = dict(at=int(time.time()), result=invoked.stdout.removesuffix("\n"),
                          effects=ledger.read_text().splitlines())
    time.sleep(1)
    receipt = {**OBSERVED, **subject, "activated": started, "closed": int(time.time()), "cases": cases,
               "active_artifact": hashlib.sha256(installed.read_bytes()).hexdigest()}
    (run / "observed").write_text(json.dumps(receipt))
    return receipt


def verify(root, name, pin=None, revision=SUBJECT["revision"]):
    run = root / name
    history = ["--recovery", "../incident"] if name == "restore" and (root / "incident").exists() else []
    return subprocess.run([sys.executable, "-IB", delivery.__file__, "plan", "observed", *history, "--stage", "preprod",
                           "--target", "desk-east", "--deployment", name,
                           "--revision", revision, "--plan-sha256", pin or (run / "pin").read_text()],
                          cwd=run, timeout=10, text=True, capture_output=True)
