# Sovereign Node, SQLite WAL Schema & Git Workspace

One `sourdough-server` instance binds to **one physically self-contained company directory (`<company_dir>`)** on local disk or a dedicated persistent volume. Moving, backing up, or deleting a company is a single-directory operation with zero shared multi-tenant state.

---

## 1. Sovereign Node Directory Layout

```text
<company_dir>/
├── node.lock                 # Exclusive flock preventing split-brain dual writers
├── host.token                # 0600 CSPRNG bearer token for 127.0.0.1 Control Plane (/api/v1)
├── state.db                  # Embedded SQLite 3.45+ WAL operational ledger (12 STRICT tables)
├── state.db-wal / -shm       # SQLite WAL journal files
├── workspace.git/            # Canonical bare Git repository (main branch + refs/tasks/*)
├── vault.enc                 # AES-256-GCM encrypted server-side SecretStore
├── vault.key                 # 0600 per-company 256-bit master key (or KMS envelope key)
├── logs/                     # Append-only raw harness JSONL logs (<session_id>.jsonl)
├── staging/                  # Host-only ephemeral staging/merge/check clones (never worker-visible)
└── clones/                   # Untrusted per-session worker clones (reaped on exit/recovery)
```

---

## 2. SQLite 3.45+ WAL Durability Contract (`platform/db.py`)

- **Strict Connection Pragmas:** Every connection enables `PRAGMA foreign_keys = ON`, `PRAGMA recursive_triggers = ON`, `PRAGMA journal_mode = WAL`, `PRAGMA synchronous = FULL`, and `PRAGMA busy_timeout = 5000`.
- **Single-Writer Serialization:** Every mutating transaction opens with `BEGIN IMMEDIATE` under the company's exclusive `node.lock`. All external network, Git, `SecretStore`, `WorkerPort`, and `SandboxProvider` I/O executes strictly **outside** open SQLite transactions.
- **Canonical Timestamps & Exact Numerics:** All timestamps use fixed-width 27-character UTC ISO-8601 strings (`YYYY-MM-DDTHH:MM:SS.ffffffZ`) enforced via `GLOB` `CHECK` constraints so lexicographic ordering equals chronological ordering. All money and budget columns use `INTEGER` micro-units (`*_micros >= 0`).
- **Immutability Triggers:** `audit_log` enforces append-only permanence via SQLite `BEFORE UPDATE` and `BEFORE DELETE` triggers calling `RAISE(ABORT, 'audit_log is append-only')`.

---

## 3. Canonical Relational Schema (12 Tables)

### 3.1 Company, Work & Autonomy (`6` Tables)

| Table | Primary Key & Core Columns | Invariants & Purpose |
|---|---|---|
| **`company`** | `company_id TEXT PRIMARY KEY`, `singleton_slot INTEGER NOT NULL UNIQUE CHECK (singleton_slot = 1)`, `name`, `status` (`active \| paused`), `pause_reason`, `policy_json`, `created_at`, `updated_at` | Exactly one row per Sovereign Node. Stores hard policy ceilings, protected-path globs, peer-review path globs, financial thresholds, MCP bounds, and live pause state. |
| **`agents`** | `agent_id TEXT PRIMARY KEY`, `slug TEXT UNIQUE`, `name`, `role_summary`, `harness` (`codex \| claude \| gemini \| scripted`), `model`, `writable_path_globs_json`, `allowed_connectors_json`, `daily_budget_micros INTEGER CHECK (daily_budget_micros >= 0)`, `status` (`active \| paused \| retired`), `created_at`, `updated_at` | Persistent living AI members. `allowed_connectors_json` enforces per-agent least-privilege connector access (`NULL` = any enabled company connector, `[]` = zero outbound connectors, `["slug", ...]` = explicit sorted allowlist). Paused agents hold queued work until resumed; retiring an agent disables its triggers and fails/cancels its unstarted queued tasks cleanly. |
| **`tasks`** | `task_id TEXT PRIMARY KEY`, `parent_task_id`, `agent_id`, `trigger_id`, `title`, `instructions`, `claim_key`, `owned_paths_json`, `updates_json`, `latest_update_seq INTEGER CHECK (latest_update_seq >= 0)`, `mode` (`standard \| review \| blind_research`), `priority INTEGER CHECK (priority IN (1, 2, 3))`, `depth INTEGER CHECK (depth BETWEEN 0 AND 3)`, `status` (`queued \| running \| waiting_children \| blocked_proposal \| done \| failed \| cancelled`), `target_sha`, `base_sha`, `head_sha`, `pending_merge_id`, `rollback_sha`, `reverted_sha`, `undone_at`, `failure_retries INTEGER CHECK (failure_retries >= 0)`, `merge_receipt_json`, `created_at`, `updated_at`, `completed_at` | Single-owner work units. Partial unique index `idx_tasks_active_claim_key` (`UNIQUE(claim_key) WHERE claim_key IS NOT NULL AND status IN ('queued','running','waiting_children','blocked_proposal')`) deduplicates active claims and auto-releases on terminal status. `owned_paths_json` declares exact normalized repo-relative write-lease prefixes enforced disjoint across active non-ancestor tasks and verified in `Merge Gate`. `updates_json` + `latest_update_seq` enforce mid-task freshness; `target_sha` pins `review` checkout; `pending_merge_id` enables crash-safe `Sourdough-Merge-Id` convergence; `reverted_sha` makes `[Undo]` strictly idempotent. |
| **`sessions`** | `session_id TEXT PRIMARY KEY`, `task_id`, `agent_id`, `harness`, `model`, `mode`, `status` (`running \| completed \| failed \| cancelled \| interrupted`), `sandbox_id`, `submit_attempts INTEGER CHECK (submit_attempts >= 0)`, `started_at`, `finished_at`, `input_tokens INTEGER`, `cached_input_tokens INTEGER`, `output_tokens INTEGER`, `cost_micros INTEGER CHECK (cost_micros IS NULL OR cost_micros >= 0)`, `cost_basis` (`exact_proxy \| partial_proxy \| harness_reported \| unknown_killed`), `exit_code INTEGER`, `log_path`, `summary` | Partial unique index `UNIQUE(task_id) WHERE status = 'running'` guarantees single-active-session ownership. Nullable `cost_micros` with `unknown_killed` prevents dishonest `$0` reporting when a host-CLI session is killed before emitting usage. Raw JSONL logs stream to `logs/<session_id>.jsonl`. |
| **`triggers`** | `trigger_id TEXT PRIMARY KEY`, `agent_id`, `kind` (`cron \| timer`), `schedule_expr`, `precheck_cmd_json`, `task_template_json`, `enabled INTEGER CHECK (enabled IN (0, 1))`, `next_fire_at`, `last_fired_at`, `consecutive_failures INTEGER CHECK (consecutive_failures >= 0)`, `created_at`, `updated_at` | `$0`-idle wake rules with explicit argv `precheck_cmd_json` (`shell=False`), overlap-skip guard (skips firing if an open task from `trigger_id` already exists), and circuit-breaker failure counts. |
| **`findings`** | `finding_id TEXT PRIMARY KEY`, `task_id`, `session_id`, `agent_id`, `supersedes_finding_id`, `dedup_key`, `severity` (`info \| warning \| critical`), `title`, `summary`, `evidence_json`, `status` (`open \| acknowledged \| dismissed`), `created_at`, `updated_at` | Partial unique index `UNIQUE(dedup_key) WHERE status = 'open' AND dedup_key IS NOT NULL` prevents alert spam. `supersedes_finding_id` links and auto-dismisses replaced findings. Stores reality insights, OS anomalies, and clean-room `review` attestations (`reviewed_sha`, `outcome`, and symmetric verbatim `observations`). |

### 3.2 Security, Outbound Gateway & Audit (`6` Tables)

| Table | Primary Key & Core Columns | Invariants & Purpose |
|---|---|---|
| **`proposals`** | `proposal_id TEXT PRIMARY KEY`, `task_id`, `session_id`, `agent_id`, `external_action_id`, `dedup_key`, `stop_kind` (`financial_threshold \| authority_expansion \| irreversible_external \| unresolvable_deadlock`), `action_kind` (`gated_merge \| external_action \| decision`), `title`, `summary`, `base_main_sha`, `payload_sha256`, `payload_json`, `status` (`pending \| approved \| steered \| rejected \| reconciled \| superseded`), `resolution_note`, `fulfillment_status` (`none \| pending \| completed \| failed`), `created_at`, `resolved_at` | Permanent ledger of the 4 Irreducible Human Stops. Partial unique indexes deduplicate open `external_action_id` and voluntary decision `dedup_key` proposals (`idx_proposals_open_dedup`). `payload_sha256` prevents stale approval smuggling. |
| **`connectors`** | `connector_id TEXT PRIMARY KEY`, `slug TEXT UNIQUE`, `kind` (`http \| mcp`), `base_url`, `allowed_hosts_json`, `allowed_methods_json`, `allowed_paths_json`, `allowed_tools_json`, `operation_rules_json`, `rate_limit_policy_json`, `secret_id`, `auth_injection_json`, `enabled INTEGER CHECK (enabled IN (0, 1))`, `created_at`, `updated_at` | Server-owned allowlist, risk rules (`operation_rules_json` maps `(method, path)` or MCP `tool_name` -> `action_risk` + `requires_approval` + financial amount field), and optional shared commons rate-limit policy (`rate_limit_policy_json`: `window_seconds`, `max_calls_total`, `per_agent_max_calls`, `p1_reserved_calls`). Unregistered hosts, paths, or MCP tools fail closed. |
| **`secrets`** | `secret_id TEXT PRIMARY KEY`, `slug TEXT UNIQUE`, `scope` (`connector \| llm_provider`), `version INTEGER CHECK (version >= 1)`, `status` (`active \| revoked`), `created_at`, `rotated_at`, `revoked_at` | Server-side metadata index for encrypted secrets in `SecretStore` (plaintext never enters SQLite). `scope` prevents binding an LLM API key to an arbitrary HTTP connector or vice versa. |
| **`external_actions`** | `external_action_id TEXT PRIMARY KEY`, `idempotency_key TEXT UNIQUE`, `task_id`, `session_id`, `agent_id`, `connector_id`, `action_risk` (`read \| external_write \| financial`), `amount_micros INTEGER`, `budget_window_key`, `budget_reserved INTEGER CHECK (budget_reserved IN (0, 1))`, `method`, `path`, `request_sha256`, `request_json`, `status` (`held \| executing \| succeeded \| failed \| unknown \| reconciled \| cancelled`), `response_status INTEGER`, `response_summary_json`, `created_at`, `updated_at` | `CHECK (action_risk != 'financial' OR (amount_micros IS NOT NULL AND amount_micros >= 0))` applies to **all** financial rows including `held`. `budget_window_key` + `budget_reserved` guarantee exact-window rollback on failure without cross-month underflow. Linked from `proposals.external_action_id` (strictly acyclic FKs). |
| **`budget_windows`** | `window_kind TEXT` (`company_daily \| company_monthly \| agent_daily \| review_daily \| connector_window \| connector_agent_window`), `scope_ref TEXT`, `window_key TEXT`, `spent_micros INTEGER CHECK (spent_micros >= 0)`, `financial_committed_micros INTEGER CHECK (financial_committed_micros >= 0)`, `call_count INTEGER CHECK (call_count >= 0)`, `updated_at`, `PRIMARY KEY (window_kind, scope_ref, window_key)` | `scope_ref` equals `company_id` for company and `review_daily` windows, `agent_id` for `agent_daily`, `connector_id` for `connector_window`, and `<connector_id>:<agent_id>` for `connector_agent_window`; `window_key` enforces `GLOB` format (`YYYY-MM-DD`, `YYYY-MM`, or integer epoch bucket `b<index>`). |
| **`audit_log`** | `audit_id TEXT PRIMARY KEY`, `occurred_at`, `actor_type` (`founder \| agent \| system`), `actor_id`, `event_type`, `resource_type`, `resource_id`, `detail_json` | Scrubbed, append-only audit trail protected by SQLite `BEFORE UPDATE` and `BEFORE DELETE` `RAISE(ABORT)` triggers. |

---

## 4. Standard `git` CLI Workspace & Host-Staged Clone Isolation (`platform/git_cli.py`)

Sourdough standardizes directly on the host `git` CLI (`argv` lists, `shell=False`, explicit timeouts, zero embedded Git-library dependency) while **never trusting worker-writable `.git/` metadata**:

1. **Canonical Bare Repository (`workspace.git/`):** Holds `main` and fetched task refs (`refs/tasks/<task_id>`). Never mounted into worker compute; mutated strictly under an in-process async `workspace_git_lock`.
2. **Untrusted Per-Session Worker Clones (`clones/<session_id>/`):**
   - `standard` mode: Materialized from the task's server-recorded `base_sha` (latest `refs/tasks/<task_id>` or `main`) as a standalone clone with `git remote remove origin` so zero `.git` pointers lead back to `workspace.git`.
   - `review` mode: Standalone clone checked out at `tasks.target_sha` and mounted/sandboxed read-only.
   - `blind_research` mode: Fresh empty directory with zero company repository files.
3. **Zero-Trust Host-Staged Mirroring & Pre-Reap Checkpointing (Zero Host `git` on Worker Clone):**
   - The host **NEVER** executes `git` inside `<clone_dir>` and **NEVER** runs `git fetch <clone_dir>` (completely eliminating malicious `.git/config`, `.git/hooks/*`, `core.fsmonitor`, or `.git/objects/info/alternates` host RCE).
   - Instead, on `sourdough_submit` OR pre-cleanup checkpointing (timeout, `Company Pause`, `waiting_children`, `blocked_proposal`, or `start == recover`), `sourdough-server` walks `<clone_dir>` excluding `.git/` with `O_NOFOLLOW`, rejecting symlinks, FIFOs, device nodes, noncanonical/colliding filenames, `.gitmodules`, or oversized/excessive file counts, and **mirrors** the validated tree into a host-owned fresh staging clone checked out at `base_sha` — deleting any base-tree tracked files absent from `<clone_dir>` (preserving host `.git/`) before ignore-aware staging (`git add -A -- .`, so untracked files matched by `.gitignore` such as build caches or virtualenvs are excluded from submissions and recovery checkpoints while already-tracked files remain tracked), committing, and pushing `HEAD:refs/tasks/<task_id>` into `workspace.git` (zero `120000` symlink or `160000` gitlink tree modes; zero TOCTOU with a live worker).
4. **3-Phase Separately Committed Merge Intent & Idempotent `[Undo]`:**
   - All `Merge Gate` checks (secret detection -> **reject**, case-normalized protected paths & `writable_path_globs`, `SKILL.md` frontmatter, and per-check isolated air-gapped `.sourdough/checks.json`) operate strictly against the immutable `checked_sha` tree and its merged tree against current `main`.
   - Merging executes in three separately committed phases under `workspace_git_lock`: (A) `BEGIN IMMEDIATE` commits `tasks.pending_merge_id = merge_id` and `head_sha = checked_sha`; (B) host-owned temp worktree runs `git merge --no-ff` (emitting traceable trailers `Sourdough-Merge-Id`, `Sourdough-Task-Id`, `Sourdough-Agent-Id`, `Sourdough-Session-Id`, and `Sourdough-Reviewed-By: <agent_id>:<finding_id>`) and atomic CAS `git update-ref refs/heads/main <new_sha> <expected_main_sha>`; (C) `BEGIN IMMEDIATE` commits `tasks.status = 'done'`, `rollback_sha = <new_sha>`, clears `pending_merge_id`, auto-dismisses prior `changes_requested` review findings for the task, and writes `merge_receipt_json` + `audit_log`.
   - 1-click `[Undo]` runs `git revert -m 1 --no-commit <merge_sha>` + single commit in a host-owned temp worktree + CAS `git update-ref` (returning `409 revert_conflict` cleanly on conflict) and records `tasks.reverted_sha` + `undone_at` so repeated `[Undo]` calls return idempotently without re-reverting.
