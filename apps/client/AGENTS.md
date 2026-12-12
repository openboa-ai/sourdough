<!-- coding:typescript:managed:start -->
# TypeScript Coding Contract

*Language-Specific Coding Rules & Mechanically Verifiable Gates Derived from root `PRINCIPLES.md`*

> This contract is **project- and framework-agnostic**—reusable across any TypeScript repository (services, libraries, CLIs, or web applications). Concrete compiler and linter options live authoritatively in each repository's `tsconfig.json` and `biome.json` (seeded from `templates/coding/typescript-tsconfig.json` and `typescript-biome.json`) plus any domain-specific structural tests owned by that repository.

---

## 1. Zero Escape Hatches & Schema-Driven Types *(Principles 1, 2)*

- **Maximum Compiler Strictness:** Configure `tsconfig.json` for full strict type safety (`strict`, `noUncheckedIndexedAccess`, `exactOptionalPropertyTypes`, `verbatimModuleSyntax`, `erasableSyntaxOnly`, `noImplicitOverride`, `noImplicitReturns`, `noUnusedLocals`, `noUnusedParameters`, `noFallthroughCasesInSwitch`).
- **No Unsound Shortcuts:** Forbid `any`, non-`const` type assertions (`as Type` / `<Type>expr`), non-null assertions (`!`) in production code, `namespace`, and untyped `Record<string, unknown>` bags. Parse untrusted external data once at the trust boundary via schema validators or explicit type guards.
- **Plain Unions, Readonly Data & Named Exports:** Prefer `interface` for object contracts and `type` for unions; ban TypeScript `enum` (use `as const` objects and string literal unions for zero runtime codegen). Mark domain data `readonly` by default and use named exports exclusively in `src/` (`noDefaultExport`) so symbols never drift across multi-file edits. Derive wire/API types directly from canonical schema generators rather than maintaining hand-written shadow DTOs.

---

## 2. Focused Functions, Cohesive Modules & Clean Semantics *(Principles 1, 3, 6)*

- **Focused Functions & Cohesive Modules:** Keep functions readable and bounded (`noExcessiveCognitiveComplexity <= 15`). Keep production modules cohesive and bounded (`<= 550` LOC tripwire in `src/`); decompose multi-concern files along real feature seams, or—if one cohesive deep module genuinely requires more—record a scoped rationale in `DEEP_MODULE_EXCEPTIONS` (never slice into shallow pass-through barrels).
- **Safe Idiomatic TypeScript:** Default to `const` (never `var`), strict equality (`===` / `!==`), explicit block braces, immutable array transforms (`.toSorted()` / `.toReversed()`), explicit `import type` / `export type`, and JSDoc on exported hooks/contracts explaining intent and invariants without duplicating TypeScript types.
- **Zero Suppression Escape Hatches:** Fix root typing and lint defects directly; forbid inline `@ts-ignore`, `@ts-expect-error`, `@ts-nocheck`, `biome-ignore`, and `eslint-disable` suppressions in production code.

---

## 3. Acyclic Feature Slices, Pure Logic & Isolated I/O *(Principles 1, 3)*

- **Unidirectional Dependency Graph:** Enforce acyclic, unidirectional package and feature-slice boundaries (`app/` -> `features/*` -> `shared/` -> `api/`), forbidding cross-feature deep imports and circular module graphs via automated structural tests.
- **Transport & Side-Effect Isolation:** Centralize network transport (`fetch`), storage, and host/environment access inside dedicated boundary modules—never scattered ad-hoc across domain or presentation code. Keep domain calculations and state transitions pure, deterministic, and testable without network mocks.

---

## 4. Explicit Async Safety, Bounds & Honest States *(Principles 4, 5, 7)*

- **Zero Floating or Misused Promises:** Every async call MUST be awaited, returned, or explicitly handled (`noFloatingPromises`, `noMisusedPromises`)—never silently dropping unhandled rejections or passing Promises into boolean conditions.
- **Structured Errors, Bounds & Honest Missing Values:** Always `throw new Error(...)` (or a typed domain error subclass)—never throw strings or plain objects, and never leave empty `catch {}` blocks. Bound retries, buffers, and stream frames explicitly; represent unavailable, partial, or unknown states honestly (`null` / explicit status discriminants)—never coercing missing values to synthetic `0`. Log once at the owning boundary (zero stray `console.log` in production code).
- **Exact Money Math:** Represent monetary values as exact integer minor/micro units or exact decimal strings—never IEEE-754 floating-point arithmetic.

---

## 5. When Building UI Components *(Optional UI Layer Rules)*

Repositories shipping interactive web UIs enforce four additional structural guardrails:
- **Pure Render & Disciplined Effects:** Use function components with pure renders, exhaustive hook dependencies, and stable non-index list keys. Compute derived state during render and use dedicated server-state query layers—reserve `useEffect` strictly for external system synchronization (subscriptions, DOM APIs), never scattered inside presentation views.
- **Centralized Routing & Design System:** Route strictly through the typed router module (forbidding ad-hoc `history.pushState`, `location.hash`, or raw `popstate` listeners outside the router). Express visuals through the project's single design system and stylesheets—forbidding arbitrary inline JSX `style={{ ... }}` objects (permitting only dynamic `--*` CSS custom properties).
- **Security, Fault Containment & Accessibility by Default:** Forbid raw HTML injection (`dangerouslySetInnerHTML`), enforce `rel="noopener noreferrer"` on `target="_blank"`, wrap top-level routes and untrusted widget hosts in Error Boundaries, and enforce semantic WCAG accessibility (`a11y`) rules as build-blocking errors.

---

## 6. Three Wired Verification Layers *(Principles 6, 7, 8)*

Every TypeScript repository enforces this contract through one automated local/CI command combining:
1. **Strict Type Check, Fast Lint/Format & Dead-Code/SCA Floor (`tsconfig.json`, `biome.json`):** `tsc --noEmit` + `biome check` (zero warnings/errors, type-aware async safety, `noSkippedTests`/`noFocusedTests`, bounded cognitive complexity, WCAG `a11y`) + `knip` (dead files/exports/deps) + `osv-scanner` (lockfile CVEs).
2. **Self-Teaching Structural Fitness Suite (`architecture.test.ts`):** Enforces cohesive module tripwire (`DEEP_MODULE_EXCEPTIONS`), unidirectional feature-slice DAG, isolated transport/routing/styles, and zero escape hatches—emitting `<file>:<line>: [Principle #N] <violation> -> HOW TO FIX: <repair>`.
3. **Public-Boundary & Visual Verification Suites:** Verify real routing, state isolation, resilience, and accessibility across public boundaries (plus live browser rendering/console verification when shipping UI and Tier-3 `Stryker` mutation testing on critical cores).
<!-- coding:typescript:managed:end -->

---

## Scoped Verification (This Repository)

This contract applies to all TypeScript and React code under `apps/client/`. See [PRINCIPLES.md](../../PRINCIPLES.md), [Web Client README](README.md), and [Verification & Engineering Workflow](../../docs/reference/verification.md) for repository bindings.

```sh
npm --prefix apps/client run typecheck
npm --prefix apps/client run check:yogurt
npm --prefix apps/client test -- architecture.test.ts
npm --prefix apps/client test
```
