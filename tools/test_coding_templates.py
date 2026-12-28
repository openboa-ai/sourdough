"""Integrity tests for canonical multi-language coding contracts and native floor starter configs."""

from __future__ import annotations

import json
import pathlib
import tomllib
import unittest

import initialize

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
CODING_DIR = REPO_ROOT / "templates" / "coding"


class CodingTemplatesTests(unittest.TestCase):
    def test_all_markdown_coding_contracts_have_valid_managed_blocks(self) -> None:
        expected = {"python", "rust", "swift", "typescript"}
        found = {path.stem for path in CODING_DIR.glob("*.md") if path.name != "README.md"}
        self.assertTrue(expected <= found, f"Missing coding contracts: {expected - found}")
        for lang in sorted(found):
            with self.subTest(lang=lang):
                start, end, block = initialize.load_coding_contract(REPO_ROOT, lang)
                self.assertTrue(block.startswith(start))
                self.assertTrue(block.rstrip("\r\n").endswith(end))
                self.assertNotIn("PLR0915", block)
                self.assertNotIn("DEEP_MODULE_EXCEPTIONS", block)
                self.assertNotIn("<= 550", block)

    def test_starter_configs_parse_cleanly(self) -> None:
        pyproject = tomllib.loads(
            (CODING_DIR / "python-pyproject.toml").read_text(encoding="utf-8")
        )
        pylint_cfg = pyproject["tool"]["ruff"]["lint"]["pylint"]
        self.assertEqual(pylint_cfg["max-branches"], 12)
        self.assertNotIn("max-statements", pylint_cfg)
        self.assertEqual(pyproject["tool"]["ruff"]["lint"]["mccabe"]["max-complexity"], 10)
        ruff_select = set(pyproject["tool"]["ruff"]["lint"]["select"])
        self.assertTrue({"PGH003", "PGH004", "PT", "TID252", "BLE001"} <= ruff_select)
        self.assertFalse({"PLR0913", "PLR0915"} & ruff_select)
        self.assertTrue(pyproject["tool"]["mypy"]["strict"])

        tsconfig = json.loads((CODING_DIR / "typescript-tsconfig.json").read_text(encoding="utf-8"))
        opts = tsconfig["compilerOptions"]
        for flag in (
            "strict",
            "noUncheckedIndexedAccess",
            "exactOptionalPropertyTypes",
            "verbatimModuleSyntax",
            "erasableSyntaxOnly",
        ):
            self.assertIs(opts[flag], True)

        biome = json.loads((CODING_DIR / "typescript-biome.json").read_text(encoding="utf-8"))
        rules = biome["linter"]["rules"]
        self.assertEqual(rules["preset"], "recommended")
        self.assertEqual(rules["nursery"]["noFloatingPromises"], "error")
        self.assertEqual(rules["nursery"]["noMisusedPromises"], "error")
        self.assertEqual(rules["style"]["noDefaultExport"], "error")
        self.assertEqual(rules["suspicious"]["noSkippedTests"], "error")
        self.assertEqual(rules["suspicious"]["noFocusedTests"], "error")

        swiftlint = (CODING_DIR / "swift-swiftlint.yml").read_text(encoding="utf-8")
        self.assertIn("force_unwrapping: error", swiftlint)
        self.assertIn("cyclomatic_complexity:", swiftlint)
        self.assertNotIn("file_length:", swiftlint)

        rust_cargo = tomllib.loads((CODING_DIR / "rust-Cargo.toml").read_text(encoding="utf-8"))
        self.assertEqual(rust_cargo["workspace"]["resolver"], "3")
        self.assertEqual(rust_cargo["workspace"]["package"]["edition"], "2024")
        rust_lints = rust_cargo["workspace"]["lints"]["rust"]
        self.assertEqual(rust_lints["unsafe_code"], "forbid")
        self.assertNotIn("missing_docs", rust_lints)
        self.assertNotIn("rust_2018_idioms", rust_lints)
        clippy_lints = rust_cargo["workspace"]["lints"]["clippy"]
        for lint in (
            "unwrap_used",
            "expect_used",
            "panic",
            "indexing_slicing",
            "let_underscore_must_use",
            "float_cmp",
            "allow_attributes",
            "allow_attributes_without_reason",
            "undocumented_unsafe_blocks",
        ):
            self.assertEqual(clippy_lints[lint], "deny", f"Expected clippy.{lint} = deny")
        for forbidden in ("unwrap_in_result", "fallible_impl_from", "redundant_clone"):
            self.assertNotIn(forbidden, clippy_lints)
        self.assertEqual(clippy_lints["too_many_arguments"], "allow")
        self.assertEqual(clippy_lints["too_many_lines"], "allow")
        self.assertEqual(clippy_lints["cognitive_complexity"], "warn")

        rust_clippy = tomllib.loads((CODING_DIR / "rust-clippy.toml").read_text(encoding="utf-8"))
        self.assertEqual(rust_clippy["cognitive-complexity-threshold"], 15)
        self.assertIs(rust_clippy["allow-unwrap-in-tests"], True)
        self.assertIs(rust_clippy["allow-indexing-slicing-in-tests"], True)

        rust_fmt = tomllib.loads((CODING_DIR / "rust-rustfmt.toml").read_text(encoding="utf-8"))
        self.assertEqual(rust_fmt["edition"], "2024")
        self.assertEqual(rust_fmt["max_width"], 100)
        self.assertEqual(rust_fmt["newline_style"], "Unix")
        self.assertNotIn("use_try_shorthand", rust_fmt)

        hooks_cfg = (REPO_ROOT / "templates" / "hooks" / "lefthook.yml").read_text(encoding="utf-8")
        self.assertIn("glob_matcher: doublestar", hooks_cfg)
        self.assertIn("**/Cargo.lock", hooks_cfg)
        for tool_name in ("gitleaks", "check_pr_budget.py", "actionlint", "zizmor", "osv-scanner"):
            self.assertIn(tool_name, hooks_cfg)

        sec_snippet = (
            REPO_ROOT / "templates" / "workflows" / "security-jobs.yml.snippet"
        ).read_text(encoding="utf-8")
        self.assertIn("google/osv-scanner-action/osv-scanner-action@", sec_snippet)
        self.assertIn("--allow-no-lockfiles", sec_snippet)

        py_snippet = (
            REPO_ROOT / "templates" / "workflows" / "python-jobs.yml.snippet"
        ).read_text(encoding="utf-8")
        self.assertIn("--junitxml=", py_snippet)
        self.assertIn("skipped > 0", py_snippet)

        rust_snippet = (
            REPO_ROOT / "templates" / "workflows" / "rust-jobs.yml.snippet"
        ).read_text(encoding="utf-8")
        self.assertIn("needs.naming.outputs.run_rust == 'true'", rust_snippet)
        self.assertIn("dtolnay/rust-toolchain@", rust_snippet)
        self.assertIn("Swatinem/rust-cache@", rust_snippet)
        self.assertIn("cargo fmt --all -- --check", rust_snippet)
        self.assertIn("cargo clippy --workspace --all-targets --all-features --locked -- -D warnings", rust_snippet)
        self.assertIn("cargo doc --workspace --no-deps --all-features --locked", rust_snippet)
        self.assertIn("ignored > 0", rust_snippet)

        formal_snippet = (
            REPO_ROOT / "templates" / "workflows" / "formal-jobs.yml.snippet"
        ).read_text(encoding="utf-8")
        self.assertIn("needs.naming.outputs.run_formal == 'true'", formal_snippet)
        self.assertIn("actions/setup-node@", formal_snippet)
        self.assertIn("actions/setup-java@", formal_snippet)
        self.assertIn("774020b648a887f511d040fd564a8223c62a996b80f8dc50ea24d8630235be51", formal_snippet)
        self.assertIn("936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88", formal_snippet)
        self.assertIn("-metadir", formal_snippet)
        self.assertIn("error: Invariant violated", formal_snippet)
        self.assertIn('\n          for obs in "${observations[@]}"; do', formal_snippet)
        self.assertIn('\n          for mutant_step in "${mutant_steps[@]}"; do', formal_snippet)
        self.assertIn('if [[ "${#observations[@]}" -lt 1 || "${#mutant_steps[@]}" -lt 1 ]]; then', formal_snippet)


if __name__ == "__main__":
    unittest.main()
