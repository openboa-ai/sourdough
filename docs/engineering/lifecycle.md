# Engineering Delivery Lifecycle

Document Class: **Normative Process Contract** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../SPEC.md) · [Code & Agentic SDLC Standards](code-standards.md) · [Design Conventions](../conventions.md) · [Documentation Index](../README.md)

This document defines the mandatory specification, implementation, verification, and release controls for Sourdough engineering changes. These controls govern software delivery; routine autonomous company operations and bounded autonomous shifts execute unattended without engineering sign-off.

---

## 1. Stage-Gated Delivery Controls

Every substantive engineering change MUST progress through explicit, evidence-linked stages:

| Stage | Normative Requirement | Required Artifact & Accountability |
|---|---|---|
| **1. Intent & Boundary Definition** | Inspect the full owning documentation hierarchy ([intent.md](../intent.md), [SPEC.md](../SPEC.md), and domain specs) to capture organizational objective, systemic root causes, affected actors/planes, authority and data boundaries, excluded scope, and falsifiable acceptance criteria. | Reviewed update to [intent.md](../intent.md) or owning specification with explicit disposition recorded prior to dependent code edits. |
| **2. Specification & ADR Review** | Document structural interface contracts, RFC 2119 invariants, ADR rationale (`Objective` -> `Forces & Rejected Alternatives` -> `Decision` -> `Consequences & Trade-Offs`), failure/recovery semantics, and independent acceptance oracles—resolving failure classes at their architectural boundary rather than patching edge-case symptoms. | Accepted `spec.md` linked to its owning requirements (`REQ-*`) and master-doc synchronization map. Boundary regressions MUST return to specification review before implementation. |
| **3. Scoped Implementation Planning** | Define entry points, package dependency compliance ([Implementation Architecture §2](implementation-architecture.md#2-package-dependency--boundary-enforcement)), migration/compatibility handling, verification stubs, and rollback path. | Reviewed implementation plan mapped to exact repository paths, master docs to synchronize, and verification targets. |
| **4. Isolated Implementation & 1:1 Doc–Code Parity** | Execute changes in an isolated worktree without polluting unrelated work. Every PR changing architecture, schemas, contracts, or behavior MUST synchronize the change spec, affected canonical master docs, implementation code, and tests in the same merge so docs never drift ahead of or behind `main`. Any dependency change MUST regenerate hash-pinned `requirements-dev.lock` and keep optional SDK imports lazy. | Clean topic branch conforming to repository naming, hygiene (`ruff`, `gitleaks`, `actionlint`), 1:1 doc–code–test parity, and hash-verified lockfile checks. |
| **5. Boundary-First Deterministic & Live Verification** | Execute offline contract, invariant, and public-boundary flow tests (`$0` CI via `tests/contracts/`, `tests/flows/`, `tests/unit/test_architecture.py`) covering normal, denied, concurrency, and crash-recovery branches rather than brittle micro-unit tests of private helpers (`ADR-29`). Run live sandbox or model-backed canaries separately under explicit test cost ceilings. | Recorded candidate SHA, exact commands, expected vs. observed outcomes, and explicit disclosure of any unrun verification tiers. |
| **6. Independent Change Review & Release** | Verify required CI gates and independent fresh-context review—mandatory for authority, secret custody, sandbox isolation, financial accounting, and release packaging changes. | Merged PR with exact verified head SHA, rollback target, and observed post-deployment signal. |
| **7. Post-Delivery Observation & Incident Feedback** | Compare operational telemetry against expected invariants. On breach, contain the affected scope, retain authoritative evidence, add a regression test, and amend the owning specification if boundaries changed. | Incident record linking root cause, containment, regression coverage, and corrective change. |

---

## 2. Evidence & Non-Substitution Rules

1. **Approval Is Not Execution:** Accepting a specification, merging a branch, or passing a build MUST NOT be reported as operational qualification.
2. **Authoritative Oracles Only:** Acceptance claims MUST rely on authoritative records (`StateStore`, `RepoStore` commit lineage, kernel/sandbox exit observations, or independent external service receipts)—never solely on model transcripts, exit code `0`, or rendered client UI.
3. **Deterministic vs. Real-Runtime Separation:** Offline test doubles (`tests/fakes/`) verify structural and protocol invariants at `$0` CI cost. They MUST NOT be represented as live sandbox isolation or live model qualification.
4. **Git History as Immutable Provenance:** Repository Git history preserves all superseded pre-zero-base specifications and revisions immutably without retaining dead or contradictory specs in the active working tree.
