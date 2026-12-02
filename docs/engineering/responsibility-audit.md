# Responsibility & Unattended-Operation Architecture Audit (v2)

Document Class: **Normative Boundary Audit (v2)** · [System Specification (`SPEC.md`)](../SPEC.md) · [Operating Model](../company-agent-quant.md) · [Documentation Index](../README.md#system-hierarchy) · [Development Lifecycle](lifecycle.md)

This audit validates that every authoritative record, security boundary, and unattended recovery responsibility across Sourdough v2 has exactly one owner, zero split-brain writers, and an independently observable verification oracle.

---

## 1. Authoritative Ownership & Boundary Disposition

| Architectural Boundary | Owning Component / Plane | Verified Architectural Invariant |
|---|---|---|
| **Control Plane Custody vs. Presentation** | Plane 1 (`sourdough-server`) vs. Optional `apps/client/` | Human governance queries and commands enter strictly through versioned Control Plane APIs (`projections`, `commands`, `config.get`/`config.patch`). Autonomous shift execution, reconciliation, and ledger posting MUST proceed with zero client connectivity (`ADR-01`, `ADR-07`). |
| **Multi-Instance Deployment Isolation** | `deploy/` Immutable OCI Packaging & Externalized Bindings | Each instance binds disjoint `SOURDOUGH_DATA_DIR`, `SecretStore` scope, ingress route/port, repository targets, and `instance_id` sandbox scope with zero ambient host state (`ADR-02`). |
| **Execution Containment & Secret Custody** | Plane 3 (`SandboxRuntime`) & Port 5 (`SecretStore`) | Untrusted agent compute executes strictly across a separate network/process namespace behind kernel-enforced isolation (`OpenShell` default, `Docker` OCI fallback), with zero host mounts, zero raw secrets, default-deny L7 egress, and fail-closed startup (`ADR-03`, `ADR-06`). |
| **Personal `/desk` & Shared `/workspace` Custody** | Plane 4 (`RepoStore`) & `AgentStateDir` | Remote Git `commit_sha` is Single Source of Truth; Plane 3 is Single Writer during a shift; Plane 1 owns `AGENTS.md` / `skills/**` projections and physical `AgentStateDir`; `MemoryIndex` (FTS5) is strictly a post-`sync_back` CQRS derived read-model (`ADR-04`). |
| **Capability Mediation & Fencing** | Port 3 (`Unified ASGI Ingress`) & `CompanyGateway` | All Execution-Plane callbacks (`/v1/gateway/*`, `/mcp`, `/v1/llm/*`) authenticate via in-memory 256-bit `ShiftTokenRegistry` paired with monotonic `fencing_token`. `Pause`, retirement, timeout, or Control Plane restart revokes tokens synchronously (`ADR-05`). |
| **Core Company OS vs. Domain Plugins** | `company/` (16 `STRICT` Core tables) vs. `external/` (`DomainPlugin`) | Core identity, RBAC, Pause, Inbox, Timers, Event Bus, Channels, Approvals, Artifacts, and Corporate Ledger execute cleanly with zero optional domain packs mounted. Domain packs (such as `trading`) supply purely declarative schemas, actions, skills, topics, and projections with zero RBAC logic, zero LLM loops, and zero schedulers (`ADR-01`). |
| **External Side Effects & Crash Reconciliation** | `CompanyGateway` Boundary A/B/C Outbox & Domain Reconcilers | External writes reserve budget/risk atomically in Boundary A, dispatch via secret-less `Connector`s with single-consumption `MaskedSecret` in Boundary B outside transactions, and settle in Boundary C. Uncertain transport outcomes reconcile strictly by original idempotency key without blind retry. |
| **Economic Accounting & Procedural Learning** | `Accounting`, `Fund Books` & `Agent Learning` | Corporate ledger actuals, trading subledger fills, valuation marks, and held-out procedural evaluations remain distinct records. Missing cost or valuation coverage reports `unknown`; RSI claims require separate held-out transfer trials at matched budgets. |

---

## 2. Resolved Pre-v2 Structural Hazards

The v2 architecture systematically eliminates structural defects present in pre-v2 host-coupled designs:

| Pre-v2 Structural Hazard | Root Failure Mode | Normative v2 Resolution |
|---|---|---|
| **Userspace Host-Filesystem Policing & Watchdogs** | TOCTOU races, incomplete syscall mediation, per-CLI OS wrapper proliferation, and high maintenance defect density. | Replaced by kernel-enforced separate-plane `SandboxRuntime` (`OpenShell` default, `Docker` OCI fallback, fail-closed registry, `REQ-SBX-01..05`). |
| **Split-Brain `/desk` Writers & Nested `.harness/`** | Concurrent Control Plane writes and agent filesystem writes against local directories, plus harness logs leaking into agent files. | Replaced by remote Git Single-Writer `/desk`, physical `AgentStateDir` outside `/desk`, CQRS FTS5 `MemoryIndex`, and non-destructive `conflict/{agent_id}/{run_id}` branches (`REQ-DESK-01..04`, `REQ-REPO-05`). |
| **Host-Global Paths, Sockets & Keychain Services** | Ambient state collisions across co-located instances and deployment drift between local hosts and clusters. | Replaced by immutable OCI packaging (`deploy/`), mounted `SOURDOUGH_DATA_DIR`, explicit `SecretStore` scopes, and `RuntimeConfig` CAS/RFC 7396 (`REQ-CFG-01..05`, `REQ-SEC-01..02`). |
| **Per-Run UDS Bridges & Unbounded Schema Context** | Multiple host-local IPC surfaces incompatible with separate-server execution and O(N) tool-schema prompt inflation. | Consolidated onto one authenticated `Unified ASGI Ingress` exposing Progressive Capability Discovery (`Code Mode`), Streamable HTTP MCP, and proxied inference (`REQ-GW-01..04`). |
| **52-Table Monolith & External Engine Host Coupling** | Overlapping work entities (`work_items`/`work_runs`/`DutyRegistry`) and host-coupled trading engine assumptions. | Consolidated into the 7-Primitive / 16-`STRICT`-table Core Company OS (`core.sql`) with pure declarative `DomainPlugin` packs and secret-less `Connector`s. |

---

## 3. Ongoing Qualification Obligations

Design consistency audits do not substitute for observed execution evidence. The following independent qualification obligations govern release readiness ([SPEC.md §10](../SPEC.md#10-falsifiable-qualification-matrix--phased-delivery)):

1. **Offline 5-Port Conformance (`Phase 1`):** Deterministic `$0` CI verification across `tests/fakes/` covering all `REQ-*` invariants, crash fencing, and multi-instance isolation.
2. **Live Isolated Canaries (`Phase 2`):** Co-located two-instance `deploy/docker-compose.yml` runs against live `OpenShell` and `Docker` daemons verifying kernel denial of host DB, secrets, peer `/desk`, and unauthorized L7 egress.
3. **Unattended Continuity Trials (`Q2`):** Separate [Founder](../acceptance/first-shift/spec.md) and [Hired-Agent](../acceptance/hired-agent-continuity/spec.md) runs demonstrating research, admitted paper action, abrupt mid-flight crash, automatic original-key reconciliation, and fresh same-Agent continuation.
4. **Economic & RSI Independence (`Q4`–`Q5`):** Complete cost-inclusive [net-return close](../acceptance/net-return/spec.md) preceding matched incumbent comparison, and separate held-out [RSI transfer evaluation](../acceptance/recursive-learning/spec.md).
