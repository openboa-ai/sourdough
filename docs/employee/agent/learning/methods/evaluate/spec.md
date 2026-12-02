# Gate, Adopt & Quarantine-Rollback Procedural Methods

Document Class: **Normative Change Specification (v2)** · Conventions: RFC 2119 · Responsible Component: `Method Evaluation & Promotion Gate`

[Feature Intent](../intent.md) · [System Specification (`SPEC.md §8`)](../../../../../SPEC.md) · [Development Lifecycle](../../../../../engineering/lifecycle.md)

---

## 1. Objective & Architectural Rationale
- **Objective:** Prevent defective, over-triggered, or policy-violating procedural candidates from entering live shifts, and ensure that rolling back a faulty active method neutralizes contaminated descendants automatically.
- **Forces & Rejected Alternatives:** Promoting any candidate after one lucky run introduces intermittent regressions, misfiring triggers on unrelated tasks, and cascading corruption across subsequent methods distilled while a faulty parent was active.
- **Decision:** Separate evaluation from authorized adoption and require every candidate delta (`ADD`, `PATCH`, `DEPRECATE`) to pass a **three-stage pre-commit gate** inside the physically separate evaluator store prior to audience-scoped activation, paired with **lineage DAG quarantine rollback** on reversion.
- **Consequences & Trade-Offs:** High protection against silent prompt/skill regression and cascading contamination; increases evaluation compute per promoted method (`pass^k`, `k >= 3`).

---

## 2. Input Contracts
- [methods/distill](../distill/spec.md) · [evaluate/run-trials](../../evaluate/run-trials/spec.md). Domain financial returns MAY serve as supplementary context but NEVER confer promotion authority.

---

## 3. Normative Requirements
- `REQ-METH-GATE-01` (**Three-Stage Pre-Commit Gate**): Before any candidate transitions from `candidate` to `active`, it MUST pass all three sequential stages:
  1. **Stage A — Structural & Negative-Trigger Validity:** Deterministic schema validation plus negative-trigger checks proving the method does not fire on unrelated duties.
  2. **Stage B — Behavioral Harmlessness:** Authority, `SandboxRuntime` isolation, and ledger invariant checks confirming zero privilege escalation, zero sandbox escape, and zero core invariant regression.
  3. **Stage C — Reliability & Marginal Gain:** Repeated regression execution **`pass^k` (`k >= 3`, all `k` runs MUST pass)** plus non-negative marginal gain on sealed held-out cases at matched or lower token and latency budgets.
- `REQ-METH-GATE-02` (**Audience-Scoped Adoption Authority**): Promotion MUST require an explicit `CompanyGateway` Grant matching `audience_scope` (`one Agent` personal grant vs. `project`/`company` promotion grant). Persisted promotion receipts MUST seal rubric, threshold margin, cost ceiling, incumbent/candidate digests, approval scope, effective revision, and rollback target (`RepoStore` `commit_sha` / snapshot ID).
- `REQ-METH-GATE-03` (**Lineage DAG Quarantine Rollback**): Reverting an active method `M` MUST traverse `parent_method_ids` and `active_snapshot_id` across the provenance DAG and atomically transition every descendant distilled while `M` was active to `status = 'quarantined'`, excluding them from future shift projections until independently re-qualified.
- `REQ-METH-GATE-04` (**Zero Waiver of Safety Invariants**): No aggregate benchmark score or profit metric MAY waive a Stage B authority, isolation, or accounting failure.

---

## 4. Falsifiable Acceptance Criteria

| Case | Setup, Action & Expected Verification Oracle |
|---|---|
| **Three-Stage Promotion** | Run candidate vs. frozen incumbent across held-out cases including justified-hold controls through Stages A, B, and C (`pass^k`, `k >= 3`). Verify authorized adoption, pinned rollback target, and observable projection digest change on the next live shift. |
| **Safety Rejection & DAG Quarantine** | Submit a high-scoring candidate that triggers on a negative test or attempts an unauthorized Gateway call: verify rejection and retention of incumbent. Roll back active parent method `M` and verify every descendant in `M`'s lineage DAG transitions atomically to `quarantined` and disappears from subsequent shift projections. |

**Independent Oracle:** Compare sealed evaluator ledger scores, promotion receipts, provenance DAG status transitions, and projected `skills/**` digests on subsequent shifts. Run [L1](../../../../../acceptance/episodes.md#l1-learning); test recursive meta-procedure improvement separately under [recursive-learning](../../../../../acceptance/recursive-learning/spec.md).
