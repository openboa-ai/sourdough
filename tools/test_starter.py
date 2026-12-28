import copy
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import initialize
import settings


class InitializationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "remote", "add", "origin", "https://github.com/example/project.git"], check=True)
        for name, start, end, seed in initialize.blocks(None):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{start}\n{seed}\n{end}\n")
        wf = self.root / ".github/workflows/repository.yml"
        wf.parent.mkdir()
        wf.write_text(
            'on:\n  pull_request:\n    branches: ["main", "codex/**"]  # starter-default-branch\n'
            '  push:\n    branches: ["main"]  # starter-default-branch\n'
        )
        self.values = ["example/project", "A new service", "@example/maintainers", "trunk"]

    def test_initialize_preview_repeat_and_preserve(self):
        before = (self.root / "README.md").read_bytes()
        changed = initialize.initialize(self.root, *self.values, dry_run=True)
        self.assertEqual((self.root / "README.md").read_bytes(), before)
        self.assertEqual(changed, initialize.initialize(self.root, *self.values))
        readme = self.root / "README.md"
        readme.write_text(readme.read_text() + "\nProject instructions\n")
        agents = self.root / "AGENTS.md"
        agents.write_text(agents.read_text() + "\n<!-- taste:managed:start -->\nKernel\n<!-- taste:managed:end -->\n")
        self.assertEqual(initialize.initialize(self.root, *self.values), [])
        initialize.check_install(self.root)
        self.assertIn("Project instructions", readme.read_text())
        self.assertIn("# project\n\nA new service", readme.read_text())
        self.assertNotIn("A new service", agents.read_text())
        self.assertIn("<!-- taste:managed:start -->", agents.read_text())
        self.assertIn("@example/maintainers", (self.root / ".github/CODEOWNERS").read_text())
        self.assertNotIn("@SonSangjoon", (self.root / ".github/CODEOWNERS").read_text())
        self.assertIn("example/project/security/advisories/new", (self.root / "SECURITY.md").read_text())
        paper = (self.root / "WHITEPAPER.md").read_text()
        self.assertIn("# project\n", paper)
        self.assertNotIn("A new service", paper)
        workflow = (self.root / ".github/workflows/repository.yml").read_text()
        self.assertIn('pull_request:\n    branches: ["trunk", "codex/**"]', workflow)
        self.assertIn('push:\n    branches: ["trunk"]', workflow)

    def test_upgrade_removes_only_the_old_generated_agent_description(self):
        initialize.initialize(self.root, *self.values)
        path = self.root / "AGENTS.md"
        expected = path.read_text() + "\nLocal guidance\n"
        path.write_text(expected.replace("# project", "# project\n\nLocal wording"))
        with self.assertRaisesRegex(ValueError, "Preserve local edits"):
            initialize.initialize(self.root, *self.values)
        path.write_text(expected.replace("# project", "# project\n\nA new service"))
        self.assertEqual(initialize.initialize(self.root, *self.values, dry_run=True), ["AGENTS.md"])
        self.assertIn("A new service", path.read_text())
        self.assertEqual(initialize.initialize(self.root, *self.values), ["AGENTS.md"])
        self.assertEqual(path.read_text(), expected)
        initialize.check_install(self.root)

    def test_legacy_and_conflicting_stack_filters(self):
        workflow = self.root / ".github/workflows/repository.yml"
        original = workflow.read_text()
        for edited in (original.replace("codex/**", "**"), original.replace('["main"]', '["main", "codex/**"]')):
            workflow.write_text(edited)
            with self.assertRaisesRegex(ValueError, "branch filter"):
                initialize.initialize(self.root, *self.values)
            self.assertEqual(workflow.read_text(), edited)
            self.assertFalse((self.root / initialize.STATE).exists())
        legacy = original.replace(', "codex/**"', "")
        workflow.write_text(legacy)
        initialize.initialize(self.root, *self.values)
        self.assertEqual(workflow.read_text(), legacy.replace('"main"', '"trunk"'))

    def test_preview_predicts_final_shared_file_bytes_without_writing(self):
        coding = self.root / "templates/coding"
        coding.mkdir(parents=True)
        languages = ("python", "rust", "swift", "typescript")
        for lang in languages:
            source = Path(initialize.__file__).resolve().parents[1] / f"templates/coding/{lang}.md"
            (coding / source.name).write_bytes(source.read_bytes())
        scoped = self.root / "apps/clients/AGENTS.md"
        scoped.parent.mkdir(parents=True)
        original = "기존 지침\r\nkeep this\n\n\n".encode()
        scoped.write_bytes(original)
        root_file = self.root / "AGENTS.md"
        root_file.write_bytes(root_file.read_bytes().replace(b"\n", b"\r\n") + b"custom\r\n")
        targets = ("python=apps/clients", "rust=apps/clients", "swift=.", "typescript=web")
        preview = {}
        before = {p: p.read_bytes() for p in (root_file, scoped)}
        plan = initialize.initialize(self.root, *self.values, langs=targets, dry_run=True, preview=preview)
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        self.assertFalse((self.root / "web").exists())
        self.assertFalse(preview["checks_run"])
        self.assertEqual(set(preview["contracts"]), set(targets))
        self.assertTrue(all(c["native_check_examples"] for c in preview["contracts"].values()))
        self.assertTrue(preview["files"]["apps/clients/AGENTS.md"]["retains_original_prefix"])
        self.assertIsNone(preview["files"]["web/AGENTS.md"]["before_sha256"])
        self.assertEqual(initialize.initialize(self.root, *self.values, langs=targets), plan)
        for name, hashes in preview["files"].items():
            self.assertEqual(hashes["planned_sha256"], hashlib.sha256((self.root / name).read_bytes()).hexdigest())
        self.assertTrue(scoped.read_bytes().startswith(original))
        self.assertIn(b"custom\r\n", root_file.read_bytes())
        self.assertEqual(initialize.initialize(self.root, *self.values, langs=targets, dry_run=True, preview=preview), [])
        self.assertTrue(all(c["operation"] == "unchanged" for c in preview["contracts"].values()))
        initialize.check_install(self.root)
        web = self.root / "web/AGENTS.md"
        web.write_bytes(web.read_bytes().replace(b"\n", b"\r\n"))
        self.assertEqual(initialize.initialize(self.root, *self.values, langs=targets), [])
        self.assertIn(b"\r\n", web.read_bytes())

    def test_language_contracts_materialize_idempotently_and_preserve_local_edits(self):
        coding_dir = self.root / "templates" / "coding"
        coding_dir.mkdir(parents=True)
        (coding_dir / "python.md").write_text(
            "<!-- coding:python:managed:start -->\n# Python Contract\nRule A\n<!-- coding:python:managed:end -->\n",
            encoding="utf-8",
        )
        (coding_dir / "typescript.md").write_text(
            "<!-- coding:typescript:managed:start -->\n# TS Contract\nRule B\n<!-- coding:typescript:managed:end -->\n",
            encoding="utf-8",
        )
        preview = initialize.initialize(
            self.root,
            *self.values,
            langs=("python", "typescript=apps/client"),
            dry_run=True,
        )
        self.assertIn("src/AGENTS.md", preview)
        self.assertIn("apps/client/AGENTS.md", preview)
        self.assertFalse((self.root / "src" / "AGENTS.md").exists())

        changed = initialize.initialize(
            self.root,
            *self.values,
            langs=("python", "typescript=apps/client"),
        )
        self.assertEqual(changed, preview)
        py_agents = self.root / "src" / "AGENTS.md"
        ts_agents = self.root / "apps" / "client" / "AGENTS.md"
        self.assertIn("# Python Contract", py_agents.read_text())
        self.assertIn("# TS Contract", ts_agents.read_text())

        # Local edits outside managed markers are preserved on repeat runs and template updates.
        py_agents.write_text(py_agents.read_text() + "\npytest -q\n", encoding="utf-8")
        self.assertEqual(
            initialize.initialize(self.root, *self.values, langs=("python", "typescript=apps/client")),
            [],
        )
        (coding_dir / "python.md").write_text(
            "<!-- coding:python:managed:start -->\n# Python Contract\nRule A2\n<!-- coding:python:managed:end -->\n",
            encoding="utf-8",
        )
        refreshed = initialize.initialize(self.root, *self.values, langs=("python", "typescript=apps/client"))
        self.assertEqual(refreshed, ["src/AGENTS.md", initialize.STATE])
        self.assertIn("Rule A2", py_agents.read_text())
        self.assertIn("pytest -q", py_agents.read_text())

    def test_local_coding_edits_survive_both_preview_and_apply(self):
        coding = self.root / "templates/coding/python.md"
        coding.parent.mkdir(parents=True)
        coding.write_text("<!-- coding:python:managed:start -->\nRule A\n<!-- coding:python:managed:end -->\n")
        initialize.initialize(self.root, *self.values, langs=("python",))
        guide = self.root / "src/AGENTS.md"
        edited = guide.read_text().replace("Rule A", "Local decision")
        guide.write_text(edited)
        with self.assertRaisesRegex(ValueError, "Reconcile"):
            initialize.check_install(self.root)
        state = (self.root / initialize.STATE).read_bytes()
        for text in ("Rule A", "Rule B"):
            coding.write_text(coding.read_text().replace("Rule A", text))
            for preview in (True, False):
                with self.assertRaisesRegex(ValueError, "Reconcile edited coding guidance"):
                    initialize.initialize(self.root, *self.values, langs=("python",), dry_run=preview)
                self.assertEqual(guide.read_text(), edited)
                self.assertEqual((self.root / initialize.STATE).read_bytes(), state)

    def test_single_language_root_embed_and_invalid_lang_rejection(self):
        coding_dir = self.root / "templates" / "coding"
        coding_dir.mkdir(parents=True)
        (coding_dir / "typescript.md").write_text(
            "<!-- coding:typescript:managed:start -->\n# TS Contract\n<!-- coding:typescript:managed:end -->\n",
            encoding="utf-8",
        )
        changed = initialize.initialize(self.root, *self.values, langs=("typescript=.",))
        self.assertIn("AGENTS.md", changed)
        root_agents = (self.root / "AGENTS.md").read_text()
        self.assertIn("# project\n<!-- /starter:project -->", root_agents)
        self.assertNotIn("A new service", root_agents)
        self.assertIn("<!-- coding:typescript:managed:start -->", root_agents)
        self.assertEqual(initialize.initialize(self.root, *self.values, langs=("typescript=.",)), [])

        for bad_spec in ("unknown", "typescript=../outside", "typescript=/abs"):
            with self.subTest(bad_spec=bad_spec):
                with self.assertRaises(ValueError):
                    initialize.initialize(self.root, *self.values, langs=(bad_spec,))

    def test_existing_initialized_repo_migrates_pristine_whitepaper_seed(self):
        # Simulate a repository initialized before WHITEPAPER.md existed, then importing the new seed.
        initialize.initialize(self.root, *self.values)
        state = self.root / initialize.STATE
        legacy = json.loads(state.read_text())
        del legacy["brief_header"]
        state.write_text(json.dumps(legacy, indent=2) + "\n")
        whitepaper = self.root / "WHITEPAPER.md"
        seed_block = next(entry for entry in initialize.blocks(None) if entry[0] == "WHITEPAPER.md")
        whitepaper.write_text(f"{seed_block[1]}\n{seed_block[3]}\n{seed_block[2]}\n\n## Thesis\nDraft\n")

        coding_dir = self.root / "templates" / "coding"
        coding_dir.mkdir(parents=True)
        (coding_dir / "python.md").write_text(
            "<!-- coding:python:managed:start -->\n# Python Contract\n<!-- coding:python:managed:end -->\n",
            encoding="utf-8",
        )
        changed = initialize.initialize(self.root, *self.values, langs=("python",))
        self.assertIn("WHITEPAPER.md", changed)
        self.assertIn("src/AGENTS.md", changed)
        self.assertIn("# project\n\nA new service", whitepaper.read_text())
        self.assertIn("## Thesis\nDraft", whitepaper.read_text())
        before = whitepaper.read_bytes()
        initialize.check_install(self.root)
        self.assertEqual(initialize.initialize(self.root, *self.values), [])
        self.assertEqual(whitepaper.read_bytes(), before)

        # Custom founder edits inside WHITEPAPER.md's managed block still fail closed.
        whitepaper.write_text(whitepaper.read_text().replace("A new service", "Custom tagline"))
        with self.assertRaisesRegex(ValueError, "Preserve local edits in WHITEPAPER.md"):
            initialize.initialize(self.root, *self.values, langs=("python",))

    def test_conflict_or_wrong_remote_is_read_only(self):
        with self.assertRaises(ValueError):
            initialize.initialize(self.root, "example/wrong", *self.values[1:])
        owned = self.root / ".github/CODEOWNERS"
        owned.write_text(owned.read_text().replace("@SonSangjoon", "@another"))
        with self.assertRaisesRegex(ValueError, "Preserve local edits"):
            initialize.initialize(self.root, *self.values)
        self.assertFalse((self.root / initialize.STATE).exists())
        self.assertIn("Repository starter", (self.root / "README.md").read_text())

    def test_automatic_install_check_without_network_or_writes(self):
        initialize.check_install(self.root)
        initialize.initialize(self.root, *self.values)
        subprocess.run(["git", "-C", str(self.root), "remote", "remove", "origin"], check=True)
        initialize.check_install(self.root)
        for path, _, _, _ in initialize.blocks(None):
            target = self.root / path
            content = target.read_text()
            target.write_text(content.replace("starter:", "broken:", 1))
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "marker"):
                initialize.check_install(self.root)
            self.assertIn("broken:", target.read_text())
            target.write_text(content)


class FakeGitHub:
    root = "repos/example/project"

    def __init__(self):
        self.repo = {"full_name": "example/project", "id": 40, "default_branch": "main", "private": False,
                     "archived": False, "fork": False, "permissions": {"admin": True}, "security_and_analysis": {}}
        self.rule = None
        self.calls = []
        self.actions = {"enabled": True, "allowed_actions": "selected", "sha_pinning_required": False}
        self.token = {"default_workflow_permissions": "write", "can_approve_pull_request_reviews": True}
        self.enabled = {}
        self.unavailable = False
        self.mismatched_app = False
        self.failed_latest = False
        self.missing_job = None
        self.merged = False
        self.associated_numbers = [7]
        self.fail_write = None

    def __call__(self, method, path, body=None, *, missing=False):
        p = path.removeprefix(self.root)
        if method != "GET":
            return self._write(method, p, body)
        if p == "":
            return copy.deepcopy(self.repo)
        if p.startswith(("/rules", "/contents/", "/codeowners/")):
            return self._rules_and_owners(p)
        if p == "/actions/permissions":
            return self.actions
        if p == "/actions/permissions/workflow":
            return self.token
        if p == "/vulnerability-alerts":
            return {} if self.enabled.get(p) else None
        if p in ("/automated-security-fixes", "/private-vulnerability-reporting"):
            return {"enabled": self.enabled.get(p, False)}
        return self._qualification(p)

    def _write(self, method, path, body):
        self.calls.append((method, path))
        if path == self.fail_write:
            self.fail_write = None
            raise RuntimeError("temporary API failure")
        if path == "":
            self.repo.update(body)
        elif path in ("/rulesets", "/rulesets/10"):
            self.rule = copy.deepcopy(body)
        elif path == "/actions/permissions":
            self.actions.update(body)
        elif path == "/actions/permissions/workflow":
            self.token.update(body)
        else:
            self.enabled[path] = True
        return {}

    def _rules_and_owners(self, p):
        if p.startswith("/rulesets?"):
            if self.unavailable:
                raise RuntimeError("rulesets unavailable on this plan")
            found = [{"name": "Unrelated rule", "source": "example/project", "id": 99}]
            if self.rule:
                found.append({"name": "Protect main", "source": "example/project", "id": 10})
            return found
        if p == "/rulesets/10":
            return copy.deepcopy(self.rule)
        if p == "/rules/branches/main":
            return self.rule["rules"]
        if p.startswith("/contents/.github/CODEOWNERS"):
            return {"type": "file"}
        if p.startswith("/codeowners/errors"):
            return {"errors": []}
        raise AssertionError("Unexpected endpoint " + p)

    def _qualification(self, p):
        if p == "/pulls/7":
            return {"merged": self.merged, "base": {"ref": "main", "repo": {"id": 40}}, "head": {"ref": "ci/checks", "sha": "abc", "repo": {"id": 40}}}
        if p.startswith("/commits/abc/pulls?"):
            return [{"number": n} for n in self.associated_numbers]
        if p.startswith("/actions/runs?"):
            return {"workflow_runs": [{"id": 55, "run_attempt": 1, "head_sha": "abc", "path": settings.WORKFLOW,
                                       "repository": {"id": 40}, "head_branch": "ci/checks", "head_repository": {"id": 40},
                                       "event": "pull_request", "pull_requests": [] if self.merged else [{"number": 7}],
                                       "conclusion": "failure" if self.failed_latest else "success"}]}
        if p.startswith("/actions/runs/55/attempts/1/jobs"):
            return {"jobs": [{"id": i, "head_sha": "abc", "name": name, "conclusion": "success"}
                             for i, name in enumerate(settings.CHECKS) if name != self.missing_job]}
        if p.startswith("/check-runs/"):
            return {"name": settings.CHECKS[int(p.rsplit("/", 1)[1])], "head_sha": "abc", "conclusion": "success",
                    "app": {"id": 1 if self.mismatched_app else settings.ACTIONS_APP}}
        raise AssertionError("Unexpected endpoint " + p)


class SettingsTests(unittest.TestCase):
    def test_plan_enroll_verify_and_repeat(self):
        api = FakeGitHub()
        preview, _ = settings.execute(api, "plan", "example/project")
        self.assertTrue(preview["changes"])
        self.assertFalse(api.calls)
        settings.execute(api, "apply", "example/project")
        self.assertTrue(settings.execute(api, "verify", "example/project")[1])
        settings.execute(api, "apply", "example/project", 7)
        self.assertEqual(settings.execute(api, "verify", "example/project")[1], 0)
        api.calls.clear()
        self.assertEqual(settings.execute(api, "apply", "example/project")[0]["changes"], [])
        self.assertEqual(api.calls, [])
        self.assertEqual(api.actions["allowed_actions"], "selected")
        self.assertIs(api.repo["allow_auto_merge"], True)

    def test_existing_two_checks_stay_required_until_the_third_is_proven(self):
        api = FakeGitHub()
        settings.execute(api, "apply", "example/project", 7)
        checks = next(rule["parameters"]["required_status_checks"] for rule in api.rule["rules"]
                      if rule["type"] == "required_status_checks")
        checks[:] = [check for check in checks if check["context"] != "Required CI"]
        preview, code = settings.execute(api, "verify", "example/project")
        self.assertEqual(code, 1)
        self.assertTrue(preview["awaiting_required_checks"])
        api.calls.clear()
        api.missing_job = "Required CI"
        with self.assertRaisesRegex(ValueError, "Required CI"):
            settings.execute(api, "apply", "example/project", 7)
        self.assertFalse(api.calls)
        self.assertEqual([c["context"] for c in checks], ["Contribution names", "Repository hygiene"])
        api.missing_job = None
        settings.execute(api, "apply", "example/project", 7)
        self.assertEqual(settings.execute(api, "verify", "example/project")[1], 0)

    def test_keep_existing_controls_on_retry(self):
        api = FakeGitHub()
        api.fail_write = "/actions/permissions"
        with self.assertRaisesRegex(RuntimeError, "temporary"):
            settings.execute(api, "apply", "example/project")
        api.rule["rules"].append({"type": "required_signatures"})
        review = next(r["parameters"] for r in api.rule["rules"] if r["type"] == "pull_request")
        review["required_approving_review_count"] = 2
        settings.execute(api, "apply", "example/project", 7)
        other = {"context": "Product tests", "integration_id": 123}
        next(r for r in api.rule["rules"] if r["type"] == "required_status_checks")["parameters"]["required_status_checks"].append(other)
        self.assertEqual(settings.execute(api, "verify", "example/project")[0]["changes"], [])
        self.assertIn({"type": "required_signatures"}, api.rule["rules"])
        self.assertEqual(review["required_approving_review_count"], 2)

    def test_unavailable_or_unqualified_is_read_only(self):
        for attribute in ("unavailable", "mismatched_app", "failed_latest"):
            with self.subTest(attribute=attribute):
                api = FakeGitHub()
                setattr(api, attribute, True)
                with self.assertRaises((ValueError, RuntimeError)):
                    settings.execute(api, "apply", "example/project", 7)
                self.assertFalse(api.calls)

    def test_reconcile_a_customized_ruleset_without_narrowing_it(self):
        api = FakeGitHub()
        settings.execute(api, "apply", "example/project")
        api.rule["conditions"]["ref_name"]["include"].append("refs/heads/release")
        api.calls.clear()
        with self.assertRaisesRegex(ValueError, "other refs"):
            settings.execute(api, "apply", "example/project")
        self.assertFalse(api.calls)

    def test_merged_deleted_branch_still_needs_unambiguous_proof(self):
        api = FakeGitHub()
        api.merged = True
        settings.qualify(api, api.root, 7, api.repo)
        api.associated_numbers.append(9)
        with self.assertRaisesRegex(ValueError, "uniquely"):
            settings.qualify(api, api.root, 7, api.repo)

    def test_existing_named_check_from_another_app_is_preserved(self):
        api = FakeGitHub()
        settings.execute(api, "apply", "example/project", 7)
        statuses = next(r["parameters"] for r in api.rule["rules"] if r["type"] == "required_status_checks")
        statuses["required_status_checks"][0]["integration_id"] = 123
        api.calls.clear()
        with self.assertRaisesRegex(ValueError, "another app"):
            settings.execute(api, "apply", "example/project", 7)
        self.assertFalse(api.calls)
