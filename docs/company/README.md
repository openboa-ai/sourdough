# Company (Domain Core)

Document Class: **Normative Domain Overview** · [System Specification (`SPEC.md §5`)](../SPEC.md#5-core-company-os-primitives--authoritative-schema) · [Employee](../employee/README.md) · [Capability Catalog](../capabilities.md) · [Implementing Systems](systems/README.md)

The **Company** is the persistent institutional entity realized in Plane 1 (`Control Plane`, `sourdough-server`). It permanently owns the `Company Charter`, principal identities, single-grant RBAC policies, fail-closed `Pause` holds, durable `Artifact`s, double-entry corporate `Ledger`, and external obligations. The `Board` sets direction and delegates limits; autonomous employees execute shifts unattended with zero client connectivity.

- **Direction & Authority:** Record the `Charter`, enforce single-grant RBAC (no combining permissions across separate grants), and apply whole-company or scoped `Pause` fail-closed.
- **Work & Custody:** Track `Inbox` leases, `Timer`s, `Event Bus` routing, `Channel`/`Message` streams, governance `Approval`s, and asset `owner_epoch` custody. Revoking an employee's authority terminates future mutations without erasing company obligations.
- **Stewardship & Continuity:** Post balanced double-entry accounting entries (`SUM(amount_minor) = 0` per `tx_id`), run `Startup Reconciliation`, and reconcile uncertain external effects strictly by original idempotency key.
- **Pluggable Domains:** Opt-in `DomainPlugin` packs (beginning with the [Trading / Quant Domain](profiles/quant/README.md)) extend the 16 `STRICT` Core tables declaratively without coupling Core Company OS to any single industry.

The [Core Company Systems](systems/README.md) implement institutional responsibilities; the [Agent Subsystem](../employee/agent/README.md) implements employee execution across Planes 1–3.
