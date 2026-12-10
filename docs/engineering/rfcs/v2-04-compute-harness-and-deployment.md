# RFC v2-04: Hybrid Compute Plane, Open ACP Harness, Cache-Aware Router & Vendor-Neutral Deployment

- **Status:** Proposed
- **Target Delivery:** Milestone 2 (Compute, Relay & Router Core)
- **Depends On:** [v2-01](v2-01-platform-tenancy-and-repo-architecture.md), [v2-03](v2-03-identity-broker-projection-and-finance.md)
- **Owning Wiki Pages (on merge):** `docs/architecture/compute-and-harness.md`, `docs/reference/config-and-deployment.md`

---

## 1. Purpose & Design Principles

An autonomous company needs compute that starts fast, isolates untrusted execution safely, runs on either managed cloud infrastructure or the owner's own private machines without opening inbound firewall ports, and never locks the Control Plane to a single model family, agent runtime, or hosting provider.

Five principles govern Sourdough v2's execution and deployment architecture:

1. **Two-Axis Compute Abstraction (`ComputeTarget` × `IsolationDriver`):** Every execution target—whether a managed container pool, a cloud sandbox provider, or a customer's outbound-connected BYOM machine—implements one clean `ComputeTarget` port. Workload lifetime matches execution mode: standing **Workstreams** reuse warm hardened containers while finite **Mission Workers** run in clean-room ephemeral sandboxes destroyed on exit.
2. **Zero-Inbound-Port BYOM Relay (`sourdough compute connect`):** Customer workstations, VPC hosts, and GPU servers connect outbound-only over `wss://` with signed short-lived Job Leases, `15s` heartbeats, `45s` lease TTL revocation, graceful `Wind down`, and `0ms` hard revoke.
3. **Defense-in-Depth Host Isolation:** BYOM machines default to hardened Docker containers (`--cap-drop=ALL`, `no-new-privileges`, `pids-limit=256`, scrubbed env); when Docker is absent or native macOS/Linux toolchains are required, the runner wraps execution in an OS-native sandbox (`@anthropic-ai/sandbox-runtime` using macOS Seatbelt / Linux bubblewrap + egress domain allowlist + credential-path masking). Unisolated host execution is locked behind an Organization PostgreSQL Hard Control (`allow_unsafe_host_compute = false`).
4. **Session-Sticky Cache-Aware Routing:** Switching models mid-session destroys provider prompt caches and inflates inference cost by `2×+`. Model selection occurs **once at run start** based on role tier (`orchestrator`, `worker_standard`, `worker_light`, `validator_cross_family`) and daily budget utilization (`80%` cushion), holding sticky across the run while failing over safely on provider outage.
5. **Vendor-Neutral Stateless Core with Pluggable Deployment Adapters:** Core runs as a stateless FastAPI ASGI server over PostgreSQL anywhere (`sourdough dev` locally, VPS/Kubernetes, or a thin reference Cloudflare adapter under `deploy/cloudflare/`), never leaking vendor SDKs into `src/sourdough/`.

---

## 2. Two-Axis Compute Architecture

### 2.1 Axis 1 — `ComputeTarget` Port (`foundation/ports/compute.py`)
```python
class ComputeTarget(Protocol):
    async def acquire_workspace(self, spec: WorkspaceLeaseSpec) -> WorkspaceHandle: ...
    async def launch_run(self, handle: WorkspaceHandle, manifest: RunLaunchManifest) -> RunStream: ...
    async def steer_run(self, run_id: UUID, instruction: SteerMessage) -> None: ...
    async def terminate_run(self, run_id: UUID, *, reason: str) -> None: ...
    async def release_workspace(self, handle: WorkspaceHandle, *, mode: Literal["warm_return", "destroy"]) -> None: ...
```

| Implementation | Target Workload | Persistence Lifecycle | Deployment Context |
|---|---|---|---|
| **`DockerComputeTarget`** *(Day-1 Managed)* | Local dev, self-host, container hosts | **Workstreams:** warm hardened container pool per `(company_id, workstream_id)`<br>**Mission Workers / Automations:** clean-room ephemeral container destroyed on exit | `sourdough dev`, VPS, Docker host |
| **`ByomRelayComputeTarget`** *(Day-1 BYOM)* | Owner Mac/Linux, private VPC, GPU box, native toolchains | Managed by `sourdough compute connect` daemon over outbound `wss://`; supports both warm Workstream workspaces and ephemeral Mission runs | Works identically against local dev & cloud deployments |
| **`CloudSandboxTarget`** *(Pluggable Adapter)* | Serverless multi-tenant cloud deployment | Managed isolated Linux sandbox adapter (e.g., `deploy/cloudflare/` using `@cloudflare/sandbox@next`, or optional MicroVM adapters) | Production SaaS deployments (`deploy/`) |

### 2.2 Container Hardening Baseline (Managed & BYOM Docker)
Every Docker container launched by Sourdough enforces:
- `--cap-drop=ALL` (retaining only minimal file capabilities if explicitly required by image)
- `--security-opt=no-new-privileges:true`
- `--pids-limit=256` and explicit `--memory` / `--cpus` ceilings from `hard_controls_json`
- `--read-only` root filesystem with scoped writable mounts (`/workspace`, `/tmp` with `noexec,nosuid` on `/var/tmp`)
- **Zero raw secrets in container environment:** only `SOURDOUGH_PROXY_URL`, `SOURDOUGH_RUN_TOKEN`, `SOURDOUGH_COMPANY_SLUG`, and non-secret workspace metadata
- Restricted bridge/proxy network routing external calls exclusively through the Plane 1 proxy or configured allowlist

### 2.3 Axis 2 — BYOM Outbound-WSS Relay Protocol & `IsolationDriver`

#### Enrollment & Lifecycle
1. Owner/Operator generates a 10-minute single-use pairing token in `Company → Integrations & Compute` or via `sourdough compute token create --org <slug>`.
2. On the target machine, the user runs:
   ```sh
   sourdough compute connect --org <slug> --token <pairing-token> \
     --labels macos-arm64,xcode --role-hint "Native iOS & local integration builds"
   ```
3. The CLI exchanges the pairing token for a revocable node credential (`compute_node_id`, node secret), opens an outbound TLS WebSocket (`wss://<control-plane>/relay/v1/connect`), and never listens on any inbound network port.

#### Wire Protocol Framing (`/relay/v1/connect`)
| Direction | Frame Type | Contract |
|---|---|---|
| Node → CP | `node.hello` | `{node_id, capabilities, isolation_driver, labels, role_hint, max_concurrency}` |
| CP → Node | `job.offer` | `{run_id, lease_id, run_token, lease_ttl_s: 45, manifest, workspace_mode}` |
| Node → CP | `job.accept` / `job.reject` | Confirms lease acquisition or capacity decline |
| Node → CP | `job.heartbeat` | Sent every `15s` with `{run_id, lease_id, active_tool_badge, step_summary, cpu_pct, mem_mb}`; Control Plane renews lease TTL |
| Node → CP | `job.event` | Streaming normalized ACP events (`step_started`, `tool_badge_changed`, `artifact_emitted`, `trace_span`, `run_completed`, `run_failed`) |
| CP → Node | `job.steer` | Live mid-run human/orchestrator redirect message |
| CP → Node | `job.cancel` | Immediate `0ms` kill signal (`SIGTERM` → `5s` → `SIGKILL`) |
| CP → Node | `node.wind_down` | Drain active runs (`wind_down_minutes`, default `30`), accept zero new offers |

#### BYOM `IsolationDriver` Hierarchy
1. **`docker` *(Default when Docker daemon available)*:** Hardened container baseline (§2.2).
2. **`os_sandbox` *(Default when Docker absent or `--native` requested for macOS/Linux toolchains)*:** Wraps the ACP harness inside `@anthropic-ai/sandbox-runtime` (macOS `Seatbelt` / Linux `bubblewrap` + local HTTP/SOCKS egress domain allowlist), explicitly scrubbing host environment variables and denying reads on `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.kube`, and host credential stores.
3. **`host` *(Break-Glass Only)*:** Rejected fail-closed unless BOTH the operator passes `--isolation=host` AND PostgreSQL `companies.hard_controls_json.allow_unsafe_host_compute` is explicitly `true`.

---

## 3. Open ACP Agent Harness & Workspace Projection

Inside any acquired workspace (Managed Docker, BYOM, or Cloud Sandbox), Sourdough runs an **adapter-agnostic Agent Client Protocol (ACP)** harness wrapper:

1. **Deterministic Context Materialization at Run Start:**
   - Clones or updates target GitHub repo(s) onto a fresh working branch (`sourdough/<run-or-mission>-<slug>`) using the Plane 1 `GitHubAppTokenBroker`.
   - Projects read-only `COMPANY.md`, org/repo `AGENTS.md`, active `.agents/skills/*/SKILL.md`, and the **Frozen Snapshot `MEMORY.md` / `COMPANY_MEMORY.md`** into the workspace prefix (never mutated mid-run).
   - Projects authorized external capabilities via the three-way projection (`sd` CLI + Code Mode SDK, `/sourdough/tools/<connector>/` read-only tree, and Deferred MCP proxy endpoint).
2. **Pluggable ACP Adapters:** Any ACP-compatible runtime adapter plugs behind one contract (`launch`, `send_turn`, `steer`, `emit_events`, `shutdown`), allowing the organization to upgrade or swap agent harnesses without modifying Control Plane logic.
3. **Structured Live Telemetry:** Harness events normalize into compact `active_tool_badge` updates (`GitHub`, `Terminal`, `Test`, `Verify`, `Broker`, `Memory`, `Finance`) and human-readable step summaries streamed to `Live` and the Focus Drawer.

---

## 4. Hybrid LLM Keys & Cache-Aware Session-Sticky Model Router

### 4.1 Credential Model
- **Per-Company Encrypted BYOK *(Default)*:** Companies store encrypted API keys (Anthropic, OpenAI, Google, OpenRouter, or custom OpenAI/Anthropic-compatible endpoints) in Plane 1 `SecretStore`.
- **Optional Platform-Managed Provider Keys:** Hosted deployments may expose platform-managed inference keys gated by `BillingHook` quota enforcement so new organizations can complete 30-second onboarding before supplying BYOK keys.
- **Zero Raw LLM Keys in Compute:** Every inference request travels through `/llm/v1/*` authenticated by `run_token`, enforcing metering, prompt-cache preservation, stream-silence protection, and budget ceilings.

### 4.2 Session-Sticky Routing Rules
At run launch (never mid-session), `select_run_model_profile()` picks one profile and binds it sticky for the full run:

| Role Tier | Default Selection | `>= 80%` Daily Budget Cushion | Provider Outage Failover |
|---|---|---|---|
| `orchestrator` | Frontier reasoning profile | Same-provider standard profile | Alternate configured frontier provider |
| `worker_standard` | Balanced coding/tool profile | Same-provider lightweight profile | Alternate configured worker provider |
| `worker_light` | Fast lightweight profile (triage, dreaming, simple automations) | Stays lightweight | Alternate lightweight provider |
| `validator_cross_family` | **Different model family** from run/mission implementer | Same validator family lightweight profile | **Alternate provider from a DIFFERENT family than implementer (fails closed rather than collapsing onto implementer's family)** |

Every LLM response records `input_tokens`, `cached_input_tokens`, `output_tokens`, `cost_usd`, and `router_reason` into `usage_records`. Per-chunk SSE reads enforce `asyncio.timeout(180s)` (`SandboxProxyConfig.llm_stream_idle_timeout_seconds`, bounded `15s..600s`).

---

## 5. Vendor-Neutral Stateless Server & Pluggable Deployment Adapters

### 5.1 Stateless Control Plane Process (`sourdough-server`)
A single stateless FastAPI ASGI application serves five explicitly isolated route namespaces (separate auth dependencies and middleware per namespace):
- `/api/v1/*` — Human web & CLI API (Session cookie or Company API key)
- `/api/v1/companies/{company_id}/events` — Org-scoped SSE stream backed by `RelayTransport` (PostgreSQL `LISTEN/NOTIFY` locally, or edge WebSocket/DO bridge on cloud)
- `/webhooks/*` — HMAC-verified GitHub & external SaaS webhook ingress (enqueues into `sensory_events`)
- `/relay/v1/connect` — Outbound-WSS BYOM Compute Node relay
- `/broker/v1/*`, `/llm/v1/*`, `/git-broker/v1/*` — `run_token`-authenticated Compute Proxy plane

### 5.2 Local Development (`sourdough dev`)
`sourdough dev` provides a zero-friction, 1-command local development loop using `deploy/local/docker-compose.yml`:
1. Starts PostgreSQL 16 with RLS-enabled schemas and applies Alembic migrations automatically;
2. Launches `sourdough-server` (`uvicorn --reload`, `SOURDOUGH_DEV_AUTH=true` bound strictly to `127.0.0.1`);
3. Launches `apps/client` Vite dev server wired to the generated OpenAPI client;
4. Enables `DockerComputeTarget` + local `sourdough compute connect` testing against loopback.

### 5.3 Reference Cloudflare Deployment Adapter (`deploy/cloudflare/`)
Without introducing a single Cloudflare import into `src/sourdough/`, `deploy/cloudflare/` provides a production reference deployment adapter managed via the `cf` CLI:

| Sourdough Port / Artifact | Local Dev Implementation | Reference Cloudflare Adapter (`deploy/cloudflare/`) |
|---|---|---|
| `apps/client` static bundle | Vite dev server | **Workers Static Assets** |
| `sourdough-server` (FastAPI Docker image) | Local `uvicorn` | **Cloudflare Containers** (identical stateless container image) |
| `RelayTransport` (Org SSE + BYOM `wss://`) | Native FastAPI ASGI + PG `LISTEN/NOTIFY` | **Durable Objects (WebSocket Hibernation API)** — `$0` idle CPU across always-on orgs & BYOM daemons |
| `ComputeTarget` (Managed Cloud) | `DockerComputeTarget` | **`CloudflareSandboxTarget`** (`@cloudflare/sandbox@next` on Containers; zero secrets in sandbox env, outbound broker handlers) |
| `BlobStore` (Retained Artifacts / Exports) | Local filesystem / S3-compatible store | **Cloudflare R2** |
| Primary Database | Local PostgreSQL container | Managed PostgreSQL + optional **Cloudflare Hyperdrive** |

Any other hosting target (VPS, Kubernetes, or any managed container host) deploys the exact same `sourdough-server` image and PostgreSQL database without touching core code.

---

## 6. Acceptance Oracles (Milestone 2 Gate)

1. **Hardened Managed Docker Lifecycle:** Standing Workstream runs reuse a warm hardened container (`--cap-drop=ALL`, `no-new-privileges`, `pids-limit=256`, zero external env secrets), whereas Mission Worker runs receive a fresh clean-room container destroyed on completion.
2. **Outbound-WSS BYOM Relay:** `sourdough compute connect` establishes an outbound-only `wss://` connection with zero listening ports, processes a dispatched run while streaming `15s` heartbeats and `active_tool_badge` updates, drains cleanly on `Wind down`, and revokes `run_token` in `0ms` upon forced disconnect (`45s` lease TTL).
3. **OS Sandbox & Break-Glass Lock:** Running BYOM with `--isolation=host` fails closed unless PostgreSQL `allow_unsafe_host_compute=true`; `--isolation=os_sandbox` masks `~/.ssh` and enforces egress allowlist.
4. **Session-Sticky Routing & Cross-Family Preservation:** Multi-turn runs preserve one sticky model across all turns; crossing `80%` daily budget selects the same-family lightweight cushion at the next run start; simulating Validator provider outage never falls back to the Implementer's family.
5. **1-Command Local Dev & Portable Image:** `sourdough dev` boots PostgreSQL, FastAPI, and Vite cleanly; `src/sourdough/` has zero static imports from `deploy/` or `ee/`.
