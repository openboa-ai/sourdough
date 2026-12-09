# RFC 09: Python & React/TypeScript Code Quality Standards, Mechanical CI Gates & Monotonic Ratchets

- **Status:** Proposed
- **Target Schema Impact:** **0 schema changes** (22 Core tables preserved).
- **Owning Wiki Pages (on merge):** [Engineering Standards](../standards.md), [Package Topology](../package-topology.md), [Board Client](../../platform/board-client.md), [Contributing](../contributing.md), `docs/engineering/python-conventions.md`, `docs/engineering/frontend-conventions.md`, and `docs/engineering/decisions/D-16-code-quality-gates-and-ratchets.md`.

---

## 1. Purpose & Empirical Baseline

Sourdough's architectural boundaries (3-Tier Acyclic DIP, 5 Pluggable Ports, Dual-Listener Proxy) are mechanically verified, yet code-level quality across both the Python 3.14 control plane (`src/sourdough/`) and the React 19 / TypeScript Board Client (`apps/client/src/`) has accumulated systemic structural debt that degrades readability, refactor safety, and agent/human velocity:

### 1.1 Measured Python Baseline (`src/sourdough/`, 215 modules, ~61k LOC)

1. **Perverse File-Size Metric Gaming:** A blunt `<= 700` LOC file ceiling caused 23 modules to cluster at 580–700 LOC while permitting 122 functions `>= 60` LOC (up to 349 LOC in `build_control_plane`) and 75 functions accepting `>= 7` parameters.
2. **Untyped JSON & Dict Leakage Across Domain Boundaries:** Despite `mypy --strict`, `src/sourdough/` contains 944 `Any` annotations, 693 `dict`/`Mapping[str, Any]` signatures, and 118 `json.loads` / 90 `json.dumps` calls embedded inside `company/` and `agent/` business logic instead of parsed once at storage and wire edges.
3. **Broad Exception Swallowing & Cryptic Naming:** 107 bare `except Exception` handlers obscure fault boundaries, and 1–3 character variable abbreviations (`rec`, `ob`, `st`, `h`, `o`, `ro`, `inp`, `disp`) hurt code comprehension.
4. **Gaps in Static Enforcement:** `pyproject.toml` does not yet enable `BLE001`, `ANN401`, `PERF`, `ARG`, `FBT`, `RET`, `PT`, `S`, `ERA001`, `TC`, `N`, `DTZ`, cognitive complexity verification, declarative import-contract auditing, or dependency hygiene checks.

### 1.2 Measured Frontend Baseline (`apps/client/src/`, 88 source files, ~26k LOC)

1. **Zero Lint, Format, Boundary, or Dead-Code Gates:** `apps/client/package.json` runs only `tsc --noEmit`, `yogurt check`, `vitest run`, and `vite build`—with no formatter, no type-aware linter, no module-boundary checker, and no dead-code detector.
2. **Incomplete TypeScript Strictness:** `tsconfig.json` omits `noUncheckedIndexedAccess`, `exactOptionalPropertyTypes`, `verbatimModuleSyntax`, `noImplicitReturns`, and `noPropertyAccessFromIndexSignature`.
3. **Duplicated Transport & Monolithic State:** Alongside generated `src/api/schema.d.ts`, the client maintains a 1,123-LOC manual `api/client.ts` and 633-LOC duplicate `api/types.ts`, a 940-LOC God Context (`snapshotStore.tsx`, 33 fields), and a 701-LOC hand-rolled URL/navigation state store (`uiStateStore.tsx`).
4. **Mega-Components, Escape Hatches & Global CSS Bloat:** Views range from 500 to 905 LOC (`CompanyEffectivenessView.tsx`, `DecisionDossier.tsx`, `AppShell.tsx`, `EmployeeDeskPage.tsx`, `CompanyReadinessView.tsx`), alongside 97 `as Type` assertions, 64 `Record<string, unknown>` shapes, 267 `useState` hooks, 45 `useEffect` hooks, 169 inline `style={{ ... }}` objects, and 2,937 LOC of unscoped global CSS.

This RFC locks Sourdough's permanent Python and React/TypeScript conventions, defines the exact mechanical CI toolchain and monotonic ratchet protocol, and sequences the refactoring workstreams required to burn all legacy debt to zero before expanding new feature surfaces.

---

## 2. Python 3.14 Conventions & Mechanical CI Gates

### 2.1 Style, Complexity & Cohesion Rules

1. **Cohesion & Complexity Over Arbitrary File LOC Caps:**
   - Retire the blunt `<= 700` LOC file ceiling in `tests/unit/test_architecture.py` (which incentivized shallow wrapper splits and dense cramming) while retaining the ban on shallow `*_ops.py` / `*_inputs.py` shard modules.
   - Enforce function-level complexity and cognitive readability directly:
     - Cyclomatic complexity (`C901`): **`<= 10`**
     - Branch count (`PLR0912`): **`<= 12`**
     - Statements per function (`PLR0915`): **`<= 40`**
     - Parameters per function (`PLR0913`): **`<= 5`** (group related arguments into frozen `@dataclass(frozen=True, slots=True)` or Pydantic input models)
     - Cognitive complexity (`complexipy`): **`<= 15`** per function
2. **Expanded Ruff Lint Policy (`pyproject.toml`):**
   - Enable `E`, `F`, `I`, `UP`, `B`, `SIM`, `TRY`, `RUF`, `T20`, `C901`, `PLR0912`, `PLR0913`, `PLR0915`, plus `BLE001`, `ANN401`, `PERF`, `ARG`, `FBT`, `RET`, `PT`, `S`, `ERA001`, `TC`, `N`, and `DTZ` (with narrowly scoped per-file ignores only for test fixtures such as `S101` in `tests/` and CLI stdout `T20` in `cli.py`/`sdk/cli.py`).
3. **Strict Boundary Parsing & Zero Internal `dict[str, Any]`:**
   - Enable `mypy --strict`, `warn_unreachable = true`, `disallow_any_generics = true`, and the `pydantic.mypy` plugin.
   - Parse JSON payloads once at HTTP ingress (`runtime/proxy/`) and database storage (`foundation/storage/` via typed SQLAlchemy `TypeDecorator` / `PydanticType` wrappers or typed deserializers).
   - Domain packages (`company/`, `agent/`) exchange frozen dataclasses, typed Pydantic models, `NewType` / `Literal` domain identifiers, and `Enum` / discriminated unions with exhaustive `match/case` + `typing.assert_never`.
   - Raw `json.loads` / `json.dumps` and `dict[str, Any]` / `Mapping[str, Any]` are prohibited in new domain code inside `company/` and `agent/`.
4. **Naming Canon & Anti-Abbreviation Rules:**
   - Use full, unambiguous domain nouns (`record`, `outbox_entry`, `statement`, `handler`, `read_session`, `request`, `disposition`, `config`)—never cryptic 1–3 character abbreviations (`rec`, `ob`, `st`, `h`, `o`, `ro`, `inp`, `disp`, `cfg` where unclear). Standard ubiquitous tokens (`id`, `uow`, `ctx`, `db`, `url`, `ns`, `api`, `sdk`, `sse`, `mcp`, `i`, `k`, `v` in short comprehensions) remain permitted.
   - Boolean variables, attributes, and functions MUST use predicate prefixes (`is_`, `has_`, `can_`, `should_`, `allow_`, `require_`).
   - Boolean function parameters MUST be keyword-only (`FBT001`/`FBT002`).
5. **Exception & Resource Safety Discipline:**
   - Bare `except Exception` (`BLE001`) is prohibited in business logic. Catch specific expected exception types and translate them cleanly into `SourdoughError` subclasses.
   - Outer runtime boundary loops (HTTP middleware, worker supervisors, background stream pumps) may catch broad exceptions only with explicit justification, structured logging including trace/subject context, failure metric recording, and never swallowing `asyncio.CancelledError` or `KeyboardInterrupt`.
6. **Declarative Architecture & Dependency Hygiene:**
   - **`import-linter`** declaratively verifies the 3-tier acyclic DIP layers (`foundation` <- `{company, agent, runtime, external}` <- `{composition, server, cli}`, plus isolated `sdk` and `evals`) alongside `tests/unit/test_architecture.py` behavioral AST invariants.
   - **`deptry`** enforces dependency hygiene (`DEP001` missing, `DEP002` unused, `DEP003` transitive direct import, `DEP004` misplaced dev dependency).

### 2.2 Python CI Integration (No Workflow File Edits Required)

- Lock `complexipy`, `import-linter`, and `deptry` with SHA-256 hashes in `requirements-dev.lock` and declare them in `[project.optional-dependencies].dev` in `pyproject.toml`.
- `Product checks` runs `ruff format --check`, `ruff check`, `mypy --strict`, and `pytest -q tests`.
- `tests/unit/test_architecture.py` invokes `complexipy`, `import-linter`, `deptry`, and the monotonic Python ratchet verifier so every rule is PR-blocking automatically.

---

## 3. React 19 + TypeScript Conventions & Mechanical CI Gates

### 3.1 Adopted Frontend Toolchain (`apps/client/`)

| Concern | Adopted Tool | Configuration File |
|---|---|---|
| **Routing & URL Search State** | **`@tanstack/react-router`** | `apps/client/src/app/router.tsx` |
| **Formatting, Import Sort & Fast Lint** | **`@biomejs/biome`** | `apps/client/biome.json` |
| **Type-Aware & React Semantic Lint** | **ESLint 9 Flat Config** + `typescript-eslint` (`strictTypeChecked` + `stylisticTypeChecked`) + `eslint-plugin-react-hooks` + `eslint-plugin-react-refresh` + `eslint-plugin-react-you-might-not-need-an-effect` + `@tanstack/eslint-plugin-query` + `eslint-plugin-sonarjs` | `apps/client/eslint.config.js` |
| **Strict Type Checking** | **TypeScript 5.9+** (`strict`, `noUncheckedIndexedAccess`, `exactOptionalPropertyTypes`, `verbatimModuleSyntax`, `noImplicitReturns`, `noPropertyAccessFromIndexSignature`) | `apps/client/tsconfig.json` |
| **Module Boundary Enforcement** | **`dependency-cruiser`** | `apps/client/.dependency-cruiser.cjs` |
| **Dead Code & Unused Exports** | **`knip`** | `apps/client/knip.json` |
| **Design System Compliance** | **`@openboa/yogurt`** (`yogurt check`) | `apps/client/package.json` |

### 3.2 Frontend Architecture & Coding Rules

1. **Feature-Sliced Unidirectional Module Topology:**
   - `src/app/` — Root providers (`QueryClientProvider`, `RouterProvider`, theme/shell chrome) and `@tanstack/react-router` route definitions.
   - `src/features/<domain>/` — Self-contained domain slices (`overview`, `briefings`, `work`, `company`, `finance`, `connectors`, `readiness`, `effectiveness`, `settings`). Each slice owns its `queries.ts` (`queryOptions` factories), mutations, views, and colocated `*.module.css`, exposing a clean public `index.ts`. **Zero cross-feature deep imports** (enforced by `dependency-cruiser`).
   - `src/shared/` — Domain-neutral UI primitives, transport client (`src/shared/api/client.ts`), SSE invalidator, formatting utilities, and Yogurt wrappers. `shared/` MUST NEVER import from `features/` or `app/`.
   - `src/api/schema.d.ts` — Single generated OpenAPI 3.1 TypeScript source of truth.
2. **Thin Typed API Transport (`<= 150` LOC):**
   - Replace the 1,123-LOC manual client and 633-LOC hand-copied DTO file with a thin `openapi-fetch` client deriving request/response types directly from `src/api/schema.d.ts` (`components["schemas"][...]`).
   - Zero manual `as Type` assertions on API responses, zero `any`, and zero `Record<string, unknown>` for known schemas.
3. **Strict State Partitioning (Zero God Context, Zero Manual Router):**
   - **Server State:** TanStack Query v5 `queryOptions(...)` factories per domain + centralized SSE event bridge invalidating targeted query keys (`queryClient.invalidateQueries`). Dismantle `snapshotStore.tsx`.
   - **Navigation & URL State:** `@tanstack/react-router` typed path params and validated search params. Delete `uiStateStore.tsx`.
   - **Local Ephemeral UI State:** Component-local `useState` / `useReducer` only when state cannot be derived during render.
4. **Component & Hook Discipline:**
   - Cognitive complexity **`<= 15`** per component or helper (`sonarjs/cognitive-complexity`).
   - Derive computed values during render—ban derived-state synchronization in `useEffect` (`react-you-might-not-need-an-effect`).
   - Separate data-fetching/container wiring from pure presentational subcomponents.
5. **Yogurt Design System & Scoped Styling:**
   - Use `@openboa/yogurt` primitives and semantic tokens first; place component-specific layout rules in colocated `*.module.css`.
   - Ban inline `style={{ ... }}` objects (except dynamic numeric CSS variables when unavoidable) and retire unscoped monolithic global stylesheets.

### 3.3 Frontend CI Integration (No Workflow File Edits Required)

- Add scripts in `apps/client/package.json`:
  - `"lint:biome": "biome check src"`
  - `"lint:eslint": "eslint src"`
  - `"lint:deps": "depcruise src --config .dependency-cruiser.cjs"`
  - `"lint:deadcode": "knip"`
  - `"check:quality": "npm run lint:biome && npm run lint:eslint && npm run lint:deps && npm run lint:deadcode"`
- Wire `"typecheck": "tsc --noEmit && npm run check:quality"` so `Client checks` executes TypeScript strict compilation plus every frontend lint, boundary, and dead-code gate automatically on every PR.

---

## 4. Monotonic Ratchet Protocol

Because the codebase contains pre-existing violations across hundreds of files, enabling all new rules as a hard zero-tolerance switch in one commit would either block delivery or force an unreviewable mega-diff. Conversely, making rules warnings-only fails to prevent decay. Sourdough therefore adopts a **Strict Monotonic Ratchet**:

1. **Zero New Debt (Immediate Hard Gate):**
   - Any newly created file MUST have **0** violations across all Python and Frontend gates immediately.
   - Any file not listed in a ratchet baseline MUST remain at **0** violations.
2. **Per-File / Per-Rule Machine-Checked Baselines:**
   - Python legacy debt is recorded in `tools/quality/python_ratchet.json` (keyed by relative path and rule/metric: `complexipy`, `ruff_debt`, `domain_any_dict`, `domain_raw_json`, `ble001`).
   - Frontend legacy debt is recorded in `apps/client/.quality/frontend_ratchet.json` (keyed by relative path and rule category: `eslint`, `biome`, `inline_style`, `type_assertion`) plus `.dependency-cruiser-known.json` for legacy cross-module edges.
3. **Strict Non-Increasing & Mandatory Tightening:**
   - If `actual(file, rule) > baseline(file, rule)`: **CI FAILS** (regression rejected).
   - If `actual(file, rule) < baseline(file, rule)`: **CI FAILS** with an actionable message instructing the author to update the baseline downward (ensuring every improvement locks in permanently and debt can never re-inflate).
4. **Zero-Debt Completion Criteria:**
   - Refactoring workstreams burn every baseline entry strictly downward until all baseline maps are `{}` (`0` total violations), at which point the ratchet files are removed and every rule runs unconditionally at zero tolerance.

---

## 5. Execution Workstreams & Acceptance Oracles

This RFC executes sequentially in six reviewable, independently verified pull requests before resuming RFC 07 and RFC 08:

| Workstream | Scope & Deliverables | Acceptance Oracle |
|---|---|---|
| **A. CI Gates, Ratchets & Convention Guides** | Lock `complexipy`, `import-linter`, `deptry` (`requirements-dev.lock`); configure `pyproject.toml` & `tests/unit/test_architecture.py` (remove blunt 700-LOC cap, enforce Python ratchets); install & configure `Biome`, ESLint 9 Flat Config, `dependency-cruiser`, `knip`, hardened `tsconfig.json`, and frontend ratchets in `apps/client/`; publish live evergreen guides `docs/engineering/python-conventions.md`, `docs/engineering/frontend-conventions.md`, and update [Engineering Standards](../standards.md). | Full 6/6 Required CI passes with live Python + Frontend quality gates active; deliberately introducing a new `BLE001`, `complexipy > 15`, `as Type`, or cross-feature import fails CI. |
| **B. Python Boundary Typing** | Introduce `PydanticType` / typed JSON deserialization at `foundation/storage/`; eliminate `dict[str, Any]` and raw `json.loads`/`json.dumps` in `company/` and `agent/`. | `domain_any_dict` and `domain_raw_json` ratchets drop to `0`; `mypy --strict` and full offline test suite pass. |
| **C. Python Complexity, Naming & Exception Hygiene** | Decompose high-complexity functions (`build_control_plane`, `transitions.py`, `board.py`, `operations.py`, etc.) to `C901 <= 10`, `cognitive <= 15`, `PLR0915 <= 40`, `PLR0913 <= 5`; replace cryptic abbreviations; resolve `BLE001` catches. | All entries in `tools/quality/python_ratchet.json` reach `0` and the Python ratchet file is deleted. |
| **D. Frontend Transport, Router & Feature Skeleton** | Slim `api/client.ts` (`<= 150` LOC) directly on `openapi-fetch` + `schema.d.ts`, retire duplicate `api/types.ts`, adopt `@tanstack/react-router` (delete `uiStateStore.tsx`), and establish `app/` + `shared/` + `features/` boundaries. | All route navigation, deep links, and client Vitest suites pass; `api/client.ts <= 150` LOC; `uiStateStore.tsx` removed. |
| **E. Frontend Domain Queries** | Dismantle 940-LOC `snapshotStore.tsx` God Context into per-domain TanStack Query v5 `queryOptions` hooks with SSE query-key invalidation. | `snapshotStore.tsx` removed; client tests verify live SSE invalidation and zero redundant full-snapshot re-renders. |
| **F. Frontend View Decomposition, Styling & RFC Closeout** | Decompose oversized views (`CompanyEffectivenessView`, `DecisionDossier`, `AppShell`, `EmployeeDeskPage`, `CompanyReadinessView`), clear unnecessary `useEffect`, `as Type`, inline `style={{}}`, and global CSS bloat into `@openboa/yogurt` + `*.module.css`; delete empty frontend ratchets, add `D-16-code-quality-gates-and-ratchets.md`, and delete RFC 09. | Zero ratchet entries across Python and Frontend; `biome`, `eslint`, `tsc --noEmit`, `depcruise`, `knip`, `yogurt check`, `vitest`, `ruff`, `mypy --strict`, `complexipy`, `import-linter`, `deptry`, and `pytest` all pass at zero tolerance. |
