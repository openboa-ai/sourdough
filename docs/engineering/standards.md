# Engineering Standards

This document is Sourdough's single evergreen Tier 2 engineering standard covering system design, resource-oriented APIs, Python 3.14 and React 19 / TypeScript mechanical gates, local pre-flight verification, and remediation-injecting diagnostics.

---

## 1. System Design, Resource-Oriented API & Resilience

### 1.1 Core Architectural Invariants
1. **Strict 3-Tier Acyclic DIP:** Follow [Package Topology](package-topology.md) without exception (`foundation/` -> disjoint `company/`, `agent/`, `runtime/`, `external/` -> `server.py` / `composition.py` / `cli.py`; standalone stdlib `sdk/`; zero-import black-box `evals/`).
2. **Functional Core, Imperative Shell:** Pure domain decisions (Policy Engine, `Operational Pause`, double-entry ledger conservation, monotonic `fencing_token`, event topic matching, Git `pre-receive` path rules) MUST perform zero I/O and take injected `Clock`/`IdGenerator` protocols.
3. **Bounded-Context `UnitOfWork`:** All persistence lives behind Store Protocols in `foundation/contracts/state.py` (`BEGIN IMMEDIATE` writes; `BEGIN DEFERRED`/`READ ONLY` reads). All network, sandbox, Git, connector, and model I/O MUST run strictly **outside** `with uow:`.
4. **Deep Cohesive Modules & Thin Adapters:** Keep domain invariants centralized in one authoritative owner; keep port drivers (`runtime/*`, `external/*`, `agent/adapters/*`) as thin, stateless protocol translators. Organize modules by bounded context—never slice one cohesive module into shallow pass-through wrappers (`*_ops.py` or `*_inputs.py`).
5. **Parse at the Boundary, Type Strictly Inside:** Parse untrusted edge payloads once with Pydantic v2; pass frozen typed dataclasses, typed IDs, and 64-bit integer minor units internally—never `float` for currency and never untyped `dict[str, Any]` across internal domain boundaries. Use Discriminated Unions + `match/case` + `typing.assert_never` for finite state machines.
6. **Explicit Constructor Wiring & Bounded Everything:** Wire dependencies once in the Composition Root via staged constructor injection—zero mutable module globals, service locators, or post-construction `set_*` hooks. Bound every loop, queue, batch, retry, timeout, HTTP body, SQL read, and output buffer with an explicit named constant.

### 1.2 Resource-Oriented API & Wire Discipline
- **Noun-Oriented Resources & Typed Schemas:** All `:8080` Admin Ingress routes (`runtime/proxy/admin*.py`) and `:8000` Sandbox Proxy endpoints (`runtime/proxy/actions.py`, `llm.py`, `git.py`) expose resource-oriented endpoints backed by explicit Pydantic v2 request/response models and deterministic OpenAPI 3.1 export (`scripts/export_openapi.py --check`).
- **Optimistic Concurrency & Idempotency:** Mutable configuration uses CAS `base_hash` preconditions with RFC 7396 Merge Patch; side-effecting writes and connector outbox dispatches require explicit `idempotency_key` handling and bounded pagination (`limit`).
- **Structured Problem Details:** Every `:8080` failure returns RFC 9457 `application/problem+json` carrying stable `code`, `retry_class`, `retryable`, `trace_id`, `hint`, and optional structured `recovery` actions—never raw stack traces or untyped error strings.

### 1.3 Resilience & Dual Discipline (Deterministic Core vs. Non-Deterministic Frontier)
- **Fail-Closed Operations:** Every `subprocess.*` call MUST specify a bounded non-None `timeout=`, every multi-row storage `sa.select(...)` MUST call `.limit(...)`, and silent `contextlib.suppress(Exception|BaseException)` is forbidden. External HTTP/LLM/connector calls run with explicit timeouts, bounded retries/backoff, SSRF-enforcing transports, and idempotent crash recovery (`start == recover`).
- **Two Verification Zones:**

| Dimension | Zone A · Deterministic Core | Zone B · Non-Deterministic Frontier |
|---|---|---|
| **Subsystems** | Policy Engine, Pause, Inbox/Fencing, Timers, EventRouter, Ledger, `ActionGateway`, `ConnectorService`, `StateStore`, `RuntimeConfig`, `SecretStore`, Git Proxy `pre-receive`, `SandboxPolicy` | ACP harnesses (`acpx`), employee desks (`/repo/agents/<id>/`), operational judgment, Dreaming consolidation shifts, external service replies |
| **Correctness** | Identical inputs MUST yield identical outputs; any deviation is a defect. | Reasoning paths may vary; correctness is defined by authoritative DB, Git, and external post-conditions. |
| **Verification** | PR-blocking `$0` suites (`tests/`, `apps/client/`, offline `evals/`, `0%` flake tolerance). | Loop 1 deterministic `$0` twins on every PR; Loop 2 bounded async live-model `evals/` off the PR critical path. |

---

## 2. Python 3.14 Conventions & Mechanical Gates

### 2.1 Zero-Tolerance Ruff & Mypy Configuration (`pyproject.toml`)
- **Formatting & Linting (`ruff format --check` & `ruff check`):**
  - Core rule groups: `E`, `F`, `I`, `UP`, `B`, `SIM`, `TRY` (excluding `TRY003`), `RUF`, `T20`.
  - Function complexity ceilings: `C901 <= 10` (cyclomatic complexity), `PLR0912 <= 12` (branches), `PLR0915 <= 40` (statements), and `PLR0913 <= 8` in immediate Ruff config while the ratchet burns `PLR0913 <= 5` down to zero.
  - High-signal zero-tolerance rules enforced across `src/`, `external/`, `tests/`, `evals/`, and `scripts/`: `TID252` (no relative parent imports), `DTZ` (timezone-aware datetimes), `S102`/`S301`/`S307` (no `exec`/`pickle`/`eval`), `ERA001` (no commented-out code), `SLF001` (no private member access outside `tests/`), `G` & `LOG` (structured logging discipline), `ISC` (implicit string concat safety), `RSE` (clean exception raises), `TD` (structured TODOs), `D100`/`D2`/`D3`/`D4` (module docstrings and consistent docstring formatting via `[tool.ruff.lint.pydocstyle]`), `N` (naming conventions), `PIE`, `RET`, `C4`, `PERF`, `PLW` (including explicit `check=` on `subprocess.run`), and `PTH` (`pathlib.Path` over legacy `os.path`/`os.*` wrappers).
  - Scoped `per-file-ignores`: `src/sourdough/cli.py` and `src/sourdough/sdk/cli.py` permit `T20`; `tests/**/*.py` permits `PLR0913`, `PLR0915`, `SLF001`, `S101`; `evals/**/*.py` permits `S101`.
- **Strict Static Typing (`mypy --strict`):** Runs with `python_version = "3.14"`, `strict = true`, `warn_unreachable = true`, `disallow_any_generics = true`, `plugins = ["pydantic.mypy"]`, and `py.typed` across `src/`, `external/`, `tests/`, and `scripts/`.

### 2.2 Cohesion Without Blunt File LOC Caps
- **Retired Blunt LOC Caps:** File-level `700`/`450` LOC ceilings and `SCOPED_LOC_EXCEPTIONS` are retired. Arbitrary line caps pressure contributors into artificial wrapper splits that scatter one state machine across multiple shallow files.
- **What Replaces Them:** Function-level complexity ceilings (`C901 <= 10`, `PLR0912 <= 12`, `PLR0915 <= 40`, target `PLR0913 <= 5`), strict 3-tier DIP boundaries, and a mechanical **shallow-shard filename ban** rejecting `*_ops.py` and `*_inputs.py` under `src/sourdough/`.
- **Deliberately Omitted Ceremony:**
  - No static-memory/zero-allocation restrictions (Plane 1 is a bounded Python control plane, not a hard real-time kernel).
  - No multi-region distributed consensus across Plane 1 stores (`1 Instance = 1 Company` uses a single transactional `StateStore` with monotonic fencing tokens).
  - No heavyweight runtime DI containers (explicit Composition Root wiring + stdlib `entry_points` suffices).

### 2.3 AST Architecture Guard & Target-Branch-Monotonic Python Ratchet
`tests/unit/test_architecture.py` enforces both zero-tolerance AST invariants and a target-branch-monotonic quality ratchet (`tools/quality/python_ratchet.json`):

- **Zero-Tolerance AST Guards:** 3-tier DIP & acyclic `composition.py`, stdlib-only `sdk/`, secret-less & raw-net-free `external/`, zero `src/sourdough` imports in `evals/`, shallow-shard filename ban (`*_ops.py`, `*_inputs.py`), pure-core `print()` / wall-clock ban, `.role`-free policy modules (`company/governance/policy*.py`), wall-clock ban outside `Clock` across `company/` and `agent/`, `CoverageAccumulator` observation on bounded scorecard/intelligence queries, ban on default `completeness=True`, zero broad `contextlib.suppress(Exception|BaseException)`, mandatory non-None `timeout=` on `subprocess.*`, mandatory `.limit(...)` on multi-row `sa.select(...)`, zero bare `tempfile.mkdtemp(` in `tests/`, zero embedded historical requirement/decision tags in `src/`, `external/`, and `templates/founding/`, and repo-wide domain-neutrality token guards.
- **Target-Branch-Monotonic Python Ratchet (`tools/quality/python_ratchet.json`):**
  - Invokes `python -m ruff check --select S101,BLE001,ANN401,FBT,PLR0913 --config lint.pylint.max-args=5 --output-format json src external` directly (zero overlay config file) plus AST checks in `src/sourdough/company/` and `src/sourdough/agent/` for `domain_any_dict` (`dict[str, Any]` / `Mapping[str, Any]`) and `domain_raw_json` (`json.loads` / `json.dumps`).
  - Enforces three invariants on every run:
    1. **Zero Debt in Unlisted Files:** Any file not present in `tools/quality/python_ratchet.json` MUST have `0` violations across all ratchet rules.
    2. **Exact Working-Tree Parity & Checksum:** `actual > baseline` FAILS with remediation guidance; `actual < baseline` FAILS prompting the author to lower `tools/quality/python_ratchet.json` to lock in the improvement; `total_violations` MUST match the exact sum of per-file counts.
    3. **Target-Branch Monotonicity:** Compares the working `tools/quality/python_ratchet.json` against `git show <base>:tools/quality/python_ratchet.json` (`SOURDOUGH_RATCHET_BASE_REF` -> `BASE_SHA` -> `GITHUB_BASE_REF` -> `origin/main` / `main` -> `HEAD^1`, skipping branch fallbacks equal to `HEAD` when the ratchet matches `HEAD`, and skipping gracefully before the baseline exists on the target branch). Adding a new file, adding a new rule to a file, dropping a rule, or inflating any count FAILS.

### 2.4 Mechanical CI Gate Summary

| Gate | Tool | Enforced Scope |
|---|---|---|
| **0. Evergreen Doc Hygiene (Always-On)** | `.github/scripts/check_docs.py` | Runs unconditionally on every PR: zero broken Markdown links/anchors, zero banned chronological/scaffold/leak tokens, valid `Status: Proposed` RFC headers, and live AST parity on Core table & built-in action counts. |
| **1. Python Format, Lint & Complexity** | `ruff` | `ruff format --check` and `ruff check` with all zero-tolerance rules and complexity ceilings (`C901 <= 10`, `PLR0912 <= 12`, `PLR0915 <= 40`). |
| **2. Python Strict Static Typing** | `mypy --strict` + `pydantic.mypy` | Zero implicit `Any` on public boundaries, Pydantic v2 model signature checking, exhaustive `assert_never` checks, and `py.typed`. |
| **3. AST Architecture & Python Ratchet** | `tests/unit/test_architecture.py` | 3-tier DIP, shallow-shard filename ban, semantic AST invariants, and target-branch-monotonic `tools/quality/python_ratchet.json` enforcement. |
| **4. Contract-, Boundary- & Property Tests** | `pytest` + `hypothesis` | Offline `$0` unit & public-boundary flow suites (`tests/unit/`, `tests/flows/`), backend-agnostic Port & Connector contracts (`tests/contracts/`), and stateful `Hypothesis` property machines. |
| **5. Board Client Quality & Architecture** | `tsc`, Biome v2, Yogurt, `vitest` | Hardened TypeScript compilation, Biome v2 lint/format, Yogurt design-system compliance (`check:yogurt`), client boundary guard (`architecture.test.ts`), unit tests, and production bundle build. |

---

## 3. React 19 / TypeScript Conventions & Mechanical Gates

All Board Client code under `apps/client/src/` follows strict typing, single-toolchain linting, Yogurt design-system discipline, and architectural boundary checks:

- **Biome v2 Formatting & Linting (`apps/client/biome.json`):**
  - Enforces 2-space indentation, 100-column line width, automatic import organization, and `recommended` lint rules over `apps/client/src/**` (excluding generated `src/api/schema.d.ts`, `src/api/openapi.json`, and CSS).
  - Hard zero-tolerance rules include `noExplicitAny`, `noDefaultExport` (named exports only), `noEnum` (prefer string literal unions / `as const` objects), `useImportType`, `noDangerouslySetInnerHtml`, `useHookAtTopLevel`, `noComponentHookFactories`, `useJsxKeyInIterable`, `noStaticElementInteractions`, `noUnusedImports`, `noUnusedVariables`, `noUselessSwitchCase`, `useOptionalChain`, and `useTemplate`.
- **Hardened TypeScript (`apps/client/tsconfig.json`):**
  - Compiles with `strict`, `verbatimModuleSyntax`, `erasableSyntaxOnly`, `noImplicitReturns`, `noUnusedLocals`, `noUnusedParameters`, `noFallthroughCasesInSwitch`, and `isolatedModules`.
  - API types MUST be generated from `:8080` OpenAPI (`apps/client/src/api/schema.d.ts`) and consumed through typed `openapi-fetch` + TanStack Query hooks rather than hand-typed wire DTOs.
- **Yogurt Design-System Compliance (`npm --prefix apps/client run check:yogurt`):**
  - Views MUST compose `@openboa/yogurt` primitives and semantic tokens rather than inventing parallel button/badge/surface styling or raw hex color palettes.
- **Vitest Client Architecture Boundary & Ratchet Guard (`apps/client/src/__tests__/architecture.test.ts`):**
  - Mechanically enforces unidirectional client layer import boundaries (`workspaces/` & `pages/` -> `components/` -> `state/` -> `api/`, zero cross-workspace deep imports, zero `export default` or TypeScript `enum`), target-branch-monotonic frontend ratchet parity (`apps/client/.quality/frontend_ratchet.json`), and emits `HOW TO FIX:` remediation diagnostics pointing to `docs/engineering/standards.md`.

---

## 4. Local Pre-Flight (`scripts/verify.py`) & Remediation-Injecting Diagnostics

### 4.1 Single-Command Local Pre-Flight (`scripts/verify.py`)
Contributors and coding agents run one stdlib-only command before pushing:

```sh
# Fast pre-flight (~seconds): docs, Ruff format/lint, mypy --strict,
# Python architecture + ratchet guard, client typecheck (tsc + Biome)/Yogurt/architecture.test.ts
python scripts/verify.py --fast

# Full pre-flight (mirrors PR-blocking CI): fast gates + full pytest + full client tests + build
python scripts/verify.py --all
```

### 4.2 Remediation-Injecting Diagnostics
Every custom architecture guard (`tests/unit/test_architecture.py`), ratchet check (`tools/quality/python_ratchet.json`), and client boundary test (`apps/client/src/__tests__/architecture.test.ts`) MUST format failures with:

1. **Exact Location & Rule:** `<file>:<line>` (or `<file> [<rule>]`) and concise statement of the broken invariant;
2. **Actionable Fix (`HOW TO FIX:`):** Concrete structural repair instructions (never telling the author to suppress a rule or inflate a ratchet);
3. **Canonical Pointer:** Explicit reference to `docs/engineering/standards.md` so humans and automated agents share one source of truth.
