"""Exercise the protected owner decision and subsequent agent work in a real consumer."""

import json
import shutil
import subprocess
import sys
import unittest

import check_design
import documents
import test_design as fixture

ARCH = """# Import design

**Status** Accepted · **Owner** Product · **Review** Decision 4

**Basis** [Purpose](../WHITEPAPER.md)

## Decision and scope

Local item import only.

```delegation
[import]
roots = ["src/items/"]
outcome = "Deduplicate the current import in arrival order."
preserve = "The original records never change."
escalate = "External writes and cross-batch identity."
```
"""
PROTECTED = """/.github/ @maintainer
/docs/ @maintainer
/tools/ @maintainer
/WHITEPAPER.md @maintainer
"""
OWNERS = PROTECTED + """# starter:delegated-changes
/docs/changes/import-*/spec.md
/docs/changes/import-*/test_*.py
# /starter:delegated-changes
"""
INDEX = "[Forms](../templates/docs/README.md)\n\n## Project records\n\n- [Architecture](architecture.md)\n"
PRODUCT = "src/items/importer.py"
TEST = fixture.ACCEPTANCE.replace(fixture.PRODUCT, PRODUCT)
NOTES = "### Implementation notes\n\nUse a set to remember encountered identities.\n\n"
PLAN = (fixture.BARE.replace(fixture.PRODUCT, PRODUCT).replace("## Failure and recovery", NOTES + "## Failure and recovery")
        .replace("\n\n", "\n\n**Status** Delegated · **Owner** import maintainers · **Review** architecture grant import\n\n"
                 "**Basis** [Purpose](../../../WHITEPAPER.md) · [Architecture](../../architecture.md)\n\n", 1))
ACTIVE = PLAN.replace('state = "planned"', 'state = "active"')


class DelegationTests(unittest.TestCase):
    def setUp(self):
        self.repo = fixture.DesignTests()
        self.addCleanup(self.repo.doCleanups)
        self.repo.setUp()
        self.root = self.repo.root
        self.grant = self.repo.commit({"docs/architecture.md": ARCH, ".github/CODEOWNERS": OWNERS,
                                       "docs/README.md": INDEX})

    def cli(self, *args, success=True):
        result = subprocess.run([sys.executable, "-IB", str(fixture.CHECKER), *args],
                                cwd=self.root, env=self.repo.environment, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0 if success else 1, result.stdout + result.stderr)
        return result.stdout

    def plan(self):
        return self.repo.commit({fixture.SPEC: PLAN, fixture.CASES: TEST})

    def test_one_grant_through_plan_revision_activation_and_repair(self):
        self.repo.check(self.repo.initial, accepted=True)
        self.assertEqual(self.cli("--owner-plan").strip(), OWNERS.removeprefix(PROTECTED).strip())
        self.assertEqual(json.loads(self.cli("--delegations"))["import"]["roots"], ["src/items/"])
        first = self.plan()
        self.repo.check(self.grant, accepted=True)
        improved = PLAN.replace("A repeated delivery", "A second delivery")
        revised = self.repo.commit({fixture.SPEC: improved})
        self.repo.check(first, accepted=True)
        (self.root / PRODUCT).parent.mkdir(parents=True, exist_ok=True)
        (self.root / PRODUCT).write_text(fixture.IMPLEMENTATION)
        self.repo.finish_fixture()
        self.assertEqual((self.root / fixture.SPEC).read_text(), check_design.activated_text(improved))
        active = self.repo.commit({PRODUCT: fixture.IMPLEMENTATION})
        self.repo.check(revised, accepted=True)
        note = check_design.activated_text(improved).replace("Use a set", "Use dictionary keys")
        last = self.repo.commit({fixture.SPEC: note})
        self.repo.check(active, accepted=True)
        self.repo.commit({PRODUCT: fixture.IMPLEMENTATION + "\n"})
        self.repo.check(last, accepted=True)
        self.cli("--review", "import-items")
        self.cli("--release")
        self.assertEqual((self.root / "docs/README.md").read_text(), INDEX)
        self.assertEqual((self.root / ".github/CODEOWNERS").read_text(), OWNERS)

    def test_scaffold_uses_committed_grant_and_leaves_index_alone(self):
        shutil.copytree(documents.ROOT / documents.FORMS, self.root / documents.FORMS)
        path = documents.create(self.root, "change", "import-items")
        body = (self.root / path).read_text()
        self.assertIn(check_design.delegated_header("import"), body)
        self.assertIn("[Architecture](../../architecture.md)", body)
        self.assertIn("### Implementation notes", body)
        self.assertEqual((self.root / "docs/README.md").read_text(), INDEX)
        (self.root / "docs/architecture.md").write_text(ARCH.replace("src/items/", "src/other/"))
        with self.assertRaisesRegex(ValueError, "Review changes"):
            documents.create(self.root, "change", "import-others")

    def test_no_grant_from_candidate_or_forged_acceptance(self):
        self.plan()
        self.repo.check(self.repo.initial, accepted=False)
        self.repo.commit({fixture.SPEC: PLAN.replace("Delegated", "Accepted")})
        self.repo.check(self.grant, accepted=False)

    def test_scope_cannot_expand_or_change_basis(self):
        for wrong in [PLAN.replace("src/items/", "src/items-old/"), PLAN.replace(PRODUCT, "src/items/v.schema.json"),
                      PLAN.replace("[Architecture](../../architecture.md)", ""),
                      PLAN.replace(PRODUCT, "src/items/.local/priv.py")]:
            with self.subTest(plan=wrong[:60]):
                self.repo.commit({fixture.SPEC: wrong, fixture.CASES: TEST})
                self.repo.check(self.grant, accepted=False)

    def test_no_self_activation_or_changed_contract(self):
        self.repo.commit({fixture.SPEC: ACTIVE, fixture.CASES: TEST, PRODUCT: fixture.IMPLEMENTATION})
        self.repo.check(self.grant, accepted=False)
        base = self.repo.git("rev-parse", "HEAD")
        self.repo.commit({fixture.SPEC: ACTIVE.replace("arrival order", "sorted order")})
        self.repo.check(base, accepted=False)
        self.repo.commit({fixture.SPEC: ACTIVE, fixture.CASES: TEST + "\n"})
        self.repo.check(base, accepted=False)

    def test_reject_broad_grants_or_owner_mismatch(self):
        for wrong in [ARCH.replace("Accepted", "Draft"), ARCH.replace("src/items/", "src/"),
                      ARCH.replace("src/items/", "docs/changes/"), ARCH.replace("src/items/", "src/*/"),
                      ARCH.replace("src/items/", "src/items/../"), ARCH.replace("Local item", "Other")
                      .replace('["src/items/"]', '["src/items/", "src/items/sub/"]')]:
            with self.assertRaises(ValueError):
                check_design.areas(wrong)
        self.repo.commit({".github/CODEOWNERS": OWNERS.replace("import-*", "*")})
        self.repo.check(self.grant, accepted=False)

    def test_suspend_restores_review_without_losing_history(self):
        plan = self.plan()
        suspended = ARCH.replace("[import]", "[import]\nsuspended = true")
        owners = PROTECTED + "# starter:delegated-changes\n# /starter:delegated-changes\n"
        self.repo.commit({"docs/architecture.md": suspended, ".github/CODEOWNERS": owners})
        self.repo.check(plan, accepted=True)
        self.repo.finish_fixture(False)
        self.assertEqual((self.root / fixture.SPEC).read_text(), PLAN)

    def test_existing_owner_decision_keeps_its_prefix(self):
        self.repo.commit({"docs/architecture.md": None, ".github/CODEOWNERS": PROTECTED})
        base = self.repo.commit({fixture.SPEC: fixture.PLANNED, fixture.CASES: fixture.ACCEPTANCE})
        arch = self.root / "docs/architecture.md"
        arch.write_text(ARCH)
        self.cli("--owner-plan", success=False)
        self.repo.commit({".github/CODEOWNERS": OWNERS})
        self.repo.check(base, accepted=False)
        other = ARCH.replace("[import]", "[batch]")
        self.repo.commit({"docs/architecture.md": other, ".github/CODEOWNERS": OWNERS.replace("import-", "batch-")})
        self.repo.check(base, accepted=True)

    def test_suspension_freezes_repairs_but_preserves_the_reviewed_contract(self):
        plan = self.plan()
        active = self.repo.commit({fixture.SPEC: ACTIVE, PRODUCT: fixture.IMPLEMENTATION})
        self.repo.check(plan, accepted=True)
        suspended = ARCH.replace("[import]", "[import]\nsuspended = true")
        owners = PROTECTED + "# starter:delegated-changes\n# /starter:delegated-changes\n"
        paused = self.repo.commit({"docs/architecture.md": suspended, ".github/CODEOWNERS": owners})
        self.repo.check(active, accepted=True)
        self.repo.commit({PRODUCT: fixture.IMPLEMENTATION + "\n"})
        self.repo.check(paused, accepted=False)
        opened = self.repo.commit({PRODUCT: fixture.IMPLEMENTATION, "docs/architecture.md": ARCH, ".github/CODEOWNERS": OWNERS})
        self.repo.check(paused, accepted=True)
        self.repo.commit({PRODUCT: fixture.IMPLEMENTATION + "\n"})
        self.repo.check(opened, accepted=True)

    def test_absent_grant_is_closed(self):
        self.repo.commit({"docs/architecture.md": None, ".github/CODEOWNERS": PROTECTED})
        base = self.repo.git("rev-parse", "HEAD")
        self.plan()
        self.repo.check(base, accepted=False)
        self.repo.finish_fixture(False)

    def test_scope_requires_an_exact_pair_and_a_unique_live_heading(self):
        body = ("# Imports\n\n**Status** Accepted in part · **Owner** Product · **Review** Decision 8 · "
                "**Scope** import-items#first-delivery, import-other#identity\n\n"
                "**Basis** [Purpose](../WHITEPAPER.md)\n\n## First delivery\n\n## Identity\n")
        documents.check_header("product", body, "docs/PRD.md")
        for key in ("import-items", "import-other", "import-new"):
            for anchor in ("first-delivery", "identity", ""):
                expected = (key, anchor) in {("import-items", "first-delivery"), ("import-other", "identity")}
                self.assertEqual(check_design.accepted(body, key, anchor), expected)
        self.assertFalse(check_design.accepted(body))
        self.assertFalse(check_design.has_purpose(body))
        with self.assertRaises(ValueError):
            check_design.areas(body + ARCH[ARCH.index("```delegation"):])
        for kind in ("change", "proposal", "decision", "whitepaper"):
            with self.assertRaises(ValueError):
                documents.check_header(kind, body, "docs/PRD.md")
        for broken in (body.replace(" in part", ""), body.replace("Decision 8", "pending"),
                       body.replace("import-items#", ""), body.replace("#identity", "#absent"),
                       body.replace("## Identity", "```md\n## Identity\n```"),
                       body + "\n## First delivery\n", body.replace("import-other#identity", "import-items#first-delivery")):
            with self.subTest(header=broken), self.assertRaises(ValueError):
                self.assertFalse(check_design.accepted(broken, "import-items", "first-delivery"))
                documents.check_header("product", broken, "docs/PRD.md")

    def test_delegated_plan_preserves_each_authorized_section_through_activation(self):
        path = "docs/PRD.md"
        source = ("# Imports\n\n**Status** Accepted in part · **Owner** Product · **Review** Decision 8 · "
                  "**Scope** import-items#first-delivery\n\n## First delivery\n\nKeep order.\n\n## Identity\n")
        base = self.repo.commit({path: source})
        link = " [Order](../../PRD.md#first%2Ddelivery)"
        plan = PLAN.replace("architecture.md)", "architecture.md)" + link)
        for wrong in (plan.replace("#first%2Ddelivery", ""), plan.replace(link, link + " [ID](../../PRD.md#identity)")):
            self.repo.commit({fixture.SPEC: wrong, fixture.CASES: TEST})
            self.repo.check(base, accepted=False)
            self.repo.finish_fixture(False)
        reviewed = self.repo.commit({fixture.SPEC: plan})
        self.repo.check(self.grant, accepted=False)
        self.repo.check(base, accepted=True)
        (self.root / path).write_text(source + "\nChanged\n")
        self.repo.finish_fixture(False)
        self.assertEqual((self.root / fixture.SPEC).read_text(), plan)
        (self.root / path).write_text(source)
        (self.root / PRODUCT).parent.mkdir(parents=True, exist_ok=True)
        (self.root / PRODUCT).write_text(fixture.IMPLEMENTATION)
        self.repo.finish_fixture()
        active = self.repo.commit({PRODUCT: fixture.IMPLEMENTATION})
        self.repo.check(reviewed, accepted=True)
        self.repo.commit({path: source.replace("import-items#", "import-other#")})
        self.repo.check(active, accepted=False)
        self.cli("--release", success=False)
