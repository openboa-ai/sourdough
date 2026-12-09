# D-14: Company Readiness (8 Pillars · L1–L5), Effectiveness v2 & Qualitative Signals RSI

- **Status:** Active
- **Owning Page:** [Company Readiness](../../capabilities/company-readiness.md)

## Context & Forces
Operating a domain-agnostic autonomous company safely requires closing two institutional feedback loops beyond single-shift execution:
1. **Pre-Autonomy Readiness:** Without an objective maturity gate tied directly to authoritative state, operators risk promoting connectors to `ledger_authority="authoritative"` or lifting `company.external_effect_policy.{external_commit, financial_commit}` to `"allow"` on unverified repositories, missing budget ceilings, or unresolved operational incidents. Purely LLM-graded readiness reports suffer high run-to-run score variance and recurring cost.
2. **Post-Execution Effectiveness & Recursive Self-Improvement (RSI):** Naive token/cost rollups double-count shifts shared across parent initiatives, child tasks, reviews, retries, and consolidation runs. Meanwhile, classifying every clean shift with an LLM burns budget without signal, whereas silent operational friction repeats across days unless clustered into prioritized remediation work.

## Chosen Boundary
1. **Core Table `#22: operational_signals` (`foundation/storage/schema.py`, Alembic `0011_operational_signals`):**
   - Stores deduplicated operational signals (`category IN ('alert', 'readiness', 'budget', 'connector', 'friction', 'delight')`, `severity IN ('info', 'warning', 'danger')`, `status IN ('open', 'acked', 'resolved')`) with a partial unique index `uq_operational_signals_active_dedupe` on `dedupe_key WHERE status != 'resolved'`.
   - Active duplicates atomically update `severity`, `summary`, `details_json`, and `updated_at_ns` while preserving `signal_id`, `status`, `detected_at_ns`, and `acked_by`; resolving a signal stamps `resolved_at_ns` and frees the `dedupe_key` cleanly.
   - `HealthWatchdog` alerts (`category='alert'`), `>= 80%` budget pressure notices (`category='budget'`), Board L5 overrides (`category='readiness'`), friction clusters (`category='friction'`), and verified `error_recovery` trajectories (`category='delight'`) persist uniformly here.
2. **Company Readiness Engine (`company/intelligence/readiness.py`, `company.readiness`, `:8080 GET /v1/admin/readiness`):**
   - Evaluates **8 domain-neutral pillars** (`charter_authority`, `verification_review`, `connector_egress`, `observability_health`, `economics_budgets`, `memory_skills`, `work_discipline`, `runtime_portability`) across **5 strictly gated levels (`L1`–`L5`)** where unlocking `Level N` requires `Level N-1` unlocked, `score(Level N) >= 80%`, and zero failing `danger` blockers across core checks to unlock `L5`.
   - Combines 24 pure deterministic `$0` structural probes (`0.0%` variance) with 8 semantic checks (`skipped` at `$0` unless a lightweight `ReadinessSemanticGrader` is configured). When enabled, the grader is grounded in the immediately preceding saved Readiness report loaded from `artifacts(kind='report', metadata.report_type='company_readiness')` to constrain run-to-run variance, failing closed to `skipped` on error.
   - Optional Board custom criteria in `/repo/.sourdough/readiness_criteria.json` evaluate into a separate `custom_criteria` / `custom_summary` payload and NEVER modify core `L1`–`L5` scores or the live-connector gate.
   - **Hard Dual `L5` Gate for Irreversible External Privileges:** Registering or promoting any connector to `ledger_authority="authoritative"`, OR elevating `company.external_effect_policy.{external_commit, financial_commit}` to `"allow"` (via `PATCH /v1/admin/config` or staged `config.stage_patch`), fails closed (`409 precondition_failed`) below `L5` unless an authorized Board principal supplies `override_readiness_gate=true` and a non-empty `override_reason` (`>= 5` chars), synchronously writing an immutable `audit_log` row (`connector.authoritative_readiness_override` or `config.effect_policy_readiness_override`) and emitting an `operational_signals(category='readiness')` signal.
   - One-click **Assign Readiness Fix** (`POST /v1/admin/readiness/assign-fix`) creates an idempotency-keyed remediation `WorkItem` (`readiness-fix:<check_id>`) assigned to the executive lead.
3. **Company Effectiveness v2 (`company/intelligence/effectiveness.py`, upgrading `company.scorecard`):**
   - Pushes `since_ns` window filters into SQL queries behind mandatory `CoverageAccumulator` (`complete | partial | unknown`) reporting and appends four pure-SQL (`$0`) views while preserving all baseline scorecard fields:
     - `throughput`: Cycle Time (`p50`/`p90`), Autonomy Ratio, Cost per Verified Outcome (`met`/`exceeded`), and Deliverable Shelf Life (median survival days prior to `missed` outcome or hotfix/rollback `follows_up`).
     - `strategic_output`: Deterministic shift classification across 8 domain-neutral **Company Intents** plus `CHARTER.md` alignment note and `noise_ratio`.
     - `attribution`: Daily cash spend from `usage_records`, initiative ROI via **exact deduplicated union of `shift_id`s** across the initiative and all recursive descendants (including review, retry, and Dreaming entries), and `outcome_attribution` rollups.
     - `router_and_cache`: Prompt cache hit ratio and spend/token breakdown grouped by `usage_records.router_reason`.
4. **Qualitative Signals & 7-Day Rolling RSI Loop (`company/intelligence/signals.py`, `:8080 /v1/admin/signals*`):**
   - Invoked post-settlement without ever failing shift completion. Clean succeeded shifts exit the `$0` anomaly gate (`is_anomalous_shift`) immediately with zero signals and zero semantic classifier calls.
   - Anomalous shifts extract scrubbed **Friction** (`context_churn`, `backtracking`, `charter_drift`, `connector_friction`, `policy_stall`, `elicitation_loop`) and **Delight** (`error_recovery`, marked `crystallize_skill_candidate=true` for Stage-2 `SKILL.md` promotion).
   - When `>= 3` distinct anomalous shifts within a rolling 7-day window match identical `(root_cause, resource_ref)`, `SignalService` upserts ONE deduplicated `operational_signals(category='friction')` cluster and spawns ONE idempotency-keyed, de-identified remediation `WorkItem` storing `remediation_work_id` in `details_json`.

## Rejected Alternatives
- **LLM-Only Readiness Scoring Without Deterministic Structural Probes:** High variance, recurring token cost, and inability to act as a deterministic `409` server-side security gate for live connectors.
- **Allowing Board Custom Criteria to Alter Core L1–L5 Levels:** Risks weakening or gaming the platform's L5 live-connector safety floor.
- **Summing Child `WorkItem` Spend Directly into Parent Initiatives:** Double-counts shifts that touch multiple work items, review rounds, or consolidation entries; deduplicating by `shift_id` union eliminates inflation cleanly.
- **Running Semantic Friction Classification on Every Shift:** Wastes model tokens on clean routine work and penalizes healthy write-test-fix iteration.

## Accepted Trade-Offs
- Without a configured `ReadinessSemanticGrader`, the 8 semantic readiness checks remain `skipped` (excluded from denominator) so core `L1`–`L5` progression works fully offline at `$0`.
- Per-shift friction samples are stored as scrubbed `audit_log(action='signal.friction_sample')` rows to avoid adding a 23rd Core table while preserving append-only auditability across the 7-day rolling window.

## Reconsideration Trigger
Multi-company benchmark aggregation requiring cross-instance warehouse tables, or shift volumes exceeding single-instance SQLite window query limits where pre-aggregated materialized rollups become necessary.
