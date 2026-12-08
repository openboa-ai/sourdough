# Sourdough Agent & Contributor Map

Write all repository documentation, comments, and code in English. Use the [Glossary](docs/product/glossary.md) for canonical domain, systems, and module naming.

## Documentation Map

Start at the [Wiki Home](docs/README.md), then jump straight to the owning document:

1. **Product & Vocabulary:** [Overview](docs/product/overview.md) · [Company Model](docs/product/company-model.md) · [Glossary & Naming Canon](docs/product/glossary.md)
2. **Capabilities:** [Company Readiness](docs/capabilities/company-readiness.md) · [Missions & Validation](docs/capabilities/missions-and-validation.md) · [Effectiveness & Signals](docs/capabilities/effectiveness-and-signals.md) · [Workstreams & Routines](docs/capabilities/workstreams-and-routines.md) · [Economics & Budgets](docs/capabilities/economics-and-budgets.md)
3. **Platform:** [Architecture](docs/platform/architecture.md) · [Agent Harness](docs/platform/agent-harness.md) · [Tools & Gateway](docs/platform/tools-and-gateway.md) · [Custody & State](docs/platform/custody-and-state.md) · [Board Client](docs/platform/board-client.md)
4. **Configure & Extend:** [Charter & Desks](docs/extend/charter-and-desks.md) · [Connectors](docs/extend/connectors.md) · [App Views](docs/extend/app-views.md) · [Model Providers](docs/extend/model-providers.md)
5. **Security & Operations:** [Trust & Isolation](docs/security/trust-and-isolation.md) · [Governance & Policy](docs/security/governance-and-policy.md) · [Audit & Telemetry](docs/security/audit-and-telemetry.md) · [Deployment & Runbooks](docs/security/deployment-and-runbooks.md)
6. **Exact Reference:** [Control Plane API](docs/reference/control-plane-api.md) · [CLI & Actions](docs/reference/cli-and-actions.md) · [Schema & Config](docs/reference/schema-and-config.md)
7. **Engineering:** [Package Topology](docs/engineering/package-topology.md) · [Standards](docs/engineering/standards.md) · [Testing & Evals](docs/engineering/testing-and-evals.md) · [Active Decisions](docs/engineering/decisions/README.md) · [Proposed RFCs](docs/engineering/rfcs/README.md) · [Contributing](docs/engineering/contributing.md)

## Non-Negotiable Working Rules

- **Spec first & 1:1 parity:** For non-trivial changes, write or align a scoped proposal under `docs/engineering/rfcs/` before mutating `src/`. When the implementation lands, fold the final contracts into the owning evergreen wiki pages and delete the RFC in the same PR.
- **Evergreen docs only:** Never accumulate chronological milestone specs, versioned diaries, or requirement-tag clutter in `docs/`, `src/`, or test filenames. Git history preserves evolution; the wiki documents living truth.
- **Strict 3-tier DIP & zero-secret boundaries:** Never import database drivers outside `foundation/storage/`, never cross-import among Tier 1 packages (`runtime/`, `agent/`, `company/`, `external/`), never open raw sockets or read secrets inside `external/`, and never mount raw credentials into Plane 2 sandboxes.
- **Structural fixes & boundary tests:** Resolve failure classes at their owning architectural boundary rather than layering edge-case workarounds. Prioritize Port/Adapter contract tests (`tests/contracts/`), AST guards (`tests/unit/test_architecture.py`), and public-boundary flows (`tests/flows/`).
- **Evidence over assertion:** Treat model prose and exit code `0` as unverified until backed by authoritative state transitions (`StateStore`, `RepoStore`, Plane 1 verification receipts, or external receipts).
