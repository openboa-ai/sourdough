# Engineering Delivery Lifecycle

Document Class: **Normative Process Contract** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../SPEC.md) · [Code & Agentic SDLC Standards](code-standards.md) · [Design Conventions](../conventions.md) · [Documentation Index](../README.md)

This document defines the mandatory specification, implementation, verification, and release controls for Sourdough engineering changes. These controls govern software delivery; routine autonomous company operations and bounded paper shifts execute unattended without engineering sign-off.

---

## 1. Stage-Gated Delivery Controls

Every substantive engineering change MUST progress through explicit, evidence-linked stages:

| Stage | Normative Requirement | Required Artifact & Accountability |
|---|---|---|
| **1. Intent & Boundary Definition** | Capture organizational objective, affected actors/planes, authority and data boundaries, excluded scope, and falsifiable acceptance criteria. | Reviewed `intent.md` or update to [SPEC.md](../SPEC.md) with explicit disposition recorded prior to dependent code edits. |
| **2. Specification & ADR Review** | Document interface contracts, RFC 2119 invariants, ADR rationale (`Objective` -> `Forces & Rejected Alternatives` -> `Decision` -> `Consequences & Trade-Offs`), failure/recovery semantics, and independent acceptance oracles. | Accepted `spec.md` linked to its owning intent and requirements (`REQ-*`). Boundary regressions MUST return to specification review before implementation. |
| **3. Scoped Implementation Planning** | Define entry points, package dependency compliance ([Implementation Architecture §2](implementation-architecture.md#2-package-dependency--boundary-enforcement)), migration/compatibility handling, verification stubs, and rollback path. | Reviewed implementation plan mapped to exact repository paths and verification targets. |
| **4. Isolated Implementation & Supply-Chain Discipline** | Execute changes in an isolated worktree without polluting unrelated work. Any dependency change MUST regenerate hash-pinned `requirements-dev.lock` and keep optional SDK imports lazy. | Clean topic branch conforming to repository naming and hygiene checks (`ruff`, `gitleaks`, hash-verified lockfile). |
| **5. Deterministic & Live Verification** | Execute offline contract tests (`$0` CI via `tests/fakes/`) covering normal, denied, concurrency, and crash-recovery branches. Run live sandbox or model-backed canaries separately under explicit budget ceilings. | Recorded candidate SHA, exact commands, expected vs. observed outcomes, and explicit disclosure of any unrun verification tiers. |
| **6. Independent Change Review & Release** | Verify required CI gates and independent review—mandatory for authority, secret custody, sandbox isolation, financial accounting, and release packaging changes. | Merged PR with exact verified head SHA, rollback target, and observed post-deployment signal. |
| **7. Post-Delivery Observation & Incident Feedback** | Compare operational telemetry against expected invariants. On breach, contain the affected scope, retain authoritative evidence, add a regression test, and amend the owning specification if boundaries changed. | Incident record linking root cause, containment, regression coverage, and corrective change. |

---

## 2. Evidence & Non-Substitution Rules

1. **Approval Is Not Execution:** Accepting a specification, merging a branch, or passing a build MUST NOT be reported as operational qualification.
2. **Authoritative Oracles Only:** Acceptance claims MUST rely on authoritative records (`StateStore`, `RepoStore` commit lineage, kernel/sandbox exit observations, or independent external venue receipts)—never solely on model transcripts, exit code `0`, or rendered client UI.
3. **Deterministic vs. Real-Runtime Separation:** Offline test doubles (`tests/fakes/`) verify structural and protocol invariants at `$0` CI cost. They MUST NOT be represented as live sandbox isolation or live model qualification.
4. **Immutable Historical Records:** Published historical change records (`docs/engineering/flow-*/spec.md`) and baseline manifests (`baseline-v1.*.sha256`) MUST remain unmodified as historical provenance; new architectural authority flows strictly through the canonical specifications.
