# RFC 09: Unified System Design, Python 3.14 & React/TypeScript Engineering Standards and Monotonic CI Ratchets

- **Status:** Proposed
- **Target Schema Impact:** **0 schema changes** (22 Core tables preserved).
- **Owning Wiki Pages (on merge):** [Engineering Standards](../standards.md), [Package Topology](../package-topology.md), [Board Client](../../platform/board-client.md), [Contributing](../contributing.md), `docs/engineering/system-design.md`, `docs/engineering/python-conventions.md`, `docs/engineering/frontend-conventions.md`, and `docs/engineering/decisions/D-16-code-quality-gates-and-ratchets.md`.

---

## 1. Purpose, Empirical Baseline & Retired Legacy Rules

Sourdough's package boundaries (3-Tier Acyclic DIP, 5 Pluggable Ports, Dual-Listener Proxy) are mechanically enforced, yet several early code rules targeted surface symptoms instead of root quality drivers, while both the Python 3.14 control plane (`src/sourdough/`) and the React 19 / TypeScript Board Client (`apps/client/src/`) accumulated substantial structural debt:

### 1.1 Legacy Rules Explicitly Retired or Upgraded

| Legacy Rule | Structural Defect | Replacement Standard |
|---|---|---|
| **Blunt file LOC ceiling (`<= 700` standard / `<= 450` adapter) + `SCOPED_LOC_EXCEPTIONS`** | Forced 23 files to cram into 580–700 LOC and encouraged dense unreadable lines while failing to stop 349-LOC functions (`build_control_plane`) or 944 `Any` annotations. | **Retire file LOC caps and `SCOPED_LOC_EXCEPTIONS` completely.** Enforce function-level complexity and readability (`PLR0915 <= 40`, `C901 <= 10`, `PLR0912 <= 12`, `PLR0913 <= 5`, cognitive complexity `<= 15`) plus a ban on shallow `*_ops.py`/`*_inputs.py` shard wrappers. |
| **Loose function limits (`PLR0913 <= 8`, `PLR0915 <= 50`)** | Permitted 8-argument signatures with positional boolean traps and ~100-line formatted functions. | Tighten to **`PLR0913 <= 5`** (group 6+ inputs into frozen dataclasses) and **`PLR0915 <= 40`** statements. |
| **Narrow symptom-only exception & lint checks** | Banned only `contextlib.suppress(Exception)` while leaving 107 bare `except Exception` catches, runtime `assert` statements in `src/` (stripped under `python -O`), missing docstrings, relative imports, `os.path` drift, unformatted logging, and cryptic 1–3 char abbreviations unchecked. | Full mechanical lint coverage across docstrings (`D`), blind exceptions (`BLE001`), production `assert` ban (`S101`), boolean traps (`FBT`), `pathlib` (`PTH`), structured/lazy logging (`G`, `LOG`), relative imports (`TID252`), tz-aware datetimes (`DTZ`), naming (`N`), dead commented code (`ERA001`), tracked `TODO`s (`TD`), and power-feature safety (`S`, `PLW`). |
| **Monolithic `test_architecture.py` (1,477 LOC) handling raw import graphs** | Mixed declarative package-layer enforcement with semantic AST guards in one oversized file. | Delegate declarative 3-tier DIP layering to **`import-linter`** and dependency hygiene to **`deptry`**; keep `test_architecture.py` focused on semantic AST invariants and monotonic ratchet verification. |
| **Zero frontend lint, format, a11y, boundary, or dead-code checks** | Produced a 1,123-LOC manual API client + 633-LOC duplicate DTO file, 940-LOC God Context (`snapshotStore.tsx`), 701-LOC hand-rolled router (`uiStateStore.tsx`), 500–905 LOC mega-views, 97 `as Type` assertions, 64 `Record<string, unknown>`, 45 `useEffect`s, 169 inline `style={{}}` objects, and 2,937 LOC of unscoped global CSS. | Adopt **`@tanstack/react-router`**, **`@biomejs/biome`**, **ESLint 9 Flat Config** (`typescript-eslint` `strictTypeChecked`/`stylisticTypeChecked`, `react-hooks`, `react-refresh`, `react-you-might-not-need-an-effect`, `@tanstack/eslint-plugin-query`, `jsx-a11y`, `sonarjs`), hardened **`tsconfig.json`**, **`dependency-cruiser`**, and **`knip`**. |
| **Under-specified System Design & API operational canon** | Engineering standards omitted explicit contracts for resource-oriented APIs, idempotency, expand-and-contract migrations, distributed resilience (deadlines, jittered backoff, load shedding, static stability), observability signals, and pre-code FMEA checklists. | Codify permanent `docs/engineering/system-design.md` covering architecture, API contracts, resilience, observability, and review discipline. |

---

## 2. Pillar 1 — System Design & API Engineering Standards (`docs/engineering/system-design.md`)

1. **Deep Cohesive Modules & Single-Owner Truth:**
   - Decompose systems around hidden design decisions and volatile external boundaries rather than workflow steps or arbitrary line quotas. Expose narrow interfaces hiding rich internal logic; never create shallow pass-through shards (`*_ops.py`, `*_inputs.py`).
   - Declare one authoritative System of Record per persistent entity and explicitly mark all derived caches, read models, and UI projections with their invalidation and staleness bounds.
2. **Pre-Code Design Docs & FMEA Discipline:**
   - Every schema, security boundary, public API, or cross-package evolution starts as a `Status: Proposed` RFC in `docs/engineering/rfcs/` recording: (a) Purpose & Non-Goals, (b) Authoritative State vs. Derived Projections, (c) Trust & Control Boundaries, (d) Comparison of at least two distinct structural designs, (e) Failure Mode & Effects Analysis (timeouts, retries, partitions, crash recovery, rollback), and (f) Falsifiable Acceptance Oracles.
   - Fold accepted contracts into evergreen wiki pages and delete the RFC on merge (mechanically enforced by `.github/scripts/check_docs.py`).
3. **Resource-Oriented API & Backward-Compatible Evolution:**
   - Structure control-plane endpoints around named resources (`/v1/admin/<resources>/{id}`), standard HTTP semantics (`200`/`201`/`204`/`400`/`403`/`404`/`409`/`422`/`429`/`503`), and explicit state-transition verbs.
   - Generate OpenAPI 3.1 (`apps/client/src/api/openapi.json` -> `schema.d.ts`) deterministically from FastAPI Pydantic v2 schemas as the single wire contract; prohibit hand-maintained duplicate DTOs.
   - Protect mutating side effects with idempotency keys (`idempotency_key`) and optimistic concurrency (`base_hash` / `version` returning `409 Conflict`).
   - Bound every collection query with cursor/token pagination and explicit `.limit(...)` ceilings (enforced by AST guard).
   - Apply expand-and-contract schema evolution: all `0012+` Alembic revision IDs MUST be `<= 32` characters (PostgreSQL `alembic_version.version_num` compatibility), idempotent on repeat upgrade, and fail-closed on downgrade preserving security invariants.
4. **Resilience, Bounds & Fault Containment:**
   - **Finite Timeouts & Deadlines:** Every outbound HTTP, MCP, subprocess, and sandbox call MUST declare an explicit finite timeout (`subprocess` timeout enforced by AST guard; pooled HTTP enforces connect/read/total caps).
   - **Bounded Jittered Retries:** Retry ONLY idempotent or outbox-keyed operations using exponential backoff with randomized jitter.
   - **Circuit Breakers, Rate Caps & Bulkheads:** Isolate per-connector concurrency/RPM limits and circuit breakers, bound worker pools (`max_parallel_agents`), and cap all queues, batches, HTTP bodies, and spill buffers with named constants.
   - **Crash-Only Static Stability (`start == recover`):** Unify normal startup and crash recovery through the same idempotent reconciliation path (`startup_reconcile.py`, transactional outbox, monotonic `fencing_token`) with zero failure-time control-plane dependencies and fail-closed authority defaults.
5. **Observability & Verification Pyramid:**
   - Emit **Latency, Traffic, Errors, and Saturation** telemetry alongside structured JSON logs (`structlog`) tagged with `trace_id`, `actor_id`, `shift_id`, and `resource`—strictly scrubbed of secrets and credentials.
   - Keep deterministic `$0` verification (unit, backend-agnostic contract, `Hypothesis` stateful property machines, boundary flow tests, offline black-box evals) at `0%` flake tolerance, strictly separate from async live-model evals.

---

## 3. Pillar 2 — Python 3.14 Complete Code Standards (`docs/engineering/python-conventions.md`)

### 3.1 Language, Safety & Idiom Rules

1. **Imports & Packages:**
   - Use full absolute package paths exclusively (**zero relative imports**, `TID252`).
   - One import per line (`E401`), zero wildcard imports (`F403`/`F405`), deterministic grouping (`I001`: `from __future__ import annotations`, stdlib, third-party, first-party).
   - Import OS/I/O stdlib modules at module scope (`import json`, `import os`, `import pathlib`, `import subprocess`, `import time`) to preserve call-site provenance; direct symbol imports are reserved for `typing`, `collections.abc`, `dataclasses`, Pydantic models, Protocols, and exception classes.
   - Enforce 3-tier acyclic DIP declaratively via **`import-linter`** and dependency cleanliness via **`deptry`** (`DEP001`–`DEP004`).
2. **Exceptions & Runtime Validation:**
   - **Zero `assert` in production packages (`src/`, `external/`)** (`S101`)—assertions are stripped under `python -O`; raise explicit `ValidationFailedError`, `PreconditionFailedError`, or `ValueError` instead.
   - **Zero bare `except:` (`E722`) and zero blind `except Exception` (`BLE001`)** inside domain logic. Catch specific expected exceptions, keep `try` blocks minimal, chain causes explicitly (`raise ... from err` / `from None`, `B904`), and return actionable `SourdoughError(..., hint=...)` messages.
   - Outer isolation boundaries (HTTP error middleware, worker supervisors, background stream pumps) may catch broad exceptions only with structured logging (`trace_id`/subject context), failure counters, explicit justification comment, and never swallowing `asyncio.CancelledError` or `KeyboardInterrupt`.
3. **State, Mutability, Scope & Functions:**
   - **Zero mutable module-level globals** (wire all services once via Composition Root constructor injection; module constants use `UPPER_SNAKE_CASE` / `_INTERNAL_CONSTANT`).
   - **Zero mutable default arguments** (`B006`) or definition-time call defaults (`B008`, exempting only FastAPI dependency markers).
   - **Zero late-binding loop closures** (`B023`), zero lambda assignments (`E731`), zero multi-clause complex comprehensions (`C4`), use default iterators (`k in d`, `SIM118`) and generators (`Yields:`).
   - **True/False & None evaluations:** Always `is None` / `is not None` (`E711`), never `== True`/`== False` (`E712`), implicit container truthiness where unambiguous (never conflating `0` or `""` with `None`).
   - **Properties & Decorators:** `@property` ONLY for cheap, O(1), side-effect-free computed attributes; prefer module-level functions over `@staticmethod`; reserve `@classmethod` for alternate constructors (`from_*`); prefer direct attributes over trivial getters/setters; never reach into another class's `_private` attributes (`SLF001`).
   - **Concurrency & Power-Feature Ban:** Never rely on implicit atomicity of built-in dicts/lists across threads (use explicit `threading.Lock`, `queue.Queue`, or `asyncio` primitives). Ban custom metaclasses, `eval`/`exec` (`S102`/`S307`), untrusted `pickle` (`S301`), `__del__` finalizers, dynamic reparenting, and unnecessary `getattr`/`setattr` constants (`B009`/`B010`).
4. **Formatting, Docstrings, Logging, Resources & TODOs:**
   - Deterministic `ruff format` (`line-length = 100`, double quotes, 4-space indent, zero backslash continuations, zero trailing whitespace `W`, safe implicit string concatenation `ISC`).
   - **Standardized Docstrings (`D` with `pydocstyle.convention = "google"`):** Mandatory triple-double-quote docstrings on public modules (`D100`), public classes (`D101`), and public functions/methods (`D102`/`D103`) featuring a single-line summary plus `Args:`, `Returns:` / `Yields:`, and `Raises:` sections for non-trivial contracts. Zero commented-out dead code (`ERA001`).
   - **Logging:** Emit structured `structlog` key-value events or lazy `%s` format strings (`G`, `LOG`)—never pre-formatted f-strings inside stdlib logging calls.
   - **Files & Stateful Resources:** Always use `with` context managers (`SIM115`), `pathlib.Path` (`PTH`), explicit `encoding="utf-8"` (`PLW1514`), and timezone-aware `datetime` (`DTZ`).
   - **Tracked TODOs:** Format every temporary note as `# TODO(<issue-or-rfc>): <actionable description>` (`TD001`–`TD003`).
5. **Complexity, Naming & Strict Boundary Typing:**
   - Function limits: cyclomatic **`C901 <= 10`**, branches **`PLR0912 <= 12`**, statements **`PLR0915 <= 40`**, parameters **`PLR0913 <= 5`**, cognitive complexity **`complexipy <= 15`**.
   - Naming (`N`): `module_name`, `ClassName`, `function_name`, `CONSTANT_NAME`, single leading `_` for internal symbols (avoid `__` double-underscore mangling). **Ban cryptic 1–3 char abbreviations** (`rec`, `ob`, `st`, `h`, `o`, `ro`, `inp`, `disp`; standard tokens `id`, `uow`, `ctx`, `db`, `url`, `ns`, `api`, `sdk`, `sse`, `mcp` permitted). Boolean identifiers MUST carry predicate prefixes (`is_`, `has_`, `can_`, `should_`, `allow_`, `require_`), and boolean function parameters MUST be keyword-only (`FBT`).
   - Typing: `mypy --strict` + `pydantic.mypy` + `disallow_any_generics` + `warn_unreachable` + `ANN401` + `TC` + `RET` + `ARG` + `PT` + `PERF`. Accept abstract `collections.abc` (`Mapping`, `Sequence`, `Callable`) for parameters; return concrete types. Parse JSON once at HTTP (`runtime/proxy/`) and DB (`foundation/storage/` via `PydanticType` / typed deserializers); ban `dict[str, Any]` and raw `json.loads`/`json.dumps` in `company/` and `agent/`. Use discriminated unions + `match/case` + `typing.assert_never`.
   - Executable entrypoints (`cli.py`, `server.py`, `sdk/cli.py`) wrap logic in `main()` guarded by `if __name__ == "__main__":`.

### 3.2 Python Two-Tier Graduation & CI Wiring (Zero Workflow Edits)

Because `Product checks` runs `python -m ruff check src external tests evals` before `pytest -q tests`, enabling high-debt Ruff rules directly in `pyproject.toml` before Workstreams B–C would break CI prematurely. Sourdough therefore uses a **Two-Tier Graduation** mechanism:

1. **Root `pyproject.toml` (Immediate Zero-Tolerance Gate):** Holds all rules currently at **0 violations** (plus every newly cleaned rule as Workstreams B–C burn debt down), `mypy --strict` + `pydantic.mypy`, `[tool.importlinter]` 3-tier DIP contracts, and `[tool.deptry]` configuration.
2. **Strict Ratchet Overlay (`tools/quality/ruff-strict.toml` extending `pyproject.toml`):** Declares the remaining target rules (`D`, `BLE001`, `ANN401`, `S101`, `FBT`, `PTH`, `G`, `LOG`, `DTZ`, `ERA001`, `TC`, `N`, `ARG`, `RET`, `PT`, `PERF`, `TID252`, `C4`, `PIE`, `ISC`, `RSE`, `PLW`, `SLF001`, `TD`, tightened `PLR0913 <= 5`, `PLR0915 <= 40`) while legacy violations are burned down.
3. **CI Execution via `tests/unit/test_architecture.py`:** Lock `complexipy`, `import-linter`, and `deptry` with SHA-256 hashes in `requirements-dev.lock`. `pytest -q tests` runs `import-linter`, `deptry`, `complexipy`, `ruff check --config tools/quality/ruff-strict.toml --output-format json`, and AST domain-`Any`/raw-JSON/abbreviation checks against `tools/quality/python_ratchet.json`. As each rule hits `0`, it graduates into `pyproject.toml`; when all reach `0`, `ruff-strict.toml` and `python_ratchet.json` are deleted.

---

## 4. Pillar 3 — React 19 + TypeScript Complete Frontend Standards (`docs/engineering/frontend-conventions.md`)

### 4.1 Adopted Frontend Toolchain (`apps/client/`)

| Concern | Adopted Tool | Configuration File |
|---|---|---|
| **Routing & Typed Search Params** | **`@tanstack/react-router`** | `apps/client/src/app/router.tsx` |
| **Formatting, Import Sort & Fast Lint** | **`@biomejs/biome`** | `apps/client/biome.json` |
| **Type-Aware, React, Query, A11y & Complexity Lint** | **ESLint 9 Flat Config** + `typescript-eslint` (`strictTypeChecked` + `stylisticTypeChecked`) + `eslint-plugin-react-hooks` + `eslint-plugin-react-refresh` + `eslint-plugin-react-you-might-not-need-an-effect` + `@tanstack/eslint-plugin-query` + `eslint-plugin-jsx-a11y` + `eslint-plugin-sonarjs` | `apps/client/eslint.config.js` |
| **Strict TypeScript Compiler** | **TypeScript 5.9+** (`strict`, `noUncheckedIndexedAccess`, `exactOptionalPropertyTypes`, `verbatimModuleSyntax`, `noImplicitReturns`, `noPropertyAccessFromIndexSignature`, `erasableSyntaxOnly`) | `apps/client/tsconfig.json` (+ `tsconfig.strict.json` overlay during burn-down) |
| **Module Boundary Enforcement** | **`dependency-cruiser`** | `apps/client/.dependency-cruiser.cjs` |
| **Dead Code & Unused Exports** | **`knip`** | `apps/client/knip.json` |
| **Design System Compliance** | **`@openboa/yogurt`** (`yogurt check`) | `apps/client/package.json` |

### 4.2 TypeScript, React 19, Accessibility & Architecture Rules

1. **Exports, Modules & Declarations:**
   - **Named exports only** inside `src/` (ban `export default` except root build/tool config files); minimize exported surface; enforce `import type` / `export type` (`verbatimModuleSyntax: true`); ban TypeScript `namespace` and **`enum`** (use `as const` objects + union types for erasable zero-codegen TypeScript).
   - Use `interface` for object shapes and `type` for unions, intersections, and aliases; prefer `readonly` properties and `readonly T[]` arrays by default (`T[]` syntax for simple arrays).
2. **Type Safety, Control Flow & Error Hygiene:**
   - **Zero `any`** (use `unknown` + type guards), **zero `as Type` assertions** (except `as const`; rare unavoidable assertions require an explicit inline safety comment), **zero `!` non-null assertions**, explicit return types on exported non-JSX functions and custom hooks.
   - `const` by default, `let` only when reassigned, never `var`; top-level `function` declarations for components and named helpers; mandatory `{}` blocks on multi-line control flow; strict equality (`===`/`!==`); explicit boolean conditions (`strict-boolean-expressions`); non-mutating `.toSorted()`/`.toReversed()`; zero `new Array()`/`new Object()`.
   - Always `throw new Error(...)` (or typed `ApiError`), never raw strings/objects; zero empty `catch` blocks; zero floating or misused Promises (`no-floating-promises`, `no-misused-promises`, `require-await`).
   - Naming: `PascalCase` components/types/interfaces (**no `I` prefix**), `camelCase` vars/functions/hooks (`use*`), `UPPER_SNAKE_CASE` module constants, acronyms treated as words (`parseHttpUrl`), boolean prefixes (`is`/`has`/`can`/`should`), JSDoc on exported hooks/utilities without duplicating TypeScript types.
3. **React 19 Purity, Effects, Accessibility & Security:**
   - Function components only (no `React.FC`; React 19 passes `ref` directly as a prop); pure idempotent render (zero side effects or prop/state mutation during render); top-level hooks with exhaustive dependencies; stable non-index keys for dynamic lists.
   - `useEffect` strictly for external system synchronization (SSE, DOM APIs)—never for derived state, user event reactions, or prop-reset logic (`react-you-might-not-need-an-effect`).
   - **Accessibility (WCAG 2.2 via `jsx-a11y` + Biome `a11y`):** semantic interactive elements (`<button>`, `<a>`, `<label htmlFor>`), zero clickable `<div>`/`<span>` without keyboard/ARIA semantics, mandatory `alt` attributes, accessible names on icon controls.
   - **Security & Fault Containment:** zero `dangerouslySetInnerHTML`, mandatory `rel="noopener noreferrer"` on `target="_blank"`, and React Error Boundaries around top-level routes and external widget hosts.
4. **Feature-Sliced Topology, Transport, State & Styling:**
   - Strict unidirectional imports (`dependency-cruiser`): `src/app/` -> `src/features/<domain>/` -> `src/shared/` -> `src/api/schema.d.ts` (zero cross-feature deep imports, zero circular dependencies).
   - Thin `<= 150` LOC `openapi-fetch` client deriving types directly from `src/api/schema.d.ts` (retire duplicate `api/types.ts`).
   - State partition: server state in per-domain TanStack Query v5 `queryOptions(...)` factories + SSE key invalidation (delete `snapshotStore.tsx`); URL/navigation state in `@tanstack/react-router` (delete `uiStateStore.tsx`); ephemeral UI state in local leaf hooks; cognitive complexity `<= 15` (`sonarjs/cognitive-complexity`).
   - Styling: `@openboa/yogurt` primitives & tokens + colocated `*.module.css`; zero inline `style={{ ... }}` (except dynamic CSS custom properties); retire unscoped monolithic global CSS.

### 4.3 Frontend Two-Tier Graduation & CI Wiring (Zero Workflow Edits)

- Format `apps/client/src/` cleanly with `biome` once in Workstream A so formatting and zero-debt Biome rules run unconditionally at zero tolerance.
- Wire `apps/client/package.json`:
  - `"lint:biome": "biome check src"`
  - `"lint:ratchet": "node scripts/check-quality-ratchet.mjs"` (executes ESLint 9 JSON audit, `tsc -p tsconfig.strict.json`, `dependency-cruiser`, `knip`, and inline-style/assertion checks against `apps/client/.quality/frontend_ratchet.json` and `.dependency-cruiser-known.json`)
  - `"typecheck": "tsc --noEmit && npm run lint:biome && npm run lint:ratchet"`
- As each strict compiler flag or ESLint rule reaches `0` debt during Workstreams D–F, it graduates directly into `tsconfig.json` / `eslint.config.js` at zero tolerance.

---

## 5. Strict Monotonic Ratchet Protocol (Target-Branch Enforced)

To prevent new regressions immediately while burning existing debt monotonically to zero without unreviewable mega-PRs, every ratchet verifier enforces **three invariants**:

1. **Zero New Debt (Immediate Hard Gate):** Any file not listed in the baseline MUST have `0` violations across every Python and Frontend rule.
2. **Exact Working-Tree Parity (Mandatory Tightening):**
   - `actual(file, rule) > baseline(file, rule)` -> **FAIL** (regression introduced).
   - `actual(file, rule) < baseline(file, rule)` -> **FAIL** with an actionable prompt to lower the baseline (debt improvements lock in permanently).
   - Baseline JSON includes a verified `total_violations` checksum equal to the exact sum of all per-file counts.
3. **Target-Branch Monotonicity (Anti-Inflation Gate):**
   - Whenever the target branch commit (`BASE_SHA`, `GITHUB_BASE_REF`, `origin/main`, or `HEAD^1` in shallow history) is reachable in git, both the Python verifier (`tests/unit/test_architecture.py` + `.github/scripts/check_docs.py` on PRs) and Frontend verifier (`scripts/check-quality-ratchet.mjs`) load the base branch's committed baseline via `git show <base>:<path>` and **FAIL** if the candidate baseline:
     - adds any new file key not present on the base branch,
     - adds any new rule key to an existing file, or
     - increases any `(file, rule)` count above the base branch's count (except on the initial seeding commit when the baseline file did not previously exist on the base branch).
   - Once all entries reach `{}`, the baseline JSON and strict overlay configs are deleted and every gate runs unconditionally at zero tolerance.

---

## 6. Execution Workstreams & Acceptance Oracles

This RFC executes in six independently reviewable pull requests prior to resuming RFC 07 and RFC 08:

| Workstream | Scope & Deliverables | Acceptance Oracle |
|---|---|---|
| **A. CI Gates, Two-Tier Ratchets & Evergreen Guides** | Lock `complexipy`, `import-linter`, `deptry` (`requirements-dev.lock`); configure `pyproject.toml`, `tools/quality/ruff-strict.toml`, `tools/quality/python_ratchet.json`, and updated `tests/unit/test_architecture.py` (retiring blunt 700-LOC caps and enforcing target-branch ratchet monotonicity); install & configure `Biome`, ESLint 9 Flat Config (incl. `jsx-a11y`, `react-you-might-not-need-an-effect`, `sonarjs`, `@tanstack/query`), `dependency-cruiser`, `knip`, hardened `tsconfig.json`/`tsconfig.strict.json`, and `scripts/check-quality-ratchet.mjs`; publish evergreen `docs/engineering/system-design.md`, `docs/engineering/python-conventions.md`, `docs/engineering/frontend-conventions.md`, and update [Engineering Standards](../standards.md) & [Package Topology](../package-topology.md). | 6/6 Required CI passes; self-tests prove that introducing a new `BLE001`, `S101`, `complexipy > 15`, `as Type`, `jsx-a11y` violation, cross-feature import, or baseline inflation fails CI. |
| **B. Python Boundary Typing & Safety** | Introduce `PydanticType` / typed JSON deserialization in `foundation/storage/`; eliminate `dict[str, Any]` and raw `json.loads`/`json.dumps` in `company/` & `agent/`; replace `assert` (`S101`) in `src/` with explicit domain errors; clean `TID252`, `DTZ`, `PTH`, `B006`/`B008`. | `domain_any_dict`, `domain_raw_json`, `S101`, `TID252`, `DTZ`, and `PTH` ratchets drop to `0` and graduate into `pyproject.toml`. |
| **C. Python Complexity, Docstrings, Naming & Exception Hygiene** | Decompose high-complexity functions (`build_control_plane`, `transitions.py`, `board.py`, `operations.py`, etc.) to `C901 <= 10`, `cognitive <= 15`, `PLR0915 <= 40`, `PLR0913 <= 5`; eliminate cryptic abbreviations; resolve `BLE001`, `FBT`, `D` docstrings, `G`/`LOG`, `ERA001`, `SLF001`, `TD`. | All entries in `tools/quality/python_ratchet.json` reach `0`; `ruff-strict.toml` and `python_ratchet.json` deleted; every Python rule enforced unconditionally in `pyproject.toml`. |
| **D. Frontend Transport, `@tanstack/react-router` & Feature Skeleton** | Slim `api/client.ts` (`<= 150` LOC) directly on `openapi-fetch` + `schema.d.ts`, retire duplicate `api/types.ts`, adopt `@tanstack/react-router` (delete `uiStateStore.tsx`), enforce named exports & zero `enum`/`namespace`, and establish `app/` + `shared/` + `features/` boundaries with top-level Error Boundaries. | All navigation, deep links, Error Boundary tests, and client Vitest suites pass; `api/client.ts <= 150` LOC; `uiStateStore.tsx` removed. |
| **E. Frontend Domain Queries** | Dismantle 940-LOC `snapshotStore.tsx` God Context into per-domain TanStack Query v5 `queryOptions` hooks with SSE query-key invalidation. | `snapshotStore.tsx` removed; client tests verify live SSE invalidation and isolated domain query caches. |
| **F. Frontend Views, Purity, A11y, Styling & RFC Closeout** | Decompose oversized views (`CompanyEffectivenessView`, `DecisionDossier`, `AppShell`, `EmployeeDeskPage`, `CompanyReadinessView`), clear unnecessary `useEffect`, `jsx-a11y`, `as Type`/`!`, inline `style={{}}`, and unscoped global CSS into `@openboa/yogurt` + `*.module.css`; graduate all strict flags into root `tsconfig.json`/`eslint.config.js`, delete empty frontend ratchets, add `D-16-code-quality-gates-and-ratchets.md`, and delete RFC 09. | Zero ratchet baselines remain; `ruff`, `mypy --strict`, `complexipy`, `import-linter`, `deptry`, `pytest`, `biome`, `eslint`, `tsc --noEmit`, `depcruise`, `knip`, `yogurt check`, and `vitest` all pass at zero tolerance. |
