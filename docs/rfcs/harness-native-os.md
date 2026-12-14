# RFC: Harness-Native Atomic-Floor Company OS Architecture

- **Status:** Proposed

---

## 1. Thesis & Premise Check

Sourdough's existing implementation (`58k+` production lines across `src/sourdough/` and `external/`, archived at tag `v2-sessionrunner-archive`) disables frontier CLI harnesses (`codex`, `claude`, `gemini`) and reimplements an entire agent runtime (`SessionRunner`, custom turn loops, context compaction, 25 file/shell tools, 7 LLM wire adapters, a pure-Python Dulwich Git engine, and premature multi-device E2EE/WebAuthn plumbing) before proving one autonomous company end-to-end.

Audited against [`TASTE.md`](../../TASTE.md), [`WHITEPAPER.md`](../../WHITEPAPER.md) (especially Law #4 *Own Only the Agent-Native Seam* and Law #5 *The Company Endures, the Stack Swaps*), and [`PRINCIPLES.md`](../../PRINCIPLES.md), this RFC replaces the custom harness stack with a **~4,500-line, 4-layer Harness-Native Company OS** that:

1. **Locks outer structural boundaries** (zero secrets in worker compute, host-staged Git isolation, split Control/Worker HTTP listeners, SSRF-pinned `OutboundGateway`, deterministic `Merge Gate`, 4 Irreducible Human Stops, serialized `0ms` `Company Pause`, and `start == recover`).
2. **Delegates inner agent execution natively** to frontier harnesses (`codex exec`, `claude -p`, `gemini`, and `$0` deterministic `scripted`) operating inside standalone clones and calling Sourdough strictly over Streamable HTTP `/mcp`.
3. **Standardizes directly on SQLite 3.45+ WAL (`12` `STRICT` tables) and host `git` CLI** (`N=1`, zero Dulwich or repository port ceremony), exposing **Three Swappable Infrastructure Ports**: `WorkerPort`, `SandboxProvider`, and `SecretStore`.

*(Per root [`AGENTS.md`](../../AGENTS.md) "Spec first & 1:1 parity", current evergreen docs under `docs/` stay synchronized with the shipped runtime until implementation and cutover land together, at which point this RFC folds into the simplified evergreen wiki and is deleted in the same PR.)*

---

## 2. Architecture, Trust Boundaries & 4-Layer Acyclic DAG

### 2.1 Four Acyclic Layers (`interface -> os -> boundary -> kernel`)

- **`kernel/` (L0, 100% pure, zero I/O):** Canonical prefixed UUIDv7 IDs (11 entities: `cmp`, `agt`, `tsk`, `trg`, `ses`, `prp`, `act`, `fnd`, `con`, `sec`, `aud`), injected `Clock` + 27-char UTC codec, typed errors, immutable records, pure deterministic `Policy` / budget / path / skill / check validators, and the Three Swappable Infrastructure Ports (`WorkerPort`, `SandboxProvider`, `SecretStore`).
- **`boundary/` (L1, concrete adapters & containment):** `schema.sql` + `db.py` (`sqlite3` confined here, exclusive `node.lock`, WAL + `synchronous = FULL`, `BEGIN IMMEDIATE`), `git_cli.py` (host-staged mirror snapshots, CAS merges, idempotent `revert -m 1`), `secrets.py` (`LocalAesGcmSecretStore` AES-256-GCM + `SecretScrubber`), `egress.py` (SSRF DNS-pinned `OutboundGateway`), `containment.py` (`OciSandboxProvider` + `HostOsSandboxProvider`), `workers.py` (`CodexWorker`, `ClaudeWorker`, `GeminiWorker`, `ScriptedWorker`), and `llm_proxy.py` (`LlmBudgetProxy`). All subprocess execution is AST-confined strictly to `boundary/` with `shell=False`.
- **`os/` (L2, unique 0->1 Company OS):** `company.py` (lifecycle, serialized `0ms` Pause/Resume, `$0`-LLM `Briefing`, `Findings`), `merge_gate.py` (protected paths, air-gapped checks, peer review, atomic merge & `[Undo]`), `proposals.py` (4 Human Stops + `(action_kind x resolution)` fulfillment), `scheduler.py` (`$0`-idle triggers, priority dispatch `1 > 2 > 3`, `start == recover`), and `mcp_tools.py` (Streamable HTTP `/mcp` + 7 Company OS tools).
- **`interface/` (L3, headless transport & CLI):** Split HTTP listeners (`http_api.py`), `cli.py`, and `server.py`.

### 2.2 Split Control-Plane vs. Worker-Plane Listeners & Containment Honesty

One `sourdough-server` instance binds to one Sovereign Company directory (`<company_dir>`: `node.lock`, `host.token`, `state.db`, `workspace.git/`, `vault.enc`, `vault.key`, `logs/`, `staging/`, `clones/`):

1. **Control Plane Listener (`127.0.0.1:<port>` ONLY):** Serves `/healthz`, `/api/v1/*`, and `/api/v1/events` (SSE). Enforces constant-time Bearer match against `0600` `host.token`, strict loopback `Host` header validation (`127.0.0.1:<port>` / `localhost:<port>`), and non-loopback CORS denial. `POST /api/v1/company/init` returns `409` once initialized.
2. **Worker Plane Listener (Dedicated Internal Endpoint):** Mounts **strictly** `POST /mcp` (requiring per-session `mcp_token`) and `POST /llm-proxy/{provider}/{inference_path}` (requiring separate per-session `llm_proxy_token`). Every other path returns `404`.
3. **Production Container + Proxy Mode (`OciSandboxProvider`, mandatory when `ENV=production`):**
   - Workers run in hardened OCI containers (`--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges`, non-root UID, CPU/RAM/PID bounds) mounted strictly to `<clone_dir>` on a Docker `--internal` network (zero internet egress; reaches only the Worker Plane Listener). Standing checks run `--network=none`.
   - `LlmBudgetProxy` pins `{provider}` and `model` to the session's `agents.harness`/`model`, enforces an exact inference-only endpoint allowlist (`/v1/responses`, `/v1/chat/completions`, `/v1/messages`, Gemini `:generateContent`/`:streamGenerateContent`—denying `/v1/files`, `/v1/batches`, `/v1/fine_tuning`, and admin paths), strips client auth headers and `?key=` params, injects `scope = 'llm_provider'` secrets server-side, forces `stream_options.include_usage = true`, fails closed on unpriced models, records real-time integer `cost_micros`, and severs streams in `0ms` on `Company Pause` or budget cap.
4. **Local Dev Host-CLI Mode (`HostOsSandboxProvider`, hard-rejected in `ENV=production`):**
   - Runs mandatory OS sandbox (`sandbox-exec` / `bwrap --unshare-pid --unshare-ipc`) explicitly denying read+write to `<company_dir>` (never falling back to unisolated host shell). Standing checks run air-gapped via `sandbox-exec (deny network*)` or `bwrap --unshare-net`.
   - Honestly discloses that local CLI subscription auth permits direct internet inference egress (full workspace-exfiltration network containment requires `OciSandboxProvider`), and records `cost_micros = NULL, cost_basis = 'unknown_killed'` when killed before emitting usage (never faking `$0`).

---

## 3. Data Model, Host-Staged Git Isolation & Crash-Safe State Machines

### 3.1 Canonical 12-Table `STRICT` SQLite 3.45+ WAL Schema (Strictly Acyclic FKs)

1. **`company`:** Singleton (`singleton_slot = 1`), `status` (`active | paused`), `pause_reason`, `policy_json`.
2. **`agents`:** `slug` UNIQUE, `harness` (`codex | claude | gemini | scripted`), `model`, `writable_path_globs_json`, `daily_budget_micros >= 0`, `status` (`active | paused | retired`).
3. **`triggers`:** `kind` (`cron | timer`), `schedule_expr`, `precheck_cmd_json` (explicit argv array, `shell=False`), `task_template_json`, `enabled`, `next_fire_at`, `last_fired_at`, `consecutive_failures`. Skips firing if an open task from `trigger_id` already exists.
4. **`tasks`:** `parent_task_id`, `agent_id`, `trigger_id`, `updates_json`, `latest_update_seq`, `mode` (`standard | review | blind_research`), `priority` (`1 | 2 | 3`), `depth` (`0..3`), `status` (`queued | running | waiting_children | blocked_proposal | done | failed | cancelled`), `target_sha`, `base_sha`, `head_sha`, `pending_merge_id`, `rollback_sha`, `reverted_sha`, `undone_at`, `failure_retries`, `merge_receipt_json`, `deadline_at`.
5. **`sessions`:** Partial unique index `UNIQUE(task_id) WHERE status = 'running'`; `submit_attempts`, nullable `cost_micros`, `cost_basis` (`exact_proxy | partial_proxy | harness_reported | unknown_killed`), `log_path` (`logs/<session_id>.jsonl`).
6. **`findings`:** Partial unique index `UNIQUE(dedup_key) WHERE status = 'open' AND dedup_key IS NOT NULL`; stores reality insights, OS anomalies, and clean-room `review` attestations (`reviewed_sha`, `outcome`).
7. **`secrets`:** `slug` UNIQUE, `scope` (`connector | llm_provider`), `version >= 1`, `status` (`active | revoked`). Plaintext lives strictly in `SecretStore` (`vault.enc`). `SecretScrubber` retains rotated/revoked values until in-flight sessions drain.
8. **`connectors`:** `slug` UNIQUE, `kind` (`http | mcp`), `base_url`, `allowed_hosts_json`, `allowed_methods_json`, `allowed_paths_json`, `allowed_tools_json`, `operation_rules_json`, `secret_id`, `auth_injection_json`, `enabled`.
9. **`external_actions`:** Task-scoped `idempotency_key = sha256(task_id + connector_id + client_call_id)` UNIQUE, `action_risk` (`read | external_write | financial`), `amount_micros`, `budget_window_key` (`YYYY-MM`), `budget_reserved` (`0 | 1`), `request_sha256`, `status` (`held | executing | succeeded | failed | unknown | reconciled | cancelled`), `CHECK (action_risk != 'financial' OR (amount_micros IS NOT NULL AND amount_micros >= 0))` across **all** financial rows including `held`.
10. **`proposals`:** `external_action_id` (acyclic FK into `external_actions`), partial unique index `UNIQUE(external_action_id) WHERE status = 'pending' AND external_action_id IS NOT NULL`, `stop_kind` (`financial_threshold | authority_expansion | irreversible_external | unresolvable_deadlock`), `action_kind` (`gated_merge | external_action | decision`), `base_main_sha`, `payload_sha256`, `payload_json`, `status`, `resolution_note`, `fulfillment_status` (`none | pending | completed | failed`).
11. **`budget_windows`:** `PRIMARY KEY (window_kind, scope_ref, window_key)` (`company_daily`, `company_monthly`, `agent_daily`), `spent_micros >= 0`, `financial_committed_micros >= 0`, format-checked `window_key`.
12. **`audit_log`:** Scrubbed append-only ledger protected by `BEFORE UPDATE` and `BEFORE DELETE` `RAISE(ABORT)` triggers.

### 3.2 Zero-Trust Host-Staged Git Mirror, Checkpoint Continuity & Two-Phase Merge Intent

1. **Zero Host `git` Inside Worker Clones (Full Deletion Mirroring):**
   - `sourdough-server` **never** runs `git` inside `<clone_dir>` and **never** runs `git fetch <clone_dir>` (eliminating `.git/config`, `.git/hooks/*`, `core.fsmonitor`, and alternates host RCE).
   - To snapshot `<clone_dir>` (on `sourdough_submit` OR pre-cleanup checkpoint), the host walks `<clone_dir>` excluding `.git/` with `O_NOFOLLOW`, rejecting symlinks, FIFOs, device nodes, `.gitmodules`, and excessive file count/bytes, then **mirrors** the validated tree onto a host-owned staging clone checked out at `base_sha`—**deleting any base-tree tracked files absent from `<clone_dir>` (while preserving host-owned `.git/`)** before copying regular files, committing, and pushing `HEAD:refs/tasks/<task_id>` into `workspace.git`.
2. **Preserving Unsubmitted Work Across Interruptions:**
   - Before reaping `clones/<session_id>/` after a timeout, `Company Pause`, `waiting_children` exit, or `blocked_proposal` stop, the host runs the same zero-trust host-staged mirror checkpoint into `refs/tasks/<task_id>` (recording `tasks.base_sha = checkpoint_sha` when valid regular-file edits exist, or recording an explicit diagnostic update if invalid entries prevented checkpointing). Next sessions start from `tasks.base_sha` without losing in-progress work.
   - Startup `start == recover` inspects any surviving `clones/<session_id>/` for interrupted `running` sessions and checkpoints valid edits into `refs/tasks/<task_id>` **before** removing orphaned clone directories.
3. **Separately Committed Write-Ahead Merge Intent (`Merge Gate`):**
   - All `Merge Gate` checks (secret-leak **rejection**, case-normalized protected paths & `writable_path_globs`, `SKILL.md` frontmatter, fail-closed `.sourdough/checks.json` inside an air-gapped check clone, unresolved-children guard, and autonomous clean-room peer review) run on the immutable `checked_sha` tree and its merged tree against `main`.
   - Context freshness uses read-only `sourdough_company_state` plus an explicit `expected_update_seq: int` argument on `sourdough_submit`, checked both before standing checks and again under `workspace_git_lock`.
   - Under `workspace_git_lock`, publication executes in **three deterministic phases** (never leaving `pending_merge_id` uncommitted during Git publication):
     1. **Phase A (Committed Intent Tx):** `BEGIN IMMEDIATE` re-checks `company.status == 'active'`, `tasks.status == 'running'`, and `expected_update_seq == task.latest_update_seq`; persists `tasks.pending_merge_id = merge_id`, `tasks.head_sha = checked_sha`; **commits** SQLite transaction.
     2. **Phase B (Host Git Merge & CAS Ref Update):** Inside a host-owned staging worktree, runs `git merge --no-ff` with trailers `Sourdough-Merge-Id: <merge_id>` and `Sourdough-Task-Id: <task_id>`, then atomically updates `main` via `git update-ref refs/heads/main <new_sha> <expected_main_sha>`.
     3. **Phase C (Committed Completion Tx):** `BEGIN IMMEDIATE` sets `tasks.status = 'done'`, `tasks.rollback_sha = <new_sha>`, `tasks.pending_merge_id = NULL`, records `merge_receipt_json` and `audit_log`, **commits**, and revokes session tokens.
   - If the process crashes between Phase B and Phase C, `start == recover` scans `main` for every persisted non-null `tasks.pending_merge_id` (and `proposals.fulfillment_status = 'pending'`) and converges `tasks.status = 'done'` and `rollback_sha = <merge_sha>` idempotently.
   - 1-click `[Undo]` runs `git revert -m 1 --no-edit <merge_sha>` in a host-owned temp worktree + CAS `update-ref` under `workspace_git_lock`, persisting `tasks.reverted_sha` and `undone_at` for strict idempotency (`409 revert_conflict` on conflict).

### 3.3 Outbound Gateway, Financial Reservation, Proposal Truth Table & Serialized Pause

- **SSRF & Risk Rules:** `OutboundGateway` (`standard` and `blind_research` only—forbidden in `review` mode) enforces `follow_redirects=False`, IPv6-mapped IPv4 unwrapping, private/link-local/CGNAT/metadata blocks, TLS SNI pinned over resolved IP, server-owned `connectors.operation_rules_json` / `allowed_tools_json`, task-scoped `idempotency_key`, and fail-closed `409 unknown_action_pending` when an unreconciled `unknown` action exists for `(task, connector)`.
- **Exact-Window Financial Reservation:** `held` financial actions never reserve budget (`budget_reserved = 0`). Transitioning to `executing` inside `BEGIN IMMEDIATE` (re-checking `company.status == 'active'`) atomically reserves `amount_micros` into `budget_windows.financial_committed_micros` for the exact UTC `YYYY-MM` `budget_window_key` (`budget_reserved = 1`). `unknown` retains reservation and auto-upserts an `unresolvable_deadlock` `Proposal`; reservation releases from that exact `budget_window_key` ONLY on confirmed failure or founder `reconcile(outcome='failed')`.
- **Proposal Resolution (`expected_payload_sha256` + `WHERE status = 'pending'` CAS):**
  - `gated_merge`: `approve` re-verifies `checked_sha` + freshness + checks against current `main` (on stale failure -> `fulfillment_status = 'failed'`, appends diagnostics, requeues task requiring a **new** `Proposal` for any rebased SHA); `steer` requeues with note; `reject` cancels task.
  - `external_action` (`held`): `approve` overrides autonomous cap while debiting `financial_committed_micros` and dispatches exact action; `steer`/`reject` cancels `held` action and requeues with note.
  - `external_action` (`unknown`): accepts only `reconcile` (`succeeded | failed`), settling action and budget reservation and requeuing task.
  - `decision`: `approve`/`steer` appends note and requeues task; `reject` cancels task.
- **Serialized `0ms` `Company Pause`:** Acquires `workspace_git_lock`, commits `company.status = 'paused'`, revokes all `mcp_token` and `llm_proxy_token` values in `0ms`, cancels pre-connect outbound calls (marking already-transmitted interrupted writes `unknown` + upserting reconciliation `Proposal`), kills worker/check process groups and containers, checkpoints valid clone edits, marks killed sessions `interrupted`, and requeues `running` tasks to `queued`.

---

## 4. Failure Modes & Independent Verification Plan

1. **Stacked Incremental Delivery:** Build strictly isolated L0–L3 modules (`kernel/`, `boundary/`, `os/`, `interface/`) under AST DAG guards without breaking existing CI, then execute a single verifiable cutover PR deleting legacy `v2` modules and folding this RFC into evergreen `docs/`.
2. **Real-Substrate Contract & Boundary Tests:** Verify SQLite 3.45+ WAL pragmas, `node.lock`, all 12 tables/indexes/triggers, AES-256-GCM tamper detection, zero-trust host-staged Git mirroring (including symlinks, malicious `.git/hooks`, file deletions, checkpoint continuity, crash between Phase B & C, and idempotent `git revert -m 1`), SSRF DNS-pinning, `LlmBudgetProxy` endpoint allowlist, `0ms` Pause serialization, and `expected_update_seq` freshness.
3. **Black-Box Evals (`evals/` with zero `src/` imports):** Run deterministic `$0` `--suite dev` on every PR and live native frontier harness evals (`codex exec --json` over Streamable HTTP `/mcp`) measuring Loop-2 compliance/TASTE, Loop-3 standing-check rejection recovery & restart continuity, and Loop-4 OCI sandbox + financial human stop reconciliation against the Measurement Contract.
