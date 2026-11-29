# Flow Convergence Legacy Shims & Window Worker Specification

## Intent

Execute the first phase of Gen-1 legacy retirement (Wave 3A) while closing peer-request kernel parity gaps and replacing the legacy `run-paper-window` worker path:

1. **Retire dead compatibility facades, unused UI prototype, and pre-freeze migration tooling:**
   - Fold `checkpoint_company` / `inspect_company_checkpoint` into `sourdough.storage.checkpoint` and remove `src/sourdough/company_checkpoint.py`.
   - Remove pure pass-through facades `src/sourdough/method_learning.py` (callers use `sourdough.learning`) and `src/sourdough/trial_runner.py` (callers use `sourdough.trials`).
   - Remove the retired `apps/board/` prototype directory.
   - Remove `src/sourdough/trading/duty.py` and port its test callers off the shim.
   - Remove `src/sourdough/storage/migration.py` (1,792 LOC) and the `sourdough migrate-store` CLI subcommand (pre-release v1 schema updates canonically in place; incremental migrations begin only after v1 freeze).
2. **Migrate `run-paper-window` onto canonical `_paper-window-worker`:**
   - Add `src/sourdough/trading/window_worker.py` (`run_paper_window_segment`) registered under `TRADING_CLI_COMMANDS` as `"_paper-window-worker"`.
   - Replace `run-paper-window`'s legacy `_assessment-worker` launch and `--employee`/`--repeat-paper` flags with optional `--profiles-json` (defaulting to DB `agent_runtime_binding` rows).
   - Wire `WindowSampler.activate(..., tx_lock=...)` and `capture_window_sample(..., tx_lock=...)` to share one `threading.RLock` with `CompanyRuntime` while keeping `WindowSampler._collect(self, writer, window, stop)` strictly 3-argument compatible.
   - Inject `MarketJournalQuoteProvider` when `market.sqlite` exists alongside the engine directory for real mark-to-market in `TradingDomainPlugin` and `reconcile_trading_books()`.
   - Enforce `observe_through_ns`, `start_work_before_ns` (150s runway), and `agent_turn_limit` (`budget_from` + `turn_budget`) across restarts.
3. **Close all 6 canonical peer-request kernel parity gaps (`P1-1..P1-6`):**
   - `P1-1`: Always verify recipient identity, run status (`running`/`completed`), fencing token, active employment, and active grant when replaying a resolved peer request in `resolve_peer_request()`; add `strict_replay: bool = False` (raising `WorkKernelRefused` on payload/state/run mismatch when `True`, enabled in `collab_tools._respond_peer_request` without prematurely failing completed runs on `verify_desk=True`).
   - `P1-2`: In `open_peer_request()`, raise recoverable `WorkKernelRefused` (rather than fatal `RunFenced`) when the requester run is already `'waiting'` with an open blocking peer request.
   - `P1-3`: Enforce `type(deadline_ns) is int and 0 < deadline_ns < 2**63` in `open_peer_request()`.
   - `P1-4`: In `cancel_closed_peer_response_item()`, settle linked response work items (`state = 'settled'`) when the peer request was already `'answered'` prior to crash recovery (reserving `'cancelled'` for `'declined'`/`'expired'`).
   - `P1-5`: Emit `work.peer_request_expired` audit event in `wake_waiting_runs()` when a timer expires an open peer request.
   - `P1-6`: Ensure `advance_peer_read_on_resume` is exported from `sourdough.runtime.work_kernel` and `sourdough.runtime.kernel`.

## Authority and Data Boundaries

- **Storage Layer (`L1`):** `storage/checkpoint.py` exposes `checkpoint_company` and `inspect_company_checkpoint` using the canonical sibling `desks/` path without upward L1->L2 imports (0 SCCs preserved). `storage/ownership.py` removes retired `storage/migration.py` ownership entries.
- **Work Kernel (`L2/L4`):** Peer-request parity fixes operate exclusively inside `runtime/kernel/{peer_requests,peer_auth,runs}.py` and `runtime/collab_tools.py`, preserving anti-self-wake, project-audience authorization, and existing `test_work_kernel.py` non-strict replay compatibility.
- **Trading Workload:** `trading/window_worker.py` stays strictly inside `src/sourdough/trading/` and registers via `TRADING_CLI_COMMANDS` so Core `cli.py` remains trading-free. `reconcile_trading_books()` marks `trading_book_*` and settles `company_live` `external_actions`; `NautilusPaperVenue` (`sandbox.sqlite`) order/fill bridging remains a separate Trading workload concern.

## Allowed and Prohibited Behavior

- **Allowed:**
  - Running `run-paper-window` with `--profiles-json` or DB-configured `agent_runtime_binding` profiles via `_paper-window-worker`.
  - Calling `resolve_peer_request(..., strict_replay=False)` for idempotent non-strict callers and `strict_replay=True` for strict tool endpoints.
- **Prohibited:**
  - Any remaining reference to `company_checkpoint`, `method_learning`, `trial_runner`, `trading.duty`, `storage.migration`, or `migrate-store` in `src/sourdough/` or `tests/`.
  - Any `_assessment-worker` invocation from `src/sourdough/trading/`.
  - Introducing any top-level or all-imports SCC in `src/sourdough/`.

## Lifecycle Failures and Recovery

- **Worker restart during paper window segment:** `_paper-window-worker` receives immutable `--observe-through-ns`, `--start-work-before-ns`, and `--budget-from` values computed before supervision so restarts honor the original 150s runway and turn budget ceiling.
- **Crash after `peer_request` answered before work-item completion:** `cancel_closed_peer_response_item()` transitions the response `work_items` row to `'settled'` rather than `'cancelled'`, and strict replay of the identical answer by the completed run succeeds after actor/run/grant validation.
- **Timer expiration of blocking peer request:** `wake_waiting_runs()` expires the open `work_peer_requests` row, appends a `work.peer_request_expired` audit event, cancels the pending response work item, and wakes the waiting requester item atomically.

## Compatibility

- Preserves SQLite v1 schema unchanged in Wave 3A (Gen-1 table drops occur in Wave 3B).
- Preserves `WindowSampler._collect(self, writer, window, stop)` 3-argument signature.
- Preserves `test_work_kernel.py` default non-strict replay behavior (`strict_replay=False`).

## Acceptance Evidence

1. `tests/unit/test_convergence_legacy_shims.py`:
   - Proves all 6 peer parity fixes (`P1-1..P1-6`).
   - Proves retired facades, `apps/board/`, `trading/duty.py`, and `storage/migration.py` are gone with zero remaining imports, zero `_assessment-worker` references in `trading/`, and 0 SCCs.
2. Expanded `tests/unit/test_window_run_duties.py`:
   - Proves `run-paper-window` spawns `_paper-window-worker` with `--observe-through-ns`, `--start-work-before-ns`, `--budget-from`, optional `--profiles-json`, shared `tx_lock`, 3-arg `WindowSampler._collect`, `MarketJournalQuoteProvider` injection, 150s runway enforcement, and `agent_turn_limit` cap.
3. `tests/flows/flow-convergence-legacy-shims/test_flow.py` (`ConnectedFlow.test_end_to_end`, standalone under `python3 -I`):
   - Exercises end-to-end `_paper-window-worker` segment execution + `WindowSampler` + `MarketJournalQuoteProvider`, canonical peer-request P1-1..P1-6 roundtrip/expiry/crash-recovery, and `checkpoint_company` from `sourdough.storage.checkpoint`.
4. Full `tests/unit`, `flow-agent-system`, `ruff format --check`, `ruff check`, and `reference_guard.py staged` pass cleanly.
