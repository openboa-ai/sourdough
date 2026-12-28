"""Upgrade one active legacy contract without reopening its behavior."""

import re
import unittest

import documents
import test_design as fixture

PURPOSE = "**Basis** [Purpose](../../../WHITEPAPER.md)"
HEADER = "**Status** Accepted · **Owner** Receiving · **Review** Decision R3\n\n" + PURPOSE
FORM = (documents.ROOT / "templates/docs/change.md").read_text(encoding="utf-8")
BODY = "```toml" + fixture.ACTIVE.split("```toml", 1)[1]
LEGACY = "# Import items\n\n" + BODY
CURRENT = "# Import items\n\n" + HEADER + "\n\n" + BODY


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        self.repo = fixture.DesignTests()
        self.addCleanup(self.repo.doCleanups)
        self.repo.setUp()

    def test_only_a_missing_header_can_be_added_once(self):
        base = self.repo.commit({fixture.SPEC: LEGACY, fixture.CASES: fixture.ACCEPTANCE,
                                 fixture.PRODUCT: fixture.IMPLEMENTATION})
        documents.check_text("change", FORM, CURRENT, fixture.SPEC)
        for wrong in (CURRENT.replace("Accepted", "Draft"), CURRENT + "Extra terms.\n",
                      CURRENT.replace("Decision R3", "-"), CURRENT.replace("Receiving", "unknown"),
                      CURRENT.replace("Import items", "Different promise"), CURRENT.replace("Decision R3", "Pending")):
            self.repo.commit({fixture.SPEC: wrong})
            self.repo.check(base, accepted=False)
        self.repo.commit({fixture.SPEC: CURRENT, fixture.PRODUCT: fixture.IMPLEMENTATION + "\n"})
        self.repo.check(base, accepted=False)
        migrated = self.repo.commit({fixture.SPEC: CURRENT, fixture.PRODUCT: fixture.IMPLEMENTATION})
        self.repo.check(base, accepted=True)
        self.repo.commit({fixture.SPEC: CURRENT.replace("Decision R3", "Decision R4")})
        self.repo.check(migrated, accepted=False)

    def test_wrapped_basis_cannot_skip_the_second_contract(self):
        name = "docs/interfaces/desk.md"
        wrapped = CURRENT.replace(PURPOSE, PURPOSE + "\n[Desk](../../interfaces/desk.md)")
        base = self.repo.commit({fixture.SPEC: wrapped.replace('state = "active"', 'state = "planned"'),
                                 fixture.CASES: fixture.ACCEPTANCE, name: "# Desk\n\n**Status** Draft\n"})
        self.repo.commit({fixture.SPEC: wrapped, fixture.PRODUCT: fixture.IMPLEMENTATION})
        self.repo.check(base, accepted=False)
        self.repo.commit({name: "# Desk\n\n" + HEADER.split("\n")[0] + "\n"})
        self.repo.check(base, accepted=False)
        plan = self.repo.commit({fixture.SPEC: wrapped.replace('state = "active"', 'state = "planned"'),
                                 fixture.PRODUCT: None})
        self.repo.commit({fixture.SPEC: wrapped, fixture.PRODUCT: fixture.IMPLEMENTATION})
        self.repo.check(plan, accepted=True)

    def test_multiline_prompt_still_requires_an_answer(self):
        section = re.search(r"(?s)## Outcome\n.*?(?=## Design)", FORM)[0]
        draft = CURRENT[:CURRENT.index("## Outcome")] + section + CURRENT[CURRENT.index("## Design"):]
        with self.assertRaisesRegex(ValueError, "completed prompts"):
            documents.check_text("change", FORM, draft, fixture.SPEC)
        documents.check_text("change", FORM, CURRENT + "\nLiteral `{name}`.\n```txt\n{one\ntwo}\n```\n", fixture.SPEC)
