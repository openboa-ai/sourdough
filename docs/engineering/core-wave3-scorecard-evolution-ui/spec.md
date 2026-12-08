# Wave 3: Quantitative Scorecard, Plane 1 Verification Gate, Adaptive Evolution, Dual Budget Thermostat & Board Client UI (`REQ-CW3-01`..`REQ-CW3-05`)

Document Class: **Scoped Change Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../../SPEC.md) · [Core OS Design](../core-os-design.md) · [Agent Design](../agent-design.md) · [Client Design](../client-design.md) · [Code Standards](../code-standards.md)

---

## 1. Intent & Architectural Decision Lenses

Wave 3 closes the quantitative observability, verifiable quality, adaptive self-evolution, economic safety, and operator control loops for an autonomous, domain-agnostic company without adding any new Core SQL tables or top-level client sidebar tabs.

| Lens | Wave 3 Design Choice |
|---|---|
| **Truth & Ownership** | `shifts.no_op` persists exact no-op outcomes on the existing `shifts` table (Alembic `0007`, still 19 Core tables). `company.scorecard` aggregates strictly from authoritative SQL tables (`shifts`, `usage_records`, `audit_log`, `work_items`, `work_entries`). `BudgetConfig` lives on `RuntimeConfig.budgets` with atomic CAS persistence via `ConfigManager`; `PauseState.auto_resume_at_ns` lives in external `pause_state.json`. |
| **Depth & Entanglement** | Zero cross-imports across Tier 1 packages (`company/`, `runtime/`, `agent/`, `external/`). Plane 1 branch verification (`runtime/repos/verify_branch.py`) crosses into `PublishCoordinator` (`company/collab/publish.py`) through a narrow DIP Protocol (`BranchVerifier` in `foundation/contracts/repos.py`). Budget enforcement (`company/budgets.py`) crosses into `LlmProxyService` (`runtime/proxy/llm.py`) through a narrow DIP Protocol (`BudgetGuard` in `foundation/contracts/proxy.py`). |
| **Trust & Control Loop** | Verification manifests are ALWAYS loaded from `default_branch:.sourdough/checks.json` (never from candidate `work/*` branches) and executed in an isolated ephemeral `access="ro"` sandbox, writing `author_id="system"` verification entries that agents cannot forge. Specialists read only their own scorecard (`is_self=True`). Supervisor subordinate budget raises are forbidden for self-raises, require explicit `reason` + valid `work_id`, and are strictly clamped to the Board's `company_daily_*` ceiling. |
| **Failure, Bounds & Recovery** | Every scorecard query and digest is strictly bounded (`LIMIT`, `<= 2 KiB` Institutional Pulse). Per-agent daily budget breaches pause `agent:<id>` with automatic `UTC midnight` resume (`auto_resume_at_ns`); company-wide hard ceiling breaches engage persistent `company:all` pause requiring manual Board resume. All time-dependent checks use injected `Clock`. |
| **Independent Verification** | Deterministic `$0` contract/unit/boundary tests cover migration idempotency, scorecard math & ABAC, forged vs Plane 1 system verification entries, outcome-loop auto-scheduling, adaptive dreaming triggers, Tier-2/3 skill hygiene, UTC-midnight auto-resume & subordinate raise bounds, and React Vitest + Yogurt drift gates for the Board Client UI. |

---

## 2. Normative Requirements

### `REQ-CW3-01` — Quantitative Observability & SQL-Native `company.scorecard` (26th Core Action)
- `shifts` MUST persist `no_op` (`INTEGER`/`BOOLEAN`, default `0`/`false`) via idempotent Alembic migration `0007_shift_no_op.py` (`down_revision = "0006_connector_actions_and_stream"`), threaded end-to-end from `ShiftExecutionResult.no_op` through `ShiftSettlementRequest`, `SchedulerStore.finish_shift`, `ShiftRecord`, and admin shift serialization.
- `ActionGateway` MUST synchronously record an `audit_log` entry (`outcome="denied"`, `reason_code="thrashing_detected"`) whenever `_ToolRepeatGuard` raises `ThrashingDetectedError`.
- Core Action Catalog MUST expose `company.scorecard(agent_id?: str, window_days: int = 7)` (26th Core action, 0 new tables), computing per-agent and company-wide metrics strictly from existing tables:
  - Execution reliability: `shifts_total`, `shifts_succeeded`, `shift_success_rate`, `error_counts_by_code`, `noop_shifts`, `noop_ratio`.
  - Token & cost efficiency: `total_llm_requests`, `avg_llm_requests_per_shift`, `total_input_tokens`, `total_output_tokens`, `total_cached_tokens`, `cache_hit_ratio`, `api_cost_minor`, `direct_work_tokens`, `all_in_tokens_per_completed_work`.
  - Governance & loop hygiene: `policy_denials`, `thrashing_count`.
  - Delivery, peer-review & outcome quality: `works_completed`, `first_pass_review_rate`, `avg_review_rounds`, `escalation_rate`, `outcome_verdicts`, `reviews_completed`, `changes_requested_rate`, `post_merge_miss_rate`, `elicitation_turnaround_s`.
- `company.scorecard` MUST supply `{"target_agent_id", "is_self"}` ABAC context (supporting `"self"` alias). Founding `specialist-contributor-*` policies MUST restrict `company.scorecard` to `is_self=True` while Executive, Finance, Independent Reviewer, and Board roles retain company-wide visibility.

### `REQ-CW3-02` — Plane 1 Unforgeable Verification Gate & Outcome-Loop Auto-Close
- `.sourdough/checks.json` MAY declare `"require_verification_for_merge": true` (default `false`).
- When `default_branch:.sourdough/checks.json` enables `require_verification_for_merge`, `PublishCoordinator.publish(mode="merge", dry_run=False)` MUST resolve the branch head `commit_sha` and verify that an authoritative `work_entries(kind="verification", author_id="system")` record with `passed=True` exists for that exact `commit_sha`—or execute the injected `BranchVerifier` (using `default_branch:.sourdough/checks.json` inside an isolated ephemeral `access="ro"` sandbox), persist the authoritative `author_id="system"` verification entry on the linked `work_id`, and fail closed (`PreconditionFailedError`) if checks fail or no verifier is wired. Agent-authored `kind="verification"` entries MUST NOT satisfy this gate.
- `work.create` and `work.update` MUST accept optional `outcome_review_after_seconds: int | None` (positive relative delay). `CompanyConfig.default_outcome_review_seconds` (default `86400`, `0` disables) MUST auto-populate `outcome_review_at_ns` and schedule the idempotent `work.outcome_due` timer whenever a work item with non-empty `expected_outcome` transitions to `done` without an explicit review timestamp.

### `REQ-CW3-03` — Adaptive Dreaming, Tier-2/3 Skill Hygiene, Institutional Pulse & Founding Org Skills
- Post-shift settlement MUST adaptively enqueue an idempotent `memory.consolidation_due` event when an agent accumulates `>= 3` new outcomes, `>= 2` new feedback items, or `>= 10` new non-`no_op` shifts since its last consolidation cursor (without duplicating an already queued/running consolidation trigger). Consolidation wake context MUST include a compact 7-day self-scorecard summary.
- Git `pre-receive` (`pre_receive.py` + `skill_gate.py`) MUST inspect both Tier-3 (`.agents/skills/**`) and Tier-2 (`agents/<id>/.agents/skills/**`) skill files: rejecting secrets and prompt-override patterns on both tiers, rejecting hardcoded private desk paths on Tier-3, and requiring valid YAML frontmatter (`name` + `negative_triggers`, plus `source_refs` recommended) on pushed `SKILL.md` files.
- `WakeContext` MUST inject a bounded (`<= 2 KiB`) **Institutional Pulse** (2-line 7-day self scorecard, compact `CHARTER.md` summary, up to 3 recent company outcomes, and `/repo/company/CONTEXT.md` pointer) ONLY on `ops` and `consolidation` scopes—NEVER on `work-*` scopes (preserving KV prompt cache stability).
- `templates/founding/.agents/skills/` MUST include domain-neutral `org-architecture/SKILL.md` and `org-retro/SKILL.md`.

### `REQ-CW3-04` — Dual USD + Token `BudgetConfig` Thermostat (UTC Auto-Resume & Audited Supervisor Raise)
- `RuntimeConfig.budgets` (`BudgetConfig`, live-reloadable) MUST support generous practical defaults:
  - `enabled: bool = True`
  - `company_daily_usd_minor: int = 200_000_000` (`$200/day`)
  - `company_daily_tokens: int = 100_000_000` (`100M tokens/day`)
  - `agent_daily_usd_minor: int = 50_000_000` (`$50/day`)
  - `agent_daily_tokens: int = 30_000_000` (`30M tokens/day`)
  - `agent_overrides: dict[str, AgentBudgetOverride]`
- `BudgetGuard` (`company/budgets.py`) MUST combine SQL settled `usage_records` since UTC midnight (`[00:00Z, next 00:00Z)`) with live in-flight `ShiftUsageTracker` totals via injected `Clock` before each LLM proxy turn:
  - Company hard ceiling breach: engage persistent `company:all` pause (`auto_resume_at_ns=None`), emit `company.health_alert(kind="company_budget_exceeded")`, return HTTP 429 (`budget_exceeded`).
  - Per-agent breach: engage `agent:<id>` pause with `auto_resume_at_ns = next_utc_midnight_ns`, emit `company.health_alert(kind="agent_budget_exceeded")`, return HTTP 429 (`budget_exceeded`).
- `PauseState.auto_resume_at_ns` MUST persist atomically in `pause_state.json`; `OperationalPauseService.resume_expired()` (called periodically by `ControlPlaneOrchestrator` and respected by `is_paused()`) MUST automatically clear expired pauses and record an `audit_log` entry (`reason_code="budget_window_auto_resume"`).
- `agent.update` MUST support optional subordinate budget override fields (`daily_usd_minor`, `daily_tokens`, `work_id`):
  - Enforces existing `agent.update` IAM authority (Board & authorized Executive allowed; Specialists & Finance denied).
  - Non-Board actors MUST NOT raise their own budget (`PolicyDeniedError`), MUST supply non-empty `reason` and an existing `work_id` (`ValidationFailedError`), and MUST NOT exceed the Board's `company_daily_*` ceilings (`PolicyDeniedError`).
  - Persists durably via `ConfigManager`, appends `audit_log(action="agent.budget_override")`, and automatically clears an active `agent_budget_exceeded` pause when the raised cap restores headroom.

### `REQ-CW3-05` — Minimal Board Client UI Upgrades & Bugfixes (0 New Sidebar Tabs, Yogurt 1.0.0 Craft)
- `:8080 GET /v1/admin/overview` MUST expose `active_alerts` (Watchdog alerts, permanent LLM auth re-login alerts, unhealthy connector plugins) and `budget_status` (daily company + per-agent USD/token consumption and UTC reset timestamp). `GET /v1/admin/config` MUST expose boolean-only `secret_presence` (zero secret values).
- Board Client (`apps/client/`) MUST keep its existing 7 top-level sidebar tabs unchanged and deliver 5 targeted upgrades + 2 bugfixes adhering strictly to `@openboa/yogurt` 1.0.0 (`npm run check:yogurt`, `typecheck`, `test`, `build`):
  1. Inline Charter Editor in `CharterAuthorityFullscreen.tsx` (`PUT /v1/admin/repos/file` with optimistic-CAS `expected_blob_sha` & 409 conflict reload) + fix `AppShell.tsx` executive route label to read `company.executive_agent_id`.
  2. Persistent `active_alerts` notices in `AppShell.tsx` `sd-banner-slot` and `SystemPoliciesRecoveryTab.tsx`.
  3. Write-only Provider Credentials rotation card (`PUT /v1/admin/secrets/{key}` + boolean status badges) in `SystemSettingsTab.tsx`.
  4. Routine create/cancel controls (`timer.set`) in `WorkRoutinesView.tsx` and 3-metric Employee Scorecard + daily budget bar in `EmployeeOverviewTab.tsx`.
  5. Daily Budget Guardrails panel (`PATCH /v1/admin/config`, dual USD/token progress bars, UTC reset countdown, per-agent override table) in `FinanceWorkspace.tsx` + fix `AppSettingsPage.tsx` initial `configJson` hydration from `connector.config`.

---

## 3. Acceptance Oracles

- `tests/unit/test_core_wave3_scorecard_evolution.py`: deterministic `$0` verification of `REQ-CW3-01`..`REQ-CW3-04` and admin API projections (`REQ-CW3-05` backend).
- `apps/client/src/__tests__/`: Vitest unit/UI verification for inline Charter CAS editing, alerts banner, credential rotation, routines create/cancel, employee scorecard, budget guardrails, executive label & connector config hydration fixes.
- Mechanical gates: `ruff format --check`, `ruff check`, `mypy --strict`, `pytest -q tests` (including `test_architecture.py`), `npm --prefix apps/client run check:yogurt`, `typecheck`, `test`, `build`, and `reference_guard.py staged`.
