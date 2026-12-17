"""Unit tests for .github/scripts/check_docs.py."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPT_PATH = Path(__file__).resolve().with_name("check_docs.py")
_SPEC = importlib.util.spec_from_file_location("check_docs", _SCRIPT_PATH)
if _SPEC is None or _SPEC.loader is None:
    raise RuntimeError(f"Unable to load check_docs module from {_SCRIPT_PATH}")
check_docs = importlib.util.module_from_spec(_SPEC)
sys.modules["check_docs"] = check_docs
_SPEC.loader.exec_module(check_docs)


def _scaffold_repo(root: Path) -> None:
    (root / "TASTE.md").write_text("# Taste\n", encoding="utf-8")
    (root / "WHITEPAPER.md").write_text("# Whitepaper\n", encoding="utf-8")
    (root / "PRINCIPLES.md").write_text("# Principles\n", encoding="utf-8")
    (root / "docs" / "architecture").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "README.md").write_text(
        "# Overview\n\nClean wiki: [System](architecture/system.md) · "
        "[Glossary](architecture/glossary.md).\n",
        encoding="utf-8",
    )
    (root / "docs" / "architecture" / "system.md").write_text(
        "# System Architecture\n\n"
        "## 1. Open-Core & Ports\n\n"
        "## 4. Open-Core Boundary & One Swappable Infrastructure Ports\n\n"
        "| Port Boundary | Contract |\n|---|---|\n"
        "| **`GitProvider`** | Git ODB |\n",
        encoding="utf-8",
    )
    (root / "docs" / "architecture" / "glossary.md").write_text(
        "# Glossary\n\nNever use `org_id` or `tenant_id`.\n",
        encoding="utf-8",
    )


class CheckDocsTests(unittest.TestCase):
    def test_clean_wiki_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "docs" / "rfcs").mkdir(parents=True)
            (root / "README.md").write_text(
                "# Demo\n\nSee [Home](docs/README.md#overview), "
                "[Ports](docs/architecture/system.md#1-open-core--ports), "
                "and `BoundedList[T](items, omitted)`.\n",
                encoding="utf-8",
            )
            (root / "docs" / "rfcs" / "01-demo.md").write_text(
                "# RFC 01: Demo\n\n- **Status:** Proposed\n",
                encoding="utf-8",
            )
            self.assertEqual(check_docs.check_repository_docs(root), [])

    def test_rejects_broken_link_and_anchor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "README.md").write_text(
                "[Missing](docs/missing.md)\n"
                "[BadAnchor](docs/ok.md#nope)\n"
                "[`backticked.md`](docs/ok.md#also-nope)\n",
                encoding="utf-8",
            )
            (root / "docs" / "ok.md").write_text("# Real Heading\n", encoding="utf-8")
            (root / "docs" / "README.md").write_text(
                "# Overview\n\n[System](architecture/system.md) · "
                "[Glossary](architecture/glossary.md) · [Ok](ok.md)\n",
                encoding="utf-8",
            )
            issues = check_docs.check_repository_docs(root)
            self.assertEqual(len(issues), 3)
            self.assertTrue(any("broken link target" in i for i in issues))
            self.assertTrue(any("#nope" in i for i in issues))
            self.assertTrue(any("#also-nope" in i for i in issues))

    def test_rejects_banned_scaffold_and_vertical_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "docs" / "a.md").write_text(
                "See Wave 3, ADR-49, REQ-CW1-01, and brokerage.\n",
                encoding="utf-8",
            )
            (root / "docs" / "README.md").write_text(
                "# Overview\n\n[System](architecture/system.md) · "
                "[Glossary](architecture/glossary.md) · [A](a.md)\n",
                encoding="utf-8",
            )
            issues = check_docs.check_repository_docs(root)
            self.assertGreaterEqual(len(issues), 4)

    def test_rejects_non_proposed_rfc_and_enforces_content_checks_on_rfcs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "docs" / "rfcs").mkdir(parents=True)
            (root / "docs" / "rfcs" / "01-done.md").write_text(
                "# RFC 01\n\n- **Status:** Merged\n",
                encoding="utf-8",
            )
            (root / "docs" / "rfcs" / "Bad_Name.md").write_text(
                "# Bad Name\n\n- **Status:** Proposed\n",
                encoding="utf-8",
            )
            (root / "docs" / "rfcs" / "02-drift.md").write_text(
                "# RFC 02\n\n- **Status:** Proposed\n\n"
                "Uses `tenant_id`, Cloudflare, and HarnessProvider.\n",
                encoding="utf-8",
            )
            (root / "docs" / "engineering" / "rfcs").mkdir(parents=True)
            (root / "docs" / "engineering" / "rfcs" / "zombie.md").write_text(
                "# Zombie\n\n- **Status:** Proposed\n",
                encoding="utf-8",
            )
            issues = check_docs.check_repository_docs(root)
            self.assertEqual(len(issues), 6)
            self.assertTrue(any("Status:** Proposed" in i for i in issues))
            self.assertTrue(any("kebab-case" in i for i in issues))
            self.assertTrue(any("docs/engineering/rfcs/zombie.md: orphan" in i for i in issues))
            self.assertTrue(any("02-drift.md" in i and "`tenant_id`" in i for i in issues))
            self.assertTrue(any("02-drift.md" in i and "Cloudflare" in i for i in issues))
            self.assertTrue(any("02-drift.md" in i and "HarnessProvider" in i for i in issues))

    def test_rejects_forbidden_drift_fk_outside_glossary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "docs" / "bad.md").write_text(
                "# Bad\n\nStore `tenant_id`, `work_item_id`, `decision_id`, "
                "`task_id`, `session_id`, `is_oci`, Merge Gate, and workspace.git.\n",
                encoding="utf-8",
            )
            (root / "docs" / "README.md").write_text(
                "# Overview\n\n[System](architecture/system.md) · "
                "[Glossary](architecture/glossary.md) · [Bad](bad.md)\n",
                encoding="utf-8",
            )
            issues = check_docs.check_repository_docs(root)
            self.assertEqual(len(issues), 8)
            self.assertTrue(any("`tenant_id`" in i for i in issues))
            self.assertTrue(any("`work_item_id`" in i for i in issues))
            self.assertTrue(any("`decision_id`" in i for i in issues))
            self.assertTrue(any("`task_id`" in i for i in issues))
            self.assertTrue(any("`session_id`" in i for i in issues))
            self.assertTrue(any("`is_oci`" in i for i in issues))
            self.assertTrue(any("Merge Gate" in i for i in issues))
            self.assertTrue(any("workspace.git" in i for i in issues))

    def test_checks_storage_table_count_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "docs" / "platform").mkdir(parents=True)
            (root / "docs" / "README.md").write_text(
                "# Overview\n\n[System](architecture/system.md) · "
                "[Glossary](architecture/glossary.md) · "
                "[Storage](platform/storage.md)\n",
                encoding="utf-8",
            )
            (root / "docs" / "platform" / "storage.md").write_text(
                "# Storage\n\n"
                "## 3. Canonical Relational Schema (3 Tables)\n\n"
                "### 3.1 Global (`1`)\n"
                "| **`users`** | `user_id` |\n\n"
                "### 3.2 Scoped (`1`)\n"
                "| **`users`** | `user_id` |\n",
                encoding="utf-8",
            )
            issues = check_docs.check_repository_docs(root)
            self.assertEqual(len(issues), 3)
            self.assertTrue(any("subsection table counts" in i for i in issues))
            self.assertTrue(any("actual schema table row count" in i for i in issues))
            self.assertTrue(any("duplicate schema table entry" in i for i in issues))

    def test_storage_table_parity_fails_closed_when_heading_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "docs" / "platform").mkdir(parents=True)
            (root / "docs" / "README.md").write_text(
                "# Overview\n\n[System](architecture/system.md) · "
                "[Glossary](architecture/glossary.md) · "
                "[Storage](platform/storage.md)\n",
                encoding="utf-8",
            )
            (root / "docs" / "platform" / "storage.md").write_text(
                "# Storage\n\n## 3. Renamed Heading Without Count\n",
                encoding="utf-8",
            )
            issues = check_docs.check_repository_docs(root)
            self.assertEqual(len(issues), 1)
            self.assertIn("missing required", issues[0])

    def test_rejects_orphan_docs_not_linked_from_wiki_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "docs" / "orphan.md").write_text("# Orphan\n", encoding="utf-8")
            issues = check_docs.check_repository_docs(root)
            self.assertEqual(len(issues), 1)
            self.assertIn("docs/orphan.md: orphan documentation file", issues[0])

    def test_fails_when_required_canonical_docs_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "docs" / "README.md").write_text(
                "# Overview\n\n[System](architecture/system.md)\n",
                encoding="utf-8",
            )
            (root / "WHITEPAPER.md").unlink()
            (root / "PRINCIPLES.md").unlink()
            (root / "docs" / "architecture" / "glossary.md").unlink()
            issues = check_docs.check_repository_docs(root)
            self.assertEqual(len(issues), 3)
            self.assertTrue(any("WHITEPAPER.md" in i for i in issues))
            self.assertTrue(any("PRINCIPLES.md" in i for i in issues))
            self.assertTrue(any("glossary.md" in i for i in issues))

    def test_checks_scoped_nested_agents_docs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "src").mkdir(parents=True, exist_ok=True)
            (root / "apps" / "client").mkdir(parents=True, exist_ok=True)
            (root / "src" / "AGENTS.md").write_text(
                "# Python\n\nSee [Missing](../missing.md) and Wave 1.\n",
                encoding="utf-8",
            )
            (root / "apps" / "client" / "AGENTS.md").write_text(
                "# TypeScript\n\nSee [Principles](../../PRINCIPLES.md) and ADR-12.\n",
                encoding="utf-8",
            )
            issues = check_docs.check_repository_docs(root)
            self.assertEqual(len(issues), 3)
            self.assertTrue(any("src/AGENTS.md" in i and "broken link" in i for i in issues))
            self.assertTrue(any("src/AGENTS.md" in i and "milestone-wave" in i for i in issues))
            self.assertTrue(
                any("apps/client/AGENTS.md" in i and "chronological-adr" in i for i in issues)
            )

    def test_rejects_cloud_vendor_names_across_all_core_docs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "docs" / "reference").mkdir(parents=True, exist_ok=True)
            (root / "docs" / "reference" / "deployment.md").write_text(
                "# Deployment\n\nCloudflare Durable Objects hosted target.\n",
                encoding="utf-8",
            )
            (root / "docs" / "README.md").write_text(
                "# Overview\n\n[System](architecture/system.md) · "
                "[Glossary](architecture/glossary.md) · "
                "[Deploy](reference/deployment.md)\n",
                encoding="utf-8",
            )
            issues = check_docs.check_repository_docs(root)
            self.assertEqual(len(issues), 2)
            self.assertTrue(all("cloud vendor name" in i for i in issues))

    def test_checks_port_table_parity_and_stale_port_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "docs" / "architecture" / "system.md").write_text(
                "# System Architecture\n\n"
                "## 4. Open-Core Boundary & Two Swappable Infrastructure Ports\n\n"
                "| Port Boundary | Contract |\n|---|---|\n"
                "| **`GitProvider`** | Git ODB |\n"
                "| **`GitProvider`** | Duplicate |\n"
                "| **`BlobStore`** | Objects |\n",
                encoding="utf-8",
            )
            issues = check_docs.check_repository_docs(root)
            self.assertTrue(
                any("actual Swappable Infrastructure Port row count (3)" in i for i in issues)
            )
            self.assertTrue(
                any("duplicate Infrastructure Port entry 'GitProvider'" in i for i in issues)
            )

            (root / "docs" / "architecture" / "system.md").write_text(
                "# System Architecture\n\n"
                "See AuthProvider, HarnessProvider, StateStore, EventBus, and 8 Swappable Ports.\n\n"
                "## 4. Open-Core Boundary & One Swappable Infrastructure Ports\n\n"
                "| **`GitProvider`** | Git ODB |\n",
                encoding="utf-8",
            )
            issues = check_docs.check_repository_docs(root)
            self.assertEqual(len(issues), 5)
            self.assertTrue(any("AuthProvider" in i for i in issues))
            self.assertTrue(any("HarnessProvider" in i for i in issues))
            self.assertTrue(any("StateStore" in i for i in issues))
            self.assertTrue(any("EventBus" in i for i in issues))
            self.assertTrue(any("8 Swappable Ports" in i for i in issues))

    def test_rejects_stale_sql_and_commercial_drift_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "docs" / "drift.md").write_text(
                "# Drift\n\n"
                "Use now() - interval '60 seconds' in tenant-editable plan-configurable "
                "sourdough dev nodes.\n",
                encoding="utf-8",
            )
            (root / "docs" / "README.md").write_text(
                "# Overview\n\n[System](architecture/system.md) · "
                "[Glossary](architecture/glossary.md) · [Drift](drift.md)\n",
                encoding="utf-8",
            )
            issues = check_docs.check_repository_docs(root)
            self.assertEqual(len(issues), 4)
            self.assertTrue(any("interval '60 seconds'" in i for i in issues))
            self.assertTrue(any("tenant-editable" in i for i in issues))
            self.assertTrue(any("plan-configurable" in i for i in issues))
            self.assertTrue(any("sourdough dev" in i for i in issues))

    def test_port_table_parity_fails_closed_when_heading_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "docs" / "architecture" / "system.md").write_text(
                "# System Architecture\n\n## 4. Renamed Heading Without Count\n",
                encoding="utf-8",
            )
            issues = check_docs.check_repository_docs(root)
            self.assertEqual(len(issues), 1)
            self.assertIn("missing required", issues[0])

            (root / "docs" / "architecture" / "system.md").write_text(
                "# System Architecture\n\n## 1. No Section Four At All\n",
                encoding="utf-8",
            )
            issues = check_docs.check_repository_docs(root)
            self.assertEqual(len(issues), 1)
            self.assertIn("missing required", issues[0])

    def test_rejects_transient_beta_and_preview_dist_tags_in_evergreen_docs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scaffold_repo(root)
            (root / "docs" / "reference").mkdir(parents=True, exist_ok=True)
            (root / "docs" / "evergreen.md").write_text(
                "# Evergreen\n\n"
                "Valid ISO timestamp: updated_at: 2026-12-10T00:00:00Z\n"
                'Invalid pins: betas=["compact-2026-01-12"], compact_20260112, '
                "client.beta.messages.stream, @example/sandbox@next.\n",
                encoding="utf-8",
            )
            (root / "docs" / "README.md").write_text(
                "# Overview\n\n[System](architecture/system.md) · "
                "[Glossary](architecture/glossary.md) · "
                "[Evergreen](evergreen.md)\n",
                encoding="utf-8",
            )
            issues = check_docs.check_repository_docs(root)
            self.assertEqual(len(issues), 5)
            self.assertTrue(any("betas=[" in i for i in issues))
            self.assertTrue(any("compact-2026-01-12" in i for i in issues))
            self.assertTrue(any("compact_20260112" in i for i in issues))
            self.assertTrue(any(".beta.messages" in i for i in issues))
            self.assertTrue(any("@example/sandbox@next" in i for i in issues))


if __name__ == "__main__":
    unittest.main()
