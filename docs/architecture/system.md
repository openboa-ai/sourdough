# System Architecture

Sourdough translates [`TASTE.md`](../../TASTE.md), [`WHITEPAPER.md`](../../WHITEPAPER.md), and [`PRINCIPLES.md`](../../PRINCIPLES.md) into one clean separation of concerns: **a physically isolated, single-company Sovereign Node beneath, and Sourdough's domain-independent AI-Native Company OS on top.**

Every `Company` is a self-contained **Sovereign Node** owning its own `Charter` (`COMPANY.md`), dedicated embedded SQLite WAL operational ledger (`state.db`), dedicated standard Git `Workspace`, content-addressed `BlobStore`, server-only `SecretStore`, cryptographic `Node` identity, and local device-key `Members`—**zero shared multi-tenant database, zero external auth/governance custody, and zero commercial control-plane plumbing in Core.** One human operator can run and switch cleanly across multiple physically isolated `Companies` (hosted locally, on a user-owned VPS/VPC, or on dedicated single-tenant cloud boxes) from the exact same static Web UI, native app, or `sourdough` CLI over Direct HTTPS or an outbound-only end-to-end encrypted (`E2EE`) relay.

---

## 1. Two-Layer Conceptual Stack & Bidirectional Reality Loop

Sourdough is not a one-way ticket runner and is built for **99% human absence**. Sovereign purpose, hard boundaries, and asynchronous taste anchors flow downward into multi-day autonomous execution where living `Agents` carry operational taste, while **time-compressed verified outcomes, rare sovereign `Proposals`, and evidence-backed `Findings` from reality flow upward** (staying completely silent on healthy operation and interrupting outbound channels strictly on `Waiting on you` transitions) to compound company capability and expand the founder's own vision:

```mermaid
flowchart TD
    subgraph Surfaces["Headless-First Sovereign Surfaces (Device-Key Signed · Attach Anything Above)"]
        Web["Static Web UI"]
        Apps["Native Desktop / Mobile Apps"]
        CLI["sourdough CLI"]
        Channels["Channel Connectors\n(Webhooks · Messaging · Custom Clients)"]
    end

    subgraph CompanyOS["Sourdough Company OS (Unique 0->1 Layer · company/)"]
        Company["Company & Charter\nSovereign Company · Charter (COMPANY.md) · Device-Key Members · Living Agents · Policy & Budget"]
        Work["Autonomous Work, Merge Gate & OS Monitoring\nTasks & Peer Collaboration · Triggers ($0 Idle) · Single-Owner Writes\nDeterministic Merge Gate (.sourdough/**) · Deterministic OS Monitoring · 4 Human Stops · Reality Findings"]
    end

    subgraph Engine["Swappable Agent Engine & Zero-Trust Security"]
        Runtime["Agent Runtime (runtime/)\nSingle In-Process SessionRunner + Provider-Native LlmGateway Port\nDurable Task-Bound Sessions ($0 Idle · lease_epoch) · Lazy Air-Gapped Zero-Secret Sandboxes\nGit Memory & Live Search · agentskills.io Skills"]
        Security["Zero-Trust Security & Gateway (security/)\nCryptographic Ed25519 Device Auth & Signed Step-Up · Server-Only SecretStore\nSingle Outbound Gateway (LLM / MCP [incl. Isolated Browser] / HTTP / Web Search & Fetch / Git Gates)\nDeterministic Policy & Budgets · 4 Human Stops (Proposals) · Scrubbing · Immutable Audit"]
    end

    subgraph Platform["Physically Isolated Sovereign Node (SQLite WAL) & Six Swappable Infrastructure Ports"]
        SQLite[("SQLite 3.45+ WAL\nDedicated Per-Company state.db (platform/db)")]
        Git[("GitProvider\nStandard Git Workspace")]
        Blob[("BlobStore\nLarge Artifacts & Sandbox I/O")]
        Remote["RemoteTransport\nLoopback / Direct HTTPS / Outbound E2EE Relay"]
        Compute["SandboxProvider\nAir-Gapped Zero-Secret Compute"]
        Secrets["SecretStore\nServer-Only Secrets"]
        LLM["LlmGateway\nProvider-Native Model Routing & Metering"]
    end

    Surfaces <-->|"Signed Intent & Judgments Down · E2EE Verified Progress, Proposals & Findings Up"| CompanyOS
    CompanyOS --> Runtime
    CompanyOS --> Security
    Runtime -->|"All External Calls & Protected Writes"| Security
    Runtime -->|"Session Persistence, Workspace Reads, Blobs & Compute"| Platform
    Security -->|"Secrets, Policy/Audit State, Git Gates & External Calls"| Platform
```

- **Company OS (`company/`):** Owns what makes an organization genuinely autonomous—`Company`, `Charter` (`COMPANY.md`), sovereign `Members` & paired devices, persistent living `Agents` (never sliced into rigid job-role enums), single-owner `Tasks` (including cross-agent delegation, peer review, and autonomous learning runs), `$0`-idle `Triggers`, the deterministic server **`Merge Gate`** (running pinned `main` `.sourdough/checks.json` at `$0` LLM cost plus optional branch-protection review rules), **deterministic `$0`-LLM OS Monitoring**, multi-domain ACID use-case coordination (`pause_company`, `resume_company`, `resolve_proposal`, `reconcile_external_action`, `complete_task`), the 4 irreducible human stops (`Proposals`), honest outcome metrics, and reality-backed `Findings`. Contains **zero single-industry schemas**; any vertical runs purely on top via `Charter`, `.sourdough/**`, and `Connectors`.
- **Agent Runtime Engine (`runtime/`):** Runs one unified, in-process **`SessionRunner`** turn loop paired with the swappable, provider-native **`LlmGateway`** port (`anthropic-native`, `openai-native`, `google-native`, and `openai-compat`, plus optional loopback-only non-production tool-less CLI adapters `codex-cli`, `claude-cli`, and `gemini-cli` when explicitly bound), one task-bound append-only `Session` model (monotonic physical isolation scopes `standard | read_only | workspace_blind` + `fresh_context`), lazy air-gapped zero-secret `Sandboxes` with explicit `BlobStore` mount/export bridges, Git-backed `Memory` with live search, and portable `agentskills.io` `Skills` (including default shared `skills/learning/SKILL.md` and `skills/verification/SKILL.md`).
- **Zero-Trust Security & Sovereign Platform (`security/`, `platform/`):** Enforces physical 1-company-per-node isolation (`state.db` + `workspace.git/` + `blobs/` + `vault` + `node.key` under an exclusive `node.lock`), cryptographic Ed25519 device-key authentication with signed interactive step-up challenges (zero ambient cookies, zero CSRF surface, zero external SaaS login dependency), server-only secret custody, deterministic `Policy` & exact integer `Budget` enforcement, single-chokepoint `Gateway` mediation for every network-touching capability (structurally isolating open-web browsing/search into `workspace_blind` child `Sessions`), and single-master storage across SQLite WAL (`platform/db`), Git (`GitProvider`), and large artifacts (`BlobStore`).

---

## 2. Three-Tier Runtime Topology (Process & Trust Boundaries)

- **Headless-First Sovereign Control Plane:** Every capability exposed in the Web UI runs over the exact same device-signed HTTP/SSE API (`/api/v1`) used by native apps, the `sourdough` CLI, and outbound E2EE relay tunnels—zero UI-only backdoors and zero ambient cookies.
- **Single Sovereign Node Process, Zero-Secret Compute:** Each mounted `Company` runs strictly single-writer over its dedicated `state.db` inside one async `sourdough-server` daemon (which may mount 1 company on a dedicated cloud box or N physically isolated company directories locally/on a VPS—each company owning its own isolated DB, Git ODB, BlobStore, SecretStore, and in-process SSE event bus). `SessionRunner` executes **in-process** with strictly Sourdough-injected server-side tools (zero host-local file/shell built-ins and zero autonomous CLI agent harnesses on the Server host; optional loopback-only non-production tool-less CLI inference adapters run strictly behind `LlmGateway` containment when explicitly bound).

| Runtime Tier | Responsibilities | Trust & Credential Boundary |
|---|---|---|
| **1. Surfaces** | Static Web UI ([`company-os/experience.md`](../company-os/experience.md)), native Desktop/Mobile apps, `sourdough` CLI, and inbound channel `Connectors`. | Holds strictly the human's personal **Ed25519 Device Key** (WebCrypto non-extractable key / OS Keyring / Secure Enclave). Signs every API request directly (or inside an E2EE tunnel over `RemoteTransport`). Never accesses durable stores or company `Secrets` directly. |
| **2. Sovereign Node (`sourdough-server`)** | Single-writer async control plane executing Company OS orchestration, in-process `SessionRunner`, cryptographic device-key & step-up verification, `Policy`, `Proposal` resolution, `Gateway`, deterministic `Merge Gate`, deterministic OS Monitoring, and in-process SSE fan-out. | **Sole holder of company `Secrets`, `state.db`, `workspace.git`, and governance truth.** Never delegates governance approval or plaintext company data to any external shared vendor DB. |
| **3. Sandbox** | Lazy, disposable isolated compute provisioned per active compute-using `Session` to run shell commands, edit files, and execute code/tests on an isolated branch with explicit read-only `/blobs/<id>` inputs and bounded `BlobStore` exports. | **Zero stored secrets and unconditionally air-gapped networking** (`network = off`, `--network=none`). Required runtimes live in pinned OCI images—never custom TLS-MITM egress proxies or unisolated host shells. Isolated web browsing runs separately as a zero-workspace, zero-secret MCP `Connector` behind `Gateway`. |

---

## 3. System-Wide Runtime & Security Invariants

Every downstream subsystem spec obeys five non-negotiable architectural invariants derived from [`PRINCIPLES.md`](../../PRINCIPLES.md):

1. **Journaled Durability & Crash Convergence (`start == recover`):** Every turn boundary (LLM output, spend settlement, tool result, `External Action` registration, human `Proposal`, deterministic Git merge trailer `Sourdough-Merge-Id`) commits durably to SQLite WAL (`synchronous = FULL`) before advancing. On restart or VM replacement, the node inspects authoritative durable state (`session_events`, `external_actions`, `main` merge history) and converges idempotently without duplicating side effects or losing rollback/audit records.
2. **Single-Active Lease Fencing Split From Lease-Independent Fact Settlement (`lease_epoch`):** At most one async worker coroutine holds an active lease on a `Session` (or pending gated-merge `Proposal` fulfillment) at a time.
   - **Lease-Fenced Progression:** Appending `session_events`, advancing turns, and dispatching new outbound calls fence strictly against live `lease_epoch` so paused, cancelled, or stale coroutines fail closed immediately.
   - **Lease-Independent Fact Settlement:** Settling an already-dispatched `external_actions` receipt, converging an already-landed `GitProvider.merge_branch` commit (`tasks.status = 'done'`, `tasks.rollback_ref`, `tasks.merge_receipt_json`, `proposals.fulfillment_status = 'completed'`), recording aborted/partial LLM stream `cost_micros` or completed `Sandbox` compute micros into `budget_windows`, and writing `audit_log` are idempotent by call/merge ID and MUST succeed even after `Company Pause` or lease loss so confirmed payments, landed `main` commits, and real spend are never dropped.
   - All external network, Git, `SecretStore`, `BlobStore`, `RemoteTransport`, and `Sandbox` I/O executes strictly outside open SQLite `BEGIN IMMEDIATE` transactions.
3. **Idempotent External Effects & Safe Ambiguity Handling:** Every mutating `External Action` persists a deterministic `idempotency_key` and canonical request payload before upstream dispatch. If a timeout or crash leaves the outcome ambiguous (`unknown`), Sourdough **never blind-retries**—it exposes the ambiguity honestly and reconciles via read-only upstream check or explicit signed human confirmation.
4. **Defense-in-Depth & Zero-Vendor-DB Sovereignty:** `Secrets` never enter `Sandboxes` or prompts; `Sandboxes` are unconditionally air-gapped (`network = off`); open-web search, unpinned `web_fetch`, and unpinned `Isolated Browser` execute strictly inside `workspace_blind` child `Sessions` (structurally blocking private-workspace IP exfiltration without taint prisons); `Policy`, `Budget`, protected Git paths (`COMPANY.md`, `.sourdough/**`, `skills/learning/SKILL.md`, `skills/verification/SKILL.md`, `require_owner_approval_paths`), device-key signature verification, and the 4 Human Stops execute strictly in deterministic code inside the Company's own Sovereign Node.
5. **Priority Lanes, Backpressure & Explicit Bounds:** Control paths (`Company Pause`, `Secret` revocation, `Proposal` resolution, interactive steering) strictly preempt background work (P3 learning `Tasks`, bulk `Triggers`). Per-`Company` concurrency caps (`max_concurrent_sessions`), turn/wall-clock ceilings, response-size spilling to `BlobStore`, hard `Budget` ceilings, and trigger circuit breakers bound resource consumption.

---

## 4. Open-Core Boundary & Six Swappable Infrastructure Ports

**Local, Self-Hosted VPS/BYOC, and Dedicated Single-Tenant Cloud Boxes run the exact same open-source Sovereign Node binary.** Open-source Core (`openboa-ai/sourdough`) contains **zero SaaS account/login logic, zero multi-tenant shared-DB/RLS plumbing, zero billing/subscription tables, zero paywalled security controls, and zero cloud-vendor SDKs**.

Embedded SQLite 3.45+ (WAL) is standardized directly as Core's single relational substrate (`platform/db`) rather than wrapped in a speculative `N=1` repository port (`PRINCIPLES.md` #1, #8), and single-node SSE pub/sub runs cleanly in-process. Volatile infrastructure and remote reachability swap strictly behind **six genuine swappable infrastructure ports**:

| Port Boundary | Behavioral Contract | Local / Self-Host Adapter | Dedicated Box / BYOC Host Adapter |
|---|---|---|---|
| **`GitProvider`** | `Workspace` lifecycle, isolated lazy per-`Task` branches, surgical exact-match edits, live `head_sha` bounded ranked & exact search (with mechanical `[EXPIRED]` tagging on `memory/**`), diffs, non-force 3-way branch merges, atomic single-commit squash/`--no-ff` CAS merges carrying `Sourdough-Merge-Id`, `find_merge_commit`, CAS reverts (`revert_commit`), and non-force emergency tree restore (`restore_tree`; protected paths & per-agent `writable_path_globs` gated by `Policy`) | Local bare/ODB Git repository (`Dulwich`) under `<company_dir>/workspace.git/` | Local bare Git ODB on persistent volume paired with optional encrypted remote Git / object-store mirror sync |
| **`BlobStore`** | Content-addressed `put`, `get`, `delete` under separate `artifacts/` and TTL-reaped `ephemeral/` prefixes (bounded by `max_company_blob_bytes`) for large tool outputs, datasets, `Sandbox` mounted inputs/exports, and browser captures | Local filesystem directory (`<company_dir>/blobs/`) or user-owned S3-compatible object store | Dedicated per-company encrypted object-store bucket/prefix (elastic storage independent of local disk) |
| **`RemoteTransport`** | Remote surface connectivity and content-free/E2EE `Waiting on you` push-wake signaling without opening inbound firewall ports or exposing plaintext company data to any relay | Loopback (`127.0.0.1`) or Direct HTTPS / private overlay network (`DirectTransport`), OR open outbound-only **E2EE Blind Relay** client (`WSS 443`, Noise X25519 + XChaCha20-Poly1305) | Outbound-only **E2EE Blind Relay** client (`WSS 443`) + content-free/E2EE Push Wake (with optional Direct HTTPS / private VPC endpoint) |
| **`SandboxProvider`** | `create`, archive-only incremental `sync_in` (including read-only `/blobs/<id>` mounts), `exec` (with unconditional post-exit process-group reaping and `billed_compute_seconds`), completed-only CBSE-hardened `capture_diff`, `export_blobs`, `destroy`, and bounded grace-window `reap_orphans` for lazy air-gapped (`network = off`) zero-secret compute | Local hardened OCI container runtime (`--network=none`, `seccomp`, rootless/`userns`; fails closed if unavailable) or host-isolated MicroVM / user-space-kernel runtime required in `ENV=production` | Dedicated air-gapped MicroVM / user-space-kernel runtime (`network = off`, `@sha256` digest-pinned, fast boot, `$0` idle) |
| **`SecretStore`** | Encrypt, store, retrieve, version-rotate (with in-flight grace window), and immediately revoke per-company `Secrets` server-side | Local OS keyring (`keyring`) or local AES-256-GCM vault (`cryptography`, `<company_dir>/vault.enc`) | Per-company encrypted vault or customer/box KMS envelope adapter |
| **`LlmGateway`** | Provider-native async LLM invocation (`anthropic-native`, `openai-native` Responses `store=False`, `google-native`, `openai-compat`, plus optional loopback-only non-production tool-less CLI adapters `codex-cli`, `claude-cli`, `gemini-cli`), streaming, native reasoning-effort passthrough, `workspace_blind` native web search/grounding, BYOK/provider credential injection, `Budget` ceiling checks, mid-stream `Company Pause` abort, opaque provider reasoning pass-through (`provider_opaque_json`), and exact integer `cost_micros` accounting | Direct official async provider SDKs via company BYOK `Secrets`, user-configured OpenAI-compatible endpoints, or explicitly bound local loopback tool-less CLI adapters (`<data_dir>/llm.json`) | Direct BYOK SDKs and/or user-configured zero-data-retention (`ZDR`) credit proxy endpoint (CLI adapters rejected in `ENV=production`) |

*(Concrete single-company SQLite WAL schema lives solely in [`platform/storage.md`](../platform/storage.md); concrete local, self-hosted VPS/BYOC, and dedicated single-tenant box deployment mappings live solely in [`reference/deployment.md`](../reference/deployment.md).)*

---

## 5. Two Clocks of Evolution (What Endures vs. What Swaps)

| Clock | Architectural Assets | Evolution Rule |
|---|---|---|
| **Slow Durable Truth** *(Endures for years)* | `Charter` (`COMPANY.md`), `.sourdough/**`, Git `Workspace` (`Memory`, `agentskills.io` `Skills`), per-company SQLite WAL operational truth (`Proposals`, append-only `session_events`, `audit_log`), device-signed HTTP/SSE & E2EE relay wire protocols, and the 6 Port & `Tool` boundaries | Evolve strictly **additively and reversibly** (expand, migrate, switch, contract) with explicit compatibility guarantees. |
| **Fast Sacrificial Stack** *(Expect frequent replacement)* | Specific LLM models and provider SDK wire adapters, context/compaction heuristics, container/MicroVM/browser drivers, concrete UI screens, and individual `Connectors` | Keep local, thin, and easy to delete or swap—never cementing transient model limits or vendor behavior into durable truth. |

---

## 6. Provably Acyclic Dependency DAG

Core enforces a **strictly ordered, unidirectional, acyclic dependency graph** aligned 1:1 with the documentation domains and verified mechanically on every PR by AST fitness tests:

```mermaid
flowchart TD
    L6["Composition Root & Adapters (src/sourdough/adapters/ · external/)\nStartup Wiring · Concrete 6-Port Implementations · External Connector Drivers · Tool Registration · Deploy Configs"]
    L5["api/ (docs/reference/)\nHeadless Device-Signed HTTP/SSE Transport · E2EE Tunnel Framing · sourdough CLI · Boundary Schema Parsing"]
    L4["company/ (docs/company-os/)\nOperating Model · Agents · Tasks · Triggers · Merge Gate · Deterministic OS Monitoring · Multi-Domain Use-Cases (Pause / Resolve / Reconcile / Export-Import) · Findings & Metrics"]
    L3["runtime/ (docs/agent-runtime/)\nSingle In-Process SessionRunner · Durable Sessions · Sandbox Orchestration · Memory · Autonomous Learning & Skills"]
    L2["security/ (docs/security/)\nCryptographic Ed25519 Device Auth & Signed Step-Up · Secrets · Gateway (LLM / MCP [incl. Isolated Browser] / HTTP / Web Search & Fetch / Git Gates) · Pure Policy & Budgets · Proposal & External Action State · Audit"]
    L1["platform/ (docs/platform/)\nPer-Company SQLite WAL Runtime (platform/db) · Node Sovereignty & Lifecycle · Members & Devices · Workspace (Git) · Artifacts (BlobStore)"]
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
- **Single-Owner Table Writes:** Each layer owns state transitions and SQL queries strictly for its own tables (`platform/` owns `company`, `members`, `member_devices`, `pairing_invites`; `security/` owns `connectors`, `secrets`, `proposals`, `external_actions`, `budget_windows`, `idempotency_keys`, `audit_log`; `runtime/` owns `sessions`, `session_events`, `trigger_inputs`, `session_exports`, `task_publications`; `company/` owns `agents`, `triggers`, `tasks`, `findings`). `platform/db` provides only the per-company SQLite WAL connection manager, `BEGIN IMMEDIATE` transaction guard, migrations, and `node.lock` enforcement—never cross-domain business logic. Upward cross-layer SQL writes (`platform` -> higher, `security` -> higher, `runtime` -> `company`) are mechanically forbidden by `tests/unit/test_architecture.py`.
- **Agent invoking Company OS tools & Clean `L3 -> L4` Boundary:** `runtime/` depends solely on generic `Tool` contracts in `foundation/` and narrow injected L3 callback protocols (`CompanyLifecycleSink`, `TaskCompletionRecovery`); the Composition Root wires `company/` tool handlers and the concrete L4 `SqlCompanyLifecycleSink` into `SessionRunner` at startup so in-transaction `tasks`/`triggers`/`findings` transitions execute strictly inside `company/`—zero `runtime -> company` import and zero direct `runtime/` SQL writes to `company/`-owned tables (`agents`, `triggers`, `tasks`, `findings`).
- **Multi-Domain Atomic Use-Cases (`resolve_proposal`, `pause_company`, `resume_company`, `reconcile_external_action`, `complete_task`):** `api/` calls `company/`, which opens one SQLite `BEGIN IMMEDIATE` transaction on that company's `state.db` and invokes pure state transitions and domain-owned writes downward across `company/` -> `runtime/` -> `security/` -> `platform/`—zero `security -> runtime` or `security -> company` upward mutation!
- **Incoming events during work.** The company layer admits each matching webhook and schedules work under the trigger's limits. The runtime stores each accepted input in that same transaction. It records delivery of the exact batch shown to a top-level agent when the corresponding model response commits. The agent decides how to use the evidence.

### Mandatory Structural Invariants (AST-Enforced)
1. **Strict Downward Acyclic Order:** `api -> company -> runtime -> security -> platform -> foundation`. No lower layer may import a higher layer, and zero module cycles may exist.
2. **Adapter & Driver Isolation:** Concrete SQLite drivers live strictly in `platform/db`; concrete Git libraries, object-store SDKs, remote-relay transport drivers, container/MicroVM SDKs, KMS SDKs, official LLM provider SDKs, and HTTP/MCP connector drivers (`external/`) live **strictly inside adapter implementations** behind the 6 Swappable Infrastructure Ports and `Gateway`—never imported by pure domain logic. All external I/O executes outside open SQLite transactions.
3. **Zero Core-to-Deploy or Commercial Coupling:** Core never imports `deploy/`, commercial account/billing/subscription logic, or cloud-vendor SDKs; commercial hosting infrastructure attaches strictly outside Core via immutable SemVer releases and the 6 Ports.
4. **Domain Neutrality:** Core contains zero single-industry schemas, policies, or UI tabs; vertical capabilities attach strictly via `Connectors`, `.sourdough/**`, and `COMPANY.md`.
