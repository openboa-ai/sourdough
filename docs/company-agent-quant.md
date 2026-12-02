# Company, Employee & Trading Domain Operating Model

Document Class: **Normative Operating Flows** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](SPEC.md) · [Product Intent](intent.md) · [Documentation Index](README.md#system-hierarchy) · [Design Conventions](conventions.md)

This document maps the operational interactions across the industry-neutral **Core Company OS**, **Employee (`Agent`) Execution**, and the opt-in **Trading (`trading`) `DomainPlugin`**. All infrastructure isolation, port interfaces, and recovery guarantees are governed normatively by [SPEC.md](SPEC.md).

---

## 1. Domain & Plane Responsibility Map

Employee roles and domain plugins are declarative and illustrative; Core Company OS MUST execute completely with zero optional domain packs mounted. Humans observe and govern through the optional Board Client or CLI, while autonomous shifts run headlessly inside isolated sandboxes.

```mermaid
flowchart TB
    Board["Board (Human Governance)"]
    Client["Optional Board Client / CLI\n(Versioned Control Plane API Consumer)"]

    subgraph P1["Plane 1: Control Plane (sourdough-server — Single-Writer Control Plane)"]
        subgraph CORE["Core Company OS (16 STRICT Tables)"]
            Auth["Identity, Single-Grant RBAC & Fail-Closed Pause"]
            GW["5-Stage CompanyGateway & Boundary A/B/C Outbox"]
            Inbox["Actor Inbox, Timers & Event Bus"]
            Interact["Channels, Messages, Approvals & Artifacts"]
            Ledger["Double-Entry Corporate Ledger (journal)"]
            Ops["Operations, Checkpoints & Startup Reconciliation"]
        end
        subgraph PORTS["Control-Plane Infrastructure Ports"]
            Ingress["Control Plane Proxy (/v1/gateway/*, /mcp, /v1/llm/*, /v1/git/*)\n+ In-Memory ShiftTokenRegistry"]
            Config["RuntimeConfig (CAS / RFC 7396) & SecretStore (MaskedSecret)"]
            State["StateStore + AgentStateDir + derived FTS5 MemoryIndex"]
        end
        subgraph TRADING["Opt-In DomainPlugin: trading (Declarative Schema, Actions & Projections)"]
            Research["Market Snapshots & Research"]
            Strategy["Strategy Candidates & Active Revisions"]
            Risk["Risk Limits & 3-Tier Execution Admission\n(agent_sandbox | company_paper | company_live)"]
            Subledger["Trading Subledger & Net-Return Attribution"]
        end
    end

    subgraph P2["Plane 2: Execution Plane (SandboxRuntime — Isolated OCI Container)"]
        Agent["Employee Workload (CLI / Code Mode Executor)"]
        Desk["/desk (Single-Writer Git Working Tree)"]
        WS["/workspace (Shared Feature-Branch Checkout)"]
        SDK["/sdk (sourdough_client.py + capabilities.pyi)"]
        Agent --- Desk
        Agent --- WS
        Agent --- SDK
    end

    subgraph P3["Plane 3: Repository Plane (RepoStore)"]
        Git["Remote Git Hosting (GitHub Default)"]
    end

    subgraph EXT["External Services (Secret-less Connectors)"]
        Venue["Simulated & External Venues (e.g., Binance)"]
        Providers["Model Inference, Data Feeds & Maintenance APIs"]
    end

    Board <--> Client
    Client -.->|"Projections, Commands, config.get/patch"| P1
    Agent -->|"Bearer ShiftToken ONLY (Code Mode · MCP · LLM · /v1/git/* — Zero Secrets, Zero Direct Internet)"| Ingress
    Ingress --> GW
    GW --> Auth
    GW --> Inbox
    GW --> Interact
    GW --> Ledger
    GW --> TRADING
    GW -->|"MaskedSecret-Injected Connector Calls"| EXT
    P1 <-->|"Git Smart HTTP Upstream (SecretStore Auth) & Gateway-Gated workspace.publish"| Git
```

---

## 2. Responsibility Hierarchy

```text
Sourdough
├─ Plane 1: Control Plane (sourdough-server — Core Company OS + Shift Orchestration)
│  ├─ Identity & Policy: principals, roles, single-grant RBAC, fail-closed Pause
│  ├─ Capability Gateway: 5-stage admission, Boundary A/B/C transactional outbox
│  ├─ Actor Inbox, Timers & Event Bus: event-first wake scheduling, atomic batching, work leases
│  ├─ Shift Orchestration: CompanyDispatcher + AgentRunner (internal DB-free module boundary)
│  ├─ Interactions: channels, messages, governance approvals, copy-on-publish artifacts
│  ├─ Corporate Ledger: double-entry balanced accounting for all company costs and flows
│  ├─ Infrastructure Ports: StateStore, SecretStore, RuntimeConfig, Control Plane Proxy
│  └─ Opt-In DomainPlugin (`trading`)
│     ├─ Market observation: point-in-time snapshots, availability timestamps, missingness
│     ├─ Investment research: reproducible hypotheses, isolated experiments, backtests
│     ├─ Portfolio & strategy: target exposure, verified strategy code revisions
│     ├─ Risk & 3-tier execution: admission, reservations, cancellation, reconciliation
│     └─ Fund books: venue fills, positions, valuations, company-net return
├─ Plane 2: Execution Plane (SandboxRuntime: OpenShell default | Docker OCI | Cloud)
│  └─ Employee Agent: pinned execution profile, isolated /desk, /workspace, Code Mode SDK
└─ Plane 3: Repository Plane (RepoStore: GitHub default | GenericGit | Cloud Artifacts)
```

---

## 3. Core Organizational Flows

### 3.1 Staffing & Hiring
Hiring creates a distinct `Agent` identity under an explicit staffing `Grant` and operating budget. Changing an employee's execution profile (`runtime`, `adapter`, `provider`, `model`) creates a new `Agent`, never an alias for an existing principal.

```mermaid
flowchart TD
    Need["Organizational obligation or capacity deficit"] --> Eval["Incumbent evaluates: execute, automate, delegate, hire, or defer"]
    Eval -->|"alternative chosen"| Defer["Record disposition & next follow-up Timer"]
    Eval -->|"hire selected"| Gate["CompanyGateway verifies hiring Grant & budget"]
    Gate -->|"denied"| Defer
    Gate -->|"admitted"| Create["Mint Agent principal, immutable profile, Grants & /desk repository"]
    Create --> Wake["Route onboarding event to new Agent Inbox"]
    Wake --> First["New Agent claims and completes first isolated Shift"]
```

Owning specs: [Staffing decision](company/systems/organization/organize-work/intent.md) · [Hire](company/systems/organization/hire/intent.md) · [Agent Configuration](employee/agent/configuration/intent.md) · [H1 Hiring](acceptance/episodes.md#h1-hiring).

### 3.2 Autonomous Shift Execution & Single-Writer `/desk`
During a shift, only Plane 2 mutates `/desk`; Control Plane retains authoritative ownership of `AGENTS.md` and `skills/**` projections and updates the derived FTS5 `MemoryIndex` strictly post-`sync_back`.

```mermaid
flowchart TD
    Wake["Due Timer, Message, or Domain Event"] --> Lease["Atomic Inbox Work Lease + fencing_token++"]
    Lease --> Provision["Mint ShiftToken & RepoToken -> acquire(SandboxSpec) -> sync /desk & /workspace"]
    Provision --> Turn["Execute bounded shift via Code Mode / Streamable HTTP MCP"]
    Turn --> Commit["sync_back: discard projected edits, commit & push /desk (or conflict/{agent_id}/{run_id})"]
    Commit --> Settle["Revoke ShiftToken -> persist JSONL in AgentStateDir -> update FTS5 -> settle Ledger"]
    Settle --> Next["Arm next Timer or yield on pending Approval"]
```

Owning specs: [Harness Protocol](employee/agent/harness/protocol.md) · [Discover work](company/systems/work/discover-work/intent.md) · [Agent Desk](employee/agent/desk/intent.md) · [W1 Personal work](acceptance/episodes.md#w1-personal-work).

### 3.3 Collaboration, Shared `/workspace` & Accountable Handoffs
Message delivery, private `/desk` publication, `/workspace` pull requests, and duty handoff acceptance are distinct authoritative facts. Responsibility remains with Agent A until an authorized Agent B explicitly accepts the handoff.

```mermaid
flowchart LR
    A["Agent A (Isolated Sandbox)"] -->|"private notes"| DeskA["/desk (Private Git Repo)"]
    DeskA -->|"explicit desk.publish"| Art["Shared Company Artifact"]
    A -->|"feature branch agent/{id}/{slug}"| WS["/workspace (Shared Git Repo)"]
    WS -->|"Gateway workspace.publish"| PR["Verified PR / Merge + workspace:published"]
    A -->|"channel.post"| Msg["Scoped Channel Message"]
    A -->|"handoff offer"| B["Agent B"]
    B --> Accept{"Explicit acceptance?"}
    Accept -->|"no"| HoldA["Agent A retains ownership"]
    Accept -->|"yes"| HoldB["Agent B owns next Shift"]
```

Owning specs: [Conversations](company/systems/work/conversations/intent.md) · [Desk publish](employee/agent/desk/publish/spec.md) · [Collaborate](company/systems/work/collaborate/intent.md) · [SPEC.md §8](SPEC.md#8-single-writer-desk-derived-search-index-consolidation--workspace).

### 3.4 Offboarding & Custody Transfer
Offboarding terminates future authority immediately (revoking active `ShiftToken`s and `Grant`s and incrementing `fencing_token`) while preserving company custody of `/desk` history, artifacts, and unresolved external obligations.

```mermaid
flowchart TD
    Req["Offboarding request"] --> Gate{"Valid revocation Grant?"}
    Gate -->|"absent"| Deny["Deny and retain current Grants"]
    Gate -->|"present"| Fence["Revoke ShiftToken & Grants; fence active runs"]
    Fence --> Audit["Inventory open duties, assets & unresolved external effects"]
    Audit --> Succ{"Eligible successor or company recovery owner assigned?"}
    Succ -->|"absent"| Pending["Hold offboarding pending; schedule follow-up"]
    Succ -->|"present"| Transfer["Transfer custody via owner_epoch CAS without exposing private credentials"]
    Transfer --> Retired["Archive Agent; retain historical attribution & audit trail"]
```

Owning specs: [Offboard](company/systems/organization/offboard/intent.md) · [Fence access](company/systems/organization/offboard/fence/spec.md) · [Settle custody](company/systems/organization/offboard/settle-custody/spec.md) · [O1 Offboarding](acceptance/episodes.md#o1-offboarding).

---

## 4. Trading Domain Flows (`trading` `DomainPlugin`)

### 4.1 Order Admission & Three-Tier Execution Isolation
Direct employee order intents and deterministic company strategy programs pass through identical risk admission and Boundary A/B/C outbox dispatch. Execution tiers remain strictly isolated:
- **Tier 1 (`agent_sandbox`):** Isolated per-agent experimental book.
- **Tier 2 (`company_paper`):** Company-level simulated execution against synthetic or read-only current market feeds.
- **Tier 3 (`company_live`):** Real external venue execution gated behind independent venue qualification, `positions_copied = 0` clean migration, and explicit `Board` promotion.

```mermaid
flowchart TD
    Obs["Point-in-Time Market Snapshot (with availability timestamp & gaps)"] --> Judge["Agent Judgment or Active Strategy Program"]
    Judge --> Decision{"Hold or Order Intent?"}
    Decision -->|"hold"| Wait["Record rationale & next review condition"]
    Decision -->|"order"| Admit["CompanyGateway + Trading Risk Admission (Grant, Pause, Limits, Tier Isolation)"]
    Admit -->|"denied"| Reject["Persist authoritative denial receipt"]
    Admit -->|"admitted"| Outbox["Boundary A: Commit in_flight gateway_call + Risk Reservation"]
    Outbox --> Dispatch["Boundary B: Secret-less Venue Connector (MaskedSecret)"]
    Dispatch --> Venue["Bound Venue (agent_sandbox | company_paper | Board-promoted company_live)"]
    Venue -->|"confirmed venue evidence"| Settle["Boundary C: Post Fill, Position, Valuation & Double-Entry Ledger"]
```

Owning specs: [Market snapshot](company/profiles/quant/investments/market-snapshot/intent.md) · [Admit order](company/profiles/quant/trading/admit-intent/intent.md) · [Execution environment](company/profiles/quant/trading/execution-environment/intent.md) · [Book fills](company/profiles/quant/fund-books/book-fills/intent.md) · [Execution parity](acceptance/execution-parity/spec.md).

### 4.2 Crash Recovery & Original-Key Reconciliation
When the Control Plane crashes after dispatching an order but prior to receiving the fill confirmation, startup reconciliation MUST fence stale writers, query the external venue strictly by the original order identity, book confirmed fills exactly once, and resume unattended shifts without Board intervention.

```mermaid
flowchart TD
    Send["Boundary B dispatches original order"] --> Fill["Independent venue commits fill"]
    Fill --> Crash["Control Plane crashes before Boundary C"]
    Crash --> Boot["Restart: Empty ShiftTokenRegistry + reclaim_expired_runs() + reconcile_instance()"]
    Boot --> Lookup["Query venue strictly by original order identity (zero blind retry)"]
    Lookup --> Known{"Outcome independently confirmed?"}
    Known -->|"unknown"| Hold["Preserve risk reservation & hold dependent new risk"]
    Hold --> Lookup
    Known -->|"confirmed"| Book["Post fill & double-entry ledger exactly once"]
    Book --> Next["Route event to Agent Inbox for next unattended Shift"]
```

Owning specs: [Recover order](company/profiles/quant/trading/recover-order/intent.md) · [Resume work](company/systems/work/resume-work/intent.md) · [Founder first shift](acceptance/first-shift/spec.md) · [Hired-Agent continuity](acceptance/hired-agent-continuity/spec.md).

### 4.3 Cost-Inclusive Company-Net Return & Procedural Learning
Company-net return combines trading P&L with all corporate operating expenses (inference, data feeds, infrastructure, fees). Missing cost or valuation coverage MUST report `unknown`. Candidate procedural or strategic changes MUST prove improvement under matched budgets on held-out cases before adoption.

```mermaid
flowchart LR
    Fills["Reconciled Venue Fills & Fees"] --> Cov{"Complete source coverage?"}
    Costs["Corporate Ledger Actuals (Inference, Data, Infra)"] --> Cov
    Marks["Valuation Marks at Common Cutoff"] --> Cov
    Cov -->|"incomplete"| Unk["Report unknown company-net result + missing source owner"]
    Cov -->|"complete"| Net["Compute company-net P&L & return net of external flows"]
    Net --> Review["Employee reviews outcomes; proposes candidate method/strategy"]
    Review --> Eval["Held-out comparison vs. frozen incumbent at matched budget"]
    Eval --> Adopt["Authorized adoption with rollback target OR rejection"]
```

Owning specs: [Fund economics](company/profiles/quant/fund-books/fund-economics/intent.md) · [Net-return evaluation](acceptance/net-return/spec.md) · [Agent Learning](employee/agent/learning/README.md) · [Recursive learning evaluation](acceptance/recursive-learning/spec.md).
