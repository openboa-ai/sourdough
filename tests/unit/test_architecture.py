"""Self-teaching AST architecture & Python coding contract fitness guards for Sourdough v3."""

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

CLOCK_EXEMPT_FILES: frozenset[pathlib.Path] = frozenset(
    {
        SRC_ROOT / "domain" / "clock.py",
        SRC_ROOT / "domain" / "ids.py",
    }
)

EXPECTED_GLOSSARY_PREFIXES: dict[str, str] = {
    "company": "cmp",
    "agent": "agt",
    "task": "tsk",
    "trigger": "trg",
    "session": "ses",
    "proposal": "prp",
    "external_action": "act",
    "finding": "fnd",
    "connector": "con",
    "secret": "sec",
    "audit": "aud",
}

EXPECTED_SCHEMA_TABLES: frozenset[str] = frozenset(
    {
        "company",
        "agents",
        "triggers",
        "tasks",
        "sessions",
        "findings",
        "secrets",
        "connectors",
        "external_actions",
        "proposals",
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
    ("nats", re.compile(r"\bnats(?:-jetstream)?\b", re.IGNORECASE)),
    ("cloudflare", re.compile(r"\bcloudflare\b", re.IGNORECASE)),
    ("wrangler", re.compile(r"\bwrangler\b", re.IGNORECASE)),
    ("chowder", re.compile(r"\bchowder\b", re.IGNORECASE)),
    ("stripe", re.compile(r"\bstripe\b", re.IGNORECASE)),
    ("dulwich", re.compile(r"\bdulwich\b", re.IGNORECASE)),
)
_BANNED_SHELL_EXEC_ATTRS: frozenset[str] = frozenset(
    {"create_subprocess_shell", "subprocess_shell", "system", "popen"}
)
_BANNED_PROCESS_EXEC_ATTRS: frozenset[str] = frozenset(
    {
        "posix_spawn",
        "posix_spawnp",
        "execl",
        "execle",
        "execlp",
        "execlpe",
        "execv",
        "execve",
        "execvp",
        "execvpe",
        "spawnl",
        "spawnle",
        "spawnlp",
        "spawnlpe",
        "spawnv",
        "spawnve",
        "spawnvp",
        "spawnvpe",
    }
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
        return (
            f"{_rel(py_file)}:{lineno}: [Principle #1] relative import '{mod}' "
            "-> HOW TO FIX: Use full absolute imports (`from sourdough...`)."
        )
    if mod == "sourdough":
        return (
            f"{_rel(py_file)}:{lineno}: [Principle #1] bare `import sourdough` inside "
            f"layer '{src_layer}' -> HOW TO FIX: Import explicit submodule paths."
        )
    if not mod.startswith("sourdough."):
        return None
    parts = mod.split(".")
    tgt_layer = parts[1] if len(parts) > 1 else ""
    if src_layer == "__init__":
        return (
            f"{_rel(py_file)}:{lineno}: [Principle #1] root `__init__.py` imports '{mod}' "
            "-> HOW TO FIX: Keep package root free of higher-layer imports."
        )
    if tgt_layer not in LAYER_ORDER:
        return (
            f"{_rel(py_file)}:{lineno}: [Principle #1] unknown target layer '{tgt_layer}' ({mod}) "
            "-> HOW TO FIX: Use the 4-layer DAG (domain/platform/company/api + root cli/server)."
        )
    if LAYER_ORDER[tgt_layer] > LAYER_ORDER[src_layer]:
        return (
            f"{_rel(py_file)}:{lineno}: [Principle #1] upward import from '{src_layer}' to "
            f"'{tgt_layer}' ({mod}) -> HOW TO FIX: Depend strictly downward "
            "(api|server|cli -> company -> platform -> domain)."
        )
    return None


def test_four_layer_acyclic_dag() -> None:
    """Enforce strict 4-layer acyclic DAG across `src/sourdough/` (`PRINCIPLES.md` #1, #2)."""
    violations: list[str] = []
    for py_file in _iter_py_files(SRC_ROOT):
        src_layer = _layer_of(py_file)
        if src_layer not in LAYER_ORDER and src_layer != "__init__":
            violations.append(
                f"{_rel(py_file)}:1: [Principle #1] unregistered top-level layer '{src_layer}' "
                "-> HOW TO FIX: Place modules inside domain/, platform/, company/, api/, "
                "or root cli.py/server.py."
            )
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for lineno, mod in _extract_imports(tree):
            err = _check_layer_import(py_file, src_layer, lineno, mod)
            if err is not None:
                violations.append(err)
    assert violations == [], "\n".join(violations)
    # Self-test upward, relative, and bare-import rejection.
    dummy = SRC_ROOT / "domain" / "fake.py"
    for src_l, mod in (
        ("domain", "sourdough.platform.db"),
        ("platform", "sourdough.company.company"),
        ("company", "sourdough.api.control"),
        ("company", "sourdough.server"),
        ("company", "sourdough.cli"),
        ("__init__", "sourdough.domain.ids"),
        ("domain", "sourdough"),
        ("domain", "<relative:1:ids>"),
    ):
        assert _check_layer_import(dummy, src_l, 1, mod) is not None
    assert _check_layer_import(dummy, "platform", 1, "sourdough.domain.ids") is None


def test_sqlite_driver_confined_to_platform_db() -> None:
    """Confine `sqlite3`/`_sqlite3` imports strictly to `platform/db.py`."""
    violations: list[str] = []
    allowed_db = SRC_ROOT / "platform" / "db.py"
    for py_file in _iter_py_files(SRC_ROOT):
        if py_file == allowed_db:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for lineno, mod in _extract_imports(tree):
            if mod in {"sqlite3", "_sqlite3"} or mod.startswith(("sqlite3.", "_sqlite3.")):
                violations.append(
                    f"{_rel(py_file)}:{lineno}: [Principle #4] direct sqlite3 import outside "
                    "platform/db.py -> HOW TO FIX: Route SQL via CompanyDatabase handles."
                )
    assert violations == [], "\n".join(violations)


def test_evals_zero_src_imports() -> None:
    """Enforce zero product-code coupling inside `evals/` (`PRINCIPLES.md` #7)."""
    violations: list[str] = []
    for py_file in _iter_py_files(EVALS_ROOT, skip_runs=True):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for lineno, mod in _extract_imports(tree):
            if mod == "sourdough" or mod.startswith("sourdough."):
                violations.append(
                    f"{_rel(py_file)}:{lineno}: [Principle #7] black-box eval imports '{mod}' "
                    "-> HOW TO FIX: Interact strictly via HTTP `/api/v1` and CLI subprocesses."
                )
    assert violations == [], "\n".join(violations)


def _collect_typing_aliases(tree: ast.AST) -> set[str]:
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in {"typing", "typing_extensions"}:
                    aliases.add(alias.asname or alias.name)
    return aliases


def test_zero_any_and_zero_lint_suppressions() -> None:
    """Forbid `typing.Any` (import or attribute) and inline suppressions in runtime/eval/scripts."""
    violations: list[str] = []
    targets = (
        _iter_py_files(SRC_ROOT)
        + _iter_py_files(EVALS_ROOT, skip_runs=True)
        + _iter_py_files(SCRIPTS_ROOT)
    )
    for py_file in targets:
        text = py_file.read_text(encoding="utf-8")
        violations.extend(
            f"{_rel(py_file)}:{tok.start[0]}: [Principle #1] lint/type suppression comment "
            "-> HOW TO FIX: Fix the root typing or lint defect instead of suppressing it."
            for tok in tokenize.generate_tokens(io.StringIO(text).readline)
            if tok.type == tokenize.COMMENT and _SUPPRESSION_RE.search(tok.string)
        )
        tree = ast.parse(text, filename=str(py_file))
        typing_aliases = _collect_typing_aliases(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module in {"typing", "typing_extensions"}
                and any(alias.name == "Any" for alias in node.names)
            ):
                violations.append(
                    f"{_rel(py_file)}:{node.lineno}: [Principle #1] disallowed Any import "
                    "-> HOW TO FIX: Use `object` or explicit TypedDict/dataclass."
                )
            elif (
                isinstance(node, ast.Attribute)
                and node.attr == "Any"
                and isinstance(node.value, ast.Name)
                and node.value.id in typing_aliases
            ):
                violations.append(
                    f"{_rel(py_file)}:{node.lineno}: [Principle #1] disallowed "
                    f"`{node.value.id}.Any` -> HOW TO FIX: Use `object` or explicit dataclass."
                )
    assert violations == [], "\n".join(violations)


def _ann_target_name(target: ast.AST) -> str:
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return ""


def test_zero_float_money_fields() -> None:
    """Ensure every `*_micros` / `*_bps` field, attribute, and arg uses exact `int`."""
    violations: list[str] = []
    for py_file in _iter_py_files(SRC_ROOT):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.AnnAssign):
                name = _ann_target_name(node.target)
                ann = ast.unparse(node.annotation)
                if name and name.endswith(("_micros", "_bps")) and "float" in ann:
                    violations.append(
                        f"{_rel(py_file)}:{node.lineno}: [Principle #5] float money field "
                        f"'{name}: {ann}' -> HOW TO FIX: Use exact integer `int` units."
                    )
            elif isinstance(node, ast.arg) and node.annotation is not None:
                ann = ast.unparse(node.annotation)
                if node.arg.endswith(("_micros", "_bps")) and "float" in ann:
                    violations.append(
                        f"{_rel(py_file)}:{node.lineno}: [Principle #5] float money param "
                        f"'{node.arg}: {ann}' -> HOW TO FIX: Use exact integer `int` units."
                    )
    assert violations == [], "\n".join(violations)


def _collect_clock_env_imports(tree: ast.AST) -> tuple[dict[str, str], dict[str, str]]:
    mod_aliases: dict[str, str] = {}
    direct_banned: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in {"os", "time", "datetime"}:
                    mod_aliases[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module in {"os", "time", "datetime"}:
            for alias in node.names:
                if (node.module, alias.name) in _BANNED_CLOCK_ENV_PAIRS:
                    direct_banned[alias.asname or alias.name] = f"{node.module}.{alias.name}"
                elif alias.name in {"datetime", "date"}:
                    mod_aliases[alias.asname or alias.name] = alias.name
    return mod_aliases, direct_banned


def test_pure_core_no_direct_wall_clock_or_env() -> None:
    """Keep pure core layers (`domain/`, `company/`) free of wall-clock and `os.environ` reads."""
    violations: list[str] = []
    for py_file in _iter_py_files(SRC_ROOT):
        layer = _layer_of(py_file)
        if layer not in PURE_CORE_LAYERS or py_file in CLOCK_EXEMPT_FILES:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        mod_aliases, direct_banned = _collect_clock_env_imports(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                resolved = mod_aliases.get(node.value.id, node.value.id)
                if (resolved, node.attr) in _BANNED_CLOCK_ENV_PAIRS:
                    violations.append(
                        f"{_rel(py_file)}:{node.lineno}: [Principle #3] direct "
                        f"`{resolved}.{node.attr}` in pure core layer `{layer}/` "
                        "-> HOW TO FIX: Inject `Clock` or explicit config."
                    )
            elif (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Attribute)
                and isinstance(node.value.value, ast.Name)
            ):
                base_mod = mod_aliases.get(node.value.value.id, node.value.value.id)
                if (
                    base_mod == "datetime"
                    and (node.value.attr, node.attr) in _BANNED_CLOCK_ENV_PAIRS
                ):
                    violations.append(
                        f"{_rel(py_file)}:{node.lineno}: [Principle #3] direct "
                        f"`datetime.{node.value.attr}.{node.attr}` in pure core layer `{layer}/` "
                        "-> HOW TO FIX: Inject `Clock` or explicit config."
                    )
            elif isinstance(node, ast.Name) and node.id in direct_banned:
                violations.append(
                    f"{_rel(py_file)}:{node.lineno}: [Principle #3] direct "
                    f"`{direct_banned[node.id]}` in pure core layer `{layer}/` "
                    "-> HOW TO FIX: Inject `Clock` or explicit config."
                )
    assert violations == [], "\n".join(violations)


def test_zero_broad_contextlib_suppress() -> None:
    """Forbid `suppress(Exception | BaseException)` via attribute or direct import."""
    violations: list[str] = []
    for py_file in _iter_py_files(SRC_ROOT):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            is_suppress = (
                isinstance(node.func, ast.Attribute) and node.func.attr == "suppress"
            ) or (isinstance(node.func, ast.Name) and node.func.id == "suppress")
            if not is_suppress:
                continue
            violations.extend(
                f"{_rel(py_file)}:{node.lineno}: [Principle #5] broad "
                f"`suppress({arg.id})` -> HOW TO FIX: Suppress narrow typed errors."
                for arg in node.args
                if isinstance(arg, ast.Name) and arg.id in {"Exception", "BaseException"}
            )
    assert violations == [], "\n".join(violations)


def _is_mutable_initializer(value: ast.AST | None) -> bool:
    if isinstance(value, (ast.List, ast.Set, ast.Dict, ast.ListComp, ast.SetComp, ast.DictComp)):
        return True
    if isinstance(value, ast.Tuple):
        return any(_is_mutable_initializer(elt) for elt in value.elts)
    if isinstance(value, ast.Call):
        if isinstance(value.func, ast.Name) and value.func.id in _MUTABLE_CTOR_NAMES:
            return True
        if (
            isinstance(value.func, ast.Attribute)
            and isinstance(value.func.value, ast.Name)
            and value.func.value.id == "dict"
            and value.func.attr == "fromkeys"
        ):
            return True
    return False


def _assign_target_names(target: ast.AST) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [name for elt in target.elts for name in _assign_target_names(elt)]
    return []


def _find_mutable_module_globals(tree: ast.Module, *, rel_path: str) -> list[str]:
    violations: list[str] = []
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and _is_mutable_initializer(stmt.value)
        ):
            violations.append(
                f"{rel_path}:{stmt.lineno}: [Principle #3] mutable module global "
                f"'{stmt.target.id}' -> HOW TO FIX: Use `tuple`/`frozenset`/`MappingProxyType` "
                "or instance state."
            )
        elif isinstance(stmt, ast.Assign) and _is_mutable_initializer(stmt.value):
            violations.extend(
                f"{rel_path}:{stmt.lineno}: [Principle #3] mutable module global '{name}' "
                "-> HOW TO FIX: Use `tuple`/`frozenset`/`MappingProxyType` or instance state."
                for tgt in stmt.targets
                for name in _assign_target_names(tgt)
            )
    return violations


def test_zero_mutable_module_globals_in_src() -> None:
    """Ban ALL mutable module-level globals (including UPPERCASE) across `src/sourdough/`."""
    violations: list[str] = []
    for py_file in _iter_py_files(SRC_ROOT):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        violations.extend(_find_mutable_module_globals(tree, rel_path=_rel(py_file)))
    assert violations == [], "\n".join(violations)

    for bad_code in (
        "UPPER_MAP = {'a': 1}",
        "UPPER_LIST: list[int] = [1, 2]",
        "UPPER_SET = {x for x in (1, 2)}",
        "UPPER_COMP = [x for x in (1, 2)]",
        "UPPER_DCOMP = {k: k for k in ('a',)}",
        "CACHE = dict()",
        "A, B = [], {}",
        "BUF = bytearray()",
        "KEYS = dict.fromkeys(('a', 'b'))",
        "DD = defaultdict(list)",
    ):
        assert _find_mutable_module_globals(ast.parse(bad_code), rel_path="src/sourdough/x.py")
    assert (
        _find_mutable_module_globals(
            ast.parse(
                "from types import MappingProxyType\n"
                "OK_TUP = (1, 2)\n"
                "OK_SET = frozenset({'a'})\n"
                "OK_MAP = MappingProxyType({'a': 1})\n"
            ),
            rel_path="src/sourdough/x.py",
        )
        == []
    )


def test_glossary_and_schema_parity() -> None:
    """Verify exact 11-prefix `domain/ids.py` and 12-table `platform/schema.sql` parity."""
    assert dict(ENTITY_PREFIXES) == EXPECTED_GLOSSARY_PREFIXES
    schema_text = (SRC_ROOT / "platform" / "schema.sql").read_text(encoding="utf-8")
    tables = {m.group(1).lower() for m in _CREATE_TABLE_RE.finditer(schema_text)}
    assert tables == EXPECTED_SCHEMA_TABLES


def test_zero_legacy_or_cloud_vendor_leaks() -> None:
    """Verify zero legacy ORM/Dulwich/SaaS/cloud-vendor references across Core code & deploy."""
    violations: list[str] = []
    scan_files = (
        _iter_py_files(SRC_ROOT)
        + _iter_py_files(EVALS_ROOT, skip_runs=True)
        + (sorted(p for p in DEPLOY_ROOT.rglob("*") if p.is_file()) if DEPLOY_ROOT.is_dir() else [])
    )
    for path in scan_files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        for label, pat in FORBIDDEN_CORE_TERMS:
            match = pat.search(text)
            if match is not None:
                lineno = text.count("\n", 0, match.start()) + 1
                violations.append(
                    f"{_rel(path)}:{lineno}: [Principle #2] forbidden Core reference '{label}' "
                    "-> HOW TO FIX: Keep Sourdough Core strictly vendor-neutral and harness-native."
                )
    assert violations == [], "\n".join(violations)


def _module_name_of(py_file: pathlib.Path) -> str:
    rel = py_file.relative_to(SRC_ROOT.parent).with_suffix("")
    mod = ".".join(rel.parts)
    return mod[:-9] if mod.endswith(".__init__") else mod


def _extract_module_deps(tree: ast.AST, known_modules: frozenset[str]) -> set[str]:
    deps: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            deps.update(a.name for a in node.names if a.name in known_modules)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module in known_modules:
                deps.add(node.module)
            deps.update(
                f"{node.module}.{a.name}"
                for a in node.names
                if f"{node.module}.{a.name}" in known_modules
            )
    return deps


def _pop_scc_component(stack: list[str], on_stack: set[str], root: str) -> list[str]:
    component: list[str] = []
    while True:
        member = stack.pop()
        on_stack.remove(member)
        component.append(member)
        if member == root:
            return sorted(component)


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
            component = _pop_scc_component(stack, on_stack, node)
            if len(component) > 1:
                cycles.append(component)

    for mod in sorted(graph):
        if mod not in indices:
            _visit(mod)
    return cycles


def test_zero_intra_layer_import_cycles() -> None:
    """Enforce zero circular imports across all modules, including within one layer."""
    py_files = _iter_py_files(SRC_ROOT)
    mod_to_file = {_module_name_of(p): _rel(p) for p in py_files}
    known_modules = frozenset(mod_to_file)
    graph: dict[str, set[str]] = {}
    for py_file in py_files:
        mod = _module_name_of(py_file)
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        graph[mod] = _extract_module_deps(tree, known_modules)
    cycles = _find_import_cycles(graph)
    violations = [
        f"{mod_to_file[cycle[0]]}:1: [Principle #3] circular module import "
        f"({' <-> '.join(cycle)}) "
        "-> HOW TO FIX: Extract shared contracts downward or inject via a Protocol."
        for cycle in cycles
    ]
    assert violations == [], "\n".join(violations)


def test_import_cycle_guard_catches_both_import_forms() -> None:
    """Self-test intra-layer cycle guard on both `from pkg.mod import x` and `from pkg import m`."""
    known = frozenset({"sourdough.company.a", "sourdough.company.b"})
    direct_graph = {
        "sourdough.company.a": _extract_module_deps(
            ast.parse("from sourdough.company.b import foo"), known
        ),
        "sourdough.company.b": _extract_module_deps(
            ast.parse("from sourdough.company.a import bar"), known
        ),
    }
    assert _find_import_cycles(direct_graph) == [["sourdough.company.a", "sourdough.company.b"]]
    submod_graph = {
        "sourdough.company.a": _extract_module_deps(
            ast.parse("from sourdough.company import b"), known
        ),
        "sourdough.company.b": _extract_module_deps(
            ast.parse("from sourdough.company import a"), known
        ),
    }
    assert _find_import_cycles(submod_graph) == [["sourdough.company.a", "sourdough.company.b"]]


def _check_subprocess_import(node: ast.Import, *, rel_path: str, in_platform: bool) -> list[str]:
    violations: list[str] = []
    for alias in node.names:
        mod = alias.name
        if mod == "pty" or mod.startswith("pty."):
            violations.append(
                f"{rel_path}:{node.lineno}: [Principle #4] disallowed `{mod}` import "
                "-> HOW TO FIX: Use argv-list `create_subprocess_exec` inside platform/."
            )
        elif not in_platform and (
            mod in {"subprocess", "asyncio.subprocess"} or mod.startswith("subprocess.")
        ):
            violations.append(
                f"{rel_path}:{node.lineno}: [Principle #4] `{mod}` import outside "
                "platform/ -> HOW TO FIX: Confine host subprocess execution to platform/."
            )
    return violations


def _check_subprocess_import_from(
    node: ast.ImportFrom, *, rel_path: str, in_platform: bool
) -> list[str]:
    mod = node.module
    if not mod:
        return []
    violations: list[str] = []
    if mod == "pty" or mod.startswith("pty."):
        violations.append(
            f"{rel_path}:{node.lineno}: [Principle #4] disallowed `{mod}` import "
            "-> HOW TO FIX: Use argv-list `create_subprocess_exec` inside platform/."
        )
    elif not in_platform and (
        mod in {"subprocess", "asyncio.subprocess"} or mod.startswith("subprocess.")
    ):
        violations.append(
            f"{rel_path}:{node.lineno}: [Principle #4] `{mod}` import outside platform/ "
            "-> HOW TO FIX: Confine host subprocess execution strictly to platform/."
        )
    for alias in node.names:
        name = alias.name
        if (mod == "asyncio" and name == "create_subprocess_shell") or (
            mod == "os" and name in (_BANNED_SHELL_EXEC_ATTRS | _BANNED_PROCESS_EXEC_ATTRS)
        ):
            violations.append(
                f"{rel_path}:{node.lineno}: [Principle #4] disallowed import "
                f"`from {mod} import {name}` -> HOW TO FIX: Use argv-list "
                "`create_subprocess_exec` inside platform/."
            )
        elif (
            not in_platform
            and mod == "asyncio"
            and name in {"create_subprocess_exec", "subprocess"}
        ):
            violations.append(
                f"{rel_path}:{node.lineno}: [Principle #4] `asyncio.{name}` "
                "outside platform/ -> HOW TO FIX: Confine subprocesses to platform/."
            )
    return violations


def _check_subprocess_imports(tree: ast.AST, *, rel_path: str, in_platform: bool) -> list[str]:
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            violations.extend(
                _check_subprocess_import(node, rel_path=rel_path, in_platform=in_platform)
            )
        elif isinstance(node, ast.ImportFrom):
            violations.extend(
                _check_subprocess_import_from(node, rel_path=rel_path, in_platform=in_platform)
            )
    return violations


def _check_subprocess_call(node: ast.Call, *, rel_path: str, in_platform: bool) -> list[str]:
    violations: list[str] = []
    func = node.func
    attr = (
        func.attr
        if isinstance(func, ast.Attribute)
        else (func.id if isinstance(func, ast.Name) else "")
    )
    if attr in _BANNED_SHELL_EXEC_ATTRS or attr in _BANNED_PROCESS_EXEC_ATTRS:
        violations.append(
            f"{rel_path}:{node.lineno}: [Principle #4] disallowed process/shell call `{attr}()` "
            "-> HOW TO FIX: Use argv-list `create_subprocess_exec` inside platform/."
        )
    elif (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == "pty"
        and attr == "spawn"
    ):
        violations.append(
            f"{rel_path}:{node.lineno}: [Principle #4] `pty.spawn()` call "
            "-> HOW TO FIX: Use argv-list `create_subprocess_exec` inside platform/."
        )
    elif not in_platform and attr in _BOUNDARY_ONLY_SUBPROCESS_ATTRS:
        violations.append(
            f"{rel_path}:{node.lineno}: [Principle #4] `{attr}()` outside platform/ "
            "-> HOW TO FIX: Confine host subprocess execution strictly to platform/."
        )
    violations.extend(
        f"{rel_path}:{node.lineno}: [Principle #4] non-False `shell=` subprocess argument "
        "-> HOW TO FIX: Omit `shell` or pass literal `shell=False` with an explicit argv list."
        for kw in node.keywords
        if kw.arg == "shell"
        and not (isinstance(kw.value, ast.Constant) and kw.value.value is False)
    )
    return violations


def _find_subprocess_violations(tree: ast.AST, *, rel_path: str, in_platform: bool) -> list[str]:
    violations = _check_subprocess_imports(tree, rel_path=rel_path, in_platform=in_platform)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            violations.extend(
                _check_subprocess_call(node, rel_path=rel_path, in_platform=in_platform)
            )
    return violations


def test_subprocess_confined_to_platform_and_no_shell_true() -> None:
    """Confine host subprocess spawning strictly to `platform/` with zero shell execution."""
    violations: list[str] = []
    platform_dir = SRC_ROOT / "platform"
    for py_file in _iter_py_files(SRC_ROOT):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        violations.extend(
            _find_subprocess_violations(
                tree, rel_path=_rel(py_file), in_platform=(platform_dir in py_file.parents)
            )
        )
    assert violations == [], "\n".join(violations)


def test_subprocess_guard_catches_violations() -> None:
    """Self-test subprocess confinement, indirect import aliases, and shell-execution bans."""
    bad_cases: tuple[tuple[str, str, bool], ...] = (
        (
            "import subprocess\nsubprocess.run(['echo', 'ok'])",
            "src/sourdough/cli.py",
            False,
        ),
        (
            "import asyncio\nasyncio.create_subprocess_exec('codex')",
            "src/sourdough/company/x.py",
            False,
        ),
        (
            "from asyncio import create_subprocess_exec as cse\ncse('codex')",
            "src/sourdough/company/x.py",
            False,
        ),
        ("import asyncio.subprocess", "src/sourdough/company/x.py", False),
        (
            "from asyncio import create_subprocess_shell as css\ncss('sh')",
            "src/sourdough/platform/x.py",
            True,
        ),
        ("from os import system as run_sh\nrun_sh('id')", "src/sourdough/platform/x.py", True),
        ("from os import popen as p\np('id')", "src/sourdough/platform/x.py", True),
        ("loop.subprocess_exec(proto, 'codex')", "src/sourdough/company/x.py", False),
        ("loop.subprocess_shell(proto, 'sh')", "src/sourdough/platform/x.py", True),
        ("os.posix_spawn('/bin/sh', ['sh'], {})", "src/sourdough/platform/x.py", True),
        ("import pty\npty.spawn('/bin/sh')", "src/sourdough/platform/x.py", True),
        (
            "import subprocess\nsubprocess.run('ls', shell=True)",
            "src/sourdough/platform/x.py",
            True,
        ),
        ("import subprocess\nsubprocess.run('ls', shell=1)", "src/sourdough/platform/x.py", True),
        (
            "import subprocess\nsubprocess.run('ls', shell=flag)",
            "src/sourdough/platform/x.py",
            True,
        ),
    )
    for code, rel_path, in_platform in bad_cases:
        hits = _find_subprocess_violations(
            ast.parse(code), rel_path=rel_path, in_platform=in_platform
        )
        assert hits, f"Expected violation for: {code!r}"

    assert (
        _find_subprocess_violations(
            ast.parse("import asyncio\nasyncio.create_subprocess_exec('codex')"),
            rel_path="src/sourdough/platform/workers.py",
            in_platform=True,
        )
        == []
    )
    assert (
        _find_subprocess_violations(
            ast.parse("import subprocess\nsubprocess.run(['codex'], shell=False)"),
            rel_path="src/sourdough/platform/git_cli.py",
            in_platform=True,
        )
        == []
    )


MAX_SRC_MODULE_LINES: int = 550

# Explicit Deep Module size ceilings for cohesive security/state-machine modules (> 550 LOC).
# Any file shrinking to <= MAX_SRC_MODULE_LINES must be removed from this registry.
DEEP_MODULE_EXCEPTIONS: dict[str, tuple[int, str]] = {
    "src/sourdough/platform/egress.py": (
        1130,
        "DNS-pinned SSRF HTTP/MCP outbound gateway and TLS SNI transport seam",
    ),
    "src/sourdough/company/scheduler.py": (
        1015,
        "Concurrent session dispatcher, live budget kill, and crash convergence",
    ),
    "src/sourdough/company/merge_gate.py": (
        990,
        "Host-staged Git isolation, standing checks, and atomic CAS merge/undo",
    ),
    "src/sourdough/company/outbound.py": (
        935,
        "Idempotent external action state machine and financial budget reservation",
    ),
    "src/sourdough/company/proposals.py": (
        860,
        "Deterministic 4 Human Stops resolution and fulfillment state machine",
    ),
    "src/sourdough/company/company.py": (
        850,
        "Company lifecycle, agents, findings, and serialized 0ms pause authority",
    ),
    "src/sourdough/platform/containment.py": (
        830,
        "Fail-closed OCI container and host OS sandbox provider implementations",
    ),
    "src/sourdough/platform/llm_proxy.py": (
        830,
        "Allowlisted BYOK inference proxy with streaming usage metering and 0ms revoke",
    ),
    "src/sourdough/company/mcp_tools.py": (
        780,
        "Streamable HTTP MCP server exposing the 7 Company OS worker tools",
    ),
    "src/sourdough/platform/git_cli.py": (
        760,
        "Standard git CLI bare workspace, standalone clones, and atomic CAS refs",
    ),
    "src/sourdough/platform/llm_codec.py": (
        665,
        "Pure SSE/JSON provider codecs, rate cards, and exact integer cost math",
    ),
    "src/sourdough/platform/harness_cli.py": (
        660,
        "Pure frontier CLI argv/env builders and JSONL event parsers",
    ),
    "src/sourdough/domain/policy.py": (
        605,
        "Pure path normalization, protected-path classification, and policy rules",
    ),
    "src/sourdough/company/triggers.py": (
        570,
        "Calendar-aware $0-idle trigger creation, prechecks, and circuit breaker",
    ),
    "src/sourdough/company/tasks.py": (
        565,
        "Single-owner task lifecycle, child spawning, steering, cancellation, and parent wakeups",
    ),
}


def _check_module_size_bounds(
    line_counts: dict[str, int],
    *,
    max_lines: int,
    exceptions: dict[str, tuple[int, str]],
) -> list[str]:
    violations: list[str] = []
    for rel_path, count in sorted(line_counts.items()):
        if count <= max_lines:
            continue
        entry = exceptions.get(rel_path)
        if entry is None:
            violations.append(
                f"{rel_path}:1: [Principle #1] module has {count} lines (> {max_lines}) "
                "-> HOW TO FIX: Split into cohesive modules or register a justified Deep Module "
                "ceiling in `DEEP_MODULE_EXCEPTIONS`."
            )
            continue
        ceiling, rationale = entry
        if not rationale.strip():
            violations.append(
                f"{rel_path}:1: [Principle #1] empty rationale in `DEEP_MODULE_EXCEPTIONS`."
            )
        if count > ceiling:
            violations.append(
                f"{rel_path}:1: [Principle #1] Deep Module grew to {count} lines "
                f"(> ceiling {ceiling}) -> HOW TO FIX: Subtract or extract cohesive seam."
            )
    for rel_path in sorted(exceptions):
        actual = line_counts.get(rel_path)
        if actual is None:
            violations.append(
                f"{rel_path}:1: [Principle #1] stale `DEEP_MODULE_EXCEPTIONS` entry "
                "(file no longer exists)."
            )
        elif actual <= max_lines:
            violations.append(
                f"{rel_path}:1: [Principle #1] stale `DEEP_MODULE_EXCEPTIONS` entry "
                f"({actual} <= {max_lines} lines) -> HOW TO FIX: Remove from exceptions table."
            )
    return violations


def test_deep_module_size_bounds() -> None:
    """Enforce bounded module size with explicit, non-stale Deep Module exceptions."""
    line_counts = {
        _rel(py_file): len(py_file.read_text(encoding="utf-8").splitlines())
        for py_file in _iter_py_files(SRC_ROOT)
    }
    violations = _check_module_size_bounds(
        line_counts, max_lines=MAX_SRC_MODULE_LINES, exceptions=DEEP_MODULE_EXCEPTIONS
    )
    assert violations == [], "\n".join(violations)

    # Self-test unregistered bloat, ceiling breach, stale shrinking entry, and valid exception.
    ex = {"src/sourdough/a.py": (700, "Cohesive state machine")}
    assert _check_module_size_bounds({"src/sourdough/b.py": 551}, max_lines=550, exceptions={})
    assert _check_module_size_bounds({"src/sourdough/a.py": 701}, max_lines=550, exceptions=ex)
    assert _check_module_size_bounds({"src/sourdough/a.py": 550}, max_lines=550, exceptions=ex)
    assert _check_module_size_bounds({}, max_lines=550, exceptions=ex)
    assert (
        _check_module_size_bounds({"src/sourdough/a.py": 700}, max_lines=550, exceptions=ex) == []
    )
