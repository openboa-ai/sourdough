# Flow Spec: Architecture Convergence Foundations (`flow-convergence-foundations`)

## 1. Intent & Scope

Establish the zero-cycle L0/L1/L2 foundation primitives and close six verified live correctness,
security, and concurrency defects across Core, Runtime, Connectors, and Trading — forming Wave 1
of Sourdough's 4-wave architecture convergence plan (`Simple · Concise · Robust`) without weakening
any fencing, privacy redaction, durability, or deterministic testing invariants.

### Recorded Convergence Decisions (Waves 1–4)
1. **Pre-release `v1` schema migrations (Wave 3):** Retire `storage/migration.py` and
   `sourdough migrate-store` per `docs/engineering/implementation-architecture.md`.
2. **Flow 12 Change Management (Wave 2 & Wave 4):** Retain `evidence_review`,
   `review_qualification_store`, and `review_tool_activation` intact under `ops/change_review/`
   without merging into `learning/`; share only `IdempotentCommandGate` and `write_uow`.
3. **Gen-1 legacy work/assessment retirement (Wave 3):** Retire all legacy Gen-1 CLI commands,
   modules, and tables (`duty`, `duty_run`, `work_follow_up`, `work_result_read`,
   `work_review_decision`, `assessment_*`), migrate `run-paper-window` onto canonical
   `_paper-window-worker` with `--profiles-json`, and port `flow-06`/`flow-10` invariants onto
   `ResidentCompanyService` + Work Kernel.
4. **Core <-> Workload boundary sealing (Wave 4):** Complete Stage 4A 100% architectural sealing
   within the single repository/wheel (entry-point schema packs, externalized table ownership,
   zero cross-package private `._*` imports, denylist isolation AST guard).

### Wave 1 In Scope
1. **Six Live Bug Fixes:**
   - `agent_desk.py`: Isolate legacy `duty_run`/`duty` lookup in `_active_scratch_run_ids` so
     missing legacy tables or real SQLite errors cannot silently collapse `active_run_ids` to an
     empty set and delete live scratch directories of concurrent runs.
   - `board_control.py` & `trading/accounts.py`: Re-check idempotency replay and
     `expected_charter_revision` atomically inside Phase 2 `write_uow` after `prepare_outside_tx`,
     and map `state == 'accepted'` receipts to `disposition = 'accepted'` instead of `'denied'`.
   - `trading/commands.py`: Eliminate `RECONCILE_TRADING_BOOKS` TOCTOU by pre-checking replay and
     charter under a short `scoped_reader` snapshot, running external I/O lock-free, and
     re-verifying RBAC, replay, and charter atomically in Phase 2 `write_uow` while normalizing
     `CommandConflict` into `BoardControlConflict`.
   - `runtime/hybrid_execution.py`: Enforce hierarchical `RestrictionPolicy` so `execution:all`
     blocks `execution:paper` and `execution:live` proposals.
   - `trading/plugin.py`: Enforce hierarchical `RestrictionPolicy` so both `execution:paper` and
     `execution:live` (with case-insensitive normalization) are gated consistently.
   - `trading/cli.py`: Fix `arm-trading-schedule` `cancel_condition` call to pass
     `(db, str(old_cid), owner_agent_id=args.agent_id, now_ns=now)` instead of invalid kwargs.
2. **L0 Foundation Primitives:**
   - `src/sourdough/errors.py`: Typed `SourdoughError` hierarchy (`FatalSystemError`,
     `TransientTransportError`, `DomainRefused` with `AuthorizationRefused`, `ConflictRefused`,
     `LimitExceededRefused`) re-parenting all custom exceptions while preserving 100% `isinstance`
     compatibility (including `ValueError` mixins on `MethodRefused` and `ReviewRuleRefused`).
     Replaces lazy exception import lists in `agent_runtime/{protocol,broker_bridge}.py`,
     `runtime/engine.py`, `cli.py`, and string-matching error classification in
     `trading/commands.py`.
   - `src/sourdough/contracts.py`: Pure stdlib Protocol contracts (`WriterLeaseProtocol`,
     `FlowGuardProtocol`, `RestrictionClearContext`, `RestrictionClearHook`, `RestrictionGuard`,
     `RestoreDomainGuard`, `SchemaPackDescriptor`, `OfflineEvaluatorReader`), re-exported from
     `runtime/domains.py` for compatibility.
   - `src/sourdough/storage/restrictions.py`: Single canonical case-insensitive hierarchical
     `RestrictionPolicy` wired into all existing `restriction_cause` query sites AND into
     `connectors/proxy.py` strictly inside `elif mode_action == "execute":` (preserving `lookup`
     and `replay` reconciliation and internal `llm_inference` during `company:all` pauses unless
     explicitly restricted by `connector:{binding_id}`).
3. **Zero-SCC Logical Acyclic Graph & L0 Schema-Pack Entry Points:**
   - Break **SCC 0** (`storage.{db,kernel,schema}`) by extracting `src/sourdough/storage/conn.py`
     and `src/sourdough/storage/company_identity.py` (`read_company_identity`,
     `require_writable_company`), decoupling `writer_lease.py` from `company.py`.
   - Add L0 entry-point discovery `[project.entry-points."sourdough.schema_packs"]` in
     `storage/schema.py` (`trading = "sourdough.trading.schema:load_trading_v1_pack"`,
     `aliases=("paper",)`) while keeping `01_storage_kernel.sql` untouched for v1 binary
     compatibility.
   - Break **SCC 1** (29 modules) completely by extracting `desk_layout.py`, `employment.py`,
     `sandbox.py`, `desk_skills.py`, `runtime/shift/offload_reader.py`, and
     `runtime/duties/change_review.py`, injecting `on_post_clone` into `clone_company_desks`,
     and replacing remaining reverse lazy imports so **both top-level AND all-imports SCC counts
     equal 0** across all of `src/sourdough/`.
   - Enforce zero-SCC mechanically via AST verification in `tests/unit/`.

### Out of Scope (Deferred to Waves 2–4)
- Two-tier `IdempotentCommandGate`, `ExecutionPreFlightGate`, and full `open_writer`/`_connect`
  rollout (Wave 2).
- Deleting `storage/migration.py`, Gen-1 legacy tables/modules, and migrating `run-paper-window`
  (Wave 3).
- Consolidating remaining flat root files into domain packages and moving `trading/schema/v1/*.sql`
  files out of `storage/schema/v1/` (Wave 4).
- Modifying `01_storage_kernel.sql` DDL (v1 store binary compatibility is preserved).

## 2. Authority, Privacy & Data Boundaries

- **Single-Writer Fencing & Transaction Integrity:** Phase 2 write transactions after
  `prepare_outside_tx` and `RECONCILE_TRADING_BOOKS` re-verify writer lease, Board RBAC,
  idempotency replay, and charter preconditions atomically inside `write_uow`.
- **Restriction Enforcement Without Breaking Recovery:** `ConnectorProxy` enforces
  `RestrictionPolicy` exclusively on new `execute` dispatches: `connector:{binding_id}` blocks
  any new execution on that binding, and `company:all` / matching `execution:{env}` blocks new
  external `write`/`effectful` dispatches while keeping `lookup`, `replay`, and internal
  `llm_inference` operational for safe reconciliation and operator communication.
- **SQLite Write Ownership:** Newly extracted modules that write to SQLite tables
  (`desk_layout.py` for `private_desk`) are explicitly registered in `storage/ownership.py`.
- **Core / Domain Separation:** L0 `storage/schema.py` discovers domain schema packs solely via
  Python entry points (`sourdough.schema_packs`) with zero static `sourdough.trading` imports.

## 3. Allowed & Prohibited Behavior

- **Allowed:** Existing callers continue importing moved helpers and exceptions from their
  original modules via clean compatibility re-exports (`harness.py`, `agent_desk.py`,
  `duty_run.py`, `company.py`, `runtime/domains.py`, `agent_runtime/protocol.py`).
- **Prohibited:**
  - Swallowing unexpected `sqlite3.Error` failures in `_active_scratch_run_ids` into `set()`.
  - Introducing any top-level or lazy-import strongly connected component (SCC) anywhere in
    `src/sourdough/`.
  - Blocking `ConnectorProxy` `lookup`/`replay` reconciliation or internal `llm_inference` when
    only `company:all` is active.
  - Mutating `01_storage_kernel.sql` DDL or breaking existing v1 store digests.

## 4. Lifecycle Failures & Compatibility

- **Concurrent Replay During `prepare_outside_tx`:** A concurrent command committed between
  Phase 1 pre-check and Phase 2 commit replays deterministically on matching payload digest or
  raises `BoardControlConflict` on conflicting terms instead of double-applying.
- **Crash-Interrupted `'accepted'` Receipts:** Replaying a receipt in `state == 'accepted'`
  surfaces `state == 'accepted', disposition == 'accepted'` rather than misreporting `'denied'`.
- **Missing Schema Pack Entry Point:** Opening a store declaring an uninstalled domain fails
  closed with `StorageRefused`.

## 5. Acceptance Evidence

1. **Regression & Unit Tests (`tests/unit`):**
   - Regression tests proving all 6 live bugs fail before the fix and pass after.
   - `tests/unit/test_errors_and_restriction_policy.py` covering `SourdoughError` hierarchy,
     case-insensitive hierarchical `RestrictionPolicy`, `hybrid_execution` `execution:all` gating,
     and `ConnectorProxy` `execute` vs `lookup`/`replay`/`internal` behavior.
   - AST DAG & zero-SCC test proving 0 top-level SCCs AND 0 all-imports (lazy-included) SCCs
     across every `.py` module in `src/sourdough/`.
   - Full `python3 -I .github/scripts/run_required_tests.py tests/unit` passes cleanly.
2. **Connected End-to-End Flow (`tests/flows/flow-convergence-foundations/test_flow.py`):**
   - `ConnectedFlow.test_end_to_end` verifies live scratch protection, `prepare_outside_tx` +
     `RECONCILE_TRADING_BOOKS` replay/conflict safety, `RestrictionPolicy` enforcement across
     `hybrid_execution` + `ConnectorProxy` + `trading`, `arm-trading-schedule` re-arm,
     schema-pack entry-point verification, and zero-SCC import integrity on a live SQLite store.
3. **Hygiene & Identity:**
   - `ruff format --check src tests`, `ruff check src tests`, `reference_guard.py staged`,
     and `openboa` Git/GitHub identity verified.
