# Sourdough Product & System Intent (`intent.md`)

Document Class: **Normative Product Intent** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](SPEC.md) · [Core OS Zero-Base Design](engineering/core-os-design.md) · [Architecture Overview](architecture.md) · [Documentation Index](README.md) · [Glossary](glossary.md) · [Delivery Lifecycle](engineering/lifecycle.md)

---

## 1. Mission & Falsifiable Operating Hypothesis

### 1.1 Organizational Mission
Sourdough is an industry-neutral autonomous operating system for AI-staffed organizations (`1 Instance = 1 Company = 1 Repo`). It separates an **industry-neutral Core Company OS**—owning institutional identity, governance charter (`/repo/CHARTER.md`), dynamic policy-based authorization with permissions boundaries, event-driven shift orchestration, unified work-centric collaboration (`work_items`, `work_entries`, `work_relations`), single-repo Git custody (`/repo` with `company/` & per-employee `agents/<id>/`), dual-plane observability and security auditing, corporate double-entry accounting, and idempotent external obligations—from **independently operated external services** (email, calendars, SaaS APIs, Remote MCP servers, or standalone execution engines) attached strictly through Core-owned `ConnectorAdapter` SPI contracts implemented outside `src/sourdough/` in the independent top-level `external/` plugin package (`entry_points(group="sourdough.connectors")`).

### 1.2 Falsifiable Operating Hypothesis
The operating hypothesis is that autonomous employee `Agent`s—operating under strict server-enforced authority, kernel-isolated execution, organizational Separation of Duties, state-driven work coordination, and durable institutional custody—can reliably decompose concise executive mandates, collaborate, verify deliverables with executable evidence, execute bounded external work, maintain accurate financial books, and compound institutional operating procedures without continuous human micromanagement or manual crash recovery.

- **Minimal Human Direction:** Human `Board` operators SHOULD express purpose, mandate, and governance boundaries concisely rather than micromanaging staffing mechanics, file paths, or multi-step peer handoffs. Authoritative company state transitions (`WorkItem` DAGs, independent review gates, and scheduled consolidation) MUST carry routine coordination end-to-end and escalate to the `Board` strictly on exceptions, policy ceilings, or irreversible approvals.
- **Domain Neutrality First:** Core Company OS capabilities MUST operate identically across diverse business domains (software engineering, research, customer operations, finance, content, or quantitative execution) with zero domain tables or domain-specific logic inside Core.
- **Evidence Over Assertion:** Organizing a company around autonomous employees is a falsifiable hypothesis, not an assumed outcome. Operational claims MUST be verified against authoritative state transitions (`StateStore`, `RepoStore`, deterministic Plane 2 verification receipts, or independent external receipts), never solely by model prose or exit code `0`.

---

## 2. Design Principles Governing Product Realization

| Requirement | Operational Force | Normative System Consequence |
|---|---|---|
| **Unattended Institutional Continuity** | Interactive sessions close, workstations sleep, and processes crash mid-action. | Authoritative state, authorization, and recovery MUST reside in a headless `Single-Writer Control Plane` (**Plane 1**). Optional client UIs MUST NOT be a runtime dependency (`ADR-01`, `ADR-07`). |
| **Environment Parity & Multi-Instance Isolation** | Operating independent company instances concurrently on one host or across clusters without state or credential bleed is mandatory for safe verification and rollout. | Sourdough MUST ship as **Immutable OCI Images** with **Externalized Configuration** (`deploy/`) and **Zero Ambient Host State**, eliminating host-global paths or shared secret scopes (`ADR-02`, `ADR-06`). |
| **Fail-Closed Execution Containment** | Autonomous employees run arbitrary scripts, tools, and coding/MCP agents against company workflows. | All untrusted employee compute and repo verification commands MUST execute across a separate network/process namespace behind kernel-enforced `SandboxRuntime` boundaries (**Plane 2**), with zero host mounts, zero raw secrets, and default-deny L7 egress (`ADR-03`). |
| **Durable Custody Independent of Compute** | Containers are ephemeral, models evolve, and employees are hired, upgraded, or retired. | Single-repo Git custody (`RepoStore`, **Plane 3** — `LocalGitRepoStore` default, `GitHubRepoStore` swappable) MUST serve as sole file SSOT for `/repo` (`company/` & `agents/<id>/`), while `StateStore` retains authoritative locks, live org roster, authorization, collaboration, outbox receipts, security audit, and accounting (`ADR-04`, `ADR-09`, `ADR-22`). |
| **State-Driven Coordination & Bounded Context** | Chat-driven agent ping-pong and container-lifetime transcripts cause quadratic token inflation, context degradation, and coordinator bottlenecks. | Authoritative `WorkItem` state transitions carrying bounded minimum viable context MUST drive routine execution, while working sessions remain scoped to tasks and bounded by profile-proportional context rollover so prompt-cache efficiency and unit economics scale with headcount. |
| **Compounding Institutional Learning & Checks** | Ephemeral shift logs alone repeat past mistakes, while informal peer chat invites rubber-stamping or self-approval. | Guardrailed `Memory Consolidation` MUST distill verified shift receipts into versioned employee memory and procedural skills, while Plane 1 enforces independent review Separation of Duties and atomic deliverable publication. |
| **Strict Dependency Inversion & Proxy Containment** | External integrations and action catalogs grow over time without destabilizing Core OS or widening sandbox egress. | Plane 2 communicates exclusively with Plane 1's internal `:8000` `sandbox_proxy` (Stateless `/v1/actions*` for `sd` CLI & `sourdough_client`, transparent LLM Proxy, single-repo Git Smart HTTP Proxy with native `pre-receive` gate) via short-lived `ShiftToken`s, isolated at the TCP layer from `:8080` `admin_ingress` (`ADR-05`, `ADR-16`, `ADR-23`). External adapters live strictly in `external/` behind `foundation/contracts/connector.py` (`ADR-13`). |

---

## 3. Institutional Custody vs. Employee Execution

1. **Company Custody:** The Company permanently owns its `/repo/CHARTER.md`, `RuntimeConfig`, `policies`/`policy_bindings`, `Operational Pause` state, `work_items`/`work_entries`/`work_relations`, `connectors`/`connector_outbox`, `audit_log`, corporate `Ledger` & `usage_records`, and single company Git repository `/repo` (`company/` & `agents/<id>/`).
2. **Employee Continuity, Immutable Personal Identity & Decoupled Execution Profiles:** Each `Agent` is a persistent organizational employee whose permanent identity (`agent_id`, unique personal identity, distinct visual representation, and immutable `(adapter, provider)`) is decoupled from its mutable free-form organizational `role` (purely descriptive, never used for authorization) and Control-Plane-governed `mission`. Self-owned instructions, memory, and skills reside in `/repo/agents/<id>/`, and authority is governed strictly by `policy_bindings`. Reusable `ExecutionProfile` compute tiers allow same-provider model/tier selection and upgrades without discarding the employee; every executed `Shift` records an immutable resolved `execution_profile_snapshot_json` for audit and evaluation fidelity (`ADR-08`, `ADR-10`, `ADR-18`).
3. **Organizational Checks & Balances:** Core OS hardcodes zero organizational role enums (`REQ-CORE-02`). External Day-0 company starter bundles (`templates/founding/`) establish Separation of Duties via ordinary `agents` records, `/repo/agents/<id>/` directories, and disjoint `policy_bindings` (e.g., Executive vs. Finance/Accounting employees, `ADR-15`, `ADR-21`).
4. **Auditability Upon Human Return:** Authoritative Control Plane records MUST answer who initiated each shift and action, which policies applied, which external receipt confirmed each mutation, what costs and settled revenues resulted in the General Ledger, and what unresolved reconciliations remain.

---

## 4. Falsifiable Proof Hierarchy & Non-Claims

Architectural intent and passing unit tests do not establish operational or economic proof. Claims are strictly tiered:

| Verification Tier | Falsifiable Question | Independent Verification Oracle | Explicitly Not Established |
|---|---|---|---|
| **Tier 1: Runtime Isolation & Core Contracts** | Do the 3-Plane topology, 5 Pluggable Ports, Dual-Listener Proxy (`:8000`/`:8080`), 19-table Core OS, strict DIP boundaries, and multi-instance isolation hold under faults? | Offline deterministic unit, contract, and `Hypothesis` suites (`$0` CI via `tests/fakes/` & `tests/contracts/`) followed by live co-located `OpenShell` / `Docker` canaries ([SPEC.md §10](SPEC.md#10-falsifiable-qualification-matrix--phased-delivery)). | Model judgment quality or domain profitability. |
| **Tier 2: Unattended Continuity & External Reconciliation** | Can autonomous employees collaborate, execute a bounded external test action through an `external/` `ConnectorAdapter`, survive abrupt Control Plane crash mid-flight, reconcile exactly once, and continue unattended? | Live multi-agent continuity & crash-reconciliation trials ([Development Roadmap §3](engineering/development-roadmap.md#3-organizational--workload-qualification-ladder-post-phase-2)). | Optimal strategy quality or positive net return. |
| **Tier 3: Cost-Inclusive Corporate Economics** | Does the organization produce accurate, reconciled P&L and Trial Balance (`revenue:operations` minus `expense:ai:api_usage`, `expense:ai:subscription`, and `expense:external:fees`) and outperform a frozen incumbent on an open-ended verifiable workload? | Reconciled General Ledger + `usage_records` close and matched-window comparative evaluation (`Q4`). | Simulated test performance is not live execution. |
| **Tier 4: Recursive Procedural Improvement (RSI)** | Does a revised improvement procedure generate measurably superior skills or methods on unseen held-out tasks under matched controls? | Held-out evaluation comparing revised vs. frozen improvement procedures (`evals/`, `Q5`). | Model upgrades or larger memory volume do not prove RSI. |
