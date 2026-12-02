# Employee (Domain Accountability Model)

Document Class: **Normative Domain Overview (v2)** · [System Specification (`SPEC.md`)](../SPEC.md) · [Company](../company/README.md) · [Capability Catalog](../capabilities.md) · [Software Realization: Agent](agent/README.md)

An **Employee** is an organizational participant who accepts duties, exercises bounded judgment within delegated `Grant`s, and answers for outcomes. A `Role` describes standing responsibility; it NEVER confers authorization. The `Company` retains permanent custody of all assets, repositories, accounting books, and unresolved external obligations.

| Operational Situation | Employee Responsibility | Company Responsibility (Plane 1: Control Plane) |
|---|---|---|
| **Staffing & Onboarding** | Claim and complete a first bounded shift within granted scope. | Record staffing rationale, mint `Agent` principal and immutable execution profile, issue scoped `Grant`s, and provision remote `/desk`. |
| **Execution & Collaboration** | Exercise judgment inside `SandboxRuntime`, maintain `/desk`, collaborate on `/workspace` feature branches, publish explicitly selected artifacts, and accept or decline handoffs. | Enforce 5-stage `CompanyGateway` admission, own `AGENTS.md`/`skills/**` projections, gate `workspace.publish`, and maintain authoritative `Channel` and custody lineage. |
| **Consolidation & Learning** | Distill session signals during scheduled consolidation shifts (`system:dream_due`) and propose evidence-backed procedural candidates. | Execute out-of-band held-out evaluation and enforce audience-scoped adoption grants and lineage DAG rollback. |
| **Recovery, Succession & Offboarding** | Resume interrupted shifts under the original binding or transfer duties via explicit handoff while preserving historical attribution. | Revoke active `ShiftToken`s, increment `fencing_token`, run `Startup Reconciliation`, settle custody, and retain active owners for unresolved external effects. |

In Sourdough, an **`Agent`** is the software realization of an Employee. No secondary employee identifier or parallel directory exists. Restarting a sandbox or session on the same pinned execution profile preserves the `Agent`; assigning a different execution profile creates a distinct `Agent` requiring an explicit, recorded handoff.
