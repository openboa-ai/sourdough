# Sourdough Documentation Index

Document Class: **Canonical Navigation Map** · Start with **[Product & System Intent (`intent.md`)](intent.md)** and **[System Specification (`SPEC.md`)](SPEC.md)**.

---

## 1. Normative Architecture & Product Suite

| Document | Normative Scope |
|---|---|
| **[`intent.md`](intent.md)** | **Authoritative Product Intent:** Industry-neutral mission, institutional custody vs. employee execution boundaries, and four-tier falsifiable proof hierarchy. |
| **[`SPEC.md`](SPEC.md)** | **Authoritative System Specification:** `ADR-01`..`ADR-21`, Three-Plane architecture, immutable OCI packaging (`deploy/`), multi-instance isolation & environment parity, 5 Pluggable Infrastructure Ports + Dual-Listener Control Plane Proxy (`:8000`/`:8080`), `RuntimeConfig` (CAS + RFC 7396), Single-Writer `/agent` & shared `/company`, Shift state machine, and qualification matrix. |
| **[`engineering/core-os-design.md`](engineering/core-os-design.md)** | **Zero-Base Core Company OS Design (Locked):** Complete 20-table Core OS specification (`ADR-08`..`ADR-16`: `1 Instance = 1 Company`, Git vs. ACID DB partition, 3-table Policy Engine, `Operational Pause`, `EventTransport` + `Event Router` & `Scheduler`, 5-table Collaboration, strict DIP `ConnectorAdapter` + `ConnectorService`, Dual-Plane OTel + `audit_log`, 4-table General Ledger & `usage_records`, and execution parity). |
| **[`engineering/agent-design.md`](engineering/agent-design.md)** | **Agent Internal Architecture & Operating Model (Locked):** Employee-side zero-base design (`ADR-17`..`ADR-21`, `REQ-AGT-01..10`): 2-layer harness context split (Company Global/System Layer vs. 100% employee-owned `/agent`), immutable provider identity, unified ACP single adapter (`acpx --ttl 0`), warm-sandbox sessions & 3-mode Steer, Git-native file memory & guardrailed `Memory Consolidation`, intra-shift Tool-Repeat Guard, 4-tier self-modification safety, and role-free Day-0 Founding Starter Kit. |
| **[`architecture.md`](architecture.md)** | Structural overview mapping `ADR-01`..`ADR-21` onto the Three-Plane runtime, 5 pluggable ports, Dual-Listener Proxy, `external/` DIP boundary, and authority invariants. |
| **[`engineering/implementation-architecture.md`](engineering/implementation-architecture.md)** | Strict DIP package topology (`foundation/contracts/` + mutually disjoint `runtime/`, `agent/`, `company/`, `external/`), `deploy/` OCI layout, hash-pinned dependency contract, and storage transaction rules. |
| **[`engineering/shift-protocol.md`](engineering/shift-protocol.md)** | Separate-plane Execution Plane contract, 10-step Shift protocol, Stateless Streamable HTTP MCP mediation, startup reconciliation, and qualification ladder. |
| **[`engineering/code-standards.md`](engineering/code-standards.md)** | Code-level design patterns, 4 mechanical CI gates (`ruff`, strict typing, AST import guard, `pytest`/contracts/`Hypothesis`), dual deterministic vs. non-deterministic discipline, and the agentic SDLC loop. |
| **[`glossary.md`](glossary.md)** | Stratified Domain Layer vs. Systems & Infrastructure vocabulary enforced across specifications, APIs, and code. |
| **[`conventions.md`](conventions.md)** | RFC 2119 specification rules, mandatory ADR rationale structure, ownership organization, and boundary review criteria. |
| **[`engineering/lifecycle.md`](engineering/lifecycle.md)** | Stage-gated engineering delivery controls and evidence non-substitution rules. |
| **[`engineering/development-roadmap.md`](engineering/development-roadmap.md)** | Phased delivery sequence (`Phase 1A/1B`..`Phase 4`) and domain-neutral qualification ladder (`Q1`..`Q5`). |
| **[`engineering/work-packages.md`](engineering/work-packages.md)** | Concrete Phase 1–4 implementation slices (`WP-P1.1`..`WP-P1.7`) mapped to specifications and verification oracles. |

---

## 2. System Hierarchy

```text
Sourdough
├─ Plane 1: Control Plane (sourdough-server — 1 Instance = 1 Company, Single-Writer Control Plane)
│  ├─ Core Company OS (20-Table Zero-Base Modular Core — engineering/core-os-design.md):
│  │    Agents · Dynamic Policy Engine · Operational Pause · Event Router & Scheduler
│  │    Collaboration · ActionGateway · ConnectorService · AuditService · Corporate Ledger & Usage
│  ├─ Shift Orchestration (CompanyDispatcher + AgentRunner via foundation/contracts/execution.py)
│  ├─ 5 Pluggable Infrastructure Ports: SandboxRuntime · RepoStore · StateStore · SecretStore · EventTransport
│  ├─ Dual-Listener Control Plane Proxy (runtime/proxy/: :8000 sandbox_proxy | :8080 admin_ingress)
│  └─ Strictly Isolated External Adapters (src/sourdough/external/: implements foundation/contracts/connector.py)
├─ Plane 2: Execution Plane (SandboxRuntime — OpenShell default | Docker OCI | Cloud Sandboxes; mounts /agent & /company)
├─ Plane 3: Repository Plane (RepoStore — GitHub default | GenericGit | Cloud Artifacts)
└─ Optional Presentation Tier: Board Client SPA (decoupled consumer of :8080 Admin API; deferred to Phase 3)
```
