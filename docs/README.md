# Sourdough Architecture & Specification Wiki

Welcome to the canonical evergreen specification for **Sourdough** (*put the dough to work*) — **AI Native Company OS**.

Every document here obeys one strict top-down governing order:
**[`TASTE.md`](../TASTE.md)** *(Operating Mental Model)* -> **[`WHITEPAPER.md`](../WHITEPAPER.md)** *(Purpose, Five Core Laws & Non-Goals)* -> **[`PRINCIPLES.md`](../PRINCIPLES.md)** *(Eight Universal Design Principles)* -> **this Wiki & Executable Verification Gates**.

---

## Architectural Separation at a Glance

Sourdough isolates a **physically sovereign single-company Node & swappable Agent Runtime Engine** cleanly beneath its unique **0->1 AI-Native Company OS**:

| Domain | Owning Layer | What Lives Here |
|---|---|---|
| **Architecture & Vocabulary** | Cross-cutting (`foundation/`) | [System Architecture](architecture/system.md) · [Glossary & Naming Canon](architecture/glossary.md) |
| **Sovereign Platform** | `platform/` | [Sovereign Company Isolation & Switching](platform/sovereignty.md) · [Operational Storage & SQLite WAL Schema](platform/storage.md) · [Git Workspace & Branches](platform/workspace.md) |
| **Agent Runtime Engine** *(Swappable)* | `runtime/` | [SessionRunner & Provider-Native LlmGateway](agent-runtime/harness.md) · [Durable Sessions & Parallelism](agent-runtime/sessions.md) · [Air-Gapped Zero-Secret Sandboxes](agent-runtime/sandbox.md) · [Git Memory & Live Search](agent-runtime/memory.md) · [Autonomous Continual Learning & `agentskills.io` Skills](agent-runtime/learning.md) |
| **Zero-Trust Security** | `security/` | [Sovereign Device Identity, E2EE Access & Secrets](security/identity-and-secrets.md) · [Outbound Gateway & Connectors](security/gateway.md) · [Deterministic Policy, Human Stops & Audit](security/policy-and-audit.md) |
| **Sourdough Company OS** *(Unique 0->1)* | `company/` | [Company Operating Model](company-os/operating-model.md) · [Orchestration, Merge Gate & OS Monitoring](company-os/orchestration.md) · [Calm 99%-Absence Human Experience](company-os/experience.md) |
| **Reference & Verification** | `api/` · Ops · CI | [Headless API, CLI & Tool Catalog](reference/api-and-cli.md) · [Deployment Profiles, Repository Boundaries & Portability](reference/deployment.md) · [Verification, CI/CD & Engineering Workflow](reference/verification.md) |
| **Active RFCs** | Pre-merge only | [Proposed RFCs](rfcs/README.md) |

---

## Reading Paths by Role

### Founder / Company Operator
1. [Whitepaper](../WHITEPAPER.md) — Why an AI-Native Company needs its own operating layer.
2. [Sovereign Company Isolation & Switching](platform/sovereignty.md) — How every `Company` runs physically isolated while letting one founder switch seamlessly across local, self-hosted, and dedicated 24/7 cloud boxes.
3. [Company Operating Model](company-os/operating-model.md) — `Charter` (`COMPANY.md`), `.sourdough/**`, `Members`, `Agents`, and single-owner `Tasks`.
4. [Orchestration, Merge Gate & OS Monitoring](company-os/orchestration.md) — `$0`-idle autonomy, deterministic `$0`-LLM `Merge Gate`, organic peer/clean-room verification, 1-click `[Undo]`, deterministic OS monitoring & upward `Findings`.
5. [Calm 99%-Absence Human Experience](company-os/experience.md) — 99%-absence silence & time-compressed `Briefing`, anti-interruption & asynchronous taste calibration, honest `Presence`, single-company switch, and 5-second 4-stop `Proposals` (`Approve · Steer · Reject` & `[Reconcile]`).
6. [Deterministic Policy, Human Stops & Audit](security/policy-and-audit.md) — Hard spend ceilings, 4 Human Stops, and `0ms` `Company Pause`.

### Core & Runtime Engineer
1. [System Architecture](architecture/system.md) — Two-layer stack, 3-tier runtime topology, 5 invariants, Six Swappable Ports, and 6-layer acyclic DAG.
2. [Glossary & Naming Canon](architecture/glossary.md) — Canonical terms, prefixed IDs, exact integer units, and synonym lock.
3. [Operational Storage & SQLite WAL Schema](platform/storage.md) & [Git Workspace](platform/workspace.md) — Dedicated per-company SQLite 3.45+ WAL schema (`BEGIN IMMEDIATE`, `STRICT`, append-only triggers) and Git atomic single-commit CAS merges/reverts.
4. [Agent Runtime Engine](agent-runtime/harness.md) — Continue through [Sessions](agent-runtime/sessions.md), [Sandboxes](agent-runtime/sandbox.md), [Memory](agent-runtime/memory.md), and [Autonomous Learning](agent-runtime/learning.md).
5. [Zero-Trust Security](security/identity-and-secrets.md) — Continue through [Gateway & External Actions](security/gateway.md) and [Policy & Audit](security/policy-and-audit.md).
6. [Verification, CI/CD & Engineering Workflow](reference/verification.md) — Six mechanical gates, `sourdough-contracts`, two-stage Core -> Downstream Box CI/CD, and RFC fold-and-delete lifecycle.

### Infrastructure / Adapter / Connector Engineer
1. [System Architecture §4](architecture/system.md#4-open-core-boundary--six-swappable-infrastructure-ports) — Open-Core boundary and the Six Swappable Infrastructure Ports.
2. [Deployment Profiles, Repository Boundaries & Portability](reference/deployment.md) — Local-first `sourdough up`, Self-Hosted VPS/BYOC, vendor-neutral Dedicated Box & Blind `E2EE` Relay contract, and split-brain-safe `export`/`import`/`move`.
3. [Outbound Gateway & Connectors](security/gateway.md) — MCP (including zero-secret Isolated Browser servers), HTTP/OpenAPI, external HTTPS Git, Channels, SSRF pinning, and query-first reconciliation.
4. [Headless API, CLI & Tool Catalog](reference/api-and-cli.md) — Exact device-signed `/api/v1` endpoints, error envelope, pagination, CLI parity, and built-in `Tool` primitives.
