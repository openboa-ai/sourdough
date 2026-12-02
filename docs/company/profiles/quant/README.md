# Trading / Quant Domain Profile (`trading` `DomainPlugin`)

Document Class: **Normative Domain Index (v2)** · [System Specification (`SPEC.md`)](../../../SPEC.md) · [Documentation Index](../../../README.md) · [Glossary](../../../glossary.md) · [Design Conventions](../../../conventions.md)

Under [Company](../../README.md), the opt-in `trading` `DomainPlugin` attaches quantitative investment semantics to Core Company OS strictly through the declarative plugin contract (`schema_pack`, `actions`, `skills`, `event_topics`, `projections`) with zero RBAC logic, zero LLM loops, and zero independent schedulers. Core Company OS MUST operate completely when this plugin is absent.

- [Investments — Point-in-time market snapshots, reproducible research, backtests, portfolio targets, and strategy programs](investments/README.md)
- [Trading — Bound paper accounts, three-tier execution isolation (`agent_sandbox`, `company_paper`, Board-promoted `company_live`), risk admission, and original-key order reconciliation](trading/README.md)
- [Fund Books — Venue fill posting, decision lineage traces, and cost-inclusive company-net return](fund-books/README.md)

---

## Employee Judgment vs. Control Plane Guarantees

| Domain Function | Employee (`Agent`) Judgment | Control Plane & Plugin Guarantee |
|---|---|---|
| **Work Prioritization** | Inspect anomalies, serve due obligations, delegate, or record justified waits; halt low-value research spend. | Core `Inbox`, `Timer`, and `Finance` enforce work leases and atomic spend limits; neither scheduler nor Board dictates investment answers. |
| **Data & Research** | Formulate falsifiable hypotheses, evaluate point-in-time sources, and reject edges erased by costs. | Investments seals availability timestamps, revisions, and missingness; retroactive corrections never enter prior cuts. |
| **Portfolio & Risk** | Select target exposure, horizon, or hold flat with zero trade quota. | Risk verifies Grants, limits, and headroom under single-writer ACID admission; stale or uncertain state blocks dependent new exposure. |
| **Execution & Recovery** | Propose bounded order terms or cancel unfilled remainders without guessing fill state. | Boundary A reserves headroom before Boundary B connector dispatch; uncertain outcomes reconcile strictly by original order identity with zero LLM on the dispatch or reconciliation path. |
| **Books & Net Return** | Interpret reconciled performance and allocate research capital. | Corporate `Ledger` and trading subledger reconstruct positions, fees, funding, operating costs, and net return independently; missing sources report `unknown`. |
| **Procedural Learning** | Propose method or strategy revisions from witnessed episodes. | `Agent Learning` enforces physically isolated held-out trials, 3-stage pre-commit gating (`pass^k`), and lineage DAG quarantine rollback. |

Deployment follows the immutable OCI 4-Plane topology defined in [SPEC.md §3–§4](../../../SPEC.md#3-distributed-four-plane-system-topology). See the [Development Roadmap](../../../engineering/development-roadmap.md) and [Net-Return Evaluation](../../../acceptance/net-return/spec.md).
