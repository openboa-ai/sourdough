"""Exercise a durable local follow-up with replay, restarts and withdrawn decisions."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import resume

TASK = dict(repo="demo/catalog", pr=8, base="a" * 40, head="b" * 40)
REVIEW = dict(TASK, seq=1, state="REQUEST_REVIEW", blockers=[], phase=None)


class ResumeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ledger = Path(tmp.name) / "work.sqlite"
        with closing(sqlite3.connect(self.ledger)) as db:
            resume.advance(db, TASK, register=True)

    def call(self, event=None, *, subject=TASK, ack=None):
        with closing(sqlite3.connect(self.ledger)) as db:
            return resume.advance(db, subject, event, ack)

    def test_receipt_cannot_recreate_a_lost_acknowledgement(self):
        first = self.call(REVIEW)
        self.call(ack=first["key"])
        with closing(sqlite3.connect(self.ledger)) as db:
            with self.assertRaisesRegex(ValueError, "Already registered"):
                resume.advance(db, TASK, register=True)
            self.assertEqual(resume.advance(db, TASK)["state"], "idle")
            other = dict(TASK, pr=9)
            with self.assertRaisesRegex(ValueError, "Missing PR record"):
                resume.advance(db, other, dict(REVIEW, pr=9))
            with db:
                db.execute("DELETE FROM cursor")
        with self.assertRaisesRegex(ValueError, "Missing PR record"):
            self.call(dict(REVIEW, seq=2))
        self.ledger.unlink()
        args = [sys.executable, "-IB", resume.__file__, "--ledger", str(self.ledger)]
        for name, value in TASK.items():
            args.extend(["--" + name, str(value)])
        for mode in (["--receive"], ["--pending"], ["--ack", first["key"]]):
            result = subprocess.run(args + mode, input=json.dumps(dict(REVIEW, seq=2)),
                                    text=True, capture_output=True, timeout=15)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Hold follow-up", result.stderr)
            self.assertFalse(self.ledger.exists())

    def test_parallel_delivery_restart_and_acknowledgement(self):
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(self.call, [REVIEW] * 8))
        self.assertEqual(sum(r["state"] == "pending" for r in results), 1)
        recovered = self.call()
        self.assertEqual(recovered["action"], "prepare_review")
        self.assertIn(recovered, results)
        self.assertEqual(self.call(dict(REVIEW, seq=2))["state"], "unchanged")
        self.assertEqual(self.call()["key"], recovered["key"])
        self.call(ack=recovered["key"])
        self.call(dict(REVIEW, seq=3))
        self.assertEqual(self.call()["state"], "idle")
        with self.assertRaises(ValueError):
            self.call(ack=recovered["key"])

    def test_withdrawn_approval_and_retargeting_fence_old_completions(self):
        original = self.call(dict(REVIEW, state="DISPATCH"))
        self.assertEqual(original["action"], "recheck_authority")
        self.call(dict(REVIEW, state="WAIT_OWNER", blockers=["approval"], seq=2))
        self.assertEqual(self.call(REVIEW)["state"], "ignored")
        self.assertEqual(self.call()["state"], "held")
        new = self.call(dict(REVIEW, state="DISPATCH", seq=3))
        self.assertNotEqual(new["key"], original["key"])
        for seq, field in enumerate(("head", "base"), 4):
            changed = dict(TASK, **{field: "f" * 40})
            self.call(dict(REVIEW, **changed, seq=seq), subject=changed)
            with self.assertRaises(ValueError):
                self.call(ack=new["key"])
            self.assertEqual(self.call(subject=changed)["action"], "prepare_review")

    def test_changed_findings_reopen_after_acknowledgement(self):
        findings = dict(REVIEW, state="ACTION_REQUIRED", blockers=["case A", "case B"])
        first = self.call(findings)
        self.call(ack=first["key"])
        repeated = dict(findings, seq=2, blockers=["case B", "case A"])
        self.assertEqual(self.call(repeated)["state"], "unchanged")
        self.assertEqual(self.call()["state"], "idle")
        second = self.call(dict(findings, seq=3, blockers=["case C"]))
        self.assertEqual(second["state"], "pending")
        self.assertNotEqual(second["key"], first["key"])
        with self.assertRaises(ValueError):
            self.call(ack=first["key"])

    def test_unknown_ambiguous_and_blocked_states(self):
        self.call(REVIEW)
        for diff in (dict(repo="demo/other"), dict(pr=True), dict(pr=9), dict(head="x"),
                     dict(seq=1, state="OBSERVE"), dict(seq=-1), dict(seq=True), dict(state="SEND"),
                     dict(blockers=["checks"]), dict(payload="raw"), dict(blockers=None)):
            with self.subTest(diff=diff), self.assertRaises(ValueError):
                self.call({**REVIEW, **diff})
        self.assertEqual(self.call()["seq"], 1)
        hold = self.call(dict(REVIEW, seq=2, phase="UNKNOWN"))
        self.assertEqual(hold, {"state": "held", "seq": 2, "next": "reconcile"})
        self.assertEqual(self.call(), hold)
        self.assertEqual(self.call(dict(REVIEW, seq=3, state="ACTION_REQUIRED",
                                        blockers=["tests"]))["action"], "inspect_findings")
        main = dict(REVIEW, seq=4, state="CONFIRM_TREE", phase="WAIT_MAIN")
        self.assertEqual(self.call(main)["action"], "verify_destination")
