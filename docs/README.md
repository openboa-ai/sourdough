# Sourdough Documentation Index

Document Class: **Canonical Navigation Map** · Start with **[System Specification (`SPEC.md`)](SPEC.md)** and **[Product & System Intent (`intent.md`)](intent.md)**.

---

## 1. Normative Architecture & Product Suite

| Document | Normative Scope |
|---|---|
| **[`SPEC.md`](SPEC.md)** | **Authoritative System Specification:** `ADR-01`..`ADR-15`, Three-Plane architecture, immutable OCI packaging (`deploy/`), multi-instance isolation & environment parity, 6 Pluggable Infrastructure Ports (incl. Port 6 `EventTransport`), strict DIP `foundation/contracts/` ↔ `external/`, Dual-Plane Observability (`OTLP` + `audit_log`), Corporate General Ledger & `usage_records`, `RuntimeConfig` (CAS + RFC 7396), Single-Writer `/agent` & shared `/company`, Shift state machine, and qualification matrix. |
| **[`engineering/core-os-design.md`](engineering/core-os-design.md)** | **Zero-Base Core Company OS Design:** Component-by-component normative 20-table Core OS design (`1 Instance = 1 Company`, Git vs. ACID DB partition, dynamic 3-table Policy Engine + `Permissions Boundary`, external `Operational Pause (Kill Switch)`, two-layer `EventTransport` + `Event Router` & `Scheduler`, 5-table domain-neutral Collaboration Layer, strict DIP `ConnectorAdapter` + `ConnectorService`, Dual-Plane OpenTelemetry + append-only `audit_log`, 4-table Corporate General Ledger & `usage_records`, and queued Part 5 verification). |
| **[`intent.md`](intent.md)** | **Authoritative Product Intent:** Organizational mission, falsifiable operating hypothesis, custody vs. compute boundaries, four-tier proof hierarchy, and `trading` workload promotion gates. |
| **[`architecture.md`](architecture.md)** | Structural overview mapping `ADR-01`..`ADR-15` onto the Three-Plane runtime, 6 pluggable ports, external `ConnectorAdapter` layer, ownership boundaries, and authority invariants. |
| **[`engineering/implementation-architecture.md`](engineering/implementation-architecture.md)** | Package boundaries (`src/sourdough/`), `deploy/` OCI artifact layout, hash-pinned dependency contract, storage transaction rules, and retired legacy mechanisms. |
| **[`engineering/code-standards.md`](engineering/code-standards.md)** | Code-level design patterns, 4 mechanical CI gates (`ruff`, strict typing, AST boundary guard, `pytest`/contracts/`hypothesis`), dual deterministic vs. non-deterministic discipline, and the agentic SDLC loop. |
| **[`employee/agent/harness/protocol.md`](employee/agent/harness/protocol.md)** | Separate-plane Execution Plane contract, 10-step Shift execution protocol, Code Mode + Streamable HTTP MCP mediation, startup reconciliation, and adapter qualification ladder. |
| **[`glossary.md`](glossary.md)** | Stratified Domain Layer vs. Systems & Infrastructure vocabulary enforced across specifications, APIs, and code. |
| **[`conventions.md`](conventions.md)** | RFC 2119 specification rules, mandatory ADR rationale structure, ownership organization, and boundary review criteria. |

---

## 2. System Hierarchy

<a id="system-hierarchy"></a>

Sourdough enforces strict separation between **Domain Layer semantics** (what the organization owns and authorizes) and **Systems & Infrastructure planes** (how compute, state, secrets, repositories, and ingress execute):

```text
Sourdough
├─ Plane 1: Control Plane (sourdough-server — 1 Instance = 1 Company, Single-Writer Control Plane)
│  ├─ Core Company OS (20-Table Zero-Base Modular Core — engineering/core-os-design.md): Agents, Dynamic Policy Engine (Boundary + Bindings), Operational Pause (Kill Switch), Event Router & Scheduler, Collaboration, ActionGateway, ConnectorService, AuditService, Corporate Ledger & Usage
│  ├─ Shift Orchestration (CompanyDispatcher + AgentRunner — internal DB-free module boundary)
│  ├─ Pluggable Control-Plane Ports: StateStore, SecretStore (runtime/secrets/), EventTransport (Port 6), RuntimeConfig, Control Plane Proxy (runtime/proxy/: /v1/gateway/*, /mcp, /v1/llm/*, /v1/git/*, /v1/webhooks/*, /v1/connectors/*/views/*)
│  └─ Strictly Isolated External Adapter Layer (src/sourdough/external/: implements foundation/contracts/connector.py with zero company/ imports)
├─ Plane 2: Execution Plane (SandboxRuntime — OpenShell default | Docker OCI | Cloud Sandboxes; mounts /agent & /company)
├─ Plane 3: Repository Plane (RepoStore — GitHub default | GenericGit | Cloud Artifacts)
└─ Optional Presentation Tier: Board Client SPA (decoupled consumer of Control Plane APIs; deferred to Phase 3)
```

---

## 3. Structural Views, Capabilities & Engineering Plans

- **Architecture & Domain Atlases:** [Eight Architecture Views](views.md) · [Capability & Situation Catalog](capabilities.md) · [Company, Employee & Trading Operating Model](company-agent-quant.md)
- **Engineering & Delivery:** [Development Roadmap](engineering/development-roadmap.md) · [Work Packages](engineering/work-packages.md) · [Feature Boundaries](engineering/feature-boundaries.md) · [Responsibility Audit](engineering/responsibility-audit.md) · [Development Lifecycle](engineering/lifecycle.md)

---

## 4. Subsystem Specifications & Acceptance Trials

<a id="integration-and-completion"></a>
<a id="build-and-evidence-order"></a>
<a id="delivery-priorities"></a>

> **Precedence Rule:** Subsystem specifications below define domain business semantics and acceptance trials. Wherever an older subsystem draft conflicts with runtime isolation, storage schema, repository custody, secret custody, or ingress transport, **[`SPEC.md`](SPEC.md)** governs.

- **Company Systems (`docs/company/`):** [Company Overview](company/README.md) · [Common Systems Index](company/systems/README.md) · [Trading / Quant Domain Profile](company/profiles/quant/README.md)
- **Employee & Agent (`docs/employee/`):** [Employee Overview](employee/README.md) · [Agent Overview](employee/agent/README.md) · [Configuration](employee/agent/configuration/README.md) · [Desk](employee/agent/desk/README.md) · [Harness](employee/agent/harness/README.md) · [Learning](employee/agent/learning/README.md)
- **Optional Board Client (`docs/client/`):** [Client Overview](client/README.md) · [Client Architecture](client/architecture.md) · [Client Build Contract](client/build.md) · [Usage Scenarios](client/scenarios.md)
- **Acceptance & Qualification (`docs/acceptance/`):** [Acceptance Episodes](acceptance/episodes.md) · [Founder First Shift](acceptance/first-shift/spec.md) · [Hired-Agent Continuity](acceptance/hired-agent-continuity/spec.md) · [Execution Parity](acceptance/execution-parity/spec.md) · [Net-Return Evaluation](acceptance/net-return/spec.md) · [Recursive Learning Evaluation](acceptance/recursive-learning/spec.md)

---

## 5. Historical Change Records

Immutable per-change engineering records under `docs/engineering/flow-*/spec.md`, `docs/engineering/repository-bootstrap/spec.md`, and `docs/engineering/baseline-v1.*.sha256` are retained as historical audit provenance for prior engineering milestones and are superseded as normative architecture by **[`SPEC.md`](SPEC.md)**.
