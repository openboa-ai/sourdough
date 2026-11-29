# Flow Convergence Gates Specification

## Intent

Unify Sourdough's idempotent command execution, external-action pre-flight authorization, and SQLite write/read transaction discipline behind three canonical control-plane gates without weakening fencing, privacy redaction, security, durability, or deterministic verification invariants:

1. **Two-Tier `IdempotentCommandGate`** (`sourdough.storage.command_gate` + `sourdough.board_control.run_board_command`) consolidating all 22 direct `admit_command_receipt` call sites across 6 modules (`board_control`, `trading.commands`, `trading.accounts`, `trading.strategy_comparison`, `learning.lifecycle`, `review_tool_activation`).
2. **`ExecutionPreFlightGate`** (`sourdough.connectors.preflight` + public `ConnectorProxy.preflight`) consolidating actor fencing, active binding/environment/schema checks, connector grant verification, and `ShiftFlowGuard` taint enforcement while removing cross-package private `._adapters` access in `runtime.hybrid_execution`.
3. **100% `write_uow` / `scoped_reader` Storage Standardization** eliminating all raw `open_writer()` calls on leased company-store paths, replacing all `company._connect` uses with `write_uow` / `scoped_reader`, and deleting `sourdough.company._connect`.

## Authority and Data Boundaries

- **Storage Layer (`L1` — `sourdough.storage.command_gate`, `sourdough.storage.db`):**
  - Owns canonical command payload hashing, idempotent replay/conflict validation, `'accepted'` crash-state handling (`CommandInProgressError` fail-closed default or explicit `reconcile_accepted` finalization via `finalize_command_receipt`), atomic audit + receipt admission + `after_commit` ordering (preserving SQLite `FOREIGN KEY (company_id, command_id) REFERENCES command_receipt`), and WAL checkpoint helper `checkpoint_wal(writer, ...)`.
  - Explicitly separates `audit.payload` from `receipt.result` so privacy-scoped domains (such as `learning.lifecycle` `one_agent` opacity) keep redacted audit payloads while preserving unredacted receipt results for authorized replay.
  - Never holds SQLite write locks across external I/O or checkpoint preparation (`prepare_outside_tx` executes strictly between Phase-1 read/accept and Phase-2 atomic `write_uow` re-verification).
- **Governance Layer (`L3` — `sourdough.board_control.run_board_command`):**
  - Owns Board RBAC (`_require_board_control`), `expected_charter_revision` conflict denial persistence, `CommandConflict` -> `BoardControlConflict` normalization, and `BoardCommandOutcome` marshaling (explicitly mapping `'applied'`, `'accepted'`, and `'denied'`).
  - Re-verifies company identity, Board authorization, idempotent replay/conflict, and `charter_revision` atomically inside Phase-2 `write_uow` after any lock-free `prepare_outside_tx` step, eliminating TOCTOU races.
- **Connector Layer (`L4` — `sourdough.connectors.preflight`, `sourdough.connectors.proxy`):**
  - Owns `verify_fenced_actor` (`resolve_run` + `require_current` + non-revoked standing grant) and `preflight_connector_call` / `require_connector_preflight` / `ConnectorProxy.preflight`.
  - Preserves `ConnectorProxy`'s 3-phase lock-free outbox protocol (`Phase 1` short `write_uow` -> lock release -> `Phase 2` secret injection, fencing re-check, external I/O -> `Phase 3` short `write_uow` settlement) and keeps `restriction_cause` gating strictly inside `mode_action == "execute"` so `lookup`/`replay` reconciliation and internal `llm_inference` remain unaffected.
- **Connection Discipline:**
  - Every leased company-store write MUST execute through `write_uow(writer, ...)` (enforcing pre-tx and post-tx `writer.verify()`, `lease=writer`, and `BEGIN IMMEDIATE` retired-store checks).
  - Every short-lived company-store read MUST execute through `scoped_reader(store)` (or `open_reader` + `read_tx` inside storage internals).
  - `sourdough.company._connect` is removed. Separate non-company SQLite databases (such as `NautilusPaperVenue` `sandbox.sqlite`) remain independent of company-store `write_uow`.

## Allowed and Prohibited Behavior

- **Allowed:**
  - Single-transaction atomic idempotent commands (`run_idempotent_command` / `run_idempotent_command_in_tx`).
  - Two-phase lock-free idempotent commands with Phase-2 atomic re-verification (`prepare_outside_tx`, with optional `two_phase_accept=True` for `'accepted'` -> `finalize_command_receipt` crash-safe workflows).
  - Direct `open_writer()` calls strictly in the bounded infrastructure allowlist: `storage/db.py`, `storage/checkpoint.py`, `storage/migration.py`, `company.py` (`found()` bootstrap), and temporary Gen-1 unleased modules `first_duty.py` and `work.py` (scheduled for removal in Wave 3).
- **Prohibited:**
  - Direct `admit_command_receipt(` calls outside `sourdough.storage.kernel` and `sourdough.storage.command_gate`.
  - Any definition, import, or call of `sourdough.company._connect`.
  - Cross-package private `._adapters` access on `ConnectorProxy`.
  - Introducing any top-level or all-imports strongly connected component (SCC) in `src/sourdough/`.

## Lifecycle Failures and Recovery

- **Crash after `'accepted'` command receipt:** Replaying an unfinalized `'accepted'` receipt fails closed with `CommandInProgressError` unless the caller supplies an idempotent `reconcile_accepted` callback (which transitions `'accepted'` -> `'applied'`/`'denied'` exactly once via `finalize_command_receipt`) or explicitly opts into `allow_accepted=True`.
- **Concurrent replay or charter change during `prepare_outside_tx`:** Phase-2 `write_uow` atomically re-checks authorization, replay/conflict, and `charter_revision`, returning the authoritative prior receipt or recording a deterministic `conflicting_revision` denial without applying stale mutations.
- **Mid-transaction failure during receipt admission:** SQLite `write_tx` rolls back all preceding domain table mutations atomically (preserving zero partial commits).
- **Retired company store writes:** Opening or writing to a retired store through `write_uow` / `open_writer` fails closed (`StorageRefused`, mapped to `FoundingRefused` by `company.found()` and `hold_company_writer()`).

## Compatibility

- Preserves all existing `BoardCommandOutcome`, `StrategyDeployment`, `MethodActivationReceipt`, `MethodQuarantineReceipt`, `ReviewActivationReceipt`, `QuarantineReceipt`, and `HybridControlCommit` wire/return contracts and denial reason codes.
- Preserves SQLite v1 schema compatibility (zero SQL changes).

## Acceptance Evidence

1. `tests/unit/test_convergence_gates.py`:
   - Verifies Tier-1 single-tx and two-phase `IdempotentCommandGate` (replay, conflict, `after_commit` FK ordering, redacted audit vs unredacted receipt result, `'accepted'` -> `CommandInProgressError` fail-closed and `reconcile_accepted` crash recovery).
   - Verifies Tier-2 `run_board_command` (RBAC, Phase-2 TOCTOU charter/replay re-check, `CommandConflict` -> `BoardControlConflict`).
   - Verifies `ExecutionPreFlightGate` and `ConnectorProxy.preflight` (fencing, binding/environment/schema/grant/taint denial codes matching `HybridControlGate` & `ConnectorProxy`).
   - Enforces AST invariants across `src/sourdough/`: 0 direct `admit_command_receipt` calls outside `storage/{kernel,command_gate}.py`, 0 `company._connect` definitions/imports, 0 disallowed raw `open_writer` calls, 0 `._adapters` accesses outside `connectors/`, and 0 top-level + 0 all-imports SCCs.
2. `tests/flows/flow-convergence-gates/test_flow.py` (`ConnectedFlow.test_end_to_end`, standalone under `python3 -I`):
   - Exercises end-to-end two-phase Board command reconciliation, crash-after-`'accepted'` recovery, `HybridControlGate` + `ConnectorProxy.preflight` taint/restriction/grant enforcement, and `write_uow` retired-store fencing on a real SQLite store.
3. Full `tests/unit`, `ruff format --check`, `ruff check`, and `reference_guard.py staged` pass with zero errors.
