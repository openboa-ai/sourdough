"""Unit tests for .github/scripts/check_pr_budget.py."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import check_pr_budget as cpb


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


class TestCheckPrBudget(unittest.TestCase):
    def test_small_slice_passes_and_excludes_lockfiles_and_deletions(self) -> None:
        entries = [
            (400, "src/core/engine.py"),
            (800, "tests/unit/test_engine.py"),
            (9000, "package-lock.json"),
            (4000, "src/api/schema.d.ts"),
            (0, "src/legacy/deleted.py"),
        ]
        self.assertEqual(cpb.check_budget(entries), [])

    def test_oversized_prod_lines_total_lines_and_file_count_fail(self) -> None:
        self.assertTrue(cpb.check_budget([(1001, "src/a.py")]))
        self.assertTrue(cpb.check_budget([(2501, "tests/test_big.py")]))
        many_files = [(10, f"src/m{i}.py") for i in range(26)]
        self.assertTrue(cpb.check_budget(many_files))

    def test_maintainer_label_waives_budget_cleanly(self) -> None:
        self.assertEqual(cpb.check_budget([(2500, "src/a.py")], allow_large_batch=True), [])

    def test_swift_ts_go_and_rust_test_files_not_counted_as_prod_code(self) -> None:
        entries = [
            (1200, "Tests/AppTests/CoreTests.swift"),
            (1100, "apps/client/src/App.test.tsx"),
            (1100, "pkg/engine/engine_test.go"),
            (1100, "crates/core/src/parser_test.rs"),
        ]
        # Total is > 2500 across all four, so verify each language individually passes prod cap
        for entry in entries:
            self.assertEqual(cpb.check_budget([entry]), [])

    def test_gitattributes_binary_override_cannot_bypass_budget(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.com")
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "init")
            base = _git(repo, "rev-parse", "HEAD")

            (repo / ".gitattributes").write_text("*.py binary\n", encoding="utf-8")
            (repo / "src").mkdir()
            (repo / "src" / "huge.py").write_text("x = 1\n" * 1050, encoding="utf-8")
            _git(repo, "add", ".gitattributes", "src/huge.py")
            _git(repo, "commit", "-m", "feat: attempt binary attribute bypass")
            head = _git(repo, "rev-parse", "HEAD")

            entries = cpb.parse_numstat(repo, base=base, head=head, staged=False)
            self.assertIn((1050, "src/huge.py"), entries)
            self.assertTrue(cpb.check_budget(entries))

    def test_pr_event_contract_enforces_non_placeholder_body_and_exempts_dependabot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "event.json"
            p.write_text(json.dumps({"pull_request": {"body": "", "labels": [], "user": {"login": "alice"}}}), encoding="utf-8")
            allow, errs = cpb.check_pr_event_contract(p)
            self.assertFalse(allow)
            self.assertEqual(len(errs), 1)

            p.write_text(
                json.dumps({
                    "pull_request": {
                        "body": f"- **Summary:** {cpb.PLACEHOLDER_SUBSTRINGS[0]}",
                        "labels": [{"name": "allow-large-batch"}],
                        "user": {"login": "alice"},
                    }
                }),
                encoding="utf-8",
            )
            allow, errs = cpb.check_pr_event_contract(p)
            self.assertTrue(allow)
            self.assertEqual(len(errs), 1)

            p.write_text(
                json.dumps({"pull_request": {"body": "", "labels": [], "user": {"login": "dependabot[bot]"}}}),
                encoding="utf-8",
            )
            allow, errs = cpb.check_pr_event_contract(p)
            self.assertFalse(allow)
            self.assertEqual(errs, [])

    def test_binary_blob_excluded_even_when_gitattributes_forces_text_diff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.com")
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "init")
            base = _git(repo, "rev-parse", "HEAD")

            # Simulate CI forcing '* diff' in .git/info/attributes
            info_dir = repo / ".git" / "info"
            info_dir.mkdir(parents=True, exist_ok=True)
            (info_dir / "attributes").write_text("* diff\n", encoding="utf-8")

            (repo / "asset.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00" + b"a\n" * 3000)
            (repo / "src").mkdir()
            (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", "asset.png", "src/app.py")
            _git(repo, "commit", "-m", "feat: add binary and small module")
            head = _git(repo, "rev-parse", "HEAD")

            entries = cpb.parse_numstat(repo, base=base, head=head, staged=False)
            self.assertEqual(entries, [(1, "src/app.py")])
            self.assertEqual(cpb.check_budget(entries), [])

    def test_staged_mode_works_locally(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.com")
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "init")

            (repo / "src").mkdir()
            (repo / "src" / "ok.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
            _git(repo, "add", "src/ok.py")
            entries = cpb.parse_numstat(repo, base="HEAD", head=None, staged=True)
            self.assertEqual(entries, [(2, "src/ok.py")])


if __name__ == "__main__":
    unittest.main()
