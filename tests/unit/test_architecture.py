"""Self-teaching AST architecture & Python coding contract fitness guards."""

from __future__ import annotations

import ast
import io
import pathlib
import re
import tokenize

from sourdough.foundation.ids import ENTITY_PREFIXES
from sourdough.kernel.ids import ENTITY_PREFIXES as V3_ENTITY_PREFIXES

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "sourdough"
EXTERNAL_ROOT = REPO_ROOT / "external"
EVALS_ROOT = REPO_ROOT / "evals"
SCRIPTS_ROOT = REPO_ROOT / "scripts"
DEPLOY_ROOT = REPO_ROOT / "deploy"

LAYER_ORDER: dict[str, int] = {
    "foundation": 0,
    "platform": 1,
    "security": 2,
    "runtime": 3,
    "company": 4,
    "api": 5,
    "composition": 6,
    "server": 6,
    "cli": 6,
}

V3_LAYER_ORDER: dict[str, int] = {
    "kernel": 0,
    "boundary": 1,
    "os": 2,
    "interface": 3,
}

ADAPTER_ALLOWED_LAYERS: frozenset[str] = frozenset(
    {"foundation", "platform", "security", "adapters"}
)

PURE_CORE_LAYERS: frozenset[str] = frozenset(
    {"foundation", "security", "runtime", "company", "kernel", "os"}
)

CLOCK_EXEMPT_FILES: frozenset[pathlib.Path] = frozenset(
    {
        SRC_ROOT / "foundation" / "clock.py",
        SRC_ROOT / "foundation" / "ids.py",
        SRC_ROOT / "kernel" / "clock.py",
        SRC_ROOT / "kernel" / "ids.py",
    }
)

_SUPPRESSION_RE = re.compile(
    r"#\s*(?:type\s*:\s*ignore|noqa|ruff\s*:\s*noqa|mypy\s*:\s*ignore-errors)\b",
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

_MUTABLE_CTOR_NAMES: frozenset[str] = frozenset({"dict", "list", "set"})

EXPECTED_GLOSSARY_PREFIXES: dict[str, str] = {
    "company": "cmp",
    "member": "mem",
    "device": "dev",
    "pairing_invite": "inv",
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

FORBIDDEN_CORE_TERMS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sqlalchemy", re.compile(r"\bsqlalchemy\b", re.IGNORECASE)),
    ("alembic", re.compile(r"\balembic\b", re.IGNORECASE)),
    ("postgresql", re.compile(r"\bpostgres(?:ql)?\b", re.IGNORECASE)),
    ("nats", re.compile(r"\bnats(?:-jetstream)?\b", re.IGNORECASE)),
    ("cloudflare", re.compile(r"\bcloudflare\b", re.IGNORECASE)),
    ("wrangler", re.compile(r"\bwrangler\b", re.IGNORECASE)),
    ("chowder", re.compile(r"\bchowder\b", re.IGNORECASE)),
    ("stripe", re.compile(r"\bstripe\b", re.IGNORECASE)),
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
    if len(rel) == 1:
        return rel[0].removesuffix(".py")
    return rel[0]


def _extract_imports(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                found.append((node.lineno, f"<relative:{node.level}:{node.module or ''}>"))
            elif node.module in {"sourdough", "external"}:
                found.extend((node.lineno, f"{node.module}.{alias.name}") for alias in node.names)
            elif node.module:
                found.append((node.lineno, node.module))
    return found


def _check_v3_layer_edge(
    py_file: pathlib.Path,
    src_layer: str,
    lineno: int,
    mod: str,
    tgt_layer: str,
) -> tuple[bool, str | None]:
    if src_layer in V3_LAYER_ORDER:
        if tgt_layer not in V3_LAYER_ORDER:
            return True, (
                f"{_rel(py_file)}:{lineno}: [Principle #1] v3 layer '{src_layer}' imports "
                f"non-v3 module '{mod}' -> HOW TO FIX: Keep v3 strictly isolated on L0-L3."
            )
        if V3_LAYER_ORDER[tgt_layer] > V3_LAYER_ORDER[src_layer]:
            return True, (
                f"{_rel(py_file)}:{lineno}: [Principle #1] upward v3 import from "
                f"'{src_layer}' to '{tgt_layer}' ({mod}) "
                "-> HOW TO FIX: Depend strictly downward (interface -> os -> boundary -> kernel)."
            )
        return True, None
    if tgt_layer in V3_LAYER_ORDER:
        return True, (
            f"{_rel(py_file)}:{lineno}: [Principle #1] legacy layer '{src_layer}' imports "
            f"v3 module '{mod}' -> HOW TO FIX: Keep v2 and v3 modules decoupled until cutover."
        )
    return False, None


def _check_sourdough_layer_target(
    py_file: pathlib.Path,
    src_layer: str,
    lineno: int,
    mod: str,
    tgt_layer: str,
) -> str | None:
    handled, v3_err = _check_v3_layer_edge(py_file, src_layer, lineno, mod, tgt_layer)
    if handled:
        return v3_err
    if src_layer == "__init__":
        if tgt_layer not in {"foundation", "__version__"}:
            return (
                f"{_rel(py_file)}:{lineno}: [Principle #1] root `__init__.py` imports '{mod}' "
                "-> HOW TO FIX: Keep package root free of higher-layer imports."
            )
        return None
    if src_layer == "adapters":
        if tgt_layer not in ADAPTER_ALLOWED_LAYERS:
            return (
                f"{_rel(py_file)}:{lineno}: [Principle #2] adapter imports '{mod}' "
                "-> HOW TO FIX: Keep adapters depending strictly on L0-L2 ports and types."
            )
        return None
    if tgt_layer == "adapters":
        if src_layer != "composition":
            return (
                f"{_rel(py_file)}:{lineno}: [Principle #2] layer '{src_layer}' imports "
                f"adapter '{mod}' -> HOW TO FIX: Depend on foundation.ports via composition."
            )
        return None
    src_rank = LAYER_ORDER.get(src_layer)
    tgt_rank = LAYER_ORDER.get(tgt_layer)
    if src_rank is None or tgt_rank is None:
        return (
            f"{_rel(py_file)}:{lineno}: [Principle #1] unregistered layer edge "
            f"'{src_layer}' -> '{tgt_layer}' ({mod}) -> HOW TO FIX: Use canonical L0-L6 layers."
        )
    if tgt_rank > src_rank:
        return (
            f"{_rel(py_file)}:{lineno}: [Principle #1] upward import from L{src_rank} "
            f"'{src_layer}' to L{tgt_rank} '{tgt_layer}' ({mod}) "
            "-> HOW TO FIX: Move shared contracts into foundation/ or inject via ports."
        )
    return None


def _check_layer_import(
    py_file: pathlib.Path,
    src_layer: str,
    lineno: int,
    mod: str,
) -> str | None:
    if mod.startswith("<relative:"):
        return (
            f"{_rel(py_file)}:{lineno}: [Principle #1] relative import '{mod}' "
            "-> HOW TO FIX: Use full absolute imports (`from sourdough...`)."
        )
    if mod == "external" or mod.startswith("external."):
        if src_layer != "composition":
            return (
                f"{_rel(py_file)}:{lineno}: [Principle #2] layer '{src_layer}' imports '{mod}' "
                "-> HOW TO FIX: Wire external drivers strictly inside L6 composition."
            )
        return None
    if mod == "sourdough":
        if src_layer in V3_LAYER_ORDER:
            return (
                f"{_rel(py_file)}:{lineno}: [Principle #1] bare `import sourdough` inside "
                f"v3 layer '{src_layer}' -> HOW TO FIX: Import explicit submodule paths."
            )
        return None
    if not mod.startswith("sourdough."):
        return None
    parts = mod.split(".")
    tgt_layer = parts[1] if len(parts) > 1 else ""
    return _check_sourdough_layer_target(py_file, src_layer, lineno, mod, tgt_layer)


def test_six_layer_acyclic_dag() -> None:
    """Enforce strict acyclic layer DAG across `src/sourdough/` (`PRINCIPLES.md` #1, #2)."""
    violations: list[str] = []
    for py_file in _iter_py_files(SRC_ROOT):
        src_layer = _layer_of(py_file)
        if (
            src_layer not in LAYER_ORDER
            and src_layer not in V3_LAYER_ORDER
            and src_layer not in {"adapters", "__init__"}
        ):
            violations.append(
                f"{_rel(py_file)}:1: [Principle #1] unregistered top-level layer '{src_layer}' "
                "-> HOW TO FIX: Place modules inside canonical layer packages."
            )
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for lineno, mod in _extract_imports(tree):
            err = _check_layer_import(py_file, src_layer, lineno, mod)
            if err is not None:
                violations.append(err)
    assert violations == [], "\n".join(violations)


def test_sqlite_driver_confined_to_platform_db() -> None:
    """Confine `sqlite3`/`_sqlite3` imports strictly to `platform/db/` and `boundary/db.py`."""
    violations: list[str] = []
    allowed_dir = SRC_ROOT / "platform" / "db"
    allowed_v3_db = SRC_ROOT / "boundary" / "db.py"
    for py_file in _iter_py_files(SRC_ROOT) + _iter_py_files(EXTERNAL_ROOT):
        if allowed_dir in py_file.parents or py_file == allowed_v3_db:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for lineno, mod in _extract_imports(tree):
            if mod in {"sqlite3", "_sqlite3"} or mod.startswith(("sqlite3.", "_sqlite3.")):
                violations.append(
                    f"{_rel(py_file)}:{lineno}: [Principle #4] direct sqlite3 import outside "
                    "db runtime -> HOW TO FIX: Route SQL via CompanyDatabase handles."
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
        + _iter_py_files(EXTERNAL_ROOT)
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
                    "-> HOW TO FIX: Use `object`, explicit TypedDict/dataclass, or JsonValue."
                )
            elif (
                isinstance(node, ast.Attribute)
                and node.attr == "Any"
                and isinstance(node.value, ast.Name)
                and node.value.id in typing_aliases
            ):
                violations.append(
                    f"{_rel(py_file)}:{node.lineno}: [Principle #1] disallowed "
                    f"`{node.value.id}.Any` -> HOW TO FIX: Use `object` or JsonValue."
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
    """Keep pure domain cores deterministic by banning wall-clock and `os.environ` reads."""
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
                        f"`{resolved}.{node.attr}` in pure domain layer "
                        "-> HOW TO FIX: Inject `Clock` or `RuntimeConfig`."
                    )
            elif isinstance(node, ast.Name) and node.id in direct_banned:
                violations.append(
                    f"{_rel(py_file)}:{node.lineno}: [Principle #3] direct "
                    f"`{direct_banned[node.id]}` in pure domain layer "
                    "-> HOW TO FIX: Inject `Clock` or `RuntimeConfig`."
                )
    assert violations == [], "\n".join(violations)


def test_zero_broad_contextlib_suppress() -> None:
    """Forbid `suppress(Exception | BaseException)` via attribute or direct import."""
    violations: list[str] = []
    for py_file in _iter_py_files(SRC_ROOT) + _iter_py_files(EXTERNAL_ROOT):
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
    if isinstance(value, (ast.List, ast.Set, ast.Dict)):
        return True
    return (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id in _MUTABLE_CTOR_NAMES
    )


def test_zero_mutable_module_globals_in_src() -> None:
    """Ban mutable module-level global lists/sets/dicts across production packages."""
    violations: list[str] = []
    for py_file in _iter_py_files(SRC_ROOT) + _iter_py_files(EXTERNAL_ROOT):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for stmt in tree.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                name = stmt.target.id
                if _is_mutable_initializer(stmt.value) and not name.isupper():
                    violations.append(
                        f"{_rel(py_file)}:{stmt.lineno}: [Principle #3] mutable module global "
                        f"'{name}' -> HOW TO FIX: Use `tuple`/`frozenset` or instance state."
                    )
            elif isinstance(stmt, ast.Assign) and _is_mutable_initializer(stmt.value):
                violations.extend(
                    f"{_rel(py_file)}:{stmt.lineno}: [Principle #3] mutable module "
                    f"global '{tgt.id}' -> HOW TO FIX: Use immutable constant or class."
                    for tgt in stmt.targets
                    if isinstance(tgt, ast.Name) and not tgt.id.isupper()
                )
    assert violations == [], "\n".join(violations)


def test_glossary_prefix_parity() -> None:
    """Verify exact 14-prefix canonical entity vocabulary parity (`glossary.md`)."""
    assert dict(ENTITY_PREFIXES) == EXPECTED_GLOSSARY_PREFIXES


def test_zero_legacy_or_cloud_vendor_leaks() -> None:
    """Verify zero v1 rot, SaaS billing, or cloud-vendor references across Core code & deploy."""
    violations: list[str] = []
    scan_files = (
        _iter_py_files(SRC_ROOT)
        + _iter_py_files(EXTERNAL_ROOT)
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
                    "-> HOW TO FIX: Keep Sourdough Core strictly vendor-neutral and v2-native."
                )
    assert violations == [], "\n".join(violations)


TABLE_OWNER_LAYER: dict[str, str] = {
    "company": "platform",
    "members": "platform",
    "member_devices": "platform",
    "pairing_invites": "platform",
    "connectors": "security",
    "secrets": "security",
    "proposals": "security",
    "external_actions": "security",
    "budget_windows": "security",
    "idempotency_keys": "security",
    "audit_log": "security",
    "sessions": "runtime",
    "session_events": "runtime",
    "trigger_inputs": "runtime",
    "session_exports": "runtime",
    "task_publications": "runtime",
    "agents": "company",
    "triggers": "company",
    "tasks": "company",
    "findings": "company",
}

_SQL_DML_TABLE_RE = re.compile(
    r"\b(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|REPLACE\s+INTO|UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM)"
    r"\s+(?:[a-z_][a-z0-9_]*\.)?[\"`\[]?([a-z_][a-z0-9_]*)[\"`\]]?",
    re.IGNORECASE,
)
_CREATE_TABLE_RE = re.compile(
    r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"`\[]?([a-z_][a-z0-9_]*)[\"`\]]?",
    re.IGNORECASE,
)
_SQL_WRITE_CALL_NAMES: frozenset[str] = frozenset(
    {"execute", "executemany", "executescript", "fetchone", "fetchall", "fetch_bounded"}
)
_SQL_LAYER_RANKS: dict[str, int] = {**LAYER_ORDER, "adapters": 0, "__init__": 0}


def _extract_sql_fragments(
    node: ast.AST,
    bindings: dict[str, list[str]],
    *,
    seen: frozenset[str] = frozenset(),
) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.JoinedStr):
        return [
            v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)
        ]
    if isinstance(node, ast.BinOp):
        return _extract_sql_fragments(node.left, bindings, seen=seen) + _extract_sql_fragments(
            node.right, bindings, seen=seen
        )
    if isinstance(node, ast.Name) and node.id in bindings and node.id not in seen:
        return list(bindings[node.id])
    return []


def _collect_string_bindings(tree: ast.AST) -> dict[str, list[str]]:
    bindings: dict[str, list[str]] = {}
    for node in ast.walk(tree):
        target: ast.AST | None = None
        value: ast.AST | None = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign):
            target, value = node.target, node.value
        if isinstance(target, ast.Name) and value is not None:
            frags = _extract_sql_fragments(value, bindings, seen=frozenset({target.id}))
            if frags:
                bindings.setdefault(target.id, []).extend(frags)
    return bindings


def _sql_arg_node(call: ast.Call) -> ast.AST | None:
    if call.args:
        return call.args[0]
    for kw in call.keywords:
        if kw.arg == "sql":
            return kw.value
    return None


def _find_upward_sql_writes(
    tree: ast.AST,
    *,
    rel_path: str,
    src_layer: str,
) -> list[str]:
    src_rank = _SQL_LAYER_RANKS.get(src_layer)
    if src_rank is None:
        return []
    bindings = _collect_string_bindings(tree)
    violations: list[str] = []
    for node in ast.walk(tree):
        if (
            not isinstance(node, ast.Call)
            or not isinstance(node.func, ast.Attribute)
            or node.func.attr not in _SQL_WRITE_CALL_NAMES
        ):
            continue
        arg_node = _sql_arg_node(node)
        if arg_node is None:
            continue
        sql = " ".join(_extract_sql_fragments(arg_node, bindings))
        for match in _SQL_DML_TABLE_RE.finditer(sql):
            table = match.group(1).lower()
            owner_layer = TABLE_OWNER_LAYER.get(table)
            if owner_layer is not None and src_rank < LAYER_ORDER[owner_layer]:
                owner_rank = LAYER_ORDER[owner_layer]
                violations.append(
                    f"{rel_path}:{node.lineno}: [Principle #3] upward SQL write from L{src_rank} "
                    f"'{src_layer}' to L{owner_rank} '{owner_layer}' table '{table}' "
                    "-> HOW TO FIX: Route writes through the owning layer or an injected sink."
                )
    return violations


def test_table_owner_layer_migration_parity() -> None:
    """Keep `TABLE_OWNER_LAYER` in exact 1:1 parity with all SQL migration tables."""
    migrations_dir = SRC_ROOT / "platform" / "db" / "migrations"
    migration_tables: set[str] = set()
    for sql_file in sorted(migrations_dir.glob("*.sql")):
        text = sql_file.read_text(encoding="utf-8")
        migration_tables.update(m.group(1).lower() for m in _CREATE_TABLE_RE.finditer(text))
    assert set(TABLE_OWNER_LAYER) == migration_tables


def test_zero_upward_cross_layer_sql_writes() -> None:
    """Forbid lower layers writing SQL directly into higher-layer tables (`PRINCIPLES.md` #3)."""
    violations: list[str] = []
    for py_file in _iter_py_files(SRC_ROOT):
        src_layer = _layer_of(py_file)
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        violations.extend(
            _find_upward_sql_writes(tree, rel_path=_rel(py_file), src_layer=src_layer)
        )
    assert violations == [], "\n".join(violations)


def test_upward_sql_write_guard_catches_violations() -> None:
    """Self-test the SQL ownership AST guard across layers, SQLite DML forms, and bindings."""
    cases: tuple[tuple[str, str, str, str], ...] = (
        ("security", 'tx.execute("UPDATE sessions SET cost_micros = 1;")', "sessions", "L2->L3"),
        (
            "runtime",
            'tx.execute("INSERT INTO findings (finding_id) VALUES (?);", ("f1",))',
            "findings",
            "L3->L4",
        ),
        ("adapters", "tx.execute(\"UPDATE tasks SET status = 'cancelled';\")", "tasks", "adapter"),
        (
            "runtime",
            "tx.fetchone(\"UPDATE tasks SET status = 'cancelled' RETURNING task_id;\")",
            "tasks",
            "fetchone returning",
        ),
        (
            "runtime",
            'tx.execute("REPLACE INTO tasks (task_id) VALUES (?);", ("t1",))',
            "tasks",
            "replace into",
        ),
        (
            "runtime",
            'tx.execute("UPDATE OR IGNORE main.\\"tasks\\" SET status = \'cancelled\';")',
            "tasks",
            "update or + schema + quotes",
        ),
        (
            "runtime",
            'q = "DELETE FROM tasks WHERE task_id = ?;"\ntx.execute(sql=q)',
            "tasks",
            "kwarg + local binding",
        ),
    )
    for layer, code, expected_table, label in cases:
        hits = _find_upward_sql_writes(
            ast.parse(code),
            rel_path=f"src/sourdough/{layer}/fake.py",
            src_layer=layer,
        )
        assert len(hits) == 1, f"expected 1 hit for {label}, got {hits}"
        assert f"table '{expected_table}'" in hits[0]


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
    known = frozenset({"sourdough.runtime.a", "sourdough.runtime.b"})
    direct_graph = {
        "sourdough.runtime.a": _extract_module_deps(
            ast.parse("from sourdough.runtime.b import foo"), known
        ),
        "sourdough.runtime.b": _extract_module_deps(
            ast.parse("from sourdough.runtime.a import bar"), known
        ),
    }
    assert _find_import_cycles(direct_graph) == [["sourdough.runtime.a", "sourdough.runtime.b"]]

    submod_graph = {
        "sourdough.runtime.a": _extract_module_deps(
            ast.parse("from sourdough.runtime import b"), known
        ),
        "sourdough.runtime.b": _extract_module_deps(
            ast.parse("from sourdough.runtime import a"), known
        ),
    }
    assert _find_import_cycles(submod_graph) == [["sourdough.runtime.a", "sourdough.runtime.b"]]


_BANNED_SHELL_EXEC_ATTRS: frozenset[str] = frozenset(
    {
        "create_subprocess_shell",
        "subprocess_shell",
        "system",
        "popen",
    }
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
_ADAPTER_ONLY_SUBPROCESS_ATTRS: frozenset[str] = frozenset(
    {"create_subprocess_exec", "subprocess_exec"}
)


def _check_subprocess_imports(tree: ast.AST, *, rel_path: str, in_adapters: bool) -> list[str]:
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod = alias.name
                if not in_adapters and (
                    mod in {"subprocess", "asyncio.subprocess", "pty"}
                    or mod.startswith("subprocess.")
                ):
                    violations.append(
                        f"{rel_path}:{node.lineno}: [Principle #4] `{mod}` import outside "
                        "adapters/ -> HOW TO FIX: Confine host subprocess execution to adapters/."
                    )
        elif isinstance(node, ast.ImportFrom) and node.module:
            mod = node.module
            if not in_adapters and (
                mod in {"subprocess", "asyncio.subprocess", "pty"} or mod.startswith("subprocess.")
            ):
                violations.append(
                    f"{rel_path}:{node.lineno}: [Principle #4] `{mod}` import outside adapters/ "
                    "-> HOW TO FIX: Confine host subprocess execution strictly to adapters/."
                )
            for alias in node.names:
                name = alias.name
                if (
                    (mod == "asyncio" and name == "create_subprocess_shell")
                    or (
                        mod == "os"
                        and name in (_BANNED_SHELL_EXEC_ATTRS | _BANNED_PROCESS_EXEC_ATTRS)
                    )
                    or (mod == "pty" and name == "spawn")
                ):
                    violations.append(
                        f"{rel_path}:{node.lineno}: [Principle #4] disallowed import "
                        f"`from {mod} import {name}` -> HOW TO FIX: Use argv-list "
                        "`create_subprocess_exec` inside adapters/."
                    )
                elif not in_adapters and mod == "asyncio" and name == "create_subprocess_exec":
                    violations.append(
                        f"{rel_path}:{node.lineno}: [Principle #4] `create_subprocess_exec` "
                        "outside adapters/ -> HOW TO FIX: Confine subprocesses to adapters/."
                    )
    return violations


def _check_subprocess_call(node: ast.Call, *, rel_path: str, in_adapters: bool) -> list[str]:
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
            "-> HOW TO FIX: Use argv-list `create_subprocess_exec` inside adapters/."
        )
    elif (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == "pty"
        and attr == "spawn"
    ):
        violations.append(
            f"{rel_path}:{node.lineno}: [Principle #4] `pty.spawn()` call "
            "-> HOW TO FIX: Use argv-list `create_subprocess_exec` inside adapters/."
        )
    elif not in_adapters and attr in _ADAPTER_ONLY_SUBPROCESS_ATTRS:
        violations.append(
            f"{rel_path}:{node.lineno}: [Principle #4] `{attr}()` outside adapters/ "
            "-> HOW TO FIX: Confine host subprocess execution strictly to adapters/."
        )
    violations.extend(
        f"{rel_path}:{node.lineno}: [Principle #4] non-False `shell=` subprocess argument "
        "-> HOW TO FIX: Omit `shell` or pass literal `shell=False` with an explicit argv list."
        for kw in node.keywords
        if kw.arg == "shell"
        and not (isinstance(kw.value, ast.Constant) and kw.value.value is False)
    )
    return violations


def _find_subprocess_violations(tree: ast.AST, *, rel_path: str, in_adapters: bool) -> list[str]:
    violations = _check_subprocess_imports(tree, rel_path=rel_path, in_adapters=in_adapters)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            violations.extend(
                _check_subprocess_call(node, rel_path=rel_path, in_adapters=in_adapters)
            )
    return violations


def test_subprocess_confined_to_adapters_and_no_shell_true() -> None:
    """Confine host subprocess spawning strictly to `adapters/` and `boundary/`."""
    violations: list[str] = []
    adapters_dir = SRC_ROOT / "adapters"
    boundary_dir = SRC_ROOT / "boundary"
    for py_file in _iter_py_files(SRC_ROOT) + _iter_py_files(EXTERNAL_ROOT):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        violations.extend(
            _find_subprocess_violations(
                tree,
                rel_path=_rel(py_file),
                in_adapters=(adapters_dir in py_file.parents or boundary_dir in py_file.parents),
            )
        )
    assert violations == [], "\n".join(violations)


def test_v3_glossary_and_schema_parity() -> None:
    """Verify exact 11-prefix `kernel/ids.py`, 12-table `schema.sql`, and v3 isolation guards."""
    expected_v3_prefixes = {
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
    assert dict(V3_ENTITY_PREFIXES) == expected_v3_prefixes
    schema_path = SRC_ROOT / "boundary" / "schema.sql"
    if schema_path.is_file():
        schema_text = schema_path.read_text(encoding="utf-8")
        tables = {m.group(1).lower() for m in _CREATE_TABLE_RE.finditer(schema_text)}
        assert tables == {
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
    # Confirm legacy external/ never imports v3 layers.
    for py_file in _iter_py_files(EXTERNAL_ROOT):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for _lineno, mod in _extract_imports(tree):
            if mod.startswith("sourdough."):
                assert mod.split(".")[1] not in V3_LAYER_ORDER

    # Self-test v3 upward, cross-version, and bare-import rejection.
    dummy = SRC_ROOT / "kernel" / "fake.py"
    for src_l, mod, tgt_l in (
        ("kernel", "sourdough.boundary.db", "boundary"),
        ("boundary", "sourdough.os.company", "os"),
        ("os", "sourdough.interface.http_api", "interface"),
        ("kernel", "sourdough.foundation.ids", "foundation"),
        ("company", "sourdough.kernel.ids", "kernel"),
        ("adapters", "sourdough.boundary.db", "boundary"),
        ("__init__", "sourdough.kernel.ids", "kernel"),
    ):
        assert _check_sourdough_layer_target(dummy, src_l, 1, mod, tgt_l) is not None
    assert _check_layer_import(dummy, "kernel", 1, "sourdough") is not None
    assert (
        _check_sourdough_layer_target(dummy, "boundary", 1, "sourdough.kernel.ids", "kernel")
        is None
    )


def test_subprocess_guard_catches_violations() -> None:
    """Self-test subprocess confinement, indirect import aliases, and shell-execution bans."""
    bad_cases: tuple[tuple[str, str, bool], ...] = (
        ("import subprocess\nsubprocess.run(['echo', 'ok'])", "src/sourdough/cli.py", False),
        (
            "import asyncio\nasyncio.create_subprocess_exec('codex')",
            "src/sourdough/runtime/x.py",
            False,
        ),
        (
            "from asyncio import create_subprocess_exec as cse\ncse('codex')",
            "src/sourdough/runtime/x.py",
            False,
        ),
        ("import asyncio.subprocess", "src/sourdough/runtime/x.py", False),
        (
            "from asyncio import create_subprocess_shell as css\ncss('sh')",
            "src/sourdough/adapters/x.py",
            True,
        ),
        ("from os import system as run_sh\nrun_sh('id')", "src/sourdough/adapters/x.py", True),
        ("from os import popen as p\np('id')", "src/sourdough/adapters/x.py", True),
        ("loop.subprocess_exec(proto, 'codex')", "src/sourdough/runtime/x.py", False),
        ("loop.subprocess_shell(proto, 'sh')", "src/sourdough/adapters/x.py", True),
        ("os.posix_spawn('/bin/sh', ['sh'], {})", "src/sourdough/adapters/x.py", True),
        ("import pty\npty.spawn('/bin/sh')", "src/sourdough/adapters/x.py", True),
        (
            "import subprocess\nsubprocess.run('ls', shell=True)",
            "src/sourdough/adapters/x.py",
            True,
        ),
        ("import subprocess\nsubprocess.run('ls', shell=1)", "src/sourdough/adapters/x.py", True),
        (
            "import subprocess\nsubprocess.run('ls', shell=flag)",
            "src/sourdough/adapters/x.py",
            True,
        ),
    )
    for code, rel_path, in_adapters in bad_cases:
        hits = _find_subprocess_violations(
            ast.parse(code), rel_path=rel_path, in_adapters=in_adapters
        )
        assert hits, f"Expected violation for: {code!r}"

    assert (
        _find_subprocess_violations(
            ast.parse("import asyncio\nasyncio.create_subprocess_exec('codex')"),
            rel_path="src/sourdough/adapters/llm_cli.py",
            in_adapters=True,
        )
        == []
    )
    assert (
        _find_subprocess_violations(
            ast.parse("import subprocess\nsubprocess.run(['codex'], shell=False)"),
            rel_path="src/sourdough/adapters/llm_cli.py",
            in_adapters=True,
        )
        == []
    )
