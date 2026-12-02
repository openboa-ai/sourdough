# Sourdough Glossary (Stratified Domain & Systems Vocabulary)

Document Class: **Normative Vocabulary Reference (v2)** · [System Specification (`SPEC.md`)](SPEC.md) · [Documentation Index](README.md) · [Design Conventions](conventions.md)

All specifications, wire schemas, and source code MUST use these canonical English terms consistently. Sourdough enforces a strict stratification between **Domain Layer Vocabulary** (organizational entities, ownership, and governance) and **Systems & Infrastructure Vocabulary** (compute isolation, storage, secrets, repositories, and transport mechanisms).

---

## 1. Domain Layer Vocabulary (Organizational Semantics)

### 1.1 Actors, Authority & Governance

| Term | Canonical Definition & Owner | Explicit Distinction |
|---|---|---|
| **Company** | Persistent institutional owner of the `Company Charter`, assets, records, accounting books, and external obligations. | Not a cloud account, container, host process, or trading venue account. |
| **Board** | Human governance principal that establishes purpose (`Company Charter`), delegates top-level authority, and decides escalated approvals. | Not the optional Board Client UI or the Control Plane server process. |
| **Principal** | Authenticated actor identity (`company`, `board`, `agent`, `service`). | Identity alone MUST NOT confer authorization. |
| **Employee (`Agent`)** | Organizational participant who accepts duties, exercises judgment within delegated bounds, and answers for outcomes; realized in software by an `Agent` with a stable `principal_id` (`agent_id`) and pinned execution profile. | Not a department, role title, ephemeral container ID, session transcript, or interchangeable model alias. |
| **Role / Grant / Pause** | A `Role` groups named action patterns; a `Grant` authorizes specific `(action_pattern, resource_pattern)` pairs under single-Grant evaluation (with optional JIT expiry); `Pause` (`company:all` or scoped) unconditionally blocks Agent actions fail-closed. | Titles, prompts, messages, and visible UI controls NEVER confer permission. |
| **Approval** | Governance record (`permission` for JIT Grant issuance or `board_approval` for explicit Board sign-off) with optional `deferred_action` / `deferred_args` and `request_payload` echo on `approval:decided`. | Not routine peer dialogue or work handoff coordination. |
| **Artifact / Custody** | Durable shared company asset (`company-charter`, reports, documents) with explicit `custodian_id` and `owner_epoch` CAS transfer. | Publishing or sharing an artifact neither transfers Grants nor exposes private `/desk` drafts. |
| **Channel / Message** | Unified organizational communication stream (`board`, `project`, `direct` `dm:*`) emitting `message:posted` events. | Delivering a message does not execute external effects, transfer custody, or confer authority. |
| **Ledger (`Journal`)** | Double-entry corporate accounting log (`SUM(amount_minor) = 0` per `tx_id`) recording inference spend, connector fees, capital movements, and settlements. | Not a budget forecast, estimation cache, or client-computed total. |
| **Charter (`Company Charter`)** | Durable founding mandate governing organizational purpose, risk boundaries, and permitted business domains. | Mutable only via authorized governance commands, never by informal conversation. |
| **Domain (`DomainPlugin`)** | Pure declarative business pack (e.g., `trading`) declaring domain-prefixed `schema_pack`, `actions`, `skills`, `event_topics`, and `projections`. | Owns zero RBAC evaluation, zero LLM execution loops, and zero schedulers. |

### 1.2 Work, Continuity & Learning

| Term | Canonical Definition & Owner | Explicit Distinction |
|---|---|---|
| **Inbox** | Single inbound actor mailbox per employee (`inbox` table) prioritizing wake events (`Board` > `direct`/`@mention`/personal `Timer` > `Subscription` broadcast) with atomic sibling event batching. | Not a per-subscription fan-out queue. |
| **Shift** | One bounded, leased activation of an employee processing a claimed `Inbox` item (and co-claimed batched sibling events) under a unique `(run_id, fencing_token)`. | Not an unbounded daemon loop or permanent container lifecycle. |
| **Timer (`follow_up` / `schedule`)** | Pure time producer emitting `timer:due` events to the `Event Bus` (one-shot `follow_up` or recurring `schedule` with Pause catch-up coalescing). | Never mutates `inbox` directly. |
| **Desk (`/desk`)** | Company-owned, employee-scoped remote Git working set (`AGENTS.md`, `skills/`, `MEMORY.md`, `memory/`). | Not a host home directory, not a security boundary on its own, and NEVER stores Control Plane harness state. |
| **Workspace (`/workspace`)** | Company-owned shared Git repository mounted into employee sandboxes for feature-branch collaboration (`agent/{agent_id}/{slug}` -> Gateway-gated `workspace.publish`). | Strictly distinct from an employee's private `/desk`. |
| **Consolidation Shift (`Dreaming`)** | Scheduled `system:dream_due` shift distilling recent session history into curated `/desk` memory through the standard `SandboxRuntime` + `RepoStore` Git pipeline. | Not a bespoke host-filesystem proxy or out-of-band file writer. |
| **Agent Learning / RSI** | Evaluating candidate procedural or skill revisions on held-out cases under matched budgets and promoting verified improvements within delegated audience scope. | Remembering an episode, switching models, or a single profitable window does not constitute RSI. |

---

## 2. Systems & Infrastructure Vocabulary (Execution Mechanisms)

| Term | Canonical Definition & Boundary | Explicit Distinction |
|---|---|---|
| **Control Plane (`Plane 1`)** | Trusted `Single-Writer ACID Actor` (`sourdough-server`) owning `StateStore`, `CompanyGateway`, `SecretStore`, `RuntimeConfig`, `AgentStateDir`, CQRS derived `MemoryIndex`, and `Unified ASGI Ingress`. | Never executes untrusted agent code and never shares host filesystem mounts with Plane 3. |
| **Orchestration Plane (`Plane 2`)** | Shift coordination tier (`CompanyDispatcher` + `AgentRunner`) managing work leases, ephemeral tokens, `SandboxRuntime` lifecycle, and `RepoStore` synchronization. | Embedded async worker pool by default; zero SQLite coupling inside `AgentRunner`, enabling stateless worker extraction. |
| **Execution Plane (`Plane 3`)** | Kernel-isolated sandbox compute boundary (`sourdough-agent` OCI container/microVM via `SandboxRuntime`) running untrusted employee scripts and CLI agents. | Separate server and network namespace from Plane 1; contains zero raw company secrets and zero host mounts. |
| **Repository Plane (`Plane 4`)** | Authoritative remote Git hosting tier (`RepoStore`, default `GitHubRepoStore`) serving as Single Source of Truth for `/desk` and `/workspace`. | Not a shared local directory on the Control Plane host. |
| **Immutable OCI Artifact** | Versioned, digest-addressable container image (`deploy/control-plane.Dockerfile`, `deploy/agent-sandbox.Dockerfile`) containing identical runtime binaries across all deployments. | Contains zero instance state, zero secrets, and zero deployment-environment mode switches. |
| **Externalized Configuration & Secret Injection** | Deploy-time binding of `SOURDOUGH_DATA_DIR`, mounted `config.json`, `SecretStore` backend, ingress route/port, repository targets, and `instance_id` / sandbox workspace. | Replaces hardcoded home paths, global sockets, global Keychain names, and application-level environment enums. |
| **Zero Ambient Host State** | Invariant guaranteeing that an instance reads and writes persistent state exclusively within its explicitly bound volume and secret scope. | Precludes cross-instance contamination on shared hosts. |
| **Multi-Instance Isolation / Environment Parity** | Running arbitrary independent instances concurrently on one host or across clusters using identical immutable artifacts and disjoint volumes, secrets, ingress bindings, repositories, and sandbox scopes. | Eliminates behavioral divergence between local workstations and production clusters. |
| **`SandboxRuntime` (`Port 1`)** | Pluggable 8-method execution port (`OpenShellSandboxRuntime` default, `DockerSandboxRuntime` OCI fallback, cloud sandboxes) enforcing fail-closed isolation and explicit-`argv`, `no-stdin` `ExecRequest`. | Never silently degrades to unisolated host process execution. |
| **`RepoStore` (`Port 2`)** | Pluggable remote-first Git port (`GitHubRepoStore` default, `GenericGitRepoStore`, cloud Git stores, opt-in air-gapped `LocalGitRepoStore`) with env-only `GIT_CONFIG_*` auth and non-destructive conflict branches (`conflict/{agent_id}/{run_id}`). | Never writes tokens to `.git/config` or `argv` and never invokes `git push --force`. |
| **Capability Gateway & Unified ASGI Ingress (`Port 3`)** | Single per-instance ASGI HTTP server (`Starlette` + `mcp` + `uvicorn`) serving Code Mode RPC (`/v1/gateway/*`), Streamable HTTP MCP (`/mcp`), and LLM Proxy (`/v1/llm/*`) behind one `ShiftTokenRegistry`. | Replaces host-only Unix sockets and unauthenticated loopback relays. |
| **Progressive Capability Discovery / Code Mode** | Pattern whereby agents query compact authorized capability indices (`/v1/gateway/{capabilities,describe,sdk}`) on demand and execute loops, batching, and payload filtering programmatically inside `SandboxRuntime` via `POST /v1/gateway/call`. | Eliminates O(N) tool-schema prompt inflation and unbounded intermediate payload injection into model context. |
| **`StateStore` (`Port 4`)** | Authoritative ACID persistence tier (`SQLite` WAL/`STRICT`/`BEGIN IMMEDIATE` locally; Durable Actor SQLite or `PostgreSQL` in cloud), strictly private to Plane 1. | Never imported or read directly by `runtime/` or `agent/`. |
| **`SecretStore` (`Port 5`)** | Pluggable credential custody port (`FileSecretStore` `/run/secrets/*`, `EnvSecretStore`, explicitly scoped `KeychainSecretStore`, cloud KMS) returning single-consumption `MaskedSecret`. | Raw secrets never enter `StateStore`, `config.json`, Git, logs, or Plane 3. |
| **`RuntimeConfig`** | Schema-validated `<SOURDOUGH_DATA_DIR>/config.json` (Pydantic v2 `extra="forbid"`) enforcing `base_hash` SHA-256 CAS, RFC 7396 Merge Patch with `replace_paths` array guards, `SecretRef` validation, and `__SOURDOUGH_REDACTED__` sentinel rejection. | Contains zero raw secrets and zero deployment-environment enums. |
| **`AgentStateDir`** | Control-Plane-owned harness directory (`<SOURDOUGH_DATA_DIR>/state/agents/<agent_id>/`) storing canonical JSONL sessions, offloaded execution logs, consolidation cursors, and locks. | Strictly external to `/desk`; never mounted into any sandbox. |
| **CQRS Derived Read-Model (`MemoryIndex`)** | Non-authoritative SQLite FTS5 search index keyed by `(agent_id, indexed_commit_sha)` and rebuilt strictly post-`sync_back` from committed `RepoStore` trees. | Never acts as a competing writer against `/desk`. |
| **Ephemeral Scoped Bearer Token & Fencing Token** | In-memory 256-bit CSPRNG `ShiftToken` (stored as SHA-256 digest, constant-time verified) paired with monotonic `fencing_token` to fence stale runs, snapshots, and interrupted shifts synchronously (`HTTP 401` / `run_fenced`). | Never persisted across Control Plane restarts. |
| **Transactional Outbox (Boundary A/B/C)** | Three-phase external effect protocol: (A) ACID commit of `in_flight` `gateway_call` and reservation -> (B) external connector dispatch outside transaction -> (C) ACID settlement and event emission. | Prevents duplicate external side effects and held write transactions across network I/O. |
| **Startup Reconciliation** | Control Plane boot sequence (`reclaim_expired_runs` + `SandboxRuntime.reconcile_instance(instance_id)`) invalidating pre-crash tokens, incrementing fencing tokens, cancelling orphaned execs, and pruning leaked ephemeral sandboxes strictly within the instance scope. | Never inspects or modifies sibling instances' sandboxes. |
| **Fail-Closed** | Refusing execution, mutation, or ingress startup whenever isolation, authorization, transport security (`https://` for non-local `advertised_url`), or CAS preconditions cannot be verified. | Never silently downgrades security guarantees. |
