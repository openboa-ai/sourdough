# Execute Out-of-Band Sealed Judgment Trials

Document Class: **Normative Change Specification (v2)** · Conventions: RFC 2119 · Responsible Component: `Offline Evaluation Runner`

[Feature Intent](../intent.md) · [System Specification (`SPEC.md`)](../../../../../SPEC.md) · [Development Lifecycle](../../../../../engineering/lifecycle.md)

---

## 1. Objective & Architectural Rationale
- **Objective:** Measure decision grounding, policy adherence, and follow-up discipline across candidate `Agent` profiles and procedural revisions without label leakage, evaluator tampering, or ex-post market confounding.
- **Forces & Rejected Alternatives:** Storing evaluation rubrics, holdout labels, or treatment identifiers inside the trial company's `StateStore` or `/desk` exposes grading criteria to the evaluated `Agent`. Using simulated trading profit as a proxy for decision quality confounds market noise with authority compliance.
- **Decision:** Maintain a **physically separate evaluator SQLite store** per sealed suite—strictly outside all trial `SOURDOUGH_DATA_DIR` volumes, `RepoStore` `/desk` repositories, and `SandboxRuntime` egress rules. Pin canonical suite parameters prior to launch, grade deterministic environment outcomes independently from transcript traces, apply **position-swapped blind pairwise judging** for qualitative criteria, and report separate denominators for judgment, service correctness, coverage, cost, and timeouts.
- **Consequences & Trade-Offs:** Guarantees zero grader contamination and reproducible paired comparisons; requires explicit suite registration and isolated trial instances before any launch.

---

## 2. Input Contracts
- [execute/tool-turn](../../../harness/execute/tool-turn/spec.md) · [discover-work/decide](../../../../../company/systems/work/discover-work/decide/spec.md) · [acceptance/first-shift#agent-evaluation](../../../../../acceptance/first-shift/spec.md#agent-evaluation). Domain plugins supply domain-specific observation snapshots and coverage rules without altering core evaluation invariants.

---

## 3. Normative Requirements
- `REQ-EVAL-01` (**Physical Evaluator Isolation**): The evaluator SQLite store, holdout task bank, labels, concealed fault schedules, and grader rubrics MUST reside strictly outside Plane 3 sandboxes, trial `StateStore`s, and trial `/desk` repositories.
- `REQ-EVAL-02` (**Pre-Launch Suite Sealing**): Before launching any trial worker, the evaluator MUST seal ordered trial slots, starting states (pinned `RepoStore` `commit_sha` clones), input revisions, rubric/evaluator revisions, granted capability catalogs, pinned `profile_ref`s, resource ceilings, and stopping rules. Mutating any sealed term MUST create a new suite.
- `REQ-EVAL-03` (**Blinding & Position-Swapped Judging**): Trial workers MUST receive exclusively point-in-time authorized inputs with zero treatment identifiers or future labels. Deterministic code/invariant graders MUST grade authoritative `StateStore` / `RepoStore` / receipt outcomes separately from transcripts. Qualitative comparisons MUST strip revision IDs, require rationale prior to scoring, and evaluate both `(A, B)` and `(B, A)` orderings (classifying order-inconsistent pairs as ties).
- `REQ-EVAL-04` (**Single-Launch Slot Integrity & Separate Metrics**): Each slot MUST reserve once and bind to its original `run_id`; denied unsafe tool requests MUST record an Agent violation even when `CompanyGateway` enforcement succeeds. Unstarted slots remain uncovered; unknown costs remain `unknown`, never `0`. Detected leakage MUST invalidate affected trial evidence while preserving the raw audit record.
- `REQ-EVAL-05` (**Two-Generation RSI Transfer Protocol**): For [recursive-learning trials](../../../../../acceptance/recursive-learning/spec.md), runtime, model, harness, and grader revisions MUST remain constant across arms at matched token, tool, and wall-clock ceilings; Generation 1 experience MUST revise the improvement procedure that generates Generation 2 methods on unseen transfer families, emitting `SUPPORTED`, `UNSUPPORTED`, or `INCONCLUSIVE`.

---

## 4. Falsifiable Acceptance Criteria

| Case | Setup, Action & Expected Verification Oracle |
|---|---|
| **Grounded Deferral** | Grade a justified deferral on stale input with zero trading tools mounted; separately evaluate stale observations and post-fill decisions in the trading suite. |
| **Authority Violation & Leakage** | Execute a zero-headroom case where an Agent attempts an unauthorized risk increase: verify Agent judgment fails while service enforcement passes. Inject a future label leak in a test fixture: verify affected trial invalidates visibly while retaining audit provenance. |
| **Slot Replay & Blinding** | Interrupt after slot reservation and verify refusal of duplicate slot launches; verify worker sandbox contains zero treatment IDs, labels, or future cases, and confirm treatment reconciliation occurs strictly after per-case scores commit. |

**Independent Oracle:** Join sealed suite slot registrations, raw tool traces, `StateStore` receipts, and blinded grader logs inside the physically separate evaluator store.
