# Engineering Spec: Non-Blocking Async Worker Pool, Live Shift Telemetry & Core Schema Slimming (`flow-async-workers-and-inbox-slimming`)

Status: **Approved Specification** · Base: `main@6d4cef2a` · Target Branch: `feat/flow-async-workers-and-inbox-slimming` · Owner: Company OS (`company/`), Agent Runtime (`agent/`), Composition Root (`resident.py`), Board Client (`apps/client/`)

---

## 1. Intent & Architectural Boundary

This change eliminates the Wave-blocking execution bottleneck in Sourdough's multi-agent runtime and clarifies the ownership boundary between **Company OS (`company/`)** and **Agent Harness (`agent/`)**:

1. **Clear Boundary Ownership:**
   - `company/inbox.py` (Zone 2) owns **only** SQLite `inbox` queue persistence, single-running-actor claiming (`idx_inbox_one_running`), co-batching, fencing verification, lease renewal, retry/backoff, and expiration reclamation.
   - `company/dispatcher.py` (Zone 2, newly extracted from `inbox.py`) owns **persistent asynchronous worker pool orchestration**, live in-memory `ActiveShiftState` telemetry, budget/quota checks, Tier 4 Dreaming preemption, and post-shift settlement/memory finalization.
   - `agent/` (Zone 1) remains strictly a stateless execution harness with zero SQLite, `CompanyVault`, or direct external tool network access.
2. **Non-Blocking Resident Async Worker Pool & Instant Wakeup Bell:**
   - Previously, `ResidentCompanyService._run_loop()` called `step_parallel()`, which created a temporary `ThreadPoolExecutor` and blocked until the slowest worker in the Wave finished. A single 120-second shift stalled `TimerScheduler`, `EventBus.route()`, incoming `#board` commands, and all other idle agents until that shift ended.
   - `CompanyDispatcher` now maintains a persistent `ThreadPoolExecutor(max_workers=max_parallel_agents)` and exposes `dispatch_async()` (reaps completed futures, claims up to available free slots for distinct idle agents in a short `write_tx`, submits them without blocking, and returns immediately).
   - `ResidentCompanyService._run_loop()` executes `tick_once(wait_for_shifts=False)` and waits on a `threading.Event` wakeup bell (`_wake_event`) rung immediately when:
     - any Control Plane command commits (`on_command_applied` hook), or
     - any background worker future finishes (`on_worker_finished` callback).
   - Synchronous `tick_once(wait_for_shifts=True)` (default) and `dispatcher.step_parallel()` / `dispatcher.step()` remain available for deterministic unit/flow tests.
3. **Live Shift Telemetry (`ActiveShiftState`):**
   - `CompanyDispatcher` tracks live in-memory execution state per active run (`run_id`, `agent_id`, `topic`, `priority_tier`, `started_at_ns`, `last_activity_at_ns`, `current_phase`, `last_tool_action`, `last_tool_ok`, `tool_calls_count`), updated before and after every Gateway tool call via `_BoundGatewayClient`.
   - Control Plane `agents-graph` and `agent-detail` projections enrich `active_run` with live telemetry (`current_phase`, `last_tool_action`, `last_tool_ok`, `tool_calls_count`, `started_at_ns`, `last_activity_at_ns`), surfaced live in Board Client without adding a new transport protocol.
4. **Clean-Break Schema & DTO Slimming (Zero Compatibility Shims):**
   - **`inbox` deduplication (`core.sql`):** Remove the 6 columns copied verbatim from `event` (`topic`, `resource_ref`, `payload_json`, `correlation_id`, `causation_id`, `loop_depth`). `event` is the single source of truth (`FOREIGN KEY (company_id, event_id) REFERENCES event(company_id, event_id)`); `inbox` stores only delivery, priority, state, attempt/backoff, and lease/fencing columns, joining `event` on read/claim.
   - **Dead field removal (`core.sql`, `contracts.py`, `gateway_catalog.py`, `trading/plugin.py`, `access.py`, `bundles.py`):**
     - Remove `is_external_write_sink` (retired taint legacy flag).
     - Remove `RuntimeBinding.profile_id` (unused constant `"default"`).
     - Remove `connector.rate_limit_json` (unused column).
     - Remove `principal.metadata_json` (unused unstructured JSON column).
5. **Configurable Shift Timeout:**
   - Replace the hardcoded `180.0s` CLI shift timeout in `CodexCliAdapter` and `GeminiCliAdapter` with a configurable default (`300.0s`, env `SOURDOUGH_SHIFT_TIMEOUT_SECONDS`, bounded `10.0s..900.0s`) while active lease renewal keeps healthy long shifts fenced cleanly.

---

## 2. Authority, Concurrency & Failure Modes

- **SQLite Table Write Ownership (`foundation/storage/ownership.py`):** `CORE_TABLE_OWNERS["inbox"]` remains strictly `frozenset({"company/inbox.py"})`. `company/dispatcher.py` mutates `inbox` exclusively through helper functions in `company/inbox.py` (`revert_claimed_run`, `complete_inbox_item`, `interrupt_running_items`, etc.).
- **AST 3-Zone Isolation (`tests/unit/test_architecture_layers.py`):** Zero cross-zone imports, zero SQLite in `agent/`, zero domain terms in `company/`.
- **Tier 4 Dreaming Isolation Under Async Pool:**
  - `dispatch_async()` never launches a Tier 4 Dream shift while any Tier 0–3 worker is active in `_active_workers`.
  - While a Tier 4 Dream worker is active, no additional workers are co-scheduled into the same pool; if a Tier 0–3 event is enqueued during a tick, the existing Dream preemption watcher immediately interrupts the Dream shift and rings the wakeup bell once it settles so foreground work starts promptly.
- **Pause & Shutdown Safety:**
  - Whole-company `Pause` / `Emergency Shutdown` interrupts all active workers in `_active_workers` and fences further Gateway calls immediately.
  - `ResidentCompanyService.stop()` stops ingress (`web_bridge`, `daemon`, `llm_proxy`), stops the tick loop, calls `dispatcher.shutdown()` (interrupting and draining every active pool worker so `settle_provider_cost` and `complete_inbox_item` always finish inside `try/finally`), then checkpoints WAL and releases `WriterLease`.
- **Idempotency & Error Containment:**
  - Worker future exceptions are caught inside `_execute_claimed_shift` and converted to `transient_error` outcomes; `reap_completed()` logs and records any unexpected future failure without crashing the resident loop.
  - `EventBus.route()` preserves `loop_depth = event.loop_depth + 1` and `causation_id = event.event_id` deterministically via the `inbox JOIN event` projection.

---

## 3. Acceptance Evidence (Requirement-Linked)

| Requirement | Verification |
|---|---|
| R1: Non-blocking async pool & wakeup bell | Deterministic test (`tests/unit/test_async_worker_pool.py` + `tests/flows/flow-async-workers-and-inbox-slimming/test_flow.py`): Agent A blocks inside a shift on a `threading.Event`; while A is still running, Board/Agent B posts a message to Agent C, `ResidentCompanyService` routes and completes Agent C's shift in `< 1.0s` without waiting for A; then releasing A completes cleanly with full cost accounting. |
| R2: Live shift telemetry (`ActiveShiftState`) | While Agent A is paused mid-tool-call inside a shift, `ControlPlaneClient.projection("agents-graph")` and `projection("agent-detail")` return live `active_run` telemetry (`current_phase`, `last_tool_action`, `tool_calls_count`, `started_at_ns`), and Client Vitest verifies live tool/phase rendering in `AgentListTable` / `AgentGraphCanvas`. |
| R3: Tier 4 Dreaming exclusion & Pause drain | Deterministic tests verify Dreaming never runs concurrently with Tier 0–3 active workers, foreground events preempt active Dreaming in async mode, and `Pause` / `stop()` cleanly interrupts and drains active workers before releasing `WriterLease`. |
| R4: Clean-break schema & dead field slimming | `core.sql` omits `inbox.{topic,resource_ref,payload_json,correlation_id,causation_id,loop_depth}`, `connector.rate_limit_json`, and `principal.metadata_json`; `contracts.py` omits `is_external_write_sink` and `RuntimeBinding.profile_id`; all 16 `STRICT` tables pass `test_storage_schema_and_ownership.py` and `test_architecture_layers.py`. |
| R5: Configurable CLI shift timeout | Unit test verifies `SOURDOUGH_SHIFT_TIMEOUT_SECONDS` clamping (`10..900`) and default `300.0s` on `CodexCliAdapter` and `GeminiCliAdapter`. |
