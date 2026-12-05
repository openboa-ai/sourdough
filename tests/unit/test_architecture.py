"""Actionable AST architecture guard enforcing 3-tier DIP, LOC caps, and pure-core rules."""

from __future__ import annotations

import ast
import pathlib
import sys
from dataclasses import dataclass

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "sourdough"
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
TIER1_PACKAGES = frozenset({"runtime", "agent", "company", "external"})
DB_MODULES = frozenset({"sqlite3", "sqlalchemy", "alembic"})
RAW_NET_MODULES = frozenset({"httpx", "urllib", "socket"})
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
    banned_common = ("sourdough.sdk", "sourdough.server", "sourdough.cli", "tests", "evals")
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
        err: str | None = None
        if top == "foundation":
            err = _check_foundation(rel, lineno, mod)
        elif top == "sdk":
            err = _check_sdk(rel, lineno, mod)
        elif top in TIER1_PACKAGES:
            err = _check_tier1(top, rel, lineno, mod)
        elif rel in {"server.py", "cli.py"}:
            if any(_matches(mod, b) for b in ("tests", "evals")):
                err = f"{rel}:{lineno}: Production entrypoint cannot import '{mod}'."
            elif rel == "cli.py" and any(_matches(mod, db) for db in DB_MODULES):
                err = (
                    f"{rel}:{lineno}: Operator cli.py MUST talk to :8080 Admin API "
                    f"and cannot import '{mod}' directly."
                )
        if err:
            violations.append(err)

    violations.extend(_check_pure_decision_calls(rel, tree))
    violations.extend(_check_access_role_free(rel, tree))
    return violations


def test_src_architecture_boundaries() -> None:
    """Enforce 3-tier DIP, stdlib sdk, adapter isolation, LOC caps, and pure-core rules."""
    all_violations: list[str] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(SRC_ROOT).as_posix()
        source = path.read_text(encoding="utf-8")
        all_violations.extend(check_source_violations(rel, source))
    assert not all_violations, "Architecture boundary violations:\n" + "\n".join(all_violations)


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
    assert check_source_violations("external/mcp.py", "import httpx\n")
    assert check_source_violations("external/mcp.py", "import sourdough.company.gateway\n")
    assert check_source_violations("sdk/client.py", "import pydantic\n")
    assert check_source_violations("foundation/errors.py", "import sqlite3\n")
    assert check_source_violations("cli.py", "import sqlalchemy\n")
    assert check_source_violations("company/access/eval.py", "import time\nx = time.time()\n")
    assert check_source_violations(
        "company/access/eval.py", "def f(agent):\n    return agent.role\n"
    )
    assert check_source_violations("external/huge.py", "\n" * (ADAPTER_MAX_LOC + 5))
