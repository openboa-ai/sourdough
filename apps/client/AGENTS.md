<!-- coding:typescript:managed:start -->
# TypeScript Coding Contract

*Language-Specific Coding Rules & Mechanically Verifiable Gates Derived from root `PRINCIPLES.md`*

> This contract is **project- and framework-agnostic**—reusable across any TypeScript repository (services, libraries, CLIs, or web applications). Concrete compiler and linter flags live authoritatively in each repository's `tsconfig.json`, linter config, and AST fitness tests—never duplicated line-by-line in prose.

---

## 1. Zero Escape Hatches & Schema-Driven Types *(Principles 1, 2)*

- **Maximum Compiler Strictness:** Configure `tsconfig.json` for full strict type safety—covering checked indexed access, exact optional properties, explicit type-only imports, erasable runtime syntax, and explicit method overrides—keeping exact compiler options solely in `tsconfig.json`.
- **No Unsound Shortcuts:** Forbid `any`, non-`const` type assertions (`as Type` / `<Type>expr`), non-null assertions (`!`) in production code, and untyped `Record<string, unknown>` bags. Parse untrusted external data once at the boundary via schema validators or explicit type guards.
- **Plain Unions & Named Exports:** Use `as const` objects and discriminated string literal unions instead of `enum`. Use named exports exclusively (enforced in the linter config) so symbols never drift across multi-file or multi-agent edits. Derive wire/API types directly from canonical schema generators rather than maintaining hand-written shadow DTOs.

---

## 2. Acyclic Layers, Pure Logic & Isolated I/O *(Principles 1, 3)*

- **Unidirectional Dependency Graph:** Enforce acyclic, unidirectional package and layer boundaries mechanically via AST fitness tests, preventing cross-domain deep imports and circular module graphs.
- **Transport & Side-Effect Isolation:** Centralize network transport (`fetch`), storage, and host/environment access inside dedicated boundary modules—never scattered ad-hoc across domain or presentation code. Keep domain calculations and state transitions pure, deterministic, and testable without I/O mocks.

---

## 3. Explicit Async Safety, Bounds & Honest States *(Principles 4, 5, 7)*

- **Zero Floating Promises:** Every async call MUST be awaited, returned, or explicitly handled—never silently dropping unhandled rejections.
- **Explicit Bounds & Honest Missing Values:** Bound retries, buffers, and stream frames explicitly; render or propagate unavailable, partial, or unknown states honestly (`null` / explicit status discriminants)—never coercing missing values to synthetic `0` or swallowing errors in empty `catch` blocks. Log once at the owning boundary.
- **Exact Money Math:** Represent monetary values as exact integer minor/micro units or exact decimal strings—never IEEE-754 floating-point arithmetic.

---

## 4. When Building UI Components *(Optional UI Layer Rules)*

Repositories shipping interactive web UIs apply four additional structural guardrails:
- **Derive During Render, Isolate Effects:** Never use `useEffect` for derived state or ad-hoc data fetching; compute derived values purely during render, use dedicated async query/state layers for server data, and confine genuine DOM/browser synchronization effects strictly to dedicated bridge hooks—never scattered inside presentation views.
- **Centralized Routing & Design System:** Route strictly through the typed router module (forbidding ad-hoc `history.pushState`, `location.hash`, or raw `popstate` listeners outside the router). Express visuals through the project's single design system and stylesheets—forbidding arbitrary inline JSX `style={{ ... }}` objects (permitting only dynamic `--*` CSS custom properties).
- **Security & Accessibility by Default:** Forbid raw HTML injection (`dangerouslySetInnerHTML`) and enforce semantic accessibility (`a11y`) rules as build-blocking errors.

---

## 5. Mechanized Verification & Rejected Bureaucracy *(Principles 6, 7, 8)*

Every TypeScript repository enforces this contract through one automated local/CI command combining:
1. **Strict Type Check + Fast Lint/Format (`tsconfig.json`, linter config):** Zero warnings/errors, bounded cognitive complexity, exhaustive hook/switch checks, async safety, and accessibility enforcement—with exact rules and thresholds defined solely in executable config files.
2. **Executable AST Architecture Fitness Suite (`architecture.test.ts`):** Enforces unidirectional import DAG, isolated transport/routing/effects, zero escape hatches, and zero permanent lint-debt ratchets. Every violation MUST emit a self-teaching diagnostic:
   `<file>:<line>: [Principle #N] <exact violation> -> HOW TO FIX: <concrete structural repair>`
3. **Public-Boundary Tests:** Verify real routing, state isolation, resilience, accessibility, and domain behavior across public boundaries—never coupling tests to private helper internals.

**Deliberately Rejected Bureaucracy:** Refuse arbitrary per-file line quotas, mandatory class/OOP wrappers around plain functions or data records, and permanent lint-debt ratchet files.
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
