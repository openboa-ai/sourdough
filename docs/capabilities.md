# Sourdough Capability & Situation Catalog

Document Class: **Normative Capability Index (v2)** · [System Specification (`SPEC.md`)](SPEC.md) · [Documentation Index](README.md#system-hierarchy) · [Eight Architecture Views](views.md) · [Design Conventions](conventions.md)

For organizational flows spanning hiring, shift execution, collaboration, trading, recovery, learning, net return, and offboarding, see the [Company, Employee & Trading Operating Model](company-agent-quant.md). Each operational family below indexes the owning intents and specifications without duplicating their normative rules.

---

<a id="mandate"></a>

## 1. Establish Governance, Configuration & Inspection

**Owner:** `Company` (Plane 1: Control Plane). Mandates, authorization grants, and non-secret `RuntimeConfig` settings are created, queried, or amended strictly through validated Control Plane contracts (`base_hash` CAS, RFC 7396 Merge Patch, `SecretRef` validation). Autonomous staff continue operating while the `Board` is offline.

- Core Systems: [Found or amend the company](company/systems/organization/found-company/intent.md)
- Core Systems: [Authenticate and authorize principals](company/systems/authority/authorize-actor/intent.md)
- Core Systems: [Revoke authority and fence active access](company/systems/authority/revoke-access/intent.md)
- Runtime Configuration & Packaging: [RuntimeConfig CAS/RFC 7396 & SecretStore (`SPEC.md §6.6, §7`)](SPEC.md#7-runtimeconfig-sourdough_data_dirconfigjson-specification)
- Trading Domain: [Suspend new investment risk](company/profiles/quant/trading/board-control/intent.md)
- Optional Client: [Inspect authorized company state](client/inspect/intent.md)
- Optional Client: [Submit explicit governance commands](client/commands/intent.md)
- Optional Client: [Board governance workflows](client/governance/intent.md)
- Optional Client: [Control Plane API consumption](client/control-plane/intent.md)
- Optional Client: [Client design system bindings](client/design-system/intent.md)

---

<a id="staffing"></a>

## 2. Match Organizational Capacity to Obligations

**Owner:** `Company` & `Employee`. When obligations exceed capacity, doing, reassigning, automating, hiring, or deferring are evaluated explicitly. A hire creates a distinct `Agent` bound to an immutable execution profile (`runtime`, `adapter`, `provider`, `model`); a title or available container runtime NEVER establishes duty acceptance.

- Core Systems: [Evaluate staffing options](company/systems/organization/organize-work/intent.md)
- Core Systems: [Hire and onboard an Agent](company/systems/organization/hire/intent.md)
- Agent Runtime: [Compose an immutable execution profile](employee/agent/configuration/intent.md)
- Agent Runtime: [Register and qualify a runtime adapter](employee/agent/harness/adapters/intent.md)

---

<a id="judgment"></a>

## 3. Claim Duties & Execute Isolated Shifts

**Owner:** `Employee` (`Agent` across Planes 2–3). Due `Inbox` events trigger a bounded `Shift` executed inside `SandboxRuntime` (`OpenShell` default, `Docker` OCI fallback, or cloud sandbox) with progressive capability discovery (`Code Mode`) and Streamable HTTP MCP over the Unified ASGI Ingress.

- Core Systems: [Discover work and record dispositions](company/systems/work/discover-work/intent.md)
- Agent Runtime: [Execute an isolated Agent shift](employee/agent/harness/execute/intent.md) · [Harness Protocol](employee/agent/harness/protocol.md)
- Trading Domain: [Seal point-in-time market snapshots](company/profiles/quant/investments/market-snapshot/intent.md)
- Trading Domain: [Conduct reproducible investment research](company/profiles/quant/investments/research/intent.md)
- Trading Domain: [Select portfolio targets](company/profiles/quant/investments/portfolio-target/intent.md)
- Trading Domain: [Register and activate strategy programs](company/profiles/quant/investments/strategy/intent.md)

---

<a id="collaboration"></a>

## 4. Persist Personal `/desk` & Collaborate on Shared `/workspace`

**Owner:** `Repository Plane` (`RepoStore`) & `Company`. Remote Git repositories serve as Single Source of Truth for per-agent `/desk` and shared `/workspace`. Private drafts remain scoped to the author's repository until explicitly published as shared company `Artifact`s or promoted via Gateway-gated `workspace.publish`.

- Agent Desk & Workspace: [Reopen `/desk` and publish selected outputs](employee/agent/desk/intent.md) · [Single-Writer `/desk` & `/workspace` (`SPEC.md §8`)](SPEC.md#8-single-writer-desk-cqrs-memoryindex-consolidation--workspace)
- Core Systems: [Exchange scoped channel messages](company/systems/work/conversations/intent.md)
- Core Systems: [Offer and accept explicit work handoffs](company/systems/work/collaborate/intent.md)
- Core Systems: [Assign and transfer company asset custody](company/systems/resources/company-assets/intent.md)

---

<a id="learning"></a>

## 5. Consolidate Memory & Improve Procedural Methods

**Owner:** `Employee` (`Agent Learning`) & `Company` (audience authorization). Scheduled consolidation shifts (`system:dream_due`) distill session signals into `/desk` via standard `SandboxRuntime` + `RepoStore` Git commits. Candidate skill or procedural changes MUST undergo held-out evaluation before authorized adoption or rollback.

- Agent Learning: [Evaluate decision quality](employee/agent/learning/evaluate/intent.md)
- Agent Learning: [Distill, evaluate, and adopt procedural methods](employee/agent/learning/methods/intent.md)

---

<a id="effects"></a>

## 6. Admit & Reconcile External Effects

**Owner:** `Company` (`CompanyGateway` Boundary A/B/C Outbox) & `DomainPlugin`. External side effects MUST reserve budget/risk atomically prior to dispatch, inject credentials exclusively via `SecretStore` `MaskedSecret`, and reconcile uncertain outcomes under the original idempotency identity without blind retries.

- Core Systems: [Register and invoke secret-less connectors](company/systems/connectors/connect-resource/intent.md)
- Core Systems: [Provision scoped resources](company/systems/resources/provision-resource/intent.md) · [Activate verified company changes](company/systems/operations/manage-change/intent.md) · [Track external maintenance requests](company/systems/operations/request-maintenance/intent.md)
- Trading Domain: [Bind simulated paper accounts](company/profiles/quant/trading/paper-account/intent.md)
- Trading Domain: [Bind and promote trading execution tiers](company/profiles/quant/trading/execution-environment/intent.md) (`agent_sandbox`, `company_paper`, and Board-promoted `company_live`)
- Trading Domain: [Admit order intents and reserve risk](company/profiles/quant/trading/admit-intent/intent.md)
- Trading Domain: [Submit and observe orders at a simulated venue](company/profiles/quant/trading/simulated-venue/intent.md)
- Trading Domain: [Cancel unfilled order remainders](company/profiles/quant/trading/cancel-order/intent.md)
- Trading Domain: [Reconcile uncertain orders and external events](company/profiles/quant/trading/recover-order/intent.md)
- Trading Domain: [Qualify external trading venues independently](company/profiles/quant/trading/venue-qualification/intent.md)

---

<a id="stewardship"></a>

## 7. Steward Capital, Ledger & Economic Attribution

**Owner:** `Company` (`Finance`, `Accounting`) & `Trading Domain` (`Fund Books`). Budget reservations, double-entry corporate journal postings (`SUM(amount_minor) = 0` per `tx_id`), and cost-inclusive net-return calculations remain strictly distinct. Missing cost or mark coverage MUST surface as `unknown`, never silently coerced to zero.

- Core Systems: [Allocate and reserve operating spend](company/systems/finance/capital-budget/intent.md)
- Core Systems: [Forecast liquidity](company/systems/finance/treasury/intent.md)
- Core Systems: [Post corporate general ledger entries](company/systems/accounting/general-ledger/intent.md)
- Core Systems: [Reconcile and close accounting periods](company/systems/accounting/accounting-close/intent.md)
- Trading Domain: [Book verified venue fills](company/profiles/quant/fund-books/book-fills/intent.md)
- Trading Domain: [Compute cost-inclusive fund economics](company/profiles/quant/fund-books/fund-economics/intent.md)

---

<a id="continuity"></a>

## 8. Detect Faults, Reconcile Startup & Restore Custody

**Owner:** `Control Plane` (`Operations`, `Work`, `SandboxRuntime`). Startup reconciliation invalidates 100% of pre-crash `ShiftToken`s, increments `fencing_token` on expired leases, cancels orphaned executions strictly within `instance_id` scope, and recovers durable state without manual intervention.

- Core Systems: [Detect and contain operational incidents](company/systems/operations/monitor-company/intent.md)
- Core Systems: [Restore company store and repository custody](company/systems/operations/restore-company/intent.md)
- Core Systems: [Recover interrupted shifts and supervise unattended execution](company/systems/work/resume-work/intent.md)

---

<a id="departure"></a>

## 9. Retire & Offboard Departed Agents

**Owner:** `Company` (`Organization`, `Authority`, `Resources`). Offboarding revokes active `ShiftToken`s and `Grant`s immediately, fences obsolete work claims, preserves historical authorship and `/desk` Git history under company custody, and retains explicit owners for unresolved external obligations.

- Core Systems: [Offboard and archive a departed Agent](company/systems/organization/offboard/intent.md)

---

<a id="accountability"></a>

## 10. Project Auditable History & Decision Lineage

**Owner:** `Control Plane` (`Operations`, `Fund Books`). Read-only projections join authoritative state, `as_of_ns` timestamps, and explicit coverage gaps without causing mutations or triggering autonomous shifts.

- Core Systems: [Serve work timeline projections](company/systems/operations/work-timeline/intent.md)
- Trading Domain: [Project financial decision traces](company/profiles/quant/fund-books/decision-trace/intent.md)
