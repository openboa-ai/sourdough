# Distill, Gate & Adopt Procedural Methods

Document Class: **Normative Feature Intent (v2)** · [Agent Learning](../README.md) · [System Specification (`SPEC.md §8`)](../../../../SPEC.md#8-single-writer-desk-cqrs-memoryindex-consolidation--workspace) · [Development Lifecycle](../../../../engineering/lifecycle.md)

Primary Capability: [Consolidate Memory & Improve Procedural Methods](../../../../capabilities.md#learning).

---

## 1. Operational Objective
Autonomous employees MUST be able to distill recurring operational lessons—during reviews or scheduled consolidation shifts (`system:dream_due`)—into bounded, evidence-backed procedural candidates that undergo rigorous held-out verification before authorized adoption or contamination-safe rollback.

## 2. Normative Outcome
- Scheduled consolidation (`system:dream_due`) executes as a standard shift through `SandboxRuntime` + `RepoStore`, staging redacted session summaries read-only under `/tmp/dream_input/` and committing curated `/desk` updates via standard Git (`REQ-DESK-04`).
- Candidate procedural revisions are drafted as itemized deltas (`ADD`, `PATCH`, `DEPRECATE`) citing authoritative receipts, pass the 3-stage pre-commit gate (`pass^k`, `k >= 3`), and activate strictly within an authorized `audience_scope` (`one Agent | project | company`).
- Reverting a defective active method quarantines descendant methods in its provenance DAG and demonstrates observable restoration on a subsequent shift ([L1 Learning](../../../../acceptance/episodes.md#l1-learning)).

## 3. Non-Authority & RSI Distinction
- Consolidation and drafting NEVER widen `Grant`s, mutate ledger records, or promote private `/desk` material to wider audiences without an audited redaction gate and explicit promotion Grant.
- Updating a work method differs strictly from improving the meta-procedure that generates methods; only the separate [recursive learning evaluation](../../../../acceptance/recursive-learning/spec.md) establishes RSI claims.

## 4. Scoped Change Specifications
- [Distill an Evidence-Backed Itemized Method Delta](distill/spec.md)
- [Gate, Adopt & Quarantine-Rollback Procedural Methods](evaluate/spec.md)
