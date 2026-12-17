# Portable Harnesses, Sandbox Containment, LLM Proxy & MCP Tools

Sourdough never reimplements an agent harness (file editing loops, bash runners, context compaction, or sub-agent planners). Instead, Sourdough delegates inner agent execution—including native **`Sub-Agents`** and programmatic code execution—to pluggable harnesses behind **`WorkerPort`** while enforcing hard outer structural boundaries around compute, credentials, network egress, and publication.

---

## 1. Open `HarnessRegistry`, `HarnessDriver` & `WorkerPort` (`platform/harnesses/`)

Every `Run` executes via `WorkerPort` (`HarnessWorker` or `$0` `ScriptedWorker`), which resolves the agent's open `agents.harness` slug from **`HarnessRegistry`**—zero rigid 4-vendor SQLite `CHECK` constraints and zero vendor flags leaking into `company/`:

| Driver Slug | Runtime Protocol | Invocation & Options Contract |
|---|---|---|
| **`codex`** | `codex exec` | Ephemeral non-interactive JSONL execution with isolated `0700` `CODEX_HOME`, `TMPDIR=/tmp`, Worker Plane `/mcp` wiring, and allowlisted scalar `harness_options` overrides (reasoning effort, feature/code-mode flags—rejecting MCP, hook, and sandbox overrides). |
| **`claude`** | `claude -p` | Non-interactive `stream-json` execution with ephemeral `/mcp` config, scoped allowed Sourdough MCP tools (including `ext__*` when permitted), and declarative `harness_options`. |
| **`gemini`** | `gemini` | Headless JSON mode wired to ephemeral Sourdough `/mcp` config and server-enforced tool allowlist. |
| **`acp`** | Standard Agent Client Protocol (`agent-client-protocol` SDK) | Universal portable driver attaching any ACP-compliant external agent runtime via typed JSON-RPC 2.0 (`new_session` with HTTP `/mcp` wiring) with zero `company/` or schema changes. |
| **`scripted`** | Deterministic in-process driver | Executes deterministic workspace edits and live `/mcp` JSON-RPC calls at `$0` cost for CI contract suites and offline black-box evaluations. |

- **Pure Sandbox-Native `Sub-Agents`:** Any internal parallel sub-agents or programmatic code-mode execution launched by a `Harness` execute strictly inside the parent `Run`'s `Sandbox`. They inherit zero company secrets, the parent's ephemeral `/mcp` and `/llm-proxy` tokens, real-time budget enforcement, and `0ms` `Company Pause` automatically—with zero OS-level sub-agent orchestration code.
- **Lossless Raw Token Telemetry & Pricing (`genai-prices`):** Drivers and `LlmBudgetProxy` always persist observed `input_tokens`, `cached_input_tokens`, and `output_tokens` unconditionally alongside W3C `trace_id` and OpenTelemetry GenAI (`gen_ai.*`) attributes. Cost calculation uses the offline-bundled `genai-prices` library (`Decimal -> int` micro-units, zero hand-maintained rate JSON); when a model lacks a pricing entry, `runs.cost_basis = 'unpriced_tokens'` and `cost_micros = NULL` (preserving exact tokens without failing or faking `$0`); when a `Run` is killed before usage arrives, `cost_basis = 'unknown_killed'` and `cost_micros = NULL`.

---

## 2. Inverted `SandboxProvider -> SandboxProcess` Containment (`platform/sandbox/`)

`SandboxProvider` owns full process launch and path translation via **`spawn_worker(spec) -> SandboxProcess`** (`wait()`, async log streaming, `kill()`) and **`resolve_guest_paths(host_paths)`**—eliminating runtime-specific flags and `isinstance` checks from `company/` and `server.py` and restoring safe parallel `Runs` across container and host sandboxes:

| Dimension | Production OCI / MicroVM (`OciSandboxProvider`) | Local Dev OS Sandbox (`HostOsSandboxProvider`) | In-Container Non-Prod (`ContainerSandboxProvider`) |
|---|---|---|---|
| **Allowed in `ENV=production`?** | **Yes** (mandatory; startup fails closed if unavailable) | **No** (hard-rejected when `ENV=production`) | **No** (hard-rejected when `ENV=production`) |
| **Compute, Dual-Clone & Parallel Isolation** | Hardened OCI/MicroVM (`--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges`, non-root UID, CPU/RAM/PID caps; optional macOS `Apple container` per-container MicroVM adapter) mounting standalone per-`Run` clone(s) (`company` alone, or dual `repo` + `company` for `attached_git`) and ephemeral read-only MCP config under `/run/sourdough/`. Supports full parallel multi-partition `Runs`. | Mandatory OS sandbox (`sandbox-exec` on macOS, `bwrap --unshare-pid --unshare-ipc` on Linux) denying read+write to `<company_dir>` (`state.db`, `vault.key`, `vault.enc`, `host.token`, `company.git`, `staging/`) and host credential directories while exposing only the per-`Run` clone(s) and isolated harness home (fails closed—never falls back to unisolated host shell). | Distinct unprivileged `--worker-user` with per-`Run` isolated directory ownership/permissions, separate non-root check UID/GID, server-owned `0700`/`0600` `<company_dir>`, `dir_fd` + `O_NOFOLLOW` permission traversal, and company-scoped orphan reaping on startup recovery. |
| **Network Egress** | Internal-only container network (`--internal`, zero internet egress). Worker reaches **only** Worker Plane Listener (`/mcp` and `/llm-proxy/*`; `404` on `/api/v1/*`). Standing checks & prechecks always run `--network=none`. | Harness connects to `LlmBudgetProxy` (when configured) or local CLI login backend. Standing checks & prechecks run air-gapped (`deny network*` / `bwrap --unshare-net`). | Outer container network policy enforces egress; worker calls loopback Worker Plane Listener (`/mcp`, `/llm-proxy/*`). |
| **LLM Credentials & `0ms` Revocation** | **Zero API keys in worker.** `LlmBudgetProxy` validates ephemeral `llm_proxy_token`, pins `{provider}` and `model`, enforces exact inference-only endpoints, strips client auth, injects `scope='llm_provider'` secret server-side, meters real-time `cost_micros`, and severs streams in `0ms` on `Company Pause` or budget cap. | Uses `LlmBudgetProxy` whenever a `scope='llm_provider'` secret is registered; otherwise staged local CLI login credentials. Ephemeral `/mcp` and `/llm-proxy` tokens revoke in `0ms` on exit, crash, or pause. | Same as `HostOsSandboxProvider`; never forwards raw host API key environment variables into workers. |

---

## 3. Streamable HTTP Company OS MCP Surface (8 Tools · `POST /mcp`)

The Worker Plane Listener mounts `POST /mcp` (Streamable HTTP JSON-RPC 2.0). Every call validates `Authorization: Bearer <mcp_token>` against the active `Run` registry (revoked in `0ms` on exit, terminal/waiting/blocked transition, crash, or `Company Pause`), enforces mode-based tool visibility server-side, and rejects mutating calls unless `work.status = 'running'`:

| MCP Tool | Allowed Modes | Deterministic Server Behavior & Bounds |
|---|---|---|
| **`sourdough_submit`** | `execute` | Accepts `action: "complete" \| "checkpoint" \| "no_op"`, optional `workspace_slug`, `summary`, and `expected_update_seq`. Bounded by `policy.max_submit_attempts_per_run`. Clears via 3-Tier `Verification Gate`: `complete` verifies dirty workspace `Changesets` (or ledger receipt proof on 0-diff, rejecting `422 no_observable_effect`) and closes `done`; `checkpoint` lands a verified `Changeset` while keeping `Work` active; `no_op` enforces 0 dirty edits and closes `no_op`. |
| **`sourdough_wait`** | `execute` | Accepts mandatory `wake_at`, optional `(connector_slug, correlation_key, since_at)`, and optional `wait_for_work_ids`. Checks `external_signals` immediately for `Signal-Before-Wait` (returning `signal_already_arrived` without sleeping if matched), checkpoints dirty WIP to `refs/wip/<work_id>`, transitions `work -> waiting`, and terminates the `Run` cleanly (`$0` idle). |
| **`sourdough_work`** | `execute` | Unified Work Board primitive: `action="post"` posts an unclaimed `open` board entry (`agent_slug=None`) or targeted peer request (bounded by `peer_post_window` rate limit and `max_tree_cost_micros`, with `partition_key`, `claim_key`, `owned_paths`, acyclic `depends_on`, and `finding_refs`); `action="claim"` atomically claims an `open` entry (`WHERE status='open' AND agent_id IS NULL`, returning `409 already_claimed` on collision). |
| **`sourdough_external_call`** | `execute`, `isolated_research`, `audit` *(policy `read`-only)* | Routes through `OutboundGateway` using work-scoped `idempotency_key` and server-owned `operation_rules_json`. In `audit` mode, strictly permits policy-allowlisted `action_risk='read'` verification calls and hard-denies `external_write`/`financial`. |
| **`sourdough_record_finding`** | `execute`, `audit`, `isolated_research` | Persists a verbatim-evidence `Finding` on the Shared Evidence Board (`dedup_key`, optional `supersedes_finding_id`). In `audit` mode, requires `audited_changeset_id`, `outcome: approved \| changes_requested`, and non-empty verbatim `evidence.observations`—auto-converging pinned `Changesets` directly on `approved`. |
| **`sourdough_request_decision`** | `execute` | Opens a deduplicated voluntary `unresolvable_deadlock` `Proposal` (capped by `policy.max_pending_decision_proposals`), transitions `work -> blocked`, and closes the `Run`. |
| **`sourdough_trigger`** | `execute` | Registers or updates a `$0`-idle `Trigger` (`cron \| timer \| signal`) bounded by `policy.max_triggers_per_agent` and `policy.min_trigger_interval_seconds` (air-gapped `shell=False` prechecks require explicit policy permission). |
| **`sourdough_company_state`** | `execute`, `audit`, `isolated_research` | Strictly read-only snapshot: current `Work` updates (`latest_update_seq`), open Work Board, **Transactive Roster** (active peers, mandates, harnesses), open `Findings`, recent `Signals`, unreconciled `Actions`, and budget/quota headroom. |
| **`ext__<connector>__<tool>`** *(Mediating MCP Gateway)* | `execute`, `isolated_research`, `audit` *(policy `read`-only)* | Dynamically discovered via the official `mcp` Python SDK (`streamable_http_client` over our DNS-pinned SSRF `httpx` transport) from the calling agent's visible enabled `kind='mcp'` connectors (bounded timeout, max `256` tools / `256 KiB` schemas, description sanitization, `SecretScrubber`, `60s` cache). When `connectors.pinned_tools_sha256` is configured, any unapproved tool-definition hash mismatch fails closed and emits a `critical` `Finding`. Every `tools/call` routes through `OutboundGateway` under identical zero-secret, risk, idempotency, commons quota, and Query-First rules. |

---

## 4. Runtime Memory Injection & Portable `agentskills.io` `Skills`

- **Lazy `<= 2 KiB` Memory Index:** At `Run` start, the OS injects only a compact `<= 2 KiB` directory index listing `Company Memory` (`company:memory/company/`), this agent's own `Agent Memory` (`company:memory/agents/<slug>/`), and available `Skills` (`company:skills/`). Agents read individual Markdown files on demand using native harness file tools—avoiding context rot.
- **Portable `Skills` (`company:skills/<slug>/SKILL.md`):** Follows the `agentskills.io` open standard (`name` + `description` YAML frontmatter validated at `Verification Gate`). Built-in meta-skills (`skills/learning/SKILL.md`, `skills/verification/SKILL.md`) are protected paths; routine domain skills are subject to periodic ablation when underlying models upgrade.
- **Zero-Context-Loss Continuity:** Because durable state lives in SQLite (`work`, `changesets`, `findings`, `external_actions`, `external_signals`, `proposals`) and Git (`company.git` + attached `Workspaces` + `wip_ref`), any `Run` can terminate to `$0` and resume hours or days later on fresh `main`—even on a different `Harness` or model.
