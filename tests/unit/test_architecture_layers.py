"""Architectural layer DAG, root cleanliness, private-boundary, and entry-point guards (Wave 4)."""

from __future__ import annotations

import ast
import importlib.metadata
import unittest
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sourdough.company.founding import FoundingTerms, found
from sourdough.ipc.projections.system import read_system_evals_projection
from sourdough.storage.contracts import OfflineEvaluatorReader
from sourdough.storage.schema import load_domain_pack

_SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "sourdough"

_EXPECTED_ROOT_FILES = frozenset({"__init__.py", "cli.py", "errors.py", "resident.py"})

_LAYER_BY_TOP: dict[str, int] = {
    # L0: stdlib-only primitives
    "errors": 0,
    "security": 0,
    # L1: storage kernel & durability
    "storage": 1,
    # L2: foundational domain kernels
    "finance": 2,
    "work": 2,
    "desk": 2,
    # L3: company OS domain logic
    "company": 3,
    "collaboration": 3,
    "learning": 3,
    "ops": 3,
    # L4: runtime execution, adapters, connectors
    "agent_runtime": 4,
    "connectors": 4,
    "runtime": 4,
    # L5: IPC projections, resident supervisor, CLI
    "ipc": 5,
    "resident": 5,
    "cli": 5,
    # Workloads (above Core)
    "trading": 6,
    "trials": 6,
}

_L0_SUBMODULES = frozenset({"storage.contracts"})


def _module_identity(path: Path) -> tuple[str, bool]:
    rel = path.relative_to(_SRC_ROOT).with_suffix("")
    parts = list(rel.parts)
    is_pkg = parts[-1] == "__init__"
    if is_pkg:
        parts = parts[:-1]
    return ".".join(parts), is_pkg


def _layer_for_module(mod: str) -> int:
    if not mod or mod in _L0_SUBMODULES:
        return 0
    top = mod.split(".", 1)[0]
    if top not in _LAYER_BY_TOP:
        raise AssertionError(f"Unclassified top-level module/package: {top!r}")
    return _LAYER_BY_TOP[top]


def _iter_runtime_imports(tree: ast.AST, *, include_lazy: bool):
    def _visit(node: ast.AST):
        if isinstance(node, ast.If):
            test = node.test
            if (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
                isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
            ):
                for branch in node.orelse:
                    yield from _visit(branch)
                return
        if not include_lazy and isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            return
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
        for child in ast.iter_child_nodes(node):
            yield from _visit(child)

    yield from _visit(tree)


def _resolve_targets(
    mod: str, is_pkg: bool, node: ast.Import | ast.ImportFrom
) -> list[str]:
    pkg_parts = mod.split(".") if is_pkg else mod.split(".")[:-1]
    targets: list[str] = []
    if isinstance(node, ast.ImportFrom):
        if node.level > 0:
            up = node.level - 1
            base = pkg_parts[: len(pkg_parts) - up] if up > 0 else pkg_parts
            resolved = ".".join([*base, node.module]) if node.module else ".".join(base)
            if not resolved:
                targets.extend(alias.name for alias in node.names)
            else:
                targets.append(resolved)
        elif node.module == "sourdough":
            targets.extend(alias.name for alias in node.names)
        elif node.module and node.module.startswith("sourdough."):
            targets.append(node.module[len("sourdough.") :])
    elif isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name.startswith("sourdough."):
                targets.append(alias.name[len("sourdough.") :])
    return targets


def _find_sccs(edges: dict[str, set[str]]) -> list[list[str]]:
    index = [0]
    stack: list[str] = []
    on_stack: set[str] = set()
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        indices[v] = lowlink[v] = index[0]
        index[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(edges.get(v, ())):
            if w not in edges:
                continue
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                sccs.append(sorted(comp))

    for v in sorted(edges):
        if v not in indices:
            strongconnect(v)
    return sccs


class ArchitectureLayerGuards(unittest.TestCase):
    def test_root_directory_contains_strictly_four_files(self) -> None:
        actual = {p.name for p in _SRC_ROOT.glob("*.py")}
        self.assertEqual(actual, _EXPECTED_ROOT_FILES)

        top_packages = {
            p.name
            for p in _SRC_ROOT.iterdir()
            if p.is_dir() and not p.name.startswith(("_", "."))
        }
        expected_packages = set(_LAYER_BY_TOP) - {"cli", "errors", "resident"}
        self.assertEqual(top_packages, expected_packages)

    def test_monoliths_are_split_into_focused_submodules(self) -> None:
        gov_files = {
            p.name for p in (_SRC_ROOT / "company" / "governance").glob("*.py")
        }
        self.assertEqual(
            gov_files,
            {
                "__init__.py",
                "access.py",
                "commands.py",
                "decisions.py",
                "messaging.py",
                "restrictions.py",
            },
        )
        hybrid_files = {p.name for p in (_SRC_ROOT / "runtime" / "hybrid").glob("*.py")}
        self.assertEqual(
            hybrid_files,
            {
                "__init__.py",
                "code_plane.py",
                "gate.py",
                "llm_plane.py",
                "model_plane.py",
                "types.py",
            },
        )

    def test_strict_six_layer_dag_and_zero_sccs(self) -> None:
        reverse_edges: list[str] = []
        top_edges: dict[str, set[str]] = defaultdict(set)
        all_edges: dict[str, set[str]] = defaultdict(set)

        all_mods: dict[str, tuple[Path, bool]] = {}
        for py in sorted(_SRC_ROOT.rglob("*.py")):
            mod, is_pkg = _module_identity(py)
            if mod:
                all_mods[mod] = (py, is_pkg)
                top_edges.setdefault(mod, set())
                all_edges.setdefault(mod, set())

        for mod, (py, is_pkg) in all_mods.items():
            src_layer = _layer_for_module(mod)
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            for include_lazy, graph in ((False, top_edges), (True, all_edges)):
                for node in _iter_runtime_imports(tree, include_lazy=include_lazy):
                    for target in _resolve_targets(mod, is_pkg, node):
                        if not target:
                            continue
                        top_name = target.split(".", 1)[0]
                        if top_name not in _LAYER_BY_TOP:
                            continue
                        tgt_layer = _layer_for_module(target)
                        if target in all_mods and target != mod:
                            graph[mod].add(target)
                        if include_lazy and tgt_layer > src_layer:
                            rel = py.relative_to(_SRC_ROOT).as_posix()
                            reverse_edges.append(
                                f"L{src_layer} {rel}:{node.lineno} -> L{tgt_layer} {target}"
                            )

        self.assertEqual(reverse_edges, [])
        self.assertEqual(_find_sccs(top_edges), [])
        self.assertEqual(_find_sccs(all_edges), [])

    def test_zero_cross_package_private_imports(self) -> None:
        violations: list[str] = []
        for py in sorted(_SRC_ROOT.rglob("*.py")):
            rel = py.relative_to(_SRC_ROOT).as_posix()
            parts = list(Path(rel).with_suffix("").parts)
            src_pkg = parts[0]
            cur_pkg_parts = parts[:-1]
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ImportFrom):
                    continue
                if node.level > 0:
                    up = node.level - 1
                    base = (
                        cur_pkg_parts[: len(cur_pkg_parts) - up]
                        if up > 0
                        else cur_pkg_parts
                    )
                    mod = (
                        ".".join([*base, node.module])
                        if node.module
                        else ".".join(base)
                    )
                else:
                    raw = node.module or ""
                    if not raw.startswith("sourdough"):
                        continue
                    mod = (
                        raw[len("sourdough.") :] if raw.startswith("sourdough.") else ""
                    )
                tgt_pkg = mod.split(".", 1)[0] if mod else ""
                if tgt_pkg and tgt_pkg != src_pkg:
                    for alias in node.names:
                        if alias.name.startswith("_") and alias.name != "__all__":
                            violations.append(
                                f"{rel}:{node.lineno}: from {mod} import {alias.name}"
                            )
        self.assertEqual(violations, [])

    def test_trading_schema_pack_lives_under_trading_and_ownership_is_core_only(
        self,
    ) -> None:
        self.assertFalse((_SRC_ROOT / "storage" / "schema" / "v1" / "trading").exists())
        trading_sql = sorted((_SRC_ROOT / "trading" / "schema" / "v1").glob("*.sql"))
        self.assertGreater(len(trading_sql), 0)
        pack = load_domain_pack("trading")
        self.assertEqual(pack.domain, "trading")
        self.assertEqual(len(pack.files), len(trading_sql))

        ownership_text = (_SRC_ROOT / "storage" / "ownership.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("trading/", ownership_text)
        self.assertNotIn("trials/", ownership_text)
        self.assertNotIn("trial_suite", ownership_text)

    def test_offline_evaluator_entry_point_and_graceful_degradation(self) -> None:
        eps = list(
            importlib.metadata.entry_points(group="sourdough.offline_evaluators")
        )
        self.assertTrue(any(ep.name == "trials" for ep in eps))
        reader = next(ep for ep in eps if ep.name == "trials").load()()
        self.assertIsInstance(reader, OfflineEvaluatorReader)

        with TemporaryDirectory(prefix="sd-arch-eval-") as tmp:
            root = Path(tmp)
            store = root / "company.sqlite"
            fake_eval_db = root / "evaluator.sqlite"
            fake_eval_db.write_bytes(b"not-a-db")
            receipt = found(
                store, FoundingTerms("arch-co", "charter-v1", "manage", "profile-v1")
            )
            with patch(
                "sourdough.ipc.projections.system._resolve_offline_evaluator_reader",
                return_value=None,
            ):
                payload, _seq = read_system_evals_projection(
                    store, receipt.company_id, evaluator_store=fake_eval_db
                )
            self.assertFalse(payload["offline_evaluator"]["connected"])
            self.assertEqual(payload["offline_evaluator"]["suites"], [])
            self.assertEqual(payload["rsi_transfer_summaries"], [])


if __name__ == "__main__":
    unittest.main()
