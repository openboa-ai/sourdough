<!-- coding:rust:managed:start -->
# Rust Coding Contract

*Language-Specific Coding Rules & Mechanically Verifiable Gates Derived from root `PRINCIPLES.md`*

> This contract is **project- and framework-agnostic**—reusable across any Rust 2024 library, service, CLI, or multi-crate workspace. Concrete compiler, Clippy, and formatter options live authoritatively in each repository's workspace `Cargo.toml` (`[workspace.lints]`), `clippy.toml`, and `rustfmt.toml` (seeded from `templates/coding/rust-*`) plus any domain-specific structural tests owned by that repository.

---

## 1. Ownership, Type-State & Zero Crash Shortcuts *(Principles 1, 2, 5)*

- **Make Illegal States Unrepresentable:** Encode domain invariants into newtypes, validated wrappers, `NonZero*` types, and exhaustive `enum` state machines. Parse untrusted external input once at the trust boundary (`#[serde(deny_unknown_fields)]` or explicit schema decoders) into invariant-carrying domain types; accept borrowed views (`&str`, `&[T]`, `impl AsRef<Path>`) at API seams instead of forcing caller allocations or `.clone()` to satisfy the borrow checker.
- **Zero Panic Shortcuts in Production:** Forbid `.unwrap()`, `.expect()`, `panic!()`, `todo!()`, `unimplemented!()`, `unreachable!()`, `std::process::exit`, and unchecked indexing (`slice[i]`) in production code (`unwrap_used`, `expect_used`, `panic`, `indexing_slicing`, `exit`). Return typed `Result<T, E>` (structured error enums in libraries, contextual chains at application boundaries) and handle fallible lookups via `.get()` or exhaustive pattern matching.
- **Zero Unsafe Escape Hatches by Default:** Enforce `unsafe_code = "forbid"` across workspace crates. Any crate genuinely requiring FFI or measured low-level memory primitives MUST isolate `unsafe` in a dedicated leaf crate with its own `[lints]` table (not `workspace = true`), setting `unsafe_code = "deny"`, `undocumented_unsafe_blocks = "deny"`, a `// SAFETY:` invariant proof on every block, and `miri` verification.

---

## 2. Acyclic Crate Graph, Pure Cores & Isolated Side Effects *(Principles 1, 3)*

- **Compile-Time Acyclic Workspace DAG:** Separate pure domain logic, state transitions, and deterministic calculations into `std`-minimal / zero-I/O library crates with zero network, filesystem, process, or wall-clock dependencies—letting Cargo enforce unidirectional layers at compile time. Keep binary and adapter shells thin, injecting clocks, RNG seeds, storage, and transport behind narrow traits.
- **Zero Mutable Global Singletons:** Forbid `static mut` and mutable ambient global service state (`OnceLock`/`LazyLock` wrapping mutable registries or clients) in production crates; wire state and configuration explicitly at the composition root. Prefer `module.rs` + `module/` over legacy `mod.rs` layouts.

---

## 3. Focused Functions, Exact Arithmetic & Explicit Bounds *(Principles 1, 4, 5)*

- **Focused Functions & Cohesive Modules:** Keep functions readable and cohesive, enforcing cognitive complexity authoritatively in `clippy.toml` (`cognitive-complexity-threshold`) rather than arbitrary argument-count or line-count ceilings (`too_many_arguments = "allow"`, `too_many_lines = "allow"`). Decompose multi-concern modules along real domain seams rather than slicing deep modules into shallow pass-through wrappers.
- **Exact Arithmetic & Checked Conversions:** Never use IEEE-754 `f32`/`f64` for money, prices, balances, or exact quantities—use checked integer minor/sub-units (`i64`/`i128` with `checked_*` / `saturating_*`) or exact fixed-point decimals (`rust_decimal`). Forbid lossy integer `as` casts and raw float equality (`cast_possible_truncation`, `cast_sign_loss`, `cast_possible_wrap`, `float_cmp`)—use `TryFrom`/`TryInto` for integer conversions, explicit `#[expect(clippy::cast_precision_loss, reason = "...")]` for intentional non-financial float metrics, and `overflow-checks = true` in release profiles where financial or safety-critical.
- **Bounded Resources, Async Hygiene & Honest Errors:** Enforce explicit upper bounds on every queue, channel (`mpsc::channel(cap)`, never unbounded), buffer, batch, retry, and external timeout. Never hold a `std::sync::Mutex` guard across `.await` (`await_holding_lock`, enforced by `clippy::all = "deny"`) or run blocking I/O on async executor threads; keep async transitions cancellation-safe. Never silently discard fallible results (`let_underscore_must_use`) or coerce missing values to synthetic `0` (`unwrap_or_default` hiding absence).

---

## 4. Structured Telemetry, Rustdoc & Zero Suppression Escape Hatches *(Principles 6, 7)*

- **Structured Telemetry & Public Rustdoc:** Forbid `println!`/`eprintln!`/`dbg!` in production crates (`print_stdout`, `print_stderr`, `dbg_macro`)—emit structured `tracing` events at owning boundaries without logging raw tokens or secrets, and route CLI output through injected `std::io::Write` handles (`stdout().lock()`) for testability. Enable `#![warn(missing_docs)]` in library crate roots (`src/lib.rs`) to document public modules, traits, types, errors, and invariants (`# Errors`, `# Panics`), verified cleanly under `RUSTDOCFLAGS="-D warnings"`.
- **Zero Blanket Suppression Escape Hatches:** Fix root typing, lifetime, and lint defects directly; forbid outer `#[allow(...)]` (`allow_attributes`) and inner `#![allow(...)]` (enforced by structural fitness tests) in production sources. When a narrowly scoped exception is genuinely unavoidable, use compiler-verified `#[expect(lint, reason = "...")]` (`allow_attributes_without_reason`) so stale suppressions fail the build automatically.

---

## 5. Three Borrow-First Verification Layers *(Principles 6, 7, 8)*

Every Rust repository enforces this contract through one automated local/CI command combining:
1. **Format, Strict Clippy, Rustdoc & Lockfile SCA (`Cargo.toml`, `clippy.toml`, `rustfmt.toml`):** `cargo fmt --all -- --check`, `cargo clippy --workspace --all-targets --all-features --locked -- -D warnings`, `RUSTDOCFLAGS="-D warnings" cargo doc --workspace --no-deps --all-features --locked`, and `osv-scanner` (plus optional `cargo deny check`) against committed `Cargo.lock`.
2. **Crate-DAG & Structural Fitness Checks:** Compile-time Cargo workspace boundary isolation plus structural tests verifying zero I/O or wall-clock dependencies in pure core crates, zero unauthorized `#[allow(...)]` or `#![allow(...)]` suppressions, and exact numeric contracts.
3. **Public-Boundary, Property & Fault-Recovery Suites (`cargo test` / `cargo nextest`, `proptest`, Tier-3 `cargo-mutants` & `miri`):** Verify normal, denied, overflow, concurrent, failure, and `start == recover` paths across public crate seams—with `>= 1` executed test and `0` ignored tests in required suites.
<!-- coding:rust:managed:end -->
