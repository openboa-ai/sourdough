# RFC 09: End-to-End Code Quality Foundation & Atomic-Floor Burn-Down

- **Status:** Proposed
- **Target Schema Impact:** **0 new Core tables** (zero database schema changes).
- **Owning Wiki Pages (on closeout):** [Engineering Standards](../standards.md), [Package Topology](../package-topology.md), [Testing & Evals](../testing-and-evals.md).

---

## 1. Purpose & Problem Statement

Sourdough already enforces strict 3-tier DIP, `mypy --strict`, and deterministic black-box evals, but four structural quality gaps remain across the Python control plane and the React 19 / TypeScript Board Client:

1. **Blunt File LOC Caps Instead of Cohesion Gates:** File-level `700`/`450` LOC ceilings encourage artificial pass-through splits (`*_ops.py`, `*_inputs.py`) while missing real defect classes such as runtime `assert` (`S101`), blind `except Exception` (`BLE001`), positional boolean flags (`FBT`), oversized parameter lists (`PLR0913 > 5`), and untyped `dict[str, Any]` / raw JSON parsing inside domain modules.
2. **Missing Immediate Zero-Tolerance Python Lint & Pydantic Typing:** High-signal Ruff rules (`TID252`, `DTZ`, `S102`/`S301`/`S307`, `ERA001`, `SLF001`, `G`, `LOG`, `ISC`, `RSE`, `TD`, `D100`/`D2`/`D3`/`D4`, `N`, `PIE`, `RET`, `C4`, `PERF`, `PLW`, `PTH`), tighter `PLR0915 <= 40`, and `pydantic.mypy` are not yet enforced in `pyproject.toml`.
3. **Unenforced Board Client Linting, Transport & Routing Boundaries:** `apps/client/` lacks a unified Biome v2 linter/formatter, hardened TypeScript flags, a Vitest architecture boundary guard, a consolidated `openapi-fetch` + TanStack Query transport layer, and type-safe `@tanstack/react-router` navigation.
4. **Fragmented Pre-Flight Verification:** Contributors and coding agents must invoke multiple Python and Node commands manually instead of one fast local pre-flight entrypoint (`scripts/verify.py`) backed by remediation-injecting `HOW TO FIX:` diagnostics.

---

## 2. Four-PR Atomic-Floor Burn-Down Plan

Rather than introducing parallel config overlays or multi-page standards prose, Sourdough executes a compact, strictly monotonic 4-PR burn-down:

| PR | Scope | Mechanical End-State |
|---|---|---|
| **PR 1 · Foundation & Immediate Gates** | Upgrade `docs/engineering/standards.md` as single source of truth; enable immediate zero-tolerance Ruff rules, `PLR0915 <= 40`, and `pydantic.mypy` in `pyproject.toml`; retire blunt 700/450 LOC caps and ban `*_ops.py`/`*_inputs.py` shallow shards; seed target-branch-monotonic `tools/quality/python_ratchet.json`; add stdlib `scripts/verify.py` (`--fast` / `--all`); add client Biome v2, hardened `tsconfig.json`, and Vitest architecture guard; wire CI parity. | Zero new debt enters Python or TypeScript; every architecture and ratchet failure injects `HOW TO FIX:` pointing to `docs/engineering/standards.md`; target-branch monotonicity blocks any ratchet inflation. |
| **PR 2 · Python Debt to Zero** | Burn every entry in `tools/quality/python_ratchet.json` (`S101`, `BLE001`, `ANN401`, `FBT001..003`, `PLR0913 <= 5`, `domain_any_dict`, `domain_raw_json`) down to `0` across `src/` and `external/`. | Promote `S101`, `BLE001`, `ANN401`, `FBT`, and `max-args = 5` directly into `[tool.ruff.lint]` in `pyproject.toml`; enforce `domain_any_dict` and `domain_raw_json` at zero tolerance in `tests/unit/test_architecture.py`; delete `tools/quality/python_ratchet.json`. |
| **PR 3 · Frontend Transport, `@tanstack/react-router` & Query Spine** | Consolidate all Board Client HTTP/SSE access onto generated `openapi-fetch` + TanStack Query hooks (zero raw `fetch()` in views); adopt `@tanstack/react-router` with typed route trees and search-param schemas; split monolithic state hooks cleanly by resource domain. | Client Vitest architecture guard enforces zero direct `fetch()` in view components and zero ad-hoc window/hash routing outside the router spine. |
| **PR 4 · Frontend Views, Strict TS, A11y, Yogurt Styling & RFC Closeout** | Enable `noUncheckedIndexedAccess` and `exactOptionalPropertyTypes` in `apps/client/tsconfig.json`; promote remaining Biome a11y, hook, and complexity rules (`useKeyWithClickEvents`, `useSemanticElements`, `useAriaPropsSupportedByRole`, `useExhaustiveDependencies`, `noArrayIndexKey`, `noNonNullAssertion`, `noExcessiveCognitiveComplexity`) to `error`; complete Yogurt primitive/token alignment across all views; fold final accepted rules into `docs/engineering/standards.md` and delete this RFC. | Full Python and React/TypeScript zero-tolerance gates green with zero ratchet files remaining and this RFC deleted on merge. |

---

## 3. Target Contracts & Acceptance Oracles

1. **PR 1 Acceptance Oracle:**
   - `ruff format --check`, `ruff check`, and `mypy --strict` (with `pydantic.mypy`) exit `0` across `src/`, `external/`, `tests/`, `evals/`, and `scripts/`.
   - `pytest -q tests/unit/test_architecture.py` passes, including self-tests proving: (a) `*_ops.py`/`*_inputs.py` and new `BLE001`/`S101`/`domain_any_dict` violations fail with `HOW TO FIX:`, (b) tightening below baseline prompts lowering `tools/quality/python_ratchet.json`, and (c) inflating counts or adding files/rules vs. the target branch fails closed.
   - `apps/client/` passes `typecheck`, Biome v2 lint, `check:yogurt`, `architecture.test.ts`, full Vitest suite, and `vite build`.
   - `python3 -I .github/scripts/check_docs.py` exits `0`.
2. **PR 2 Acceptance Oracle:**
   - `tools/quality/python_ratchet.json` is deleted after reaching `total_violations == 0`; `S101`, `BLE001`, `ANN401`, `FBT`, and `PLR0913` (`max-args = 5`) pass at zero tolerance in `pyproject.toml`; `domain_any_dict` and `domain_raw_json` fail closed at zero tolerance in `test_architecture.py`; all unit, contract, flow, and offline eval suites stay green.
3. **PR 3 Acceptance Oracle:**
   - All `:8080` client mutations and queries run through generated OpenAPI `openapi-fetch` + TanStack Query hooks; all client navigation uses typed `@tanstack/react-router` routes; `apps/client/src/__tests__/architecture.test.ts` fails closed on raw `fetch()` in views or ad-hoc routing regressions.
4. **PR 4 Acceptance Oracle:**
   - `apps/client/tsconfig.json` compiles cleanly with `noUncheckedIndexedAccess` and `exactOptionalPropertyTypes`; all Biome a11y, hook, and complexity rules pass at `error` severity; `apps/client/.quality/frontend_ratchet.json` burns down to `0` and is deleted; `check:yogurt`, full tests, and build pass; `docs/engineering/standards.md` reflects the final zero-ratchet state and `docs/engineering/rfcs/09-code-quality-standards.md` is deleted.
