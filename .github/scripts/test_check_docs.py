"""Unit tests for .github/scripts/check_docs.py."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPT_PATH = Path(__file__).resolve().with_name("check_docs.py")
_SPEC = importlib.util.spec_from_file_location("check_docs", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
check_docs = importlib.util.module_from_spec(_SPEC)
sys.modules["check_docs"] = check_docs
_SPEC.loader.exec_module(check_docs)


def _scaffold_repo(root: Path) -> None:
    (root / "TASTE.md").write_text("# Taste\n", encoding="utf-8")
    (root / "WHITEPAPER.md").write_text("# Whitepaper\n", encoding="utf-8")
    (root / "PRINCIPLES.md").write_text("# Principles\n", encoding="utf-8")
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "README.md").write_text("# Overview\n\nClean wiki.\n", encoding="utf-8")


class CheckDocsTests(unittest.TestCase):
    def test_clean_wiki_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "docs" / "engineering" / "rfcs").mkdir(parents=True)
            (root / "README.md").write_text(
                "# Demo\n\nSee [Home](docs/README.md#overview) and `BoundedList[T](items, omitted)`.\n",
                encoding="utf-8",
            )
            (root / "docs" / "engineering" / "rfcs" / "01-demo.md").write_text(
                "# RFC 01: Demo\n\n- **Status:** Proposed\n", encoding="utf-8"
            )
            self.assertEqual(check_docs.check_repository_docs(root), [])

    def test_rejects_broken_link_and_anchor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "README.md").write_text(
                "[Missing](docs/missing.md)\n[BadAnchor](docs/ok.md#nope)\n", encoding="utf-8"
            )
            (root / "docs" / "ok.md").write_text("# Real Heading\n", encoding="utf-8")
            issues = check_docs.check_repository_docs(root)
            self.assertEqual(len(issues), 2)
            self.assertTrue(any("broken link target" in i for i in issues))
            self.assertTrue(any("broken anchor" in i for i in issues))

    def test_rejects_banned_scaffold_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "docs" / "a.md").write_text("See Wave 3 and ADR-49 and REQ-CW1-01.\n", encoding="utf-8")
            issues = check_docs.check_repository_docs(root)
            self.assertGreaterEqual(len(issues), 3)

    def test_rejects_non_proposed_rfc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "docs" / "engineering" / "rfcs").mkdir(parents=True)
            (root / "docs" / "engineering" / "rfcs" / "01-done.md").write_text(
                "# RFC 01\n\n- **Status:** Merged\n", encoding="utf-8"
            )
            issues = check_docs.check_repository_docs(root)
            self.assertEqual(len(issues), 1)
            self.assertIn("Status:** Proposed", issues[0])

    def test_fails_when_required_canonical_docs_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "WHITEPAPER.md").unlink()
            (root / "PRINCIPLES.md").unlink()
            issues = check_docs.check_repository_docs(root)
            self.assertEqual(len(issues), 2)
            self.assertTrue(any("WHITEPAPER.md" in i for i in issues))
            self.assertTrue(any("PRINCIPLES.md" in i for i in issues))

    def test_checks_scoped_nested_agents_docs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "src").mkdir(parents=True, exist_ok=True)
            (root / "apps" / "client").mkdir(parents=True, exist_ok=True)
            (root / "src" / "AGENTS.md").write_text(
                "# Python\n\nSee [Missing](../missing.md) and Wave 1.\n", encoding="utf-8"
            )
            (root / "apps" / "client" / "AGENTS.md").write_text(
                "# TypeScript\n\nSee [Principles](../../PRINCIPLES.md) and ADR-12.\n", encoding="utf-8"
            )
            issues = check_docs.check_repository_docs(root)
            self.assertEqual(len(issues), 3)
            self.assertTrue(any("src/AGENTS.md" in i and "broken link" in i for i in issues))
            self.assertTrue(any("src/AGENTS.md" in i and "milestone-wave" in i for i in issues))
            self.assertTrue(any("apps/client/AGENTS.md" in i and "chronological-adr" in i for i in issues))


if __name__ == "__main__":
    unittest.main()
