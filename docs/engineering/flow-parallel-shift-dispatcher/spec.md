# Bounded Parallel Multi-Agent Shift Dispatcher (`flow-parallel-shift-dispatcher`)

## 1. Intent

Allow distinct active employees inside a single Sourdough company to execute shifts concurrently during a resident tick (up to a bounded `max_parallel_agents` ceiling), eliminating head-of-line blocking across employees while preserving single-writer SQLite discipline, strictly one active shift per agent, Tier 4 Dream exclusivity and preemption, and immediate Pause/safety-hold interruption across all running workers.

## 2. Invariants & Safety Boundaries

- **Per-agent exclusivity (`idx_inbox_one_running`):** At most one `running` shift per `(company_id, agent_id)` at any instant. Multiple queued items for the same agent continue to batch only when thread-compatible under a single fenced `(run_id, fencing_token)`.
- **Bounded concurrency:** `CompanyDispatcher` defaults to `max_parallel_agents=1` for backward compatibility and validates `1 <= max_parallel_agents <= 8` (`MAX_PARALLEL_AGENTS_CAP`). `ResidentCompanyService` defaults to `max_parallel_agents=4` (configurable via `--max-parallel-agents` on `sourdough run-company`). Single-shift waves execute inline on the calling thread without thread-pool overhead.
- **Tier 4 Dream exclusivity & preemption:**
  - `claim_next_inbox_item` refuses to admit a Tier 4 item if any other `running` or `batched` shift exists anywhere in the company.
  - Inside a multi-agent claim wave (`step_parallel`), if the first claimed item is Tier 4 it runs alone; if the first claimed item is Tier 0–3, subsequent claims in the wave pass `max_priority_tier=3` so Tier 4 Dream never co-schedules alongside Tier 0–3 work.
  - Dream preemption invokes `cancel_run` or `request_interrupt` on the runner whenever Tier 0–3 work or a pause arrives.
- **Budget & Pause coherence across parallel workers:**
  - If a claim wave encounters a `company:all` budget violation on any candidate, all items already claimed in that wave are reverted to `queued` (without burning attempts), `company:all` `safety_hold` pause is activated, and zero shifts start.
  - If a single agent hits an `agent:<id>` quota violation, only that agent is reverted and paused while other eligible agents still run.
  - If post-shift settlement triggers a `company:all` `safety_hold` pause, sibling running shifts are fenced via `interrupt_running_items` and signaled via `request_interrupt`.
  - Board Pause (`pause.activate`) interrupts all concurrent active runs across threads.
- **4-tier lock hierarchy preserved:** `db_lock` -> `gateway_lock` -> `desk_lock` -> `index_lock`. All parallel worker execution, Desk I/O, and post-shift memory finalization run strictly outside `db_lock`; SQLite mutations acquire `db_lock` briefly per operation.

## 3. Acceptance Criteria & Verification

- Unit suite (`tests/unit/test_parallel_shift_dispatcher.py`):
  - Two distinct active agents synchronize at a `threading.Barrier(2)` inside scripted adapters during a single `step_parallel(max_workers=2)` call, proving true concurrent execution.
  - Same-agent queued items remain strictly serialized (`<= 1` running shift per agent).
  - Tier 4 Dream never co-schedules with Tier 0–3 shifts (neither in the same wave nor while a Tier 0–3 shift is running).
  - Whole-company Board Pause interrupts all concurrently running agents cleanly.
  - `company:all` budget violation on a later candidate in a wave reverts earlier candidates in that wave and starts zero shifts; single-agent quota violation isolates only that agent.
  - Post-shift settlement exhausting company cash/quota fences and signals still-running sibling shifts.
  - Invalid `max_parallel_agents` (`0`, `-1`, `True`, `> 8`) raises `DomainRefused`.
- Connected flow (`tests/flows/flow-parallel-shift-dispatcher/test_flow.py`):
  - End-to-end `ResidentCompanyService(max_parallel_agents=2)` running a single `tick_once()` with two employees blocked on a `threading.Barrier(2)`, posting concurrent updates via `CompanyGateway`, completing both shifts with settled ledger entries, daily episodic logs, and FTS5 index sync.
