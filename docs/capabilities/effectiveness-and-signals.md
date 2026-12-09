# Effectiveness & Signals

**Purpose:** Measure whether an autonomous organization converts budget and compute into verified, durable outcomes—and convert recurring operational friction into institutional learning and structural fixes rather than silent token burn.

---

## 1. Company Effectiveness v2 (`company.scorecard`, `company/intelligence/effectiveness.py`)

`company.scorecard` (`src/sourdough/company/scorecard.py` + `src/sourdough/company/intelligence/effectiveness.py`) computes `$0` pure-SQL operational metrics for the company or a single employee over a configurable lookback window (`days`, default `7`, max `90`) with SQL-pushed `since_ns` filters and mandatory **`CoverageAccumulator`** reporting (`complete | partial | unknown`, with `0` observations finalizing to `unknown`):

### Baseline Execution Metrics
- **Shift Throughput & Health:** Total shifts, completed vs. failed shifts, `no_op` shift ratio (computed from permanent shift-wide counters independent of the 128-entry trace ring buffer), and error breakdowns.
- **AI Compute Cost & Token Volume:** Settled USD minor units (`billing_mode="api_usage"`), input/output/cached tokens, direct work tokens, and all-in tokens per completed work item.
- **Collaboration & Governance Friction:** Policy denial counts from `audit_log`, first-pass review rate, review feedback rounds, escalations, and elicitation turnaround.
- **Work Completion & Outcomes:** Completed work items and `outcome_status` counts (`exceeded`, `met`, `missed`, `mixed`, `pending`, `none`).

### Four Pure-SQL (`$0`) Effectiveness v2 Views
1. **`throughput`:**
   - **Cycle Time (`cycle_time_p50_s`, `cycle_time_p90_s`):** Median and p90 seconds from `created_at_ns` to `completed_at_ns` on completed deliverables in window.
   - **Autonomy Ratio (`autonomy_ratio`):** Succeeded shifts divided by `board_elicitations` (returning `float(succeeded_shifts)` when zero board elicitations occurred).
   - **Cost per Verified Outcome (`cost_per_verified_outcome_minor`):** Total `api_cost_minor` divided by works achieving `outcome_status IN ('met', 'exceeded')`.
   - **Deliverable Shelf Life (`deliverable_shelf_life_days`):** Median survival days of completed deliverables prior to being marked `missed` or superseded by a hotfix/rollback `follows_up` work item.
2. **`strategic_output` (8 Domain-Neutral Company Intents & Charter Alignment):**
   - Classifies settled shifts across 8 neutral intents: `core_value_delivery`, `research_and_experimentation`, `quality_and_verification`, `ops_and_maintenance`, `org_and_tooling`, `incident_recovery`, `governance_and_compliance`, and `noise_or_thrash`.
   - Reports per-intent `count`, `share`, `tokens`, and `api_cost_minor`, overall `noise_ratio`, and `charter_alignment_note` comparing completed deliverables against `CHARTER.md` terms.
3. **`attribution` (Double-Count-Free Attribution):**
   - `daily_cash_spend_minor` and `daily_spend_by_day` summed directly from `usage_records`.
   - `initiatives`: For every active `initiative` (or root parent work item), computes the **exact deduplicated union of `shift_id`s** across the initiative, all recursive descendants, and any review/retry/Dreaming `work_entries.shift_id` referencing that subtree—summing `usage_records` strictly ONCE per unique `shift_id` so overlapping shifts are never double-counted.
   - `outcome_attribution`: Deduplicated work counts, unique shift counts, tokens, and API cost grouped by `outcome_status`, paired with explicit `coverage`.
4. **`router_and_cache`:**
   - Global `cache_hit_ratio` (`total_cached_tokens / total_input_tokens`) plus per-`router_reason` breakdown (`records`, `requests`, `input_tokens`, `output_tokens`, `cached_tokens`, `api_cost_minor`, `cache_hit_ratio`).

---

## 2. Operational Signals & 7-Day Qualitative RSI Loop (`company/intelligence/signals.py`)

Core table **`#22: operational_signals`** provides a unified, deduplicated operational signal store (`category IN ('alert', 'readiness', 'budget', 'connector', 'friction', 'delight')`, `severity IN ('info', 'warning', 'danger')`, `status IN ('open', 'acked', 'resolved')`, partial unique index on active `dedupe_key WHERE status != 'resolved'`), exposed to operators at `:8080 GET /v1/admin/signals`, `POST /v1/admin/signals/{signal_id}/ack`, and `POST /v1/admin/signals/{signal_id}/resolve` with Board authorization and synchronous `audit_log` recording:

- **Strictly `$0` Anomaly Gate (`is_anomalous_shift`):** Wired post-settlement into `CompanyDispatcher` without ever failing shift settlement. Clean succeeded shifts exit immediately at `$0` with zero signals and zero semantic classifier calls, avoiding false penalties on healthy write-test-fix iteration.
- **Qualitative Extraction (`classify_shift_signals`):** On anomalous shifts (non-succeeded status, high LLM requests/token burn, policy denials/thrashing, repeated review feedback/escalations/elicitations, or verified recovery), extracts scrubbed **Friction** (`context_churn`, `backtracking`, `charter_drift`, `connector_friction`, `policy_stall`, `elicitation_loop` with normalized `(root_cause, resource_ref)`) and **Delight** (`error_recovery`, marked `crystallize_skill_candidate=true` for Stage-2 `SKILL.md` promotion). An optional budget-capped `SemanticShiftClassifier` receives strictly scrubbed shift bundles and fails closed to deterministic signals on error.
- **Rolling 7-Day Clustering & Automated Remediation:** Per-shift scrubbed friction samples deduplicate cleanly; whenever `>= 3` distinct anomalous shifts in the rolling 7-day window match identical `(root_cause, resource_ref)`, `SignalService`:
  1. Upserts ONE deduplicated `operational_signals(category='friction', severity='warning', dedupe_key='friction:cluster:<root_cause>:<resource_ref>')` with de-identified `shift_count` and `sample_shift_ids`;
  2. Spawns ONE idempotency-keyed, de-identified remediation `WorkItem` assigned to the active executive lead and stores `remediation_work_id` in `details_json`. Subsequent shifts update the cluster count without duplicating work; resolving the cluster resets the rolling clustering window cleanly.

---

## 3. Three-Stage Adaptive Memory Consolidation (Dreaming)

`agent/consolidation.py` and `company/dispatch/consolidation.py` close the per-employee learning loop:

- **Idle `$0` Skip:** Scheduled `memory.consolidation_due` shifts skip immediately with zero LLM spend if the employee had no new activity since the last consolidation cursor.
- **Adaptive Triggering:** Elevated failure, outcome-miss, or `error_recovery` delight signals feed directly into consolidation and reusable skill promotion.
- **Three Stages:**
  1. Distill recent `AgentStateDir` session digests into concise institutional notes under `/repo/agents/<id>/memory/`.
  2. Promote durable procedures into `/repo/agents/<id>/MEMORY.md` (`<= 200 lines / 16 KiB`) or reusable `.agents/skills/<name>/SKILL.md`.
  3. Enforce secret scrubbing (`Redaction Gate`) and anti-wipeout protection (`> 50%` deletion diverts automatically to a `consolidation-review/<id>/<shift>` branch instead of `main`), then reset the warm session.

See **[D-14](../engineering/decisions/D-14-readiness-effectiveness-rsi.md)** for full decision rationale.
