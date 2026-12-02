# Agent Harness & Shift Execution Protocol

Document Class: **Normative Protocol Specification (v2)** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../../../SPEC.md) · [Architecture Overview](../../../architecture.md) · [Implementation Architecture](../../../engineering/implementation-architecture.md)

The **Agent Harness** (`AgentRunner` + thin CLI/HTTP adapters + `SandboxRuntime`) executes each claimed `Inbox` shift across an isolated Execution Plane while preserving Control Plane authority, monotonic generation fencing, zero-secret confinement, and durable settlement.

---

## 1. Separate-Plane Execution Model

Every shift MUST execute across an explicit network and process isolation boundary—regardless of whether the Control Plane and Execution Plane run on one workstation or across cluster nodes (`ADR-02`, `ADR-03`):

1. **Plane 1 — Control Plane (Trusted Authority):** Owns `StateStore`, `CompanyGateway`, `SecretStore`, `AgentStateDir`, `RuntimeConfig`, in-memory `ShiftTokenRegistry`, and `Unified ASGI Ingress` (`/v1/gateway/*`, `/mcp`, `/v1/llm/*`). Generates all authority-bearing fields (`instance_id`, `company_id`, `agent_id`, `run_id`, `fencing_token`, authorized capability catalog, and spend ceilings).
2. **Plane 3 — Execution Plane (Untrusted Sandbox via `SandboxRuntime`):** Executes the employee workload inside an isolated OCI container or microVM (`OpenShellSandboxRuntime` default, `DockerSandboxRuntime` OCI fallback, or qualified cloud sandbox) enforcing:
   - Read-only root filesystem, non-root UID/GID (`1000:1000`), dropped Linux capabilities, Landlock LSM / Seccomp BPF, and cgroup resource limits (`memory_mb`, `cpu_cores`, `pids_limit`, bounded `/tmp` `tmpfs`).
   - Zero Control Plane host filesystem mounts (host `company.sqlite`, `SecretStore`, `AgentStateDir`, and peer `/desk` repositories are inaccessible at the kernel boundary).
   - Zero raw vendor API keys or external connector credentials.
   - Default-deny L7 egress permitting exclusively the instance's `advertised_url` Ingress endpoint and authorized Git remote host.

If the configured `SandboxRuntime` backend is unavailable, the harness MUST **fail closed** (`REQ-SBX-01`) and MUST NOT execute an unisolated host process or silently switch backends.

---

## 2. Ten-Step Deterministic Shift Protocol

| Step | Owning Surface | Input -> Authoritative Output | Normative Failure & Boundary Invariant |
|---|---|---|---|
| **1. Claim Lease** | `CompanyDispatcher` (`inbox.py`) | Due `Inbox` event(s) -> atomic `'running'` + co-claimed `'batched'` rows bound to `(run_id, fencing_token, lease_expires_at_ns)`. | Enforces at most one `'running'` shift per `agent_id`; deduplicates by `(company_id, agent_id, event_id)`. |
| **2. Snapshot & Mint** | `Control Plane` (`config.py`, `tokens.py`, `repos/`) | Current `RuntimeConfig` + `CallerPrincipal` -> immutable shift config snapshot, 256-bit CSPRNG `ShiftToken` (stored as SHA-256 digest only), and short-lived scoped `RepoToken` (`<= 15m`). | Binds tokens strictly to `(instance_id, company_id, agent_id, run_id, fencing_token, expires_at_ns)` (`REQ-GW-03`). |
| **3. Acquire Sandbox** | `SandboxRuntime` | `SandboxSpec` (policy, limits, workspace, image) -> live `SandboxHandle`. | Validates `policy_sha`; awaits `wait_deleted(expected_sandbox_id=...)` before replacing divergent sandboxes (`REQ-SBX-03`). Fails closed when unavailable. |
| **4. Sync Repositories** | `SandboxRuntime` + `git_sync.py` | Remote `/desk` (and optional `/workspace`) + ephemeral `RepoToken` via env `GIT_CONFIG_*` -> clean working trees in Plane 3. | Zero token persistence in `.git/config` or `argv` (`REQ-REPO-03`); bootstraps empty repositories deterministically (`REQ-REPO-04`). |
| **5. Stage Inputs & SDK** | `AgentRunner` via `SandboxRuntime.write_file` | Projected `AGENTS.md`, `skills/**`, `/sdk/sourdough_client.py`, `/sdk/capabilities.pyi`, `/tmp/shift_prompt.md`. | Stages prompt input as a sandbox file rather than `stdin` streaming for full local-to-cloud sandbox parity (`REQ-SBX-02`). |
| **6. Execute Turn** | `Adapter` via `SandboxRuntime.start_exec` | Explicit-`argv`, `no-stdin` `ExecRequest(argv, cwd, env, timeout_seconds)` -> cancellable `ExecHandle`. | Prohibits implicit shell interpolation; `ExecHandle.kill()` MUST terminate the remote sandbox process group (`REQ-SBX-05`). |
| **7. Mediate Effects** | `Unified ASGI Ingress` -> `CompanyGateway` | Code Mode RPC (`/v1/gateway/{capabilities,describe,sdk,call}`), Streamable HTTP MCP (`/mcp`), or LLM Proxy (`/v1/llm/*`) authenticated by `Bearer ShiftToken`. | Enforces 5-stage admission: Auth/Fencing/Idempotency -> `Pause` -> Single-Grant RBAC -> Scrubbing/Budget -> ACID Core/Domain commit or Boundary A/B/C outbox. |
| **8. Sync Back** | `SandboxRuntime.sync_back` + `git_sync.py` | Plane 3 `/desk` changes -> Git commit (employee author identity) pushed to `RepoStore`. | Discards any agent edits to projected `AGENTS.md` / `skills/**` (`REQ-DESK-01`). On non-fast-forward conflict, aborts rebase, NEVER invokes `--force`, pushes to `conflict/{agent_id}/{run_id}`, and emits `desk:sync_conflict` (`REQ-REPO-05`). |
| **9. Revoke & Clean** | `ShiftTokenRegistry` + `SandboxRuntime` (`finally`) | Synchronous revocation of `ShiftToken` + removal of `/tmp/shift_prompt.md`. | Executes unconditionally in `finally`; also triggered synchronously on mid-shift `Pause`, retirement, or timeout prior to `ExecHandle.kill()`. |
| **10. Settle & Index** | `Control Plane` (`sessions.py`, `memory_index.py`, `ledger.py`, `inbox.py`) | Persist canonical JSONL session in `AgentStateDir`, update CQRS FTS5 `MemoryIndex` to committed `commit_sha`, post double-entry inference cost in `journal`, finalize/yield `inbox` lease. | Exit code `0` NEVER establishes domain completion; unresolved external effects remain tracked in `gateway_call` for domain reconciliation. |

---

## 3. Progressive Capability Discovery (Code Mode) & Streamable HTTP MCP

To maintain an O(1) baseline tool context footprint and prevent unbounded intermediate API payloads from saturating model context windows (`ADR-05`):

1. **CLI / Sandbox-Native Adapters (`codex_cli`, `gemini_cli`, compatible CLI agents):** Receive `/sdk/sourdough_client.py` (stdlib-only, reading strictly `SOURDOUGH_GATEWAY_URL` and `SOURDOUGH_SHIFT_TOKEN`) and `/sdk/capabilities.pyi`. Employees discover authorized capabilities on demand via `GET /v1/gateway/{capabilities,describe,sdk}` and execute loops, batching, and filtering in sandbox Python calling `POST /v1/gateway/call` (`REQ-GW-01`). Streamable HTTP MCP (`/mcp`, default 3-tool `codemode` exposure or opt-in `direct` exposure) is served on the same Ingress port.
2. **HTTP API Adapters (`CompanyProxyAdapter`):** Expose strictly three fixed tools when `codemode_enabled=true`: `gateway_search_actions`, `gateway_describe_action`, and `sandbox_execute_python`. Executed scripts run inside `SandboxRuntime` (`["python3", "-I", "/tmp/run_<call_id>.py"]`) with bounded returned stdout/stderr (`<= 16_384` bytes, head+tail truncation), while untruncated output persists strictly in Plane 1 `AgentStateDir/logs/<run_id>/` (`REQ-GW-02`).

---

## 4. Crash Recovery & Startup Reconciliation

Upon Control Plane restart following an abrupt failure (`SPEC.md §9.2`):

1. The in-memory `ShiftTokenRegistry` initializes empty, immediately invalidating 100% of pre-crash `ShiftToken`s (`HTTP 401`).
2. `reclaim_expired_runs()` increments `fencing_token` and transitions expired leases back to queued state.
3. `SandboxRuntime.reconcile_instance(instance_id)` enumerates exclusively sandboxes labeled with this instance's `sourdough.instance_id`, cancels orphaned executions from dead `run_id`s, deletes leaked ephemeral sandboxes, and preserves healthy persistent sandboxes for reuse without touching sibling instances.

---

## 5. Qualification Ladder

<a id="qualification-ladder-and-delivery-order"></a>

1. **Tier 1 — Offline Contract Conformance (`$0` CI via `tests/fakes/`):** Verifies all 8 `SandboxRuntime` methods, `no-stdin` `ExecRequest`, `RuntimeConfig` CAS/RFC 7396, Unified ASGI Ingress + `ShiftTokenRegistry` fencing, empty-repo bootstrap, headless conflict-branch preservation, fail-closed unavailable runtime, and concurrent multi-instance isolation.
2. **Tier 2 — Live Isolated Sandbox Canaries:** Deploys two co-located instances via `deploy/docker-compose.yml` against real `OpenShell` (default) and `Docker` (fallback) runtimes, verifying own `/desk` R/W, kernel denial of host `company.sqlite` / `SecretStore` / `AgentStateDir`, cross-instance & peer `/desk` denial, unauthorized L7 egress denial, cgroup PID/memory enforcement, and zero sibling impact upon teardown.
3. **Tier 3 — Live Model-Backed Continuity:** Executes an actual employee shift through Code Mode and remote GitHub `/desk` sync, exercises mid-shift `Pause` and Control Plane restart, and confirms zero duplicate external effects, zero stale-token acceptance, and clean continuation on the next shift.
