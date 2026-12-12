"""Self-teaching AST architecture & Python coding contract fitness guards."""

from __future__ import annotations

import ast
import io
import pathlib
import re
import tokenize

from sourdough.foundation.ids import ENTITY_PREFIXES

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "sourdough"
EXTERNAL_ROOT = REPO_ROOT / "external"
EVALS_ROOT = REPO_ROOT / "evals"
SCRIPTS_ROOT = REPO_ROOT / "scripts"
DEPLOY_ROOT = REPO_ROOT / "deploy"

MAX_SRC_MODULE_LINES = 550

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

ADAPTER_ALLOWED_LAYERS: frozenset[str] = frozenset(
    {"foundation", "platform", "security", "adapters"}
)

PURE_CORE_LAYERS: frozenset[str] = frozenset({"foundation", "security", "runtime", "company"})

CLOCK_EXEMPT_FILES: frozenset[pathlib.Path] = frozenset(
    {
        SRC_ROOT / "foundation" / "clock.py",
        SRC_ROOT / "foundation" / "ids.py",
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


def _check_sourdough_layer_target(
    py_file: pathlib.Path,
    src_layer: str,
    lineno: int,
    mod: str,
    tgt_layer: str,
) -> str | None:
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
    if not mod.startswith("sourdough."):
        return None
    parts = mod.split(".")
    tgt_layer = parts[1] if len(parts) > 1 else ""
    return _check_sourdough_layer_target(py_file, src_layer, lineno, mod, tgt_layer)


def test_six_layer_acyclic_dag() -> None:
    """Enforce strict 6-layer DAG across `src/sourdough/` (`PRINCIPLES.md` #1, #2)."""
    violations: list[str] = []
    for py_file in _iter_py_files(SRC_ROOT):
        src_layer = _layer_of(py_file)
        if src_layer not in LAYER_ORDER and src_layer not in {"adapters", "__init__"}:
            violations.append(
                f"{_rel(py_file)}:1: [Principle #1] unregistered top-level layer '{src_layer}' "
                "-> HOW TO FIX: Place modules inside canonical L0-L6 packages or adapters/."
            )
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for lineno, mod in _extract_imports(tree):
            err = _check_layer_import(py_file, src_layer, lineno, mod)
            if err is not None:
                violations.append(err)
    assert violations == [], "\n".join(violations)


def test_cohesive_module_size_ceiling() -> None:
    """Prevent God-files by enforcing `<= 550` LOC per production Python module."""
    violations: list[str] = []
    for py_file in _iter_py_files(SRC_ROOT) + _iter_py_files(EXTERNAL_ROOT):
        line_count = len(py_file.read_text(encoding="utf-8").splitlines())
        if line_count > MAX_SRC_MODULE_LINES:
            violations.append(
                f"{_rel(py_file)}:1: [Principle #1] module has {line_count} lines "
                f"(max {MAX_SRC_MODULE_LINES}) -> HOW TO FIX: Split cohesive responsibilities "
                "into focused sibling modules under a subpackage."
            )
    assert violations == [], "\n".join(violations)


def test_sqlite_driver_confined_to_platform_db() -> None:
    """Confine `sqlite3` imports strictly to `src/sourdough/platform/db/` (`PRINCIPLES.md` #4)."""
    violations: list[str] = []
    allowed_dir = SRC_ROOT / "platform" / "db"
    for py_file in _iter_py_files(SRC_ROOT) + _iter_py_files(EXTERNAL_ROOT):
        if allowed_dir in py_file.parents:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for lineno, mod in _extract_imports(tree):
            if mod == "sqlite3" or mod.startswith("sqlite3."):
                violations.append(
                    f"{_rel(py_file)}:{lineno}: [Principle #4] direct sqlite3 import outside "
                    "platform/db/ -> HOW TO FIX: Route SQL via CompanyDatabase handles."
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
