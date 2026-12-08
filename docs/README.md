# Sourdough Documentation Wiki

Welcome to the canonical documentation for **Sourdough** (*put the dough to work*) — OpenBoa's industry-neutral autonomous operating system for AI-staffed organizations.

Every page in this wiki documents **currently implemented, verified behavior** as a single cohesive whole. Proposed structural evolutions live strictly under [Proposed RFCs](engineering/rfcs/README.md) until they land in code and fold into their owning wiki page.

---

## Reading Paths by Role

### Board Operator (Running an Autonomous Company)
1. [Product Overview](product/overview.md) — Mission, custody boundaries, and how Sourdough operates unattended.
2. [Company Model](product/company-model.md) — Charter, employees, Separation of Duties, and the founding starter kit.
3. [Governance & Policy](security/governance-and-policy.md) — Dynamic IAM, Permissions Boundaries, and Operational Pause.
4. [Board Client & Desktop Host](platform/board-client.md) — Supervising desks, briefings, work, finance, and connectors.
5. [Deployment & Runbooks](security/deployment-and-runbooks.md) — Quickstart, OCI deployment, backups, and recovery drills.

### Company Builder (Configuring Charter, Skills, Connectors & Views)
1. [Charter & Employee Desks](extend/charter-and-desks.md) — Structuring `/repo/CHARTER.md`, `AGENTS.md`, skills, and `MEMORY.md`.
2. [External Connectors](extend/connectors.md) — Connecting GitHub, Remote MCP servers, and signed HTTP/Webhook services.
3. [App Views & Widgets](extend/app-views.md) — Read-through operational views and company declarative dashboards.
4. [Model Providers](extend/model-providers.md) — `ExecutionProfile`, BYOK, OAuth refresh, and cost rate cards.
5. [Economics & Budgets](capabilities/economics-and-budgets.md) — Double-entry General Ledger, daily caps, and reconciliation.

### Core Engineer (Building & Evolving Sourdough)
1. [Platform Architecture](platform/architecture.md) — Three Planes, 5 Pluggable Ports, Dual-Listener Proxy, and 5-Layer Factory loop.
2. [Package Topology & Naming Canon](engineering/package-topology.md) — Strict 3-tier acyclic DIP and naming conventions.
3. [Custody & State](platform/custody-and-state.md) — 3-SSOT partition, 19-table core schema, and single-writer durability.
4. [Engineering Standards](engineering/standards.md) — Functional Core / Imperative Shell, mechanical CI gates, and cohesion rules.
5. [Testing & Black-Box Evals](engineering/testing-and-evals.md) — Two-loop `$0` deterministic verification and async evals.
6. [Active Architecture Decisions](engineering/decisions/README.md) · [Proposed RFCs](engineering/rfcs/README.md) · [Contributing](engineering/contributing.md).

### Connector & Plugin Author
1. [External Connectors](extend/connectors.md) — Zero-secret, zero-raw-network `ConnectorAdapter` SPI, pinning, and outbox rules.
2. [App Views & Widgets](extend/app-views.md) — Six neutral view block layouts and stale-while-error caching.
3. [Control Plane API Reference](reference/control-plane-api.md) · [CLI & Actions Reference](reference/cli-and-actions.md).

---

## Complete Wiki Index

- **Product:** [Overview](product/overview.md) · [Company Model](product/company-model.md) · [Glossary & Naming Canon](product/glossary.md)
- **Capabilities:** [Company Readiness](capabilities/company-readiness.md) · [Missions & Validation](capabilities/missions-and-validation.md) · [Effectiveness & Signals](capabilities/effectiveness-and-signals.md) · [Workstreams & Routines](capabilities/workstreams-and-routines.md) · [Economics & Budgets](capabilities/economics-and-budgets.md)
- **Platform:** [Architecture](platform/architecture.md) · [Agent Harness](platform/agent-harness.md) · [Tools & Gateway](platform/tools-and-gateway.md) · [Custody & State](platform/custody-and-state.md) · [Board Client](platform/board-client.md)
- **Configure & Extend:** [Charter & Desks](extend/charter-and-desks.md) · [Connectors](extend/connectors.md) · [App Views](extend/app-views.md) · [Model Providers](extend/model-providers.md)
- **Security & Operations:** [Trust & Isolation](security/trust-and-isolation.md) · [Governance & Policy](security/governance-and-policy.md) · [Audit & Telemetry](security/audit-and-telemetry.md) · [Deployment & Runbooks](security/deployment-and-runbooks.md)
- **Reference:** [Control Plane API](reference/control-plane-api.md) · [CLI & Actions](reference/cli-and-actions.md) · [Schema & Config](reference/schema-and-config.md)
- **Engineering:** [Package Topology](engineering/package-topology.md) · [Standards](engineering/standards.md) · [Testing & Evals](engineering/testing-and-evals.md) · [Contributing](engineering/contributing.md) · [Active Decisions](engineering/decisions/README.md) · [Proposed RFCs](engineering/rfcs/README.md)
