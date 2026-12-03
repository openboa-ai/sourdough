# Agent Harness & Shift Execution Protocol

Document Class: **Normative Protocol Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../SPEC.md) · [Core OS Zero-Base Design](core-os-design.md) · [Agent Internal Architecture](agent-design.md) · [Agent Interface & Admin API](interface-design.md) · [Architecture Overview](../architecture.md) · [Implementation Architecture](implementation-architecture.md)

The **Agent Harness** (`AgentRunner` + `AgentAdapter` + `SandboxRuntime`) executes each claimed `Inbox` shift across an isolated Execution Plane while preserving Control Plane authority, monotonic generation fencing, zero-secret confinement, TCP-level proxy separation, unified ACP execution, clean 3-mode steering, standard `git` CLI ergonomics, and durable settlement (`ADR-03`..`ADR-05`, `ADR-16`..`ADR-25`).

---

## 1. Separate-Plane Execution Model

Every shift MUST execute across an explicit network and process isolation boundary—regardless of whether the Control Plane and Execution Plane run on one workstation or across cluster nodes (`ADR-02`, `ADR-03`, `ADR-16`):

1. **Plane 1 — Control Plane (Trusted Authority, `sourdough-server`):** Wires four mutually disjoint Tier 1 packages (`runtime/`, `agent/`, `company/`, `external/`) through `foundation/contracts/`, owning `StateStore` (20-table Core OS schema), `ActionGateway` (27 workflow actions + intra-shift Tool-Repeat Guard), `ConnectorService`, `AuditService`, `LedgerService`, `SecretStore` (`runtime/secrets/`), `EventTransport` (`runtime/events/`), `RepoStore` (`LocalGitRepoStore` `/data/repo.git` default or `GitHubRepoStore` sharing the same local bare mirror + native `pre-receive` gate), `AgentStateDir`, `RuntimeConfig`, Shift Orchestration, in-memory `ShiftTokenRegistry`, and the **Dual-Listener Control Plane Proxy** (`runtime/proxy/`):
   - **`:8000` `sandbox_proxy` (`sourdough_sandbox_internal` ONLY):** Serves strictly `ShiftToken`-authenticated Plane 2 routes: **Stateless JSON Actions** (`GET /v1/actions`, `GET /v1/actions/{action}`, `POST /v1/actions/call`), Per-Provider LLM Proxy (`/v1/llm/{provider}/*`), and Single-Repo Git Smart HTTP Proxy (`/v1/git/repo.git/*`).
   - **`:8080` `admin_ingress` (`sourdough_egress` / host ONLY):** Serves `/v1/admin/*` (including `POST /v1/admin/actions/call` and SSE `GET /v1/admin/events/stream`), `/v1/connectors/{name}/views/{view_id}`, `/v1/webhooks/{name}`, and `/healthz`—completely unreachable from Plane 2 at the TCP layer (`REQ-EXE-01`).
   Generates all authority-bearing fields (`instance_id`, `agent_id`, `shift_id`, `fencing_token`, authorized capability catalog) and mediates 100% of external LLM, connector, and Git traffic.
2. **Plane 2 — Execution Plane (Untrusted Isolated Sandbox via `SandboxRuntime`):** Executes the employee workload inside an isolated OCI container or microVM (`OpenShellSandboxRuntime` default, `DockerSandboxRuntime` OCI fallback via restricted socket proxy, or qualified cloud sandbox) enforcing:
   - Read-only root filesystem, non-root UID/GID (`1000:1000`), dropped Linux capabilities, Landlock LSM / Seccomp BPF, and cgroup resource limits (`memory_mb`, `cpu_cores`, `pids_limit`, bounded `/tmp` `tmpfs`).
   - Zero Control Plane host filesystem mounts (host `company.sqlite`, `SecretStore`, `AgentStateDir`, and `/data/repo.git` are inaccessible at the kernel boundary).
   - Zero raw vendor API keys, zero OAuth refresh tokens, zero external connector credentials, and **zero upstream Git tokens**.
   - Default-deny L7 egress permitting **strictly one endpoint**: Plane 1's `sandbox_proxy` `advertised_url` (`:8000`).

If the configured `SandboxRuntime` backend is unavailable, the harness MUST **fail closed** (`REQ-SBX-01`) and MUST NOT execute an unisolated host process or silently switch backends.

---

## 2. Ten-Step Deterministic Shift Protocol

| Step | Owning Surface | Input -> Authoritative Output | Normative Failure & Boundary Invariant |
|---|---|---|---|
| **1. Claim Lease** | `CompanyDispatcher` (`company/dispatcher.py` -> `SchedulerStore`) | Due `Inbox` event(s) -> atomic `'running'` + co-claimed `'batched'` rows bound to `(shift_id, fencing_token, lease_expires_at_ns)`. | Enforces at most one `'running'` shift per `agent_id` (`UNIQUE(agent_id) WHERE state = 'running'`); deduplicates by `(agent_id, event_id)`. |
| **2. Snapshot & Mint** | `Control Plane` (`foundation/config.py`, `runtime/proxy/tokens.py`) | Resolved `ExecutionProfile` + `Agent` -> immutable `execution_profile_snapshot_json` on `shifts` and 256-bit CSPRNG `ShiftToken` (SHA-256 digest only). | Single token binds strictly to `(instance_id, agent_id, shift_id, fencing_token, expires_at_ns)` covering `:8000` Actions, LLM, and `/v1/git/repo.git/*` (`REQ-GW-03`). `(adapter, provider)` is immutable on `agents` (`REQ-AGT-03`). |
| **3. Acquire Sandbox** | `AgentRunner` -> `SandboxRuntime` (`Port 1`) | `SandboxSpec` (policy, limits, workspace, digest-pinned image) -> live `SandboxHandle` (warm reuse or fresh acquire). | Validates `policy_sha`; awaits `wait_deleted(expected_sandbox_id=...)` before replacing divergent sandboxes (`REQ-SBX-03`). Fails closed when unavailable. |
| **4. Pull Single Repo** | `AgentRunner` + `git_sync.py` -> `SandboxRuntime.start_exec` -> `/v1/git/repo.git` | `/repo` cloned/pulled (`main`) via plain standard `git clone` / `git pull --ff-only` using `Bearer ShiftToken` via ephemeral env `GIT_CONFIG_*` -> clean working tree in Plane 2. | Zero upstream Git credentials and zero host repo mounts in Plane 2 (`REQ-REPO-01`, `REQ-REPO-03`); bootstraps empty repositories deterministically (`REQ-REPO-04`); Plane 1 serves concurrent fetches while serializing pushes under `repo_write_lock`. |
| **5. Stage Layer 1 & Shift Inputs** | `AgentRunner` + `AgentAdapter` via `SandboxRuntime.write_file` | Layer 1 read-only company rules, `agents.mission`, and 4 Layer 1 OS `SKILL.md` playbooks staged into the harness's global/system paths **outside `/repo`**; container-local CLI auto-memory disabled; ephemeral `/tmp/shift_prompt.md` staged (bounded to `32 KiB`, external webhook payloads wrapped with `trust: "untrusted_external"`); `SOURDOUGH_GATEWAY_URL` + `SOURDOUGH_SHIFT_TOKEN` passed via `ExecRequest.env` (zero MCP config files). | Keeps `/repo/agents/<id>/` 100% employee-owned (`REQ-AGT-01`), preserves KV-cache prefix stability (zero timestamps in Layer 1), prevents unbounded prompt inflation (`REQ-CEXT-05`, `REQ-CEXT-08`), and avoids `stdin` streaming (`REQ-SBX-02`). |
| **6. Execute Turn** | `AcpAdapter` (`acpx --ttl 0`) via `SandboxRuntime.start_exec` | Explicit-`argv`, `no-stdin` `ExecRequest` launching `acpx --ttl 0 --format json <agent> ...` with `cwd = /repo/agents/<id>` -> cancellable `ExecHandle` streaming NDJSON output. | Warm Sandbox resumes active session (`resume -> load -> fresh`); cold sandbox or post-Consolidation starts fresh (`sessions new`). `--ttl 0` exits the owner cleanly at Shift end (`REQ-AGT-04`, `REQ-AGT-05`). |
| **7. Mediate Effects, Git & Steer** | `:8000` `sandbox_proxy` -> `foundation/contracts/proxy.py` -> `ActionGateway` / `ConnectorService` / `LLMProxy` / `GitProxy` | Employees invoke `sd` CLI / `sourdough_client` (`/v1/actions*`), standard `git` CLI (`/v1/git/repo.git/*`), and LLM requests (`/v1/llm/{provider}/*`) authenticated by `Bearer ShiftToken`. | Enforces `Operational Pause`, `fencing_token`, 5-step Policy Engine, intra-shift Tool-Repeat Guard (`>= 3` identical consecutive calls -> `thrashing_detected`), Plane 1 single-writer OAuth refresh lock, and native `pre-receive` path/size gate (`agents/<id>/**`-only on `main`, `work/<id>/*` for shared changes, `agents/<other>/**` writes denied `403`, zero `--force`, instant `401` on `Pause`). |
| **8. Shift-End Safety Net** | `AgentRunner` + `git_sync.py` -> `SandboxRuntime.start_exec` -> `/v1/git/repo.git` | On clean completion ONLY if `HEAD` is on `main` and `agents/<id>/` has uncommitted edits (`git status != ""`): runs standard `git` commit, `git pull --rebase`, and `git push origin main` (passing Plane 1 `pre-receive` `200 lines / 16 KiB` & Consolidation `> 50%` anti-wipeout checks). | Leaves active `work/<id>/*` feature branches untouched. `NO_OP` clean trees produce zero commits (`REQ-AGT-09`). `Interrupt & Redirect` skips pushing partial edits, keeping the Warm Sandbox working tree intact for the immediate next Shift. On non-fast-forward conflict, aborts rebase, NEVER invokes `--force`, pushes to `conflict/<agent_id>/<shift_id>`, and emits `agent.sync_conflict` (`REQ-REPO-05`). |
| **9. Revoke & Clean** | `ShiftTokenRegistry` + `SandboxRuntime` (`finally`) | Synchronous revocation of `ShiftToken` + removal of `/tmp/shift_prompt.md`. | Executes unconditionally in `finally`; also triggered synchronously on mid-shift `Operational Pause`, retirement, or timeout prior to `ExecHandle.kill()`. |
| **10. Settle** | `CompanyDispatcher` (`SessionStore`, `LedgerStore`, `SchedulerStore`) | Persist normalized JSONL session via `SessionStore` (`AgentStateDir`), record `shifts` receipt (`repo_before_sha`, `repo_after_sha`) & `usage_records` summary (+ auto-post `expense:ai:api_usage` if `billing_mode == "api_usage"` and priced in `llm.rate_cards`), advance consolidation cursor post-push (if Consolidation Shift), complete/requeue `inbox` lease. | Exit code `0` NEVER establishes domain completion; unresolved external mutations remain tracked in `connector_outbox` for query-first `reconcile()`. |

---

## 3. Unified ACP Adapter (`acpx --ttl 0`), `sd` CLI / Native Code Mode & 3-Mode Steer

Phase 1 standardizes execution on **one unified `AcpAdapter`** (`src/sourdough/agent/adapters/acp.py`) driving ACP-compliant coding harnesses via `acpx --ttl 0` (`REQ-AGT-04`, `REQ-EXE-04`) with `cwd = /repo/agents/<id>`, zero Plane 2 MCP config, and pre-installed `sd` CLI + stdlib `sourdough_client` (`ADR-23`):

| Provider (`ExecutionProfile.provider`) | Underlying ACP Target (`acpx <agent>`) | Layer 1 Global/System Path *(Outside `/repo`)* | LLM Proxy Env *(Sentinel `ShiftToken`)* | Native Up-Tree Discovery *(from `cwd = /repo/agents/<id>`)* |
|---|---|---|---|---|
| **`openai_codex`** | `acpx codex` (`@agentclientprotocol/codex-acp`) | `~/.codex/AGENTS.md` + `~/.codex/skills/` | `OPENAI_BASE_URL` + `OPENAI_API_KEY` | `/repo/AGENTS.md` + `agents/<id>/AGENTS.md` & `.agents/skills/` |
| **`anthropic_claude`** | `acpx claude` (`@agentclientprotocol/claude-agent-acp`) | `--append-system-prompt-file /tmp/sourdough/system.md` + `~/.claude/skills/` | `ANTHROPIC_BASE_URL` + `ANTHROPIC_AUTH_TOKEN` | `/repo/AGENTS.md` + `agents/<id>/AGENTS.md` & `.agents/skills/` *(ephemeral `.git/info/exclude` symlink if needed)* |
| **`google_gemini`** | `acpx gemini` (`gemini --acp`) | `~/.gemini/GEMINI.md` + `~/.gemini/skills/` | `GOOGLE_GEMINI_BASE_URL` + `GEMINI_API_KEY` | `/repo/AGENTS.md` + `agents/<id>/AGENTS.md` (`context.fileName`) & `.agents/skills/` |

- **Unified `:8000` Action Path (`sd` CLI & `sourdough_client`, `ADR-23`):** Every `/v1/actions`, `/v1/actions/{action}`, and `/v1/actions/call` request authenticates statelessly via `Authorization: Bearer <ShiftToken>` (`SOURDOUGH_GATEWAY_URL`, `SOURDOUGH_SHIFT_TOKEN` env). Zero Plane 2 MCP schemas load into context; 4 Layer 1 `SKILL.md` playbooks (~320 index tokens) guide progressive discovery, while `sourdough_client` runs multi-call loops and exact micro-dollar reconciliation inside sandbox Python without context pollution.
- **3-Mode Operator Steer (`REQ-AGT-06`):**
  1. **`Follow-up` (Default):** Enqueues in `Inbox` (Board = `priority 0`); never interrupts the running Shift; runs immediately afterward via warm resume.
  2. **`Interrupt & Redirect` (Explicit Steer):** Issues cooperative `acpx <agent> cancel -s main` (`session/cancel`, fallback `SIGINT` -> `SIGTERM`), settles Shift as `interrupted` without pushing partial edits, and immediately runs the `priority = 0` steer Shift (`acpx` auto-recovers `resume -> load -> fresh`).
  3. **`Emergency Pause` (Kill Switch):** `0ms` `ShiftToken` revocation + `ExecHandle.kill()` + dispatch halt.
- **Memory Consolidation (`agent/consolidation.py`):** Scheduled `memory.consolidation_due` timers skip at `$0` when idle, run as a standard Fresh Shift on the employee's own `(adapter, provider)` staging redacted digests under `/tmp/consolidation_input/`, enforce the `200 lines / 16 KiB` cap and `> 50%` anti-wipeout branch guard (`consolidation-review/<agent_id>/<shift_id>`), and reset the warm session afterward (`REQ-AGT-08`, `REQ-EXE-05`).

---

## 4. Crash Recovery & Startup Reconciliation

Upon Control Plane restart following an abrupt failure (`SPEC.md §9.2`):

1. The in-memory `ShiftTokenRegistry` initializes empty, immediately invalidating 100% of pre-crash `ShiftToken`s (`HTTP 401`).
2. `reclaim_expired_shifts()` increments `fencing_token` and transitions expired `inbox` leases back to queued state.
3. Unreconciled `connector_outbox` rows in `dispatching`/`outcome_unknown` schedule query-first `ConnectorAdapter.reconcile(idempotency_key)` before any retry (and any linked `pending` `ledger_transactions` MUST NOT auto-void while `outcome_unknown`).
4. `SandboxRuntime.reconcile_instance(instance_id)` enumerates exclusively sandboxes labeled with this instance's `sourdough.instance_id`, cancels orphaned executions from dead `shift_id`s, deletes leaked ephemeral sandboxes, and preserves healthy persistent sandboxes for reuse without touching sibling instances.

---

## 5. Qualification Ladder

1. **Tier 1 — Offline Contract Conformance (`$0` CI via `tests/fakes/` & `tests/contracts/`):** Verifies all 5 Pluggable Ports, `ConnectorAdapter` DIP & SSRF-enforcing `HttpClient`, Dual-Listener `:8000`/`:8080` separation, `:8000 /v1/actions*` + `sd` CLI / `sourdough_client`, native `pre-receive` path gate (`agents/<id>/**` on `main`, `403` on shared/`agents/<other>/**`), `AcpAdapter` (`--ttl 0`, Layer 1 + 4 `SKILL.md` staging, 3-mode Steer, immutable DB provider identity), `Tool-Repeat Guard`, Consolidation idle-skip & anti-wipeout guard, `no-stdin` `ExecRequest`, `RuntimeConfig` CAS/RFC 7396, `ShiftTokenRegistry` fencing, empty-repo bootstrap, headless conflict-branch preservation, fail-closed unavailable runtime, and concurrent multi-instance isolation.
2. **Tier 2 — Live Isolated Sandbox Canaries:** Deploys two co-located instances via `deploy/docker-compose.yml` against real `OpenShell` (default) and `Docker` (hardened socket proxy fallback) runtimes, verifying own `/repo/agents/<id>/` R/W, kernel denial of host `company.sqlite` / `SecretStore` / `AgentStateDir` / `/data/repo.git`, `403` denial of sibling `agents/<other>/**` writes and shared `main` pushes, TCP denial from Plane 2 to `:8080` `admin_ingress`, unauthorized L7 egress denial, cgroup PID/memory enforcement, and zero sibling impact upon teardown.
3. **Tier 3 — Live Model-Backed Continuity:** Executes actual employee shifts via `acpx --ttl 0` across `codex`/`claude`/`gemini`, `sd` CLI / `sourdough_client`, and single-repo `git` sync (`LocalGitRepoStore` & `GitHubRepoStore`), exercises `Interrupt & Redirect` Steer, mid-shift `Operational Pause`, and Control Plane restart, and confirms zero duplicate external effects, zero stale-token acceptance, accurate `usage_records` recording, and clean continuation on the next shift.
