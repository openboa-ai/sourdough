# System Architecture

Sourdough translates [`TASTE.md`](../../TASTE.md), [`WHITEPAPER.md`](../../WHITEPAPER.md), and [`PRINCIPLES.md`](../../PRINCIPLES.md) into one clean separation of concerns: **a lean, swappable Agent Runtime Engine and Zero-Trust Platform beneath, and Sourdough's domain-independent AI-Native Company OS on top.**

Durable company truth—its `Charter` (`COMPANY.md`), operational PostgreSQL state, versioned Git files, institutional `Memory`, resolved `Proposals`, and `agentskills.io` `Skills`—is isolated from volatile execution layers (models, provider SDKs, sandboxes, object stores, and cloud hosts). The same uncrippled open-source Core runs locally in one command (`sourdough dev`), self-hosted on user infrastructure, or inside a separate private Hosted Cloud Service.

---

## 1. Two-Layer Conceptual Stack & Bidirectional Reality Loop

Sourdough is not a one-way ticket runner and is built for **99% human absence**. Sovereign purpose, hard boundaries, and asynchronous taste anchors flow downward into multi-day autonomous execution where living `Agents` carry operational taste, while **time-compressed verified outcomes, rare sovereign `Proposals`, and evidence-backed `Findings` from reality flow upward** (staying completely silent on healthy operation and interrupting outbound channels strictly on `Waiting on you` transitions) to compound company capability and expand the founder's own vision:

```mermaid
flowchart TD
    subgraph Surfaces["Headless-First Surfaces (Attach Anything Above)"]
        Web["Web UI"]
        CLI["sourdough CLI"]
        Channels["Channel Connectors\n(Webhooks · Messaging · Custom Clients)"]
    end

    subgraph CompanyOS["Sourdough Company OS (Unique 0->1 Layer · company/)"]
        Company["Company & Charter\nCompany · Charter (COMPANY.md) · Members · Living Agents · Policy & Budget"]
        Work["Autonomous Work, Merge Gate & OS Monitoring\nTasks & Peer Collaboration · Triggers ($0 Idle) · Single-Owner Writes\nDeterministic Merge Gate (.sourdough/**) · Deterministic OS Monitoring · 4 Human Stops · Reality Findings"]
    end

    subgraph Engine["Swappable Agent Engine & Zero-Trust Security"]
        Runtime["Agent Runtime (runtime/)\nSingle In-Process SessionRunner + Provider-Native LlmGateway Port\nDurable Task-Bound Sessions ($0 Idle · lease_epoch) · Lazy Air-Gapped Zero-Secret Sandboxes\nGit Memory & Live Search · agentskills.io Skills"]
        Security["Zero-Trust Security & Gateway (security/)\nStandard OIDC PKCE & RFC 8628 Auth · Server-Only SecretStore\nSingle Outbound Gateway (LLM / MCP [incl. Isolated Browser] / HTTP / Web Search & Fetch / Git Gates)\nDeterministic Policy & Budgets · 4 Human Stops (Proposals) · Scrubbing · Immutable Audit"]
    end

    subgraph Platform["Durable Platform (PostgreSQL 16+ FORCE RLS) & Six Swappable Infrastructure Ports"]
        PG[("PostgreSQL 16+\nShared RLS & Tx Runtime (platform/db)")]
        Git[("GitProvider\nStandard Git Workspace")]
        Blob[("BlobStore\nLarge Artifacts & Sandbox I/O")]
        Events["EventBus\nEphemeral Live Pub/Sub"]
        Compute["SandboxProvider\nAir-Gapped Zero-Secret Compute"]
        Secrets["SecretStore\nServer-Only Secrets"]
        LLM["LlmGateway\nProvider-Native Model Routing & Metering"]
    end

    Surfaces <-->|"Intent & Judgments Down · Verified Progress, Proposals & Findings Up"| CompanyOS
    CompanyOS --> Runtime
    CompanyOS --> Security
    Runtime -->|"All External Calls & Protected Writes"| Security
    Runtime -->|"Session Persistence, Workspace Reads, Blobs & Compute"| Platform
    Security -->|"Secrets, Policy/Audit State, Git Gates & External Calls"| Platform
```

- **Company OS (`company/`):** Owns what makes an organization genuinely autonomous—`Company`, `Charter` (`COMPANY.md`), `Members`, persistent living `Agents` (never sliced into rigid job-role enums), single-owner `Tasks` (including cross-agent delegation, peer review, and autonomous learning runs), `$0`-idle `Triggers`, the deterministic server **`Merge Gate`** (running pinned `main` `.sourdough/checks.json` at `$0` LLM cost plus optional branch-protection review rules), **deterministic `$0`-LLM OS Monitoring**, multi-domain ACID use-case coordination (`pause_company`, `resume_company`, `resolve_proposal`, `reconcile_external_action`, `complete_task`), the 4 irreducible human stops (`Proposals`), honest outcome metrics, and reality-backed `Findings`. Contains **zero single-industry schemas**; any vertical runs purely on top via `Charter`, `.sourdough/**`, and `Connectors`.
- **Agent Runtime Engine (`runtime/`):** Runs one unified, in-process **`SessionRunner`** turn loop paired with the swappable, provider-native **`LlmGateway`** port (`anthropic-native`, `openai-native`, `google-native`, and `openai-compat`), one task-bound append-only `Session` model (monotonic physical isolation scopes `standard | read_only | workspace_blind` + `fresh_context`), lazy air-gapped zero-secret `Sandboxes` with explicit `BlobStore` mount/export bridges, Git-backed `Memory` with live search, and portable `agentskills.io` `Skills` (including default shared `skills/learning/SKILL.md` and `skills/verification/SKILL.md`).
- **Zero-Trust Security & Durable Platform (`security/`, `platform/`):** Enforces PostgreSQL 16+ `FORCE RLS` isolation, standard OIDC PKCE & RFC 8628 authentication directly in `security/` (always login-required across local and cloud), server-only secret custody, deterministic `Policy` & exact integer `Budget` enforcement, single-chokepoint `Gateway` mediation for every network-touching capability (structurally isolating open-web browsing/search into `workspace_blind` child `Sessions`), and single-master storage across PostgreSQL (`platform/db`), Git (`GitProvider`), and large artifacts (`BlobStore`).

---

## 2. Three-Tier Runtime Topology (Process & Trust Boundaries)

- **Headless-First Control Plane:** Every capability exposed in the Web UI runs over the exact same authenticated HTTP/SSE API used by the `sourdough` CLI and external channel `Connectors`—zero UI-only backdoors.
- **Single Server-Side `SessionRunner`, Zero-Secret Compute:** `SessionRunner` executes **in-process** inside the **Server** with strictly Sourdough-injected server-side tools (zero host-local file/shell built-ins and zero untrusted CLI subprocesses on the Server host). Every LLM call crosses `LlmGateway`, and all authenticated `Connector` calls, web search/fetch, and protected Git gates execute directly on the Server through `Policy` and `Gateway`.

| Runtime Tier | Responsibilities | Trust & Credential Boundary |
|---|---|---|
| **1. Surfaces** | Calm Web UI ([`company-os/experience.md`](../company-os/experience.md)), `sourdough` CLI, and inbound channel `Connectors`. | Authenticates strictly as a `User` browser session or personal API key over HTTP/SSE (or connector HMAC for untrusted inbound webhook events). Never accesses durable stores or `Secrets` directly. |
| **2. Sourdough Server** | Stateless control plane executing Company OS orchestration, in-process `SessionRunner`, standard OIDC verification, `Policy`, `Proposal` resolution, `Gateway`, deterministic `Merge Gate`, and deterministic OS Monitoring. | **Sole holder of `Secrets` and sole caller of authenticated external networks and durable stores.** Scales horizontally across stateless replicas using PostgreSQL 16+ and the six swappable ports. |
| **3. Sandbox** | Lazy, disposable isolated compute provisioned per active compute-using `Session` to run shell commands, edit files, and execute code/tests on an isolated branch with explicit read-only `/blobs/<id>` inputs and bounded `BlobStore` exports. | **Zero stored secrets and unconditionally air-gapped networking** (`network = off`, `--network=none`). Required runtimes live in pinned OCI images—never custom TLS-MITM egress proxies or unisolated host shells. Isolated web browsing runs separately as a zero-workspace, zero-secret MCP `Connector` behind `Gateway`. |

---

## 3. System-Wide Runtime & Security Invariants

Every downstream subsystem spec obeys five non-negotiable architectural invariants derived from [`PRINCIPLES.md`](../../PRINCIPLES.md):

1. **Journaled Durability & Crash Convergence (`start == recover`):** Every turn boundary (LLM output, spend settlement, tool result, `External Action` registration, human `Proposal`, deterministic Git merge trailer `Sourdough-Merge-Id`) commits durably before advancing. On crash or restart, a surviving replica inspects authoritative durable state (`session_events`, `external_actions`, `main` merge history) and converges idempotently without duplicating side effects or losing rollback/audit records.
2. **Single-Active Lease Fencing Split From Lease-Independent Fact Settlement (`lease_epoch`):** At most one Server worker holds an active lease on a `Session` (or pending gated-merge `Proposal` fulfillment) at a time.
   - **Lease-Fenced Progression:** Appending `session_events`, advancing turns, and dispatching new outbound calls fence strictly against live `lease_epoch` so stale replicas fail closed immediately.
   - **Lease-Independent Fact Settlement:** Settling an already-dispatched `external_actions` receipt, recording aborted/partial LLM stream `cost_micros` or completed `Sandbox` compute micros into `budget_windows`, and writing `audit_log` are idempotent by call ID and MUST succeed even after `Company Pause` or lease loss so confirmed payments and real spend are never dropped.
   - All external network, Git, `SecretStore`, `BlobStore`, and `Sandbox` I/O executes strictly outside open PostgreSQL transactions.
3. **Idempotent External Effects & Safe Ambiguity Handling:** Every mutating `External Action` persists a deterministic `idempotency_key` and canonical request payload before upstream dispatch. If a timeout or crash leaves the outcome ambiguous (`unknown`), Sourdough **never blind-retries**—it exposes the ambiguity honestly and reconciles via read-only upstream check or explicit human confirmation.
4. **Defense-in-Depth Without Paralyzing Autonomy:** `Secrets` never enter `Sandboxes` or prompts; `Sandboxes` are unconditionally air-gapped (`network = off`); open-web search, unpinned `web_fetch`, and unpinned `Isolated Browser` execute strictly inside `workspace_blind` child `Sessions` (structurally blocking private-workspace IP exfiltration without taint prisons); `Policy`, `Budget`, protected Git paths (`COMPANY.md`, `.sourdough/**`), default peer-review protection on `skills/learning/SKILL.md` & `skills/verification/SKILL.md`, and the 4 Human Stops execute strictly in deterministic server code outside model reasoning.
5. **Priority Lanes, Backpressure & Explicit Bounds:** Control paths (`Company Pause`, `Secret` revocation, `Proposal` resolution, interactive steering) strictly preempt background work (P3 learning `Tasks`, bulk `Triggers`). Per-`Company` concurrency caps (`max_concurrent_sessions`), turn/wall-clock ceilings, response-size spilling to `BlobStore`, hard `Budget` ceilings, and trigger circuit breakers bound resource consumption.

---

## 4. Open-Core Boundary & Six Swappable Infrastructure Ports

**Local and Hosted Cloud are one product—not two separate products.** Both execute the exact same open-source Core (`openboa-ai/sourdough`), identical domain behavior, identical APIs, PostgreSQL 16+ `FORCE RLS` operational storage, standard OIDC authentication (`OIDC_ISSUER_URL` via `Authlib` PKCE & RFC 8628), and portable Git `Workspace` repositories + declarative company bundles. Open-source Core runs locally (`sourdough dev`) or self-hosted with BYOK keys or any configured OpenAI-compatible/provider `LlmGateway` endpoint—with **zero artificial self-host limits, zero paywalled security controls, zero billing tables, and zero cloud-vendor SDKs**.

PostgreSQL 16+ is standardized directly as Core's single relational substrate (`platform/db`) rather than wrapped in a speculative single-implementation repository port (`PRINCIPLES.md` #1, #8). The optional **Hosted Sourdough Service** lives in a **separate private repository** and attaches unmodified Core to managed 24/7 cloud infrastructure strictly through outer HTTP middleware and **six genuine swappable infrastructure ports**:

| Port Boundary | Behavioral Contract | Local / Self-Host Adapter | Hosted Cloud Adapter |
|---|---|---|---|
| **`GitProvider`** | `Workspace` lifecycle, isolated lazy per-`Task` branches, surgical exact-match edits, live `head_sha` bounded ranked & exact search (with mechanical `[EXPIRED]` tagging on `memory/**`), diffs, non-force 3-way branch merges, atomic single-commit squash/`--no-ff` CAS merges carrying `Sourdough-Merge-Id`, `find_merge_commit`, CAS reverts (`revert_commit`), and non-force emergency tree restore (`restore_tree`; protected paths & per-agent `writable_path_globs` gated by `Policy`) | Local bare/ODB Git repository (`Dulwich`) on disk (single-node local) or dedicated self-hosted Git ODB/RPC service (multi-replica) | Dedicated managed Git ODB/RPC adapter service (or bounded warm-clone worker) backed by durable versioned object storage |
| **`BlobStore`** | Content-addressed `put`, `get`, `delete` under separate `artifacts/` and TTL-reaped `ephemeral/` prefixes (bounded by `max_company_blob_bytes`) for large tool outputs, datasets, `Sandbox` mounted inputs/exports, and browser captures | Local filesystem directory or S3-compatible object store | Managed cloud object storage |
| **`EventBus`** | Ephemeral company-scoped `publish` / `subscribe` fan-out for compact state-invalidation hints and opt-in live `Session` streaming deltas (clients re-hydrate authoritative REST on reconnect) | In-process memory broadcast (single-node local) or dedicated session-mode PostgreSQL `LISTEN/NOTIFY` (multi-replica self-host) | Managed multi-replica pub/sub fan-out feeding SSE endpoints |
| **`SandboxProvider`** | `create`, archive-only incremental `sync_in` (including read-only `/blobs/<id>` mounts), `exec` (with unconditional post-exit process-group reaping and `billed_compute_seconds`), completed-only CBSE-hardened `capture_diff`, `export_blobs`, `destroy`, and bounded grace-window `reap_orphans` for lazy air-gapped (`network = off`) zero-secret compute | Local hardened OCI container runtime (`--network=none`, `seccomp`, rootless/`userns`; fails closed if unavailable) or control-plane-isolated MicroVM / user-space-kernel worker required in `ENV=production` / multi-tenant mode (never mounting `/var/run/docker.sock` inside the secret-holding Server container) | Managed cloud Sandbox / MicroVM runtime (`network = off`, `@sha256` digest-pinned, fast boot, `$0` idle) |
| **`SecretStore`** | Encrypt, store, retrieve, version-rotate (with in-flight grace window), and immediately revoke per-company `Secrets` server-side | Local OS keyring (`keyring`) or local AES-256-GCM vault (`cryptography`), or pluggable KMS/vault adapter | Managed cloud KMS envelope encryption + encrypted persistent per-company secret storage |
| **`LlmGateway`** | Provider-native async LLM invocation (`anthropic-native`, `openai-native` Responses `store=False`, `google-native`, `openai-compat`), streaming, native reasoning-effort passthrough, `workspace_blind` native web search/grounding, BYOK/provider credential injection, `Budget` ceiling checks, mid-stream `Company Pause` abort, opaque provider reasoning pass-through (`provider_opaque_json`), and exact integer `cost_micros` accounting | Direct official async provider SDKs via company BYOK `Secrets` or user-configured OpenAI-compatible endpoints | Hosted multi-provider LLM router & metering adapter (supports both managed subscription credits and per-company BYOK `Secrets`) |

*(Concrete PostgreSQL 16+ schema lives solely in [`platform/storage.md`](../platform/storage.md); concrete local, self-hosted, and hosted cloud deployment mappings live solely in [`reference/deployment.md`](../reference/deployment.md).)*

---

## 5. Two Clocks of Evolution (What Endures vs. What Swaps)

| Clock | Architectural Assets | Evolution Rule |
|---|---|---|
| **Slow Durable Truth** *(Endures for years)* | `Charter` (`COMPANY.md`), `.sourdough/**`, Git `Workspace` (`Memory`, `agentskills.io` `Skills`), PostgreSQL operational truth (`Proposals`, append-only `session_events`, `audit_log`), external HTTP/SSE contracts, and the 6 Port & `Tool` boundaries | Evolve strictly **additively and reversibly** (expand, migrate, switch, contract) with explicit compatibility guarantees. |
| **Fast Sacrificial Stack** *(Expect frequent replacement)* | Specific LLM models and provider SDK wire adapters, context/compaction heuristics, container/MicroVM/browser drivers, concrete UI screens, and individual `Connectors` | Keep local, thin, and easy to delete or swap—never cementing transient model limits or vendor behavior into durable truth. |

---

## 6. Provably Acyclic Dependency DAG

Core enforces a **strictly ordered, unidirectional, acyclic dependency graph** aligned 1:1 with the documentation domains and verified mechanically on every PR by AST fitness tests:

```mermaid
flowchart TD
    L6["Composition Root & Adapters (src/sourdough/adapters/ · external/)\nStartup Wiring · Concrete 6-Port Implementations · External Connector Drivers · Tool Registration · Deploy Configs"]
    L5["api/ (docs/reference/)\nHeadless HTTP/SSE Transport · sourdough CLI · Boundary Schema Parsing"]
    L4["company/ (docs/company-os/)\nOperating Model · Agents · Tasks · Triggers · Merge Gate · Deterministic OS Monitoring · Multi-Domain Use-Cases (Pause / Resolve / Reconcile / Export-Import) · Findings & Metrics"]
    L3["runtime/ (docs/agent-runtime/)\nSingle In-Process SessionRunner · Durable Sessions · Sandbox Orchestration · Memory · Autonomous Learning & Skills"]
    L2["security/ (docs/security/)\nStandard OIDC Auth & Identity · Secrets · Gateway (LLM / MCP [incl. Isolated Browser] / HTTP / Web Search & Fetch / Git Gates) · Pure Policy & Budgets · Proposal & External Action State · Audit"]
    L1["platform/ (docs/platform/)\nPostgreSQL 16+ Tx/RLS Runtime (platform/db) · Tenancy · Companies · Members · Workspace (Git) · Artifacts (BlobStore)"]
    L0["foundation/\n6 Swappable Port Protocols · Tool Contracts · Immutable Domain Types · Typed Errors · Scrubbing · Clock/ID"]

    L6 --> L5
    L5 --> L4
    L4 --> L3
    L3 --> L2
    L2 --> L1
    L1 --> L0
```

*(Any layer may import `foundation/` directly, and higher layers may call lower layers downward along the DAG; upward and cyclic imports are forbidden.)*

### How Real Flows Stay Strictly Cycle-Free & Single-Owner
- **Single-Owner Table Writes:** Each layer owns state transitions and SQL queries strictly for its own tables (`platform/` owns `companies`, `members`, `users`, `user_sessions`, `api_keys`, `auth_audit_log`; `security/` owns `connectors`, `secrets`, `proposals`, `external_actions`, `budget_windows`, `idempotency_keys`, `audit_log`; `runtime/` owns `sessions`, `session_events`; `company/` owns `agents`, `triggers`, `tasks`, `findings`). `platform/db` provides only the shared PostgreSQL pool, transaction context, `SET LOCAL` RLS binding, and narrow `SECURITY DEFINER` helpers—never cross-domain business logic.
- **Agent invoking Company OS tools (`agent_list`, `task_create`, `task_query`, `task_complete`, `task_cancel`, `workspace_attest`, `session_spawn_child`, `session_message`, `session_wait`, `session_cancel`, `trigger_*`, `trace_query`, `finding_record`, `proposal_request`):** `runtime/` depends solely on the generic `Tool` contract in `foundation/`; the Composition Root registers `company/` tool handlers into `runtime/` at startup—zero `runtime -> company` import.
- **Multi-Domain Atomic Use-Cases (`resolve_proposal`, `pause_company`, `resume_company`, `reconcile_external_action`, `complete_task`):** `api/` calls `company/`, which opens one `platform/db` transaction and invokes pure state transitions and domain-owned writes downward across `company/` -> `runtime/` -> `security/` -> `platform/` in strict top-down lock order—zero `security -> runtime` or `security -> company` upward mutation!

### Mandatory Structural Invariants (AST-Enforced)
1. **Strict Downward Acyclic Order:** `api -> company -> runtime -> security -> platform -> foundation`. No lower layer may import a higher layer, and zero module cycles may exist.
2. **Adapter & Driver Isolation:** Concrete database drivers live strictly in `platform/db`; concrete Git libraries, object-store SDKs, container/MicroVM SDKs, KMS SDKs, official LLM provider SDKs, and HTTP/MCP connector drivers (`external/`) live **strictly inside adapter implementations** behind the 6 Swappable Infrastructure Ports and `Gateway`—never imported by pure domain logic. All external I/O executes outside open PostgreSQL transactions.
3. **Zero Core-to-Deploy or Commercial Coupling:** Core never imports `deploy/`, billing/subscription logic, or cloud-vendor SDKs; hosted adapters plug in solely at the Composition Root.
4. **Domain Neutrality:** Core contains zero single-industry schemas, policies, or UI tabs; vertical capabilities attach strictly via `Connectors`, `.sourdough/**`, and `COMPANY.md`.
