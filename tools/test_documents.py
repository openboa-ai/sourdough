"""Exercise the catalog through the same routes used by a generated repository."""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import check_context
import documents
import test_design as design


class DocumentTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        shutil.copytree(documents.ROOT / documents.FORMS, self.root / documents.FORMS)
        self.index = self.root / documents.INDEX
        self.index.parent.mkdir()
        self.index.write_text("[Forms](../templates/docs/README.md)\n\n## Project records\n")
        (self.root / "WHITEPAPER.md").write_text("# Local exercise\n" + design.DECISION + "Route each record.\n")
        self.routes = documents.catalog(self.root)
        self.tasks = {f"doc_{name}": {"sources": [f"templates/docs/{name}.md"]} for name in self.routes}

    def test_every_owned_path_routes_to_its_task(self):
        paths = set()
        for kind, (pattern, _) in self.routes.items():
            with self.subTest(kind=kind):
                arg = "desk" if "{slug}" in pattern else None
                if kind in {"index", "whitepaper"}:
                    with self.assertRaisesRegex(ValueError, "in place"):
                        documents.create(self.root, kind)
                    continue
                relative = documents.create(self.root, kind, arg)
                path = self.root / relative
                template = (self.root / documents.FORMS / f"{kind}.md").read_text()
                if kind == "change":
                    self.assertIn("[Purpose](../../../WHITEPAPER.md)", path.read_text())
                else:
                    self.assertEqual(path.read_text(), template)
                self.assertIn(f"]({relative.relative_to('docs')})", self.index.read_text())
                with self.assertRaisesRegex(ValueError, "completed prompts"):
                    documents.check_text(kind, template, template, path)
                # Synthetic shape exercises discovery. Never use this as approval evidence.
                if kind == "product":
                    template = template.replace("{stable ID}", "R1").replace("{stable case ID}", "C1")
                    template = template.replace("{comma-separated case IDs from Scenarios}", "C1")
                filled = re.sub(r"\{[^{}]+\}", "Example observation", template)
                if kind == "change":
                    filled = filled.replace("**Basis** Example observation", "**Basis** [Purpose](../../../WHITEPAPER.md)")
                path.write_text(filled)
                paths.add(str(relative))
        documents.bind(self.root, paths, self.tasks)
        for kind, (pattern, _) in self.routes.items():
            if kind not in {"index", "whitepaper", "change"}:
                self.assertIn(pattern.format(slug="desk"), self.tasks[f"doc_{kind}"]["sources"])

    def test_product_cases_cover_the_promise_and_have_a_reason_to_exist(self):
        template = (self.root / documents.FORMS / "product.md").read_text()
        text = template.replace("{stable ID}", "요청-1").replace("{stable case ID}", "C1")
        text = text.replace("{comma-separated case IDs from Scenarios}", "`C1`, C2")
        text = text.replace("{nearest forbidden effect} |", r"preserve a\|b |" + "\n| C2 | retry | stable | no repeat |")
        text = re.sub(r"\{[^{}]+\}", "Observation", text)
        path = "docs/PRD.md"
        documents.check_text("product", template, text, path)
        for before, after, reason in [
            ("`C1`, C2", "C1", "Link cases"),
            ("`C1`, C2", "C1, C3", "Define cases"),
            ("`C1`, C2", "C1, C2, C2", "Duplicate case"),
            ("| C2 |", "| C1 |", "Duplicate ID"),
            ("| C2 |", "| TBD |", "completed prompts"),
            ("| C2 |", "| C 2 |", "stable ID"),
            ("| retry |", "| |", "four cells"),
            ("| no repeat |", "", "four cells"),
            ("| Case ID |", "|", "four columns"),
        ]:
            with self.subTest(after=after), self.assertRaisesRegex(ValueError, reason):
                documents.check_text("product", template, text.replace(before, after), path)

    def test_discovery_preserves_current_work(self):
        record = self.root / documents.create(self.root, "interface", "cart")
        record.write_text("User-owned work")
        before = self.index.read_bytes()
        for kind, slug in [("interface", "cart"), ("record", "../cart"), ("metric", None),
                           ("architecture", "wrong"), ("unknown", "cart")]:
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                documents.create(self.root, kind, slug)
        self.assertEqual(record.read_text(), "User-owned work")
        self.assertEqual(self.index.read_bytes(), before)

    def test_first_proposal_requires_the_committed_decision_but_no_existing_product(self):
        repo = design.DesignTests()
        self.addCleanup(repo.doCleanups)
        repo.setUp()
        shutil.copytree(self.root, repo.root, dirs_exist_ok=True)
        for path in (design.CHECKER, Path(documents.__file__)):
            (repo.root / "tools").mkdir(exist_ok=True)
            shutil.copy(path, repo.root / "tools")
        approved = "# Packing\n" + design.DECISION + "Local implementation follows design acceptance.\n"
        repo.commit({"WHITEPAPER.md": design.DRAFT + approved})
        cmd = [sys.executable, "-IB", "tools/documents.py", "new", "change", "pack"]
        for current in (design.DRAFT + approved, approved):
            (repo.root / "WHITEPAPER.md").write_text(current)
            before = repo.git("status", "--porcelain")
            result = subprocess.run(cmd, cwd=repo.root, env=repo.environment, capture_output=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(repo.git("status", "--porcelain"), before)
        repo.commit({"WHITEPAPER.md": approved})
        result = subprocess.run(cmd, cwd=repo.root, env=repo.environment, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"documents.py cases pack", result.stdout)
        self.assertTrue((repo.root / "docs/changes/pack/spec.md").is_file())
        self.assertIn("changes/pack/spec.md", (repo.root / documents.INDEX).read_text())

    def test_visible_project_records_and_real_purpose(self):
        path = documents.create(self.root, "decision", "cart")
        index = self.index.read_text()
        for text in (index.replace("- [Cart", "<!-- - [Cart") + " -->\n",
                     index + "\n- [Other](decisions/cart.md)\n"):
            self.index.write_text(text)
            with self.assertRaisesRegex(ValueError, "Link docs/decisions"):
                documents.bind(self.root, {str(path)}, self.tasks)
        paper = (documents.ROOT / "WHITEPAPER.md").read_text()
        if design.DRAFT in paper:
            (self.root / "WHITEPAPER.md").write_text(paper.replace(design.DRAFT, ""))
            with self.assertRaisesRegex(ValueError, "whitepaper"):
                documents.bind(self.root, set(), self.tasks)

    def test_seed_cases_preserves_authored_checks_and_cannot_count_as_evidence(self):
        spec = self.root / documents.create(self.root, "change", "cart")
        spec.write_text(design.PLANNED.replace("Accepted", "Draft"))
        tests = self.root / documents.seed_cases(self.root, "cart")
        self.assertEqual(re.findall(r"def test_(\w+)", tests.read_text()), ["happy", "retry"])
        self.assertEqual(tests.read_text().count("raise NotImplementedError"), 2)
        tests.write_text("Owner checks")
        with self.assertRaisesRegex(ValueError, "Preserve"):
            documents.seed_cases(self.root, "cart")
        self.assertEqual(tests.read_text(), "Owner checks")

    def test_draft_cannot_start_implementation(self):
        (self.root / "WHITEPAPER.md").write_text(design.DRAFT)
        with self.assertRaisesRegex(ValueError, "first proof"):
            documents.create(self.root, "change", "cart")
        self.assertFalse((self.root / "docs/changes").exists())

    def test_route_removal_or_duplicate_destination_fails(self):
        path = self.root / documents.FORMS / "README.md"
        text = path.read_text()
        for changed in (text.replace("[metric]", "[missing]"),
                        text.replace("docs/metrics/{slug}.md", "docs/data/{slug}.md")):
            path.write_text(changed)
            with self.assertRaisesRegex(ValueError, "catalog"):
                documents.catalog(self.root)

    def test_link_examples_do_not_supply_real_approvals(self):
        form = (self.root / documents.FORMS / "change.md").read_text()
        text = design.PLANNED.replace("[Purpose](../../../WHITEPAPER.md)", "`[Example](../../../WHITEPAPER.md)`")
        with self.assertRaisesRegex(ValueError, "governing"):
            documents.check_text("change", form, text, "local")

    def test_broken_index_missing_owner_empty_body_and_false_approval(self):
        path = documents.create(self.root, "decision", "routing")
        self.index.write_text("[Forms](../templates/docs/README.md)\n")
        with self.assertRaisesRegex(ValueError, "Project records section"):
            documents.bind(self.root, {str(path)}, self.tasks)
        template = (self.root / path).read_text()
        filled = re.sub(r"\{[^{}]+\}", "Documented rationale", template)
        for bad in (filled.replace("**Owner**", "**Missing**"),
                    filled.replace("Proposed", "Accepted").replace("**Review** Documented rationale",
                                                                       "**Review** Pending"),
                    filled.partition("## Context")[0] + "## Context\n",
                    filled + "\n## Context\nQuoted twice\n"):
            with self.subTest(bad=bad[-60:]), self.assertRaises(ValueError):
                documents.check_text("decision", template, bad, path)

    def test_unfinished_prose_and_ambiguous_ids_are_rejected(self):
        form = (self.root / documents.FORMS / "change.md").read_text()
        example = (self.root / "templates/docs/change.md").read_text()
        example = re.sub(r"\{[^{}\n]+\}", "Local decision", example)
        example = example.replace("**Basis** Local decision", "**Basis** [Purpose](../../../WHITEPAPER.md)")
        with self.assertRaisesRegex(ValueError, "completed prompts"):
            documents.check_text("change", form, example, "multiline")
        for key in ("desk--v2", "desk-", "desk/sub"):
            with self.assertRaisesRegex(ValueError, "Invalid change path"):
                documents.bind(self.root, {f"docs/changes/{key}/spec.md"}, self.tasks)

    def test_handoff_check_reads_saved_output_and_its_real_links(self):
        inspect = check_context.check_document
        with self.assertRaisesRegex(ValueError, "saved Markdown"):
            inspect(self.root, "repository", "missing.md")
        path = self.root / "handoff.md"
        path.write_text((self.root / "templates/docs/figures.md").read_text())
        with self.assertRaisesRegex(ValueError, "blank form"):
            inspect(self.root, "figures", path)
        path.write_text("# Diagram\n\n## Input\n[Rule](missing.md)\n")
        with self.assertRaisesRegex(ValueError, "missing target"):
            inspect(self.root, "figures", path)
        path.write_text("# Diagram\n\n## Input\n[Rule](WHITEPAPER.md)\n")
        inspect(self.root, "figures", path)
        with self.assertRaisesRegex(ValueError, "Status"):
            inspect(self.root, "metric", path)

    def test_existing_entry_pages_keep_their_own_layout_and_draft_gate(self):
        for name, start, end, seed in check_context.initialize.blocks(None):
            path = self.root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(f"{start}\n{seed}\n{end}\n")
        workflow = self.root / ".github/workflows/repository.yml"
        workflow.parent.mkdir()
        workflow.write_text('on:\n  pull_request:\n    branches: ["main", "codex/**"]  # starter-default-branch\n'
                            '  push:\n    branches: ["main"]  # starter-default-branch\n')
        with (self.root / "README.md").open("a") as home:
            home.write("\n[Start](docs/README.md)\n")
        check_context.check_document(self.root, "README", "README.md")
        check_context.check_document(self.root, "index", "docs/README.md")
        paper = self.root / "WHITEPAPER.md"
        draft = paper.read_text() + design.DRAFT + "\n## First proof\n\nA retry preserves one request.\n"
        paper.write_text(draft)
        with self.assertRaisesRegex(ValueError, "draft markers"):
            check_context.check_document(self.root, "whitepaper", paper)
        paper.write_text(draft + "<!-- /starter:whitepaper-draft -->\n")
        check_context.check_document(self.root, "whitepaper", paper)
        self.assertFalse(design.check_design.has_purpose(paper.read_text()))
        with self.assertRaisesRegex(ValueError, "first proof"):
            documents.create(self.root, "change", "retry")

    def test_saved_design_needs_usable_cases_even_before_suites_exist(self):
        path = self.root / documents.create(self.root, "change", "labels")
        example = (documents.ROOT / "templates/design/example/spec.md").read_text()
        path.write_text(example)
        check_context.check_document(self.root, "change", path)
        path.write_text(example.replace("[cases]", "[missing]"))
        with self.assertRaisesRegex(ValueError, "cases"):
            check_context.check_document(self.root, "change", path)

    def test_unknown_status_lists_allowed_states(self):
        text = "**Status** Frozen protocol · **Owner** Study owner · **Review** Pending\n**Basis** Trial"
        with self.assertRaisesRegex(ValueError, "Draft.*templates/docs/evaluation.md"):
            documents.check_header("evaluation", text, "protocol.md")

    def test_all_real_routes_have_tasks(self):
        tasks = check_context.catalog(documents.ROOT)
        for name in self.routes:
            self.assertIn(f"templates/docs/{name}.md", tasks[f"doc_{name}"]["sources"])
        self.assertTrue({"README.md", "docs/README.md"} <= set(tasks["doc_index"]["sources"]))
        self.assertIn("WHITEPAPER.md", tasks["doc_whitepaper"]["sources"])
        if check_context.initialize.installed_metadata(documents.ROOT) is None:
            index = (documents.ROOT / documents.INDEX).read_text()
            self.assertTrue(documents.automatic(documents.project_records(index)))


class DiscoveryTests(unittest.TestCase):
    link = "- [Project files](../templates/docs/README.md#project-records)\n"

    def setUp(self):
        self.repo = design.DesignTests()
        self.addCleanup(self.repo.doCleanups)
        self.repo.setUp()
        self.root = self.repo.root
        self.index = self.root / documents.INDEX
        shutil.copytree(documents.ROOT / documents.FORMS, self.root / documents.FORMS)
        for path in (design.CHECKER, Path(documents.__file__)):
            (self.root / "tools").mkdir(exist_ok=True)
            shutil.copy(path, self.root / "tools")
        self.base = self.repo.commit({str(documents.INDEX): "## Project records\n\n" + self.link})

    def cli(self, *args):
        return subprocess.check_output([sys.executable, "-IB", "tools/documents.py", *args],
                                       cwd=self.root, env=self.repo.environment, text=True, timeout=10)

    def bind(self):
        tasks = {f"doc_{key}": {"sources": [f"templates/docs/{key}.md"]} for key in documents.catalog(self.root)}
        documents.bind(self.root, documents.repository_files(self.root), tasks)
        return tasks

    def test_new_records_require_no_index_write_and_still_receive_checks(self):
        with patch.object(Path, "write_text", side_effect=AssertionError("unexpected write")):
            path = documents.create(self.root, "decision", "routing")
        with self.assertRaisesRegex(ValueError, "completed prompts"):
            self.bind()
        file = self.root / path
        file.write_text(re.sub(r"\{[^{}]+\}", "Local routing decision", file.read_text()))
        self.assertIn(str(path), self.bind()["doc_decision"]["sources"])
        self.assertEqual([row["path"] for row in documents.records(self.root)], [str(path)])
        self.repo.commit({})
        file.unlink()
        self.assertEqual(documents.records(self.root), [])

    def test_only_a_visible_directory_enables_discovery(self):
        path = documents.create(self.root, "change", "cart")
        (self.root / path).write_text(design.PLANNED)
        original = self.index.read_text()
        self.bind()
        for invalid in ("<!-- " + self.link + " -->", "```md\n" + self.link + "```",
                        "    " + self.link, self.link * 2, "## Other\n" + self.link):
            self.index.write_text(original.replace(self.link, invalid))
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "Link docs|visible directory"):
                self.bind()
        self.index.write_text(original + "- [Cart](changes/cart/spec.md)\n" * 2)
        with self.assertRaisesRegex(ValueError, "Link docs"):
            self.bind()

    def test_silent_omissions_and_aliases_are_rejected(self):
        (self.root / ".gitignore").write_text("docs/decisions/\n")
        with self.assertRaisesRegex(ValueError, "ignore"):
            documents.create(self.root, "decision", "billing")
        self.assertFalse((self.root / "docs/decisions").exists())
        route = self.root / "docs/architecture.md"
        route.symlink_to(self.index)
        for check in (self.bind, lambda: documents.records(self.root)):
            with self.assertRaisesRegex(ValueError, "direct path"):
                check()

    def test_listing_finds_overlaps_incomplete_drafts_and_ids_absent_from_prose(self):
        for key, content in (("live", design.ACTIVE), ("pending", design.PLANNED),
                             ("other", design.PLANNED.replace(design.PRODUCT, "src/other.py"))):
            path = documents.create(self.root, "change", key)
            (self.root / path).write_text(content)
        documents.create(self.root, "change", "unfinished")
        before = self.repo.git("status", "--porcelain")
        rows = json.loads(self.cli("records", "change", "--json"))
        self.assertEqual([row["state"] for row in rows], ["active", "planned", "planned", "incomplete"])
        self.assertEqual([row["shared"] for row in rows], [[design.PRODUCT], [], [design.PRODUCT], []])
        self.assertIn("docs/changes/live/spec.md:1", self.cli("find", "changes/live"))
        self.assertEqual(self.repo.git("status", "--porcelain"), before)

    def test_independent_plans_merge_in_both_orders_and_same_id_disagrees(self):
        def propose(key, source):
            self.repo.git("switch", "-q", "--detach", self.base)
            self.cli("new", "change", key)
            path = f"docs/changes/{key}/spec.md"
            head = self.repo.commit({path: design.PLANNED.replace(design.PRODUCT, source)})
            self.assertEqual(self.repo.git("diff", "--name-only", self.base, head), path)
            return head

        left = propose("desk", "src/desk.py")
        right = propose("cart", "src/cart.py")
        incompatible = propose("desk", "src/different.py")
        for first, second in ((left, right), (right, left)):
            tree = self.repo.git("merge-tree", "--write-tree", first, second)
            self.assertEqual(self.repo.git("diff", "--name-only", self.base, tree).splitlines(),
                             ["docs/changes/cart/spec.md", "docs/changes/desk/spec.md"])
        with self.assertRaises(subprocess.CalledProcessError) as failure:
            self.repo.git("merge-tree", "--write-tree", left, incompatible)
        self.assertEqual(failure.exception.returncode, 1)
        self.assertIn("docs/changes/desk/spec.md", failure.exception.stdout)


class GoverningInputs(unittest.TestCase):
    def setUp(self):
        self.repo = design.DesignTests()
        self.addCleanup(self.repo.doCleanups)
        self.repo.setUp()

    def test_linked_document_status_and_content_are_checked_on_the_base(self):
        path = "docs/interfaces/desk.md"
        proposal = design.PLANNED.replace(design.APPROVAL, design.APPROVAL + "[Desk](../../interfaces/desk.md)\n")
        pending = "**Status** Draft · **Owner** Desk · **Review** Pending\n"
        approved = "**Status** Accepted · **Owner** Desk · **Review** Exercise review R1\n"
        self.repo.commit({design.SPEC: proposal, design.CASES: design.ACCEPTANCE})
        self.repo.check(self.repo.initial, accepted=False)
        draft = self.repo.commit({path: pending})
        self.repo.check(self.repo.initial, accepted=True)
        plan = self.repo.commit({path: approved})
        delivery = self.repo.commit({design.SPEC: design.check_design.activated_text(proposal),
                                     design.PRODUCT: design.IMPLEMENTATION})
        self.repo.check(draft, accepted=False)
        self.repo.check(plan, accepted=True)
        self.repo.commit({path: pending})
        self.repo.check(delivery, accepted=False)
        self.repo.commit({path: approved + "Altered threshold", design.PRODUCT: design.IMPLEMENTATION + "\n"})
        self.repo.check(delivery, accepted=False)
