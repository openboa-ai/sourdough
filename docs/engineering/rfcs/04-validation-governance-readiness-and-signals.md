# RFC 04: Domain-Agnostic Validation, Dual-Direction Governance, Company Readiness, Effectiveness v2 & Qualitative Signals

- **Status:** Proposed
- **Target Schema Impact:** **2 new Core tables (`#20: approval_requests`, `#22: operational_signals`)** + additive columns on `work_items`, `policy_statements`, `usage_records` -> **22 total Core tables** (extending the live 20-table Core schema that includes `artifacts`).
- **Owning Wiki Pages (on merge):** `capabilities/{company-readiness,missions-and-validation,effectiveness-and-signals,economics-and-budgets}.md`, `security/governance-and-policy.md`, `extend/model-providers.md`, `reference/schema-and-config.md`, `decisions/D-04`, `decisions/D-06`, new `decisions/D-14-readiness-effectiveness-rsi.md`.

---

## 1. Purpose & Problem Statement

To operate as a true domain-agnostic **Company Factory**—not merely a coding-agent runner—Sourdough must close three institutional loops:

1. **Pre-Autonomy Readiness Loop:** Objectively measure whether the company environment (charter, verification, connectors, security, budgets, memory, work discipline, runtime) is ready for unattended operation and gate `environment="live"` external authority on verified maturity.
2. **Domain-Agnostic Validation & Dual-Control Execution:** Enforce unforgeable completion checks on **non-code** deliverables (financial closes, connector state, operational milestones) alongside code branches, support `require_approval` / staged governance changes without weakening non-escalation, cap per-mission spend cleanly, and route models shift-stickily without destroying prompt caches.
3. **Post-Execution Effectiveness & Qualitative Signals Loop:** Measure verified throughput, strategic intent alignment, and double-count-free ROI attribution, and turn recurring operational friction into prioritized remediation work automatically.

---

## 2. Target Architectural Contracts

### 2.1 Domain-Agnostic Validation-First (`company/work/validation.py`) & Information Wall
Add nullable `work_items.{validation_spec_json, validation_status}` (0 new tables) and a narrow 5-kind `AssertionVerifier` Protocol:

| Verifier `kind` | Deterministic Plane 1 Check & Security Invariant |
|---|---|
| `repo_check` | Wraps `SandboxBranchVerifier` (`default_branch:.sourdough/checks.json`, bound to `(commit_sha, checks_manifest_sha256)`). Supports held-out verification oracles under `.sourdough/oracles/**` (Board-protected, unreadable by implementer shifts, returning clustered diagnostics only — **Two-Way Information Wall**). |
| `state_query` | Typed read-model DSL (zero arbitrary SQL): `children_all_done`, `artifact_present(kind, min_count)`, `outbox_confirmed(action)`. |
| `ledger_invariant` | Double-entry assertions: `trial_balance_zero`, `tx_posted(source_ref)`, `account_balance_gte`. |
| `connector_probe` | Invokes strictly OS-owned `read_only=True` connector action/view (`resolve_effective_read_only == True`) via `ConnectorHttpPool` + bounded dot-path predicate. |
| `human_gate` | Verifies an approved `approval_requests` row with Separation of Duties (`decided_by != assignee_id`). |

- **Tamper-Proof Ownership:** Once attached, `work_items.validation_spec_json` is **immutable to `assignee_id`** (only `created_by`, `reviewer_id`, supervisor holding `work.validation.manage`, or Board may alter it, audited). Enforced before ANY transition to `done` (`company.publish` and `work.update(status="done")`). Receipts persist as unforgeable `work_entries(author_id="system", kind="verification")`.

### 2.2 Dual-Direction Governance: 6-Step `require_approval` Lattice & `StageConfigChanges`
- **Two-Direction Managed Controls:** Separate **Hard Controls (Top-Down, Non-Weakening: Board > Executive > Role)** (`denied_actions`, `allow_live_connectors`, `boundary` bindings, `protected_paths`, `budgets.company_*`, `sandbox`, `pace_caps`, `require_verification_for_merge`) from **Operating Defaults (Bottom-Up, Clamped by Hard Controls)** (`execution_profile`, `reasoning_effort`, `max_turns`, `dreaming_cadence`). Permit `/repo/.sourdough/policies/*.json` to declare inline `expect_allow` / `expect_deny` unit assertions verified by `pre-receive`.
- **New Core Table `#20: approval_requests`:**
  `(approval_id, requester_id, action, resource, args_redacted_json, payload_json [NULL for external connectors], args_hash, preview_json, work_id FK, required_approver, status IN ('pending', 'approved', 'rejected', 'expired', 'executed', 'failed'), decided_by, decision_note, expires_at_ns, consumed_at_ns, executed_at_ns, created_at_ns)`.
- **Corrected 6-Step Monotonic Lattice (`deny > require_approval > allow > default_deny`):**
  1. `company_guardrail_deny` -> DENY
  2. `company_guardrail_live_denied` -> DENY
  3. `explicit_deny` -> DENY
  4. `boundary_not_allowed` (every active boundary must match `allow | require_approval`) -> DENY
  5. `default_deny` (at least one active grant must match `allow | require_approval`) -> DENY
  6. `approval_required` (if any matching boundary or grant has `effect="require_approval"` without a valid single-use approved `approval_id` matching `(actor_id, action, resource, args_hash)`) -> `REQUIRE_APPROVAL`; else `ALLOW`.
  - Update `delegation.py` so a delegator holding `require_approval` cannot delegate unconditional `allow`, and non-Board approvers cannot approve actions exceeding their own policy boundary.
- **Non-Blocking Secret-Safe Execution Split:**
  - *Local secret-free Core actions (`config.stage_patch` / `StageConfigChanges`, `agent.hire`, `policy.upsert`):* Execute atomically inside the approval decision handler under original CAS (`base_hash`/`expected_version`, `< 10ms`) -> `status='executed'`.
  - *External connector actions (`connector.<name>.<act>`):* Never store raw secrets in SQLite and never block Board HTTP. Approval sets `status='approved'` and wakes requester via `approval.decided`; `ActionGateway` validates `args_hash` and atomically stamps `consumed_at_ns` before normal outbox dispatch.

### 2.3 Per-Mission Delivery Budgets, 80% Soft Wrap-Up & Shift-Sticky Model Routing
- **Per-Mission Delivery Budgets:** Add nullable `work_items.{budget_usd_minor, budget_tokens, budget_max_shifts}` rolled up across `initiative` subtrees via `shifts.work_id -> usage_records`.
- **Provider-Agnostic Soft Wrap-Up (`>= 80%`, Zero KV-Cache Break):** Never mutate LLM proxy request bodies mid-shift. Emit an `operational_signals(category='budget')` notice and deliver wrap-up guidance via **(a)** shift-start `wake_context.py` (`## Budget Pressure`) and **(b)** mid-shift `ActionGateway` (`_budget_notice` on `ActionCallResult`). Keep the **100% company hard cap strictly non-bypassable**.
- **Shift-Sticky Cache-Aware Model Routing (`company/dispatch/dispatcher.py`):** Select model/profile once at shift start based on `(role/profile, work_kind, intent, escalation_count)`—never switching models mid-shift inside `llm.py`—and log `usage_records.router_reason`.

### 2.4 Layer 5 Intelligence (`company/intelligence/` + `#22: operational_signals`)
- **New Core Table `#22: operational_signals`:**
  `(signal_id, category IN ('alert', 'readiness', 'budget', 'connector', 'friction', 'delight'), severity IN ('info', 'warning', 'danger'), dedupe_key [partial unique where status != 'resolved'], resource_ref, status IN ('open', 'acked', 'resolved'), summary, details_json, detected_at_ns, updated_at_ns, acked_by, resolved_at_ns)`.
- **Company Readiness (`company/intelligence/readiness.py`, action `company.readiness`):**
  - **8 Domain-Neutral Pillars:** (1) Charter, Authority & Protected Boundaries; (2) Verification & Independent Review Gates; (3) Connector & Egress Hygiene; (4) Observability, Health & Alerting; (5) Economics, Budgets & External Pace Controls; (6) Institutional Memory & Skill Hygiene; (7) Work Discovery, Decomposition & Validation Discipline; (8) Runtime & Portability Sovereignty.
  - **5 Gated Levels (`Level N-1 >= 80%` unlocks `Level N`):** L1 Bootstrapped -> L2 Sandboxed -> **L3 Standardized** *(24/7 unattended floor)* -> **L4 Optimized** *(multi-day autonomous missions)* -> **L5 Live-Ready**.
  - **Hard L5 Gate for `environment="live"` Connectors:** Registering or promoting any connector to `environment="live"` below Readiness L5 fails closed with **`409 precondition_failed`**, overridable ONLY by an explicit Board request carrying `override_readiness_gate=true` and `override_reason` (recorded synchronously in `audit_log` and `operational_signals`).
  - **Hybrid Low-Variance Evaluation:** ~70% `$0` deterministic structural probes (`0.0%` variance) from SQLite/Git/connectors + ~30% semantic checks graded by a lightweight model **grounded in the immediately preceding saved Readiness report** (`artifacts(kind='report')`) to keep score variance `< 1%`. Supports 3 states (`passed | failed | skipped`), 2 scopes (`company` vs. `entity`), optional Board custom criteria (scored separately from core L1–L5), and one-click **"Assign Readiness Fix"** `WorkItem` creation with post-merge re-scoring.
- **Company Effectiveness v2 (`company/intelligence/effectiveness.py`, upgrades `company.scorecard`):**
  - Push window filters and aggregations into SQL with mandatory **`CoverageAccumulator` (`complete | partial | unknown`)**.
  - Four pure-SQL (`$0`) views:
    1. *Throughput:* Cycle Time (`p50`/`p90`), Autonomy Ratio (`actions / board_elicitations`), Cost per Verified Outcome (`met`/`exceeded`), **Deliverable Shelf Life** (median days surviving without rollback/hotfix/`missed`);
    2. *Strategic Output & Intent Drift:* Classify work/shifts across 8 domain-neutral **Company Intents** (`core_value_delivery`, `research_and_experimentation`, `quality_and_verification`, `ops_and_maintenance`, `org_and_tooling`, `incident_recovery`, `governance_and_compliance`, `noise_or_thrash`) and compare against `CHARTER.md` objectives;
    3. *Double-Count-Free Attribution:* Daily cash spend from `usage_records`; Initiative/Deliverable ROI via **deduplicated union of `shift_id`s** across child works, reviews, retries, and Dreaming (keyed by immutable `work_id`/`connector_id`), plus `outcome.attribution` rollups;
    4. *Router & Cache Efficiency:* Prompt cache hit rate and shift-sticky routing cost savings.
- **Qualitative Friction & Delight Signals (`company/intelligence/signals.py` + `consolidation.py`):**
  - Strictly `$0` on clean shifts; run budget-capped scrubbed classifier only on **anomalous shifts** (high-step, failed, reopened, multi-review, thrashing, or high-cost).
  - Extract **Friction** (`context_churn`, `backtracking`, `charter_drift`, `connector_friction`, `policy_stall`, `elicitation_loop` + `root_cause`, excluding healthy write-test-fix iteration) and **Delight** (prioritizing verified `error_recovery` trajectories for Stage-2 `SKILL.md` crystallization).
  - Rolling 7-day clustering (`>= 3` shifts on identical `(root_cause, resource_ref)`) persists an `operational_signals(category='friction')` cluster and spawns a de-identified remediation `WorkItem` for the executive lead -> SoD merge -> verified by friction drop in the next Effectiveness window.

---

## 3. Acceptance Oracles

1. **Non-Code Validation Enforcement:** Non-code `WorkItem` with `ledger_invariant` + `connector_probe` + `human_gate` blocks `status="done"` until Plane 1 records `author_id="system"` verification; assignee attempting to clear `validation_spec_json` is denied (`403`).
2. **Monotonic `require_approval` Security:** Actor with zero grant cannot trigger approval requests; delegator holding `require_approval` cannot delegate `allow`; `StageConfigChanges` executes atomically under CAS on approval; connector approval never blocks Board HTTP or stores secrets in SQLite.
3. **Readiness L5 Hard Gate:** Promoting a connector to `live` at L4 returns `409 precondition_failed`; explicit Board `override_readiness_gate=true` succeeds and writes an immutable `audit_log` entry.
4. **Anti-Double-Counting Attribution:** Parent Initiative with overlapping child/review/retry shifts reports exact deduplicated `shift_id` union spend and honest `coverage_status`.
5. **Signal-to-Fix RSI Loop:** Three simulated anomalous shifts hitting the same `(root_cause, resource_ref)` emit one deduplicated `operational_signals` cluster and create one scoped remediation `WorkItem`.
