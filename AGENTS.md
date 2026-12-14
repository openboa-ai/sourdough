# Sourdough Agent & Contributor Map

Write all repository documentation, comments, and code in English. Use the [Glossary](docs/architecture/glossary.md) for canonical domain, systems, and module naming.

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
4. **[Wiki Home](docs/README.md), Scoped Language Contracts & Executable Verification Gates** — *Concrete Specifications & Mechanized Enforcement* (single-owner subsystem contracts under `docs/`, directory-scoped language coding contracts in [`src/AGENTS.md`](src/AGENTS.md) for Python across `src/`, L6 adapter/connector drivers in `external/`, `tests/`, `evals/`, and `scripts/`, and [`apps/client/AGENTS.md`](apps/client/AGENTS.md) for TypeScript/React, paired with executable configs and AST fitness guards).

Quick navigation: [Whitepaper](WHITEPAPER.md) · [Design Principles](PRINCIPLES.md) · [Python Contract](src/AGENTS.md) · [TypeScript Contract](apps/client/AGENTS.md) · [Wiki Home](docs/README.md) · [Contributing](CONTRIBUTING.md)

## Documentation Map

The **[Wiki Home](docs/README.md)** is the single authoritative index of all evergreen specs. Top-level domain entry points:

- **Architecture & Vocabulary:** [System Architecture](docs/architecture/system.md) · [Glossary & Naming Canon](docs/architecture/glossary.md)
- **Sovereign Platform:** [Sovereign Company Isolation & Switching](docs/platform/sovereignty.md) · [Operational Storage & SQLite WAL Schema](docs/platform/storage.md) · [Git Workspace & Branches](docs/platform/workspace.md)
- **Agent Runtime Engine:** [SessionRunner & Provider-Native LlmGateway](docs/agent-runtime/harness.md)
- **Zero-Trust Security:** [Sovereign Device Identity, E2EE Access & Secrets](docs/security/identity-and-secrets.md) · [Deterministic Policy, Human Stops & Audit](docs/security/policy-and-audit.md) · [Outbound Gateway & Connectors](docs/security/gateway.md)
- **Sourdough Company OS:** [Company Operating Model](docs/company-os/operating-model.md) · [Always-On Orchestration, Merge Gate & OS Monitoring](docs/company-os/orchestration.md) · [Calm 99%-Absence Human Experience](docs/company-os/experience.md)
- **Reference & Verification:** [Headless API, CLI & Tool Catalog](docs/reference/api-and-cli.md) · [Deployment Profiles, Repository Boundaries & Portability](docs/reference/deployment.md) · [Verification, CI/CD & Engineering Workflow](docs/reference/verification.md) · [Proposed RFCs](docs/rfcs/README.md)

## Non-Negotiable Working Rules

- **Test and Eval on every iteration.** Carry forward the human agreement on what to test and evaluate. Revisit changes in purpose, priorities, authority, limits or evidence with the human. Lead with both questions and what could disprove success. Use the documented stage criteria and own implementation and verification independently. Test measures whether the system kept its promises. Eval measures how close the company came to its goal. If the wrong behavior can win, correct the measurement first and rescore both versions. Follow the [measurement contract](docs/reference/verification.md#measurement-contract).
- **Spec first & 1:1 parity:** For non-trivial changes, write or align a scoped RFC under `docs/rfcs/` before mutating `src/`. When the implementation lands, fold the final contracts into the owning evergreen wiki pages and delete the RFC in the same PR.
- **Single source of truth (zero prose-vs-config duplication):** Never copy linter flags, compiler options, schema tables, or internal counts across multiple files. Concrete language conventions and boundary rules live authoritatively in executable configs (`pyproject.toml`, `apps/client/tsconfig.json`, `apps/client/biome.json`) and AST fitness guards (`tests/unit/test_architecture.py`, `apps/client/src/__tests__/architecture.test.ts`).
- **Evergreen docs only:** Never accumulate chronological milestone specs, versioned diaries, or requirement-tag clutter in `docs/`, `src/`, or test filenames. Git history preserves evolution; the wiki documents living truth.
- **Strict 6-layer acyclic DAG & zero-secret boundaries:** Maintain strictly downward imports (`api -> company -> runtime -> security -> platform -> foundation`), confine SQLite drivers strictly to `platform/db` and concrete Git/object-store/remote-transport/container/KMS/provider-SDK/connector drivers (`external/`) strictly inside adapters behind the Six Swappable Infrastructure Ports and `Gateway`, keep zero commercial SaaS login/billing or cloud-vendor SDKs in Core, and never mount raw `Secrets` into `Sandboxes`.
- **Structural fixes & boundary tests:** Resolve failure classes at their owning architectural boundary rather than layering edge-case workarounds. Prioritize SQLite WAL & Six-Port contract tests (`tests/contracts/`), AST guards (`tests/unit/test_architecture.py`), and public-boundary flows (`tests/flows/`).
- **Evidence over assertion:** Treat model prose and exit code `0` as unverified until backed by authoritative state transitions (SQLite rows, `GitProvider` commits, deterministic `Merge Gate` receipts, or reconciled `External Action` receipts).
