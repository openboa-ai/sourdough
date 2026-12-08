# Sourdough System Architecture Specification (`SPEC.md`)

Document Class: **Normative Architecture Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [Product Intent](intent.md) · [Documentation Index](README.md) · [Architecture Overview](architecture.md) · [Core OS Zero-Base Design](engineering/core-os-design.md) · [Agent Internal Architecture](engineering/agent-design.md) · [Agent Interface & Admin API](engineering/interface-design.md) · [External Connectors & Data Sources](engineering/connector-design.md) · [Board Client UI & Desktop Host](engineering/client-design.md) · [AI-Native SDLC & Evals](engineering/eval-design.md) · [Implementation Architecture](engineering/implementation-architecture.md) · [Glossary](glossary.md)

---

## 1. Scope, Objectives & Normative Conventions

### 1.1 System Objective
Sourdough is an autonomous operating system for an AI-staffed organization. The system MUST maintain durable institutional identity, authority boundaries, financial accounting, shared asset custody, and verifiable external obligations independently of any interactive client, model session, host process, or ephemeral compute container.

### 1.2 Terminology Stratification
To prevent conceptual leakage between business semantics and infrastructure mechanisms, all specifications, code interfaces, and wire schemas MUST observe a two-tier vocabulary boundary:

- **Domain Layer Vocabulary (Organizational Semantics):** `Company`, `Board`, `Employee (Agent)`, `ExecutionProfile`, `Policy`, `PolicyBinding`, `Permissions Boundary`, `Company Repo (/repo)`, `Agent Directory (/repo/agents/<id>)`, `Shift`, `Inbox`, `WorkItem`, `WorkEntry`, `WorkRelation`, `Connector`, `Ledger`, `Charter`.
- **Systems & Infrastructure Vocabulary (Execution Mechanisms):** `Three-Plane Architecture` (`Control Plane`, `Execution Plane`, `Repository Plane`), `Single-Writer Control Plane`, `Operational Pause (Kill Switch)`, `Isolated Sandbox (Default-Deny Egress)`, `Proxy-Based Credential Injection`, `Git Proxy (Git Smart HTTP)`, `Native pre-receive Path Gate`, `Immutable OCI Image`, `Externalized Configuration`, `Zero Ambient Host State`, `Multi-Instance Isolation`, `Environment Parity`, `SandboxRuntime`, `RepoStore`, `StateStore`, `SecretStore`, `EventTransport`, `Dual-Listener Control Plane Proxy`, `Admin API`, `ActionGateway`, `Agent-Native CLI (sd)`, `Native Code Mode (sourdough_client)`, `ConnectorAdapter`, `ConnectorService`, `HttpClient`, `AuthContext`, `OAuthConfig`, `Event Router`, `Scheduler`, `Progressive Disclosure (SKILL.md)`, `Memory Consolidation`, `Short-Lived Scoped Token`, `Monotonic Fencing Token`, `Work Lease`, `Transactional Outbox` (`Prepare -> Dispatch -> Finalize / Reconcile`), `OpenTelemetry (OTLP / gen_ai.*)`, `Append-Only Security Audit (audit_log)`, `Compare-And-Swap (CAS)`, `RFC 7396 Merge Patch`, `RFC 9457 Problem Details`, `L7 Egress Policy`, `Startup Reconciliation`, `Fail-Closed`.

---

## 2. Architectural Decision Records (ADRs)

Every structural boundary in this specification derives from explicit operational requirements, failure forces, and accepted trade-offs.

### ADR-01: Unified Single-Writer ACID Control Plane (Three-Plane Architecture) vs. Split-Worker Microservices
- **Objective:** Guarantee linearizable authority enforcement, exact financial accounting, duplicate-free external effect admission, synchronous `ShiftToken` revocation, and **strict deployment-topology parity** between single-host workstations and cloud clusters.
- **Forces & Rejected Alternatives:** Decomposing identity, authorization, pause holds, ledger postings, inbox leasing, and shift orchestration into separate network services introduces distributed consensus overhead, extra internal server-to-worker auth/heartbeat/pause-propagation protocols, and split-brain races when an orchestrator and control plane restart independently. Splitting orchestration only in cloud deployments while embedding it locally breaks environment parity (`ADR-02`). Conversely, running untrusted agent code in the Control Plane process exposes `StateStore` and `SecretStore` to memory and filesystem compromise.
- **Decision:** Adopt one invariant **3-Plane Topology** across every deployment target (single host, dedicated server, Kubernetes, and cloud durable actors):
  1. **Plane 1 (`Control Plane`, `sourdough-server`):** Single-Writer Control Plane owning both authoritative Company OS state transitions and lightweight async shift orchestration (`CompanyDispatcher` + `AgentRunner`), organized into **three mutually disjoint Core Tier 1 packages** (`runtime/`, `agent/`, `company/`) sharing pure `Protocol` contracts in `foundation/contracts/` and wired solely at the Tier 2 Composition Root (`server.py` / `cli.py`), while external connector drivers and declarative service manifests live completely outside Core in the independent top-level `external/` package (`sourdough-external-connectors`) discovered exclusively via `importlib.metadata.entry_points(group="sourdough.connectors")`.
  2. **Plane 2 (`Execution Plane`, `SandboxRuntime` / `sourdough-agent`):** Separate-namespace, kernel-isolated compute plane executing all untrusted workloads and heavy CPU/RAM/disk work.
  3. **Plane 3 (`Repository Plane`, `RepoStore`):** Single Git repository per company (`1 Instance = 1 Company = 1 Repo`, `ADR-22`), defaulting to Plane 1 bare `LocalGitRepoStore` (`<SOURDOUGH_DATA_DIR>/repo.git`) with one-line upgrade to remote `GitHubRepoStore`, housing shared `company/` assets and per-employee `agents/<id>/` directories on `main` using standard `git` CLI behind Plane 1's native `pre-receive` path gate.
- **Consequences & Trade-Offs:**
  - *Gained:* 100% identical deployment topology locally and in the cloud; single crash domain for `Inbox` leases, in-memory `ShiftTokenRegistry`, synchronous `Pause` revocation, and remote `SandboxRuntime` handles; 1:1 structural parity with single-threaded cloud durable actors (which hold SQLite state, timers, active tokens, and issue remote sandbox RPCs directly).
  - *Accepted Trade-Off:* Write and orchestration I/O throughput for a single company is bounded by one Control Plane actor (ample for dozens to hundreds of concurrent remote sandboxes since all heavy compute runs in Plane 2); multi-company scaling scales linearly via independent instances.

### ADR-02: Immutable OCI Packaging & Externalized Binding vs. Application Environment Modes
- **Objective:** Enable reproducible deployment across single-host workstations, dedicated servers, and cloud clusters—including concurrent co-location of independent instances on one host—with strict **environment parity**.
- **Forces & Rejected Alternatives:** Embedding deployment environment enums or hardcoded user-home paths (`~/Library/Application Support/...`, global Unix sockets, global Keychain service names) couples application code to host topology, creates configuration drift between local and clustered execution, and risks cross-instance state or credential contamination.
- **Decision:** Package Sourdough as immutable OCI images (`deploy/control-plane.Dockerfile`, `deploy/agent-sandbox.Dockerfile`) and declarative deployment manifests (`deploy/docker-compose.yml` and cluster IaC). Externalize all instance state behind explicit deploy-time bindings (`SOURDOUGH_DATA_DIR`, mounted `config.json`, `SecretStore` binding, ingress route/port, repository targets, and `instance_id` / sandbox workspace). Enforce **zero ambient host state**.
- **Consequences & Trade-Offs:**
  - *Gained:* Identical runtime artifacts and isolation guarantees across single-host co-location and cloud orchestration; tearing down or rolling one instance cannot affect sibling instances.
  - *Accepted Trade-Off:* Operators MUST supply explicit volume, secret, and configuration bindings at deployment time (supplied by default manifests in `deploy/`).

### ADR-03: Kernel-Enforced Separate-Plane `SandboxRuntime` vs. Host-Userspace Confinement
- **Objective:** Contain untrusted agent shell, script, and CLI execution against unauthorized filesystem access, cross-tenant reads, resource exhaustion, and unauthorized network exfiltration.
- **Forces & Rejected Alternatives:** Enforcing path ACLs, byte/inode quotas, or network restrictions in Python userspace on the Control Plane host creates TOCTOU races, incomplete syscall coverage, brittle per-CLI wrapper proliferation, and high maintenance defect density. Running an unisolated host runtime as a local fallback creates environment drift where defects remain hidden until cluster deployment. Coupling Git synchronization into `SandboxRuntime` leaks VCS semantics into compute drivers.
- **Decision:** Establish `SandboxRuntime` (**Port 1**, 7 compute-only methods in `foundation/contracts/sandbox.py`) as an isolated-only, fail-closed execution boundary across a separate server/network namespace. Standardize on **`OpenShellSandboxRuntime`** (gRPC/Protobuf `SandboxClient`, Landlock LSM, Seccomp BPF, L7 egress policy, workspace scoping) as the default backend and **`DockerSandboxRuntime`** (hardened OCI container via restricted Docker socket proxy) as the portable fallback. Mandate an explicit-`argv`, `no-stdin` `ExecRequest` contract so local OCI containers and remote cloud sandboxes satisfy identical execution semantics. Exclude unisolated host execution backends from production code; restrict test doubles exclusively to `tests/fakes/`.
- **Consequences & Trade-Offs:**
  - *Gained:* Kernel-level filesystem, PID, memory, and egress enforcement; pure compute-only sandbox drivers; seamless portability to Kubernetes and managed cloud sandbox providers.
  - *Accepted Trade-Off:* Live execution requires an active container/sandbox runtime daemon (`OpenShell` or `Docker`) and fails closed when unavailable.

### ADR-04: Single-Repo `RepoStore` (Local Default / Remote Swappable), Standard `git` CLI & Git Proxy `pre-receive` Gate
- **Objective:** Provide durable version history, auditable authorship attribution, zero-friction Day-0 onboarding, unified company+team visibility, standard `git` CLI ergonomics, and strict Plane 1-enforced write isolation without shared host mounts, multi-repository sprawl, upstream Git credentials in Plane 2, or direct sandbox Git egress.
- **Forces & Rejected Alternatives:** Mounting Control Plane host directories into sandboxes breaks separate-server and cloud portability. Creating separate remote repositories per employee (`repo_per_agent`) requires broad remote repo-creation credentials and fragments organizational history; mandating remote GitHub on Day 0 adds unnecessary onboarding friction when a local bare repo behind Plane 1's Git Proxy provides identical containment. Inventing bespoke `sync/` branch merge daemons adds needless complexity when standard `git` CLI paired with native Git `pre-receive` quarantine checks enforces path-scoped write rules cleanly. Reverse-proxying raw `git-receive-pack` bytes directly to GitHub cannot inspect file paths compressed inside binary `PACK` streams. Giving Plane 2 direct HTTPS access to `github.com` widens the L7 egress perimeter and prevents `0ms` revocation on `Pause`.
- **Decision:** Standardize on **one Git repository per company (`1 Instance = 1 Company = 1 Repo`, `ADR-22`)** behind `RepoStore` (**Port 2**), defaulting to zero-friction **`LocalGitRepoStore`** (`<SOURDOUGH_DATA_DIR>/repo.git` bare repo inside Plane 1, zero host bind mounts in Plane 2) and swappable in one `config.json` line to **`GitHubRepoStore`** (`githubkit`) or `GenericGitRepoStore` / Cloud Artifact Git. Store shared company files (`CHARTER.md`, root `AGENTS.md`, root `.agents/skills/`, `company/**`) and per-employee directories (`agents/<agent_id>/{AGENTS.md, MEMORY.md, memory/, .agents/skills/}`) on `main`, checked out in Plane 2 via plain standard `git clone` at `/repo` (`cwd = /repo/agents/<agent_id>`, keeping Layer 1 company-enforced rules read-only outside `/repo`, `ADR-17`). Route **100% of Plane 2 Git traffic** through Plane 1's single Git Proxy (`/v1/git/repo.git/*`) authenticated solely by `Bearer ShiftToken`—keeping upstream Git credentials strictly inside Plane 1 `SecretStore` and shrinking Plane 2's L7 egress allowlist to **one single endpoint (`advertised_url`)**. On both `LocalGitRepoStore` and remote `GitHubRepoStore` (via Plane 1's local bare mirror synced upstream), serve fetches concurrently while serializing `git-receive-pack` pushes under one Plane 1 `repo_write_lock` running the **identical native Git `pre-receive` gate** before accepting locally or pushing upstream: allowing standard `git push origin main` ONLY when 100% of changed files are under `agents/<agent_id>/**` (with zero `--force` and passing `AGENTS.md`/`MEMORY.md` size and anti-wipeout checks); rejecting (`403`) any `main` push touching shared files and any write to `agents/<other>/**`; and requiring feature branches (`work/<agent_id>/<slug>`) + `company.publish` (GitHub PR/CI or Local Git `propose` -> independent reviewer `merge`) for all shared changes. Employees use standard `git` CLI directly; `git_sync.py` serves strictly as a Shift-start pull and Shift-end safety net for uncommitted `agents/<agent_id>/` edits on `main` (diverting conflicts non-destructively to `conflict/<agent_id>/<shift_id>` without `--force`). Keep Git strictly file-native (zero SQLite FTS5 mirror, zero duplicated live `team.yaml`).
- **Consequences & Trade-Offs:**
  - *Gained:* Zero-friction 1-second offline Day-0 boot; 1-line switch to GitHub sharing 100% identical native `pre-receive` validation; 100% standard `git` CLI with zero custom `sync/` merge daemon; entire company + every employee browsable in one `main` tree; native up-tree `AGENTS.md` and `.agents/skills/` hierarchy; strict Plane 1 path-scoped write isolation; single L7 egress rule (`advertised_url`); synchronous `0ms` `Pause` revocation (`HTTP 401`).
  - *Accepted Trade-Off:* Intra-company `agents/<other>/` files remain transparently readable in Git history (zero secret risk because zero credentials or operational DBs ever enter Git). Large binary assets belong in external object storage, not Git.

### ADR-05: Dual-Listener Control Plane Proxy (`:8000` JSON Actions + `sd` CLI / Native Python Code Mode, LLM Proxy & Git Proxy)
- **Objective:** Eliminate permanent MCP schema context bloat and cross-adapter `--mcp-config` fragility inside Plane 2, support programmatic data filtering (Native Code Mode) without nested execution containers, and isolate untrusted sandbox traffic from operator/webhook endpoints at the TCP layer.
- **Forces & Rejected Alternatives:** Direct MCP tool registration injects 15,000–80,000+ tokens of JSON schemas into every model turn; even a compact 3-tool Plane 2 MCP server (`POST /mcp`) pays permanent per-shift context overhead, dumps large JSON tool responses raw into LLM context, and depends on brittle HTTP `Bearer` header forwarding across multiple ACP adapter packages. Wrapping a separate sandboxed Code-Mode container inside MCP duplicates the isolated Bash + Python OCI sandbox Sourdough employees already run in. Sharing one listener port between sandbox callbacks and admin/webhook routes exposes external ingress to compromised sandboxes.
- **Decision:** Consolidate **100% of Execution-Plane-to-Control-Plane traffic** onto one dedicated sandbox-facing ASGI listener (`sandbox_proxy`, `:8000` on `sourdough_sandbox_internal`, part of `runtime/proxy/`—wired to `company/` strictly through `foundation/contracts/proxy.py`, not a driver Port) per deployed instance—physically separated at the TCP layer from external/operator ingress (`admin_ingress`, `:8080` on `sourdough_egress`). Serve three cohesive stateless route groups on `:8000` (`ADR-23`):
  1. **Unified JSON Action Endpoints (`GET /v1/actions`, `GET /v1/actions/{action}`, `POST /v1/actions/call`):** Consumed inside Plane 2 by the pre-installed **Agent-Native CLI (`sd`)** (`stdout` pure JSON, `stderr` structured error + fuzzy `hint`, `--json`/`--file`/`--stdin`, `--dry-run`, `--fields`), a ~50-line **stdlib Python helper (`sourdough_client` — Native Code Mode)** for loops/joins/reconciliation inside sandbox Python without flooding LLM context, and **4 Layer 1 `SKILL.md` Progressive-Disclosure playbooks** (~320 index tokens total, zero Plane 2 MCP servers).
  2. **Per-Provider Transparent LLM Proxy (`/v1/llm/{provider}/*`):** Centralized Plane 1 API-key injection and single-writer lock-serialized OAuth refresh without wire translation.
  3. **Single-Repo Git Proxy (`/v1/git/repo.git/*`):** Git Smart HTTP backed by Plane 1's bare repo/mirror with native `pre-receive` path/size enforcement (`agents/<id>/**`-only on `main`, `agents/<other>/**` writes denied, zero `--force`) and Plane 1 upstream credential injection.
  Authenticate every `:8000` route with one in-memory, constant-time verified **256-bit Short-Lived Scoped Token** (`ShiftTokenRegistry`, stored as SHA-256 digests). Separate listener binding (`bind_host`, `bind_port`) from sandbox callback addressing (`advertised_url`), enforcing `https://` fail-closed for non-local hosts.
- **Consequences & Trade-Offs:**
  - *Gained:* Zero fixed MCP schema bloat in Plane 2; zero `--mcp-config` cross-adapter fragility; Native Code Mode via sandbox Python; strictly **one** L7 egress allowlist rule (`advertised_url`, `:8000`); TCP-level isolation blocking Plane 2 from `:8080`; unified `0ms` token revocation across Actions, LLM, and Git; Plane 1 retains outbound Remote MCP client support via the top-level `external/drivers/mcp/` plugin.
  - *Accepted Trade-Off:* If a shell-less API-only `AgentAdapter` is ever introduced later, a thin optional `POST /mcp` transport can layer cleanly atop the identical 3-method `ActionDispatcher` Protocol with zero Core changes.

### ADR-06: Pluggable `SecretStore` & Schema-Validated `RuntimeConfig` (CAS + RFC 7396)
- **Objective:** Eliminate hardcoded runtime parameters and ambient secret leakage while enabling safe concurrent programmatic and UI configuration updates.
- **Forces & Rejected Alternatives:** Hardcoding timeouts, resource limits, runtime backends, or repository endpoints prevents operational tuning without code changes. Naive read-modify-write config updates suffer lost-update races, accidental array allowlist erasure under JSON merge patches, and wizard write-back of masked secret placeholders. A single global OS Keychain service name leaks secrets across co-located instances. Embedding secret-scrubbing regexes inside every `SecretStore` backend duplicates logic across adapters.
- **Decision:** Formalize `SecretStore` (**Port 4**, pure secret CRUD/resolve in `foundation/contracts/secrets.py`) supporting container secret mounts (`/run/secrets/*`), prefixed environment variables, explicitly scoped macOS Keychain services, and cloud KMS backends—returning one-shot `MaskedSecret` strictly inside Plane 1—while extracting shared secret redaction (`scrub_text`, `scrub_value`) into `src/sourdough/foundation/scrubbing.py`. Manage all non-secret runtime settings in `<SOURDOUGH_DATA_DIR>/config.json` (`RuntimeConfig`, Pydantic v2 `extra="forbid"`) with `base_hash` SHA-256 CAS, RFC 7396 Merge Patch with explicit `replace_paths` array-shrink protection, strict `SecretRef` validation, fail-closed rejection of the `__SOURDOUGH_REDACTED__` sentinel literal, last-known-good atomic persistence, and JSON Schema export (`model_json_schema()`).
- **Consequences & Trade-Offs:**
  - *Gained:* Auditable, race-free configuration updates; zero raw secret persistence in SQLite, `config.json`, Git, logs, or sandboxes; single scrubbing implementation shared by telemetry, audit, and outbox; automatic schema contract for CLI and future UI clients.
  - *Accepted Trade-Off:* Callers mutating configuration arrays MUST pass both `base_hash` and `replace_paths`.

### ADR-07: Headless Control Plane API First, Presentation Tier Deferred
- **Objective:** Guarantee autonomous unattended operation and validate Execution Plane security and continuity before investing in interactive UI surfaces.
- **Forces & Rejected Alternatives:** Coupling UI development to shifting runtime contracts creates rework and risks hiding missing server invariants behind client-side state.
- **Decision:** Treat the Board Client SPA as an optional, strictly decoupled presentation tier consuming versioned `:8080` Admin APIs (`config.get`, `config.patch`, projections, commands). Lock all API and JSON Schema contracts in Phase 1 while deferring Client UI implementation until Phase 3 after live isolated canaries pass.
- **Consequences & Trade-Offs:**
  - *Gained:* Uninterrupted focus on core agent execution reliability, security, and multi-instance isolation; zero UI coupling in autonomous loops.

### ADR-08..ADR-16: Zero-Base Core Company OS Architecture
Full normative rationale, trade-offs, and relational schemas reside in [Core Company OS Zero-Base Design (`core-os-design.md`)](engineering/core-os-design.md):
- **`ADR-08` (Single-Company-Per-Instance & Declarative Company Configuration):** `1 Instance = 1 Company` (multi-tenant `company_id` and legacy `principals` retired; Board identities configured in `config.json` `company.admin_ids`; `Operational Pause (Kill Switch)` separated strictly outside authorization).
- **`ADR-09` (Strict 3-SSOT Partition — Single Git Repo vs. ACID DB vs. Instance Config):** Zero bidirectional SQL-to-Git mirroring and zero duplicated live `team.yaml` inside the repo. One single Git repository (`/repo` on `main`: shared `CHARTER.md`, root `AGENTS.md`, root `.agents/skills/`, `company/**`, and per-employee `agents/<id>/{AGENTS.md, MEMORY.md, memory/, .agents/skills/}`) owns all human/agent-authored files; `StateStore` (**Port 3**, bounded-context Store Protocols under `UnitOfWork`) owns strictly ACID locks, live org roster (`agents` including `agent_dir`, `mission`, immutable `adapter`/`provider`), authorization, event-driven scheduling, execution receipts, collaboration, connector outbox, security audit, and financial/usage accounting (`ADR-22`).
- **`ADR-10` (Dynamic Policy Engine with 3-Tuple `policy_bindings` & `Permissions Boundary`):** Normalized 3-table policy store (`policies`, `policy_statements`, `policy_bindings` with `binding_kind IN ('grant', 'boundary')`) with zero hardcoded role enums, ABAC `condition_json`, explicit-deny precedence, `Permissions Boundary` delegation ceilings, and partial evaluation for action discovery.
- **`ADR-11` (Pluggable Port 5 `EventTransport` Below `Event Router` & `Scheduler`):** Generic MQ transport (`SqlEventTransport` local default owning transport-private `event_stream` | `NatsJetStreamTransport` with transport-private `event_outbox` relay for high-burst/cluster deployments | `CloudflareQueueTransport`) strictly decoupled below `Event Router` & `Scheduler` (`TimerScheduler` via `croniter`, `EventRouter`, `InboxCoordinator`, and `shifts` with immutable `ExecutionProfile` snapshots).
- **`ADR-12` (Superseded by `ADR-41`..`ADR-44`):** Original 5-table split (`channels`, `channel_members`, `messages`, `work_items`, `work_dependencies`) retired cleanly in favor of the unified 3-table Work-Centric Collaboration model (`work_items`, `work_entries`, `work_relations`) with zero backward-compatibility shims; see [Work-Centric Collaboration (`work-centric-collaboration/spec.md`)](engineering/work-centric-collaboration/spec.md).
- **`ADR-13` (Stateless `ConnectorAdapter` Layer, Strict One-Way DIP `foundation/contracts/` ↔ Top-Level `external/`, `ConnectorService` & Retirement of `DomainPlugin`):** Core owns the stateless, secret-less `ConnectorAdapter` and optional SPI Protocols (`StaticActionAdapter`, `PinnableConnectorAdapter`, `StreamableConnectorAdapter`, `OAuthDiscoverableAdapter`, `ConnectorPlugin`) in `foundation/contracts/connector.py` injecting an SSRF-enforcing `HttpClient` Protocol, opaque `AuthContext`, and optional `oauth_config() -> OAuthConfig | None` (zero raw unguarded `httpx` or `SecretStore` leakage); all connector drivers and declarative service manifests live completely outside `src/sourdough/` in the independent top-level `external/` package (`sourdough-external-connectors`) discovered exclusively via `entry_points(group="sourdough.connectors")` (`company/connectors/plugin_loader.py`) with zero imports from `external` anywhere inside `src/sourdough/`. Mediated by `ConnectorService` (`connectors` incl. `preset_id`, `connector_outbox` with `Prepare -> Dispatch -> Finalize / Reconcile`, OAuth 2.1 / `SecretStore` egress injection, capability-driven untrusted hint isolation, verified `POST /v1/webhooks/{name}`, supervised `StreamableConnectorAdapter` SSE streams, and optional Read-Through views `GET /v1/connectors/{name}/views/{view_id}`).
- **`ADR-14` (Dual-Plane Observability & Security Audit — OpenTelemetry + Append-Only `audit_log`):** Uses standard OpenTelemetry API/SDK directly (`OTLP` traces/metrics + `gen_ai.*` Semantic Conventions + W3C `traceparent` + `structlog` JSON / `AgentStateDir` JSONL local fallback + opt-in content capture + mandatory `foundation/scrubbing.py`, with zero bespoke observability port wrapper and zero Core DB telemetry writes) paired with one strictly append-only Core `audit_log` table capturing governance mutations atomically and boundary denials synchronously, correlated to operational traces via W3C `trace_id`.
- **`ADR-15` (Corporate Double-Entry Ledger, Shift `usage_records`, `billing_mode` Separation & Role-Free Founding Separation of Duties):** 4 domain-neutral tables (`ledger_accounts` with per-account `minor_exponent`, USD default `6`, and derived balances; `ledger_transactions` supporting direct `posted` and optional `pending -> posted | voided` + `reversal_of_tx_id`; immutable `ledger_entries` with `SUM(debit) == SUM(credit)`; and shift-settled `usage_records`). Separates `api_usage` variable auto-postings from `subscription` pure token tracking + fixed periodic invoices, removes mandatory daily budget locks, keeps optional domain-neutral settlement event schema in `company/ledger/` and external live marks strictly in Read-Through connector views, and supports role-free Executive + Finance/Accounting Separation of Duties via bootstrap `agents/<id>/` directories and `policy_bindings`.
- **`ADR-16` (Dual-Listener Control Plane Proxy, `:8000` JSON Action Interface, Unified ACP Execution & Provisioning Parity):** Isolates sandbox-facing proxy (`:8000`, `sourdough_sandbox_internal`) from operator/webhook ingress (`:8080`, `sourdough_egress`) inside the same `sourdough-server` process; mandates stateless `:8000 /v1/actions*` JSON HTTP consumed by `sd` CLI + stdlib `sourdough_client` (`ADR-23`), Plane 1 single-writer OAuth refresh lock & provider header normalization, Phase 1 unified ACP execution (`acpx --ttl 2` driving `codex`, `claude`, `gemini` behind extensible `AgentAdapter`), standardized `agent/consolidation.py` (`memory.consolidation_due`), and 1:1 local Compose / Kubernetes / Cloudflare deployment parity (with zero domain-specific compose profiles in Core).

### ADR-17..ADR-21: Zero-Base Agent Internal Architecture & Operating Model
Full normative rationale, filesystem layouts, and requirements (`REQ-AGT-01..10`) reside in [Agent Internal Architecture (`agent-design.md`)](engineering/agent-design.md):
- **`ADR-17` (Two-Layer Harness Context Separation & 100% Employee-Owned `agents/<id>/`):** Stages Control-Plane-enforced company rules, official assigned mission (from `agents.mission`), and Layer 1 `SKILL.md` playbooks into the external harness's global/system layer outside `/repo` (Read-Only), leaving each employee's `/repo/agents/<id>/` directory (`AGENTS.md`, `.agents/skills/`, `MEMORY.md`, `memory/`) 100% employee-owned R/W with native up-tree hierarchical discovery (`/repo/AGENTS.md` + `/repo/agents/<id>/AGENTS.md`) and zero `git_sync.py` projected-path discard hacks.
- **`ADR-18` (Immutable Provider Identity, Unified `AcpAdapter` (`acpx --ttl 2`), Two-Line Sessions & Clean 3-Mode Steer):** Fixes `(adapter, provider)` immutably on `agents` at `agent.hire` (switching providers = `agent.retire` + `agent.hire`); unifies Codex, Claude, and Gemini under one `AcpAdapter` (`acpx --ttl 2` for fresh per-shift `ShiftToken` & zero idle socket daemons, zero `--mcp-config`); resumes warm sessions (`resume -> load -> fresh`) while sandbox stays alive and resets fresh on cold acquire or post-Consolidation; separates `Follow-up`, `Interrupt & Redirect` (`acpx cancel`), and `Emergency Pause` with zero tool-response piggyback hacks.
- **`ADR-19` (Git-Native File Memory & Guardrailed `Memory Consolidation`):** Disables ephemeral container-local CLI auto-memory; keeps 100% of durable memory in `/repo/agents/<id>/MEMORY.md` (`<= 200 lines / 16 KiB`) + `/repo/agents/<id>/memory/YYYY-MM-DD.md` + `/repo/agents/<id>/memory/<topic>.md`; runs Consolidation on the employee's own provider strictly when new activity exists (`$0` idle skip) with size-cap and `> 50%` anti-wipeout branch diversion (`consolidation-review/<agent_id>/<shift_id>`).
- **`ADR-20` (Operational Hygiene, Intra-Shift Tool-Repeat Guard, Subagent Layering & 4-Tier Self-Modification Safety):** Clean `NO_OP` skips empty Git commits; `ActionGateway` blocks `>= 3` consecutive identical `(action, canonical_args)` calls (`thrashing_detected`); permits ephemeral internal subagents inside the same `Permissions Boundary` while requiring company delegation for Separation of Duties; gates `/repo/AGENTS.md` and `/repo/.agents/skills/` behind `work/<id>/<slug>` + `company.publish` independent peer/Board review.
- **`ADR-21` (Role-Free Founding Team Starter Kit):** Declarative Day-0 external bundle (`templates/founding/`) seeding disjoint Executive (`ceo`) and Finance/Accounting (`finance`) policies, 7 starter Chart of Accounts, idempotent founding `Initiative` kickoff (`bootstrap:kickoff:v1` when `start=true`, zero broadcast chat channels), and explicit Default-Deny Read-Only connector binding for Finance reconciliation—with zero hardcoded role enums in Core OS.

### ADR-22..ADR-25: Agent Interface, Single-Repo Layout, Action Catalog & Admin API
Full normative rationale, wire contracts, and requirements (`REQ-API-01..09`) reside in [Agent Interface & Admin API (`interface-design.md`)](engineering/interface-design.md):
- **`ADR-22` (`1 Company = 1 Single Git Repository`, Standard `git` CLI & Strict 3-SSOT Model):** Defaults to Plane 1 bare `LocalGitRepoStore` (`<SOURDOUGH_DATA_DIR>/repo.git`) with 1-line upgrade to `GitHubRepoStore` sharing the identical Plane 1 bare cache, `repo_write_lock`, & native `pre-receive` gate; strictly separates 3 SSOTs (Git files vs. DB org/runtime vs. config/secrets; external `templates/` & `sourdough export` bundles); stores shared `company/` assets and per-employee `agents/<id>/` directories on `main` via plain `git clone` (`cwd = /repo/agents/<id>`); allows transparent intra-company reading while Plane 1 `pre-receive` permits `git push origin main` strictly for own `agents/<id>/**` commits, rejects shared `main` pushes and `agents/<other>/**` writes (`403`), and requires `work/<id>/<slug>` + `company.publish` (`propose` / `merge` or GitHub PR/CI) for shared changes.
- **`ADR-23` (Agent-Native CLI `sd` + Layer 1 `SKILL.md` + Native Python Code Mode):** Replaces inbound Plane 2 `POST /mcp` with three `:8000` JSON HTTP routes (`GET /v1/actions`, `GET /v1/actions/{action}`, `POST /v1/actions/call`), pre-installed pure-JSON `sd` CLI (`--json`/`--file`/`--stdin`, `--dry-run`, `--fields`), stdlib `sourdough_client` Python helper, and 4 Layer 1 `SKILL.md` playbooks (~320 index tokens total); outbound Remote MCP support ships in top-level `external/drivers/mcp/`.
- **`ADR-24` (Workflow-Consolidated 26-Action Catalog & Self-Correcting Error Contract):** Consolidates Core OS actions into 26 workflow-oriented actions (`work` [6], `timer`/`subscription` [4], `agent`/`policy` [6], `ledger` [4], `usage`/`outbox`/`audit` [3], `company` [3]: `company.status`, `company.publish`, `company.scorecard`) + runtime-discovered `connector.<name>.*`, enforcing cursor pagination (`default 20`, `max 100`), default `concise` payloads, semantic IDs, and 11 canonical error codes with actionable `hint` and fuzzy command steering (including self-correcting redirection of retired `collab.*` calls to `work.comment`).
- **`ADR-25` (`:8080` Admin API, Operator CLI Parity & Idempotent `sourdough init` / `export`):** Reuses `ActionGateway` via `POST /v1/admin/actions/call` (zero duplicated handlers), enforces RFC 9457 `application/problem+json`, opaque cursor pagination, SSE `GET /v1/admin/events/stream` (`Last-Event-ID` + 15s heartbeat), thin operator CLI parity (zero direct SQLite writes), 4-step idempotent `sourdough init`, and secret-free `sourdough export`.

### ADR-26..ADR-28: External Connectors, Security Guardrails, Financial Data Sources & Read-Through Views
Full normative rationale, threat mitigations, and requirements (`REQ-CEXT-01..08`) reside in [External Connectors & Data Sources (`connector-design.md`)](engineering/connector-design.md):
- **`ADR-26` (Lean Built-In Connectors & Defense-in-Depth Security):** Ships `McpConnectorAdapter` (Streamable HTTP outbound client with fail-closed **SHA-256 schema hash pinning** against rug pulls + OAuth 2.1) and lean `HttpWebhookAdapter` (`<= 150` LOC: raw-body Standard Webhooks/Stripe/GitHub HMAC verification, `<= 300s` replay window, multi-secret zero-downtime key rotation, fast `202 Accepted`, and fixed outbound JSON calls—deliberately excluding fragile REST templating DSLs in favor of Remote MCP or typed `ConnectorAdapter` plugins), backed by atomic resolve-and-pin SSRF `HttpClient`, `connector_outbox.request_hash` idempotency payload fingerprinting (`409` on mismatch), and `trust: "untrusted_external"` framing + `32 KiB` bounded prompt caps.
- **`ADR-27` (Domain-Neutral External Financial Data Sources & 3-Bucket Reconciliation):** Standardizes `connector.<name>.financial.settled` settlement events alongside explicitly bound Read-Only statement pulls reconciled via Native Python Code Mode into 3 deterministic buckets (`unmatched_internal`, `unmatched_external`, `amount_mismatch`) using deterministic `idempotency_key = "ext:<connector>:<external_ref>"` and immutable compensating entries.
- **`ADR-28` (Read-Through Connector Views & Bounded Plane 1 Cache):** Validates 4 neutral view layouts (`metrics`, `table`, `series`, `json`) served through a bounded Plane 1 in-memory LRU+TTL cache (`max_entries = 128`, `default_ttl = 30s`, `stale-while-error` metadata, zero Redis/DB tables).

### ADR-29..ADR-30: AI-Native SDLC Verification & North-Star Evaluation
Full normative rationale and requirements (`REQ-EVAL-01..06`) reside in [AI-Native SDLC Verification & North-Star Evaluation (`eval-design.md`)](engineering/eval-design.md):
- **`ADR-29` (Two-Loop AI-Native SDLC Verification — Zero Product Coupling, Zero Stochastic PR Bottleneck):** Keeps `src/sourdough/` free of eval engine code (live employees review, audit, and reconcile via Core OS primitives); runs strictly deterministic `$0` verification on every PR—contract- and boundary-first `tests/`, Board Client checks (`apps/client/`), and deterministic simulator-backed black-box `evals/` (`evals-offline`, `0` imports from `src/sourdough/`, loopback `DockerSandboxTwin` + domain twins, public CLI/`:8080`/`:8000`/Git only, publishing `$GITHUB_STEP_SUMMARY` scorecards)—while executing stochastic live-model `evals/` rehearsals (`.github/workflows/evals-live.yml`) strictly asynchronously outside PR merge gates under hard `--max-cost-usd`/`--max-turns` caps and authoritative outcome grading, emitting coding-agent-readable `report.json` + redacted Shift transcript paths.
- **`ADR-30` (Hypothesis-Testing 3-Axis North Star & Bottom-Up MVE):** Treats current org mechanisms (`work_items`, `work_entries`, founding roles) as replaceable hypotheses; starts lean at Phase 2 (3–5 crisp binary pass/fail scenarios expanded strictly from observed failure traces) across 3 mechanism-agnostic axes—OS Safety Floor (`Q2`·`Q3`), Agent-Native Organizational Structure (`Q1`: mutual complementation, internal checks & balances blocking agent reward hacking, and candidate org-topology scaling), and Cost-Inclusive Net Value & Held-Out `pass^3` Graduation (`Q4`·`Q5`, with explicit non-claim separating simulated cost-efficiency from live market profitability).

### ADR-31..ADR-34: Optional Board Client UI, Always-On Desktop Host & `:8080` Observability
Full normative rationale, UX invariants, desktop security controls, and requirements (`REQ-UI-01`..`10`) reside in [Board Client UI, Always-On Desktop Host & `:8080` Observability (`client-design.md`)](engineering/client-design.md):
- **`ADR-31` (Living Org Home, Board Escalation Filter, Explicit-Ack Away Digest, Conflict-Safe Approval & Executive Copy):** Structures `apps/client/` (`React 19 + @openboa/yogurt + @ui-sdk/react`) strictly as a decoupled `:8080` presentation tier centered on Living Org visibility, Board-escalated decisions separated from read-only internal peer reviews, explicit-ack server-computed away digests, atomic server-side diff-reviewed `Approve`, feedback-driven `Request changes`, post-hoc AI spend telemetry (`REQ-FIN-04`), and strict Data-State vs. Link-State separation.
- **`ADR-32` (Attach-First Ambient Native Desktop Host & `:8080` Access Security):** Packages `apps/desktop/` on the Apache-2.0 Zig Native SDK WebView host (`zero://app` origin pinning, macOS `close_policy="hide"` / Linux `"quit"`, system tray, coalesced escalation notifications, scoped OS Keychain credentials, and multi-company background watcher) without coupling Control Plane liveness to window lifecycle, backed by `:8080` CORS and optional constant-time `SOURDOUGH_ADMIN_TOKEN` Bearer authentication.
- **`ADR-33` (Real-Time `:8080` Observability, Repo Audit, Shift Transcripts & 3-Mode Steer):** Adds live SSE `AdminEventHub` (`Last-Event-ID` + `sse.replay_gap`), topic-scoped client invalidation, durable away digests, `/repo` file/log/diff/branches/rollback audit APIs, policy/inbox/outbox recovery projections, outcome-first Shift transcripts, and 3-Mode Steer (`follow_up`, `interrupt_redirect`, `Pause`).
- **`ADR-34` (Top-Level `external/` Connector Package, Capability SPIs & Generic `ADR-28` UI Widgets):** Separates connector protocol drivers (`external/drivers/{http_webhook,mcp}/`), shared webhook SDK (`external/sdk/webhook_verify.py`), and declarative per-service manifests (`external/connectors/*/manifest.json`) into the independent top-level `external/` package loaded strictly via `entry_points("sourdough.connectors")`; completes connector catalog schema discovery, universal restart hydration, outbox `reconcile()`, `PATCH` deep-merge config & fixed `/oauth/callback` OAuth 2.1 parity, opaque multi-header/HMAC `AuthContext`, and domain-neutral Read-Through `ADR-28` UI widgets in Core `apps/client/src/connectors/`.

### ADR-35..ADR-40: Transactional Shift Kernel, Boundary `ShiftReceipt` SSOT, Context VM, Active Blackboard, Deliverable Contract, Institutional Learning & Unified Onboarding
Full normative rationale, failure matrices, and requirements (`REQ-SYS-01`..`18`) reside in [Autonomous Runtime Architecture (`autonomous-runtime-architecture/spec.md`)](engineering/autonomous-runtime-architecture/spec.md), [Shift Execution Protocol (`shift-protocol.md`)](engineering/shift-protocol.md), [Agent Internal Architecture (`agent-design.md`)](engineering/agent-design.md), [Core OS Zero-Base Design (`core-os-design.md`)](engineering/core-os-design.md), [Agent Interface & Admin API (`interface-design.md`)](engineering/interface-design.md), [Board Client UI (`client-design.md`)](engineering/client-design.md), and [AI-Native SDLC & Evals (`eval-design.md`)](engineering/eval-design.md):
- **`ADR-35` (Transactional Shift Lifecycle FSM, Session Taint Isolation & Non-Destructive Sandbox Reconciliation):** Wraps every claimed shift (`CLAIMED -> PROVISIONING -> RUNNING -> FINALIZING -> SETTLED`) in one guaranteed-settlement `try/except/finally` boundary inside `CompanyDispatcher` (revoking `ShiftToken`, flushing usage, settling terminal status, and scheduling inbox backoff on every exception including provisioning/sync faults); enforces strict `acpx --ttl 2` process isolation (`ADR-45`) with per-`(agent_id, session_scope)` taint tracking across abnormal exits and Control Plane restarts; and verifies `git checkout` exit codes in `git_sync.py` / `git_reconcile.py` to non-destructively preserve unsaved `agents/<id>/**` edits onto `conflict/<agent_id>/<shift_id>` before realigning disposable Plane 2 clones to `origin/<default_branch>` with zero `--force`.
- **`ADR-36` (Boundary-Parsed `ShiftReceipt` SSOT, Rich Usage Telemetry & Gray-Failure Health Watchdog):** Parses ACP NDJSON once at the adapter boundary (`agent/receipt.py`), combines it with Plane 1 `ActionGateway` action traces, `GitPushTracker` pushed branches, and `LlmProxyService` usage snapshots (including `peak_context_tokens` persisted on `usage_records` via Alembic `0002`), persists one scrubbed `ShiftReceipt` in `AgentStateDir` JSONL, computes exact `no_op` (`clean push ∧ unchanged HEAD ∧ 0 mutating actions ∧ 0 pushed branches`), surfaces `ShiftReceipt` on `:8080 /v1/admin/shifts*` plus `request_count`, `cached_tokens`, `cache_hit_ratio`, `peak_context_tokens`, `reasoning_tokens`, and `by_agent` breakdowns on `usage.report` (`REQ-FIN-04` telemetry-only), and runs a periodic `$0` read-only `HealthWatchdog` (`company/watchdog.py`) inside `ControlPlaneOrchestrator` emitting deduplicated `company.health_alert` events on dead-letter inbox items, `>= 3` consecutive non-`succeeded` shifts, unmerged `done` branches, or stalled `in_progress` items.
- **`ADR-37` (Work-Scoped Session Virtualization, Profile-Proportional Context Rollover & Operational Turn Ceiling):** Decouples `acpx` session scopes from container lifetime (`work-<short_work_id>`, `ops`, `consolidation` via `company/context_vm.py`), cleans closed work scopes on next touch, triggers automatic `reset_session=True` with a bounded `Session Rollover Handoff` when prior `peak_context_tokens > context_window_tokens * session_rollover_ratio`, enforces fail-closed `SandboxPolicyConfig.max_llm_requests_per_shift` (`HTTP 429 shift_turn_limit`, `0` disables) inside `LlmProxyService`, and supports heterogeneous `execution_profiles` tiers within immutable `(adapter, provider)` rules.
- **`ADR-38` (Active Blackboard Work State Machine, Bounded Wake Context, Causal Loop Governance & Dispatch Coalescing):** Upgrades `WorkBoardService` (`work_events.py`, `work_transitions.py`) to drive state-transition wakes (`work.assigned` on non-self, non-`blocked` assignment; `work.unblocked` when blockers complete; targeted `work.completed` to active creator; `work.children_completed` parent rollup when all non-cancelled children reach `done`), enforces a hard peer-review circuit breaker (`review_round >= CompanyConfig.max_review_rounds`, default `3`, OR repeated normalized feedback SHA-256 hash) auto-escalating `reviewer_id` to `ceo` / `board:owner` with `board.escalation` + `audit_log`, injects bounded (`<= 12 KiB`), scrubbed State-Carrying Wake Context (`company/wake_context.py`) into `/tmp/shift_prompt.md`, propagates `correlation_id`/`causation_id`/`loop_depth = trigger + 1` across `ShiftPrincipal -> ActionGateway -> EventRouter` (resetting to `0` on exogenous Board/timer/webhook triggers, dropping at `max_loop_depth = 12` with deduplicated `board.escalation` + `audit_log`), and debounces non-urgent `priority >= 1` inbox dispatch by `CompanyConfig.dispatch_coalesce_seconds` while dispatching `priority == 0` Board directives immediately.
- **`ADR-39` (Atomic Deliverable Contract, Server-Side Independent Reviewer SoD, Pre-Receive Branch-Scope Invariant & Plane 2 `sd verify`):** Unifies `company.publish` (`mode="propose"` atomically linking the branch, transitioning `open`/`in_progress -> in_review`, and emitting `work.review_requested`; `mode="merge", complete_work=true, expected_work_version=...`) and Board `Approve & Merge` through one `PublishCoordinator` (`company/collab/publish.py`) that resolves all server-side branch-to-`WorkItem` associations via `find_work_items_by_branch()` independently of caller-supplied `work_id`, enforces independent `reviewer_id` Separation of Duties fail-closed (`403`) across every associated `WorkItem`, rejects mismatched `work_id` (`409`), merges under `repo_write_lock` strictly before appending `commit:<sha>` and marking `done`, fails closed (`409`) on `work.update(status="in_review")` if any linked `work/*` branch is not pushed on `origin`, and fails closed (`409`) on `work.update(status="done")` whenever any linked `work/*` branch remains unmerged in `RepoStore`; hardens `pre_receive.py` to reject `agents/<id>/company/**` and `agents/<id>/CHARTER.md` on `work/<id>/*` pushes with self-correcting hints; and adds stdlib-only Plane 2 `sd verify` (`sdk/verify.py`, bundled into `deploy/agent-sandbox.Dockerfile` with an architecture guard) running `/repo/.sourdough/checks.json` (`shell=False`, path-traversal guard, `16 KiB` bounded output per check, optional `--work-id --post-thread` receipt).
- **`ADR-40` (Live `Memory Consolidation` Flywheel & Unified Atomic Onboarding / 4-Field Identity):** Wires `ConsolidationPlanner` (`agent/consolidation.py`) end-to-end into `server.py`, `TimerScheduler` (explicit allowlisted `memory.consolidation_due` emission), `CompanyDispatcher` (`$0` idle skip with zero sandbox/LLM calls, post-push cursor advance, cursor hold + `agent.consolidation_flagged` on diversion), `AgentShiftRunner` (`/tmp/consolidation_input/recent_shifts.jsonl` digest staging + 3-tier instructions), and `git_sync.py` (clean diversion to `consolidation-review/<agent_id>/<shift_id>` on `>50%` `MEMORY.md` drop); unifies founding and autonomous onboarding inside `AgentService.hire()` (identity allocation, exact policy-name or policy-ID resolution, fail-closed `validate_resource_scope()` rejecting Git-path scopes, `/repo/agents/<id>/` scaffolding, staggered `weekly-consolidation` timer, and `agent.sync_conflict` subscription); exposes complete machine-readable JSON Schemas derived directly from strict Pydantic v2 action models (`company/handlers/`) across all 25 Core actions for `sd describe`; enforces canonical 4-field employee identity (`agent_id`, immutable active case-insensitive unique `name` via `uq_agents_active_name_lower`, mutable descriptive `role` strictly invisible to `company/access/` via AST guard, and immutable maximally distinct `avatar { type, color }` allocated from a pure neutral static catalog with zero UI library imports, migrated reversibly via Alembic `0003`); and ships reusable `specialist-contributor-policy` and `independent-reviewer-policy` templates in `templates/founding/team.yaml`.

### ADR-41..ADR-44: Work-Centric Unified Collaboration, Elicitation & Post-Outcome Learning
Full normative rationale, relational schemas, state transitions, and requirements (`REQ-WRK-01`..`14`) reside in [Work-Centric Collaboration (`work-centric-collaboration/spec.md`)](engineering/work-centric-collaboration/spec.md):
- **`ADR-41` (Retire Free-Form Channels & Consolidate on `18`-Table Unified `Work` Core — Supersedes `ADR-12`):** Deletes `channels`, `channel_members`, `messages`, `work_dependencies`, `work_items.thread_root_id`, `MessengerService`, and all 4 `collab.*` actions with zero backward-compatibility shims (`20 -> 18` Core tables, `27 -> 25` Core actions, migrated via Alembic `0004_work_centric_os.py` preserving existing blockers into `work_relations('blocks')`); standardizes `work_items.kind IN ('initiative', 'work')` (server-enforced hierarchy depth `<= 3`), 8-state execution lifecycle (`triage`, `open`, `in_progress`, `needs_input`, `in_review`, `blocked`, `done`, `cancelled`), orthogonal `health` (`on_track`, `at_risk`, `off_track`), first-class typed `work_entries` (`comment`, `elicitation`, `status_update`, `review_feedback`, `verification`, `outcome`, `escalation`), directed `work_relations` (`blocks`, `follows_up`, `relates_to`, `duplicates` with DFS acyclicity on `blocks`/`follows_up`), and durable `shifts.work_id` + `shifts.session_scope` attribution powering exact per-work token/cost telemetry (`work.get` `execution_stats`).
- **`ADR-42` (Work-Scoped `Elicitation` (`needs_input`) & Deadlock-Free Peer/Board Queries):** Adds `work.comment(kind="elicitation", target_id=..., await_input=true)` transitioning `in_progress -> needs_input` at `$0` idle cost while running a Plane 1 DFS mutual-wait cycle check across active `needs_input` works (`409 precondition_failed` on direct or transitive `A -> B -> A` deadlock), auto-resuming `needs_input -> in_progress` with `work.input_provided` (`priority = 0` for Board replies) when all open `await_input` elicitations are answered via `reply_to_entry_id`, blocking premature `in_review`/`done` transitions while unresolved, and monitoring orphaned/stalled elicitations in `HealthWatchdog`.
- **`ADR-43` (Closed Post-Completion `Outcome` Loop, `follows_up` Lineage & Outcome-Grounded `Memory Consolidation`):** Keeps execution completion (`done`) orthogonal to delayed business evaluation (`outcome_status IN ('none', 'pending', 'exceeded', 'met', 'missed', 'mixed')`, `expected_outcome`, `outcome_summary`, `outcome_review_at_ns`, `completed_at_ns`); auto-schedules idempotent `outcome-review-<work_id>` timers emitting allowlisted `work.outcome_due` into `work-<short_work_id>`; provides `work.record_outcome` (atomic `work_entries(kind="outcome")`, optional `follows_up` work creation, anti-storm wake rule firing only on `missed`/`mixed` or explicit `mentions`); and extends `ConsolidationPlanner` with `last_consolidated_entry_id` staging `/tmp/consolidation_input/recent_outcomes.jsonl` alongside `recent_shifts.jsonl`.
- **`ADR-44` (Work-Projected Executive Briefings, Exception-Based Routines & Board Client Integration):** Projects `GET /v1/admin/briefings` directly from `work_entries` (`status_update`, `outcome`, `escalation` with `audience="board"`) with closed-loop `work.comment` Board replies, unifies Board approvals with Board `elicitation` answers in `Needs Decision`, replaces channel kickoff in `POST /v1/admin/bootstrap(start=true)` with an idempotent founding `Initiative` (`bootstrap:kickoff:v1`), and drives standing routines silently via `timers` raising `triage` items strictly on exceptions.

### ADR-45..ADR-49: Self-Healing Kernel, Unified Company Events, Prebuilt Shared Skills, 3-Stage Dreaming & Agent Economics
Full normative specification and requirements (`REQ-EVL-01`..`18`) reside in [Runtime & Agent Evolution (`runtime-and-agent-evolution/spec.md`)](engineering/runtime-and-agent-evolution/spec.md):
- **`ADR-45` (Self-Healing Execution Kernel, Bounded ACP Lifecycle (`--ttl 2`), Harness Parity & Clean `ShiftReceipt` Parsing):** Replaces `--ttl 0` (infinite queue-owner retention in `acpx`) with `--ttl 2` plus a bounded post-shift queue-drain check (`build_drain_request`) so detached queue owners flush session snapshots cleanly and release all OS threads and revoked `ShiftToken` environments before warm container reuse; enables `Init: True` (`tini`) in `DockerSandboxRuntime`, `HttpDockerClient`, and `deploy/agent-sandbox.Dockerfile`, dynamic per-exec HTTP timeouts (`timeout_seconds + 30.0`), `512m` `/home/agent` tmpfs, and `disk_mb` in `policy_sha`; calls `sandbox.release(handle, destroy=True)` on fatal crashes (`timed_out`, `exit_134/137/139`, prepare failure, unhandled exceptions) while always recording a tainted `shift_end` JSONL entry; repairs Claude (`.claude/skills` untracked symlinks via `.git/info/exclude`, removing dead `/tmp/sourdough/system.md`) and Gemini (`context.fileName: ["GEMINI.md", "AGENTS.md"]`) parity; cleans stale `.git/index.lock`, scopes safety-net/reconcile commits strictly with `-- <agent_dir>`, and fails closed on `_divert_branch` push errors; filters `parse_acp_ndjson()` strictly to `agent_message_chunk` (excluding `agent_thought_chunk`/tool frames) and flags JSON-RPC `error` objects via `saw_system_error=True`; and runs periodic `reclaim_expired_shifts()` and warm sandbox `idle_timeout_seconds` sweeps inside `ControlPlaneOrchestrator`.
- **`ADR-46` (Unified Company Event Contract, Scope-Partitioned Batching & Pure Cron Universal 2-Rhythm Model):** Partitions `SqlSchedulerStore.claim_next_batch()` strictly by `("consolidation", None)` | `("work", work_id)` | `("ops", None)` preventing consolidation idle-skip data loss and cross-work collapse; completes company event emissions (`work.ready_unassigned` on unassigned `open`/`triage -> open`, `work.assigned` on reopen, `work.unblocked` on `remove_blocked_by`, graph self-continuation via `actor_id="system"` on `work.unblocked`/`work.children_completed`, `work.cancelled` timer cleanup/parent rollup/blocked-dependent notice, Board top-level `work.commented` waking `assignee_id` or `ceo` when unassigned without explicit `@mention`, scoped `agent.sync_conflict` (`resource_filter="agent:<id>"`, `target_ids=(agent_id, "ceo")`), reversal `ledger.posted`, and `agent.retire()` timer/inbox/sandbox cleanup + CEO orphan alert); keeps `TimerScheduler` strictly pure cron/interval (zero DB backlog peeking, active-agent guard, `fire_count` preservation on cancel); provisions universal staggered 2-rhythm timers (`work-checkin` + `dreaming`) for every employee inside `AgentService.hire()` with zero bespoke role timers in `templates/founding/team.yaml`; and hardens `HealthWatchdog` (excluding Board-waiting parent initiatives and `interrupted` shifts from failure streaks).
- **`ADR-47` (Structured Employee Desk, 4 Prebuilt Company Shared Skills & Bootstrap/Pre-Receive Hardening):** Fixes `run_bootstrap()` to seed founding repo templates before employee hiring so founding `AGENTS.md`, `MEMORY.md`, `.sourdough/checks.json`, and 4 prebuilt shared skills (`code-mode-batching` + `references/recipes.py`, `work-execution-protocol`, `proactive-operations`, `financial-reconciliation`) are never shadowed by stubs; scaffolds structured Desk layout (`AGENTS.md`, `MEMORY.md`, `memory/daily/`, `memory/topics/`, `state/progress.json`, `.agents/skills/`); protects `.sourdough/` as Tier 3 in `pre_receive.py`; and enforces `200L/16KiB` desk doc caps on `work/*` branches as well as `main`.
- **`ADR-48` (3-Stage Dreaming Engine, Contrastive Signals & Private-to-Shared Redaction Gate):** Repairs all 6 consolidation defects (excluding `shift_kind=="consolidation"` from activity/digests, dropping raw 4 KiB tails, line-aligned UTF-8 JSONL packing, newest-first bounded session reads, `created_by` delegated outcomes + `/tmp/consolidation_input/recent_feedback.jsonl` critique/denial digest, and diversion re-run suppression); gates daily `dreaming` checks with `min_shifts=3` (`$0` idle skip); upgrades consolidation guidance to the 3-Stage Dreaming Protocol (`MEMORY.md`/topics -> personal skills -> shared skill PRs); and enforces a `403` Private-to-Shared Redaction Gate (`runtime/repos/skill_gate.py`) blocking private desk paths, secrets, and prompt-override strings in `.agents/skills/**`.
- **`ADR-49` (Agent Turn/Token Economics, Self-Contained Wake Context Hydration & Board Client Observability Parity):** Embeds a KV-frozen ~250-token 7-action cheat-sheet and 4 execution-efficiency rules into Layer 1 (`agent/state_dir.py`); upgrades `Wake Context` (`company/wake_context.py`, `stores_work.py`) with `list_recent_work_entries(limit=8)` in `DESC` order (eliminating the 25-entry freeze), `children_summary`, `due_at_ns`/`outcome_review_at_ns`, `1500`-char description, a compact `<= 1 KiB` `Company Actionable Radar` injected on every wake (including `timer.due`), and bounded `<= 2 KiB` fresh-session `MEMORY.md` hydration; enforces event-class adaptive turn ceilings (`SandboxPolicyConfig.event_turn_limits` via `acpx --max-turns` and `LlmProxyService` `ShiftPrincipal.max_llm_requests`) plus optional `CompanyConfig.dreaming_profile_ref` (same immutable `(adapter, provider)`); and unifies Board Client top-bar/right-pane awaiting-decision counts (`countBoardDecisions` including Board elicitations), truncates long deliverable path chips (`formatDeliverableChip`), and shows active running work/scope on `Working` employee cards.

---

## 3. Three-Plane Architecture

```mermaid
flowchart TB
  subgraph STACK["Deployable Runtime Instance (1 Instance = 1 Company · Immutable OCI Packaging)"]
    subgraph P1["Plane 1: Control Plane (sourdough-server — Single-Writer Control Plane)"]
      CORE["Core Company OS (company/ — 19 Normalized Tables · Zero Cross-Imports to Tier 1 Siblings)\nAgents · Dynamic Policy Engine · Operational Pause (Kill Switch) · ActionGateway\nEvent Router & Scheduler (Timers · Subscriptions · Inbox · Shifts) · Work-Centric Collaboration · ConnectorService · Ledger"]
      ORCH["Shift Orchestration (company/dispatcher.py -> ShiftRunner Protocol -> agent/runner.py)\nAgentRunner + git_sync.py · Lease, Token & Sandbox Lifecycle"]
      STATE["Port 3: StateStore (Bounded-Context Stores under UnitOfWork)\nSQLAlchemy 2.0 Core + Alembic (SQLite WAL | PostgreSQL) | Swappable Durable Actor SQLite"]
      SECRETS["Port 4: SecretStore (Pure CRUD/Resolve; scrubbing in foundation/scrubbing.py)\nFileSecretStore (/run/secrets/*) | EnvSecretStore | Scoped Keychain | Cloud KMS"]
      EVENTS["Port 5: EventTransport (Pure MQ · Transport-Private event_stream/event_outbox)\nSqlEventTransport (Default) | NatsJetStreamTransport (--profile nats / EKS) | CloudflareQueueTransport"]
      CFG["RuntimeConfig (/data/config.json)\nCompany Guardrails · ExecutionProfile Presets · Port/Proxy Bindings · base_hash CAS · RFC 7396"]
      ASTATE["AgentStateDir (/data/state/agents/<agent_id>/)\nCanonical JSONL Sessions · Offloaded Logs · Consolidation Cursor (Never Mounted in Plane 2)"]
      INGRESS["Dual-Listener Control Plane Proxy (runtime/proxy/ — Single Process · Wired via foundation/contracts/proxy.py)\n[Internal :8000 sandbox_proxy — ONLY Egress Allowed for Plane 2 (ShiftToken)]\n• GET /v1/actions · GET /v1/actions/{name} · POST /v1/actions/call  [JSON Actions for sd CLI & sourdough_client]\n• /v1/llm/{provider}/*                   [Transparent LLM Proxy + OAuth Lock]\n• /v1/git/repo.git/*                     [Single-Repo Git Smart HTTP + Native pre-receive Path Gate]\n[External :8080 admin_ingress — Unreachable from Plane 2]\n• /v1/admin/* (incl. SSE & actions/call) · /v1/connectors/{name}/views/{view_id} · /v1/webhooks/{name} · /healthz"]
      CORE --- ORCH
      CORE --- STATE
      CORE --- SECRETS
      CORE --- EVENTS
      CORE --- CFG
      CORE --- ASTATE
      CORE --- INGRESS
    end

    subgraph P2["Plane 2: Execution Plane — Isolated Sandbox (Default-Deny Egress) (Port 1: SandboxRuntime)"]
      RT["OpenShellSandboxRuntime (Default: gRPC/Protobuf, Scoped Workspace)\nDockerSandboxRuntime (OCI Fallback via Restricted Socket Proxy) | Cloud Sandbox Backends"]
      subgraph BOX["Isolated OCI Sandbox (sourdough-agent — Uniform Compute · sd CLI & sourdough_client · Zero Direct Internet)"]
        REPO_M["/repo (Single Company Git via /v1/git/repo.git · cwd=/repo/agents/<id>)\nCHARTER.md · AGENTS.md · .agents/skills/ · company/ · agents/<id>/ (100% Own R/W)"]
        AGENT["Employee Workload (Unified ACP: acpx --ttl 2 -> codex | claude | gemini\nLayer 1 Company Rules & 4 SKILL.md Staged Read-Only Outside /repo · 0 Plane 2 MCP)"]
        AGENT --- REPO_M
      end
      RT --- BOX
    end
  end

  subgraph P3["Plane 3: Repository Plane (Port 2: Single-Repo RepoStore)"]
    REPO["LocalGitRepoStore (/data/repo.git Default) | GitHubRepoStore (1-Line Upgrade via githubkit)\nSwappable: GenericGit | Cloud Artifact Git (Shared Plane 1 Bare Cache + Native pre-receive Gate)"]
  end

  EXT["External Services (Email · SaaS · Remote MCP · Standalone Execution Engines via external/ ConnectorAdapter)"]

  ORCH -->|"Control RPC (gRPC / OCI API / Cloud HTTP)"| RT
  AGENT -->|"HTTP/HTTPS + Bearer ShiftToken to advertised_url ONLY\n(/v1/actions/* · LLM · /v1/git/repo.git/* — Single L7 Egress Rule)"| INGRESS
  P1 <-->|"Bare Repo / GitHub Upstream (SecretStore-Injected Auth)\n+ PR / Local Review Publish"| REPO
  CORE -->|"ConnectorService -> external/ (SSRF HttpClient + AuthContext / OAuth 2.1)"| EXT
  EXT -.->|"Signed Webhooks (/v1/webhooks/*) or Adjacent NATS Publish"| EVENTS
```

---

## 4. Packaging, Storage Layout & Multi-Instance Isolation

### 4.1 Immutable Deployment Artifacts (`deploy/`)
- `deploy/control-plane.Dockerfile` builds the immutable `sourdough-server` OCI image (Plane 1: Core Company OS, Shift Orchestration, Alembic schema migrations, and Dual-Listener Control Plane Proxy).
- `deploy/agent-sandbox.Dockerfile` builds the immutable `sourdough-agent` OCI image (Plane 2 portable workload container pre-packaging `acpx`, official ACP adapters and CLIs for `codex`/`claude`/`gemini`, pre-installed `sd` CLI & stdlib `sourdough_client`, `git`, and `python3`, shared across `OpenShell`, `Docker`, Kubernetes, and managed cloud container runtimes).
- `deploy/docker-compose.yml` and `deploy/.env.example` provide **one-command local infrastructure provisioning** (`docker compose -f deploy/docker-compose.yml up -d`) wiring:
  1. **Two strictly separated networks:** `sourdough_egress` (outbound internet + `:8080` `admin_ingress` — Plane 1 only) and `sourdough_sandbox_internal` (`internal: true` — zero direct internet; Plane 2 sandboxes attach exclusively here with Plane 1 `:8000` `sandbox_proxy` as their sole reachable endpoint).
  2. **Plane 1 (`sourdough-server`):** Mounted `SOURDOUGH_DATA_DIR=/data` volume, `/run/secrets/*` mounts, automatic schema migration on startup, dual-listener ASGI (`:8000` sandbox proxy / `:8080` admin & webhook ingress), and `/healthz` readiness healthcheck.
  3. **Sandbox Backend:** Default `OpenShell` gateway (Docker driver) OR hardened `Docker` fallback via a **restricted Docker socket proxy sidecar** (`CONTAINERS`/`NETWORKS`/`IMAGES` only; `PRIVILEGED=0`, `VOLUMES=0`, `HOST=0` — raw `/var/run/docker.sock` MUST NOT be mounted directly into `sourdough-server`).
  4. **Opt-In Core Compose Profiles:** `--profile postgres` (local PostgreSQL matching cloud deployments), `--profile nats` (local `NATS JetStream` broker for Port 5 `EventTransport`), and `--profile otel` (optional local OTLP collector/UI). Domain-specific external service compose overlays stay strictly outside Core `deploy/` (e.g., in optional `examples/`).

### 4.2 Mounted Data Volume Layout (`SOURDOUGH_DATA_DIR`, default `/data`)
Control Plane processes MUST store all persistent local state strictly inside `SOURDOUGH_DATA_DIR` (`0o700`) and MUST NOT read or write ambient host directories (`~/Library/Application Support/Sourdough`, `~/.sourdough`, `/tmp/sourdough.sock`):

```text
/data/                           # Dedicated persistent volume per deployed instance (0o700)
├── config.json                  # Authoritative non-secret RuntimeConfig & company guardrails (0o600)
├── company.sqlite               # Control Plane StateStore (SQLite deployment)
├── repo.git/                    # Plane 1 bare Git repository (LocalGitRepoStore default / remote mirror cache; NEVER host-mounted into Plane 2)
├── state/
│   └── agents/<agent_id>/       # AgentStateDir: JSONL sessions, offloaded logs, consolidation cursor, locks
└── run/
    ├── writer.lock              # Exclusive single-writer flock
    ├── control.sock             # Optional local admin UDS (strictly within mounted volume)
    └── runtime.json             # Active bound endpoints, instance_id, and diagnostic metadata
```

### 4.3 Multi-Instance Isolation Invariants
For any two co-located or clustered instances `A` and `B`:
1. `SOURDOUGH_DATA_DIR` volumes MUST be disjoint; destroying `B` MUST NOT mutate `A`'s database, bare Git repository, locks, or `AgentStateDir`.
2. `SecretStore` scopes MUST be disjoint (`/run/secrets/*` mount, KMS prefix, or explicit `keychain_service`); a `SecretRef` in `B` MUST NOT resolve credentials belonging to `A`.
3. Execution Plane sandboxes MUST be scoped by `instance_id` and configured workspace; `reconcile_instance(B)` MUST NOT observe, interrupt, or delete sandboxes belonging to `A`.
4. Ingress bindings MUST avoid port collisions (container internal ports `:8000`/`:8080` mapped to distinct host ports or distinct Ingress hostnames).
5. Single `RepoStore` target (`repo` block in `config.json`) MUST be explicitly bound per instance.
6. Each instance MAY pin an independent immutable OCI image digest (`@sha256:...`), isolating release rollouts across instances.

---

## 5. Core Company OS Bounded Contexts & Authoritative Schema

Sourdough's industry-neutral **Zero-Base Core Company OS** enforces a strict single-company-per-instance model (`ADR-08`), single-owner Git vs. ACID DB partition (`ADR-09`), and uniform external integration via stateless `ConnectorAdapter`s (`ADR-13`). Full relational contracts and ADRs reside in [Core Company OS Zero-Base Design (`core-os-design.md`)](engineering/core-os-design.md):

| # | Bounded Context | Authoritative Tables / Store | Status & Core Invariants |
|---|---|---|---|
| 1 | **Company Config & Single Git Repo** | `config.json` · `/repo` Git (`main`) | **LOCKED (Part 1, `ADR-22`):** `1 Instance = 1 Company = 1 Repo` with strict 3-SSOT separation. Company guardrails (`admin_ids`, `denied_actions`) and reusable `ExecutionProfile` presets live in `config.json`; `CHARTER.md`, shared `AGENTS.md`/`.agents/skills/`, `company/`, and per-employee `agents/<id>/` live in `/repo` (zero live `team.yaml` duplicate). |
| 2 | **Employees (`agents`)** | `agents` | **LOCKED (Part 1, `ADR-18`, `ADR-22`, `ADR-40`, `ADR-46`, `ADR-47`):** Tracks exclusively AI employees with canonical 4-field identity (`agent_id`, immutable active case-insensitive unique `name` via `uq_agents_active_name_lower`, mutable descriptive `role` strictly excluded from `company/access/` per `ADR-10` AST guard, and immutable maximally distinct `avatar_type` / `avatar_color` allocated from a neutral catalog), plus `agent_dir`, official Layer 1 `mission`, immutable `adapter` & `provider`, `execution_profile_ref`, monotonic `fencing_token`, and `status`. Unified `AgentService.hire()` atomically provisions identity, policies, structured `/repo/agents/<id>/` Desk (`AGENTS.md`, `MEMORY.md`, `memory/daily/`, `memory/topics/`, `state/progress.json`, `.agents/skills/`), universal staggered 2-rhythm timers (`work-checkin` + `dreaming`), and scoped `agent.sync_conflict` subscription (`resource_filter="agent:<id>"`). `AgentService.retire()` cancels active timers and queued inbox items, destroys warm sandboxes, and alerts `ceo` with orphaned works. Board/owner identities reside in company config (`board:<id>`). `Operational Pause (Kill Switch)` lives outside IAM. |
| 3 | **Dynamic Policy Authorization** | `policies`, `policy_statements`, `policy_bindings` | **LOCKED (Part 1):** Canonical 3-tuple `(subject_id, policy_id, resource_scope)` with `binding_kind` (`grant` \| `boundary`), ABAC `condition_json`, 5-step evaluation (`Company Guardrail Deny` -> `Explicit Deny` -> `Permissions Boundary` intersection -> `Single-Binding Grant Allow` -> `Default-Deny`), non-escalating delegation, and partial evaluation for tool discovery. |
| 4 | **Event Router & Scheduler** | `event_subscriptions`, `timers`, `inbox`, `shifts` *(above Port 5 `EventTransport`)* | **LOCKED (Part 1, `ADR-38`, `ADR-41`, `ADR-43`):** Unified event-first wake path via dot-delimited `topic` patterns (`*`/`>` wildcards); full causal propagation (`correlation_id`, `causation_id`, `loop_depth`, configurable `max_loop_depth = 12` with deduplicated `board.escalation` + `audit_log` on drop, exogenous reset to `0`); self-registered & policy-assigned dynamic subscriptions; `croniter` timers with Pause coalescing and allowlisted `memory.consolidation_due` / `work.outcome_due` lifecycle topics; idempotent `inbox` sink (`UNIQUE(agent_id, event_id)`) + single-active-shift lock (`WHERE state = 'running'`) + `dispatch_coalesce_seconds` maturity batching (skipping `priority == 0` Board directives); immutable `ExecutionProfile` snapshots plus durable `work_id` and `session_scope` attribution on `shifts`. Transport-private `event_stream`/`event_outbox` tables belong strictly to `runtime/events/`, outside the 19 Core domain tables. |
| 5 | **Company Collaboration** | `work_items`, `work_entries`, `work_relations` | **LOCKED (Part 2, `ADR-38`, `ADR-39`, `ADR-41`..`ADR-44`):** Unified 100% domain-neutral Work OS retiring free-form channels (`channels`, `channel_members`, `messages`, `work_dependencies`, `collab.*` deleted). `work_items` supports `kind IN ('initiative', 'work')` (depth `<= 3`), 8-state lifecycle (`triage`, `open`, `in_progress`, `needs_input`, `in_review`, `blocked`, `done`, `cancelled`), orthogonal `health` (`on_track`, `at_risk`, `off_track`) and post-completion `outcome_status`, `version` CAS claiming, `idempotency_key`, `work.assigned`/`work.completed`/`work.children_completed`, universal `in_review` with `max_review_rounds` & identical-feedback escalation circuit breaker, bounded `<= 12 KiB` wake context snapshots, fail-closed unmerged-branch guard on `done`, and atomic `company.publish` + server-side independent-reviewer SoD. `work_entries` owns typed thread remarks (`comment`, `elicitation`, `status_update`, `review_feedback`, `verification`, `outcome`, `escalation`) with 1-level `reply_to_entry_id`, deadlock-checked `needs_input` peer/Board elicitation, and Work-projected Board briefings. `work_relations` owns typed edges (`blocks`, `follows_up`, `relates_to`, `duplicates`) with DFS acyclicity on `blocks` and `follows_up`. Dedicated `approvals` tables and external chat/tracker fields are intentionally omitted. |
| 6 | **External Connectors** | `connectors`, `connector_outbox` *(+ `foundation/contracts/connector.py` ↔ `external/`)* | **LOCKED (Part 3A, `ADR-13`):** Strict DIP (`company/` ⊥ `external/`): stateless, secret-less `ConnectorAdapter` implementations live exclusively in `external/` (or `entry_points("sourdough.connectors")`), receiving an injected SSRF-enforcing `HttpClient`, opaque `AuthContext`, and optional `oauth_config() -> OAuthConfig | None`. Mediated by `ConnectorService` (OAuth 2.1 / `SecretStore` egress injection, untrusted hint isolation, `Prepare -> Dispatch -> Finalize / Reconcile` outbox, signed `POST /v1/webhooks/{name}`, and optional Read-Through views `GET /v1/connectors/{name}/views/{view_id}`). |
| 7 | **Observability, Audit & Board State** | OpenTelemetry (`OTLP` + `gen_ai.*` + local JSONL), `audit_log`, `board_state` | **LOCKED (Part 3B, `ADR-14`, `REQ-REF-15`):** Dual-Plane architecture. Operational telemetry uses standard OpenTelemetry API/SDK directly (`invoke_agent`/`chat`/`execute_tool`, W3C `traceparent`, opt-in content capture OFF by default, `foundation/scrubbing.py`, zero Core DB writes, zero-infra local JSON/JSONL fallback). Security & governance facts (governance mutations committed in-transaction + all `DENY`/`PAUSED`/`FENCED`/SSRF/bad-webhook denials) persist in strictly append-only `audit_log`, linked to operational traces via W3C `trace_id`. Durable Board visit acknowledgements persist in `board_state` (the 19th normalized Core table) via `BoardStateStore` rather than ad-hoc host JSON files. |
| 8 | **Ledger & AI Usage Accounting** | `ledger_accounts`, `ledger_transactions`, `ledger_entries`, `usage_records` | **LOCKED (Part 4, `ADR-15`):** Domain-neutral corporate General Ledger (`asset\|liability\|equity\|revenue\|expense`, per-account `minor_exponent` USD default `6`, derived balances, `SUM(debit) == SUM(credit)`, direct `posted` & optional `pending -> posted \| voided` + `reversal_of_tx_id`, unidirectional FKs, optional settlement event schema in `company/ledger/`) + shift-settled `usage_records` separating `api_usage` variable costs from `subscription` fixed invoices; zero daily budget enforcement; external settled revenue flows via `ledger.post` (Finance Agent / Board). |

---

## 6. Five Pluggable Infrastructure Ports & Dual-Listener Control Plane Proxy

All five pluggable infrastructure Ports declare pure `Protocol` contracts in `src/sourdough/foundation/contracts/` and house their drivers symmetrically under `src/sourdough/runtime/` (with Port 3 `StateStore` implemented in `src/sourdough/foundation/storage/`). The **Dual-Listener Control Plane Proxy** (`src/sourdough/runtime/proxy/`) is an ASGI transport server (not a driver Port) decoupled from `company/` through `src/sourdough/foundation/contracts/proxy.py`. Core business modules in `company/` MUST NOT import sandbox, Git-host, MQ-broker, external-service, or cloud SDKs directly.

### 6.1 Port Portability Matrix

| Component | Local Base (`Docker Compose`) | AWS EKS (`Kubernetes`) | Cloudflare (`Workers + Containers`) |
|---|---|---|---|
| **Port 1: `SandboxRuntime`** | `OpenShell` (Docker driver) or `Docker` (restricted socket proxy + `internal: true` network) | `OpenShell` (Kubernetes driver) or Kubernetes Agent Sandbox CRD + `gVisor`/`Kata` + `Cilium` L7 Policy | Managed Cloud OCI Containers / Sandbox SDK (`no-stdin` exec) |
| **Port 2: `RepoStore`** | `LocalGitRepoStore` (`/data/repo.git` zero-friction default) or `GitHubRepoStore` (`githubkit`) | `GitHubRepoStore` or `GenericGitRepoStore` (GitLab / Forgejo / Gitea) | `GitHubRepoStore` or Cloud Git-Compatible Artifact Store |
| **Port 3: `StateStore`** | `SQLAlchemy 2.0 Core + Alembic` -> `SQLite` (WAL, `BEGIN IMMEDIATE`) or `--profile postgres` | Identical `SQLAlchemy 2.0 Core + Alembic` -> `PostgreSQL` (Amazon RDS / Aurora) | Swappable bounded-context `StateStore` adapter -> Durable Object SQLite (or Hyperdrive + PostgreSQL) |
| **Port 4: `SecretStore`** | `FileSecretStore` (`/run/secrets/*`) / `EnvSecretStore` / Scoped `KeychainSecretStore` | AWS Secrets Manager + External Secrets Operator / IRSA (`/run/secrets/*` mount, zero code change) | Cloud Worker Secrets / Secrets Store adapter |
| **Port 5: `EventTransport`** | `SqlEventTransport` (default, transport-private `event_stream`) or `--profile nats` (`NatsJetStreamTransport` via `nats-py`) | `NatsJetStreamTransport` (`NATS JetStream` cluster + `nats-py` + `event_outbox` relay) | `CloudflareQueueTransport` (`Cloudflare Queues` / Durable Object Alarms) |
| **Transport: `Dual-Listener Proxy`** | Plane 1 ASGI (`Starlette` + `uvicorn` + `httpx`, `:8000`/`:8080`) | Plane 1 ASGI Pod + HTTPS/mTLS Ingress + L7 `NetworkPolicy` | Edge Worker / Durable Object implementing the identical HTTP Actions/LLM/Git Proxy contract |

### 6.2 Port 1: `SandboxRuntime` (`foundation/contracts/sandbox.py` · `runtime/sandbox/`)

```python
@dataclass(frozen=True)
class NetworkEndpointRule:
    name: str
    host: str
    port: int
    protocol: Literal["http", "https", "rest", "tcp"] = "rest"
    access: Literal["read-only", "read-write"] = "read-write"
    binaries: tuple[str, ...] = ()

@dataclass(frozen=True)
class SandboxResourceLimits:
    memory_mb: int = 2048
    cpu_cores: float = 2.0
    pids_limit: int = 256
    disk_mb: int = 2048
    idle_timeout_seconds: int = 600

@dataclass(frozen=True)
class SandboxPolicy:
    read_only_root: bool = True
    writable_paths: tuple[str, ...] = ("/repo", "/tmp")
    read_only_paths: tuple[str, ...] = ("/usr", "/lib", "/etc")
    allow_network: bool = False  # Default-deny egress
    allowed_endpoints: tuple[NetworkEndpointRule, ...] = ()
    limits: SandboxResourceLimits = SandboxResourceLimits()
    frozen: bool = True

@dataclass(frozen=True)
class RepoMountSpec:
    """Proxy-mediated single-repo Git synchronization descriptor (MUST NOT carry host paths or upstream secrets)."""
    mount_path: str = "/repo"
    agent_dir: str = ""            # e.g. "agents/ceo" (cwd = "/repo/agents/ceo")
    proxy_url: str = ""            # "{advertised_url}/v1/git/repo.git" (authenticated via ShiftToken)
    branch: str = "main"
    access: Literal["ro", "rw"] = "rw"
    git_author_name: str = ""
    git_author_email: str = ""

@dataclass(frozen=True)
class ExecRequest:
    """Explicit-argv, stdin-less command contract portable across OCI and cloud sandboxes."""
    argv: tuple[str, ...]
    cwd: str
    env: Mapping[str, str] = field(default_factory=dict)
    timeout_seconds: float = 300.0

class ExecHandle(Protocol):
    exec_id: str
    def wait(
        self,
        *,
        cancel_event: threading.Event | None = None,
        timeout_seconds: float | None = None,
    ) -> ExecResult: ...
    def kill(self) -> None: ...

class SandboxRuntime(Protocol):
    """Port 1: Pure compute-containment contract (7 methods; Git sync is orchestrated by AgentRunner + git_sync.py)."""
    runtime_name: str
    def capabilities(self) -> SandboxCapabilities: ...
    def is_available(self) -> tuple[bool, str | None]: ...
    def reconcile_instance(self, instance_id: str) -> ReconcileReport: ...
    def acquire(self, spec: SandboxSpec) -> SandboxHandle: ...
    def write_file(self, handle: SandboxHandle, sandbox_path: str, content: bytes) -> None: ...
    def start_exec(self, handle: SandboxHandle, request: ExecRequest) -> ExecHandle: ...
    def release(self, handle: SandboxHandle, *, destroy: bool = False) -> None: ...
```

**Normative Requirements:**
- `REQ-SBX-01`: Production `SandboxRuntimeRegistry` MUST register exclusively kernel-isolated backends (`openshell` default, `docker` OCI fallback, or qualified cloud backends) and MUST fail closed (`DomainRefused`) when the configured backend is unavailable.
- `REQ-SBX-02`: `ExecRequest` MUST use explicit `argv`, explicit `cwd`, and explicit `env`, and MUST NOT require `stdin` streaming. Shift prompt inputs MUST be staged via `write_file()`. Git synchronization MUST be orchestrated by `AgentRunner` + `runtime/repos/git_sync.py` invoking `start_exec()`, keeping `SandboxRuntime` strictly compute-only (7 methods, zero VCS logic).
- `REQ-SBX-03`: `OpenShellSandboxRuntime` MUST connect via the official `openshell` gRPC SDK, scope sandboxes to the configured workspace (`sourdough.instance_id`, `sourdough.agent_id`, `sourdough.policy_sha` labels), map `SandboxPolicy` to typed Protobuf `SandboxPolicy` (`FilesystemPolicy`, `LandlockPolicy`, non-root `ProcessPolicy`, default-deny `NetworkPolicyRule`), and await `wait_deleted(expected_sandbox_id=...)` before replacing a policy-divergent sandbox.
- `REQ-SBX-04`: `DockerSandboxRuntime` MUST connect through a restricted Docker socket proxy (limiting operations strictly to container/network/image lifecycle with `PRIVILEGED=0` and host bind mounts disabled; never mounting raw `/var/run/docker.sock` directly into Plane 1), attach Plane 2 containers exclusively to an `internal: true` network (`sourdough_sandbox_internal`) with Plane 1 as the sole reachable gateway, and enforce `read_only=True`, `cap_drop=["ALL"]`, `security_opt=["no-new-privileges:true"]`, `pids_limit`, `mem_limit`, `nano_cpus`, bounded `/tmp` `tmpfs`, and `sourdough.instance_id` labels using `deploy/agent-sandbox.Dockerfile`.
- `REQ-SBX-05`: `ExecHandle.kill()` MUST terminate the remote sandbox process group, not merely cancel local wait loops.

### 6.3 Port 2: `RepoStore` (`foundation/contracts/repos.py` · `runtime/repos/`)

**Interface Methods:** `is_available`, `ensure_repo`, `resolve_upstream_auth`, `list_files`, `read_file`, `get_blob_sha`, `write_file`, `log`, `diff`, `rollback`, `publish_change`, `list_branches`.

**Normative Requirements:**
- `REQ-REPO-01`: `RepoStore` contracts MUST NOT bind-mount Control Plane host directories into Plane 2 and MUST NOT pass upstream Git credentials (`PAT`, GitHub App installation tokens, or SSH keys) into Plane 2.
- `REQ-REPO-02`: Each company instance MUST use **one single Git repository** (`1 Instance = 1 Company = 1 Repo`, `ADR-22`), defaulting to **`LocalGitRepoStore`** (`<SOURDOUGH_DATA_DIR>/repo.git` bare repo inside Plane 1) and swappable via `config.json` to **`GitHubRepoStore`** (`githubkit`, resolving credentials strictly from Plane 1 `SecretStore`, preferring `AppInstallationAuthStrategy` for short-lived `<= 15m` upstream tokens while keeping PAT deployments equally isolated inside Plane 1) or `GenericGitRepoStore`.
- `REQ-REPO-03`: Plane 2 Git clients MUST point `origin` exclusively to Plane 1's single Git Proxy (`{advertised_url}/v1/git/repo.git`) and authenticate strictly with the active `Bearer ShiftToken` via ephemeral per-invocation env (`GIT_TERMINAL_PROMPT=0`, `GIT_CONFIG_COUNT=1`, `GIT_CONFIG_KEY_0=http.<origin>.extraheader`, `GIT_CONFIG_VALUE_0=AUTHORIZATION: Bearer <shift_token>`) or a helper reading `SOURDOUGH_SHIFT_TOKEN`. Tokens MUST NEVER persist in `.git/config` or command `argv`.
- `REQ-REPO-04`: Empty repositories MUST bootstrap `main` deterministically with starter shared files (`CHARTER.md`, root `AGENTS.md`, root `.agents/skills/`, `company/`) and founding `agents/<id>/` directories (`AGENTS.md`, `MEMORY.md`, `memory/`, `.agents/skills/`), without copying live `team.yaml` into `/repo`.
- `REQ-REPO-05`: On non-fast-forward `main` push rejection for personal `agents/<agent_id>/` edits, standard `git pull --rebase` (or Shift-end `git_sync.py` safety net when `HEAD` is on `main`) MUST fetch and rebase onto `origin/main`. On merge conflict, it MUST abort the rebase, MUST NOT invoke `git push --force`, MUST push the shift commit to `conflict/<agent_id>/<shift_id>`, and MUST emit `agent.sync_conflict`.
- `REQ-REPO-06`: Plane 1's Git Proxy (`/v1/git/repo.git/*`) MUST enforce one shared **native Git `pre-receive` gate** (over `<SOURDOUGH_DATA_DIR>/repo.git` for local default and over Plane 1's local bare mirror before forwarding upstream for `GitHubRepoStore`): permitting `git push origin main` ONLY when 100% of changed files are under `agents/<agent_id>/**` (with zero `--force` and passing `AGENTS.md`/`MEMORY.md` size and consolidation anti-wipeout checks); rejecting (`403`) any `main` push touching shared files, any push touching `agents/<other>/**`, and any push on `access="ro"` mounts; requiring `work/<agent_id>/<slug>` + `company.publish` for shared changes; and blocking all Git operations immediately (`HTTP 401`) upon `ShiftToken` revocation, `Pause`, or stale `fencing_token`.

### 6.4 Port 3: `StateStore` (`foundation/contracts/state.py` · `foundation/storage/`)
- `REQ-STATE-01` (**Bounded-Context Protocols & Standard `SQLAlchemy 2.0 Core + Alembic` Backend**): All authoritative persistence MUST sit behind narrow bounded-context Store Protocols (`AgentStore`, `PolicyStore`, `SchedulerStore`, `CollabStore`, `ConnectorStore`, `AuditStore`, `LedgerStore`, `BoardStateStore`) composed under one `UnitOfWork` contract in `foundation/contracts/state.py` (never a monolithic God-Protocol) so Core Company OS modules remain completely database-agnostic across local SQLite, cloud PostgreSQL (AWS RDS/Aurora, Neon, Cloud SQL), and swappable cloud actor stores (e.g., Cloudflare Durable Object SQLite). The standard Python implementation MUST use **`SQLAlchemy 2.0 Core`** (explicit typed tables and SQL expressions, `BigInteger` 64-bit timestamps and minor-unit amounts, zero ORM lazy-loading magic) paired with **`Alembic`** versioned migrations (`alembic_version`). Single-writer SQLite instances MUST acquire exclusive `flock` (`<SOURDOUGH_DATA_DIR>/run/writer.lock`) and enforce `PRAGMA busy_timeout`, `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=FULL`, `PRAGMA foreign_keys=ON`, `PRAGMA trusted_schema=OFF`, `STRICT` SQLite dialect tables, explicit `BEGIN IMMEDIATE` write transactions, and explicit `BEGIN DEFERRED` read-only transactions.
- `REQ-STATE-02` (**Strict Import Boundary Guardrail**): Packages `src/sourdough/company/`, `src/sourdough/runtime/`, `src/sourdough/agent/`, and top-level `external/` MUST NOT import `sqlite3` or `sqlalchemy` directly or read database files outside `foundation/storage/`; furthermore, `src/sourdough/**` (including `server.py`) MUST NEVER import `external` directly (enforced automatically by CI architecture tests).
- `REQ-STATE-03`: Write transactions MUST NOT remain open across model inference, sandbox execution, remote Git I/O, or external connector calls.

### 6.5 Port 4: `SecretStore` (`foundation/contracts/secrets.py` · `runtime/secrets/`)

```python
class SecretStore(Protocol):
    """Port 4: Pure secret storage and resolution (scrubbing lives separately in foundation/scrubbing.py)."""
    store_name: str
    def has_secret(self, secret_ref: str) -> bool: ...
    def resolve_secret(self, secret_ref: str) -> MaskedSecret: ...
    def put_secret(self, key: str, secret: str) -> str: ...
    def delete_secret(self, key: str) -> bool: ...
```

- `REQ-SEC-01`: Supported backends MUST include `FileSecretStore` (default for container deployments: `/run/secrets/<name>`, `0o600`, `O_NOFOLLOW`), `EnvSecretStore` (configured prefix), and `KeychainSecretStore` (explicit per-instance `service_name` required; global hardcoded service names prohibited), with cloud KMS/Secrets Manager pluggable under the identical protocol.
- `REQ-SEC-02`: `resolve_secret()` MUST return a single-consumption `MaskedSecret`. Raw secrets MUST NEVER persist in `StateStore`, `config.json`, Git commits, JSONL sessions, diagnostic logs, or Execution Plane environments. All redaction (`scrub_text`, `scrub_value`) MUST flow through `src/sourdough/foundation/scrubbing.py`.

### 6.6 Port 5: `EventTransport` (`foundation/contracts/events.py` · `runtime/events/`)
- Full normative `EventEnvelope` schema, `EventTransport` Protocol, and two-layer `Event Router` & `Scheduler` separation reside in [Core OS Design §3](engineering/core-os-design.md#3-event-first-always-on-spine--port-5-eventtransport-part-1--locked-adr-11) (`REQ-EVT-01`..`06`).
- `EventTransport` MUST remain a strictly generic, durable MQ transport layer carrying dot-delimited topics (`*`/`>` wildcards) and `dedupe_key` (`Nats-Msg-Id` / SQL `UNIQUE`) with zero AI Company OS semantics inside adapters.
- Supported backends MUST include `SqlEventTransport` (default zero-extra-infra local backend owning transport-private `event_stream`), `NatsJetStreamTransport` (`nats-py`, opt-in `--profile nats` in Compose and standard on Kubernetes, durable pull consumer with `AckPolicy.EXPLICIT` and transport-private `event_outbox` relay), and swappable cloud queue adapters (e.g., `CloudflareQueueTransport`). Transport-private adapter tables (`event_stream`, `event_outbox`) are explicitly separate from the **19 normalized Core OS domain tables** (including durable `board_state`).

### 6.7 Dual-Listener Control Plane Proxy (`src/sourdough/runtime/proxy/`)

A single `sourdough-server` process runs two network-isolated `Starlette` + `uvicorn` + `httpx` ASGI listeners per deployed instance (`ADR-05`, `ADR-16`, `ADR-23`, `ADR-25`), decoupled from `company/` strictly through `src/sourdough/foundation/contracts/proxy.py` (`ActionDispatcher`, `PauseGuard`, `UsageSink`, `WebhookIngress`, `AdminHandler`):

| Listener | Route | Protocol | Normative Semantics |
|---|---|---|---|
| **`:8000` `sandbox_proxy`** *(Internal Sandbox Network ONLY · `Bearer ShiftToken`)* | `GET /v1/actions` · `GET /v1/actions/{action}` · `POST /v1/actions/call` | **Stateless** JSON HTTP Actions (`ADR-23`, `ADR-24`) | Single Phase 1 agent action path with per-request `Bearer ShiftToken` verification (zero sticky sessions, zero Plane 2 MCP servers). Consumed by pre-installed `sd` CLI (`stdout` pure JSON, `stderr` structured error + fuzzy `hint`, `--dry-run`, `--fields`) and stdlib `sourdough_client` (Native Code Mode), paired with 4 Layer 1 `SKILL.md` playbooks. All calls traverse `ActionDispatcher` (`Operational Pause` -> Policy Engine -> Tool-Repeat Guard -> 26 Core actions or `ConnectorService`). |
| **`:8000` `sandbox_proxy`** | `POST /v1/llm/{provider}/*` | Per-Provider Transparent LLM Proxy (`httpx`) | Transparently forwards native provider payloads & SSE streams without wire translation, normalizing provider auth headers (`Bearer` vs. `x-api-key`) and injecting API keys or Plane 1 lock-serialized OAuth tokens from `SecretStore`. Enforces `ShiftToken`, `Pause`, and `fencing_token`, recording shift usage via `UsageSink` -> `usage_records` (+ automatic `expense:ai:api_usage` post when `billing_mode == "api_usage"` and priced in `llm.rate_cards`). |
| **`:8000` `sandbox_proxy`** | `GET\|POST /v1/git/repo.git/*` | Single-Repo Git Proxy (Git Smart HTTP) | Verifies `ShiftToken`, `fencing_token`, `Pause`, mount `access` (`ro`/`rw`), and native `pre-receive` path/size policy over Plane 1's bare repo/mirror (`agents/<id>/**`-only on `main`, `work/<id>/*` for shared files, `agents/<other>/**` writes denied `403`, zero `--force`) before accepting locally or forwarding upstream to `RepoStore` with Plane 1 `SecretStore` credentials. |
| **`:8080` `admin_ingress`** *(External / Host Network ONLY · Unreachable from Plane 2)* | `POST /v1/webhooks/{connector_name}` | Inbound Connector Webhooks | Enforces body-size and rate limits, delegates via `WebhookIngress` to `ConnectorService` -> `ConnectorAdapter.parse_webhook()` with `webhook_secret` from `SecretStore`, and publishes `connector.<name>.<event_type>` to Port 5 `EventTransport`. |
| **`:8080` `admin_ingress`** | `/v1/admin/*` (`actions/call`, `events/stream` SSE, `config`, `bootstrap`, `export`, `pause`, `steer`, `connectors`, `repos`, projections) · `GET /v1/connectors/{name}/views/{view_id}` · `/healthz` | Admin API (RFC 9457, Cursor Pagination, SSE) & Read-Through Views | Delegates via `AdminHandler` for versioned Control Plane APIs (`ADR-25`), Board domain action reuse (`POST /v1/admin/actions/call`), live SSE (`Last-Event-ID` + 15s heartbeat), optional stateless `ConnectorAdapter.fetch_view()` projections (zero external Core DB tables), and readiness probes. |

**Normative Requirements:**
- `REQ-GW-01` (**Unified ACP Execution & Zero Plane 2 MCP Bloat**): Phase 1 execution MUST standardize on `AcpAdapter` (`acpx --ttl 2 --format json` driving `codex`, `claude`, and `gemini` via ACP with zero `--mcp-config`) paired with `:8000` JSON HTTP (`/v1/actions`, `/v1/actions/{action}`, `/v1/actions/call`), pre-installed `sd` CLI, stdlib `sourdough_client`, and Layer 1 `SKILL.md` Progressive Disclosure authenticated via ephemeral `Bearer ShiftToken` (`REQ-AGT-04`, `REQ-API-03`). `ActionGateway` MUST enforce the intra-shift Tool-Repeat Guard (`>= 3` consecutive identical calls -> `thrashing_detected`, `REQ-AGT-09`).
- `REQ-GW-02` (**Single Unified Action Surface, Extensible Transports**): Both internal Core OS actions (26 workflow-consolidated actions including `company.scorecard`) and dynamically discovered `connector.<name>.*` actions MUST traverse the identical `ActionDispatcher` Protocol and `:8000 /v1/actions*` wire contract; an optional thin `POST /mcp` adapter MAY be layered atop `ActionDispatcher` later only if a shell-less `AgentAdapter` is added.
- `REQ-GW-03`: `ShiftTokenRegistry` MUST mint 256-bit CSPRNG Bearer tokens (`secrets.token_urlsafe(32)`), store ONLY SHA-256 digests in memory bound to `(instance_id, agent_id, shift_id, fencing_token, expires_at_ns)`, verify via `hmac.compare_digest`, and revoke synchronously on shift completion, timeout, `Pause`, or retirement.
- `REQ-GW-04`: `SandboxProxyConfig` (`sandbox_proxy`, `:8000` bind + `advertised_url`) and `AdminIngressConfig` (`admin_ingress`, `:8080` bind) MUST isolate listeners so Plane 2 cannot reach `:8080` at the TCP layer. Startup MUST fail closed if `advertised_url` uses plaintext `http://` for any host outside local container-gateway addresses (`localhost`, `127.0.0.1`, `control-plane`, `host.docker.internal`, `host.openshell.internal`).
- `REQ-GW-05` (**Transparent Per-Provider LLM Proxy, Sentinel Substitution & OAuth Lock**): Plane 2 MUST NEVER receive raw subscription OAuth refresh tokens or provider API keys; CLIs inside Plane 2 authenticate to `/v1/llm/{provider}/*` using only the ephemeral sentinel `ShiftToken`, and Plane 1 normalizes auth headers (`Bearer` vs. `x-api-key`) and serializes OAuth token refreshes under a single-writer lock strictly outside Plane 2 without translating provider wire formats.

---

## 7. `RuntimeConfig` (`<SOURDOUGH_DATA_DIR>/config.json`) Specification

All non-secret company guardrails, reusable `ExecutionProfile` presets, and port/proxy bindings are validated by Pydantic v2 (`extra="forbid"`):

```json
{
  "instance_id": "sourdough-main",
  "company": {
    "name": "sourdough-main",
    "admin_ids": ["board:owner"],
    "max_parallel_agents": 4,
    "denied_actions": [],
    "allow_live_connectors": false,
    "max_loop_depth": 12,
    "max_review_rounds": 3,
    "dispatch_coalesce_seconds": 2.0,
    "dreaming_profile_ref": null,
    "executive_agent_id": "ceo"
  },
  "execution_profiles": {
    "default": {
      "adapter": "acp",
      "provider": "openai_codex",
      "model": "gpt-6.1-terra",
      "reasoning_effort": "medium",
      "auth_mode": "subscription_oauth",
      "secret_ref": "file:openai_codex_oauth",
      "billing_mode": "subscription",
      "context_window_tokens": 200000,
      "session_rollover_ratio": 0.25,
      "sandbox_image": null
    },
    "ceo": {
      "adapter": "acp",
      "provider": "openai_codex",
      "model": "gpt-6.2-sol",
      "reasoning_effort": "medium",
      "auth_mode": "subscription_oauth",
      "secret_ref": "file:openai_codex_oauth",
      "billing_mode": "subscription",
      "context_window_tokens": 200000,
      "session_rollover_ratio": 0.25,
      "sandbox_image": null
    }
  },
  "events": {
    "transport": "sql",
    "nats": {
      "url": "nats://nats:4222",
      "stream_name": "SOURDOUGH_EVENTS",
      "duplicate_window_seconds": 180
    }
  },
  "sandbox": {
    "runtime": "openshell",
    "image": "sourdough-agent@sha256:0000000000000000000000000000000000000000000000000000000000000000",
    "openshell": {
      "cluster": null,
      "workspace": "sd-sourdough-main",
      "landlock_compatibility": "hard_requirement"
    },
    "docker": {
      "socket_proxy_url": "http://docker-proxy:2375",
      "network_name": "sourdough_sandbox_internal"
    },
    "policy": {
      "read_only_root": true,
      "allow_network": false,
      "memory_mb": 2048,
      "cpu_cores": 2.0,
      "pids_limit": 256,
      "disk_mb": 2048,
      "idle_timeout_seconds": 600,
      "shift_timeout_seconds": 300,
      "max_llm_requests_per_shift": 24,
      "event_turn_limits": {
        "work.input_requested": 8,
        "work.triaged_in": 8,
        "memory.consolidation_due": 14,
        "default": 20
      },
      "frozen": true
    }
  },
  "repo": {
    "backend": "local",
    "default_branch": "main",
    "github": {
      "org": "",
      "repo": "",
      "remote_url": "",
      "auth_secret_ref": "file:github_token"
    }
  },
  "secrets": {
    "backend": "file",
    "secrets_dir": "/run/secrets",
    "keychain_service": null,
    "env_prefix": "SOURDOUGH_SECRET_"
  },
  "llm": {
    "rate_cards": {},
    "providers": {}
  },
  "sandbox_proxy": {
    "bind_host": "0.0.0.0",
    "bind_port": 8000,
    "advertised_url": "http://control-plane:8000",
    "shift_token_ttl_seconds": 900
  },
  "admin_ingress": {
    "bind_host": "0.0.0.0",
    "bind_port": 8080
  }
}
```

**Normative Requirements:**
- `REQ-CFG-01`: Resolution precedence MUST be: schema defaults -> `<SOURDOUGH_DATA_DIR>/config.json` -> explicit CLI/env overrides (surfaced in `config.get` as `env_overrides`).
- `REQ-CFG-02`: `config.get` MUST return `(config, base_hash, json_schema, env_overrides, backend_health)`, where `base_hash` is the SHA-256 hex digest of canonical authored JSON and `json_schema` is `RuntimeConfig.model_json_schema()`.
- `REQ-CFG-03`: `config.patch(patch, base_hash, replace_paths=())` MUST reject stale `base_hash` (`409 Conflict`), apply RFC 7396 Merge Patch semantics, and reject any array shrinkage or deletion unless the dot-separated field path appears in `replace_paths`.
- `REQ-CFG-04`: Credential fields MUST accept only opaque `SecretRef` formats (`file:*`, `envref:*`, `keychain:*`, `kms:*`), MUST reject raw secret patterns, and MUST reject the reserved redaction sentinel `"__SOURDOUGH_REDACTED__"` fail-closed.
- `REQ-CFG-05`: Persistence MUST use atomic temp-file + `fsync` + `os.replace` (`0o600`) only after full validation succeeds, preserving the last-known-good snapshot on error. Every field MUST declare `reload ∈ {"live", "restart_required"}`.

---

## 8. Single Company Git Repo (`/repo`), Memory Consolidation & Shared Promotion

- **Single-Repo 3-SSOT Authority & Two-Layer Ownership (`REQ-AGENT-01`, `ADR-17`, `ADR-22`):** `RepoStore` `commit_sha` on the single company repository (`/repo`, `main`) is the sole authoritative version of all Git-managed files (zero duplicated live `team.yaml`, zero SQLite FTS5 mirror). Company-enforced rules, official assigned mission (stored in `agents.mission`), and 4 Layer 1 `SKILL.md` playbooks stage read-only into Layer 1 outside `/repo`. Each employee's `/repo/agents/<id>/` directory (`AGENTS.md`, `.agents/skills/`, `MEMORY.md`, `memory/`) is **100% employee-owned R/W** using standard `git` CLI (`git commit`, `git pull --rebase`, `git push origin main`), gated by Plane 1's native `pre-receive` hook (`<= 200 lines / 16 KiB` cap on `AGENTS.md` and `MEMORY.md`, zero cross-employee writes, zero commits on clean `NO_OP` shifts).
- **Physical Harness State Separation (`REQ-AGENT-02`):** JSONL session transcripts, offloaded execution logs, consolidation cursors, and locks MUST reside strictly in `<SOURDOUGH_DATA_DIR>/state/agents/<agent_id>/` (`AgentStateDir`) and MUST NEVER be mounted into a sandbox.
- **Git-Only File-Native Agent Memory (`REQ-AGENT-03`, `ADR-19`):** Container-local ephemeral CLI auto-memory MUST be disabled; all durable memory resides in `/repo/agents/<id>/MEMORY.md` (`<= 200 lines / 16 KiB`) and `/repo/agents/<id>/memory/` (`YYYY-MM-DD.md`, `<topic>.md`), searched natively via `rg`/`grep` with zero competing SQLite FTS5 mirror.
- **3-Stage Dreaming Engine & Guardrailed Memory Consolidation (`REQ-AGENT-04`, `ADR-19`, `ADR-40`, `ADR-48`):** Wired end-to-end across `TimerScheduler` (explicit allowlisted `memory.consolidation_due` emission via universal `dreaming` timer), `CompanyDispatcher`, `ConsolidationPlanner` (`agent/consolidation.py`), `AgentShiftRunner`, `git_sync.py`, and `skill_gate.py`: excludes `shift_kind=="consolidation"` shifts to eliminate self-loops, skips at `$0` when activity thresholds (`min_shifts=3` on daily dreaming, or new outcomes/feedback) are unmet or an unreviewed diversion is pending, executes as a Fresh Shift (`scope="consolidation"`) on the employee's own `(adapter, provider)`, stages compact line-aligned JSONL digests without raw tails under `/tmp/consolidation_input/` (`recent_shifts.jsonl`, `recent_outcomes.jsonl` incl. `created_by`, and `recent_feedback.jsonl` critique/denial signals, scrubbed in `finally`), enforces `200L/16KiB` desk caps on both `main` and `work/*`, enforces `> 50%` `MEMORY.md` anti-wipeout diversion to `consolidation-review/<agent_id>/<shift_id>` emitting `agent.consolidation_flagged` while holding cursors, enforces the `403` Private-to-Shared Redaction Gate on `.agents/skills/**`, resets the warm session afterward, and advances cursors strictly post-push on clean `succeeded`.
- **Shared Company Collaboration (`REQ-CO-01`, `ADR-22`, `ADR-39`, `ADR-47`):** Shared company files (`CHARTER.md`, root `AGENTS.md`, root `.agents/skills/`, `.sourdough/`, `company/**`) reside in `/repo` with canonical employee Git authorship (`{name} <{agent_id}@{instance_id}.sourdough>`). Direct `main` pushes touching shared paths, `work/<id>/*` pushes nesting `agents/<id>/company/**` or `agents/<id>/CHARTER.md`, and `.agents/skills/**` pushes embedding private desk paths, secrets, or prompt overrides fail closed (`403`) in `pre-receive` with self-correcting hints; employees push shared deliverables to `work/<agent_id>/<slug>`, optionally validate them inside Plane 2 with stdlib `sd verify` (`.sourdough/checks.json`, `shell=False`, `16 KiB` bounded receipts), and promote to `main` via `ActionGateway`-authorized `company.publish` (`PublishCoordinator`: GitHub PR + CI on `GitHubRepoStore`, or `propose` -> atomic independent-reviewer `merge` + `complete_work=true` on `LocalGitRepoStore`). Server-side `find_work_items_by_branch()` enforces independent `reviewer_id` SoD fail-closed (`403`) across every associated `WorkItem` even when `work_id` is omitted, `work.update(status="done")` fails closed (`409`) while any linked `work/*` branch remains unmerged, and `CHARTER.md`, root `AGENTS.md`, `.sourdough/`, and root `.agents/skills/` strictly prohibit self-merge.

---

## 9. Deterministic Shift Execution Lifecycle & Recovery Semantics

### 9.1 Formal State Machine

```mermaid
stateDiagram-v2
  [*] --> QUEUED: EventTransport -> EventRouter -> inbox
  QUEUED --> CLAIMED: Atomic Work Lease + fencing_token++
  CLAIMED --> PROVISIONING: Snapshot ExecutionProfile + Mint ShiftToken + acquire(SandboxSpec)
  PROVISIONING --> SYNCING: AgentRunner + git_sync.py clone/pull /repo via /v1/git/repo.git + stage Layer 1 (outside /repo) & /tmp/shift_prompt.md
  SYNCING --> EXECUTING: start_exec(acpx --ttl 2 --format json -s <scope> ..., cwd=/repo/agents/<id>) -> ExecHandle (Warm resume | Fresh on taint/rollover/consolidation)
  EXECUTING --> COMMITTING: Turn exits normally -> standard git push safety net if agents/<id>/ dirty on main (skip if NO_OP; pre-receive gate)
  EXECUTING --> INTERRUPTED: Interrupt & Redirect (acpx cancel; taint scope; keep Warm tree) | Pause / Retirement / Timeout (Revoke + kill + taint)
  PROVISIONING --> FAILED: Fail-closed provisioning_error / timeout (guaranteed finally settlement)
  SYNCING --> FAILED: Unrecoverable git_sync_error (guaranteed finally settlement)
  COMMITTING --> SETTLING: Boundary-parse ShiftReceipt + Revoke ShiftToken (finally) + cleanup /tmp/shift_prompt.md
  INTERRUPTED --> SETTLING: Mark scope tainted + Revoke ShiftToken (finally) + cleanup temp files
  FAILED --> SETTLING: Mark scope tainted + Revoke ShiftToken (finally)
  SETTLING --> COMPLETED: Persist scrubbed ShiftReceipt JSONL + flush usage_records (incl. peak_context_tokens) + evaluate context rollover + complete lease
  SETTLING --> QUEUED: Transient retry / Pause requeue (exponential backoff; dead_letter at attempt >= 5)
```

### 9.2 Failure, Fencing & Startup Reconciliation Matrix

| Failure / Threat Scenario | Owning Boundary | Normative Recovery Contract |
|---|---|---|
| Unauthorized read of `company.sqlite`, `SecretStore`, `AgentStateDir`, or host `/data/repo.git` | `SandboxRuntime` | Blocked at kernel/container filesystem boundary (`ENOENT`/`EACCES`). |
| Unauthorized write to `agents/<other>/**` or direct `main` push of shared files | Plane 1 Git Proxy (`pre-receive`) | Rejected fail-closed (`403`) inside Git quarantine with actionable stderr hint prior to local ref update or GitHub upstream push. |
| Unauthorized outbound network connection | `SandboxRuntime` | Blocked by default-deny L7 egress policy (strictly one allowlisted endpoint: Plane 1's `advertised_url` `:8000` `sandbox_proxy`). |
| Plane 2 attempt to reach `:8080` `admin_ingress` | Two-network Docker / K8s `NetworkPolicy` | Blocked at TCP/network layer (`sourdough_sandbox_internal` has zero route to `:8080`). |
| Memory, PID, or scratch disk exhaustion | `SandboxRuntime` | Terminated deterministically by kernel cgroups and bounded `tmpfs`. |
| Mid-shift `Pause`, retirement, or deadline expiration | `Operational Pause` + `ShiftTokenRegistry` + `ExecHandle` | Synchronous `ShiftToken` revocation (immediate HTTP `401`) followed by `ExecHandle.kill()` and `finally` scratch cleanup. |
| Control Plane crash & restart mid-shift | `Control Plane` + `SandboxRuntime` | (1) Empty in-memory `ShiftTokenRegistry` invalidates 100% of pre-crash tokens; (2) `startup_reconcile()` drains `reclaim_expired_shifts(reclaim_all_running=True)`, immediately reclaiming all pre-crash `running` shifts (including future leases and orphaned `shifts` rows), incrementing `fencing_token`, destroying affected agents' warm sandboxes, and applying per-item requeue vs. dead-lettering at `attempt_count >= MAX_INBOX_ATTEMPTS`; (3) `reconcile_instance(instance_id)` cleans leaked sandboxes and seeds idle tracking on surviving idle warm sandboxes strictly within this instance's scope. |
| Stale container or snapshot replaying old token | `ShiftTokenRegistry` + `ActionGateway` | Rejected immediately (`401` revoked/unknown token or `shift_fenced` obsolete `fencing_token`). |
| `acquire()` timeout or dropped gRPC channel | `OpenShellSandboxRuntime` | Idempotent `request_id` + deterministic sandbox name; retry inspects `get_session` prior to recreation and awaits `wait_deleted(expected_sandbox_id=...)` on replacement. |
| Restricted/untrusted shift audience | `SandboxSpec` | Configure `RepoMountSpec.access = "ro"` (blocking `git-receive-pack` with `403`) rather than applying userspace regex redaction. |

---

## 10. Falsifiable Qualification Matrix & Phased Delivery

Design conformance is proven only by objective execution evidence:

| Phase | Deliverable Scope | Mandatory Verification Oracle |
|---|---|---|
| **Phase 1A: Minimal Viable Control Plane & OCI Packaging** *(Zero Client UI edits)* | Hash-locked dependencies (`starlette`, `pydantic`, `httpx`, `uvicorn`, `sqlalchemy`, `alembic`, `croniter`, `structlog`, `opentelemetry-api`; extras `openshell`, `docker`, `github`, `mcp`, `postgres`, `nats`, `otel`); `foundation/contracts/*`, `foundation/config.py`, `foundation/scrubbing.py`, `foundation/telemetry.py`; one-command `deploy/` OCI & two-network Compose (`:8000`/`:8080`, restricted Docker socket proxy, opt-in `--profile postgres`, `--profile nats`, `--profile otel`; `agent-sandbox.Dockerfile` bundling `acpx` + ACP adapters & CLIs + `sd` CLI + stdlib `sourdough_client`); `SandboxRuntime` (`Port 1`, 7 methods), single-repo `RepoStore` (`Port 2`, `LocalGitRepoStore` default + `GitHubRepoStore` sharing Plane 1 bare cache & native `pre-receive` gate), `StateStore` (`Port 3` bounded-context Stores), `SecretStore` (`Port 4`), Dual-Listener Control Plane Proxy (`runtime/proxy/`: `:8000` `/v1/actions*` JSON HTTP + LLM Proxy with OAuth lock + single `/v1/git/repo.git/*` Proxy; `:8080` Admin API/SSE/Health), unified `AcpAdapter` (`acpx --ttl 2`, Layer 1 + 4 `SKILL.md` staging, 3-mode Steer, immutable provider identity), `AgentStateDir`, guardrailed `consolidation.py`, `Startup Reconciliation`, and AST import-boundary guard. | Deterministic offline CI suite (`$0` via `tests/fakes/` and `tests/contracts/`): verifies `REQ-CORE-01..04`, `REQ-SBX-01..05`, `REQ-REPO-01..06`, `REQ-GW-01..05`, `REQ-STATE-01..03`, `REQ-SEC-01..02`, `REQ-CFG-01..05`, `REQ-AGENT-01..04`, `REQ-AGT-01..10`, `REQ-API-01..09`, `REQ-EXE-01..06`, zero cross-layer import violations, shift recovery, and concurrent multi-instance isolation. |
| **Phase 1B: Full 19-Table Core Company OS** | Dynamic 3-table Policy Engine + `Permissions Boundary` (`company/access/`); `EventTransport` (`Port 5`: `SqlEventTransport` default, `NatsJetStreamTransport` opt-in) + `EventRouter` & `TimerScheduler`; 3-table domain-neutral Work-Centric Collaboration Layer (`company/collab/`); 25 workflow-consolidated Core actions + `ActionGateway` Tool-Repeat Guard (`thrashing_detected`) & fuzzy steering; strict DIP `external/` (`McpConnectorAdapter` with SHA-256 schema pinning, lean `HttpWebhookAdapter`) + `ConnectorService` (`connectors`, `connector_outbox` with `request_hash`, atomic resolve-and-pin SSRF `HttpClient`, OAuth 2.1, webhooks, cached Read-Through views, `untrusted_external` framing); Dual-Plane OpenTelemetry + append-only `audit_log` + durable `board_state`; 4-table Corporate General Ledger & `usage_records`; and Day-0 `templates/founding/` starter kit (`sourdough init` / `export`, `ceo` + `finance` SoD). | Offline `$0` CI passing all 6 Contract Suites + stateful `Hypothesis` property suites verifying `REQ-AUTH-01..05`, `REQ-EVT-01..06`, `REQ-COL-01..06`, `REQ-CON-01..06`, `REQ-CEXT-01..08`, `REQ-OBS-01..06`, and `REQ-FIN-01..06`. |
| **Phase 2: Live Isolated Canaries, Shared Collaboration & Async `evals/` MVE** | Multi-agent `work/<id>/<slug>` branch collaboration (`REQ-CO-01`), `company.publish` (Local Git review/merge & GitHub PR/CI), `company.status`, live canary runs, and lean black-box `evals/` MVE (`REQ-EVAL-01..06`: 3–5 binary scenarios + `evals/simulators/` + `report.json`, zero `src/sourdough/` imports, non-blocking async). | Co-located two-instance deployment via `deploy/docker-compose.yml` against real `OpenShell` and `Docker` daemons (proving host DB & `/data/repo.git` denial, cross-instance isolation, `403` sibling write denial, TCP denial to `:8080`, unauthorized L7 egress denial, cgroup enforcement, and non-interference on teardown) plus async `evals/` MVE `report.json` under `--max-cost-usd` cap. |
| **Phase 3: Optional Board Client UI** | Schema-driven `SettingsView` consuming `config.get`/`config.patch`, SSE live feed (`/v1/admin/events/stream`), read-only `/repo` Explorer (`company/` & `agents/`), Ledger P&L / Trial Balance / `usage_records`, and capability-driven Read-Through external connector widgets (`apps/client/src/connectors/`). | Frontend Vitest suite + live API contract tests confirming Data/Link state separation and CAS conflict handling. |
| **Phase 4: Cluster & Cloud IaC Packs** | Kubernetes Helm/manifests (`deploy/cloud/k8s/`) and Edge/Durable-Actor manifests (`deploy/cloud/edge/`). | Deployment qualification proving identical 5-port runtime, Dual-Listener Proxy, and stateless `external/` behavior with zero business-logic changes. |
