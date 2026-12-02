# Core Company Systems (Industry-Neutral OS)

Document Class: **Normative Subsystem Index (v2)** · [System Specification (`SPEC.md §5`)](../../SPEC.md#5-core-company-os-primitives--authoritative-schema) · [Company](../README.md) · [Glossary](../../glossary.md)

Core Company Systems implement Sourdough's **7-Primitive / 16-`STRICT`-table** industry-neutral operating system inside Plane 1 (`Control Plane`). All subsystems execute within one `Single-Writer ACID Actor` boundary (`ADR-01`) and MUST function completely without any optional `DomainPlugin` installed.

- [Organization — Mandate, founding, staffing, hiring, and offboarding](organization/README.md)
- [Authority — Principal bindings, single-grant RBAC, Pause, and revocation](authority/README.md)
- [Work — Actor Inbox, timers, event routing, conversations, handoffs, and shift recovery](work/README.md)
- [Resources — Asset inventory, scoped custody, and `owner_epoch` transfer](resources/README.md) · [Scoped resource provisioning](resources/provision-resource/intent.md)
- [Connectors — Secret-less external resource registration and Boundary A/B/C invocation](connectors/README.md)
- [Accounting — Double-entry corporate ledger (`journal`) and period close](accounting/README.md)
- [Finance — Operating budgets, atomic spend reservations, and liquidity forecasting](finance/README.md)
- [Operations — Work projections, incident containment, checkpoints, and restore](operations/README.md) · [Verified company changes](operations/manage-change/intent.md) · [External maintenance tracking](operations/request-maintenance/intent.md)
