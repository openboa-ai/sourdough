# System Architecture

Sourdough translates [`TASTE.md`](../../TASTE.md), [`WHITEPAPER.md`](../../WHITEPAPER.md), and [`PRINCIPLES.md`](../../PRINCIPLES.md) into one minimal, agent-native Company OS: **lock deterministic institutional boundaries around living autonomous agents, delegate inner reasoning and sub-agent parallelism natively to pluggable harnesses inside disposable sandboxes, and own strictly the domain-independent Company OS seam.**

One `sourdough-server` process binds to **one physically isolated single-company Sovereign Node** (`<company_dir>`: `state.db`, `company.git/`, `vault.enc`, `logs/`, `node.lock`)—zero shared multi-tenant database, zero external SaaS login/billing logic, and zero custom turn-by-turn agent harness reimplementation in Core.

---

## 1. First-Principles Institutional & Architectural Foundations

Sourdough's primitives derive directly from four enduring realities of autonomous organizations rather than analogies to human office software:

1. **Why a Company Endures—and Evolves—in an Agent-Native Era:** As raw execution and search costs approach zero, three enduring scarcities justify the institution: (a) **compounding institutional truth** (accumulated domain context, failed experiments, operational taste, and verified judgments), (b) **sovereign legal and moral accountability** (rejecting the error of anthropomorphizing agents as equal teammates—humans remain **Sovereign Principals** who hold purpose, values, taste anchors, and irreversible risk), and (c) **correlated risk and custody control** inside closed deterministic boundaries. An agent-native company reallocates five irreducible functions: Sovereign Purpose & Accountability (founder), Continuous Value Creation (living `Agents`), Deterministic Coordination & Resource Control (OS ledger & policy), Reality-Grounded Independent Verification (`Verification Gate` & clean-room `audit`), and External Sensing & Self-Pruning Memory (`Signals`, `Triggers`, and 3-Plane `Memory`).
2. **Empirical Physics of Multi-Agent Organizations:** The reliable gain of multiple agents is **parallel wall-clock speed across independent streams plus structurally separated independent verification**, not free-form consensus debates. At scale, four pathologies reliably emerge unless prevented structurally: shared-resource exhaustion by low-priority background work, information cascades copying unverified summaries, severe rule bloat where guidelines are appended far more often than pruned, and overlapping ownership causing duplicate or clobbered work. Prompt persuasion and virtual incentives fail under load; only externalized hard institutions hold—priority capacity reservation, atomic first-claim ownership, disjoint write leases, verbatim evidence sharing, pre-commit freshness checks, and immediate credential revocation—coordinating peers through mission mandates and shared durable state rather than agent chatrooms.
3. **Living Asynchronous External World:** A real company operates inside an external world of APIs, webhooks, markets, counterparties, and external humans that mutate continuously and reply over minutes, hours, or days. Within Sourdough's constitution, human involvement is minimized strictly to the Sovereign Principal at the four irreducible human stops; external systems and external humans are unified outside the boundary as the untrusted **External World** mediated through symmetric outbound **`Actions`** and inbound **`Signals`**, with `$0`-idle asynchronous waiting and physical containment preventing unauthorized workarounds.
4. **Reasoning Backward From the 3–10 Year Endgame (Two Clocks):** Over a three-to-ten-year horizon, frontier models and individual harnesses become interchangeable commodities. Sourdough keeps volatile layers thin and replaceable while investing permanently in five atomic durable pillars: (1) Multi-World Causal Ledger (SQLite WAL + Dual-Plane Git `Workspaces`), (2) Reality-Grounded Verification (`Verification Gate`), (3) Externalized Hard Constitution & Custody (`SecretStore`, `Gateway`, exact integer `Budget`, `0ms` `Company Pause`, 4 Human Stops), (4) `$0`-Idle Asynchronous Living Rhythm (`Trigger`, `Signal`, `waiting`, lane-free partitioned priority queue), and (5) Separated Self-Pruning Compounding Memory (`Company Memory` vs `Agent Memory` vs lossless ledger).

### Conceptual Stack & Bidirectional Reality Loop

Sovereign purpose (`Charter`), hard boundaries (`Policy` & `Budget`), and rare human judgments flow downward; time-compressed verified progress (`Briefing`), pinned `Proposals`, and verbatim-evidence `Findings` flow upward.

```mermaid
flowchart TD
    subgraph External["External World (Living Async Reality · Untrusted)"]
        ExtWorld["External APIs · Webhooks · Markets · External Humans"]
    end

    subgraph Surfaces["Headless-First Surfaces (Control Plane · 127.0.0.1)"]
        Founder["sourdough CLI · Web / Native Clients · External Proxies\nCharter · Policy · Briefing · 4 Human Stops · 1-Click Undo"]
    end

    subgraph CompanyOS["Sourdough Company OS (company/ · L2 Unique 0->1 Layer)"]
        Signals["Inbound Ledger: external_signals\nIdempotent Dedup · 4-Step Router · Signal-Before-Wait"]
        Triggers["Trigger Engine: triggers (cron / timer / signal)\n$0 Precheck · claim_key Dedup"]
        WorkQueue["Unified Work Board & Partitioned Priority Queue: work\nopen / queued / running / waiting ($0) / blocked / done / no_op\npartition_key=1 · priority + P1 Reserve + Aging · available_at · lease_until"]
        VerGate["Verification Gate & Governance\nChangesets (0..N per Work · Host-Staged CAS · [Undo])\nTier-0 Deterministic -> Tier-1 Clean-Room audit -> Tier-2 Proposals\nShared Evidence Board (findings) · 3-Plane Memory · 0ms Pause"]
        Outbound["Outbound Gateway: external_actions\nSSRF DNS-Pin · Zero-Secret · Integer Budgets\nRead Retry vs Write/Financial Query-First Reconcile"]
    end

    subgraph Worlds["Dual-Plane Workspaces & Storage (platform/ · L1)"]
        Stores["SQLite 3.45+ WAL (state.db · 15 STRICT Tables)\nBuilt-in company.git + Attached Workspaces (0..N)"]
    end

    subgraph Runtime["Portable Execution Boundary (platform/ · L1 Swappable)"]
        Sandbox["SandboxProvider -> SandboxProcess\nContainer / OS Sandbox / MicroVM (Air-Gapped Checks · Zero Secrets)"]
        Harness["WorkerPort + Open HarnessRegistry -> HarnessDriver\nCodex · Claude · Gemini · ACP · Scripted\nNative Sub-Agents & Code Mode Inside Sandbox"]
    end

    ExtWorld -->|"POST /api/v1/signals (Untrusted)"| Signals
    Signals -->|"Wake waiting Work OR Route via signal Trigger"| WorkQueue
    Triggers -->|"$0 Precheck Pass -> Enqueue"| WorkQueue
    Surfaces <-->|"HTTP /api/v1 & SSE /api/v1/events (host.token)"| CompanyOS

    WorkQueue -->|"Dispatch Multi-Partition Runs (per_agent_cap + P1 reserve)"| Sandbox
    Sandbox --> Harness
    Harness <-->|"Worker Plane ONLY: 8 MCP Tools + /llm-proxy"| VerGate
    Harness -.->|"sourdough_wait ($0 Sleep)"| WorkQueue
    Harness -.->|"sourdough_external_call"| Outbound
    Outbound <-->|"Mediated & Audited Actions"| ExtWorld
    VerGate -->|"ACID State & Host-Staged CAS Changesets"| Stores
```

---

## 2. Three-Tier Runtime Topology (Process & Trust Boundaries)

`sourdough-server` exposes **two strictly separated HTTP listeners** so untrusted worker compute can never reach founder control routes:

| Runtime Tier | Responsibilities | Trust & Credential Boundary |
|---|---|---|
| **1. Control Plane Listener (`api/`)** | `sourdough` CLI, headless `/api/v1` REST (including `POST /api/v1/signals`), `/api/v1/events` SSE, `/healthz`. | Bound **exclusively** to `127.0.0.1:<port>` with `0600` bearer `host.token`, strict loopback `Host` header check, and non-loopback CORS denial. Remote exposure or multi-user auth attaches outside Core via standard TLS/VPN proxies. |
| **2. Company OS & Worker Listener (`sourdough-server`)** | Single-writer async daemon owning SQLite WAL (`state.db`), canonical built-in `company.git`, attached `Workspace` registrations, encrypted `SecretStore`, `Gateway` (`OutboundGateway` + `LlmBudgetProxy`), `Verification Gate`, `$0`-idle `Trigger` + `Signal` engines, partitioned priority scheduler, and the isolated **Worker Plane Listener** (mounting **ONLY** `/mcp`, `/llm-proxy/*`, and authenticated `/git/{workspace_slug}.git/*`; `404` on all else). | **Sole holder of company `Secrets`, `state.db`, `company.git`, and governance authority.** Never runs host `git` inside untrusted worker clones and never mounts secrets or bare Git repositories into worker compute. |
| **3. Isolated Worker Compute (`Run`)** | Pluggable native `Harness` (`codex`, `claude`, `gemini`, generic `acp`, or `$0` `scripted`) executing inside disposable standalone clone(s) under `SandboxProvider -> SandboxProcess` containment, using native `Sub-Agents` and programmatic tool execution strictly inside the sandbox. | **Zero company secrets, zero access to `<company_dir>` (`state.db`, `vault.key`, `host.token`, `company.git`), and distinct per-`Run` ephemeral Bearer tokens** (`mcp_token` and `llm_proxy_token`, both revoked in `0ms`). Standing checks and prechecks always run air-gapped (`--network=none` / no-network OS sandbox). |

---

## 3. Six Non-Negotiable Architectural Invariants

1. **Zero Secrets in Worker Compute:** Company `Secrets` live strictly inside `SecretStore`, are injected strictly server-side inside `OutboundGateway` (`scope='connector'`) or `LlmBudgetProxy` (`scope='llm_provider'`), and are scrubbed by `SecretScrubber` across logs, errors, and receipts—retaining rotated/revoked versions until all pre-rotation in-flight `Runs` drain. Detected secret leaks in workspace submissions **fail closed and reject**.
2. **Worker Plane Git Smart-HTTP Isolation & Multi-`Changeset` CAS Verification:** Workers operate on work-scoped persistent clones (`company` alone, or dual clones for `attached_git` + `company`) pointing `origin` at `http://sourdough.local/git/<slug>.git` with zero host paths, ports, or tokens persisted in `.git/config` (ephemeral per-run `GIT_CONFIG_*` `insteadOf` + Bearer auth injected at launch). On `git push`, the host never runs `git` inside worker clones: it unpacks into an isolated bare staging repo seeded strictly from `default_branch` (`core.hooksPath=/dev/null`, `transfer.fsckObjects=true`, `transfer.unpackLimit=1`, zero `alternates` to hidden refs), checks escaping/chained symlinks, submodules, `.git`/`.gitmodules`, bounded object inflation, active secrets across all new commits/blobs, `writable_paths`, `owned_paths`, 3-Plane Memory isolation, `SKILL.md` frontmatter, and air-gapped `.sourdough/checks.json`, then lands immutable `Changesets` via 3-step write-ahead `pending_merge_id` + CAS `git update-ref` with per-`Changeset` idempotent 1-click `[Undo]`. Clean `exit 0` settles work naturally to `done`.
3. **Symmetric Mediated External World (`Action` ↔ `Signal`):** Every outbound `Action` runs server-side through `OutboundGateway` with DNS-pinned SSRF protection, server-owned risk rules, work-scoped idempotency, commons rate limits, and exact integer financial reservations; `read` timeouts fail retryably without deadlocking the founder, whereas `external_write`/`financial` timeouts enter `unknown` and execute deterministic Query-First read reconciliation before escalating to a founder `Proposal`. Every inbound `Signal` enters `external_signals` (`UNIQUE(connector_id, external_event_id)`), carries mandatory `untrusted_external` provenance, and runs 4-step atomic routing preventing `Signal-Before-Wait` lost wakeups and thread splits.
4. **Deterministic 4 Human Stops & Anti-Bureaucracy Outside Model Reasoning:** Financial thresholds, authority/protected-path expansions, irreversible external writes, and unresolvable deadlocks halt deterministically via `proposals` pinned by `payload_sha256`. Permissions are decided strictly by OS policy—never peer-to-peer permission requests—and founder `resolution_note` judgments automatically mirror into `Company Memory`.
5. **Exact Integer Economics, Lossless Telemetry & Serialized `0ms` Company Pause:** All money, budgets, and quotas use exact 64-bit integer `*_micros` and `*_bps`. Raw token counts are always preserved independently of pricing tables (`unpriced_tokens`), and killed `Runs` before usage honestly record `unknown_killed` (`cost_micros = NULL`, never synthetic `$0`). `Company Pause` serializes on `workspace_git_lock`, commits `paused`, revokes every ephemeral token in `0ms`, kills all active sandboxes/checks, and requeues interrupted `Work`.
6. **Unified Crash Convergence (`start == recover`) & Black-Box Verification:** On startup, `sourdough-server` reaps orphaned sandboxes and clones, converges persisted `changesets.pending_merge_id` trailers idempotently against `main`, settles pending approved proposals, marks interrupted `Runs` `interrupted`/`unknown_killed` while recovering expired `work.lease_until` leases, reconciles `executing` `Actions` (`read -> failed`, writes `-> unknown` + Query-First probe), and resumes partitioned priority scheduling.

---

## 4. Open-Core Boundary & Three Swappable Infrastructure Ports

Open-source Core (`openboa-ai/sourdough`) contains **zero SaaS account/login plumbing, zero multi-tenant shared-DB schemas, zero billing/subscription tables, and zero cloud-vendor SDKs**. Embedded SQLite 3.45+ WAL (`platform/db.py`) and standard `git` CLI (`platform/git_cli.py`) are standardized directly (`N=1`, zero speculative ORM or wrapper ports). Volatile execution and security infrastructure swap cleanly behind **Three Swappable Infrastructure Ports**:

| Port Boundary | Behavioral Contract | Local / Self-Host Adapter | Production / Dedicated Box Adapter |
|---|---|---|---|
| **`WorkerPort`** | Execute one bounded `Run` via open `HarnessRegistry` + thin `HarnessDriver` (`codex`, `claude`, `gemini`, generic `acp`, or `$0` `scripted`), passing declarative `harness_options` (such as programmatic code mode), streaming JSONL logs, preserving lossless raw token telemetry, and terminating in `0ms` | `HarnessWorker` backed by `HarnessRegistry` + `SandboxProvider`, plus `$0` deterministic `ScriptedWorker` for CI and offline contract verification | Identical `HarnessWorker` launching containerized or MicroVM harnesses talking strictly over internal-only Worker Plane (`/mcp` + `/llm-proxy/*`, zero direct internet egress, zero raw keys) |
| **`SandboxProvider`** | Spawn isolated worker execution via `spawn_worker(spec) -> SandboxProcess` (owning `wait()`, stream pipes, and `kill()`), translate host/guest mount paths via `resolve_guest_paths()`, execute unconditionally air-gapped (`--network=none`) standing checks and prechecks, enforce CPU/RAM/PID bounds, and reap orphans on recovery | `OciSandboxProvider` (hardened OCI containers supporting safe parallel runs) or fail-closed `HostOsSandboxProvider` (`sandbox-exec` / `bwrap` denying `<company_dir>`; rejected in `ENV=production`) | Hardened OCI container or MicroVM / user-space-kernel runtime (`ENV=production` fail-closed; zero runtime-specific leaks in `company/` or `server.py`) |
| **`SecretStore`** | Encrypt, store, retrieve, version-rotate, and immediately revoke per-company `Secrets` strictly server-side with `SecretScrubber` drain tracking | `LocalAesGcmSecretStore` (`vault.enc`, AES-256-GCM with `0600` per-company master key) | Dedicated host KMS envelope or OS keyring adapter |

---

## 5. Two Clocks of Evolution

| Clock | Architectural Assets | Evolution Rule |
|---|---|---|
| **Slow Durable Truth** | `Charter` (`COMPANY.md`), `.sourdough/**`, 3-Plane Git `Memory` & `Skills`, 15-table SQLite WAL schema, `/api/v1` + 8 `/mcp` contracts, 6 single-source Quint protocol models, and the 3 Port Protocols | Evolve additively and reversibly with mechanical schema, formal protocol, and boundary contract verification. |
| **Fast Sacrificial Stack** | Individual `HarnessDriver` CLI flags and protocol bridges, model pricing tables, `SandboxProvider` runtime drivers, and presentation clients | Keep thin, isolated inside `platform/` or outside Core, and effortless to swap or delete. |

---

## 6. Strictly Acyclic 4-Layer Dependency DAG

Core enforces a flat, unidirectional 4-layer dependency graph verified mechanically on every PR by `tests/architecture/test_architecture.py` (see [Borrow-vs-Build & Module Blueprint](borrow-vs-build.md) for the complete 10-subsystem stack ledger, module tree, and 5 cross-protocol seam invariants):

```mermaid
flowchart TD
    L3["api/ · cli.py · server.py (L3)\nControl Plane (/api/v1, /api/v1/signals, /api/v1/events) · Worker Plane (/mcp, /llm-proxy) · CLI · server.py"]
    L2["company/ (L2 · Unique 0->1 Company OS)\ncompany.py · workspaces.py · triggers.py · signals.py · work.py · scheduler.py\nverification_gate.py · memory.py · outbound.py · proposals.py · briefing.py · mcp_tools.py"]
    L1["platform/ (L1 · Portable Adapters & Containment)\ndb.py & schema.sql · git_cli.py · host_files.py · secrets.py\nsandbox/ (provider, oci, host_os, container) · harnesses/ (registry, drivers, acp, worker) · egress/ (http, mcp, llm_proxy)"]
    L0["domain/ (L0 · 100% Pure, Zero I/O)\nids.py · clock.py · errors.py · types.py · policy.py · scheduling.py · ports.py"]

    L3 --> L2
    L2 --> L1
    L1 --> L0
```

### Mandatory AST-Enforced Structural Rules
1. **Strict Downward Acyclic Order:** `api|server|cli -> company -> platform -> domain`, with zero upward imports and zero intra-layer circular imports.
2. **Driver & Subprocess Confinement:** `sqlite3` is confined strictly to `platform/db.py`; host subprocess execution (`subprocess` / `create_subprocess_exec`) is confined strictly to `platform/` with zero `shell=True`, `create_subprocess_shell`, `os.system`, or `pty.spawn`.
3. **Pure Deterministic Cores (`domain/` & `company/`):** Zero direct `os.environ` reads and zero direct wall-clock calls (except `domain/clock.py`), zero `typing.Any`, zero inline lint/type suppressions, zero `float` money (`*_micros`, `*_bps`), and zero mutable module-level globals.
4. **Domain & Vendor Neutrality:** Zero single-industry schemas, commercial billing logic, cloud-vendor references, or runtime-specific `isinstance` checks anywhere in Core, and zero `evals -> src` imports.
