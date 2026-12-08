# RFC 01: Core Hardening, Runtime Durability & Clean-Slate Cohesive Refactor

- **Status:** Proposed
- **Target Schema Impact:** Additive columns only (`agents.budget_override_json`, `connectors.stream_cursor`, `connectors.stream_cursor_updated_at_ns`) — **0 new Core tables** (remains 19 tables).
- **Owning Wiki Pages (on merge):** `platform/custody-and-state.md`, `platform/agent-harness.md`, `capabilities/economics-and-budgets.md`, `security/governance-and-policy.md`, `engineering/package-topology.md`, `engineering/standards.md`.

---

## 1. Purpose & Problem Statement

Auditing the current Control Plane uncovered seven concrete correctness/durability defects plus accumulated module fragmentation and historical naming artifacts that make the codebase harder to reason about and evolve:

1. **Silent `no_op` Misclassification:** `_ShiftActionRecorder.record()` drops actions past `MAX_TRACED_ACTIONS_PER_SHIFT = 128` before `build_shift_receipt()` computes `mutating_count` and `no_op`, allowing a shift whose first mutating call is #129+ to be misclassified as `no_op = True`.
2. **IAM Partial-Eval Scope Leak:** `can_action_possibly_be_allowed()` ignores `allow_live_connectors`, `env`, `binding.resource_scope`, `stmt.resource_pattern`, and `condition_json`, leaking unauthorized and `live` connector tools into `/v1/actions`, `sd describe`, `connector.list`, and Layer 1 prompts.
3. **Hot-Path Disk & SQL Overhead + Config Split-Brain:** `ConfigManager` re-reads `config.json`, validates twice, SHA-256 hashes, and rebuilds `model_json_schema()` on every LLM turn and 250ms tick; `CompanyBudgetGuard` executes SQL `SUM()` per turn and mutates `config.json` for transient `agent_overrides`.
4. **Volatile RAM State Across Restarts:** `ContextVM` stores `_tainted`/`_rollover_pending`/`_closed_work_scopes` in RAM (rehydrating only 25 JSONL rows), `work_board_ops.py` fails to set `completed_at_ns` on `cancelled`, `ConnectorStreamManager._cursors` and `ConnectorOAuthService._oauth_states` vanish on restart, and `connector_outbox.next_reconcile_at_ns` has zero background polling.
5. **Port 2 `GitHubRepoStore` Divergence:** `publish_change(mode="merge")` merges only into the local bare mirror without pushing upstream to GitHub, `write_file()` fails unconditionally, and the heavy `githubkit` optional extra is imported solely for one PR creation call.
6. **Dead Dependencies & Unimplemented Enum:** Unused `mcp` extra, redundant `docker` SDK extra alongside `HttpDockerClient`, and unimplemented `events.transport = "cloudflare"` enum remain in `pyproject.toml` / `config.py`.
7. **Historical Naming & Arbitrary Line-Cap Fragmentation:** Milestone-named wiring helpers (`server_wiring.py:266, 282`, 17 milestone-named test files), 110 embedded historical requirement/ADR tags (two leaking into live agent prompts in `agent/state_dir.py`), 13 forced `*_ops`/`*_inputs`/`*_rows` shard files, and 11 post-construction `set_*` mutation hooks erode module cohesion.

---

## 2. Target Architectural Contracts

### 2.1 Permanent Shift Action Counters & `CoverageAccumulator`
- `_ShiftActionRecorder` MUST maintain permanent shift-wide counters (`total_actions`, `mutating_actions`, `denied_actions`, `omitted_actions`) independent of the bounded 128-entry action trace ring buffer. `ShiftReceipt.no_op` MUST derive strictly from `mutating_actions == 0`.
- Introduce `foundation/coverage.py` (`CoverageStatus = Literal["complete", "partial", "unknown"]`, `CoverageAccumulator` with precedence `unknown > partial > complete` and `0` observations finalizing to `"unknown"`) and `BoundedList[T](items, omitted_count)`.
- Propagate `BoundedList` in `wake_context.py` (emitting explicit `(+N omitted)` counts) and `CoverageAccumulator` in `company/scorecard.py` so query caps never masquerade as complete counts.

### 2.2 Resource- & Context-Aware IAM Partial Evaluation
- Upgrade `can_action_possibly_be_allowed()` to accept `ActionCandidate(action: str, resource: str | None = None, context: Mapping[str, Any] = {})` plus `allow_live_connectors: bool`.
- Enforce `company_denied_actions`, `allow_live_connectors` (`env == "live"`), `resource_matches(binding.resource_scope, resource)`, `resource_matches(stmt.resource_pattern, resource)`, and known ABAC `condition_json` keys uniformly across `/v1/actions`, `sd describe`, `connector.list`, and Layer 1 prompt rendering.

### 2.3 Zero-I/O `ConfigManager`, O(1) Daily Budgets & Durable `ContextVM`
- **`ConfigManager` (`foundation/config.py`):** Cache `(mtime_ns, size, authored_dict, base_hash, effective_config)` invalidated by `stat()` or `patch()`, compute `RuntimeConfig.model_json_schema()` once at module load, and expose `current_config()`.
- **O(1) Daily Budgets & Atomic SQLite Overrides (`company/budgets.py`):** Seed per-agent UTC-day `(usd_minor, tokens)` once at boot/midnight from `LedgerStore`, increment atomically on usage flush plus in-flight RAM counters (zero per-turn SQL `SUM()`). Persist per-agent overrides in `agents.budget_override_json` inside the same write `UnitOfWork` as `agent.update`. Retain `BudgetConfig.agent_overrides` as a deprecated migration-only field imported once idempotently at startup so existing strict `config.json` files never fail boot.
- **Durable Per-Agent `ContextVM`:** Persist scope state atomically in `<data_dir>/state/agents/<agent_id>/scope_state.json`. Set `work_items.completed_at_ns` on transitions into **both** `done` and `cancelled`. Trigger per-agent scope reset whenever `work.completed_at_ns is not None and work.completed_at_ns > entry.last_reset_at_ns` (handling restarts, `cancelled`, `reopened`, and independent assignee/reviewer resets).

### 2.4 Active Outbox Reconciler, Durable Cursors & `0o600` OAuth PKCE Store
- Extend `SqlConnectorStore.update_outbox_state()` with `next_reconcile_at_ns` + `increment_attempt` and add `list_due_outbox_reconciles(now_ns, limit=20)`. Run a 15-second periodic reconciler in `ControlPlaneOrchestrator` with exponential backoff (`15s -> 30s -> 60s -> 120s -> 300s -> 600s`, max 12 attempts; on exhaustion or `ReconcileUnsupported`, clear schedule and raise a durable alert).
- Persist SSE cursors in `connectors.{stream_cursor, stream_cursor_updated_at_ns}` (flushed every 2s or 10 events + clean shutdown).
- Persist OAuth 2.1 PKCE pending flows as `0o600` files under `<data_dir>/state/oauth_pkce/<sha256(state)>.json` (`O_NOFOLLOW`, atomic `mkstemp` + `fsync` + `os.replace`, atomic `unlink` consume, bounded `<= 64`, 600s TTL sweep). Excluded from SQLite, `SecretStore`, and `export.py`.

### 2.5 Simplified `httpx` `GitHubRepoStore` & Dependency Pruning
- **Drop `githubkit` extra:** Implement `GitHubRepoStore` (`runtime/repos/github.py`) directly over core `httpx` (~60 LOC for PR create/merge + Contents API), fixing `publish_change(mode="merge")` to push merged `default_branch` upstream via `resolve_upstream_auth()` and implementing Board `write_file()` parity.
- **Prune Dead Extras & Enums:** Delete unused `mcp` and redundant `docker` SDK extras from `pyproject.toml`; standardize `runtime/sandbox/docker.py` exclusively on `HttpDockerClient` over restricted `socket_proxy_url` (never `/var/run/docker.sock`); remove unimplemented `"cloudflare"` from `EventsConfig.transport`.
- **Internal Consolidation (No New External Deps):** Extract shared `OAuthTokenEnvelope` + `SingleFlightRefresher` into `foundation/oauth.py` (do NOT add `authlib`) and ~25-line stdlib `BoundedLru[K, V]` into `foundation/lru.py` (do NOT add `cachetools`, which breaks `stale-while-error` in `view_cache.py`).

### 2.6 Clean-Slate Module Consolidation & Naming Canon
- Calibrate `tests/unit/test_architecture.py` size guardrails to cohesion-preserving review ceilings (`~700` LOC standard / `~450` LOC adapter, `ruff` `max-args=8`, `max-branches=12`, `max-statements=50`) while adding semantic AST guards:
  1. Ban `time.time()` / `datetime.now()` deadline arithmetic outside `Clock`;
  2. Ban `.limit(...)` in intelligence/scorecard modules without `CoverageAccumulator`;
  3. Ban default `completeness=True` patterns;
  4. Verify zero leaked test temp directories;
  5. Expand domain-neutrality token guard across `docs/`, `tests/`, and `evals/` (neutralizing all residual vertical-domain test fixtures).
- Consolidate fragmented shards into cohesive bounded-context packages:
  - `company/collab/` (9 files) -> **`company/work/`** (4 files: `models.py`, `service.py`, `publish_gate.py`, `validation.py`)
  - `company/admin/` (10 files) -> **`company/admin/`** (4 files: `bootstrap.py`, `overview.py`, `ops.py`, `handler.py`)
  - `company/dispatcher*` + `context_vm` + `wake_context` -> **`company/dispatch/`** (2 files: `dispatcher.py`, `context_vm.py`)
  - `company/access/` + `agents` + `pause` + `audit` -> **`company/governance/`** (4 files: `policy.py`, `agents.py`, `pause.py`, `audit.py`)
  - `server.py` + `server_wiring.py` -> **`server.py` + `composition.py`** (staged immutable builders, zero post-construction `set_*` mutation hooks, zero milestone names).
- Strip all embedded `ADR-*` / `REQ-*` tags from runtime prompts and source code; rename all 17 historical milestone test files by subsystem (`test_policy_engine.py`, `test_work_lifecycle_flow.py`, `test_connector_governance.py`, etc.).

---

## 3. Acceptance Oracles

1. **Boundary Regression Tests:** Shift with 128 read-only actions + 129th mutating action yields `no_op == False` and `omitted_actions == 1`.
2. **Zero Scope Leak:** Non-Board shift granted `connector:alpha` (sandbox) sees zero `connector:beta` or `live` actions in `/v1/actions`, `sd describe`, `connector.list`, and Layer 1 prompt.
3. **Zero Hot-Path I/O:** LLM proxy turn check performs `0` disk reads and `0` SQL `SUM()` queries in steady state.
4. **Crash-Restart Durability:** Restarting Control Plane preserves scheduled `outcome_unknown` backoff, SSE `stream_cursor`, pending OAuth PKCE across all `SecretStore` backends, and `tainted` / `cancelled` / `reopened` multi-agent `ContextVM` scopes.
5. **Port 2 Contract Parity:** `tests/contracts/test_repo_store_contract.py` passes identically for `LocalGitRepoStore` and `httpx`-backed `GitHubRepoStore`, including upstream merge push and `write_file()`.
6. **Zero Hygiene/Architecture Violations:** `ruff`, `mypy --strict`, `test_architecture.py`, all `pytest` suites, and 10/10 offline `evals/` pass green.
