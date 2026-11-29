# Flow Convergence: Cohesive Domain Packages, Monolith Splits, and Core/Workload Boundary Sealing

## Intent

Complete the final structural convergence wave for `openboa-ai/sourdough` after Wave 1 (`#201`), Wave 2 (`#202`), Wave 3A (`#203`), and Wave 3B (`#204`):

1. Reorganize the surviving flat root Python modules in `src/sourdough/` (34 files) into a strict 6-layer acyclic package architecture leaving exactly **4 root `.py` entry-point files** (`__init__.py`, `cli.py`, `errors.py`, `resident.py`).
2. Split the two remaining ~2,000-line monoliths into cohesive single-responsibility subpackages:
   - `board_control.py` -> `company/governance/{access,commands,messaging,decisions,restrictions}.py`
   - `runtime/hybrid_execution.py` -> `runtime/hybrid/{types,code_plane,model_plane,llm_plane,gate}.py`
3. Consolidate Work Kernel (`runtime/kernel/*`, `runtime/work_kernel.py`, `employment.py`, `duty_run.py`) into one L2 `work/` package so every top-level package maps 1-to-1 to a single architectural layer.
4. Seal the Core Company OS <-> Workload (`trading/`, `trials/`) boundary inside the single repository/wheel (Stage 4A):
   - Externalize `storage/schema/v1/trading/*.sql` to `trading/schema/v1/*.sql` loaded via the L0 `sourdough.schema_packs` entry point (keeping `01_storage_kernel.sql` untouched for v1 `pack_sha256` compatibility).
   - Restrict `storage/ownership.py` strictly to Core table ownership (`CORE_TABLE_OWNERS` and `CORE_SEPARATE_DB_MODULES`), accepting workload ownership maps via `extra_table_owners` / `extra_separate_db_modules` with zero-overlap enforcement.
   - Inject an L0 `OfflineEvaluatorReader` Protocol (discovered via `sourdough.offline_evaluators` entry point) into `ipc/projections/system.py` so Core never imports `trials/`.
   - Eliminate all cross-package private `._*` imports by promoting shared Core helpers to explicit public SDK APIs (`storage.company_identity.read_company_identity`, `finance.ledger.is_valid_scale`, `desk.paths.DEFAULT_OFFLOAD_READ_BYTES`/`MAX_OFFLOAD_READ_BYTES`, `desk.skills.skill_slug`, `company.governance.require_text`, `ops.change_review.qualification.*`, `ipc.projections.sdk.*`, `learning.rehydrate_desk`).
   - Invert `tests/unit/test_core_domain_isolation.py` from a manual allowlist to a comprehensive denylist covering every Core module (including `learning/`, `connectors/`, `security/`), and add `tests/unit/test_architecture_layers.py` enforcing the 6-layer DAG, 0 top-level and all-imports SCCs, root file cap (`<= 4`), and 0 cross-package private imports.

## Authority and Data Boundaries

1. **Strict 6-Layer Acyclic Package Topology (upward-only imports; 0 SCCs):**
   - **L0 Foundations (`stdlib`-only):** `errors.py`, `security/{__init__,vault}.py`, `storage/contracts.py`.
   - **L1 Storage & Control Primitives:** `storage/{__init__,conn,kernel,schema,db,company_identity,restrictions,lease,command_gate,checkpoint,ownership}.py`.
   - **L2 Work Kernel, Desk & Finance:**
     - `finance/{__init__,ledger,close}.py`
     - `work/{__init__,employment,types,items,runs,responsibilities,conditions,decisions,peer_auth,peer_requests,claims}.py`
     - `desk/{__init__,paths,skills,memory,episode_index,sandbox,workspace}.py`
   - **L3 Core Domains:**
     - `company/{__init__,founding,staffing,staffing_tools,onboarding,retirement}.py`
     - `company/governance/{__init__,access,commands,messaging,decisions,restrictions}.py`
     - `collaboration/{__init__,assets,conversations,delivery,handoff}.py`
     - `learning/*`
     - `ops/{__init__,restore,supervisor}.py`
     - `ops/change_review/{__init__,rules,qualification,activation}.py`
   - **L4 Execution & Orchestration:** `agent_runtime/*`, `connectors/*`, `runtime/*` (including `runtime/hybrid/{__init__,types,code_plane,model_plane,llm_plane,gate}.py`).
   - **L5 Surface & Composition:** `ipc/*` (including `ipc/projections/sdk.py` and `ipc/projections/work_timeline.py`), `resident.py`, `cli.py`.
   - **Workloads (Strictly Above Core):** `trading/*` (with `trading/schema/v1/*.sql`), `trials/*` (including `trials/registry.py` and `trials/execution.py`).
2. **Database Schema & Ownership Sealing:**
   - Core schema remains strictly `56` `STRICT` tables in `storage/schema/v1/core/*.sql` (`01_storage_kernel.sql` unchanged).
   - Trading schema (`16` `STRICT` tables) moves to `trading/schema/v1/*.sql`, discovered by `storage/schema.py` via `[project.entry-points."sourdough.schema_packs"]` (`trading = "sourdough.trading.schema:load_trading_v1_schema_pack"`).
   - `storage/ownership.py` declares only `CORE_TABLE_OWNERS` and `CORE_SEPARATE_DB_MODULES`; `trading/schema.py` exports `TRADING_TABLE_OWNERS` / `TRADING_SEPARATE_DB_MODULES`, and `trials/registry.py` exports `TRIALS_TABLE_OWNERS` / `TRIALS_SEPARATE_DB_MODULES`. `audit_domain_write_ownership()` rejects any overlapping table claim across Core and workloads.
3. **Offline Evaluator Bridge (`OfflineEvaluatorReader`):**
   - `storage/contracts.py` defines `OfflineEvaluatorReader` (`read_sealed_suite_meta`, `summarize_rsi_transfer`).
   - `trials/registry.py` provides `TrialEvaluatorReader` registered via `[project.entry-points."sourdough.offline_evaluators"]`.
   - `ipc/projections/system.py` resolves an injected or entry-point `OfflineEvaluatorReader` and catches `DomainRefused` without importing `sourdough.trials`. When no evaluator plugin is installed, `read_system_evals_projection` reports `offline_evals.connected = False` cleanly.

## Allowed and Prohibited Behavior

- **Allowed:**
  - Every module may import from strictly lower layers or within its own layer/package without forming any cycle.
  - Workloads (`trading/`, `trials/`) may import public APIs from Core layers L0-L5.
  - Existing CLI commands, IPC routes, projection JSON schemas (`work-timeline-v1`, `system-evals-v1`, `trading-desk-v1`, etc.), and `apps/client` contracts remain behaviorally identical.
- **Prohibited:**
  - Any top-level `.py` file directly under `src/sourdough/` other than `__init__.py`, `cli.py`, `errors.py`, and `resident.py`.
  - Any import from Core (any module outside `trading/` and `trials/`) into `trading` or `trials`.
  - Any reverse-layer import (`L_lower -> L_higher`) or import cycle (0 top-level SCCs and 0 all-imports runtime SCCs).
  - Any cross-package private `._*` import (`from pkg_a... import _private` where `pkg_a != pkg_b`).
  - Any reference to `trading/` or `trials/` tables/modules inside `storage/ownership.py` or SQL files under `storage/schema/v1/trading/`.

## Lifecycle Failures and Compatibility

- **v1 Store Binary Compatibility:** `storage/schema/v1/core/01_storage_kernel.sql` is unchanged, so all `core` and `trading` schema pack `pack_sha256` digests remain bit-identical to pre-Wave-4 stores.
- **Wheel Packaging:** `pyproject.toml` declares `[tool.setuptools.package-data]` for `trading/schema/v1/*.sql` and entry points for `sourdough.domains`, `sourdough.schema_packs`, and `sourdough.offline_evaluators`.
- **Fail-Closed Isolation:** Missing or malformed offline evaluator databases continue to degrade `offline_evals.connected` to `False` without crashing system projections or leaking private data.

## Requirement-Linked Acceptance Evidence

1. **Architecture & Layer Gate:** `tests/unit/test_architecture_layers.py` proves `<= 4` root `.py` files, strict 6-layer DAG compliance, 0 top-level and all-imports SCCs, 0 cross-package `._*` imports, and Core-only `storage/ownership.py` + absent `storage/schema/v1/trading/`.
2. **Denylist Core Isolation Gate:** `tests/unit/test_core_domain_isolation.py` proves every module outside `trading/` and `trials/` (including `learning/`, `connectors/`, `security/`) has zero imports of `trading` or `trials`, and `tests/unit/test_storage_ownership.py` verifies zero unauthorized SQL writes and zero Core/workload ownership overlap.
3. **Full Suite & Connected Flow Gate:** `ruff format --check src tests`, `ruff check src tests`, full `tests/unit` (587 tests), all 35 `tests/flows/*` suites (including `flow-agent-system` and `tests/flows/flow-convergence-packages/test_flow.py`), and non-editable wheel packaging verification pass deterministically (`$0` LLM spend).
