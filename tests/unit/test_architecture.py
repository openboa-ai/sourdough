"""Actionable AST architecture guard enforcing 3-tier DIP, typed boundaries, and pure-core rules."""

from __future__ import annotations

import ast
import pathlib
import re
import sys
from dataclasses import dataclass

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "sourdough"
EXTERNAL_ROOT = REPO_ROOT / "external"
CLIENT_EXTERNAL_ROOT = REPO_ROOT / "apps" / "client" / "src" / "external"
EVALS_ROOT = REPO_ROOT / "evals"
TESTS_ROOT = REPO_ROOT / "tests"
TEMPLATES_ROOT = REPO_ROOT / "templates" / "founding"
STANDARDS_DOC = "docs/reference/verification.md"
_SHALLOW_SHARD_SUFFIXES: tuple[str, ...] = ("_ops.py", "_inputs.py")
_ANY_DICT_BASES = frozenset({"dict", "Dict", "Mapping", "MutableMapping"})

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
    violations.extend(_check_domain_typed_boundaries(rel, tree))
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


def _check_domain_typed_boundaries(rel: str, tree: ast.AST) -> list[str]:
    """Enforce zero dict[str, Any] and zero raw json.loads/json.dumps in company/ and agent/."""
    top = rel.split("/", 1)[0]
    if top not in {"company", "agent"}:
        return []
    any_names = _collect_any_aliases(tree)
    json_mods, json_fns = _collect_json_aliases(tree)
    violations: list[str] = []
    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", 1)
        if _is_any_dict_subscript(node, any_names):
            violations.append(
                _diag(
                    f"{rel}:{lineno}",
                    "Domain module uses untyped `dict[str, Any]` / `Mapping[str, Any]` "
                    "(domain_any_dict).",
                    "Use a frozen dataclass, TypedDict, Pydantic model, or JsonObject/JsonMapping "
                    "from `sourdough.foundation.json_codec`.",
                )
            )
        elif isinstance(node, ast.Call) and _is_raw_json_call(node, json_mods, json_fns):
            violations.append(
                _diag(
                    f"{rel}:{lineno}",
                    "Domain module calls raw `json.loads` / `json.dumps` (domain_raw_json).",
                    "Use typed helpers from `sourdough.foundation.json_codec` or Pydantic "
                    "`model_validate_json` / `model_dump_json`.",
                )
            )
    return violations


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
    assert not (REPO_ROOT / "tools" / "quality" / "python_ratchet.json").exists(), _diag(
        "tools/quality/python_ratchet.json",
        "Retired Python ratchet file must not be re-introduced.",
        "Keep S101/BLE001/ANN401/FBT/C901/PLR0912 and domain typed boundaries at zero tolerance.",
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


def test_shallow_shard_and_domain_typed_boundary_self_tests() -> None:
    """Self-test shallow-shard ban and zero-tolerance domain_any_dict / domain_raw_json guards."""
    # 1. Shallow shard filename ban (*_ops.py / *_inputs.py) fails with HOW TO FIX:
    ops_errs = check_source_violations("company/work_ops.py", "x = 1\n")
    inputs_errs = check_source_violations("company/shift_inputs.py", "x = 1\n")
    assert ops_errs and "HOW TO FIX:" in ops_errs[0] and STANDARDS_DOC in ops_errs[0]
    assert inputs_errs and "HOW TO FIX:" in inputs_errs[0] and STANDARDS_DOC in inputs_errs[0]
    assert not check_source_violations("company/operations.py", "x = 1\n")

    # 2. Zero-tolerance domain_any_dict (including aliased Any) and domain_raw_json in company/agent
    leaky_src = (
        "from typing import Any as AnyVal\n"
        "from collections.abc import Mapping\n"
        "import json\n"
        "from json import dumps as dump_raw\n"
        "def bad(a: dict[str, AnyVal], b: Mapping[str, AnyVal]) -> str:\n"
        "    parsed = json.loads('{}')\n"
        "    return dump_raw(parsed)\n"
    )
    errs = check_source_violations("company/leaky.py", leaky_src)
    assert (
        sum("domain_any_dict" in e and "HOW TO FIX:" in e and STANDARDS_DOC in e for e in errs) == 2
    )
    assert (
        sum("domain_raw_json" in e and "HOW TO FIX:" in e and STANDARDS_DOC in e for e in errs) == 2
    )

    agent_errs = check_source_violations(
        "agent/leaky.py",
        "from typing import Any\ndef f(x: dict[str, Any]) -> None:\n    return\n",
    )
    assert any("domain_any_dict" in e and "HOW TO FIX:" in e for e in agent_errs)

    # 3. Clean typed JSON codec and dict[str, object] pass cleanly in company/ & foundation/
    clean_src = (
        "from sourdough.foundation.json_codec import JsonObject, dump_json, parse_json_object\n"
        "def ok(raw: str) -> tuple[JsonObject, str]:\n"
        "    obj = parse_json_object(raw)\n"
        "    return obj, dump_json(obj)\n"
    )
    assert not check_source_violations("company/clean.py", clean_src)
    assert not check_source_violations(
        "foundation/json_codec.py",
        "import json\ndef load(s: str) -> object:\n    return json.loads(s)\n",
    )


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
