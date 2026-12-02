# Sourdough Architecture Atlas: Eight Views

Document Class: **Normative Architecture Views (v2)** · [System Specification (`SPEC.md`)](SPEC.md) · [Documentation Index](README.md#system-hierarchy) · [Capability Catalog](capabilities.md) · [Worked Paper-Fund Walkthrough](acceptance/hired-agent-continuity/paper-walkthrough.md)

Each operational scenario MUST be analyzed at three distinct strata: **Domain Semantics** (`Company` and `Employee` accountability), **Platform Systems** (Core Company OS and `Agent` execution planes), and **Optional Business Domains & Verification Fixtures** (pluggable `DomainPlugin` rules and test oracles). The eight views below represent analytical lenses over one authoritative specification ([SPEC.md](SPEC.md)), not separate requirement owners.

---

## 1. Meaning View — Organizational Semantics

The `Company` permanently owns the `Charter`, assets, accounting books, and external obligations. An `Employee` (`Agent`) accepts duties, exercises judgment within delegated authority, and answers for outcomes. Neither is defined by ephemeral compute infrastructure.

```mermaid
flowchart TD
    Board["Board (Human Governance)"] -->|"establishes Charter & Grants"| Company["Company (Domain Core)"]
    Company -->|"employs & delegates to"| Employee["Employee"]
    Company -->|"enforces policy via"| Systems["Control Plane (Core Company OS)"]
    Employee -->|"realized in software by"| Agent["Agent (Pinned Execution Profile)"]
    Agent -->|"invokes mediated capabilities"| Systems
    Domain["Optional DomainPlugin (e.g., trading)"] -->|"attaches declarative schemas & actions"| Systems
```

---

## 2. Capability View — Operational Situations

An unmet organizational obligation yields a bounded decision rather than an automatic hire or external mutation. Every situation maps to an owning specification in the [Capability Catalog](capabilities.md).

```mermaid
flowchart TD
    Need["Company event, timer, or employee observation"] --> Choice{"Capacity & authority evaluation"}
    Choice -->|"existing capacity"| Assign["Claim or route Inbox duty"]
    Choice -->|"capacity deficit"| Staff["Evaluate staffing options (do, automate, hire)"]
    Staff --> Assign
    Choice -->|"inaction justified"| Defer["Record disposition & arm follow-up Timer"]
    Assign --> Judge["Employee shift examines evidence"]
    Judge --> Result["Produce artifact, invoke Gateway effect, hand off, or wait"]
```

---

## 3. Authority View — Admission & Write Control

Authorship of a proposal or narrative NEVER confers write authority. Every state mutation and external effect MUST pass through the 5-stage `CompanyGateway` (`Auth/Fencing/Idempotency` -> `Pause` -> `Single-Grant RBAC` -> `Scrubbing/Budget` -> `ACID Commit or Outbox`).

```mermaid
flowchart LR
    Charter["Company Charter & Grants"] --> Gate["Plane 1: CompanyGateway (5-Stage Admission)"]
    Pause["Pause State (Fail-Closed)"] --> Gate
    Employee["Employee Shift (Bearer ShiftToken)"] -->|"proposes action"| Gate
    Gate -->|"denied"| Audit["Authoritative Denial Receipt"]
    Gate -->|"admitted"| Record["ACID StateStore Commit or Boundary A/B/C Outbox"]
```

---

## 4. Software View — Four Planes & Five Infrastructure Ports

Logical software boundaries isolate trusted Control Plane custody (Plane 1) from untrusted employee execution (Plane 3) across an authenticated network boundary (`ADR-01`, `ADR-03`, `ADR-05`).

```mermaid
flowchart TD
    Core["Plane 1: Control Plane (sourdough-server)\nStateStore · CompanyGateway · SecretStore · RuntimeConfig · Unified ASGI Ingress"]
    Orch["Plane 2: Orchestration Plane\nCompanyDispatcher + AgentRunner (DB-Free Contracts)"]
    Sbx["Plane 3: Execution Plane (SandboxRuntime)\nOpenShell (Default) | Docker OCI | Cloud Sandbox"]
    Repo["Plane 4: Repository Plane (RepoStore)\nGitHub (Default) | GenericGit | Cloud Artifacts"]
    Ext["Secret-less Connectors & DomainPlugins"]
    Client["Optional Board Client SPA (Decoupled Presentation Tier)"]

    Core <-->|"Work Lease & ShiftToken Lifecycle"| Orch
    Orch -->|"Control RPC (gRPC / OCI API / Cloud HTTP)"| Sbx
    Sbx -->|"HTTP/HTTPS + Bearer ShiftToken\n(/v1/gateway/*, /mcp, /v1/llm/*)"| Core
    Sbx -.->|"git fetch / commit / push (Env-Only GIT_CONFIG_*)"| Repo
    Core -->|"Boundary B Dispatch (MaskedSecret)"| Ext
    Client -.->|"Versioned Control Plane API (config.get/patch, Projections, Commands)"| Core
```

---

## 5. Behavior View — Shift Recovery vs. Succession

Resuming an interrupted shift on the same `Agent` binding differs fundamentally from transferring accountability to a successor `Agent`. Obsolete leases and tokens MUST be fenced monotonically (`fencing_token++`, empty `ShiftTokenRegistry`) before any retry executes.

```mermaid
flowchart TD
    Due["Due Event in Actor Inbox"] --> Claim["Atomic Work Lease + fencing_token++"]
    Claim --> Exec["Isolated Shift in SandboxRuntime"]
    Exec -->|"normal exit"| Sync["sync_back (/desk Git commit/push) + Settle Ledger & FTS5"]
    Sync --> Later["Subsequent Distinct Shift When Due"]
    Exec -->|"Pause / crash / timeout"| Fence["Revoke ShiftToken + ExecHandle.kill() + Startup Reconciliation"]
    Fence -->|"original Agent binding active"| Claim
    Fence -->|"original Agent retired/unavailable"| Handoff["Explicit Recorded Handoff to Eligible Successor"]
    Handoff --> New["Distinct Agent Identity, Retained Historical Attribution"]
```

---

## 6. Information View — Authoritative Lineage & Derived Read-Models

Every authoritative fact has one writer (`StateStore` for Core/Domain records; `RepoStore` `commit_sha` for `/desk` and `/workspace`). `MemoryIndex` (SQLite FTS5) and Control Plane projections are non-authoritative derived read-models.

```mermaid
flowchart TD
    Auth["Charter, Grant Revision & Fencing Token"] --> Shift["Shift Record (run_id, agent_id, inbox batch)"]
    Inputs["Point-in-Time Evidence & /desk commit_sha"] --> Decision["Shift Decision & Tool Calls (gateway_call)"]
    Shift --> Decision
    Decision --> Effects["Committed /desk SHA, Ledger Journal, External Outbox Receipt"]
    Effects --> Derived["CQRS Derived Read-Models (FTS5 MemoryIndex & Control Plane Projections)"]
    Effects --> Next["Next Armed Timer / Follow-Up Shift"]
```

---

## 7. Deployment View — Immutable OCI Packaging & Fault Boundaries

Sourdough ships as **Immutable OCI Artifacts** (`deploy/control-plane.Dockerfile`, `deploy/agent-sandbox.Dockerfile`) with **Externalized Configuration** (`SOURDOUGH_DATA_DIR`, mounted `config.json`, `SecretStore` binding, ingress port/route, `instance_id` sandbox scope) enforcing **Zero Ambient Host State** and **Multi-Instance Isolation** (`ADR-02`).

```mermaid
flowchart LR
  subgraph HOST["Single Host (Docker Compose) or Cluster (Kubernetes / Cloud IaC)"]
    subgraph INST["Deployed Instance (Scoped by instance_id)"]
      CP["sourdough-server Container\nPlane 1 + Embedded Plane 2\nMounted /data Volume & /run/secrets/*"]
      SBX["SandboxRuntime Daemon / Cluster\nOpenShell (Default) | Docker | Cloud"]
      AGENT["sourdough-agent Container\nRead-Only Root · Non-Root · Default-Deny L7 Egress"]
      CP -->|"Control RPC"| SBX
      SBX --- AGENT
      AGENT -->|"HTTPS / Local Ingress + Bearer ShiftToken"| CP
    end
  end
  GIT["Remote RepoStore (GitHub Default)"]
  EXT["External Venues & Connectors"]
  UI["Optional Board Client (Zero Runtime Dependency)"]

  AGENT -.->|"Ephemeral Env-Only Git Auth"| GIT
  CP -->|"MaskedSecret-Injected Calls"| EXT
  UI -.->|"Versioned Control Plane API"| CP
```

Crash domains remain cleanly separated:
- **Execution Plane failure:** Container exit or cgroup OOM kills only the sandbox; Control Plane revokes `ShiftToken`, settles failure, and preserves authoritative `StateStore` and prior `RepoStore` commits.
- **Control Plane restart:** Empty in-memory `ShiftTokenRegistry` invalidates 100% of pre-crash tokens; `reclaim_expired_runs()` increments `fencing_token`; `SandboxRuntime.reconcile_instance(instance_id)` cancels orphaned executions and deletes leaked ephemeral sandboxes strictly within the instance's scope.
- **Sibling instance teardown:** Because volumes, secrets, ingress bindings, repository targets, and `instance_id` labels are disjoint, destroying instance `B` produces zero observable effect on instance `A`.

---

## 8. Verification View — Falsifiable Evidence Oracles

Verification MUST bind a situation to an independent authoritative oracle rather than model transcripts, process exit codes, or rendered UI state ([SPEC.md §10](SPEC.md#10-falsifiable-qualification-matrix--phased-delivery)).

```mermaid
flowchart LR
    Req["Normative Requirement (REQ-* / Acceptance Spec)"] --> Bound["Binding: Offline Fake Double OR Live Isolated Canary"]
    Bound --> Run["Execute Normal, Adverse, Concurrency & Crash Cases"]
    Run --> Oracle{"Authoritative StateStore / RepoStore / External Oracle Matches?"}
    Oracle -->|"yes"| Pass["Qualified Strictly for Tested Binding"]
    Oracle -->|"no or missing signal"| Fail["Failed / Blocked With Retained Evidence"]
```
