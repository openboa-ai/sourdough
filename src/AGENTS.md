<!-- coding:python:managed:start -->
# Python Coding Contract

*Language-Specific Coding Rules & Mechanically Verifiable Gates Derived from root `PRINCIPLES.md`*

> This contract is **project- and framework-agnostic**—reusable across any Python repository. Concrete linter, type-checker, and formatter options live authoritatively in each repository's `pyproject.toml` (seeded from `templates/coding/python-pyproject.toml`) plus any domain-specific structural tests owned by that repository.

---

## 1. Strict Types, Immutable Data & Boundary Parsing *(Principles 1, 2)*

- **Full Strict Typing:** Always start every module with `from __future__ import annotations`. Enforce strict static type checking (`mypy --strict`, explicit generic parameters, zero `typing.Any` in domain and public contracts). Place typing-only imports inside `if TYPE_CHECKING:` blocks (`TC`), keeping runtime-evaluated models (`BaseModel`, route handlers) properly configured.
- **Abstract Inputs, Concrete Immutable Outputs:** Accept narrow `collections.abc` protocols (`Mapping`, `Sequence`, `Iterable`, `Callable`) for function parameters and return concrete, immutable values (`@dataclass(frozen=True, slots=True)`, `tuple`, `frozenset`, `Literal`, `Protocol`). Favor composition and plain data transformations over deep inheritance hierarchies.
- **Parse Once at Trust Boundaries:** Parse untrusted external payloads (HTTP, CLI, files, environment, webhooks, queues) once at the trust boundary into closed, invariant-carrying models rejecting unknown fields. Encode core invariants into domain types so invalid call combinations cannot even type-check.

---

## 2. Imports, Packages & Side-Effect-Free Modules *(Principles 1, 3)*

- **Absolute Imports Only:** Import packages and modules using full absolute paths (`TID252` bans all relative imports); forbid wildcard imports (`import *`, `F403`/`F405`) and multi-module import lines (`E401`). Group imports cleanly (`__future__` -> stdlib -> third-party -> first-party, `I001`). Prefer module-qualified imports for stdlib I/O and OS packages (`import json`, `import pathlib`, `import subprocess`, `import time`); direct symbol imports are reserved for `typing`, `collections.abc`, dataclasses, domain exceptions, models, and Protocols.
- **Zero Mutable Module Globals:** Never keep mutable module-level singletons (`list`, `dict`, `set`) in production packages. Module-level constants use `CAPS_WITH_UNDER` with immutable values (`tuple`, `frozenset`, `Final`); mutable state lives strictly inside explicitly injected service instances.
- **Pure Decision Cores & Acyclic DAG:** Keep import-time execution side-effect-free. Wrap every executable entrypoint in `main()` guarded by `if __name__ == "__main__":`. Isolate pure domain cores from storage drivers, network clients, subprocesses, `os.environ`, `print()`, and wall-clock calls (`datetime.now`, `time.time`, `date.today`)—inject `Clock`, ID generators, and narrow `Protocol` ports explicitly, enforced by automated AST DAG checks.

---

## 3. Focused Functions, Cohesive Modules & Clean Semantics *(Principles 1, 5)*

- **Focused Functions & Cohesive Modules:** Keep functions small and single-purpose—mechanically enforced at **`<= 40` statements (`PLR0915`)**, cyclomatic complexity **`<= 10` (`C901`)**, and **`<= 12` branches (`PLR0912`)**. Keep production modules cohesive and bounded (`<= 550` LOC tripwire under `src/`); decompose multi-concern modules along real design seams, or—if a single indivisible deep module genuinely requires more—record a scoped rationale in `DEEP_MODULE_EXCEPTIONS` (never slice into shallow pass-through wrappers).
- **Safe Idiomatic Python:**
  - Never use mutable default arguments (`[]`, `{}`, `set()`, `B006`) or call expressions evaluated at definition time (`B008`).
  - Use explicit `is None` / `is not None` and implicit container falsiness (`if items:`, never `== True` / `== False`, `E711`/`E712`).
  - Use keyword-only boolean flags (`*, flag: bool`, `FBT`), bind loop variables cleanly (`B023`), prefer `def` over assigned lambdas (`E731`), keep comprehensions single-clause and readable (`C4`/`PERF`), and leave zero unused arguments (`ARG`) or commented-out dead code (`ERA001`).
  - Ban power-feature footguns (`eval`, `exec`, `pickle` on untrusted data, custom metaclasses, `__del__`, `S102`/`S301`/`S307`).
- **Clear Naming:** Use `snake_case` for modules, functions, and variables; `CapWords` for classes and `*Error` exceptions; `CAPS_WITH_UNDER` for constants; single leading underscore `_internal` for module/class internals (ban cross-class `_attr` access, `SLF001`). Use descriptive full words and boolean prefixes (`is_`, `has_`, `can_`, `should_`)—avoid cryptic 1–3 character abbreviations.

---

## 4. Exceptions, Resources, Logging & Exact Bounds *(Principles 4, 5, 7)*

- **Narrow Fail-Closed Exceptions:** Minimize `try` block scope. Forbid bare `except:` (`E722`), blind `except Exception` (`BLE001`) outside explicit outer isolation boundaries, and broad `contextlib.suppress(Exception | BaseException)`. Chain causes explicitly (`raise DomainError(...) from exc`, `B904`). Never use bare `assert` for production runtime validation (`S101`, stripped under `python -O`).
- **Explicit Resource & I/O Hygiene:** Always manage files, sockets, locks, and DB connections via `with` context managers (`SIM115`), prefer `pathlib.Path` (`PTH`), and specify explicit `encoding="utf-8"` (`PLW1514`).
- **Structured Logging & Tracked TODOs:** Use lazy formatting (`%s`) or structured keyword logging—never f-strings inside stdlib `logging` (`G`/`LOG`). Log once at the owning boundary. Every `# TODO(...)` MUST reference an owner or issue (`TD`).
- **Exact Arithmetic, Timeouts & Bounds:** Never use IEEE-754 `float` for money, balances, or quotas—use exact `int` minor/micro units or `decimal.Decimal`. Use timezone-aware UTC datetimes everywhere (`DTZ`). Every subprocess and external network call MUST declare an explicit non-`None` timeout; every multi-row storage query MUST declare an explicit upper bound and report partial coverage honestly when truncated.

---

## 5. Structured Docstrings & Mechanized Verification *(Principles 6, 7, 8)*

- **Mandatory Structured Docstrings:** Every module (`D100`), public class (`D101`), and public function/method (`D102`/`D103`) MUST have a structured docstring (concise summary line plus `Args:`, `Returns:`, `Yields:`, `Raises:` when non-trivial) documenting intent and invariants rather than repeating types.
- **Zero Suppression Escape Hatches:** Fix root typing and lint defects directly; forbid inline `# noqa` and `# type: ignore` suppressions in production code (`PGH003`/`PGH004`/`RUF100` + AST fitness guard).
- **Three Borrow-First Verification Layers:**
  1. **Unified Format, Lint, Strict Types & Dependency Hygiene (`pyproject.toml`):** Deterministic formatting (`ruff format`), full correctness/security/complexity/docstring/pytest lint (`ruff check` incl. `S`/`PGH`/`PT`), strict static typing (`mypy --strict`), locked dependency auditing (`uv`/`deptry`/`osv-scanner`), and declarative layer DAGs (`import-linter`).
  2. **Self-Teaching AST Architecture Fitness Suite (`tests/unit/test_architecture.py`):** Enforces domain-specific invariants (pure-core determinism, zero `Any`/suppressions, zero mutable globals, exact numeric types, cohesive module tripwire with `DEEP_MODULE_EXCEPTIONS`)—emitting `<file>:<line>: [Principle #N] <violation> -> HOW TO FIX: <repair>`.
  3. **Public-Boundary & Property-Based Suites (`pytest` + `hypothesis` + Tier-3 `mutmut`):** Verify normal, denied, boundary, concurrent, failure, and recovery paths against real substrates—never brittle mocks of private internals.
<!-- coding:python:managed:end -->

---

## Scoped Verification (This Repository)

This contract applies to all Python code under `src/`, `external/`, `tests/`, `evals/`, and `scripts/`. See [PRINCIPLES.md](../PRINCIPLES.md) and [Verification & Engineering Workflow](../docs/reference/verification.md) for repository bindings.

```sh
python -m ruff format --check src external tests evals scripts
python -m ruff check src external tests evals scripts
python -m mypy --strict src external tests scripts
python -m pytest -q tests/unit/test_architecture.py
```
