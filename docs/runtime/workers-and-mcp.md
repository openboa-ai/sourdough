# Native Harnesses, Containment, LLM Proxy & MCP Tools

Sourdough never reimplements an agent harness (file editing loops, bash runners, context compaction, or multi-turn tool planners). Instead, Sourdough delegates inner agent execution natively to frontier harnesses behind **`WorkerPort`** while enforcing hard outer structural boundaries around compute, credentials, network egress, and publication.

---

## 1. `WorkerPort` Adapters (`platform/workers.py`)

Every `Session` invokes one `WorkerPort` implementation inside its standalone clone (`clones/<session_id>/`) with a stripped environment containing zero company secrets and two distinct per-session CSPRNG ephemeral Bearer tokens (`SOURDOUGH_MCP_TOKEN` for `/mcp`; `SOURDOUGH_LLM_TOKEN` for `/llm-proxy/*` in BYOK mode—both revoked in `0ms` on session exit or `Company Pause`):

| Adapter | Underlying Runtime | Invocation Contract |
|---|---|---|
| **`SubprocessHarnessWorker` (`codex`)** | `codex exec` | `--ephemeral --ignore-user-config --ignore-rules --dangerously-bypass-approvals-and-sandbox --skip-git-repo-check --color never -C <clone_dir> --json` (relying strictly on Sourdough's outer OS/OCI `SandboxProvider` with a `0700` per-session ephemeral `CODEX_HOME` and `TMPDIR=/tmp`) wired to the Worker Plane Listener `/mcp` with explicit per-tool `-c mcp_servers.sourdough.tools.<name>.approval_mode="approve"`. Supports optional allowlisted scalar `-c` overrides (`codex_config_overrides`: reasoning/provider/feature flags only—rejecting MCP, hooks, and sandbox overrides) and `force_read_only=True` to mount `<clone_dir>` read-only regardless of `Task.mode`. |
| **`SubprocessHarnessWorker` (`claude`)** | `claude -p` | Non-interactive print mode (`--output-format stream-json --mcp-config <ephemeral_mcp_json>`) scoped to `<clone_dir>` with explicit allowed Sourdough MCP tools. |
| **`SubprocessHarnessWorker` (`gemini`)** | `gemini` | Headless JSON mode pointing at `<clone_dir>` and the ephemeral Sourdough MCP server config. |
| **`ScriptedWorker`** | Deterministic in-process driver | Executes deterministic scripted worktree edits and real `/mcp` JSON-RPC calls at `$0` cost for CI contract suites and offline black-box evals (`--suite dev`). |

All subprocesses use explicit `argv` lists (`shell=False`), isolated process groups (`start_new_session=True`), wall-clock timeouts, streaming JSONL capture into `logs/<session_id>.jsonl`, and immediate `SIGKILL` of the entire process group (or `docker kill`) on timeout or `Company Pause`.

---

## 2. Two Execution Containment Modes (Radically Honest Trust Boundaries)

Sourdough separates production containment from zero-API-key local developer convenience explicitly—never blurring or overclaiming what each mode guarantees:

| Dimension | Production Container + LLM Proxy Mode (`OciSandboxProvider`) | Local Dev Host-CLI Mode (`HostOsSandboxProvider`) |
|---|---|---|
| **Allowed in `ENV=production`?** | **Yes** (mandatory; startup fails closed if unavailable) | **No** (hard-rejected when `ENV=production`) |
| **Compute & Filesystem Isolation** | Hardened OCI container (`--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges`, non-root UID, CPU/RAM/PID caps) mounting `<clone_dir>` plus, when required by the harness (`claude`, `gemini`), a narrowly scoped read-only MCP config file under `/run/sourdough/` containing strictly the ephemeral per-session `mcp_token` (never company secrets or LLM API keys) | Mandatory OS sandbox (`sandbox-exec` on macOS, `bwrap --unshare-pid --unshare-ipc` on Linux) explicitly denying read+write to `<company_dir>` (`state.db`, `vault.key`, `vault.enc`, `host.token`, `workspace.git`, `staging/`) and host `$HOME` credential directories while exposing only `<clone_dir>`, an isolated per-session harness home (staging only CLI login credentials when no LLM proxy is configured), and ephemeral MCP config (fails closed if OS sandbox unavailable—never falls back to unisolated host shell) |
| **Network Egress** | Docker `--internal` network (zero default route, zero internet DNS/egress). Worker reaches **only** the dedicated **Worker Plane Listener** (`/mcp` and `/llm-proxy/*`; `404` on `/api/v1/*`). Standing checks always run `--network=none`. | Harness connects directly to its local CLI subscription backend (internet inference egress is permitted in Local Dev CLI mode; full workspace-exfiltration network containment requires `OciSandboxProvider`). Standing checks run air-gapped via `sandbox-exec (deny network*)` or `bwrap --unshare-net`. |
| **LLM Credentials & Metering** | **Zero API keys in worker.** Host `LlmBudgetProxy` validates `SOURDOUGH_LLM_TOKEN`, pins `{provider}` and `model` to the session's registered `agents.harness`/`model`, enforces an exact inference-only endpoint allowlist (`/v1/responses`, `/v1/chat/completions`, `/v1/messages`, Gemini `:generateContent`/`:streamGenerateContent`—denying `/v1/files`, `/v1/batches`, `/v1/fine_tuning`, and admin routes), strips any client auth headers or `?key=` params, injects the `scope='llm_provider'` secret server-side, forces `stream_options.include_usage = true`, fails closed on unpriced models, records real-time integer `cost_micros` (`exact_proxy` / `partial_proxy`), and severs streams in `0ms` on `Company Pause` or budget cap. | Local subscription auth handled by host CLI (staging only CLI login credentials when no LLM proxy is configured). For local dev/evaluation harnesses only (`for_oci=False`, `llm_proxy_url=None`), callers may explicitly opt into `SubprocessHarnessWorker(allow_host_api_keys=True, clear_auth_env_vars=...)` to forward active non-cleared host `OPENAI_API_KEY`/`CODEX_API_KEY`/`OPENAI_BASE_URL` into the sandboxed child—skipping host `auth.json` staging when an API key is forwarded and scrubbing forwarded key values from logs/summaries. Never enabled on `OciSandboxProvider` or when `LlmBudgetProxy` is active. Budget enforced via wall-clock session timeout + streaming/post-run JSONL shadow `cost_micros` (`cost_basis = harness_reported`, or `cost_micros = NULL, cost_basis = unknown_killed` if killed before emitting usage—never faking `$0`). |
| **Company Secrets (`SecretStore`)** | **Zero in worker** (strictly server-side in `OutboundGateway`) | **Zero in worker** (strictly server-side in `OutboundGateway`; `<company_dir>` unreadable via OS sandbox) |

---

## 3. Streamable HTTP Company OS MCP Surface (`/mcp`, `company/mcp_tools.py`)

The Worker Plane Listener mounts `POST /mcp` (Streamable HTTP JSON-RPC 2.0). Every call validates `Authorization: Bearer <mcp_token>` against the active session registry (revoked in `0ms` on session exit, terminal/blocked task transition, or `Company Pause`), enforces mode-based tool visibility server-side, and rejects any mutating tool with `409 task_not_running` unless `tasks.status == 'running'`:

| MCP Tool | Allowed Modes | Deterministic Server Behavior & Bounds |
|---|---|---|
| **`sourdough_submit`** | `standard` | Accepts strictly `summary: str` and `expected_update_seq: int`. Bounded by `policy.max_submit_attempts_per_session` (default `5`). Rejects if non-terminal child tasks exist (`unresolved_children`) or `expected_update_seq != task.latest_update_seq` (`stale_context`, returning missed updates). Stages clone via host-side `O_NOFOLLOW` walk (never running host `git` inside `<clone_dir>`), validates zero secret leaks, case-normalized protected paths & `writable_path_globs`, task `owned_paths` scope and foreign active non-ancestor lease disjointness (`owned_paths` / `owned_paths_conflict`), `SKILL.md` frontmatter, and air-gapped `.sourdough/checks.json`. Re-checks `expected_update_seq`, `owned_paths` / foreign leases, and `company.status == 'active'` under `workspace_git_lock` + `BEGIN IMMEDIATE` before merge or gating. Returns `{status: "rejected", checked_sha, failed_checks}` on failure, or closes session cleanly after merging / opening a `gated_merge` `Proposal` / spawning autonomous peer review. |
| **`sourdough_external_call`** | `standard`, `blind_research` *(forbidden in `review` mode)* | Routes through `OutboundGateway` using task-scoped `idempotency_key = sha256(task_id + connector_id + client_call_id)` and server-owned `connectors.operation_rules_json` / `allowed_tools_json`. High-risk or threshold calls create a `held` `external_action` + `Proposal`, transition task to `blocked_proposal`, and close the session cleanly without executing. |
| **`sourdough_request_decision`** | `standard`, `review`, `blind_research` | Creates an explicit `unresolvable_deadlock` `Proposal`, transitions the task to `blocked_proposal`, and closes the session cleanly. |
| **`sourdough_spawn_task`** | `standard` | Spawns a single-owner child `Task` (`standard \| review \| blind_research`) with optional `claim_key` (active partial `UNIQUE`) and `owned_paths` (non-ancestor disjoint write-lease prefixes), enforcing `child.depth = parent.depth + 1 <= 3`, `children_count < policy.max_children_per_task` (default `8`), and `child.priority >= parent.priority` (no priority escalation). Notifies the parent via `updates_json` on completion. |
| **`sourdough_record_finding`** | `standard`, `review`, `blind_research` | Persists an evidence-backed `Finding` (deduplicated on open `dedup_key`; carries `reviewed_sha` and `outcome: approved \| changes_requested` for clean-room `review` tasks). |
| **`sourdough_schedule_trigger`** | `standard` | Registers or updates a `$0`-idle `cron` or `timer` `Trigger` owned by the calling `Agent`, enforcing `policy.max_triggers_per_agent` (default `16`) and `policy.min_trigger_interval_seconds` (default `300`). Agent-scheduled triggers cannot set arbitrary shell `precheck_cmd_json` unless explicitly allowed by policy (and all pre-checks run air-gapped with `shell=False`). |
| **`sourdough_company_state`** | `standard`, `review`, `blind_research` | Strictly read-only (zero DB mutations): returns current task (`claim_key`, parsed `owned_paths`, `latest_update_seq`, `updates`), child tasks (including `claim_key` and parsed `owned_paths`), unreconciled `unknown` external actions, recent findings, and allowed connector slugs/rules. |

---

## 4. Native Git `Memory` & Portable `agentskills.io` `Skills`

- **Git-Native `Memory` (`memory/`):** Agents read, search, and update Markdown files under `memory/` directly inside their standalone clone using their harness's native tools—zero derived vector/FTS tables and 100% branch consistency.
- **Portable `Skills` (`skills/<name>/SKILL.md`):** Follows the `agentskills.io` open standard (`name` + `description` YAML frontmatter validated at `Merge Gate`). Routine domain skills evolve via normal tasks + 1-click `[Undo]`; the two built-in meta-skills (`skills/learning/SKILL.md` and `skills/verification/SKILL.md`) are protected paths requiring founder `Proposal` authorization.
- **Continuity:** When a session pauses, hits wall-clock limits, or blocks on a child task or proposal, durable work lives in Git (`refs/tasks/<task_id>`) and SQLite (`tasks`, `findings`, `proposals`), allowing the next session or peer agent to resume cleanly without the original model context.
