"""Unit tests for .github/scripts/check_pr_budget.py."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import check_pr_budget as cpb
from test_conventions import pull_request

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8").split("```markdown\n")[1].split("```")[0]
SUBJECT = cpb.read_fields(EXAMPLE)["Revision"]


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

    def test_real_template_and_reviewable_example(self):
        template = (ROOT / ".github/PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")
        self.assertEqual(cpb.body_errors(EXAMPLE, 3), [])
        self.assertTrue(cpb.body_errors(template, 1))
        self.assertTrue(cpb.body_errors(f"<!--{EXAMPLE}-->", 1))
        self.assertTrue(cpb.body_errors(f"```md\n{EXAMPLE}```", 1))
        self.assertTrue(cpb.body_errors(EXAMPLE + "\n- Tier: 1", 1))
        for line in EXAMPLE.splitlines():
            if line.startswith("- "):
                with self.subTest(missing=line):
                    self.assertTrue(cpb.body_errors(EXAMPLE.replace(line, ""), 3))

    def test_micro_changes_and_observed_evidence(self):
        body = EXAMPLE.replace("Tier: 3", "Tier: 1")
        body = "\n".join(line for line in body.splitlines() if not line.startswith("- Alternative:"))
        self.assertEqual(cpb.body_errors(body, 1), [])
        self.assertTrue(cpb.body_errors(body, 2))
        self.assertTrue(cpb.body_errors(body.replace("Tier: 1", "Tier: 2"), 2))
        for value in ("tests passed", "`git`", "`true`", "`echo passed`", "`TODO`", "`python 'x`"):
            self.assertFalse(cpb.valid_command(value))
        for value in ("OK", "exit 0", "exit 0, tests passed", "exit 999, 4 cases"):
            self.assertFalse(cpb.valid_observation(value))
        self.assertTrue(cpb.valid_observation("exit 1, 중복 입력 2개를 거부함"))
        self.assertTrue(cpb.valid_observation("exit 0, 5 passed"))

    def test_tier_boundaries_and_sensitive_paths(self):
        self.assertEqual(cpb.minimum_tier({"src/bug.py": 5, "docs/README.md": 1, "test.py": 74}), 1)
        for changes in [{"a": 81}, dict.fromkeys("abcd", 1), {"asset.png": None}]:
            self.assertEqual(cpb.minimum_tier(changes), 2)
        self.assertEqual(cpb.minimum_tier({"docs/changes/import-rows/spec.md": 1}), 2)
        self.assertEqual(cpb.minimum_tier({"src/items/releaseNotes.py": 1}), 1)
        for path in [".github/workflows/check.yml", "TASTE.md", "docs/sdlc.md", "src/AGENTS.md",
                     "docs/architecture.md", "src/items/user_permissions.py", "docs/changes/import-auth/spec.md",
                     "tools/check_design.py", "packages/ui/package.json", "uv.lock"]:
            self.assertEqual(cpb.minimum_tier({path: 0}), 3)

    def test_size_label_and_bot_identity_only_exempt_their_own_rule(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td, "event.json")
            repo = Path(td)
            _git(repo, "init", "-b", "main")
            tree = _git(repo, "write-tree")
            event = pull_request()
            body = EXAMPLE.replace("Tier: 3", "Tier: 2").replace(SUBJECT, tree)
            event["pull_request"].update(labels=[{"name": "allow-large-batch"}], body=body)
            path.write_text(json.dumps(event), encoding="utf-8")
            self.assertEqual(cpb.check_pr_event_contract(path, {"README.md": 1}, repo, tree, tree), (True, []))
            allow, errors = cpb.check_pr_event_contract(path, {".github/workflows/ci.yml": 1}, repo, tree, tree)
            self.assertTrue(allow)
            self.assertIn("Tier 3", errors[0])
            stale = body.replace(tree, "a" * 40)
            self.assertTrue(cpb.submission_errors(stale, {}, repo, tree, tree))
            for sha, total, ok in ((tree, 0, True), (tree, 1, False), ("b" * 40, 0, False)):
                line = f"exit 0, local checks on {sha} covering {total} changed paths."
                changed = body.replace(cpb.read_fields(body)["Observed"], line)
                self.assertEqual(not cpb.submission_errors(changed, {}, repo, tree, tree), ok)
            for author, fork, ok in [("alice", False, False), ("dependabot[bot]", True, False),
                                     ("dependabot[bot]", False, True)]:
                event = pull_request("dependabot/actions/checkout", author=author, fork=fork)
                event["pull_request"].update(labels=[{"name": "allow-large-batch"}], body="")
                path.write_text(json.dumps(event), encoding="utf-8")
                allow, errors = cpb.check_pr_event_contract(path, {}, repo, tree, tree)
                self.assertTrue(allow)
                self.assertEqual(not errors, ok)

    def test_design_field_names_each_changed_contract_and_an_active_owner_per_path(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _git(repo, "init", "-b", "main")
            refs = [f"docs/changes/{key}/spec.md" for key in ("first", "second", "shared", "planned")]
            for spec, product in zip(refs, ("a.py", "b.py", "a.py", "a.py"), strict=True):
                path = repo / spec
                path.parent.mkdir(parents=True)
                state = "planned" if spec == refs[-1] else "active"
                path.write_text(f'```toml\nstate = "{state}"\npaths = ["{product}"]\n```\n', encoding="utf-8")
            _git(repo, "add", "docs")
            tree = _git(repo, "write-tree")
            (repo / refs[1]).write_text("unstaged text", encoding="utf-8")
            event = pull_request()
            payload = repo / "event.json"

            def errors(design, *paths):
                event["pull_request"]["body"] = EXAMPLE.replace(SUBJECT, tree).replace("- Design:", f"- Design: {design} ")
                payload.write_text(json.dumps(event), encoding="utf-8")
                return cpb.check_pr_event_contract(payload, dict.fromkeys(paths, 1), repo, tree, tree)[1]

            first, second, shared, planned = refs
            suite = "docs/changes/planned/test_retry.py"
            self.assertEqual(cpb.minimum_tier({planned: 1}), 2)
            self.assertEqual(cpb.minimum_tier({suite: 1}), 2)
            self.assertEqual(errors(f"[a]({shared}), `{second}`", "a.py", "b.py"), [])
            self.assertEqual(errors(planned, suite), [])
            self.assertTrue(errors(shared, first, "a.py"))
            self.assertTrue(errors(first, "a.py", "b.py"))
            self.assertTrue(errors(first, suite))
            for wrong in ("#12", planned, first + ".bak", "other/" + first):
                self.assertTrue(errors(wrong, "a.py"))

    def test_proposed_sensitive_work_needs_deep_review_before_implementation(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _git(repo, "init", "-b", "main")
            spec = "docs/changes/cart/spec.md"
            path = repo / spec
            path.parent.mkdir(parents=True)
            path.write_text('```toml\nstate = "planned"\npaths = ["src/payment/run.py"]\n```\n')
            _git(repo, "add", "docs")
            head = _git(repo, "write-tree")
            body = EXAMPLE.replace(SUBJECT, head).replace("- Design:", f"- Design: {spec} ")
            path.unlink()
            for change in (spec, "docs/changes/cart/test_order.py"):
                self.assertFalse(cpb.submission_errors(body, {change: 1}, repo, head, head))
                errors = cpb.submission_errors(body.replace("Tier: 3", "Tier: 2"), {change: 1}, repo, head, head)
                self.assertIn("Tier 3", errors[0])

            _git(repo, "add", "-u")
            removed = _git(repo, "write-tree")
            path.parent.mkdir(exist_ok=True)
            path.write_text('```toml\nstate = "planned"\npaths = ["src/cart/run.py"]\n```\n')
            _git(repo, "add", "docs")
            narrowed = _git(repo, "write-tree")
            for revision in (removed, narrowed):
                candidate = body.replace(head, revision)
                shallow = candidate.replace("Tier: 3", "Tier: 2")
                self.assertTrue(cpb.submission_errors(shallow, {spec: 1}, repo, revision, head))
                self.assertFalse(cpb.submission_errors(candidate, {spec: 1}, repo, revision, head))
                self.assertFalse(cpb.submission_errors(shallow, {spec: 1}, repo, revision, narrowed))

    def test_all_published_subjects_since_base_using_real_history(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.com")
            _git(repo, "commit", "--allow-empty", "-m", "legacy")
            _git(repo, "switch", "-c", "topic")
            _git(repo, "commit", "--allow-empty", "-m", "fix: 중복 실행 방지")
            _git(repo, "switch", "main")
            _git(repo, "commit", "--allow-empty", "-m", "unrelated base history")
            _git(repo, "switch", "topic")
            _git(repo, "merge", "--no-edit", "main")
            self.assertEqual(cpb.commit_errors(repo, "main", "HEAD"), [])
            _git(repo, "commit", "--allow-empty", "-m", "Merge branch 'main'\nfix: retry jobs")
            bad = _git(repo, "rev-parse", "--short=12", "HEAD")
            _git(repo, "commit", "--allow-empty", "-m", "test(queue): reject duplicate jobs")
            errors = cpb.commit_errors(repo, "main", "HEAD")
            self.assertEqual(len(errors), 1)
            self.assertIn(bad, errors[0])
            self.assertTrue(cpb.commit_errors(repo, "HEAD", "HEAD"))
            _git(repo, "clone", "--depth=2", repo.as_uri(), "shallow")
            self.assertTrue(cpb.commit_errors(repo / "shallow", "HEAD^", "HEAD"))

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
