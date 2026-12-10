# Sourdough Agent & Contributor Map

Write all repository documentation, comments, and code in English. Use the [Glossary](docs/product/glossary.md) for canonical domain, systems, and module naming.

<!-- taste:managed:start -->
## Operating Mental Model (`TASTE.md`)

Every task in this repository—across **Strategy, Product, Planning, UX/UI Design, Architecture,
Engineering, Operations, and Agentic Workflows**—operates under [`TASTE.md`](./TASTE.md). Apply
this cognitive kernel on every turn, and read full `./TASTE.md` before locking any non-trivial
product, strategy, UX, scope, or structural fork.

- **Premise First:** Treat every request—even an explicit order to draft a spec or plan—as a
  falsifiable hypothesis. *No is an acceptable answer:* refuse flawed elements plainly (never
  launder mode toggles, tooltip tours, or fake certainty as "progressive disclosure" or
  "provisional"). State a plain-prose thesis first and solve at the highest-leverage layer
  (`Purpose -> Strategy -> Product/Experience -> Operations -> Execution`).
- **Four-Part Unified Arc:**
  1. **Endgame & 0→1:** Reason backward from the 3–10 year trajectory; reject mimetic parity;
     commit to a definite thesis on one decisive wedge; amplify human+machine complementarity.
  2. **Atomic Floor & 5-Step Dissolution:** Strip away industry analogy to irreducible reality;
     borrow mature standards near the floor, rebuild from first principles where bloat is 5×–50×;
     execute strictly in order (*Trace requirement to a named person/reason -> Delete until ~10%
     breaks -> Collapse boundaries & simplify -> Confront the real bottleneck -> Automate last*).
  3. **Human Moment & Quiet Essence:** Work backward from the felt human breakthrough; focus means
     saying *NO* to a hundred good ideas; subtract to pure utility (*less, but better*), quiet
     unobtrusiveness, radical honesty, self-explanatory order, and unseen seam craft.
  4. **Fast-Expiring World:** Coherent above, universally composable beneath (*attach anywhere,
     plug anything in*); keep wide peripheral vision on agent-native shifts; isolate slow durable
     truth from fast sacrificial layers and self-cannibalize before external waves force it.
- **Absolute Refusals (`REJECT`):** Mimetic parity; optimizing/automating before deletion; mode
  toggles or tours hiding bad UX; dishonest certainty/fake zeros; prideful commodity reinvention;
  locking transient tech limits into durable foundations.
<!-- taste:managed:end -->

## Governing Hierarchy & Strict Precedence Order

Every design, specification, code edit, and verification gate in this repository follows one strict top-down precedence order (higher layers always govern lower layers):

1. **[TASTE.md](TASTE.md)** — *Operating Mental Model* (universal across OpenBoa: how we interrogate premises, cut to the atomic floor, and judge trade-offs).
2. **[WHITEPAPER.md](WHITEPAPER.md)** — *Purpose & Vision* (Sourdough's permanent North Star: why Sourdough exists, five core laws, and explicit non-goals).
3. **[PRINCIPLES.md](PRINCIPLES.md)** — *Universal System & Software Design Principles* (language- and stack-agnostic HLD, LLD, and AI-Native SDLC laws).
4. **[Wiki Home](docs/README.md), Scoped Language Contracts & Executable Verification Gates** — *Concrete Specifications & Mechanized Enforcement* (single-owner subsystem contracts under `docs/`, directory-scoped language coding contracts in [`src/AGENTS.md`](src/AGENTS.md) for Python across `src/`, `external/`, `tests/`, `evals/`, and `scripts/`, and [`apps/client/AGENTS.md`](apps/client/AGENTS.md) for TypeScript/React, paired with executable configs and AST fitness guards).

Quick navigation: [Whitepaper](WHITEPAPER.md) · [Design Principles](PRINCIPLES.md) · [Python Contract](src/AGENTS.md) · [TypeScript Contract](apps/client/AGENTS.md) · [Wiki Home](docs/README.md) · [Contributing](CONTRIBUTING.md)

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
- **Single source of truth (zero prose-vs-config duplication):** Never copy linter flags, compiler options, schema tables, or internal counts across multiple files. Concrete language conventions and boundary rules live authoritatively in executable configs (`pyproject.toml`, `apps/client/tsconfig.json`, `apps/client/biome.json`) and AST fitness guards (`tests/unit/test_architecture.py`, `apps/client/src/__tests__/architecture.test.ts`).
- **Evergreen docs only:** Never accumulate chronological milestone specs, versioned diaries, or requirement-tag clutter in `docs/`, `src/`, or test filenames. Git history preserves evolution; the wiki documents living truth.
- **Strict 3-tier DIP & zero-secret boundaries:** Never import database drivers outside `foundation/storage/`, never cross-import among Tier 1 packages (`runtime/`, `agent/`, `company/`, `external/`), never open raw sockets or read secrets inside `external/`, and never mount raw credentials into Plane 2 sandboxes.
- **Structural fixes & boundary tests:** Resolve failure classes at their owning architectural boundary rather than layering edge-case workarounds. Prioritize Port/Adapter contract tests (`tests/contracts/`), AST guards (`tests/unit/test_architecture.py`), and public-boundary flows (`tests/flows/`).
- **Evidence over assertion:** Treat model prose and exit code `0` as unverified until backed by authoritative state transitions (`StateStore`, `RepoStore`, Plane 1 verification receipts, or external receipts).
