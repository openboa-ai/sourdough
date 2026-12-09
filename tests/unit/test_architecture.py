"""Actionable AST architecture guard enforcing 3-tier DIP, pure-core rules, and Python ratchet."""

from __future__ import annotations

import ast
import json
import os
import pathlib
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "sourdough"
EXTERNAL_ROOT = REPO_ROOT / "external"
CLIENT_EXTERNAL_ROOT = REPO_ROOT / "apps" / "client" / "src" / "external"
EVALS_ROOT = REPO_ROOT / "evals"
TESTS_ROOT = REPO_ROOT / "tests"
TEMPLATES_ROOT = REPO_ROOT / "templates" / "founding"
STANDARDS_DOC = "docs/engineering/standards.md"
PYTHON_RATCHET_REL = "tools/quality/python_ratchet.json"
PYTHON_RATCHET_PATH = REPO_ROOT / PYTHON_RATCHET_REL
RATCHET_RUFF_SELECT = "S101,BLE001,ANN401,FBT,PLR0913"
RATCHET_RUFF_MAX_ARGS = 5
RATCHET_RULE_CODES: tuple[str, ...] = (
    "ANN401",
    "BLE001",
    "FBT001",
    "FBT002",
    "FBT003",
    "PLR0913",
    "S101",
    "domain_any_dict",
    "domain_raw_json",
)
_SHALLOW_SHARD_SUFFIXES: tuple[str, ...] = ("_ops.py", "_inputs.py")
_ANY_DICT_BASES = frozenset({"dict", "Dict", "Mapping", "MutableMapping"})
_RATCHET_RULE_FIXES: dict[str, str] = {
    "S101": "Replace runtime `assert` with an explicit check raising a typed SourdoughError.",
    "BLE001": "Catch narrow expected exceptions instead of bare `except Exception`.",
    "ANN401": "Replace `Any` with a concrete type, Protocol, typed union, or `object`.",
    "FBT001": "Make boolean function parameters keyword-only (after `*`).",
    "FBT002": "Make defaulted boolean parameters keyword-only (after `*`).",
    "FBT003": "Pass boolean arguments by keyword instead of positionally.",
    "PLR0913": "Keep parameter lists <= 5 by grouping cohesive inputs into a frozen dataclass.",
    "domain_any_dict": (
        "Replace `dict[str, Any]` / `Mapping[str, Any]` in domain modules with frozen "
        "dataclasses, typed DTOs, or Pydantic boundary models."
    ),
    "domain_raw_json": (
        "Parse and serialize JSON at the boundary/storage layer instead of calling "
        "`json.loads`/`json.dumps` inside domain modules."
    ),
}

TIER1_PACKAGES = frozenset({"runtime", "agent", "company"})
DB_MODULES = frozenset({"sqlite3", "sqlalchemy", "alembic"})
RAW_NET_MODULES = frozenset({"httpx", "urllib", "socket", "http.client"})
EXTERNAL_ALLOWED_SOURDOUGH_PREFIXES = (
    "sourdough.foundation.contracts",
    "sourdough.foundation.errors",
    "sourdough.foundation.ids",
)
PURE_DECISION_PREFIXES = (
    "company/governance/policy.py",
    "company/governance/pause.py",
    "company/events/",
    "company/ledger/",
)
POLICY_ROLE_FREE_PATHS = (
    "company/governance/policy.py",
    "company/governance/policy_service.py",
)
_HISTORICAL_TAG_RE = re.compile(r"\b(?:ADR-\d+|REQ-(?:[A-Z0-9]+-)?\d+)\b")
_DOMAIN_FORBIDDEN_TOKENS: tuple[str, ...] = (
    "nautilus_trader",
    "nautilus-arena",
    "nautilus_api_key",
    "nautilus_webhook_secret",
    "doughnut",
    "quant-hillclimb",
    "hillclimb",
    "paper_broker",
    "sharpe ratio",
    "sharpe_ratio",
    "brokerage",
)


def _diag(location: str, summary: str, fix: str) -> str:
    """Format a remediation-injecting architectural or ratchet diagnostic."""
    return f"{location}: {summary} HOW TO FIX: {fix} (see {STANDARDS_DOC})"


def _extract_imports(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.append((node.lineno, node.module))
            found.extend(
                (node.lineno, f"{node.module}.{alias.name}")
                for alias in node.names
                if alias.name != "*"
            )
    return found


def _matches(mod: str, prefix: str) -> bool:
    return mod == prefix or mod.startswith(f"{prefix}.")


def _check_foundation(rel: str, lineno: int, mod: str) -> str | None:
    forbidden = (
        "sourdough.sdk",
        "sourdough.runtime",
        "sourdough.agent",
        "sourdough.company",
        "sourdough.external",
        "sourdough.server",
        "sourdough.composition",
        "sourdough.cli",
        "tests",
        "evals",
    )
    if any(_matches(mod, bad) for bad in forbidden):
        return _diag(
            f"{rel}:{lineno}",
            f"Tier 0 foundation/ cannot import '{mod}'.",
            "Move shared abstractions into foundation/contracts/ and wire in server.py.",
        )
    if not rel.startswith("foundation/storage/") and any(_matches(mod, db) for db in DB_MODULES):
        return _diag(
            f"{rel}:{lineno}",
            f"Database driver '{mod}' is permitted only in foundation/storage/.",
            "Depend on StateStore / UnitOfWork Protocols in foundation/contracts/state.py.",
        )
    return None


def _check_sdk(rel: str, lineno: int, mod: str) -> str | None:
    top = mod.split(".", 1)[0]
    if _matches(mod, "sourdough.sdk") or top in sys.stdlib_module_names:
        return None
    return _diag(
        f"{rel}:{lineno}",
        f"Plane 2 sdk/ MUST stay Python stdlib-only (found '{mod}').",
        "Remove third-party and Plane 1 imports so sdk/ installs standalone inside sandboxes.",
    )


def _check_tier1(pkg: str, rel: str, lineno: int, mod: str) -> str | None:
    siblings = TIER1_PACKAGES - {pkg}
    for sib in siblings:
        if _matches(mod, f"sourdough.{sib}"):
            return _diag(
                f"{rel}:{lineno}",
                f"Tier 1 '{pkg}/' MUST NOT import sibling '{sib}/' ('{mod}').",
                "Define a Protocol in foundation/contracts/ and wire implementations in server.py.",
            )
    banned_common = (
        "sourdough.sdk",
        "sourdough.server",
        "sourdough.composition",
        "sourdough.cli",
        "tests",
        "evals",
    )
    if any(_matches(mod, b) for b in banned_common):
        return _diag(
            f"{rel}:{lineno}",
            f"Tier 1 '{pkg}/' cannot import '{mod}'.",
            "Depend only on foundation/contracts/ and wire cross-tier adapters in server.py.",
        )
    if any(_matches(mod, db) for db in DB_MODULES):
        return _diag(
            f"{rel}:{lineno}",
            f"'{pkg}/' cannot import DB driver '{mod}'.",
            "Use bounded-context Store Protocols from foundation/contracts/state.py.",
        )
    return _check_tier1_special(pkg, rel, lineno, mod)


def _check_tier1_special(pkg: str, rel: str, lineno: int, mod: str) -> str | None:
    if pkg in {"agent", "company"} and _matches(mod, "sourdough.foundation.storage"):
        return _diag(
            f"{rel}:{lineno}",
            f"'{pkg}/' cannot import foundation/storage/ directly ('{mod}').",
            "Depend on StateStore / UnitOfWork Protocols from foundation/contracts/state.py.",
        )
    if pkg in {"agent", "external"} and _matches(mod, "sourdough.foundation.contracts.secrets"):
        return _diag(
            f"{rel}:{lineno}",
            f"'{pkg}/' MUST remain secret-less (cannot import '{mod}').",
            "Receive opaque AuthContext or Plane 1 proxy credentials instead.",
        )
    if pkg == "external" and (
        any(_matches(mod, net) for net in RAW_NET_MODULES) or _matches(mod, "http.client")
    ):
        return _diag(
            f"{rel}:{lineno}",
            f"external/ MUST NOT open raw network sockets via '{mod}'.",
            "Use the injected SSRF-enforcing HttpClient Protocol from foundation/contracts/.",
        )
    return None


def _check_pure_decision_calls(rel: str, tree: ast.AST) -> list[str]:
    if not rel.startswith(PURE_DECISION_PREFIXES):
        return []
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id == "print":
            violations.append(
                _diag(
                    f"{rel}:{node.lineno}",
                    "Pure decision module cannot call print().",
                    "Emit structured events via structlog instead.",
                )
            )
        if isinstance(func, ast.Attribute) and func.attr in {"time", "time_ns", "now", "utcnow"}:
            owner = func.value.id if isinstance(func.value, ast.Name) else ""
            if owner in {"time", "datetime"}:
                violations.append(
                    _diag(
                        f"{rel}:{node.lineno}",
                        f"Pure decision module cannot call {owner}.{func.attr}().",
                        "Inject Clock from foundation/contracts/types.py instead.",
                    )
                )
    return violations


def _check_policy_role_free(rel: str, tree: ast.AST) -> list[str]:
    """Enforce that policy evaluation and service modules never inspect descriptive agent.role."""
    if rel not in POLICY_ROLE_FREE_PATHS:
        return []
    return [
        _diag(
            f"{rel}:{node.lineno}",
            f"{rel} MUST NOT reference '.role'.",
            "Authorize exclusively via Policy Engine statements and bindings.",
        )
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr == "role"
    ]


def _collect_wall_clock_aliases(tree: ast.AST) -> tuple[set[str], set[str], set[str], set[str]]:
    time_mods: set[str] = {"time"}
    time_fns: set[str] = set()
    dt_mods: set[str] = {"datetime"}
    dt_classes: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name
                if alias.name == "time":
                    time_mods.add(bound)
                elif alias.name == "datetime":
                    dt_mods.add(bound)
        elif isinstance(node, ast.ImportFrom) and node.module in {"time", "datetime"}:
            _record_wall_clock_from_import(node, time_fns, dt_classes)
    return time_mods, time_fns, dt_mods, dt_classes


def _record_wall_clock_from_import(
    node: ast.ImportFrom, time_fns: set[str], dt_classes: set[str]
) -> None:
    for alias in node.names:
        bound = alias.asname or alias.name
        if node.module == "time" and alias.name in {"time", "time_ns"}:
            time_fns.add(bound)
        elif node.module == "datetime" and alias.name in {"datetime", "date"}:
            dt_classes.add(bound)


def _wall_clock_call_label(
    node: ast.Call,
    time_mods: set[str],
    time_fns: set[str],
    dt_mods: set[str],
    dt_classes: set[str],
) -> str | None:
    func = node.func
    if isinstance(func, ast.Name) and func.id in time_fns:
        return f"{func.id}()"
    if not isinstance(func, ast.Attribute):
        return None
    if (
        func.attr in {"time", "time_ns"}
        and isinstance(func.value, ast.Name)
        and func.value.id in time_mods
    ):
        return f"{func.value.id}.{func.attr}()"
    if func.attr in {"now", "utcnow", "today"}:
        if isinstance(func.value, ast.Name) and func.value.id in dt_classes:
            return f"{func.value.id}.{func.attr}()"
        if (
            isinstance(func.value, ast.Attribute)
            and func.value.attr in {"datetime", "date"}
            and isinstance(func.value.value, ast.Name)
            and func.value.value.id in dt_mods
        ):
            return f"{func.value.value.id}.{func.value.attr}.{func.attr}()"
    return None


def _check_no_wall_clock_in_domain(rel: str, tree: ast.AST) -> list[str]:
    """Forbid direct wall-clock calls outside Clock across company/ and agent/."""
    if not rel.startswith(("company/", "agent/")):
        return []
    time_mods, time_fns, dt_mods, dt_classes = _collect_wall_clock_aliases(tree)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        label = _wall_clock_call_label(node, time_mods, time_fns, dt_mods, dt_classes)
        if label is not None:
            violations.append(
                _diag(
                    f"{rel}:{node.lineno}",
                    f"Direct wall-clock call {label} forbidden in domain/agent modules.",
                    "Inject Clock from foundation/contracts/types.py instead.",
                )
            )
    return violations


_COVERAGE_OBSERVE_METHODS = frozenset({"observe_bounded_query", "observe_bounded_list"})


def _is_bounded_limit_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Attribute):
        if func.attr in _COVERAGE_OBSERVE_METHODS:
            return False
        if func.attr == "limit":
            return True
    return any(kw.arg == "limit" for kw in node.keywords)


def _append_compound_roots(stmt: ast.stmt, roots: list[tuple[ast.AST, str | None]]) -> bool:
    if isinstance(stmt, (ast.If, ast.While, ast.For, ast.AsyncFor)):
        header = stmt.iter if isinstance(stmt, (ast.For, ast.AsyncFor)) else stmt.test
        roots.append((header, None))
        roots.extend(_iter_block_expr_roots(stmt.body))
        roots.extend(_iter_block_expr_roots(stmt.orelse))
        return True
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        for item in stmt.items:
            opt = item.optional_vars.id if isinstance(item.optional_vars, ast.Name) else None
            roots.append((item.context_expr, opt))
        roots.extend(_iter_block_expr_roots(stmt.body))
        return True
    if isinstance(stmt, (ast.Try, ast.TryStar)):
        roots.extend(_iter_block_expr_roots(stmt.body))
        for handler in stmt.handlers:
            roots.extend(_iter_block_expr_roots(handler.body))
        roots.extend(_iter_block_expr_roots(stmt.orelse))
        roots.extend(_iter_block_expr_roots(stmt.finalbody))
        return True
    if isinstance(stmt, ast.Match):
        roots.append((stmt.subject, None))
        for case in stmt.cases:
            if case.guard is not None:
                roots.append((case.guard, None))
            roots.extend(_iter_block_expr_roots(case.body))
        return True
    return False


def _iter_block_expr_roots(stmts: list[ast.stmt]) -> list[tuple[ast.AST, str | None]]:
    """Flatten compound blocks inside one scope into (expr_root, assigned_var) pairs."""
    roots: list[tuple[ast.AST, str | None]] = []
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if _append_compound_roots(stmt, roots):
            continue
        if isinstance(stmt, ast.Assign):
            target = (
                stmt.targets[0].id
                if len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)
                else None
            )
            roots.append((stmt.value, target))
        elif isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                target = stmt.target.id if isinstance(stmt.target, ast.Name) else None
                roots.append((stmt.value, target))
        else:
            roots.append((stmt, None))
    return roots


def _scan_expr_for_bounded_and_observed(
    expr_root: ast.AST,
    outer_var: str | None,
    bounded: list[tuple[int, str | None]],
    observed: list[tuple[int, set[str]]],
) -> None:
    stack: list[tuple[ast.AST, str | None]] = [(expr_root, outer_var)]
    while stack:
        node, cur_var = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.NamedExpr):
            walrus_var = node.target.id if isinstance(node.target, ast.Name) else cur_var
            stack.append((node.value, walrus_var))
            continue
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in _COVERAGE_OBSERVE_METHODS:
                names = {sub.id for sub in ast.walk(node) if isinstance(sub, ast.Name)}
                observed.append((node.lineno, names))
            elif _is_bounded_limit_call(node):
                bounded.append((node.lineno, cur_var))
        stack.extend((child, cur_var) for child in ast.iter_child_nodes(node))


def _collect_scope_bounded_and_observed(
    stmts: list[ast.stmt],
) -> tuple[list[tuple[int, str | None]], list[tuple[int, set[str]]]]:
    bounded: list[tuple[int, str | None]] = []
    observed: list[tuple[int, set[str]]] = []
    for expr_root, assigned_var in _iter_block_expr_roots(stmts):
        _scan_expr_for_bounded_and_observed(expr_root, assigned_var, bounded, observed)
    return bounded, observed


def _check_scorecard_coverage_observations(rel: str, tree: ast.AST) -> list[str]:
    """Ensure every bounded query in scorecard/intelligence reports to CoverageAccumulator."""
    if rel != "company/scorecard.py" and not rel.startswith("company/intelligence/"):
        return []
    violations: list[str] = []
    scopes: list[list[ast.stmt]] = []
    if isinstance(tree, ast.Module):
        scopes.append(tree.body)
    scopes.extend(
        node.body
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    )
    for stmts in scopes:
        bounded, observed = _collect_scope_bounded_and_observed(stmts)
        if not bounded:
            continue
        obs_names = set().union(*(names for _, names in observed)) if observed else set()
        for lineno, var_name in bounded:
            var_observed = var_name is not None and var_name in obs_names
            count_ok = len(observed) >= len(bounded)
            if not count_ok or (var_name is not None and not var_observed):
                violations.append(
                    _diag(
                        f"{rel}:{lineno}",
                        "Bounded query/limit in scorecard or intelligence module is unobserved.",
                        "Record it via CoverageAccumulator "
                        "(observe_bounded_query / observe_bounded_list).",
                    )
                )
    return violations


_FIELD_CALL_NAMES = frozenset({"field", "Field"})


def _is_constant_true(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _is_true_or_default_true(node: ast.AST | None) -> bool:
    if _is_constant_true(node):
        return True
    if not isinstance(node, ast.Call):
        return False
    fn = node.func
    is_field = (isinstance(fn, ast.Name) and fn.id in _FIELD_CALL_NAMES) or (
        isinstance(fn, ast.Attribute) and fn.attr in _FIELD_CALL_NAMES
    )
    if not is_field:
        return False
    if node.args and _is_constant_true(node.args[0]):
        return True
    return any(
        (kw.arg == "default" and _is_constant_true(kw.value))
        or (
            kw.arg == "default_factory"
            and isinstance(kw.value, ast.Lambda)
            and _is_constant_true(kw.value.body)
        )
        for kw in node.keywords
    )


def _check_args_completeness_defaults(rel: str, lineno: int, args: ast.arguments) -> list[str]:
    found: list[str] = []
    pos_args = args.posonlyargs + args.args
    offset = len(pos_args) - len(args.defaults)
    for arg, default in zip(pos_args[offset:], args.defaults, strict=True):
        if arg.arg == "completeness" and _is_true_or_default_true(default):
            found.append(f"{rel}:{lineno}: {_COMPLETENESS_MSG}")
    for arg, kw_default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        if arg.arg == "completeness" and _is_true_or_default_true(kw_default):
            found.append(f"{rel}:{lineno}: {_COMPLETENESS_MSG}")
    return found


_COMPLETENESS_MSG = (
    "Default completeness=True is forbidden. "
    f"HOW TO FIX: Derive coverage status explicitly via CoverageAccumulator. (see {STANDARDS_DOC})"
)


def _is_completeness_target(target: ast.AST) -> bool:
    return (isinstance(target, ast.Name) and target.id == "completeness") or (
        isinstance(target, ast.Attribute) and target.attr == "completeness"
    )


def _node_violates_completeness_true(node: ast.AST) -> bool:
    if (
        isinstance(node, ast.AnnAssign)
        and _is_completeness_target(node.target)
        and _is_true_or_default_true(node.value)
    ):
        return True
    if isinstance(node, ast.Assign) and _is_true_or_default_true(node.value):
        return any(_is_completeness_target(t) for t in node.targets)
    if isinstance(node, ast.Dict):
        return any(
            isinstance(k, ast.Constant) and k.value == "completeness" and _is_constant_true(v)
            for k, v in zip(node.keys, node.values, strict=True)
        )
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "dict"
        and any(kw.arg == "completeness" and _is_constant_true(kw.value) for kw in node.keywords)
    )


def _check_no_default_completeness_true(rel: str, tree: ast.AST) -> list[str]:
    """Forbid defaulting completeness=True in signatures, dataclass/model fields, or dicts."""
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            violations.extend(_check_args_completeness_defaults(rel, node.lineno, node.args))
        elif _node_violates_completeness_true(node):
            lineno = getattr(node, "lineno", 1)
            violations.append(f"{rel}:{lineno}: {_COMPLETENESS_MSG}")
    return violations


def _check_no_historical_tags(rel: str, source: str) -> list[str]:
    """Forbid embedded chronological ADR-* / REQ-* tags in runtime source and external drivers."""
    violations: list[str] = []
    for lineno, line in enumerate(source.splitlines(), start=1):
        violations.extend(
            _diag(
                f"{rel}:{lineno}",
                f"Embedded historical tag '{match.group(0)}' is forbidden in source/drivers.",
                "Describe the domain invariant directly without chronological tags.",
            )
            for match in _HISTORICAL_TAG_RE.finditer(line)
        )
    return violations


def _collect_mkdtemp_aliases(tree: ast.AST) -> tuple[set[str], set[str]]:
    tf_mods: set[str] = {"tempfile"}
    mk_fns: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "tempfile":
                    tf_mods.add(alias.asname or "tempfile")
        elif isinstance(node, ast.ImportFrom) and node.module == "tempfile":
            for alias in node.names:
                if alias.name == "mkdtemp":
                    mk_fns.add(alias.asname or "mkdtemp")
    return tf_mods, mk_fns


def check_test_no_bare_mkdtemp(rel: str, source: str) -> list[str]:
    """Forbid bare tempfile.mkdtemp(...) calls in tests/ (require tmp_path or context manager)."""
    tree = ast.parse(source, filename=rel)
    tf_mods, mk_fns = _collect_mkdtemp_aliases(tree)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_mkdtemp = (isinstance(func, ast.Name) and func.id in mk_fns) or (
            isinstance(func, ast.Attribute)
            and func.attr == "mkdtemp"
            and isinstance(func.value, ast.Name)
            and func.value.id in tf_mods
        )
        if is_mkdtemp:
            violations.append(
                _diag(
                    f"{rel}:{node.lineno}",
                    "Bare tempfile.mkdtemp() leaks temp dirs on test failure.",
                    "Use pytest tmp_path or `with tempfile.TemporaryDirectory():` instead.",
                )
            )
    return violations


def check_text_domain_neutrality(rel: str, text: str) -> list[str]:
    """Scan one text artifact for forbidden vertical-domain tokens."""
    lowered = text.lower()
    return [
        _diag(
            rel,
            f"Forbidden vertical-domain token '{tok}'.",
            "Keep core source, client, docs, tests, and evals domain-neutral.",
        )
        for tok in _DOMAIN_FORBIDDEN_TOKENS
        if tok in lowered
    ]


def _check_no_broad_suppress(rel: str, tree: ast.AST) -> list[str]:
    """Forbid silent contextlib.suppress(Exception|BaseException) in src/."""
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_suppress = (isinstance(func, ast.Name) and func.id == "suppress") or (
            isinstance(func, ast.Attribute) and func.attr == "suppress"
        )
        if not is_suppress:
            continue
        violations.extend(
            _diag(
                f"{rel}:{node.lineno}",
                f"Broad contextlib.suppress({arg.id}) hides operational failures.",
                "Suppress narrow expected errors (e.g. CancelledError, TimeoutError) "
                "or use explicit try/except with structlog warning.",
            )
            for arg in node.args
            if isinstance(arg, ast.Name) and arg.id in {"Exception", "BaseException"}
        )
    return violations


_SUBPROCESS_BLOCKING_FNS = frozenset({"run", "check_output", "check_call"})


def _collect_subprocess_aliases(tree: ast.AST) -> tuple[set[str], dict[str, str]]:
    mod_aliases: set[str] = {"subprocess"}
    fn_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "subprocess":
                    mod_aliases.add(alias.asname or "subprocess")
        elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            for alias in node.names:
                if alias.name in _SUBPROCESS_BLOCKING_FNS:
                    fn_aliases[alias.asname or alias.name] = alias.name
    return mod_aliases, fn_aliases


def _resolve_subprocess_call(
    node: ast.Call, mod_aliases: set[str], fn_aliases: dict[str, str]
) -> str | None:
    if (
        isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in mod_aliases
        and node.func.attr in _SUBPROCESS_BLOCKING_FNS
    ):
        return node.func.attr
    if isinstance(node.func, ast.Name):
        return fn_aliases.get(node.func.id)
    return None


def _check_subprocess_timeouts(rel: str, tree: ast.AST) -> list[str]:
    """Enforce that subprocess.{run,check_output,check_call} sets a non-None timeout=."""
    mod_aliases, fn_aliases = _collect_subprocess_aliases(tree)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        called_fn = _resolve_subprocess_call(node, mod_aliases, fn_aliases)
        if called_fn is None:
            continue
        timeout_kw = next((kw for kw in node.keywords if kw.arg == "timeout"), None)
        if timeout_kw is None or (
            isinstance(timeout_kw.value, ast.Constant) and timeout_kw.value.value is None
        ):
            violations.append(
                _diag(
                    f"{rel}:{node.lineno}",
                    f"subprocess.{called_fn}() is missing a non-None timeout.",
                    "Pass an explicit bounded `timeout=` keyword argument.",
                )
            )
    return violations


def _chain_has_attr(node: ast.AST, attr_name: str) -> bool:
    cur: ast.AST | None = node
    while isinstance(cur, ast.Call):
        if isinstance(cur.func, ast.Attribute) and cur.func.attr == attr_name:
            return True
        cur = cur.func.value if isinstance(cur.func, ast.Attribute) else None
    return False


def _root_var_name(node: ast.AST) -> str | None:
    cur: ast.AST | None = node
    while isinstance(cur, ast.Call) and isinstance(cur.func, ast.Attribute):
        cur = cur.func.value
    return cur.id if isinstance(cur, ast.Name) else None


def _select_is_scalar_aggregate(call: ast.Call, expr: ast.AST) -> bool:
    if _chain_has_attr(expr, "group_by"):
        return False
    for arg in call.args:
        for sub in ast.walk(arg):
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr in {"count", "sum", "max", "min"}
            ):
                return True
    return False


def _find_select_call(node: ast.AST, direct_select_names: set[str]) -> ast.Call | None:
    cur: ast.AST | None = node
    while isinstance(cur, ast.Call):
        if isinstance(cur.func, ast.Attribute) and cur.func.attr == "select":
            return cur
        if isinstance(cur.func, ast.Name) and cur.func.id in direct_select_names:
            return cur
        cur = cur.func.value if isinstance(cur.func, ast.Attribute) else None
    return None


_SINGLE_ROW_FETCHERS = frozenset(
    {"first", "one", "one_or_none", "scalar", "scalar_one", "scalar_one_or_none"}
)


def _iter_shallow_exprs(node: ast.AST) -> list[ast.AST]:
    """Walk child AST nodes without descending into nested function or class scopes."""
    out: list[ast.AST] = []
    stack: list[ast.AST] = [node]
    while stack:
        cur = stack.pop()
        out.append(cur)
        for child in ast.iter_child_nodes(cur):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            stack.append(child)
    return out


def _is_single_row_execute(stmt: ast.AST, exec_node: ast.Call) -> bool:
    for candidate in _iter_shallow_exprs(stmt):
        if (
            isinstance(candidate, ast.Call)
            and isinstance(candidate.func, ast.Attribute)
            and candidate.func.attr in _SINGLE_ROW_FETCHERS
            and exec_node in _iter_shallow_exprs(candidate)
        ):
            return True
    return False


@dataclass
class _SelectFlowState:
    select_vars: dict[str, tuple[int, bool]]
    limited_vars: set[str]
    subquery_vars: set[str]
    direct_select_names: set[str]

    def fork(self) -> _SelectFlowState:
        return _SelectFlowState(
            select_vars=dict(self.select_vars),
            limited_vars=set(self.limited_vars),
            subquery_vars=set(self.subquery_vars),
            direct_select_names=self.direct_select_names,
        )


def _record_subquery_uses(stmt: ast.AST, flow: _SelectFlowState) -> None:
    for node in _iter_shallow_exprs(stmt):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr in {"in_", "not_in"} and node.args and isinstance(node.args[0], ast.Name):
            flow.subquery_vars.add(node.args[0].id)
        elif node.func.attr == "subquery" and isinstance(node.func.value, ast.Name):
            flow.subquery_vars.add(node.func.value.id)


def _record_select_assign(stmt: ast.Assign, flow: _SelectFlowState) -> None:
    if len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
        return
    var = stmt.targets[0].id
    sel = _find_select_call(stmt.value, flow.direct_select_names)
    if sel is not None:
        flow.select_vars[var] = (sel.lineno, _select_is_scalar_aggregate(sel, stmt.value))
        flow.limited_vars.discard(var)
        flow.subquery_vars.discard(var)
        if _chain_has_attr(stmt.value, "limit"):
            flow.limited_vars.add(var)
        return
    if not isinstance(stmt.value, ast.Call):
        return
    root = _root_var_name(stmt.value)
    if root in flow.select_vars:
        lineno, is_agg = flow.select_vars[root]
        flow.select_vars[var] = (
            lineno,
            False if _chain_has_attr(stmt.value, "group_by") else is_agg,
        )
        if root in flow.limited_vars or _chain_has_attr(stmt.value, "limit"):
            flow.limited_vars.add(var)
        else:
            flow.limited_vars.discard(var)
    elif _chain_has_attr(stmt.value, "limit"):
        flow.limited_vars.add(var)


def _check_execute_in_stmt(
    rel: str, stmt: ast.AST, flow: _SelectFlowState, violations: list[str]
) -> None:
    for node in _iter_shallow_exprs(stmt):
        if (
            not isinstance(node, ast.Call)
            or not isinstance(node.func, ast.Attribute)
            or node.func.attr != "execute"
            or not node.args
            or _is_single_row_execute(stmt, node)
        ):
            continue
        exec_arg = node.args[0]
        sel = _find_select_call(exec_arg, flow.direct_select_names)
        if sel is not None:
            if not _select_is_scalar_aggregate(sel, exec_arg) and not _chain_has_attr(
                exec_arg, "limit"
            ):
                violations.append(
                    _diag(
                        f"{rel}:{sel.lineno}",
                        "Multi-row inline sa.select() lacks .limit(...).",
                        "Bound storage reads with an explicit limit or MAX_STORAGE_ROWS.",
                    )
                )
            continue
        root = _root_var_name(exec_arg)
        info = flow.select_vars.get(root) if root is not None else None
        if root is None or info is None:
            continue
        is_limited = root in flow.limited_vars or _chain_has_attr(exec_arg, "limit")
        is_agg = info[1] and not _chain_has_attr(exec_arg, "group_by")
        if not is_limited and root not in flow.subquery_vars and not is_agg:
            violations.append(
                _diag(
                    f"{rel}:{info[0]}",
                    f"Multi-row sa.select() '{root}' lacks .limit(...).",
                    "Bound storage reads with an explicit limit or MAX_STORAGE_ROWS.",
                )
            )


def _check_stmt_block(
    rel: str, stmts: list[ast.stmt], flow: _SelectFlowState, violations: list[str]
) -> None:
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        _record_subquery_uses(stmt, flow)
        if isinstance(stmt, ast.Assign):
            _record_select_assign(stmt, flow)
        elif isinstance(stmt, ast.If):
            b_flow, e_flow = flow.fork(), flow.fork()
            _check_stmt_block(rel, stmt.body, b_flow, violations)
            _check_stmt_block(rel, stmt.orelse, e_flow, violations)
            flow.select_vars.update(b_flow.select_vars)
            flow.select_vars.update(e_flow.select_vars)
            both_limited = b_flow.limited_vars & e_flow.limited_vars
            flow.limited_vars.intersection_update(both_limited)
            flow.limited_vars.update(both_limited)
            flow.subquery_vars.update(b_flow.subquery_vars & e_flow.subquery_vars)
            continue
        elif isinstance(stmt, (ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While)):
            _check_stmt_block(rel, stmt.body, flow, violations)
            if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)) and stmt.orelse:
                _check_stmt_block(rel, stmt.orelse, flow.fork(), violations)
            continue
        elif isinstance(stmt, ast.Try):
            _check_stmt_block(rel, stmt.body, flow, violations)
            for handler in stmt.handlers:
                _check_stmt_block(rel, handler.body, flow.fork(), violations)
            _check_stmt_block(rel, stmt.orelse, flow, violations)
            _check_stmt_block(rel, stmt.finalbody, flow, violations)
            continue
        _check_execute_in_stmt(rel, stmt, flow, violations)


def _check_storage_select_limits(rel: str, tree: ast.AST) -> list[str]:
    """Enforce that multi-row sa.select() in foundation/storage/stores_*.py calls .limit()."""
    if not (rel.startswith("foundation/storage/stores_") and rel.endswith(".py")):
        return []
    direct_select_names: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module
            and node.module.startswith("sqlalchemy")
        ):
            for alias in node.names:
                if alias.name == "select":
                    direct_select_names.add(alias.asname or "select")
    violations: list[str] = []
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            flow = _SelectFlowState({}, set(), set(), direct_select_names)
            _check_stmt_block(rel, fn.body, flow, violations)
    return violations


def _check_external_import(rel: str, lineno: int, mod: str) -> str | None:
    """Enforce strict one-way DIP on top-level external/: Tier-0 contracts/errors/ids only."""
    if (
        _matches(mod, "sourdough.foundation.contracts.secrets")
        or mod == "sourdough.foundation.contracts.SecretStore"
    ):
        return _diag(
            f"{rel}:{lineno}",
            f"external/ MUST remain secret-less (cannot import '{mod}').",
            "Receive opaque AuthContext instead.",
        )
    if any(_matches(mod, net) for net in RAW_NET_MODULES):
        return _diag(
            f"{rel}:{lineno}",
            f"external/ MUST NOT open raw network sockets via '{mod}'.",
            "Use the injected SSRF-enforcing HttpClient Protocol from foundation/contracts/.",
        )
    if _matches(mod, "subprocess"):
        return _diag(
            f"{rel}:{lineno}",
            f"external/ MUST NOT spawn subprocesses ('{mod}').",
            "Perform I/O through injected Plane 1 connector protocols instead.",
        )
    if any(_matches(mod, db) for db in DB_MODULES):
        return _diag(
            f"{rel}:{lineno}",
            f"external/ MUST NOT access databases directly ('{mod}').",
            "Keep external drivers stateless and persist state through Plane 1.",
        )
    if _matches(mod, "external") or _matches(mod, "pydantic"):
        return None
    if any(_matches(mod, ok) for ok in EXTERNAL_ALLOWED_SOURDOUGH_PREFIXES):
        return None
    top = mod.split(".", 1)[0]
    if top in sys.stdlib_module_names and top != "subprocess":
        return None
    return _diag(
        f"{rel}:{lineno}",
        f"Top-level external/ cannot import '{mod}'.",
        "Restrict imports to stdlib (no raw net/subprocess/sqlite), pydantic, external.*, "
        "and sourdough.foundation.{contracts (except secrets), errors, ids}.",
    )


def check_external_violations(rel: str, source: str) -> list[str]:
    """Validate one relative path under top-level external/ against all boundary rules."""
    prefixed = rel if rel.startswith("external/") else f"external/{rel}"
    violations: list[str] = []
    tree = ast.parse(source, filename=prefixed)
    for lineno, mod in _extract_imports(tree):
        err = _check_external_import(prefixed, lineno, mod)
        if err:
            violations.append(err)
    violations.extend(_check_no_broad_suppress(prefixed, tree))
    violations.extend(_check_no_historical_tags(prefixed, source))
    return violations


def _check_tier2_entrypoint(rel: str, lineno: int, mod: str) -> str | None:
    forbidden = ("tests", "evals", "sourdough.sdk", "external", "sourdough.external")
    if any(_matches(mod, b) for b in forbidden):
        return _diag(
            f"{rel}:{lineno}",
            f"Production entrypoint cannot import '{mod}'.",
            "Discover external connectors via entry_points and keep test/eval code out of src/.",
        )
    if any(_matches(mod, db) for db in DB_MODULES):
        return _diag(
            f"{rel}:{lineno}",
            f"Tier 2 '{rel}' MUST NOT import DB driver '{mod}' directly.",
            "Use sourdough.foundation.storage or the :8080 Admin API instead.",
        )
    if rel == "composition.py" and any(
        _matches(mod, b) for b in ("sourdough.server", "sourdough.cli")
    ):
        return _diag(
            f"{rel}:{lineno}",
            f"Composition helper composition.py MUST stay acyclic and cannot import '{mod}'.",
            "Keep composition.py strictly downstream of server.py and cli.py.",
        )
    if rel == "cli.py" and any(
        _matches(mod, b) for b in ("sourdough.server", "sourdough.composition")
    ):
        return _diag(
            f"{rel}:{lineno}",
            f"Operator cli.py cannot import '{mod}'.",
            "Talk to the running server strictly over the :8080 Admin API.",
        )
    return None


def _check_shallow_shard_filename(rel: str) -> list[str]:
    """Reject shallow wrapper shard filenames (*_ops.py, *_inputs.py) under src/sourdough/."""
    name = pathlib.PurePosixPath(rel).name
    if name.endswith(_SHALLOW_SHARD_SUFFIXES):
        return [
            _diag(
                rel,
                f"Shallow shard filename '{name}' (*_ops.py / *_inputs.py) is forbidden.",
                "Organize cohesive modules by bounded context: fold into the owning domain "
                "module or rename after the bounded context.",
            )
        ]
    return []


def check_source_violations(rel: str, source: str) -> list[str]:
    """Validate one relative path under src/sourdough/ against all architecture rules."""
    violations = _check_shallow_shard_filename(rel)

    tree = ast.parse(source, filename=rel)
    top = rel.split("/", 1)[0]
    for lineno, mod in _extract_imports(tree):
        if _matches(mod, "external") or _matches(mod, "sourdough.external"):
            violations.append(
                _diag(
                    f"{rel}:{lineno}",
                    f"Core src/sourdough/ MUST NEVER import '{mod}'.",
                    "Discover external plugins via entry_points(group='sourdough.connectors').",
                )
            )
            continue
        err: str | None = None
        if top == "foundation":
            err = _check_foundation(rel, lineno, mod)
        elif top == "sdk":
            err = _check_sdk(rel, lineno, mod)
        elif top in TIER1_PACKAGES:
            err = _check_tier1(top, rel, lineno, mod)
        elif rel in {"server.py", "composition.py", "cli.py"}:
            err = _check_tier2_entrypoint(rel, lineno, mod)
        if err:
            violations.append(err)

    violations.extend(_check_pure_decision_calls(rel, tree))
    violations.extend(_check_policy_role_free(rel, tree))
    violations.extend(_check_no_wall_clock_in_domain(rel, tree))
    violations.extend(_check_scorecard_coverage_observations(rel, tree))
    violations.extend(_check_no_default_completeness_true(rel, tree))
    violations.extend(_check_no_broad_suppress(rel, tree))
    violations.extend(_check_subprocess_timeouts(rel, tree))
    violations.extend(_check_storage_select_limits(rel, tree))
    violations.extend(_check_no_historical_tags(rel, source))
    return violations


def _collect_any_aliases(tree: ast.AST) -> set[str]:
    any_names: set[str] = {"Any"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in {"typing", "typing_extensions"}:
            for alias in node.names:
                if alias.name == "Any":
                    any_names.add(alias.asname or "Any")
    return any_names


def _is_any_dict_subscript(node: ast.AST, any_names: set[str]) -> bool:
    if not isinstance(node, ast.Subscript):
        return False
    if isinstance(node.value, ast.Name):
        base = node.value.id
    elif isinstance(node.value, ast.Attribute):
        base = node.value.attr
    else:
        return False
    if base not in _ANY_DICT_BASES:
        return False
    if not isinstance(node.slice, ast.Tuple) or len(node.slice.elts) != 2:
        return False
    key_node, val_node = node.slice.elts
    is_str_key = isinstance(key_node, ast.Name) and key_node.id == "str"
    is_any_val = (isinstance(val_node, ast.Name) and val_node.id in any_names) or (
        isinstance(val_node, ast.Attribute) and val_node.attr == "Any"
    )
    return is_str_key and is_any_val


def _collect_json_aliases(tree: ast.AST) -> tuple[set[str], set[str]]:
    json_mods: set[str] = {"json"}
    json_fns: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "json":
                    json_mods.add(alias.asname or "json")
        elif isinstance(node, ast.ImportFrom) and node.module == "json":
            for alias in node.names:
                if alias.name in {"loads", "dumps"}:
                    json_fns.add(alias.asname or alias.name)
    return json_mods, json_fns


def _is_raw_json_call(node: ast.Call, json_mods: set[str], json_fns: set[str]) -> bool:
    func = node.func
    if isinstance(func, ast.Name) and func.id in json_fns:
        return True
    return (
        isinstance(func, ast.Attribute)
        and func.attr in {"loads", "dumps"}
        and isinstance(func.value, ast.Name)
        and func.value.id in json_mods
    )


def count_domain_ast_ratchet_in_source(rel: str, source: str) -> dict[str, int]:
    """Count domain_any_dict and domain_raw_json occurrences in one company/ or agent/ module."""
    tree = ast.parse(source, filename=rel)
    any_names = _collect_any_aliases(tree)
    json_mods, json_fns = _collect_json_aliases(tree)
    any_dict_count = 0
    raw_json_count = 0
    for node in ast.walk(tree):
        if _is_any_dict_subscript(node, any_names):
            any_dict_count += 1
        elif isinstance(node, ast.Call) and _is_raw_json_call(node, json_mods, json_fns):
            raw_json_count += 1
    out: dict[str, int] = {}
    if any_dict_count:
        out["domain_any_dict"] = any_dict_count
    if raw_json_count:
        out["domain_raw_json"] = raw_json_count
    return out


def collect_ruff_ratchet_counts(repo_root: pathlib.Path = REPO_ROOT) -> dict[str, dict[str, int]]:
    """Run Ruff ratchet checks directly (no overlay config) across src/ and external/."""
    targets = [name for name in ("src", "external") if (repo_root / name).exists()]
    if not targets:
        return {}
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--select",
            RATCHET_RUFF_SELECT,
            "--config",
            f"lint.pylint.max-args={RATCHET_RUFF_MAX_ARGS}",
            "--output-format",
            "json",
            "--no-cache",
            *targets,
        ],
        cwd=repo_root,
        capture_output=True,
        check=False,
        text=True,
        timeout=60.0,
    )
    if proc.returncode not in (0, 1):
        raise RuntimeError(
            _diag(
                PYTHON_RATCHET_REL,
                f"Ruff ratchet invocation failed (exit {proc.returncode}): {proc.stderr.strip()}",
                "Fix the Ruff configuration or syntax error before re-running.",
            )
        )
    payload = json.loads(proc.stdout or "[]")
    resolved_root = repo_root.resolve()
    counts: dict[str, dict[str, int]] = {}
    for item in payload:
        raw_code = item.get("code")
        filename = str(item.get("filename") or "")
        if not isinstance(raw_code, str) or not raw_code or not filename:
            msg = str(item.get("message") or "uncoded Ruff diagnostic")
            raise RuntimeError(
                _diag(
                    filename or PYTHON_RATCHET_REL,
                    f"Ruff emitted an uncoded diagnostic during ratchet scan: {msg}",
                    "Fix the underlying Python syntax or parse error.",
                )
            )
        rel = pathlib.Path(filename).resolve().relative_to(resolved_root).as_posix()
        file_counts = counts.setdefault(rel, {})
        file_counts[raw_code] = file_counts.get(raw_code, 0) + 1
    return counts


def collect_domain_ast_ratchet_counts(
    repo_root: pathlib.Path = REPO_ROOT,
) -> dict[str, dict[str, int]]:
    """Collect domain_any_dict and domain_raw_json counts under company/ and agent/."""
    counts: dict[str, dict[str, int]] = {}
    sourdough_dir = repo_root / "src" / "sourdough"
    for pkg in ("company", "agent"):
        pkg_dir = sourdough_dir / pkg
        if not pkg_dir.is_dir():
            continue
        for path in sorted(pkg_dir.rglob("*.py")):
            rel = path.relative_to(repo_root).as_posix()
            file_counts = count_domain_ast_ratchet_in_source(rel, path.read_text(encoding="utf-8"))
            if file_counts:
                counts[rel] = file_counts
    return counts


def collect_python_ratchet_counts(
    repo_root: pathlib.Path = REPO_ROOT,
) -> dict[str, dict[str, int]]:
    """Merge Ruff ratchet counts and domain AST ratchet counts into canonical sorted form."""
    merged = collect_ruff_ratchet_counts(repo_root)
    for rel, ast_counts in collect_domain_ast_ratchet_counts(repo_root).items():
        bucket = merged.setdefault(rel, {})
        for rule, count in ast_counts.items():
            bucket[rule] = bucket.get(rule, 0) + count
    return {rel: dict(sorted(rules.items())) for rel, rules in sorted(merged.items()) if rules}


def build_python_ratchet_document(
    counts: Mapping[str, Mapping[str, int]],
) -> dict[str, object]:
    """Serialize canonical python_ratchet.json payload with total_violations checksum."""
    normalized: dict[str, dict[str, int]] = {
        rel: {rule: int(n) for rule, n in sorted(rules.items()) if int(n) > 0}
        for rel, rules in sorted(counts.items())
    }
    normalized = {rel: rules for rel, rules in normalized.items() if rules}
    total = sum(n for rules in normalized.values() for n in rules.values())
    return {
        "schema_version": 1,
        "rules": list(RATCHET_RULE_CODES),
        "total_violations": total,
        "files": normalized,
    }


_ALL_ZERO_SHA_RE = re.compile(r"^0+$")


def _is_valid_ratchet_file_key(rel: str) -> bool:
    if "\\" in rel or rel.startswith("/"):
        return False
    parts = pathlib.PurePosixPath(rel).parts
    if not parts or ".." in parts:
        return False
    return rel.startswith(("src/", "external/")) and rel.endswith(".py")


def _parse_ratchet_rules(
    baseline: Mapping[str, object],
    errors: list[str],
    *,
    enforce_exact_rules: bool,
) -> set[str]:
    rules = baseline.get("rules")
    if enforce_exact_rules:
        if rules != list(RATCHET_RULE_CODES):
            errors.append(
                _diag(
                    PYTHON_RATCHET_REL,
                    "Ratchet rule list does not match canonical RATCHET_RULE_CODES.",
                    f"Set rules to {list(RATCHET_RULE_CODES)!r}.",
                )
            )
        return set(RATCHET_RULE_CODES)
    if (
        not isinstance(rules, list)
        or not rules
        or not all(isinstance(r, str) and r for r in rules)
        or len(set(rules)) != len(rules)
    ):
        errors.append(
            _diag(
                PYTHON_RATCHET_REL,
                "Base ratchet 'rules' must be a non-empty list of unique rule codes.",
                f"Repair 'rules' in {PYTHON_RATCHET_REL}.",
            )
        )
        return set(RATCHET_RULE_CODES)
    return set(rules)


def _parse_ratchet_files(
    baseline: object,
    errors: list[str],
    *,
    enforce_exact_rules: bool = True,
) -> dict[str, dict[str, int]]:
    if not isinstance(baseline, Mapping):
        errors.append(
            _diag(
                PYTHON_RATCHET_REL,
                f"Ratchet document must be a JSON object, got {type(baseline).__name__}.",
                f"Restore canonical JSON structure in {PYTHON_RATCHET_REL}.",
            )
        )
        return {}
    if baseline.get("schema_version") != 1:
        errors.append(
            _diag(
                PYTHON_RATCHET_REL,
                f"Unsupported schema_version: {baseline.get('schema_version')!r}.",
                "Set schema_version to 1.",
            )
        )
    allowed_rules = _parse_ratchet_rules(baseline, errors, enforce_exact_rules=enforce_exact_rules)
    raw_files = baseline.get("files")
    if not isinstance(raw_files, Mapping):
        errors.append(
            _diag(
                PYTHON_RATCHET_REL,
                "Missing or invalid 'files' mapping.",
                "Record per-file rule violation counts under 'files'.",
            )
        )
        return {}
    parsed: dict[str, dict[str, int]] = {}
    for rel, rule_map in raw_files.items():
        if not isinstance(rel, str) or not isinstance(rule_map, Mapping):
            errors.append(
                _diag(
                    PYTHON_RATCHET_REL,
                    f"Malformed baseline entry for {rel!r}.",
                    "Map POSIX file paths to {rule: positive_int}.",
                )
            )
            continue
        if not _is_valid_ratchet_file_key(rel):
            errors.append(
                _diag(
                    f"{PYTHON_RATCHET_REL} ({rel})",
                    f"Out-of-scope or non-POSIX file key '{rel}'.",
                    "Restrict ratchet keys to POSIX .py paths under 'src/' or 'external/'.",
                )
            )
        if not rule_map:
            errors.append(
                _diag(
                    f"{PYTHON_RATCHET_REL} ({rel})",
                    "Empty file entry is forbidden once all debt is zeroed.",
                    f"Remove '{rel}' from 'files' in {PYTHON_RATCHET_REL}.",
                )
            )
            continue
        parsed[rel] = _parse_file_rule_counts(rel, rule_map, errors, allowed_rules=allowed_rules)
    return parsed


def _parse_file_rule_counts(
    rel: str,
    rule_map: Mapping[object, object],
    errors: list[str],
    *,
    allowed_rules: set[str],
) -> dict[str, int]:
    out: dict[str, int] = {}
    for rule, count in rule_map.items():
        if (
            not isinstance(rule, str)
            or rule not in allowed_rules
            or isinstance(count, bool)
            or not isinstance(count, int)
            or count <= 0
        ):
            errors.append(
                _diag(
                    f"{PYTHON_RATCHET_REL} ({rel})",
                    f"Invalid ratchet count entry {rule!r}: {count!r}.",
                    "Use known rule codes with positive integer counts (remove 0 entries).",
                )
            )
            continue
        out[rule] = count
    return out


def check_ratchet_parity(
    baseline: object,
    actual_files: Mapping[str, Mapping[str, int]],
) -> list[str]:
    """Enforce checksum integrity, zero unlisted debt, and exact working-tree ratchet parity."""
    errors: list[str] = []
    if not isinstance(baseline, Mapping):
        _parse_ratchet_files(baseline, errors)
        return errors
    base_files = _parse_ratchet_files(baseline, errors, enforce_exact_rules=True)
    computed_total = sum(n for rules in base_files.values() for n in rules.values())
    declared_total = baseline.get("total_violations")
    if isinstance(declared_total, bool) or declared_total != computed_total:
        errors.append(
            _diag(
                PYTHON_RATCHET_REL,
                f"total_violations checksum mismatch (declared={declared_total!r}, "
                f"computed={computed_total}).",
                f"Update total_violations in {PYTHON_RATCHET_REL} to {computed_total}.",
            )
        )

    for rel in sorted(set(base_files) | set(actual_files)):
        base_rules = base_files.get(rel, {})
        act_rules = actual_files.get(rel, {})
        unlisted = rel not in base_files
        for rule in sorted(set(base_rules) | set(act_rules)):
            base_n = base_rules.get(rule, 0)
            act_n = act_rules.get(rule, 0)
            if act_n > base_n:
                scope_note = " (unlisted file MUST have 0 violations)" if unlisted else ""
                rule_fix = _RATCHET_RULE_FIXES.get(rule, "Fix the ratchet violation.")
                errors.append(
                    _diag(
                        f"{rel} [{rule}]",
                        f"Ratchet regression{scope_note}: actual={act_n} > baseline={base_n}.",
                        f"{rule_fix} Never inflate {PYTHON_RATCHET_REL}.",
                    )
                )
            elif act_n < base_n:
                action = (
                    f"remove '{rule}' from '{rel}'"
                    if act_n == 0
                    else f"lower '{rel}' [{rule}] from {base_n} to {act_n}"
                )
                errors.append(
                    _diag(
                        f"{rel} [{rule}]",
                        f"Ratchet improved: actual={act_n} < baseline={base_n}.",
                        f"Tighten {PYTHON_RATCHET_REL} ({action}) and update total_violations "
                        "to lock in the reduction.",
                    )
                )
    return errors


def check_ratchet_monotonicity(
    base_baseline: object,
    head_baseline: object,
    *,
    base_ref: str = "base",
) -> list[str]:
    """Enforce target-branch monotonicity: never add files/rules or inflate counts vs base."""
    errors: list[str] = []
    base_files = _parse_ratchet_files(base_baseline, errors, enforce_exact_rules=False)
    head_files = _parse_ratchet_files(head_baseline, errors, enforce_exact_rules=True)
    if not isinstance(base_baseline, Mapping) or not isinstance(head_baseline, Mapping):
        return errors

    base_rules_raw = base_baseline.get("rules")
    head_rules_raw = head_baseline.get("rules")
    if isinstance(base_rules_raw, list) and isinstance(head_rules_raw, list):
        dropped = sorted(set(map(str, base_rules_raw)) - set(map(str, head_rules_raw)))
        if dropped:
            errors.append(
                _diag(
                    PYTHON_RATCHET_REL,
                    f"Dropped ratchet rules vs '{base_ref}': {', '.join(dropped)}.",
                    "Restore all base-branch ratchet rules; burn counts down to 0 instead.",
                )
            )

    for rel, head_rules in sorted(head_files.items()):
        if rel not in base_files:
            errors.append(
                _diag(
                    f"{PYTHON_RATCHET_REL} ({rel})",
                    f"Added new file '{rel}' to ratchet baseline (not present on '{base_ref}').",
                    "New or moved files MUST have 0 ratchet violations; fix them instead of "
                    f"adding '{rel}' to {PYTHON_RATCHET_REL}.",
                )
            )
            continue
        base_rules = base_files[rel]
        for rule, head_n in sorted(head_rules.items()):
            base_n = base_rules.get(rule, 0)
            if head_n > base_n:
                kind = (
                    f"added new rule '{rule}' ({head_n})"
                    if base_n == 0
                    else f"inflated '{rule}' from {base_n} to {head_n}"
                )
                errors.append(
                    _diag(
                        f"{PYTHON_RATCHET_REL} ({rel} [{rule}])",
                        f"Target-branch monotonicity violated vs '{base_ref}': {kind}.",
                        f"Fix the new '{rule}' violation(s) in '{rel}' and keep "
                        f"{PYTHON_RATCHET_REL} <= '{base_ref}'.",
                    )
                )
    base_total = base_baseline.get("total_violations")
    head_total = head_baseline.get("total_violations")
    if (
        isinstance(base_total, int)
        and not isinstance(base_total, bool)
        and isinstance(head_total, int)
        and not isinstance(head_total, bool)
        and head_total > base_total
    ):
        errors.append(
            _diag(
                PYTHON_RATCHET_REL,
                f"total_violations increased vs '{base_ref}' ({base_total} -> {head_total}).",
                "Ratchet totals may only decrease or stay flat.",
            )
        )
    return errors


def _resolve_commit_sha(repo_root: pathlib.Path, ref: str) -> str | None:
    probe = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=repo_root,
        capture_output=True,
        check=False,
        text=True,
        timeout=10.0,
    )
    if probe.returncode != 0:
        return None
    sha = probe.stdout.strip()
    return sha or None


def _ratchet_matches_head(repo_root: pathlib.Path, rel_path: str) -> bool:
    diff = subprocess.run(
        ["git", "diff", "--quiet", "HEAD", "--", rel_path],
        cwd=repo_root,
        capture_output=True,
        check=False,
        text=True,
        timeout=10.0,
    )
    return diff.returncode == 0


def _resolve_base_git_ref(
    repo_root: pathlib.Path,
    env: Mapping[str, str],
) -> str | None:
    explicit = env.get("SOURDOUGH_RATCHET_BASE_REF", "").strip()
    if explicit:
        if _resolve_commit_sha(repo_root, explicit) is None:
            raise RuntimeError(
                _diag(
                    PYTHON_RATCHET_REL,
                    f"Explicit SOURDOUGH_RATCHET_BASE_REF '{explicit}' could not be resolved.",
                    "Pass a valid git commit or branch ref in SOURDOUGH_RATCHET_BASE_REF.",
                )
            )
        return explicit

    base_sha = env.get("BASE_SHA", "").strip()
    if (
        base_sha
        and not _ALL_ZERO_SHA_RE.fullmatch(base_sha)
        and _resolve_commit_sha(repo_root, base_sha) is not None
    ):
        return base_sha

    head_sha = _resolve_commit_sha(repo_root, "HEAD")
    clean_vs_head = head_sha is not None and _ratchet_matches_head(repo_root, PYTHON_RATCHET_REL)

    raw_fallbacks: list[str] = []
    base_ref = env.get("GITHUB_BASE_REF", "").strip()
    if base_ref:
        raw_fallbacks.extend((f"origin/{base_ref}", base_ref))
    raw_fallbacks.extend(("origin/main", "main", "HEAD^1"))

    for cand in dict.fromkeys(raw_fallbacks):
        cand_sha = _resolve_commit_sha(repo_root, cand)
        if cand_sha is None:
            continue
        if clean_vs_head and cand_sha == head_sha:
            continue
        return cand
    return None


def _load_base_branch_ratchet(
    repo_root: pathlib.Path = REPO_ROOT,
    env: Mapping[str, str] | None = None,
) -> tuple[str, dict[str, object]] | None:
    effective_env = os.environ if env is None else env
    base_ref = _resolve_base_git_ref(repo_root, effective_env)
    if base_ref is None:
        return None
    ls_tree = subprocess.run(
        ["git", "ls-tree", "--name-only", base_ref, "--", PYTHON_RATCHET_REL],
        cwd=repo_root,
        capture_output=True,
        check=False,
        text=True,
        timeout=10.0,
    )
    if ls_tree.returncode != 0:
        raise RuntimeError(
            _diag(
                PYTHON_RATCHET_REL,
                f"git ls-tree failed for '{base_ref}': {ls_tree.stderr.strip()}",
                "Ensure the target base git ref is valid and readable.",
            )
        )
    if not ls_tree.stdout.strip():
        return None
    proc = subprocess.run(
        ["git", "show", f"{base_ref}:{PYTHON_RATCHET_REL}"],
        cwd=repo_root,
        capture_output=True,
        check=False,
        text=True,
        timeout=10.0,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            _diag(
                PYTHON_RATCHET_REL,
                f"Failed to read '{base_ref}:{PYTHON_RATCHET_REL}': {proc.stderr.strip()}",
                "Verify git history integrity for the base ratchet baseline.",
            )
        )
    try:
        loaded = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            _diag(
                PYTHON_RATCHET_REL,
                f"Corrupt JSON in '{base_ref}:{PYTHON_RATCHET_REL}': {exc}",
                f"Fix the corrupted base baseline JSON in {PYTHON_RATCHET_REL}.",
            )
        ) from exc
    if not isinstance(loaded, dict):
        raise TypeError(
            _diag(
                PYTHON_RATCHET_REL,
                f"Base baseline '{base_ref}:{PYTHON_RATCHET_REL}' must be a JSON object.",
                f"Restore canonical JSON object structure in {PYTHON_RATCHET_REL}.",
            )
        )
    return (base_ref, loaded)


def test_src_architecture_boundaries() -> None:
    """Enforce 3-tier DIP, stdlib sdk, shallow-shard ban, adapter isolation, and pure-core rules."""
    assert not (SRC_ROOT / "external").exists(), _diag(
        "src/sourdough/external",
        "src/sourdough/external/ must be removed.",
        "Keep external connector drivers in top-level external/ discovered via entry_points.",
    )
    assert not CLIENT_EXTERNAL_ROOT.exists(), _diag(
        "apps/client/src/external",
        "apps/client/src/external/ must be removed.",
        "Render external views through generic Plane 1 App Views instead of client plugins.",
    )
    all_violations: list[str] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(SRC_ROOT).as_posix()
        source = path.read_text(encoding="utf-8")
        all_violations.extend(check_source_violations(rel, source))
    assert not all_violations, "Architecture boundary violations:\n" + "\n".join(all_violations)


def test_top_level_external_architecture_boundaries() -> None:
    """Enforce one-way DIP, secret-less, and zero-raw-net/subprocess boundaries on external/."""
    assert EXTERNAL_ROOT.is_dir(), _diag(
        "external/",
        "Top-level external/ package directory must exist.",
        "Keep connector drivers under top-level external/.",
    )
    py_files = sorted(EXTERNAL_ROOT.rglob("*.py"))
    assert py_files, _diag(
        "external/",
        "Top-level external/ must contain connector driver modules.",
        "Restore connector driver modules under top-level external/.",
    )
    all_violations: list[str] = []
    for path in py_files:
        rel = path.relative_to(EXTERNAL_ROOT).as_posix()
        source = path.read_text(encoding="utf-8")
        all_violations.extend(check_external_violations(rel, source))
    assert not all_violations, "Top-level external/ boundary violations:\n" + "\n".join(
        all_violations
    )


def test_python_ratchet_parity_and_monotonicity() -> None:
    """Enforce exact Python ratchet parity and target-branch monotonicity."""
    assert PYTHON_RATCHET_PATH.is_file(), _diag(
        PYTHON_RATCHET_REL,
        "Python ratchet baseline file is missing.",
        f"Commit a valid {PYTHON_RATCHET_REL} baseline matching current src/ and external/.",
    )
    baseline = json.loads(PYTHON_RATCHET_PATH.read_text(encoding="utf-8"))
    actual = collect_python_ratchet_counts(REPO_ROOT)
    parity_errors = check_ratchet_parity(baseline, actual)
    assert not parity_errors, "Python ratchet parity violations:\n" + "\n".join(parity_errors)

    base_info = _load_base_branch_ratchet(REPO_ROOT)
    if base_info is not None:
        base_ref, base_baseline = base_info
        mono_errors = check_ratchet_monotonicity(base_baseline, baseline, base_ref=base_ref)
        assert not mono_errors, "Python ratchet monotonicity violations:\n" + "\n".join(mono_errors)


def test_evals_zero_src_imports() -> None:
    """Black-box evals/ MUST NEVER import src/sourdough/ internals."""
    if not EVALS_ROOT.exists():
        return
    violations: list[str] = []
    for path in sorted(EVALS_ROOT.rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        violations.extend(
            _diag(
                f"{rel}:{lineno}",
                f"evals/ MUST remain 100% black-box (found import '{mod}').",
                "Interact strictly via public CLI, :8080 Admin API, Git, or read-only DB.",
            )
            for lineno, mod in _extract_imports(tree)
            if _matches(mod, "sourdough")
        )
    assert not violations, "Black-box eval boundary violations:\n" + "\n".join(violations)


def test_tests_zero_bare_mkdtemp() -> None:
    """Tests MUST use pytest tmp_path or TemporaryDirectory(), never bare tempfile.mkdtemp()."""
    violations: list[str] = []
    for path in sorted(TESTS_ROOT.rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        source = path.read_text(encoding="utf-8")
        violations.extend(check_test_no_bare_mkdtemp(rel, source))
    assert not violations, "Bare tempfile.mkdtemp() violations in tests/:\n" + "\n".join(violations)


def test_founding_templates_zero_historical_tags() -> None:
    """Founding templates seeded into live repos/DB MUST NOT embed dead ADR-*/REQ-* tags."""
    violations: list[str] = []
    for path in sorted(TEMPLATES_ROOT.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        source = path.read_text(encoding="utf-8", errors="ignore")
        violations.extend(_check_no_historical_tags(rel, source))
    assert not violations, "Historical tag violations in templates/founding/:\n" + "\n".join(
        violations
    )


def test_sandbox_dockerfile_bundles_all_sdk_modules() -> None:
    """Ensure every stdlib module in src/sourdough/sdk/ is copied into agent-sandbox.Dockerfile."""
    dockerfile = (REPO_ROOT / "deploy" / "agent-sandbox.Dockerfile").read_text(encoding="utf-8")
    sdk_files = sorted(p.name for p in (SRC_ROOT / "sdk").glob("*.py"))
    missing = [name for name in sdk_files if f"src/sourdough/sdk/{name}" not in dockerfile]
    assert not missing, _diag(
        "deploy/agent-sandbox.Dockerfile",
        "Missing Plane 2 SDK modules: " + ", ".join(missing),
        "Copy every stdlib module in src/sourdough/sdk/ into deploy/agent-sandbox.Dockerfile.",
    )


def test_ratchet_and_shallow_shard_self_tests(tmp_path: pathlib.Path) -> None:
    """Self-test shallow-shard ban, live ratchet detection, tightening, and base monotonicity."""
    # 1. Shallow shard filename ban (*_ops.py / *_inputs.py) fails with HOW TO FIX:
    ops_errs = check_source_violations("company/work_ops.py", "x = 1\n")
    inputs_errs = check_source_violations("company/shift_inputs.py", "x = 1\n")
    assert ops_errs and "HOW TO FIX:" in ops_errs[0] and STANDARDS_DOC in ops_errs[0]
    assert inputs_errs and "HOW TO FIX:" in inputs_errs[0] and STANDARDS_DOC in inputs_errs[0]
    assert not check_source_violations("company/operations.py", "x = 1\n")

    # 2. Live Ruff + AST ratchet detection catches BLE001, S101, domain_any_dict, domain_raw_json
    mini_src = tmp_path / "src" / "sourdough" / "company"
    mini_src.mkdir(parents=True)
    (mini_src / "leaky.py").write_text(
        "from typing import Any\n"
        "import json\n"
        "def bad(payload: dict[str, Any]) -> object:\n"
        "    assert payload\n"
        "    try:\n"
        "        return json.loads('{}')\n"
        "    except Exception:\n"
        "        return None\n",
        encoding="utf-8",
    )
    actual = collect_python_ratchet_counts(tmp_path)
    rel = "src/sourdough/company/leaky.py"
    assert actual[rel]["S101"] == 1
    assert actual[rel]["BLE001"] == 1
    assert actual[rel]["domain_any_dict"] == 1
    assert actual[rel]["domain_raw_json"] == 1

    empty_baseline = build_python_ratchet_document({})
    reg_errors = check_ratchet_parity(empty_baseline, actual)
    assert any("BLE001" in e and "HOW TO FIX:" in e and STANDARDS_DOC in e for e in reg_errors)
    assert any("S101" in e and "HOW TO FIX:" in e and STANDARDS_DOC in e for e in reg_errors)
    assert any("domain_any_dict" in e and "HOW TO FIX:" in e for e in reg_errors)
    assert any("unlisted file MUST have 0 violations" in e for e in reg_errors)

    # 3. Tightening below baseline fails and prompts to lower baseline
    seeded = build_python_ratchet_document({rel: {"BLE001": 2, "S101": 1}})
    tighter_actual = {rel: {"BLE001": 1}}
    tighten_errors = check_ratchet_parity(seeded, tighter_actual)
    assert len(tighten_errors) == 2
    assert all("HOW TO FIX:" in e and "Tighten" in e for e in tighten_errors)

    # 4. Checksum mismatch fails closed
    tampered = dict(seeded)
    tampered["total_violations"] = 999
    checksum_errors = check_ratchet_parity(tampered, {rel: {"BLE001": 2, "S101": 1}})
    assert any("checksum mismatch" in e and "HOW TO FIX:" in e for e in checksum_errors)

    # 5. Target-branch monotonicity rejects inflated counts, new rules, new files, & dropped rules
    base = build_python_ratchet_document({rel: {"BLE001": 2}})
    inflated = build_python_ratchet_document({rel: {"BLE001": 3}})
    new_rule = build_python_ratchet_document({rel: {"BLE001": 2, "S101": 1}})
    new_file = build_python_ratchet_document(
        {rel: {"BLE001": 2}, "src/sourdough/company/other.py": {"BLE001": 1}}
    )
    dropped_rule = dict(base)
    dropped_rule["rules"] = [r for r in RATCHET_RULE_CODES if r != "BLE001"]
    lowered = build_python_ratchet_document({rel: {"BLE001": 1}})
    assert any("HOW TO FIX:" in e for e in check_ratchet_monotonicity(base, inflated))
    assert any("HOW TO FIX:" in e for e in check_ratchet_monotonicity(base, new_rule))
    assert any("HOW TO FIX:" in e for e in check_ratchet_monotonicity(base, new_file))
    assert any("Dropped ratchet rules" in e for e in check_ratchet_monotonicity(base, dropped_rule))
    assert not check_ratchet_monotonicity(base, lowered)
    assert not check_ratchet_monotonicity(base, base)

    # 6. End-to-end git base-branch resolution via git show <base>:tools/quality/python_ratchet.json
    git_repo = tmp_path / "git_demo"
    git_repo.mkdir()
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", "-q"], cwd=git_repo, env=git_env, check=True, timeout=10.0)
    (git_repo / "README.md").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=git_repo, env=git_env, check=True, timeout=10.0)
    subprocess.run(
        ["git", "commit", "-q", "-m", "initial"],
        cwd=git_repo,
        env=git_env,
        check=True,
        timeout=10.0,
    )
    pre_ratchet_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=git_repo, env=git_env, text=True, timeout=10.0
    ).strip()
    assert _load_base_branch_ratchet(git_repo, env={"BASE_SHA": pre_ratchet_sha}) is None

    ratchet_file = git_repo / PYTHON_RATCHET_REL
    ratchet_file.parent.mkdir(parents=True)
    ratchet_file.write_text(json.dumps(base) + "\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=git_repo, env=git_env, check=True, timeout=10.0)
    subprocess.run(
        ["git", "commit", "-q", "-m", "base"], cwd=git_repo, env=git_env, check=True, timeout=10.0
    )
    base_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=git_repo, env=git_env, text=True, timeout=10.0
    ).strip()
    loaded_base = _load_base_branch_ratchet(git_repo, env={"BASE_SHA": base_sha})
    assert loaded_base is not None
    assert loaded_base[0] == base_sha
    assert loaded_base[1] == base

    # 7. Edge-case hardening proofs: empty file entry, non-dict JSON, out-of-scope keys,
    #    forward-compatible rule addition, Any aliases, all-zero BASE_SHA, & corrupt base JSON.
    empty_file_doc = build_python_ratchet_document({})
    empty_file_doc["files"] = {"src/sourdough/company/empty.py": {}}
    empty_errs = check_ratchet_parity(empty_file_doc, {})
    assert any("Empty file entry" in e and "HOW TO FIX:" in e for e in empty_errs)

    out_of_scope_doc = build_python_ratchet_document({})
    out_of_scope_doc["files"] = {"tests/unit/fake.py": {"BLE001": 1}}
    out_of_scope_doc["total_violations"] = 1
    scope_errs = check_ratchet_parity(out_of_scope_doc, {})
    assert any("Out-of-scope" in e and "HOW TO FIX:" in e for e in scope_errs)

    non_dict_errs = check_ratchet_parity(["not", "a", "dict"], {})
    assert any("JSON object" in e and "HOW TO FIX:" in e for e in non_dict_errs)

    older_base = {
        "schema_version": 1,
        "rules": list(RATCHET_RULE_CODES[:-1]),
        "total_violations": 1,
        "files": {rel: {"BLE001": 1}},
    }
    stricter_head = build_python_ratchet_document({rel: {"BLE001": 1}})
    assert not check_ratchet_monotonicity(older_base, stricter_head)

    alias_counts = count_domain_ast_ratchet_in_source(
        "src/sourdough/company/aliased.py",
        "from typing import Any as AnyVal\ndef f(x: dict[str, AnyVal]) -> None:\n    return\n",
    )
    assert alias_counts == {"domain_any_dict": 1}

    # Commit corrupt JSON to verify all-zero BASE_SHA fallback and fail-closed base loading
    ratchet_file.write_text("{corrupt json", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=git_repo, env=git_env, check=True, timeout=10.0)
    subprocess.run(
        ["git", "commit", "-q", "-m", "corrupt-ratchet"],
        cwd=git_repo,
        env=git_env,
        check=True,
        timeout=10.0,
    )
    corrupt_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=git_repo, env=git_env, text=True, timeout=10.0
    ).strip()

    # All-zero BASE_SHA + unresolvable GITHUB_BASE_REF falls back to HEAD^1 (which is valid base)
    fallback_loaded = _load_base_branch_ratchet(
        git_repo,
        env={"BASE_SHA": "0" * 40, "GITHUB_BASE_REF": "nonexistent-branch"},
    )
    assert fallback_loaded is not None
    assert fallback_loaded[1] == base

    # Corrupt JSON on an existing base ratchet file MUST fail closed with HOW TO FIX:
    corrupt_failed = False
    try:
        _load_base_branch_ratchet(git_repo, env={"BASE_SHA": corrupt_sha})
    except RuntimeError as exc:
        corrupt_failed = "Corrupt JSON" in str(exc) and "HOW TO FIX:" in str(exc)
    assert corrupt_failed


def test_ratchet_base_resolution_on_push_to_main(tmp_path: pathlib.Path) -> None:
    """Verify push-to-main resolves pre-push BASE_SHA or HEAD^1 rather than HEAD itself."""
    git_repo = tmp_path / "push_main_repo"
    git_repo.mkdir()
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(
        ["git", "init", "-q", "-b", "main"], cwd=git_repo, env=git_env, check=True, timeout=10.0
    )

    rel = "src/sourdough/company/leaky.py"
    base_doc = build_python_ratchet_document({rel: {"BLE001": 2}})
    inflated_doc = build_python_ratchet_document({rel: {"BLE001": 3}})
    ratchet_file = git_repo / PYTHON_RATCHET_REL
    ratchet_file.parent.mkdir(parents=True)
    ratchet_file.write_text(json.dumps(base_doc) + "\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=git_repo, env=git_env, check=True, timeout=10.0)
    subprocess.run(
        ["git", "commit", "-q", "-m", "base"], cwd=git_repo, env=git_env, check=True, timeout=10.0
    )
    pre_push_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=git_repo, env=git_env, text=True, timeout=10.0
    ).strip()

    # Commit an inflated ratchet directly on main and point origin/main to HEAD (simulating push).
    ratchet_file.write_text(json.dumps(inflated_doc) + "\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=git_repo, env=git_env, check=True, timeout=10.0)
    subprocess.run(
        ["git", "commit", "-q", "-m", "inflate"],
        cwd=git_repo,
        env=git_env,
        check=True,
        timeout=10.0,
    )
    pushed_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=git_repo, env=git_env, text=True, timeout=10.0
    ).strip()
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", pushed_sha],
        cwd=git_repo,
        env=git_env,
        check=True,
        timeout=10.0,
    )

    # 1. Push with BASE_SHA (= github.event.before) compares against pre_push_sha and fails.
    via_base_sha = _load_base_branch_ratchet(git_repo, env={"BASE_SHA": pre_push_sha})
    assert via_base_sha is not None
    assert via_base_sha[0] == pre_push_sha
    assert check_ratchet_monotonicity(via_base_sha[1], inflated_doc, base_ref=via_base_sha[0])

    # 2. Push without BASE_SHA skips origin/main & main (equal to HEAD) and compares against HEAD^1.
    via_fallback = _load_base_branch_ratchet(git_repo, env={})
    assert via_fallback is not None
    assert via_fallback[0] == "HEAD^1"
    assert check_ratchet_monotonicity(via_fallback[1], inflated_doc, base_ref=via_fallback[0])

    # 3. Uncommitted working-tree edit on main keeps origin/main (= HEAD) as prior baseline.
    dirty_doc = build_python_ratchet_document({rel: {"BLE001": 4}})
    ratchet_file.write_text(json.dumps(dirty_doc) + "\n", encoding="utf-8")
    via_dirty = _load_base_branch_ratchet(git_repo, env={})
    assert via_dirty is not None
    assert via_dirty[0] == "origin/main"
    assert check_ratchet_monotonicity(via_dirty[1], dirty_doc, base_ref=via_dirty[0])


def test_guard_catches_cross_tier_and_sdk_and_pure_clock_violations() -> None:
    """Self-test ensuring the AST guard fails closed on representative forbidden patterns."""
    assert check_source_violations("company/gateway.py", "import sourdough.external.mcp\n")
    assert check_source_violations("server.py", "import external.drivers.mcp\n")
    assert check_source_violations("company/connectors/service.py", "from external import sdk\n")
    assert check_external_violations("drivers/mcp/adapter.py", "import httpx\n")
    assert check_external_violations("drivers/mcp/adapter.py", "import subprocess\n")
    assert check_external_violations("drivers/mcp/adapter.py", "import http.client\n")
    assert check_external_violations("drivers/mcp/adapter.py", "from http import client\n")
    assert check_external_violations("drivers/mcp/adapter.py", "from urllib import request\n")
    assert check_external_violations("drivers/mcp/adapter.py", "import sourdough.company.gateway\n")
    assert check_external_violations(
        "drivers/mcp/adapter.py", "import sourdough.foundation.storage\n"
    )
    assert check_external_violations(
        "drivers/mcp/adapter.py", "from sourdough.foundation.contracts.secrets import SecretStore\n"
    )
    assert check_external_violations(
        "drivers/mcp/adapter.py", "from sourdough.foundation.contracts import secrets\n"
    )
    assert not check_external_violations(
        "drivers/mcp/ok.py",
        "from sourdough.foundation.contracts.connector import HttpClient\n"
        "from sourdough.foundation.errors import ValidationFailedError\n",
    )
    sdk_errs = check_source_violations("sdk/client.py", "import pydantic\n")
    assert sdk_errs and "HOW TO FIX:" in sdk_errs[0] and STANDARDS_DOC in sdk_errs[0]
    assert check_source_violations("foundation/errors.py", "import sqlite3\n")
    assert check_source_violations("cli.py", "import sqlalchemy\n")
    assert check_source_violations("company/governance/policy.py", "import time\nx = time.time()\n")
    assert check_source_violations(
        "company/governance/policy.py", "def f(agent):\n    return agent.role\n"
    )
    assert check_source_violations(
        "company/governance/policy_service.py", "def f(agent):\n    return agent.role\n"
    )
    # Composition, suppression, subprocess timeout & SQL limit AST fitness negative self-tests:
    assert check_source_violations("company/gateway.py", "import sourdough.composition\n")
    assert check_source_violations("composition.py", "import sourdough.server\n")
    assert check_source_violations("cli.py", "import sourdough.composition\n")
    assert check_source_violations(
        "company/ops.py", "import contextlib\nwith contextlib.suppress(Exception):\n    pass\n"
    )
    assert check_source_violations(
        "runtime/proxy/admin.py",
        "import contextlib\nwith contextlib.suppress(BaseException):\n    pass\n",
    )
    assert not check_source_violations(
        "runtime/events/sql.py",
        "import asyncio, contextlib\nwith contextlib.suppress(asyncio.CancelledError):\n    pass\n",
    )
    assert check_source_violations(
        "runtime/repos/local_git.py", "import subprocess\nsubprocess.run(['git', 'status'])\n"
    )
    assert check_source_violations(
        "runtime/repos/local_git.py",
        "import subprocess\nsubprocess.run(['git', 'status'], timeout=None)\n",
    )
    assert check_source_violations(
        "runtime/repos/local_git.py",
        "from subprocess import run\nrun(['git', 'status'])\n",
    )
    assert check_source_violations(
        "runtime/repos/local_git.py",
        "import subprocess as sp\nsp.check_output(['git', 'status'])\n",
    )
    assert not check_source_violations(
        "runtime/repos/local_git.py",
        "import subprocess\nsubprocess.run(['git', 'status'], timeout=5.0)\n",
    )
    assert check_source_violations(
        "foundation/storage/stores_demo.py",
        "import sqlalchemy as sa\n"
        "def f(conn, tbl):\n"
        "    stmt = sa.select(tbl)\n"
        "    return conn.execute(stmt).all()\n",
    )
    assert check_source_violations(
        "foundation/storage/stores_demo.py",
        "import sqlalchemy as sa\n"
        "def f(conn, tbl):\n"
        "    stmt = sa.select(tbl)\n"
        "    return conn.execute(stmt.order_by(tbl.c.id)).all()\n",
    )
    assert check_source_violations(
        "foundation/storage/stores_demo.py",
        "from sqlalchemy import select\n"
        "def f(conn, tbl):\n"
        "    return conn.execute(select(tbl)).all()\n",
    )
    assert check_source_violations(
        "foundation/storage/stores_demo.py",
        "import sqlalchemy as sa\n"
        "def f(conn, tbl):\n"
        "    stmt = sa.select(tbl.c.id, sa.func.coalesce(tbl.c.name, ''))\n"
        "    return conn.execute(stmt).all()\n",
    )
    assert check_source_violations(
        "foundation/storage/stores_demo.py",
        "import sqlalchemy as sa\n"
        "def f(conn, tbl, cond):\n"
        "    stmt = sa.select(tbl)\n"
        "    if cond:\n"
        "        stmt = stmt.limit(10)\n"
        "    return conn.execute(stmt).all()\n",
    )
    assert check_source_violations(
        "foundation/storage/stores_demo.py",
        "import sqlalchemy as sa\n"
        "def f(conn, tbl):\n"
        "    stmt = sa.select(tbl).limit(5)\n"
        "    conn.execute(stmt).all()\n"
        "    stmt = sa.select(tbl)\n"
        "    return conn.execute(stmt).all()\n",
    )
    assert not check_source_violations(
        "foundation/storage/stores_demo.py",
        "import sqlalchemy as sa\n"
        "def f(conn, tbl):\n"
        "    stmt = sa.select(tbl).limit(10)\n"
        "    return conn.execute(stmt).all()\n",
    )
    assert not check_source_violations(
        "foundation/storage/stores_demo.py",
        "import sqlalchemy as sa\n"
        "def f(conn, tbl):\n"
        "    return conn.execute(sa.select(tbl)).first()\n",
    )


def test_semantic_ast_guards_positive_and_negative() -> None:
    """Positive & negative self-tests for all 6 semantic AST guards."""
    # 1. Wall-clock deadline arithmetic ban outside Clock (company/ and agent/)
    assert check_source_violations("company/work/demo.py", "import time\nx = time.time()\n")
    assert check_source_violations("company/admin/demo.py", "import time as t\nx = t.time_ns()\n")
    assert check_source_violations("agent/runner.py", "from time import time_ns\nx = time_ns()\n")
    assert check_source_violations(
        "company/dispatch/demo.py", "from datetime import datetime\nx = datetime.now()\n"
    )
    assert check_source_violations(
        "agent/demo.py", "import datetime as dt\nx = dt.datetime.utcnow()\n"
    )
    assert check_source_violations(
        "company/demo.py", "from datetime import datetime as D\nx = D.today()\n"
    )
    assert check_source_violations(
        "company/demo.py", "from datetime import date\nx = date.today()\n"
    )
    assert not check_source_violations(
        "company/budgets.py",
        "from datetime import UTC, datetime\ndef day(ts: int):\n"
        "    return datetime.fromtimestamp(ts, tz=UTC)\n",
    )
    assert not check_source_violations(
        "company/demo.py", "def now(clock):\n    return clock.now_ns()\n"
    )

    # 2. Uncovered .limit(...) / limit= in scorecard & intelligence modules
    assert check_source_violations(
        "company/scorecard.py",
        "def load(ro):\n    rows = ro.ledger.list_usage(limit=500)\n    return rows\n",
    )
    assert check_source_violations(
        "company/intelligence/report.py",
        "def load(q):\n    rows = q.limit(100)\n    return rows\n",
    )
    assert check_source_violations(
        "company/scorecard.py",
        "def load(ro, cov):\n"
        "    a = ro.ledger.list_usage(limit=100)\n"
        "    b = ro.audit.list_entries(limit=100)\n"
        "    cov.observe_bounded_query('a', returned=len(a), limit=100)\n"
        "    return a, b\n",
    )
    assert check_source_violations(
        "company/scorecard.py",
        "def load(state, cov):\n"
        "    with state.begin_read() as ro:\n"
        "        a = ro.ledger.list_usage(limit=100)\n"
        "        b = ro.audit.list_entries(limit=100)\n"
        "    cov.observe_bounded_query('a', returned=len(a), limit=100)\n"
        "    cov.observe_bounded_query('a2', returned=len(a), limit=100)\n"
        "    return a, b\n",
    )
    assert check_source_violations(
        "company/scorecard.py",
        "def load(ro, cov, flag):\n"
        "    a = ro.ledger.list_usage(limit=100)\n"
        "    cov.observe_bounded_query('a', returned=len(a), limit=100)\n"
        "    cov.observe_bounded_query('extra', returned=0, limit=100)\n"
        "    if flag:\n"
        "        b = ro.audit.list_entries(limit=100)\n"
        "        return a, b\n"
        "    return a, []\n",
    )
    assert not check_source_violations(
        "company/scorecard.py",
        "def load(state, cov):\n"
        "    with state.begin_read() as ro:\n"
        "        a = ro.ledger.list_usage(limit=100)\n"
        "    cov.observe_bounded_query('a', returned=len(a), limit=100)\n"
        "    return a\n",
    )
    assert not check_source_violations(
        "company/intelligence/report.py",
        "def load(items, cov):\n"
        "    bl = BoundedList.from_sequence(items, limit=50)\n"
        "    cov.observe_bounded_list('items', bl)\n"
        "    return bl\n",
    )

    # 3. Ban default completeness=True patterns
    assert check_source_violations(
        "company/demo.py", "def f(completeness: bool = True):\n    return completeness\n"
    )
    assert check_source_violations(
        "company/demo.py", "def f(*, completeness: bool = True):\n    return completeness\n"
    )
    assert check_source_violations(
        "company/demo.py", "fn = lambda completeness=True: completeness\n"
    )
    assert check_source_violations(
        "company/demo.py",
        "from dataclasses import dataclass\n@dataclass\nclass R:\n    completeness: bool = True\n",
    )
    assert check_source_violations(
        "company/demo.py",
        "from dataclasses import dataclass, field\n@dataclass\nclass R:\n"
        "    completeness: bool = field(default=True)\n",
    )
    assert check_source_violations(
        "company/demo.py",
        "from dataclasses import dataclass, field\n@dataclass\nclass R:\n"
        "    completeness: bool = field(default_factory=lambda: True)\n",
    )
    assert check_source_violations(
        "company/demo.py",
        "from pydantic import BaseModel, Field\nclass R(BaseModel):\n"
        "    completeness: bool = Field(default=True)\n",
    )
    assert check_source_violations(
        "company/demo.py",
        "from pydantic import BaseModel, Field\nclass R(BaseModel):\n"
        "    completeness: bool = Field(True)\n",
    )
    assert check_source_violations(
        "company/demo.py",
        "class R:\n    def __init__(self):\n        self.completeness = True\n",
    )
    assert check_source_violations(
        "company/demo.py", "def f():\n    return {'completeness': True}\n"
    )
    assert check_source_violations(
        "company/demo.py", "def f():\n    return dict(completeness=True)\n"
    )
    assert not check_source_violations(
        "company/demo.py",
        "def f(completeness: bool = False):\n    return {'completeness': False}\n",
    )

    # 4. Zero leaked test temp dirs (bare tempfile.mkdtemp)
    assert check_test_no_bare_mkdtemp(
        "tests/unit/test_demo.py", "import tempfile\nd = tempfile.mkdtemp()\n"
    )
    assert check_test_no_bare_mkdtemp(
        "tests/unit/test_demo.py", "import tempfile as tf\nd = tf.mkdtemp()\n"
    )
    assert check_test_no_bare_mkdtemp(
        "tests/unit/test_demo.py", "from tempfile import mkdtemp as mk\nd = mk()\n"
    )
    assert not check_test_no_bare_mkdtemp(
        "tests/unit/test_demo.py",
        "import tempfile\nwith tempfile.TemporaryDirectory() as d:\n    pass\n",
    )

    # 5. Domain-neutrality guard positive & negative checks (tokens constructed dynamically)
    assert check_text_domain_neutrality("docs/demo.md", "uses paper_" + "broker simulator")
    assert check_text_domain_neutrality("tests/demo.py", "metric = 'Sharpe " + "Ratio'")
    assert check_text_domain_neutrality("evals/demo.py", "key = 'sharpe_" + "ratio'")
    assert check_text_domain_neutrality("tests/demo.py", "connector = 'broker" + "age'")
    assert not check_text_domain_neutrality("evals/demo.py", "connector = 'sandbox_orders'")

    # 6. Zero ADR-* / REQ-* historical tag regression guard in src/ and external/
    assert check_source_violations("company/demo.py", '"""Enforces ' + "ADR" + '-12."""\n')
    assert check_source_violations("company/demo.py", "# " + "REQ" + "-SYS-01 guard\n")
    assert check_source_violations("company/demo.py", "# " + "REQ" + "-01 guard\n")
    assert check_external_violations("drivers/demo.py", "# " + "REQ" + "-CONN-05\n")
    assert not check_source_violations(
        "company/demo.py", '"""Enforces explicit domain invariant."""\n'
    )


def _strip_forbidden_token_definition(source: str) -> str:
    """Blank only the _DOMAIN_FORBIDDEN_TOKENS assignment lines in test_architecture.py."""
    tree = ast.parse(source)
    skip_lines: set[int] = set()
    for stmt in tree.body:
        target_name: str | None = None
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            target_name = stmt.target.id
        elif (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            target_name = stmt.targets[0].id
        if target_name == "_DOMAIN_FORBIDDEN_TOKENS" and stmt.end_lineno is not None:
            skip_lines.update(range(stmt.lineno, stmt.end_lineno + 1))
    return "\n".join(
        "" if idx in skip_lines else line for idx, line in enumerate(source.splitlines(), start=1)
    )


def test_core_repo_domain_neutrality_guard() -> None:
    """Forbid vertical-domain tokens across source, client, docs, tests, and evals."""
    scan_roots = (
        REPO_ROOT / "src" / "sourdough",
        REPO_ROOT / "templates" / "founding",
        REPO_ROOT / "external",
        REPO_ROOT / "deploy",
        REPO_ROOT / "apps" / "client" / "src",
        REPO_ROOT / "docs",
        REPO_ROOT / "tests",
        REPO_ROOT / "evals",
    )
    text_exts = {
        ".py",
        ".ts",
        ".tsx",
        ".css",
        ".json",
        ".yaml",
        ".yml",
        ".md",
        ".sh",
        ".toml",
        ".dockerfile",
    }
    self_path = pathlib.Path(__file__).resolve()
    hits: list[str] = []
    for root in scan_roots:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            if path.suffix.lower() not in text_exts and path.name != "Dockerfile":
                continue
            if "node_modules" in path.parts or "__pycache__" in path.parts:
                continue
            raw_text = path.read_text(encoding="utf-8", errors="ignore")
            if path.resolve() == self_path:
                raw_text = _strip_forbidden_token_definition(raw_text)
            rel = path.relative_to(REPO_ROOT).as_posix()
            hits.extend(check_text_domain_neutrality(rel, raw_text))
    assert not hits, "Domain-neutrality violations:\n  " + "\n  ".join(hits)
