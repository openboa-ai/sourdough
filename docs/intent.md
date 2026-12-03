# Sourdough Product & System Intent (`intent.md`)

Document Class: **Normative Product Intent** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](SPEC.md) · [Core OS Zero-Base Design](engineering/core-os-design.md) · [Architecture Overview](architecture.md) · [Documentation Index](README.md) · [Glossary](glossary.md) · [Delivery Lifecycle](engineering/lifecycle.md)

---

## 1. Mission & Falsifiable Operating Hypothesis

### 1.1 Organizational Mission
Sourdough is an industry-neutral autonomous operating system for AI-staffed organizations (`1 Instance = 1 Company`). It separates an **industry-neutral Core Company OS**—owning institutional identity, governance charter (`/company/CHARTER.md`), dynamic policy-based authorization with permissions boundaries, event-driven shift orchestration, threaded team collaboration and work boards, remote Git-backed `/agent` and `/company` custody, dual-plane observability and security auditing, corporate double-entry accounting, and idempotent external obligations—from **independently operated external services** (email, calendars, SaaS APIs, Remote MCP servers, or standalone execution engines) attached strictly through Core-owned `ConnectorAdapter` contracts implemented outside `company/` in `src/sourdough/external/`.

### 1.2 Falsifiable Operating Hypothesis
The operating hypothesis is that autonomous employee `Agent`s—operating under strict server-enforced authority, kernel-isolated execution, organizational Separation of Duties, and durable institutional custody—can reliably plan, collaborate, execute bounded external work, maintain accurate financial books, and improve operating procedures without continuous human micromanagement or manual crash recovery.

- **Domain Neutrality First:** Core Company OS capabilities MUST operate identically across diverse business domains (software engineering, research, customer operations, finance, content, or quantitative execution) with zero domain tables or domain-specific logic inside Core.
- **Evidence Over Assertion:** Organizing a company around autonomous employees is a falsifiable hypothesis, not an assumed outcome. Operational claims MUST be verified against authoritative state transitions (`StateStore`, `RepoStore`, or independent external receipts), never solely by model prose or exit code `0`.

---

## 2. Design Principles Governing Product Realization

| Requirement | Operational Force | Normative System Consequence |
|---|---|---|
| **Unattended Institutional Continuity** | Interactive sessions close, workstations sleep, and processes crash mid-action. | Authoritative state, authorization, and recovery MUST reside in a headless `Single-Writer Control Plane` (**Plane 1**). Optional client UIs MUST NOT be a runtime dependency (`ADR-01`, `ADR-07`). |
| **Environment Parity & Multi-Instance Isolation** | Operating independent company instances concurrently on one host or across clusters without state or credential bleed is mandatory for safe verification and rollout. | Sourdough MUST ship as **Immutable OCI Images** with **Externalized Configuration** (`deploy/`) and **Zero Ambient Host State**, eliminating host-global paths or shared secret scopes (`ADR-02`, `ADR-06`). |
| **Fail-Closed Execution Containment** | Autonomous employees run arbitrary scripts, tools, and coding/MCP agents against company workflows. | All untrusted employee compute MUST execute across a separate network/process namespace behind kernel-enforced `SandboxRuntime` boundaries (**Plane 2**), with zero host mounts, zero raw secrets, and default-deny L7 egress (`ADR-03`). |
| **Durable Custody Independent of Compute** | Containers are ephemeral, models evolve, and employees are hired, upgraded, or retired. | Remote Git hosting (`RepoStore`, **Plane 3**) MUST serve as Single Source of Truth for `/agent` and `/company`, while `StateStore` retains authoritative locks, authorization, collaboration, outbox receipts, security audit, and accounting (`ADR-04`, `ADR-09`). |
| **Strict Dependency Inversion & Proxy Containment** | External integrations and tool catalogs grow over time without destabilizing Core OS or widening sandbox egress. | Plane 2 communicates exclusively with Plane 1's internal `:8000` `sandbox_proxy` (Stateless `POST /mcp`, transparent LLM Proxy, Git Smart HTTP Proxy) via short-lived `ShiftToken`s, isolated at the TCP layer from `:8080` `admin_ingress` (`ADR-05`, `ADR-16`). External adapters live strictly in `external/` behind `foundation/contracts/connector.py` (`ADR-13`). |

---

## 3. Institutional Custody vs. Employee Execution

1. **Company Custody:** The Company permanently owns its `/company/CHARTER.md`, `RuntimeConfig`, `policies`/`policy_bindings`, `Operational Pause` state, `channels`/`messages`/`work_items`, `connectors`/`connector_outbox`, `audit_log`, corporate `Ledger` & `usage_records`, and `/agent` & `/company` Git repositories.
2. **Employee Continuity & Decoupled Execution Profiles:** Each `Agent` is a persistent organizational employee whose identity, KPI, skills, and memory reside in `/agent` and whose authority is governed by `policy_bindings`. Updating an employee's reusable `ExecutionProfile` (model, adapter, or compute tier) preserves employee continuity while recording an immutable `execution_profile_snapshot_json` on every executed `Shift` (`ADR-08`).
3. **Organizational Checks & Balances:** Core OS hardcodes zero organizational role enums (`REQ-CORE-02`). Company bootstrap starter templates establish Separation of Duties via ordinary `agents` records, `/agent` repos, and disjoint `policy_bindings` (e.g., Executive vs. Finance/Accounting employees, `ADR-15`).
4. **Auditability Upon Human Return:** Authoritative Control Plane records MUST answer who initiated each shift and action, which policies applied, which external receipt confirmed each mutation, what costs and settled revenues resulted in the General Ledger, and what unresolved reconciliations remain.

---

## 4. Falsifiable Proof Hierarchy & Non-Claims

Architectural intent and passing unit tests do not establish operational or economic proof. Claims are strictly tiered:

| Verification Tier | Falsifiable Question | Independent Verification Oracle | Explicitly Not Established |
|---|---|---|---|
| **Tier 1: Runtime Isolation & Core Contracts** | Do the 3-Plane topology, 5 Pluggable Ports, Dual-Listener Proxy (`:8000`/`:8080`), 20-table Core OS, strict DIP boundaries, and multi-instance isolation hold under faults? | Offline deterministic unit, contract, and `Hypothesis` suites (`$0` CI via `tests/fakes/` & `tests/contracts/`) followed by live co-located `OpenShell` / `Docker` canaries ([SPEC.md §10](SPEC.md#10-falsifiable-qualification-matrix--phased-delivery)). | Model judgment quality or domain profitability. |
| **Tier 2: Unattended Continuity & External Reconciliation** | Can autonomous employees collaborate, execute a bounded external test action through an `external/` `ConnectorAdapter`, survive abrupt Control Plane crash mid-flight, reconcile exactly once, and continue unattended? | Live multi-agent continuity & crash-reconciliation trials ([Development Roadmap §3](engineering/development-roadmap.md#3-organizational--workload-qualification-ladder-post-phase-2)). | Optimal strategy quality or positive net return. |
| **Tier 3: Cost-Inclusive Corporate Economics** | Does the organization produce accurate, reconciled P&L and Trial Balance (`revenue:operations` minus `expense:ai:api_usage`, `expense:ai:subscription`, and `expense:external:fees`) and outperform a frozen incumbent on an open-ended verifiable workload? | Reconciled General Ledger + `usage_records` close and matched-window comparative evaluation (`Q4`). | Simulated test performance is not live execution. |
| **Tier 4: Recursive Procedural Improvement (RSI)** | Does a revised improvement procedure generate measurably superior skills or methods on unseen held-out tasks under matched controls? | Held-out evaluation comparing revised vs. frozen improvement procedures (`evals/`, `Q5`). | Model upgrades or larger memory volume do not prove RSI. |
