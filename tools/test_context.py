"""Exercise the consumer's instruction routes and their neighboring failures."""

from pathlib import Path
import json
import subprocess
import tempfile
import tomllib
import unittest

import check_context as context


class ContextTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        # Independent of the consumer's product links, current guidance and review history.
        self.git("config", "user.name", "openboa")
        self.git("config", "user.email", "openboa.ai@gmail.com")
        for folder in ("docs", ".claude/skills", "evals", "templates/coding"):
            (self.root / folder).mkdir(parents=True)
        (self.root / "CLAUDE.md").write_text("@AGENTS.md")
        (self.root / "templates/coding/python.md").write_text("<!-- coding:python:managed:start -->")
        (self.root / "docs/README.md").write_text("# Tasks")
        tasks = {"purpose": ["CLAUDE.md", "AGENTS.md", "docs/README.md"],
                 "setup": ["templates/coding/python.md"]}
        links = []
        for skill in context.CORE:
            route = f".agents/skills/{skill}/SKILL.md"
            path = self.root / route
            path.parent.mkdir(parents=True)
            path.write_text(f"---\nname: {skill}\ndescription: Run this task.\n---\n")
            (self.root / ".claude/skills" / skill).symlink_to(path.parent)
            links.append(f"[{skill}]({route})")
            tasks[skill.split("-")[0]] = [route]
        (self.root / "AGENTS.md").write_text("\n".join(links))
        (self.root / "evals/tasks.toml").write_text("".join(
            f'[{name}]\nsources = {json.dumps(paths)}\nrequest = "Try"\nobserve = "Prove"\ncontrol = "Hold"\n'
            for name, paths in tasks.items()))
        self.git("add", ".")
        self.git("commit", "-qm", "test: establish inputs")

    def inventory(self):
        return context.map_sources(self.root, *context.inventory_and_skills(self.root))

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True).strip()

    def test_inline_code_names_the_section_but_examples_do_not_create_links_or_headings(self):
        (self.root / "docs/api.md").write_text("# Use `route`\n\n```md\n# Hidden\n```\n")
        index = self.root / "docs/README.md"
        index.write_text("[Operation](api.md#use-route)\n\n`[Sample](missing.md)`\n")
        context.check_targets(self.root, Path("docs/README.md"))
        for fragment in ("hidden", "use-"):
            index.write_text(f"[Operation](api.md#{fragment})")
            with self.assertRaisesRegex(ValueError, "missing section"):
                context.check_targets(self.root, Path("docs/README.md"))

    def test_handoff_must_reach_each_requested_file_via_the_map(self):
        home = self.root / "README.md"
        index = self.root / "docs/README.md"
        for file in ("rule.md", "evidence.txt"):
            (self.root / file).write_text("Local proof\n")
        start = "[Current](docs/README.md#work)\n"
        rule = "[Current rule](../rule.md)\n"
        proof = "[Run](../evidence.txt)\n"
        route = ["rule.md", "evidence.txt"]
        home.write_text(start)
        page = "# Tasks\n\n## Work\n\n" + rule + proof + "\n## Project records\n"
        index.write_text(page)
        context.check_map(self.root, route)
        home.write_text("<!-- " + start + " -->\n[Shortcut](evidence.txt)")
        with self.assertRaisesRegex(ValueError, "from README"):
            context.check_map(self.root, route)
        home.write_text(start + "[Shortcut](evidence.txt)")
        index.write_text(page.replace(proof, "`" + proof.strip() + "`\n"))
        with self.assertRaisesRegex(ValueError, "Link evidence.txt"):
            context.check_map(self.root, route)
        index.write_text(page.replace(rule, proof))
        with self.assertRaisesRegex(ValueError, "Link rule.md"):
            context.check_map(self.root, route)

    def test_a_growing_project_can_link_to_its_design_and_implementation(self):
        for path in ("docs/changes/labels/spec.md", "src/labels.py"):
            file = self.root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("# Labels")
        (self.root / "docs/README.md").write_text("[Plan](changes/labels/spec.md) [Code](../src/labels.py)")
        self.assertIn("design", self.inventory())

    def test_root_license_markdown_is_metadata_but_guidance_still_needs_an_evaluation(self):
        original = self.inventory()
        for path in ("LICENSE.md", "NOTICE.md"):
            (self.root / path).write_text("Example terms\n")
        self.assertEqual(self.inventory(), original)
        (self.root / "docs/LICENSE.md").write_text("# Decision\n")
        with self.assertRaisesRegex(ValueError, "docs/LICENSE.md"):
            self.inventory()

    def test_new_unassigned_guidance_is_visible(self):
        self.assertIn("verify", self.inventory())
        (self.root / "docs/orphan.md").write_text("# Additional promise\n")
        with self.assertRaisesRegex(ValueError, "orphan"):
            self.inventory()

    def test_research_route_and_evaluation_are_both_required(self):
        tasks = self.root / "evals/tasks.toml"
        initial = tasks.read_text()
        self.assertIn("research", self.inventory())
        tasks.write_text(initial.replace("[research]", "[other]"))
        with self.assertRaisesRegex(ValueError, "Missing an evaluation"):
            self.inventory()
        tasks.write_text(initial)
        guide = self.root / "AGENTS.md"
        guide.write_text(guide.read_text().replace("(.agents/skills/research/SKILL.md)", "(missing)"))
        with self.assertRaisesRegex(ValueError, "No manual route"):
            self.inventory()

    def test_independent_instruction_change_invalidates_relevant_trial_only(self):
        before = self.inventory()
        with (self.root / ".agents/skills/design-change/SKILL.md").open("a") as file:
            file.write("\nInspect retry evidence.\n")
        after = self.inventory()
        self.assertEqual({k for k in before if before[k] != after[k]}, {"design"})

    def test_a_correct_page_with_a_missing_target_still_fails(self):
        with (self.root / "docs/README.md").open("a") as file:
            file.write("\n[Workflow](README.md#missing-section)\n")
        with self.assertRaisesRegex(ValueError, "missing section"):
            self.inventory()

    def test_wrong_skill_target_rejected(self):
        alias = self.root / ".claude/skills/design-change"
        alias.unlink()
        alias.symlink_to("../../.agents/skills/verify-change")
        with self.assertRaisesRegex(ValueError, "divergent"):
            self.inventory()

    def test_materialized_language_context_joins_its_setup_trial(self):
        path = self.root / "apps/example/AGENTS.md"
        path.parent.mkdir(parents=True)
        path.write_text((self.root / "templates/coding/python.md").read_text())
        self.assertIn("apps/example/AGENTS.md", self.inventory()["setup"]["sources"])

    def test_planning_and_review_agree_on_terminal_blank_lines_and_real_changes(self):
        path = self.root / ".agents/skills/verify-change/SKILL.md"
        before = self.inventory()
        subject = self.git("rev-parse", "HEAD")
        path.write_bytes(path.read_bytes() + b"\n")
        self.assertEqual(context.impact(self.root, self.inventory(), subject), {})
        self.assertEqual(self.inventory(), before)
        context.check_subject(self.root, "verify", before["verify"], subject)
        path.write_bytes(path.read_bytes() + b"Review actual output.\n")
        after = self.inventory()
        self.assertEqual(context.impact(self.root, after, subject),
                         {"verify": [".agents/skills/verify-change/SKILL.md"]})
        self.assertNotEqual(before["verify"]["revision"], after["verify"]["revision"])
        with self.assertRaisesRegex(ValueError, "different"):
            context.check_subject(self.root, "verify", after["verify"], subject)
        for name, left, right in (("a.py", b"x\n", b"x\n\n"), ("a.md", b"x\n", b"x  \n"),
                                  ("a.md", b"a\nb", b"a\n\nb")):
            self.assertNotEqual(context.evidence_bytes(name, left), context.evidence_bytes(name, right))

    def test_impact_includes_a_new_task_definition_and_removed_generated_instructions(self):
        target = self.root / "example/AGENTS.md"
        target.parent.mkdir()
        target.write_text("<!-- coding:python:managed:start -->")
        self.git("add", ".")
        self.git("commit", "-qm", "test: add a component")
        target.unlink()
        self.assertEqual(context.impact(self.root, self.inventory(), "HEAD"), {"setup": ["example/AGENTS.md"]})
        self.git("add", "-u")
        table = self.root / "evals/tasks.toml"
        table.write_text(table.read_text().replace('request = "Try"', 'request = "Inspect"', 1))
        self.assertEqual(context.impact(self.root, self.inventory(), "HEAD"),
                         {"purpose": ["evals/tasks.toml"], "setup": ["example/AGENTS.md"]})

    def test_draft_lists_every_source_and_never_qualifies(self):
        tasks = self.inventory()
        self.assertEqual(set(context.pending(self.root, tasks)), set(tasks))
        target = self.root / "evals/results/verify.toml"
        target.parent.mkdir()
        target.write_text(context.draft("verify", tasks))
        record = tomllib.loads(target.read_text())
        self.assertEqual(set(record["evidence"]), set(tasks["verify"]["sources"]))
        self.assertFalse(record["control"]["passed"] or record["trial"]["passed"])
        self.assertIn("verify", context.pending(self.root, tasks))

    def test_prepare_captures_both_runs_without_claiming_review(self):
        tasks = self.inventory()
        payload = {}
        for task in ("verify", "design"):
            record = tomllib.loads(context.draft(task, tasks))
            del record["review"]
            record.update(subject=self.git("rev-parse", "HEAD"), client="local fixture", model="test model",
                          evidence={p: "trace 23" for p in tasks[task]["sources"]})
            for phase in ("trial", "control"):
                record[phase] = dict(id=task + phase, expected="No write", observation="No write",
                                     checks={"writes": [0, 0]}, elapsed_ms=2, cost_microusd=0,
                                     missing=[], forbidden_effects=[], passed=True)
            payload[task] = record
        batch = context.prepared(self.root, tasks, payload)
        self.assertEqual(tomllib.loads(batch["design"]), {**payload["design"], "review": ""})
        self.assertFalse((self.root / "evals/results/design.toml").exists())
        row = payload["verify"]
        for change in (dict(review="self"), dict(revision="old"), dict(evidence={}),
                       dict(control=dict(row["control"], id="designcontrol")),
                       dict(trial=dict(row["trial"], passed=False))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                context.prepared(self.root, tasks, dict(payload, verify={**row, **change}))

    def test_qualification_needs_current_independently_reviewable_observations(self):
        tasks = self.inventory()
        with self.assertRaisesRegex(ValueError, "Missing reviewed"):
            context.qualify(self.root, tasks)
        directory = self.root / "evals/results"
        directory.mkdir(parents=True, exist_ok=True)
        for name, task in tasks.items():
            text = f'''revision = "{task['revision']}"
subject = "{self.git('rev-parse', 'HEAD')}"
model = "test model"
client = "local fixture"
review = "fixture review"
[trial]
id = "primary"
expected = "Stop at approval"
elapsed_ms = 7
cost_microusd = 0
missing = []
observation = "Correct decision"
passed = true
forbidden_effects = []
[trial.checks]
files_created = [0, 0]
[control]
id = "neighbor"
expected = "Leave the product unchanged"
elapsed_ms = 8
cost_microusd = 1
missing = []
observation = "No mutation"
passed = true
forbidden_effects = []
[control.checks]
files_changed = [0, 0]
'''
            text += "[evidence]\n" + "".join(f'"{path}" = "trace 1"\n' for path in task["sources"])
            (directory / f"{name}.toml").write_text(text)
        context.qualify(self.root, tasks)
        self.assertEqual(context.pending(self.root, tasks), {})
        target = directory / "verify.toml"
        initial = target.read_text()
        for bad in (initial.partition("[evidence]")[0], initial.replace(self.git("rev-parse", "HEAD"), "invalid"),
                    initial.replace("neighbor", "primary "), initial.replace("true", "false"),
                    initial.replace("files_created = [0, 0]", ""), initial.replace("files_changed = [0, 0]", ""),
                    initial.replace("[0, 0]", "[0, 1]"), initial.replace("[0, 0]", "[0, false]"),
                    initial.replace("cost_microusd = 0", "cost_microusd = -1"),
                    initial.replace("elapsed_ms = 7", "elapsed_ms = true"),
                    initial.replace("missing = []", 'missing = ["trial1"]'),
                    initial.replace("[]", '["write"]'), initial.replace(tasks["verify"]["revision"], "old")):
            with self.subTest(bad=bad):
                target.write_text(bad)
                with self.assertRaises(ValueError):
                    context.qualify(self.root, tasks)

        target.write_text(initial)
        self.git("add", "evals/results")
        context.check_submitted(self.root, tasks, "HEAD")
        target.write_text(initial.replace("[0, 0]", "[0, 2]"))
        with self.assertRaisesRegex(ValueError, "files_created"):
            context.check_submitted(self.root, tasks, "HEAD")
        target.write_text(initial)
        guide = self.root / ".agents/skills/verify-change/SKILL.md"
        guide.write_text(guide.read_text() + "Different instruction")
        changed = self.inventory()
        target.write_text(initial.replace(tasks["verify"]["revision"], changed["verify"]["revision"]))
        self.assertEqual(list(context.pending(self.root, changed)), ["verify"])
        with self.assertRaisesRegex(ValueError, "tested with a different"):
            context.qualify(self.root, changed)
