# Contributing & Spec-First Wiki Workflow

This page defines how changes move from proposal to merged truth while preserving **strict 1:1 parity** across documentation, code, and tests.

---

## 1. Evergreen Wiki Lifecycle (No Timeline Clutter)

Sourdough's `docs/` tree is a **living product and engineering wiki**, never a chronological build log:

1. **Every fact has one canonical owner.** Schema tables, built-in actions, HTTP routes, error codes, and architectural invariants are defined in one wiki page and linked elsewhere.
2. **Propose before coding (`docs/engineering/rfcs/`).** Any non-trivial change (architecture, schema, contract, policy, API, or multi-module refactor) begins with a scoped RFC in `docs/engineering/rfcs/<topic>.md` marked `Status: Proposed`.
3. **Fold and delete on merge.** In the exact pull request that lands the implementation and verification tests:
   - Fold the final accepted contracts directly into the owning evergreen wiki pages (`docs/product/`, `capabilities/`, `platform/`, `extend/`, `security/`, `reference/`, `engineering/`).
   - Add or update a topic decision under `docs/engineering/decisions/` only when the choice changes shared state, public compatibility, security guarantees, or cross-subsystem boundaries.
   - **Delete** the completed `docs/engineering/rfcs/<topic>.md` file so merged RFCs never accumulate on `main`.
4. **Never leak build timelines into names.** Do not name modules, functions, dataclasses, test files, or headings after waves, phases, slices, tracks, or PR numbers.

---

## 2. Normative Authoring & Review Rules

- **Language:** Write all repository documentation, code, comments, and commit messages in clear English using RFC 2119 keywords (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) where specifying contracts.
- **Reasoning Chain:** Every substantial design section should make clear: **Purpose -> Guarantees & Invariants -> Design Choices & Trade-offs -> Behavioral Contracts (normal, denied, failure, recovery) -> Verification Oracle**.
- **Independent Review Lenses:** Before merging consequential changes (authority, secrets, isolation, storage transactions, ledger accounting, external effects), verify across five lenses:
  1. *Truth & Ownership* (single authoritative owner, no dual-master drift);
  2. *Depth & Entanglement* (cohesive modules, clean DIP seams, no shallow pass-through wrappers);
  3. *Trust & Control Loop* (edge parsing, fail-closed enforcement, no cosmetic checks);
  4. *Failure, Bounds & Recovery* (explicit upper bounds, blast-radius containment, `start == recover`);
  5. *Independent Verification* (real boundary tests covering normal, denied, concurrency, and failure paths).

---

## 3. Unconditional CI Verification

Every pull request—including docs-only pull requests—runs `.github/scripts/check_docs.py` inside the always-on `naming` job in `.github/workflows/repository.yml`:

- Verifies zero broken internal Markdown links or heading anchors across `README.md`, `AGENTS.md`, `CONTRIBUTING.md`, `apps/*/README.md`, and `docs/**`.
- Blocks prohibited timeline/scaffold tokens and uncleaned draft markers.
- Verifies that every file in `docs/engineering/rfcs/` (except `README.md`) is explicitly `Status: Proposed`.
- Cross-checks documented Core table count (`19`) and built-in action count (`28`) against live `src/sourdough/` AST definitions so canonical reference pages never drift from code.
