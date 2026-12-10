<!-- coding:python:managed:start -->
# Python Coding Contract

*Language-Specific Coding Rules & Mechanically Verifiable Gates Derived from root `PRINCIPLES.md`*

> This contract is **project- and framework-agnostic**—reusable across any Python repository. Concrete linter, type-checker, and formatter options live authoritatively in each repository's `pyproject.toml` and AST fitness guards—never duplicated line-by-line in prose.

---

## 1. Strict Types, Immutable Data & Boundary Parsing *(Principles 1, 2)*

- **Full Strict Typing:** Enable strict static type checking (`strict = true`, `disallow_any_generics = true`) with zero `Any` escape hatches across domain and public contracts.
- **Parse Once at Trust Boundaries:** Parse untrusted external payloads (HTTP, CLI, files, environment, queues) once at the system boundary into typed, invariant-carrying models (`extra = "forbid"` where closed schemas apply). Forbid untyped `dict[str, Any]` / `Mapping[str, Any]` bags and raw `json.loads` / `json.dumps` inside domain packages—centralize serialization at the boundary codec.
- **Data-First Composition:** Represent internal values with `@dataclass(frozen=True, slots=True)`, `Literal` unions, and structural `Protocol` contracts. Favor composition and plain data transformations over deep class inheritance hierarchies.

---

## 2. Acyclic Modules, Pure Cores & Explicit Dependencies *(Principles 1, 3)*

- **Pure Decision Cores:** Isolate business rules, state transitions, and calculations from storage drivers, network clients, subprocesses, `os.environ`, `print()`, and direct wall-clock calls (`time.time`, `datetime.now`, `date.today`). Inject clocks, ID generators, and narrow `Protocol` ports explicitly.
- **Acyclic Package Graph:** Enforce unidirectional, acyclic module boundaries and layer isolation via automated AST fitness tests—never via prose conventions alone. Keep import-time execution side-effect-free.
- **Explicit Keyword Flags:** Forbid opaque positional boolean parameters (use keyword-only `*, flag: bool` arguments) so call sites stay self-explanatory.

---

## 3. Explicit Bounds, Exact Precision & Honest Errors *(Principles 4, 5, 7)*

- **Exact Arithmetic:** Never use IEEE-754 `float` for money, balances, quotas, or exact accounting—use exact integer minor/micro units (`int`) or `decimal.Decimal`.
- **Mandatory Timeouts & Bounded Reads:** Every subprocess and external network call MUST carry an explicit non-`None` timeout; every multi-row storage query MUST declare an explicit upper bound and report partial coverage honestly when truncated (never silently defaulting `completeness = True`).
- **Fail-Closed & Single-Point Logging:** Never rely on bare `assert` in production code (`python -O` strips assertions); raise explicit typed domain or invariant exceptions instead. Distinguish recoverable operational errors from fatal invariant violations in types. Forbid blind `except Exception: pass` and `contextlib.suppress(Exception | BaseException)`. **Log once at the owning boundary**—never log-and-rethrow duplicate noise. Use timezone-aware UTC datetimes everywhere.

---

## 4. Mechanized Verification & Self-Teaching Diagnostics *(Principles 6, 7, 8)*

Every Python repository enforces this contract through three automated layers wired into one local/CI verification command:
1. **Unified Format, Lint & Strict Type Gate (`pyproject.toml`):** Deterministic formatting, high-signal correctness/safety/complexity lints (undefined names, bug traps, timezone safety, blind-except bans, keyword-only booleans, dead commented code, security checks, and real branching/cyclomatic complexity ceilings), plus strict static type checking.
2. **Executable AST Architecture Fitness Suite (`tests/unit/test_architecture.py`):** Enforces package DAG boundaries, pure-core isolation, typed boundaries, explicit timeouts/limits, and anti-entropy rules. Every failure MUST emit an actionable, self-teaching diagnostic:
   `<file>:<line>: [Principle #N] <exact violation> -> HOW TO FIX: <concrete structural repair>`
3. **Public-Boundary Deterministic Suites (`pytest`):** Test normal, denied, concurrent, failure, and recovery paths across stable public boundaries (using property-based tests for core invariants and managed temporary directories—never bare `tempfile.mkdtemp()` leaks or brittle mocks of private internals).

---

## 5. Deliberately Rejected Bureaucracy *(Tight Rails, High Creative Freedom)*

To protect deep modules, cohesion, and high-velocity creative work, Python repositories explicitly **refuse**:
- **Per-file line ceilings or tight statement/argument counts** (such as low `max-statements` or `max-args` ceilings that count `self` and punish explicit dependency injection by shattering cohesive functions into shallow pass-through helpers). Guard genuine branching/cyclomatic complexity instead.
- **Shallow-shard naming patterns** (e.g., splitting cohesive units into `*_ops.py` / `*_inputs.py` wrappers) and **permanent lint-debt ratchets** (`*_ratchet.json`).
- **Redundant parameter-docstring enforcement** repeating what strict type signatures already declare, and rules forbidding informative error messages at `raise` sites—document non-obvious *why* and invariants, never boilerplate.
<!-- coding:python:managed:end -->

---

## Scoped Verification (This Repository)

This contract applies to all Python code under `src/`, `external/`, `tests/`, `evals/`, and `scripts/`. See [PRINCIPLES.md](../PRINCIPLES.md) and [Engineering Standards](../docs/engineering/standards.md) for repository bindings.

```sh
python -m ruff format --check src external tests evals
python -m ruff check src external tests evals
python -m mypy --strict src external tests
python -m pytest -q tests/unit/test_architecture.py
```
