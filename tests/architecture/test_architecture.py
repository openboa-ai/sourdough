"""Self-teaching AST architecture and Python coding contract fitness guards."""

from __future__ import annotations

import ast
import io
import pathlib
import re
import tokenize

from sourdough.domain.ids import ENTITY_PREFIXES

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "sourdough"
EVALS_ROOT = REPO_ROOT / "evals"
SCRIPTS_ROOT = REPO_ROOT / "scripts"
DEPLOY_ROOT = REPO_ROOT / "deploy"

LAYER_ORDER: dict[str, int] = {
    "domain": 0,
    "platform": 1,
    "company": 2,
    "api": 3,
    "server": 3,
    "cli": 3,
}

PURE_CORE_LAYERS: frozenset[str] = frozenset({"domain", "company"})
CLOCK_EXEMPT_FILES: frozenset[pathlib.Path] = frozenset({SRC_ROOT / "domain" / "clock.py"})

EXPECTED_GLOSSARY_PREFIXES: dict[str, str] = {
    "company": "cmp",
    "agent": "agt",
    "workspace": "wsp",
    "trigger": "trg",
    "work": "wrk",
    "run": "run",
    "changeset": "chg",
    "finding": "fnd",
    "proposal": "prp",
    "connector": "con",
    "secret": "sec",
    "external_action": "act",
    "external_signal": "sig",
    "audit": "aud",
}

EXPECTED_SCHEMA_TABLES: frozenset[str] = frozenset(
    {
        "company",
        "agents",
        "workspaces",
        "triggers",
        "work",
        "runs",
        "changesets",
        "findings",
        "proposals",
        "connectors",
        "secrets",
        "external_actions",
        "external_signals",
        "budget_windows",
        "audit_log",
    }
)

_SUPPRESSION_RE = re.compile(
    r"#\s*(?:type\s*:\s*ignore|noqa|ruff\s*:\s*noqa|mypy\s*:\s*ignore-errors)\b",
    re.IGNORECASE,
)
_CREATE_TABLE_RE = re.compile(
    r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"`\[]?([a-z_][a-z0-9_]*)[\"`\]]?",
    re.IGNORECASE,
)
_BANNED_CLOCK_ENV_PAIRS: frozenset[tuple[str, str]] = frozenset(
    {
        ("datetime", "now"),
        ("datetime", "today"),
        ("datetime", "utcnow"),
        ("date", "today"),
        ("time", "time"),
        ("time", "time_ns"),
        ("time", "monotonic"),
        ("time", "monotonic_ns"),
        ("time", "perf_counter"),
        ("os", "environ"),
        ("os", "environb"),
        ("os", "getenv"),
        ("os", "getenvb"),
    }
)
_MUTABLE_CTOR_NAMES: frozenset[str] = frozenset(
    {"dict", "list", "set", "bytearray", "defaultdict", "deque", "Counter", "OrderedDict"}
)
FORBIDDEN_CORE_TERMS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sqlalchemy", re.compile(r"\bsqlalchemy\b", re.IGNORECASE)),
    ("alembic", re.compile(r"\balembic\b", re.IGNORECASE)),
    ("postgresql", re.compile(r"\bpostgres(?:ql)?\b", re.IGNORECASE)),
    ("cloudflare", re.compile(r"\bcloudflare\b", re.IGNORECASE)),
    ("stripe", re.compile(r"\bstripe\b", re.IGNORECASE)),
    ("dulwich", re.compile(r"\bdulwich\b", re.IGNORECASE)),
    ("is_oci", re.compile(r"\bis_oci\b")),
)
_BANNED_SHELL_EXEC_ATTRS: frozenset[str] = frozenset(
    {"create_subprocess_shell", "subprocess_shell", "system", "popen"}
)
_BOUNDARY_ONLY_SUBPROCESS_ATTRS: frozenset[str] = frozenset(
    {"create_subprocess_exec", "subprocess_exec"}
)


def _iter_py_files(root: pathlib.Path, *, skip_runs: bool = False) -> list[pathlib.Path]:
    if not root.is_dir():
        return []
    return sorted(
        p
        for p in root.rglob("*.py")
        if "__pycache__" not in p.parts and (not skip_runs or "runs" not in p.parts)
    )


def _rel(path: pathlib.Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def _layer_of(path: pathlib.Path) -> str:
    rel = path.relative_to(SRC_ROOT).parts
    return rel[0].removesuffix(".py") if len(rel) == 1 else rel[0]


def _extract_imports(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                found.append((node.lineno, f"<relative:{node.level}:{node.module or ''}>"))
            elif node.module == "sourdough":
                found.extend((node.lineno, f"sourdough.{alias.name}") for alias in node.names)
            elif node.module:
                found.append((node.lineno, node.module))
    return found


def _check_layer_import(py_file: pathlib.Path, src_layer: str, lineno: int, mod: str) -> str | None:
    if mod.startswith("<relative:"):
        return f"{_rel(py_file)}:{lineno}: [Principle #1] relative import '{mod}'"
    if mod == "sourdough":
        return f"{_rel(py_file)}:{lineno}: [Principle #1] bare `import sourdough`"
    if not mod.startswith("sourdough."):
        return None
    parts = mod.split(".")
    tgt_layer = parts[1] if len(parts) > 1 else ""
    if src_layer == "__init__":
        return f"{_rel(py_file)}:{lineno}: [Principle #1] root `__init__.py` imports '{mod}'"
    if tgt_layer not in LAYER_ORDER:
        return f"{_rel(py_file)}:{lineno}: [Principle #1] unknown target layer '{tgt_layer}'"
    if LAYER_ORDER[tgt_layer] > LAYER_ORDER[src_layer]:
        return (
            f"{_rel(py_file)}:{lineno}: [Principle #1] upward import '{src_layer}' -> "
            f"'{tgt_layer}' ({mod})"
        )
    return None


def test_four_layer_acyclic_dag() -> None:
    violations: list[str] = []
    for py_file in _iter_py_files(SRC_ROOT):
        src_layer = _layer_of(py_file)
        if src_layer not in LAYER_ORDER and src_layer != "__init__":
            violations.append(f"{_rel(py_file)}:1: unregistered top-level layer '{src_layer}'")
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for lineno, mod in _extract_imports(tree):
            err = _check_layer_import(py_file, src_layer, lineno, mod)
            if err is not None:
                violations.append(err)
    assert violations == [], "\n".join(violations)


def _module_name_of(py_file: pathlib.Path) -> str:
    rel = py_file.relative_to(SRC_ROOT.parent).with_suffix("")
    mod = ".".join(rel.parts)
    return mod[:-9] if mod.endswith(".__init__") else mod


def _pop_scc(stack: list[str], on_stack: set[str], root: str) -> list[str]:
    comp: list[str] = []
    while True:
        member = stack.pop()
        on_stack.remove(member)
        comp.append(member)
        if member == root:
            return sorted(comp)


def _find_import_cycles(graph: dict[str, set[str]]) -> list[list[str]]:
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    cycles: list[list[str]] = []

    def _visit(node: str) -> None:
        nonlocal index_counter
        indices[node] = lowlink[node] = index_counter
        index_counter += 1
        stack.append(node)
        on_stack.add(node)
        for dep in sorted(graph.get(node, ())):
            if dep not in graph:
                continue
            if dep not in indices:
                _visit(dep)
                lowlink[node] = min(lowlink[node], lowlink[dep])
            elif dep in on_stack:
                lowlink[node] = min(lowlink[node], indices[dep])
        if lowlink[node] == indices[node]:
            comp = _pop_scc(stack, on_stack, node)
            if len(comp) > 1 or node in graph.get(node, ()):
                cycles.append(comp)

    for mod in sorted(graph):
        if mod not in indices:
            _visit(mod)
    return cycles


def test_zero_intra_layer_import_cycles() -> None:
    files = _iter_py_files(SRC_ROOT)
    known = frozenset(_module_name_of(p) for p in files)
    graph: dict[str, set[str]] = {}
    for py_file in files:
        mod_name = _module_name_of(py_file)
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        deps: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                deps.update(a.name for a in node.names if a.name in known)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                if node.module in known:
                    deps.add(node.module)
                deps.update(
                    f"{node.module}.{a.name}"
                    for a in node.names
                    if f"{node.module}.{a.name}" in known
                )
        graph[mod_name] = deps
    assert _find_import_cycles(graph) == []


def test_sqlite_driver_confined_to_platform_db() -> None:
    allowed_db = SRC_ROOT / "platform" / "db.py"
    violations: list[str] = []
    for py_file in _iter_py_files(SRC_ROOT):
        if py_file == allowed_db:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for lineno, mod in _extract_imports(tree):
            if mod in {"sqlite3", "_sqlite3"} or mod.startswith(("sqlite3.", "_sqlite3.")):
                violations.append(f"{_rel(py_file)}:{lineno}: direct sqlite3 import")
    assert violations == [], "\n".join(violations)


def test_subprocess_confined_to_platform_and_zero_shell_true() -> None:
    violations: list[str] = []
    for py_file in _iter_py_files(SRC_ROOT):
        layer = _layer_of(py_file)
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for lineno, mod in _extract_imports(tree):
            if layer != "platform" and (mod == "subprocess" or mod.startswith("subprocess.")):
                violations.append(f"{_rel(py_file)}:{lineno}: subprocess outside platform/")
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            attr = node.func.attr if isinstance(node.func, ast.Attribute) else ""
            if attr in _BANNED_SHELL_EXEC_ATTRS:
                violations.append(f"{_rel(py_file)}:{node.lineno}: banned shell call '{attr}'")
            if layer != "platform" and attr in _BOUNDARY_ONLY_SUBPROCESS_ATTRS:
                violations.append(f"{_rel(py_file)}:{node.lineno}: '{attr}' outside platform/")
            violations.extend(
                f"{_rel(py_file)}:{node.lineno}: shell=True forbidden"
                for kw in node.keywords
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value
            )
    assert violations == [], "\n".join(violations)


def test_evals_zero_src_imports() -> None:
    violations: list[str] = []
    for py_file in _iter_py_files(EVALS_ROOT, skip_runs=True):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        violations.extend(
            f"{_rel(py_file)}:{lineno}: evals imports '{mod}'"
            for lineno, mod in _extract_imports(tree)
            if mod == "sourdough" or mod.startswith("sourdough.")
        )
    assert violations == [], "\n".join(violations)


def test_zero_any_and_zero_lint_suppressions() -> None:
    violations: list[str] = []
    targets = (
        _iter_py_files(SRC_ROOT)
        + _iter_py_files(EVALS_ROOT, skip_runs=True)
        + _iter_py_files(SCRIPTS_ROOT)
    )
    for py_file in targets:
        text = py_file.read_text(encoding="utf-8")
        violations.extend(
            f"{_rel(py_file)}:{tok.start[0]}: suppression comment forbidden"
            for tok in tokenize.generate_tokens(io.StringIO(text).readline)
            if tok.type == tokenize.COMMENT and _SUPPRESSION_RE.search(tok.string)
        )
        tree = ast.parse(text, filename=str(py_file))
        violations.extend(
            f"{_rel(py_file)}:{node.lineno}: Any import forbidden"
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            and node.module in {"typing", "typing_extensions"}
            and any(alias.name == "Any" for alias in node.names)
        )
    assert violations == [], "\n".join(violations)


def test_zero_float_money_fields() -> None:
    violations: list[str] = []
    for py_file in _iter_py_files(SRC_ROOT):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                ann = ast.unparse(node.annotation)
                if node.target.id.endswith(("_micros", "_bps")) and "float" in ann:
                    violations.append(f"{_rel(py_file)}:{node.lineno}: float money field")
            elif isinstance(node, ast.arg) and node.annotation is not None:
                ann = ast.unparse(node.annotation)
                if node.arg.endswith(("_micros", "_bps")) and "float" in ann:
                    violations.append(f"{_rel(py_file)}:{node.lineno}: float money arg")
    assert violations == [], "\n".join(violations)


def test_pure_core_no_direct_wall_clock_or_env() -> None:
    violations: list[str] = []
    for py_file in _iter_py_files(SRC_ROOT):
        layer = _layer_of(py_file)
        if layer not in PURE_CORE_LAYERS or py_file in CLOCK_EXEMPT_FILES:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        violations.extend(
            f"{_rel(py_file)}:{node.lineno}: direct `{node.value.id}.{node.attr}`"
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and (node.value.id, node.attr) in _BANNED_CLOCK_ENV_PAIRS
        )
    assert violations == [], "\n".join(violations)


def _is_mutable_initializer(value: ast.AST | None) -> bool:
    if isinstance(value, (ast.List, ast.Set, ast.Dict, ast.ListComp, ast.SetComp, ast.DictComp)):
        return True
    if isinstance(value, ast.Tuple):
        return any(_is_mutable_initializer(elt) for elt in value.elts)
    return (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id in _MUTABLE_CTOR_NAMES
    )


def test_zero_mutable_module_globals_in_src() -> None:
    violations: list[str] = []
    for py_file in _iter_py_files(SRC_ROOT):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        violations.extend(
            f"{_rel(py_file)}:{stmt.lineno}: mutable module global"
            for stmt in tree.body
            if isinstance(stmt, (ast.AnnAssign, ast.Assign)) and _is_mutable_initializer(stmt.value)
        )
    assert violations == [], "\n".join(violations)


def test_glossary_and_schema_parity() -> None:
    assert dict(ENTITY_PREFIXES) == EXPECTED_GLOSSARY_PREFIXES
    schema_path = SRC_ROOT / "platform" / "schema.sql"
    assert schema_path.is_file(), "platform/schema.sql missing"
    schema_text = schema_path.read_text(encoding="utf-8")
    tables = {m.group(1).lower() for m in _CREATE_TABLE_RE.finditer(schema_text)}
    assert tables == EXPECTED_SCHEMA_TABLES


def test_zero_legacy_or_cloud_vendor_leaks() -> None:
    violations: list[str] = []
    scan_files = _iter_py_files(SRC_ROOT) + _iter_py_files(EVALS_ROOT, skip_runs=True)
    if DEPLOY_ROOT.is_dir():
        scan_files += sorted(p for p in DEPLOY_ROOT.rglob("*") if p.is_file())
    for path in scan_files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        for label, pat in FORBIDDEN_CORE_TERMS:
            match = pat.search(text)
            if match is not None:
                lineno = text.count("\n", 0, match.start()) + 1
                violations.append(f"{_rel(path)}:{lineno}: forbidden Core term '{label}'")
    assert violations == [], "\n".join(violations)
