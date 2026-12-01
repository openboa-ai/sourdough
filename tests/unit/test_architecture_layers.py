"""AST architectural boundary tests enforcing strict 3-Zone isolation."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "sourdough"


def _imported_sourdough_top_modules(py_file: Path) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"))
    rel = py_file.relative_to(SRC_ROOT)
    rel_parts = rel.with_suffix("").parts
    pkg_parts = rel_parts[:-1] if rel_parts[-1] == "__init__" else rel_parts[:-1]
    imported: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "sqlite3":
                    imported.add("sqlite3")
                elif alias.name.startswith("sourdough."):
                    imported.add(alias.name.split(".")[1])
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level == 0:
                if mod == "sqlite3" or mod.startswith("sqlite3."):
                    imported.add("sqlite3")
                elif mod.startswith("sourdough."):
                    imported.add(mod.split(".")[1])
                elif mod == "sourdough":
                    for alias in node.names:
                        imported.add(alias.name)
            else:
                # Resolve relative import against package parts inside sourdough/.
                up = node.level - 1
                base = pkg_parts[: len(pkg_parts) - up] if up <= len(pkg_parts) else ()
                if mod:
                    full = base + tuple(mod.split("."))
                    if full:
                        imported.add(full[0])
                else:
                    for alias in node.names:
                        full = base + (alias.name,)
                        if full:
                            imported.add(full[0])
    return imported


def _referenced_identifiers(py_file: Path) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                names.add(alias.name)
    return names


class TestArchitectureLayers(unittest.TestCase):
    def test_foundation_never_imports_zones_or_composition(self) -> None:
        forbidden = {"agent", "company", "external", "resident", "cli", "smoke"}
        for py in sorted((SRC_ROOT / "foundation").rglob("*.py")):
            mods = _imported_sourdough_top_modules(py)
            leaks = mods & forbidden
            self.assertEqual(
                leaks,
                set(),
                f"{py.relative_to(SRC_ROOT)} illegally imports {sorted(leaks)}",
            )

    def test_agent_zone_has_zero_db_company_external_or_vault(self) -> None:
        forbidden = {
            "company",
            "external",
            "resident",
            "cli",
            "smoke",
            "sqlite3",
        }
        for py in sorted((SRC_ROOT / "agent").rglob("*.py")):
            mods = _imported_sourdough_top_modules(py)
            leaks = mods & forbidden
            self.assertEqual(
                leaks,
                set(),
                f"{py.relative_to(SRC_ROOT)} illegally imports {sorted(leaks)}",
            )
            ids = _referenced_identifiers(py)
            self.assertNotIn(
                "CompanyVault",
                ids,
                f"{py.relative_to(SRC_ROOT)} must never reference CompanyVault",
            )

    def test_company_zone_has_zero_agent_external_or_hardcoded_domain(self) -> None:
        forbidden = {"agent", "external", "resident", "cli", "smoke"}
        for py in sorted((SRC_ROOT / "company").rglob("*.py")):
            mods = _imported_sourdough_top_modules(py)
            leaks = mods & forbidden
            self.assertEqual(
                leaks,
                set(),
                f"{py.relative_to(SRC_ROOT)} illegally imports {sorted(leaks)}",
            )
            lowered = py.read_text(encoding="utf-8").lower()
            for banned in ("trading", "allow_paper", "paper_mode", "execution:"):
                self.assertNotIn(
                    banned,
                    lowered,
                    f"{py.relative_to(SRC_ROOT)} contains hardcoded domain term {banned!r}",
                )

    def test_external_zone_has_zero_agent_company_vault_or_rbac(self) -> None:
        forbidden = {"agent", "company", "resident", "cli", "smoke"}
        for py in sorted((SRC_ROOT / "external").rglob("*.py")):
            mods = _imported_sourdough_top_modules(py)
            leaks = mods & forbidden
            self.assertEqual(
                leaks,
                set(),
                f"{py.relative_to(SRC_ROOT)} illegally imports {sorted(leaks)}",
            )
            ids = _referenced_identifiers(py)
            for banned in (
                "CompanyVault",
                "evaluate_grant",
                "issue_grant",
                "AgentRunner",
            ):
                self.assertNotIn(
                    banned,
                    ids,
                    f"{py.relative_to(SRC_ROOT)} illegally references {banned}",
                )


if __name__ == "__main__":
    unittest.main()
