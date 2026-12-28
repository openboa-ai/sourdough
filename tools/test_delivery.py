"""Check release, staged and starter example behavior in consumer repositories."""

from __future__ import annotations

import subprocess
import sys
import unittest

import test_design as fixture

EXAMPLE = fixture.CHECKER.parents[1] / "templates/design/example"
LABELS = r'''import sys

labels = {}
for number, line in enumerate(sys.stdin.buffer, 1):
    code = line.removesuffix(b"\n")
    if not code.isalnum() or len(code) > 8:
        print(f"invalid line {number}", file=sys.stderr)
        sys.exit(2)
    labels[code] = None

for code in labels:
    sys.stdout.buffer.write(code + b"\n")
'''


class DeliveryTests(unittest.TestCase):
    """Run the public CLI against three different sources of candidate files."""

    def setUp(self) -> None:
        self.repo = fixture.DesignTests()
        self.addCleanup(self.repo.doCleanups)
        self.repo.setUp()

    def verify(self, *args: str, rejection: str | None = None) -> str:
        result = subprocess.run(
            [sys.executable, "-I", str(fixture.CHECKER), *args],
            cwd=self.repo.root,
            env=self.repo.environment,
            capture_output=True,
            text=True,
            timeout=30,
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0 if rejection is None else 1, output)
        if rejection is not None:
            self.assertIn(rejection, output)
        return output

    def test_clean_release_replays_active_cases_and_does_not_dirty_checkout(self) -> None:
        self.repo.plan()
        self.repo.activate()
        self.assertIn("test_retry", self.verify("--release"))
        self.assertEqual(self.repo.git("status", "--porcelain"), "")
        self.repo.commit({fixture.PRODUCT: None})
        self.verify("--release", rejection="test_happy")

    def test_release_rejects_plans_without_an_active_contract(self) -> None:
        self.repo.plan()
        self.verify("--release", rejection="No active design")

    def test_release_checks_unchanged_product_files_too(self) -> None:
        self.repo.commit({"assets/defaults.json": "{}\n"})
        self.repo.plan()
        self.repo.activate()
        self.verify("--release", rejection="assets/defaults.json")

    def test_release_rejects_untracked_and_tracked_dirt(self) -> None:
        self.repo.plan()
        self.repo.activate()
        stray = self.repo.root / "notes.txt"
        stray.write_text("local notes\n", encoding="utf-8")
        self.verify("--release", rejection="clean checkout")
        stray.unlink()
        (self.repo.root / fixture.PRODUCT).write_text(fixture.DUPLICATES, encoding="utf-8")
        self.verify("--release", rejection="clean checkout")

    def test_committed_check_cannot_report_success_for_unsubmitted_work(self):
        self.repo.plan()
        self.verify("--base", "HEAD")
        path = self.repo.root / fixture.PRODUCT
        path.parent.mkdir(parents=True)
        path.write_text(fixture.DUPLICATES)
        self.verify("--base", "HEAD", rejection="clean tree")
        self.repo.git("add", fixture.PRODUCT)
        self.verify("--base", "HEAD", rejection="--staged")

    def test_staged_result_tracks_the_index_in_both_directions(self) -> None:
        self.repo.plan()
        (self.repo.root / fixture.SPEC).write_text(fixture.ACTIVE, encoding="utf-8")
        source = self.repo.root / fixture.PRODUCT
        source.parent.mkdir()
        source.write_text(fixture.DUPLICATES, encoding="utf-8")
        self.repo.git("add", fixture.SPEC, fixture.PRODUCT)
        source.write_text(fixture.IMPLEMENTATION, encoding="utf-8")
        self.verify("--base", "HEAD", "--staged", rejection="FAIL: test_retry")
        self.repo.git("add", fixture.PRODUCT)
        source.write_text(fixture.DUPLICATES, encoding="utf-8")
        index = self.repo.git("write-tree")
        self.assertIn("test_retry", self.verify("--base", "HEAD", "--staged"))
        self.assertEqual(self.repo.git("write-tree"), index)
        self.assertEqual(source.read_text(encoding="utf-8"), fixture.DUPLICATES)

    def test_starter_example_preserves_first_seen_order_in_the_consumer(self) -> None:
        spec = "docs/changes/labels/spec.md"
        suite = "docs/changes/labels/test_example.py"
        plan = (EXAMPLE / "spec.md").read_text(encoding="utf-8").replace(
            "**Status** Draft", "**Status** Accepted").replace("Pending owner review", "Fixture R1")
        checks = (EXAMPLE / "test_example.py").read_text(encoding="utf-8")
        base = self.repo.commit({spec: plan, suite: checks})
        self.assertIn("FAIL: test_first_seen", self.verify("--base", self.repo.initial))
        active = plan.replace('state = "planned"', 'state = "active"', 1)
        sorted_labels = LABELS.replace("in labels:", "in sorted(labels):")
        self.repo.commit({spec: active, "src/labels.py": sorted_labels})
        self.verify("--base", base, rejection="FAIL: test_first_seen")
        self.repo.commit({"src/labels.py": LABELS})
        self.assertIn("test_retry_batch", self.verify("--base", base))
        self.verify("--release")

    def test_future_plan_cannot_block_an_unchanged_active_release(self):
        self.repo.plan()
        self.repo.activate()
        self.repo.commit({
            fixture.SPEC.replace("import-items", "future"): fixture.PLANNED,
            fixture.CASES.replace("import-items", "future"):
                fixture.ACCEPTANCE.replace('), ["a"])', '), ["A"])'),
        })
        self.verify("--release")
