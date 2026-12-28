<!-- coding:swift:managed:start -->
# Swift Coding Contract

*Language-Specific Coding Rules & Mechanically Verifiable Gates Derived from root `PRINCIPLES.md`*

> This contract is **project- and platform-agnostic**—reusable across any Swift 6+ package, CLI, server, or Apple platform application. Concrete formatter and linter options live authoritatively in each repository's `.swiftformat`, `.swiftlint.yml`, and package manifest (seeded from `templates/coding/swift-swiftlint.yml`).

---

## 1. Strict Concurrency, Value Types & Zero Crash Shortcuts *(Principles 1, 2, 5)*

- **Swift 6 Strict Concurrency:** Enable strict concurrency checking (`-strict-concurrency=complete` / Swift 6 language mode). Mark cross-isolation models `Sendable`, isolate UI state strictly on `@MainActor`, and use structured concurrency (`Task`, `.task`, actors, `AsyncStream`)—never raw `DispatchQueue.main.asyncAfter` timers or unguarded mutable shared state.
- **Zero Force Unwraps or Crash Shortcuts:** Forbid force-unwrapping (`!`), force-casting (`as!`), force-trying (`try!`), and implicitly unwrapped optionals (`Type!`) in production sources. Model invalid or absent states explicitly with optionals, `Result`, or typed `Error` enums.
- **Value Semantics & Protocol Seams:** Prefer immutable `struct` and `enum` models over class inheritance; inject clocks, storage, and transport boundaries behind narrow `Sendable` protocols. Represent monetary and precise quantities using exact integer minor units or `Decimal`—never `Double`/`Float`.

---

## 2. Acyclic Package Layers & Isolated Side Effects *(Principles 1, 3)*

- **Pure Core Package Boundary:** Keep domain rules, state reducers, and deterministic calculations inside pure Swift packages with zero `UIKit`, `AppKit`, `SwiftUI`, or host I/O imports. Keep UI shells thin and declarative.
- **Zero Singletons & Hidden Globals:** Avoid mutable global/static service singletons; wire dependencies explicitly at the application composition root.

---

## 3. Focused Functions, Cohesive Modules & Clean Telemetry *(Principles 4, 6, 7)*

- **Focused Functions & Cohesive Modules:** Keep functions concise and modules cohesive, enforcing complexity limits authoritatively in `.swiftlint.yml` (`cyclomatic_complexity`, `function_body_length`) rather than hardcoding numeric thresholds or per-file line ceilings in prose. Decompose multi-concern files along real domain seams rather than creating shallow pass-through files.
- **Structured Logging & Honest Errors:** Forbid `print()` in production code—use structured `OSLog` / `Logger` with explicit privacy annotations (never log raw tokens or secrets). Never swallow errors in empty `catch {}` blocks or coerce missing values to synthetic `0`.
- **Zero Suppression Escape Hatches:** Fix root typing, concurrency, and lint defects directly; forbid inline `swiftlint:disable` comments in production sources.

---

## 4. Three Wired Verification Layers *(Principles 6, 7, 8)*

Every Swift repository enforces this contract through one automated local/CI command combining:
1. **Format, Lint & Strict Build (`swiftformat`, `.swiftlint.yml`):** Zero warnings (`swiftlint --strict`), Swift 6 strict concurrency build, and clean formatting.
2. **Structural & Layer Boundary Checks:** Enforce pure-core import isolation, zero `print()`, and zero `swiftlint:disable` suppressions.
3. **Public-Boundary & Runtime Verification:** Deterministic `swift test` / Swift Testing suites across normal, denied, concurrent, and recovery paths (plus simulator/device runtime verification when shipping UI).
<!-- coding:swift:managed:end -->
