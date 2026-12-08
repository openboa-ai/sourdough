"""Actionable AST architecture guard enforcing 3-tier DIP, LOC caps, and pure-core rules."""

from __future__ import annotations

import ast
import pathlib
import sys
from dataclasses import dataclass

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "sourdough"
EXTERNAL_ROOT = REPO_ROOT / "external"
CLIENT_EXTERNAL_ROOT = REPO_ROOT / "apps" / "client" / "src" / "external"
EVALS_ROOT = REPO_ROOT / "evals"

STANDARD_MAX_LOC = 500
ADAPTER_MAX_LOC = 300


@dataclass(frozen=True, slots=True)
class ScopedLocException:
    """Bounded, documented exception preventing forced shallow-wrapper splits."""

    max_loc: int
    rationale: str
    compensating_control: str
    burn_down_trigger: str


SCOPED_LOC_EXCEPTIONS: dict[str, ScopedLocException] = {}
TIER1_PACKAGES = frozenset({"runtime", "agent", "company"})
DB_MODULES = frozenset({"sqlite3", "sqlalchemy", "alembic"})
RAW_NET_MODULES = frozenset({"httpx", "urllib", "socket", "http.client"})
EXTERNAL_ALLOWED_SOURDOUGH_PREFIXES = (
    "sourdough.foundation.contracts",
    "sourdough.foundation.errors",
    "sourdough.foundation.ids",
)
PURE_DECISION_PREFIXES = (
    "company/access/",
    "company/pause.py",
    "company/events/",
    "company/ledger/",
)
ADAPTER_LOC_PREFIXES = (
    "runtime/",
    "external/",
    "agent/adapters/",
)


def _extract_imports(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.append((node.lineno, node.module))
            for alias in node.names:
                if alias.name != "*":
                    found.append((node.lineno, f"{node.module}.{alias.name}"))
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
        "sourdough.server_wiring",
        "sourdough.cli",
        "tests",
        "evals",
    )
    if any(_matches(mod, bad) for bad in forbidden):
        return (
            f"{rel}:{lineno}: Tier 0 foundation/ cannot import '{mod}'. "
            "Move shared abstractions into foundation/contracts/ and wire in server.py."
        )
    if not rel.startswith("foundation/storage/") and any(_matches(mod, db) for db in DB_MODULES):
        return (
            f"{rel}:{lineno}: Database driver '{mod}' is permitted only in foundation/storage/. "
            "Depend on StateStore / UnitOfWork Protocols in foundation/contracts/state.py."
        )
    return None


def _check_sdk(rel: str, lineno: int, mod: str) -> str | None:
    top = mod.split(".", 1)[0]
    if _matches(mod, "sourdough.sdk") or top in sys.stdlib_module_names:
        return None
    return (
        f"{rel}:{lineno}: Plane 2 sdk/ MUST stay Python stdlib-only (found '{mod}'). "
        "Remove third-party and Plane 1 imports so sdk/ installs standalone inside sandboxes."
    )


def _check_tier1(pkg: str, rel: str, lineno: int, mod: str) -> str | None:
    siblings = TIER1_PACKAGES - {pkg}
    for sib in siblings:
        if _matches(mod, f"sourdough.{sib}"):
            return (
                f"{rel}:{lineno}: Tier 1 '{pkg}/' MUST NOT import sibling '{sib}/' ('{mod}'). "
                "Define a Protocol in foundation/contracts/ and wire implementations in server.py."
            )
    banned_common = (
        "sourdough.sdk",
        "sourdough.server",
        "sourdough.server_wiring",
        "sourdough.cli",
        "tests",
        "evals",
    )
    if any(_matches(mod, b) for b in banned_common):
        return f"{rel}:{lineno}: Tier 1 '{pkg}/' cannot import '{mod}'."
    if any(_matches(mod, db) for db in DB_MODULES):
        return (
            f"{rel}:{lineno}: '{pkg}/' cannot import DB driver '{mod}'. "
            "Use bounded-context Store Protocols from foundation/contracts/state.py."
        )
    return _check_tier1_special(pkg, rel, lineno, mod)


def _check_tier1_special(pkg: str, rel: str, lineno: int, mod: str) -> str | None:
    if pkg in {"agent", "company"} and _matches(mod, "sourdough.foundation.storage"):
        return f"{rel}:{lineno}: '{pkg}/' cannot import foundation/storage/ directly ('{mod}')."
    if pkg in {"agent", "external"} and _matches(mod, "sourdough.foundation.contracts.secrets"):
        return (
            f"{rel}:{lineno}: '{pkg}/' MUST remain secret-less (cannot import '{mod}'). "
            "Receive opaque AuthContext or Plane 1 proxy credentials instead."
        )
    if pkg == "external" and (
        any(_matches(mod, net) for net in RAW_NET_MODULES) or _matches(mod, "http.client")
    ):
        return (
            f"{rel}:{lineno}: external/ MUST NOT open raw network sockets via '{mod}'. "
            "Use the injected SSRF-enforcing HttpClient Protocol from foundation/contracts/."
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
                f"{rel}:{node.lineno}: Pure decision module cannot call print(). Use structlog."
            )
        if isinstance(func, ast.Attribute) and func.attr in {"time", "time_ns", "now", "utcnow"}:
            owner = func.value.id if isinstance(func.value, ast.Name) else ""
            if owner in {"time", "datetime"}:
                violations.append(
                    f"{rel}:{node.lineno}: Pure decision module cannot call {owner}.{func.attr}(). "
                    "Inject Clock from foundation/contracts/types.py instead."
                )
    return violations


def _check_access_role_free(rel: str, tree: ast.AST) -> list[str]:
    """Enforce ADR-10 / REQ-SYS-16: company/access/ MUST NEVER inspect descriptive agent.role."""
    if not rel.startswith("company/access/"):
        return []
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "role":
            violations.append(
                f"{rel}:{node.lineno}: company/access/ MUST NOT reference '.role' (ADR-10). "
                "Authorization MUST use Policy Engine statements & bindings exclusively."
            )
    return violations


def _check_no_broad_suppress(rel: str, tree: ast.AST) -> list[str]:
    """Enforce REQ-REF-17: forbid silent contextlib.suppress(Exception|BaseException) in src/."""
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
        for arg in node.args:
            if isinstance(arg, ast.Name) and arg.id in {"Exception", "BaseException"}:
                violations.append(
                    f"{rel}:{node.lineno}: Broad contextlib.suppress({arg.id}) hides operational "
                    "failures. Suppress narrow expected errors (e.g. CancelledError, TimeoutError) "
                    "or use explicit try/except with structlog warning."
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
    """Enforce REQ-REF-17: subprocess.{run,check_output,check_call} MUST set non-None timeout=."""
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
                f"{rel}:{node.lineno}: subprocess.{called_fn}() MUST specify a non-None "
                "'timeout=' keyword argument to prevent unbounded worker hangs."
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
                    f"{rel}:{sel.lineno}: Multi-row inline sa.select() lacks .limit(...). "
                    "Bound storage reads with explicit limit or MAX_STORAGE_ROWS."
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
                f"{rel}:{info[0]}: Multi-row sa.select() '{root}' lacks .limit(...). "
                "Bound storage reads with explicit limit or MAX_STORAGE_ROWS."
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
    """Enforce REQ-REF-17: multi-row sa.select() in foundation/storage/stores_*.py MUST limit()."""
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
        return (
            f"{rel}:{lineno}: external/ MUST remain secret-less (cannot import '{mod}'). "
            "Receive opaque AuthContext instead."
        )
    if any(_matches(mod, net) for net in RAW_NET_MODULES):
        return (
            f"{rel}:{lineno}: external/ MUST NOT open raw network sockets via '{mod}'. "
            "Use the injected SSRF-enforcing HttpClient Protocol from foundation/contracts/."
        )
    if _matches(mod, "subprocess"):
        return f"{rel}:{lineno}: external/ MUST NOT spawn subprocesses ('{mod}')."
    if any(_matches(mod, db) for db in DB_MODULES):
        return f"{rel}:{lineno}: external/ MUST NOT access databases directly ('{mod}')."
    if _matches(mod, "external") or _matches(mod, "pydantic"):
        return None
    if any(_matches(mod, ok) for ok in EXTERNAL_ALLOWED_SOURDOUGH_PREFIXES):
        return None
    top = mod.split(".", 1)[0]
    if top in sys.stdlib_module_names and top != "subprocess":
        return None
    return (
        f"{rel}:{lineno}: Top-level external/ cannot import '{mod}'. "
        "Allowed imports: stdlib (no raw net/subprocess/sqlite), pydantic, external.*, and "
        "sourdough.foundation.{contracts (except secrets), errors, ids}."
    )


def check_external_violations(rel: str, source: str) -> list[str]:
    """Validate one relative path under top-level external/ against all boundary & LOC rules."""
    prefixed = rel if rel.startswith("external/") else f"external/{rel}"
    violations = _check_loc_cap(prefixed, len(source.splitlines()), SCOPED_LOC_EXCEPTIONS)
    tree = ast.parse(source, filename=prefixed)
    for lineno, mod in _extract_imports(tree):
        err = _check_external_import(prefixed, lineno, mod)
        if err:
            violations.append(err)
    violations.extend(_check_no_broad_suppress(prefixed, tree))
    return violations


def _check_tier2_entrypoint(rel: str, lineno: int, mod: str) -> str | None:
    forbidden = ("tests", "evals", "sourdough.sdk", "external", "sourdough.external")
    if any(_matches(mod, b) for b in forbidden):
        return f"{rel}:{lineno}: Production entrypoint cannot import '{mod}'."
    if any(_matches(mod, db) for db in DB_MODULES):
        return (
            f"{rel}:{lineno}: Tier 2 '{rel}' MUST NOT import DB driver '{mod}' directly; "
            "use sourdough.foundation.storage or :8080 Admin API."
        )
    if rel == "server_wiring.py" and any(
        _matches(mod, b) for b in ("sourdough.server", "sourdough.cli")
    ):
        return (
            f"{rel}:{lineno}: Composition helper server_wiring.py MUST stay acyclic and "
            f"cannot import '{mod}'."
        )
    if rel == "cli.py" and any(
        _matches(mod, b) for b in ("sourdough.server", "sourdough.server_wiring")
    ):
        return f"{rel}:{lineno}: Operator cli.py MUST talk to :8080 Admin API, not import '{mod}'."
    return None


def _validate_scoped_exception(rel: str, exc: ScopedLocException, default_cap: int) -> list[str]:
    errors: list[str] = []
    if exc.max_loc <= default_cap:
        errors.append(
            f"{rel}: ScopedLocException max_loc ({exc.max_loc}) must exceed default cap "
            f"({default_cap}); remove the obsolete exception entry."
        )
    if not exc.rationale.strip():
        errors.append(f"{rel}: ScopedLocException requires a non-empty technical rationale.")
    if not exc.compensating_control.strip():
        errors.append(f"{rel}: ScopedLocException requires a non-empty compensating_control.")
    if not exc.burn_down_trigger.strip():
        errors.append(f"{rel}: ScopedLocException requires a non-empty burn_down_trigger.")
    return errors


def _check_loc_cap(
    rel: str,
    line_count: int,
    exceptions: dict[str, ScopedLocException],
) -> list[str]:
    violations: list[str] = []
    default_cap = ADAPTER_MAX_LOC if rel.startswith(ADAPTER_LOC_PREFIXES) else STANDARD_MAX_LOC
    max_loc = default_cap
    if rel in exceptions:
        exc = exceptions[rel]
        violations.extend(_validate_scoped_exception(rel, exc, default_cap))
        max_loc = exc.max_loc
    if line_count > max_loc:
        violations.append(
            f"{rel}: Module has {line_count} lines (cap {max_loc}). "
            "Split along a genuine domain boundary or pure-vs.-effectful seam—never into shallow "
            "pass-through wrappers—or record a bounded ScopedLocException in test_architecture.py."
        )
    return violations


def check_source_violations(
    rel: str,
    source: str,
    *,
    scoped_exceptions: dict[str, ScopedLocException] | None = None,
) -> list[str]:
    """Validate one relative path under src/sourdough/ against all architecture rules."""
    exceptions = SCOPED_LOC_EXCEPTIONS if scoped_exceptions is None else scoped_exceptions
    violations = _check_loc_cap(rel, len(source.splitlines()), exceptions)

    tree = ast.parse(source, filename=rel)
    top = rel.split("/", 1)[0]
    for lineno, mod in _extract_imports(tree):
        if _matches(mod, "external") or _matches(mod, "sourdough.external"):
            violations.append(
                f"{rel}:{lineno}: Core src/sourdough/ MUST NEVER import '{mod}'. "
                "Discover external plugins strictly via entry_points(group='sourdough.connectors')."
            )
            continue
        err: str | None = None
        if top == "foundation":
            err = _check_foundation(rel, lineno, mod)
        elif top == "sdk":
            err = _check_sdk(rel, lineno, mod)
        elif top in TIER1_PACKAGES:
            err = _check_tier1(top, rel, lineno, mod)
        elif rel in {"server.py", "server_wiring.py", "cli.py"}:
            err = _check_tier2_entrypoint(rel, lineno, mod)
        if err:
            violations.append(err)

    violations.extend(_check_pure_decision_calls(rel, tree))
    violations.extend(_check_access_role_free(rel, tree))
    violations.extend(_check_no_broad_suppress(rel, tree))
    violations.extend(_check_subprocess_timeouts(rel, tree))
    violations.extend(_check_storage_select_limits(rel, tree))
    return violations


def test_src_architecture_boundaries() -> None:
    """Enforce 3-tier DIP, stdlib sdk, adapter isolation, LOC caps, and pure-core rules."""
    assert not (SRC_ROOT / "external").exists(), "src/sourdough/external/ must be removed."
    assert not CLIENT_EXTERNAL_ROOT.exists(), "apps/client/src/external/ must be removed."
    all_violations: list[str] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(SRC_ROOT).as_posix()
        source = path.read_text(encoding="utf-8")
        all_violations.extend(check_source_violations(rel, source))
    assert not all_violations, "Architecture boundary violations:\n" + "\n".join(all_violations)


def test_top_level_external_architecture_boundaries() -> None:
    """Enforce one-way DIP, secret-less, zero-raw-net/subprocess, and <=300 LOC on external/."""
    assert EXTERNAL_ROOT.is_dir(), "Top-level external/ package directory must exist."
    py_files = sorted(EXTERNAL_ROOT.rglob("*.py"))
    assert py_files, "Top-level external/ must contain connector driver modules."
    all_violations: list[str] = []
    for path in py_files:
        rel = path.relative_to(EXTERNAL_ROOT).as_posix()
        source = path.read_text(encoding="utf-8")
        all_violations.extend(check_external_violations(rel, source))
    assert not all_violations, "Top-level external/ boundary violations:\n" + "\n".join(
        all_violations
    )


def test_evals_zero_src_imports() -> None:
    """REQ-EVAL-01: Black-box evals/ MUST NEVER import src/sourdough/ internals."""
    if not EVALS_ROOT.exists():
        return
    violations: list[str] = []
    for path in sorted(EVALS_ROOT.rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for lineno, mod in _extract_imports(tree):
            if _matches(mod, "sourdough"):
                violations.append(
                    f"{rel}:{lineno}: evals/ MUST remain 100% black-box (found import '{mod}'). "
                    "Interact strictly via public CLI, :8080 Admin API, Git, or read-only DB."
                )
    assert not violations, "Black-box eval boundary violations:\n" + "\n".join(violations)


def test_sandbox_dockerfile_bundles_all_sdk_modules() -> None:
    """Ensure every stdlib module in src/sourdough/sdk/ is copied into agent-sandbox.Dockerfile."""
    dockerfile = (REPO_ROOT / "deploy" / "agent-sandbox.Dockerfile").read_text(encoding="utf-8")
    sdk_files = sorted(p.name for p in (SRC_ROOT / "sdk").glob("*.py"))
    missing = [name for name in sdk_files if f"src/sourdough/sdk/{name}" not in dockerfile]
    assert not missing, (
        "deploy/agent-sandbox.Dockerfile is missing Plane 2 SDK modules: " + ", ".join(missing)
    )


def test_scoped_loc_exceptions_metadata_and_bounds() -> None:
    """Scoped LOC exceptions must fail closed on missing metadata or exceeded ceilings."""
    for rel, exc in SCOPED_LOC_EXCEPTIONS.items():
        assert (SRC_ROOT / rel).is_file(), f"Stale ScopedLocException target: {rel}"
        default_cap = ADAPTER_MAX_LOC if rel.startswith(ADAPTER_LOC_PREFIXES) else STANDARD_MAX_LOC
        assert not _validate_scoped_exception(rel, exc, default_cap)

    valid_exc = {
        "company/fsm.py": ScopedLocException(
            max_loc=560,
            rationale="Single cohesive transition table; splitting adds shallow wrappers.",
            compensating_control="tests/flows/test_shift_fsm.py boundary & Hypothesis invariants",
            burn_down_trigger="Extract transport serialization when protocol v2 ships.",
        )
    }
    assert not check_source_violations("company/fsm.py", "\n" * 540, scoped_exceptions=valid_exc)
    assert check_source_violations("company/fsm.py", "\n" * 570, scoped_exceptions=valid_exc)

    incomplete_exc = {
        "company/fsm.py": ScopedLocException(
            max_loc=560,
            rationale="",
            compensating_control="",
            burn_down_trigger="",
        )
    }
    incomplete_errors = check_source_violations(
        "company/fsm.py", "\n" * 540, scoped_exceptions=incomplete_exc
    )
    assert len(incomplete_errors) == 3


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
    assert check_external_violations("drivers/mcp/huge.py", "\n" * (ADAPTER_MAX_LOC + 5))
    assert not check_external_violations(
        "drivers/mcp/ok.py",
        "from sourdough.foundation.contracts.connector import HttpClient\n"
        "from sourdough.foundation.errors import ValidationFailedError\n",
    )
    assert check_source_violations("sdk/client.py", "import pydantic\n")
    assert check_source_violations("foundation/errors.py", "import sqlite3\n")
    assert check_source_violations("cli.py", "import sqlalchemy\n")
    assert check_source_violations("company/access/eval.py", "import time\nx = time.time()\n")
    assert check_source_violations(
        "company/access/eval.py", "def f(agent):\n    return agent.role\n"
    )
    assert check_source_violations("external/huge.py", "\n" * (ADAPTER_MAX_LOC + 5))
    # Wave 5 (REQ-REF-17) AST fitness gates negative self-tests:
    assert check_source_violations("company/gateway.py", "import sourdough.server_wiring\n")
    assert check_source_violations("server_wiring.py", "import sourdough.server\n")
    assert check_source_violations("cli.py", "import sourdough.server_wiring\n")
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


def test_core_repo_domain_neutrality_guard() -> None:
    """REQ-CW1-02: Forbid vertical-domain tokens inside Core, founding, external, deploy, client."""
    forbidden_tokens = (
        "nautilus_trader",
        "nautilus-arena",
        "nautilus_api_key",
        "nautilus_webhook_secret",
        "doughnut",
        "quant-hillclimb",
        "hillclimb",
    )
    scan_roots = (
        REPO_ROOT / "src" / "sourdough",
        REPO_ROOT / "templates" / "founding",
        REPO_ROOT / "external",
        REPO_ROOT / "deploy",
        REPO_ROOT / "apps" / "client" / "src",
    )
    text_exts = {".py", ".ts", ".tsx", ".css", ".json", ".yaml", ".yml", ".md", ".sh", ".toml"}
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
            lowered = path.read_text(encoding="utf-8", errors="ignore").lower()
            for tok in forbidden_tokens:
                if tok in lowered:
                    rel = path.relative_to(REPO_ROOT).as_posix()
                    hits.append(f"{rel}: forbidden vertical-domain token '{tok}'")
    assert not hits, "Domain-neutrality violations:\n  " + "\n  ".join(hits)
