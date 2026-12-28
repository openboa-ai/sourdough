"""Prepare new acceptance cases only when a plan is being authored."""

import re

import check_design
from check_design import SLUG, require


def seed_cases(root, key):
    """Create only an unfinished suite. A missing observation must never be a baseline failure."""
    require(re.fullmatch(SLUG, key), "Use a change ID from docs/changes/.")
    folder = root / check_design.SPECS / key
    spec = folder / "spec.md"
    require(spec.is_file() and spec.resolve() == spec, "Choose a local change with a spec.md.")
    text = spec.read_text(encoding="utf-8")
    plan = check_design.parse(text, key)
    require(plan.state == "planned" and not check_design.accepted(text), "Only scaffold an unapproved proposal.")
    require(not any(folder.glob("test_*.py")), "The suite exists. Preserve its observations.")
    target = folder / "test_acceptance.py"
    methods = ["import unittest\n\n\nclass Acceptance(unittest.TestCase):"]
    for case in sorted(plan.cases):
        args = "self, value" if case in plan.inputs else "self"
        methods.append(f"    def test_{case}({args}):\n        raise NotImplementedError({case!r})")
    with target.open("x", encoding="utf-8") as file:
        file.write("\n\n".join(methods) + "\n")
    return target.relative_to(root)
