# System Architecture

Sourdough translates [`TASTE.md`](../../TASTE.md), [`WHITEPAPER.md`](../../WHITEPAPER.md), and [`PRINCIPLES.md`](../../PRINCIPLES.md) into one minimal, harness-native architecture: **lock the outer boundaries around autonomous workers, delegate inner agent execution natively to frontier harnesses, and own only the domain-independent Company OS seam.**

One `sourdough-server` process binds to **one physically isolated single-company Sovereign Node** (`<company_dir>`: `state.db`, `workspace.git/`, `vault.enc`, `logs/`, `node.lock`)—zero shared multi-tenant database, zero external SaaS login/billing logic, and zero custom turn-by-turn agent harness reimplementation in Core.

---

## 1. Two-Layer Conceptual Stack & Bidirectional Reality Loop

Sovereign purpose (`COMPANY.md`), hard boundaries (`Policy` & `Budget`), and asynchronous human judgments flow downward; time-compressed verified progress (`Briefing`), rare sovereign `Proposals`, and reality-backed `Findings` flow upward.

```mermaid
flowchart TD
    subgraph Surfaces["Headless-First Surfaces (Control Plane · 127.0.0.1)"]
        CLI["sourdough CLI"]
        UI["Web / Native Clients"]
        Channels["External Host / Proxy Adapters"]
    end

    subgraph CompanyOS["Sourdough Company OS (company/ · Unique 0->1 Layer)"]
        OS["Company Lifecycle · Living Agents · Single-Owner Tasks\n$0-Idle Triggers · Deterministic Merge Gate · 4 Human Stops (Proposals)\n$0-LLM Briefing · Reality Findings · 7 Company OS MCP Tools (/mcp)"]
    end

    subgraph Boundary["Structural Containment & Adapters (platform/)"]
        Workers["WorkerPort (Codex · Claude · Gemini · Scripted)\nNative Harness Inside Standalone Git Clone + SandboxProvider"]
        Gateway["OutboundGateway (SSRF DNS-Pin · SecretStore · Idempotent Actions)\nLlmBudgetProxy (Allowlisted Inference · Model Pin · Real-Time Costing)"]
        Stores["SQLite 3.45+ WAL (state.db · 12 Tables)\nStandard git CLI (workspace.git · Host Staging Clones)"]
    end

    Surfaces <-->|"HTTP /api/v1 & SSE /api/v1/events (host.token)"| CompanyOS
    CompanyOS -->|"Spawn Isolated Session"| Workers
    Workers -->|"Worker Listener ONLY: /mcp (mcp_token)"| CompanyOS
    Workers -.->|"BYOK Mode Only: /llm-proxy/* (llm_proxy_token)"| Gateway
    CompanyOS -->|"Mediated External Calls & Secrets"| Gateway
    CompanyOS -->|"ACID State & CAS Git Merges"| Stores
```

---

## 2. Three-Tier Runtime Topology (Process & Trust Boundaries)

`sourdough-server` exposes **two strictly separated HTTP listeners** so untrusted worker compute can never reach founder control routes:

| Runtime Tier | Responsibilities | Trust & Credential Boundary |
|---|---|---|
| **1. Control Plane Listener (`api/`)** | `sourdough` CLI, headless `/api/v1` REST + `/api/v1/events` SSE, `/healthz`. | Bound **exclusively** to `127.0.0.1:<port>` with `0600` bearer `host.token`, strict loopback `Host` header check, and non-loopback CORS denial. Remote exposure or multi-user auth attaches outside Core via standard TLS/VPN proxies. |
| **2. Company OS & Worker Listener (`sourdough-server`)** | Single-writer async daemon owning SQLite WAL (`state.db`), canonical bare Git (`workspace.git`), encrypted `SecretStore`, `OutboundGateway`, `LlmBudgetProxy`, deterministic `Merge Gate`, `$0`-idle scheduler, and the isolated **Worker Plane Listener** (mounting **ONLY** `/mcp` and `/llm-proxy/*`; `404` on everything else, bound to the Docker `--internal` bridge IP or loopback worker port/Unix socket). | **Sole holder of company `Secrets`, `state.db`, `workspace.git`, and governance authority.** Never runs host `git` against untrusted worker `.git/` directories and never mounts secrets or `workspace.git` into worker compute. |
| **3. Isolated Worker Compute** | Native frontier harness (`codex exec`, `claude -p`, `gemini`, or `$0` `scripted`) executing inside a standalone per-session Git clone under `SandboxProvider` containment. | **Zero company secrets, zero read/write access to `<company_dir>` (`state.db`, `vault.key`, `host.token`, `workspace.git`), and distinct per-session ephemeral Bearer tokens** (`mcp_token` for `/mcp`, `llm_proxy_token` for `/llm-proxy/*`—both revoked in `0ms`). Standing checks always run air-gapped (`--network=none` / no-network OS sandbox). |

---

## 3. Six Non-Negotiable Architectural Invariants

1. **Zero Secrets in Worker Compute:** Company `Secrets` live strictly inside `SecretStore`, are injected strictly server-side inside `OutboundGateway` / `LlmBudgetProxy`, and are scrubbed by `SecretScrubber` across logs, errors, and responses (while detected secret leaks in code submissions **fail closed and reject**, never silently mutating source diffs).
2. **Host-Staged Git Isolation & SHA-Pinned Merge Gate:** Workers operate on standalone local clones with zero `.git` pointers to `workspace.git`. On `sourdough_submit`, the host never invokes `git` inside the worker clone: it walks regular files excluding `.git/` with `O_NOFOLLOW` (rejecting symlinks, FIFOs, devices, and `.gitmodules`), copies them into a host-owned staging clone at the task's base SHA, commits and pushes `checked_sha` into `workspace.git`, verifies context freshness (`expected_update_seq == latest_update_seq`) before and after checks, runs pinned `main` `.sourdough/checks.json` inside an isolated air-gapped check clone, and updates `main` via host-side merge + atomic CAS `git update-ref` under `workspace_git_lock` with `Sourdough-Merge-Id` + `Sourdough-Task-Id` trailers and idempotent `[Undo]` (`git revert -m 1`).
3. **SSRF-Pinned Idempotent Outbound Gateway:** Every external connector call runs server-side through `OutboundGateway` with DNS-pinned SSRF protection (`follow_redirects=False`, IPv6-mapped IPv4 unwrapping, private/link-local/CGNAT/metadata blocks, TLS SNI pinned over resolved IP), server-owned `connectors.operation_rules_json` / `allowed_tools_json` risk classification, task-scoped `idempotency_key = sha256(task_id + connector_id + client_call_id)`, and explicit `amount_micros >= 0` on all `financial` actions. Ambiguous timeouts transition to `unknown`, auto-create an `unresolvable_deadlock` `Proposal`, block further writes on that `(task, connector)`, and **never blind-retry**.
4. **Deterministic 4 Human Stops Outside Model Reasoning:** Financial threshold breaches, authority/protected-path expansions (normalized case-insensitively across `COMPANY.md`, `.sourdough/**`, meta-skills, `require_owner_approval_paths`), irreversible external effects, and unresolvable deadlocks halt deterministically via `proposals` carrying `payload_sha256` and atomic `WHERE status = 'pending'` resolution.
5. **Exact Integer Economics & Serialized `0ms` Company Pause:** All budgets, spend, and financial commitments use exact 64-bit integer USD micro-units (`*_micros`) and basis points (`*_bps`) with atomic pre-dispatch financial reservation on `executing` (never while `held`) and exact window-key rollback on confirmed failure. `Company Pause` serializes on `workspace_git_lock`, commits `paused`, revokes every active `mcp_token` and `llm_proxy_token` in `0ms`, kills active worker/check processes and containers, marks killed sessions `interrupted`, and requeues their tasks for clean resume.
6. **Crash Convergence (`start == recover`) & Black-Box Verification:** On startup, `sourdough-server` reaps orphaned containers/clones, scans `main` for persisted write-ahead `pending_merge_id` trailers to converge landed merges idempotently, converges pending approved proposals, transitions interrupted `running` sessions to `interrupted` (requeuing tasks) and `executing` `external_actions` to `unknown` (with an upserted reconciliation `Proposal`), and resumes scheduling. Black-box evals under `evals/` import zero symbols from `src/sourdough/`.

---

## 4. Open-Core Boundary & Three Swappable Infrastructure Ports

Open-source Core (`openboa-ai/sourdough`) contains **zero SaaS account/login plumbing, zero multi-tenant shared-DB schemas, zero billing/subscription tables, and zero cloud-vendor SDKs**. Embedded SQLite 3.45+ WAL (`platform/db.py`) and standard `git` CLI (`platform/git_cli.py`) are standardized directly (`N=1`, zero speculative wrapper ports). Volatile execution and security infrastructure swap cleanly behind **three genuine swappable infrastructure ports**:

| Port Boundary | Behavioral Contract | Local / Self-Host Adapter | Production / Dedicated Box Adapter |
|---|---|---|---|
| **`WorkerPort`** | Spawn, stream JSONL logs, bound wall-clock execution, report token/cost usage (or honest `unknown_killed`), and immediately kill (`SIGKILL`) a single harness session operating in an isolated standalone clone with scoped ephemeral Worker Plane tokens | Native CLI harnesses (`SubprocessHarnessWorker` for `codex`, `claude`, `gemini`) plus `$0` deterministic `ScriptedWorker` for CI and contract verification | Containerized harness worker talking strictly over internal-only network to the Worker Plane Listener (`/mcp` + `/llm-proxy/*`, zero direct internet egress, zero API keys in worker) |
| **`SandboxProvider`** | Provision isolated execution environments for worker runs (internal-network-only OCI container or `<company_dir>`-denying OS sandbox) and unconditionally air-gapped (`--network=none` / no-network OS sandbox) standing-check runs, enforcing CPU/RAM/PID bounds and orphan reaping | `OciSandboxProvider` (hardened OCI containers) or fail-closed `HostOsSandboxProvider` (`sandbox-exec` / `bwrap` denying `<company_dir>`; rejected when `ENV=production`) | Hardened OCI container or host-isolated MicroVM / user-space-kernel runtime (`ENV=production` fail-closed) |
| **`SecretStore`** | Encrypt, store, retrieve, version-rotate, and immediately revoke per-company `Secrets` strictly server-side | `LocalAesGcmSecretStore` (`vault.enc`, AES-256-GCM with `0600` per-company master key) | Customer/box KMS envelope adapter or OS keyring adapter |

---

## 5. Two Clocks of Evolution

| Clock | Architectural Assets | Evolution Rule |
|---|---|---|
| **Slow Durable Truth** | `COMPANY.md`, `.sourdough/**`, Git `Workspace` (`memory/`, `skills/`), 12-table SQLite WAL schema, `/api/v1` + `/mcp` contracts, and the 3 Port Protocols | Evolve additively and reversibly with mechanical schema and contract tests. |
| **Fast Sacrificial Stack** | Specific frontier harness CLI flags (`codex`, `claude`, `gemini`), model pricing tables, container/sandbox drivers, and presentation clients | Keep thin, isolated inside `platform/` or outside Core, and effortless to swap or delete. |

---

## 6. Strictly Acyclic 4-Layer Dependency DAG

Core enforces a flat, unidirectional 4-layer dependency graph verified mechanically on every PR by `tests/unit/test_architecture.py`:

```mermaid
flowchart TD
    L3["api/ · cli.py · server.py (L3)\nControl Plane (/api/v1, /api/v1/events) · Worker Plane (/mcp, /llm-proxy) · sourdough CLI · server.py Composition Root"]
    L2["company/ (L2 · Unique 0->1 Company OS)\nvalidators.py · company.py · connectors.py · briefing.py · tasks.py · session_ops.py\ntriggers.py · merge_gate.py · outbound.py · proposals.py · scheduler.py · mcp_tools.py"]
    L1["platform/ (L1 · Concrete Adapters & Containment)\ndb.py & schema.sql · git_cli.py · host_files.py · secrets.py · egress.py · containment.py · harness_cli.py · workers.py · llm_codec.py · llm_proxy.py"]
    L0["domain/ (L0 · 100% Pure, Zero I/O)\nids.py · clock.py · errors.py · types.py · policy.py · ports.py"]

    L3 --> L2
    L2 --> L1
    L1 --> L0
```

### Mandatory AST-Enforced Structural Rules
1. **Strict Downward Acyclic Order:** `api|server|cli -> company -> platform -> domain`, with zero upward imports and zero intra-layer circular imports.
2. **Driver & Subprocess Confinement:** `sqlite3` is confined strictly to `platform/db.py`; host subprocess execution (`subprocess` / `create_subprocess_exec`) is confined strictly to `platform/` (`git_cli.py`, `containment.py`, `workers.py`) with zero `shell=True`, `create_subprocess_shell`, `os.system`, or `pty.spawn`.
3. **Pure Deterministic Cores (`domain/` & `company/`):** Zero direct `os.environ` reads and zero direct wall-clock calls (except `domain/clock.py` and `domain/ids.py`), zero `typing.Any`, zero inline lint/type suppressions, zero `float` money (`*_micros`, `*_bps`), zero mutable module-level globals (including UPPERCASE constants), and explicit Deep Module size ceilings (`MAX_SRC_MODULE_LINES` + `DEEP_MODULE_EXCEPTIONS`).
4. **Domain & Vendor Neutrality:** Zero single-industry schemas, commercial billing logic, or cloud-vendor references anywhere in Core, and zero `evals -> src` imports.
