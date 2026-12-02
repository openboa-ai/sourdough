# Sourdough Product & System Intent (`intent.md`)

Document Class: **Normative Product Intent (v2)** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](SPEC.md) · [Architecture Overview](architecture.md) · [Documentation Index](README.md) · [Glossary](glossary.md) · [Development Lifecycle](engineering/lifecycle.md)

---

## 1. Mission & Falsifiable Operating Hypothesis

### 1.1 Organizational Mission
Sourdough is an autonomous operating system for an AI-staffed company. The platform separates an **industry-neutral Core Company OS**—owning institutional identity, governance mandates, authorization boundaries, work orchestration, personal and shared workspaces, double-entry corporate accounting, and durable external obligations—from **pluggable Business Domain plugins**, beginning with quantitative trading (`trading`).

For the initial `trading` domain, the business objective is to earn positive long-term **company-net return** on invested capital within Board-established risk and operating-cost bounds, without continuous human work assignment, routine trade approval, or manual crash recovery. Company-net accounting MUST include all corporate operating costs (model inference, data feeds, infrastructure, and execution fees), not merely gross trading P&L.

### 1.2 Falsifiable Operating Hypothesis
The operating hypothesis is that autonomous employee `Agent`s—operating under strict server-enforced authority, kernel-isolated execution, and durable institutional custody—can perform the research, software engineering, risk supervision, and operational judgment traditionally performed by human staff at a quantitative investment firm, including authoring and supervising deterministic trading programs.

- **Attribution of Deterministic Execution:** Company-owned programs executing admitted orders without per-order model inference remain outputs of the autonomous organization, subject to the same admission, ledger, and reconciliation invariants.
- **Evidence Over Assertion:** Organizing a firm around autonomous employees is the hypothesis, not the proven outcome. Any proposed operational, strategic, or procedural revision MUST outperform the frozen incumbent under matched risk and budget constraints before replacing it. Substituting a stronger foundation model creates a distinct employee candidate; it neither inherits authority nor constitutes proof of systematic self-improvement without comparative evidence.

---

## 2. Design Principles Governing Product Realization

Every structural choice in [SPEC.md](SPEC.md) follows directly from five operational requirements of an unattended autonomous organization:

| Requirement | Operational Force | Normative System Consequence |
|---|---|---|
| **Unattended Institutional Continuity** | Interactive sessions close, operator workstations sleep, and processes crash mid-action. | Authoritative state, authorization, and recovery MUST reside in a headless `Single-Writer ACID Actor` (**Plane 1: Control Plane**). The optional Board Client MUST NOT be a runtime dependency (`ADR-01`, `ADR-07`). |
| **Environment Parity & Multi-Instance Isolation** | Operating independent company instances concurrently on one host or across clusters without state or credential bleed is mandatory for safe verification and rollout. | Sourdough MUST ship as **Immutable OCI Artifacts** with **Externalized Configuration** (`deploy/`) and **Zero Ambient Host State**, eliminating deployment-environment code branches and host-global paths or secret stores (`ADR-02`, `ADR-06`). |
| **Fail-Closed Execution Containment** | Autonomous employees execute arbitrary scripts, toolchains, and CLI agents against company workflows. | All untrusted employee compute MUST execute across a separate network/process namespace behind kernel-enforced `SandboxRuntime` boundaries (**Plane 3: Execution Plane**), with zero shared host filesystem mounts, zero raw secrets, and default-deny L7 egress (`ADR-03`). |
| **Durable Custody Independent of Compute** | Containers are ephemeral, hosts fail, and employees are hired, reassigned, or retired. | Remote Git hosting (`RepoStore`, **Plane 4**) MUST serve as Single Source of Truth for `/desk` and `/workspace`, while `StateStore` retains authoritative obligations, accounting, and audit lineage. A successor recovers company assets and pending duties without inheriting another employee's private credentials or local machine (`ADR-04`). |
| **Scalable, Mediated Capability Access** | Autonomous organizations grow to hundreds of internal and domain capabilities while remaining bounded by model context and latency limits. | All Execution-Plane callbacks MUST traverse one authenticated **Unified ASGI Ingress** supporting Progressive Capability Discovery (`Code Mode`), Streamable HTTP MCP, and proxied inference under short-lived, instantaneously revocable `ShiftToken`s (`ADR-05`). |

---

## 3. Institutional Custody vs. Employee Execution

Sourdough enforces an unambiguous ownership boundary between the **Company** (continuing legal/operational entity) and the **Employee** (`Agent`, accountable decision-maker):

1. **Company Custody:** The Company permanently owns its `Charter`, principals, `Role`/`Grant` policy, `Pause` holds, double-entry `Ledger`, `Inbox` leases, `Channel` history, `Approval` records, published `Artifact`s, `/desk` and `/workspace` repositories, external `Connector` credentials, and open external obligations.
2. **Employee Accountability:** Each `Agent` operates under an explicit `principal_id` and pinned execution profile (`runtime`, `adapter`, `provider`, `model`). Restarting a container or resuming a session on the same binding preserves the `Agent`; assigning a different execution profile creates a distinct `Agent` requiring an explicit, recorded handoff to transfer duties.
3. **Auditability Upon Board Return:** When the `Board` inspects the organization after unattended operation, authoritative Control Plane projections MUST answer: who claimed each duty, what point-in-time evidence was available, which action or justified inaction was chosen, what external venue or service independently confirmed, what costs and exposures resulted, and who owns the next scheduled obligation or unresolved reconciliation.

---

## 4. Falsifiable Proof Hierarchy & Non-Claims

Architectural intent and passing unit tests do not establish economic or operational proof. Claims are strictly tiered and independently verifiable:

| Verification Tier | Falsifiable Question | Independent Verification Oracle | Explicitly Not Established |
|---|---|---|---|
| **Tier 1: Runtime Isolation & Core Contracts** | Do the 4-Plane topology, 5 Pluggable Ports, `RuntimeConfig` CAS, fail-closed `SandboxRuntime`, `RepoStore` sync, and multi-instance isolation hold under faults? | Offline deterministic contract suite (`$0` CI via `tests/fakes/`) followed by live co-located `OpenShell` / `Docker` canary runs ([SPEC.md §10](SPEC.md#10-falsifiable-qualification-matrix--phased-delivery)). | Strategy edge, model judgment quality, or financial profitability. |
| **Tier 2: Unattended Continuity & Recovery** | Can an autonomous employee research, admit a bounded paper action, survive abrupt Control Plane crash mid-flight, reconcile exactly once, and execute its next judgment unattended? | [First connected paper trade](engineering/flow-delivery/goal-01-04.md), [Founder resilience trial](acceptance/first-shift/spec.md), and [Hired-Agent continuity trial](acceptance/hired-agent-continuity/spec.md). | Optimal decision quality across regimes or positive net return. |
| **Tier 3: Company-Net Economics** | Does the unattended organization earn positive return after all trading and corporate operating costs, and does a candidate operating revision outperform the frozen incumbent? | [Net-return evaluation](acceptance/net-return/spec.md) comparing candidate against frozen incumbent under identical risk bounds, complete cost coverage, and cash opportunity-cost reference. | A smaller loss is not profitability; simulated paper performance is not realized live execution. |
| **Tier 4: Recursive Procedural Improvement (RSI)** | Does a revised improvement procedure generate measurably superior skills or methods on unseen held-out tasks at matched budgets? | [Recursive learning evaluation](acceptance/recursive-learning/spec.md) comparing revised vs. frozen improvement procedures on disjoint held-out benchmarks. | Model upgrades, larger memory volume, or a single profitable trading window do not prove RSI. |

---

## 5. Initial Business Domain Scope (`trading`)

When the opt-in `trading` `DomainPlugin` is active:

- **Three-Tier Execution Isolation:** Trading state is strictly partitioned across `agent_sandbox` (per-agent experimental book), `company_paper` (company-level simulated execution against synthetic or read-only live market observations), and `company_live` (real external venue execution). Reading live market data MUST NEVER grant live order authority.
- **Live Capital Promotion Gate:** Promoting a strategy or account to `company_live` MUST remain blocked until independent [venue qualification](company/profiles/quant/trading/venue-qualification/intent.md), zero-position-copy migration (`positions_copied = 0`), clean open-order state, and explicit `Board` promotion are recorded. Binance BTC futures is the initial external target market; initial qualification runs exclusively against isolated synthetic funds and simulated venues.
- **Core Independence Invariant:** Core Company OS workflows—founding, hiring, RBAC, messaging, approvals, `/desk` and `/workspace` custody, accounting, and crash recovery—MUST pass completely with zero trading domain plugins installed.
