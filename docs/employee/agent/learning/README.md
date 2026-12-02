# A3 · Agent Learning, Consolidation & Evaluation

Document Class: **Normative Subsystem Index (v2)** · [System Specification (`SPEC.md §8`)](../../../SPEC.md#8-single-writer-desk-cqrs-memoryindex-consolidation--workspace) · [Documentation Index](../../../README.md#system-hierarchy) · [Development Lifecycle](../../../engineering/lifecycle.md)

**Authoritative Scope:** Governs asynchronous memory consolidation shifts (`system:dream_due` via standard `SandboxRuntime` + `RepoStore`), evidence-backed procedural candidate distillation (`ADD` / `PATCH` / `DEPRECATE`), physically isolated held-out judgment evaluation, three-stage pre-commit gating (`pass^k`), audience-scoped adoption, and contamination-safe lineage DAG quarantine rollback. This subsystem MUST NOT mutate model weights, bypass `CompanyGateway` authority, or alter authoritative ledger records.

## Held-Out Judgment Evaluation

### [Evaluate Agent Judgment Independently of Ex-Post Outcomes](evaluate/intent.md)
- [run-trials](evaluate/run-trials/spec.md) — Execute sealed, out-of-band trials in a physically separate evaluator store with matched budgets, deterministic environment graders, and position-swapped blind pairwise judging.

## Procedural Method Distillation & Promotion

### [Distill, Gate & Adopt Procedural Methods](methods/intent.md)
- [distill](methods/distill/spec.md) — Draft itemized, content-addressed method deltas (`ADD`, `PATCH`, `DEPRECATE`) linked to authoritative receipts and filtered through a private-to-shared redaction gate.
- [evaluate](methods/evaluate/spec.md) — Enforce the 3-stage pre-commit gate (negative triggers, behavioral harmlessness, `pass^k` with `k >= 3`), audience-scoped adoption, and lineage DAG quarantine rollback.
