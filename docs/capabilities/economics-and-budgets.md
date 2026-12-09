# Economics & Budgets

**Purpose:** Maintain audit-grade corporate financial books, separate variable AI compute spend from fixed subscriptions, enforce hard spending limits fail-closed, and reconcile external financial settlements without domain-specific tables inside Core.

---

## 1. Corporate Double-Entry General Ledger

Core owns three immutable accounting tables (`foundation/storage/schema_ledger.py`):

| Table | Responsibility | Hard Invariants |
|---|---|---|
| **`ledger_accounts`** | Chart of accounts (`asset`, `liability`, `equity`, `revenue`, `expense`) with explicit `currency` and `minor_exponent` (USD default `6`, i.e., micro-dollars). | Balances are always derived from `ledger_entries`—never stored as mutable balance columns. |
| **`ledger_transactions`** | Atomic posting header (`status IN ('posted', 'pending', 'voided')`, `idempotency_key`, `source_ref`, optional `reversal_of_tx_id`). | Re-submitting an existing `idempotency_key` returns the original transaction idempotently. |
| **`ledger_entries`** | Append-only debit/credit legs (`amount_minor` 64-bit integer). | `SUM(debit) == SUM(credit)` per currency enforced atomically inside every write `UnitOfWork`; zero floating-point money; zero `UPDATE`/`DELETE`. |

### Explicit `ledger_authority` Finance Isolation (`company/ledger/guards.py`)
- Only registered connectors with `ledger_authority == "authoritative"` may emit `financial.settled` events or back external ledger postings.
- Non-authoritative connector settlements are automatically rewritten at ingress: `ledger_authority == "simulated"` rewrites `financial.settled` to `simulated_settlement`, and `ledger_authority == "none"` rewrites `financial.settled` to `non_ledger_settlement`.
- `ledger.post` fails closed (`403 non_authoritative_connector_ledger_denied`) if a posting references a non-authoritative (`none`/`simulated`), unregistered, or unknown connector/outbox reference.

### Domain-Neutral Settlement & Three-Bucket Reconciliation
- External financial connectors emit a single neutral event schema (`connector.<name>.financial.settled`: `idempotency_key`, `external_ref`, `kind IN ('revenue', 'fee', 'transfer', 'refund')`, `currency`, `minor_exponent`, `amount_minor`, `settled_at_ns`, `summary`).
- Unrealized or volatile external state (live quotes, open positions) NEVER posts to the General Ledger; it renders via Read-Through [App Views](../extend/app-views.md).
- Finance employees reconcile via `sourdough_client` (`financial-reconciliation` skill) into strictly **three discrepancy buckets**:
  1. `unmatched_internal` (in `connector_outbox` or `pending` ledger tx, missing externally -> escalate, never auto-void `outcome_unknown`),
  2. `unmatched_external` (settled externally, missing in ledger -> post with deterministic `idempotency_key = "ext:<connector>:<external_ref>"`),
  3. `amount_mismatch` (append immutable compensating adjustment referencing `source_ref`, never mutate history).

---

## 2. AI Usage Metering & Dual Budget Thermostat

- **Shift-Settled `usage_records`:** Plane 1's `:8000 /v1/llm/*` proxy meters input, output, cached-read, and cache-write tokens and computes integer `cost_usd_minor` from declarative `llm.rate_cards` in `config.json`. Records strictly separate `billing_mode="api_usage"` (variable compute posted to AI expense) from `billing_mode="subscription"` (usage tracked without double-counting fixed subscription invoices).
- **Dual Daily Caps (`company/budgets.py`):** Enforces both **USD** and **token** daily ceilings at company-wide and per-agent scopes (`budgets.company_daily_usd_minor`, `budgets.company_daily_tokens`, `budgets.agent_daily_*`). Hot-path `check_turn()` performs zero disk reads (`ConfigManager.current_config()` `(mtime_ns, size)` cache) and zero per-turn SQL `SUM()` queries—seeding UTC-day totals once at boot/midnight from `LedgerStore` and tracking settled + in-flight spend in O(1) RAM counters with generation fences. Per-agent overrides persist atomically in `agents.budget_override_json` inside the same write `UnitOfWork` as `agent.update` (importing legacy `config.json` `budgets.agent_overrides` once idempotently at startup).
- **Fail-Closed Enforcement & Resume Semantics:**
  - **Company-wide breach:** Rejects further LLM turns (`429`), engages `company:all` pause **without** an automatic expiry, logs an audit entry, and requires **manual Board resume** (`sourdough resume company:all`) after reviewing or raising the ceiling.
  - **Per-agent breach:** Rejects further LLM turns (`429`), engages an `agent:<id>` pause with an automatic **UTC midnight expiry** (`auto_resume_at_ns`), and can also be lifted immediately when Board or an authorized supervisor grants a bounded per-agent override.

---

## 3. Per-Mission Delivery Budgets, 80% Soft Wrap-Up & Shift-Sticky Routing

- **Per-Mission Delivery Budgets (`company/mission_budgets.py`):** Any `WorkItem` or `initiative` may specify optional `budget_usd_minor`, `budget_tokens`, and `budget_max_shifts` caps (assignees cannot raise or clear their own caps; `403 PolicyDeniedError`). Spend rolls up across the full descendant subtree via deduplicated `shifts.work_id -> usage_records` (`COUNT(DISTINCT shift_id)` prevents double-counting). Reaching 100% of any mission or ancestor cap halts new shift dispatch cleanly (dead-lettering the inbox batch, stamping a deduplicated `system` escalation entry, and emitting `company.health_alert` without looping).
- **Provider-Agnostic 80% Soft Wrap-Up (Zero KV-Cache Break):** Plane 1 NEVER mutates LLM proxy request bodies mid-shift. When mission (settled + live in-flight shift usage) or daily utilization reaches `>= 80%` (including the final allowed shift of `budget_max_shifts`), Plane 1 upserts a deduplicated `operational_signals(category='budget', severity='warning')` notice and delivers soft wrap-up guidance with exact remaining budget through **(a)** shift-start `wake_context.py` (`## Budget Pressure`) and **(b)** mid-shift `ActionGateway` responses (`meta.budget_notice` on `ActionCallResult`). The 100% company daily hard cap in `:8000 /v1/llm/*` remains strictly non-bypassable.
- **Shift-Sticky Cache-Aware Model Routing (`company/dispatch/routing.py`):** `CompanyDispatcher` evaluates `select_shift_execution_profile(...)` **once** at shift start from `(agent profile, is_consolidation, work_kind, escalation_count)` while enforcing immutable `(adapter, provider)` compatibility—never switching models mid-shift inside `llm.py`—and logs the decision tag durably in `usage_records.router_reason`.
- **Double-Count-Free Effectiveness v2 ROI & Cache Reporting:** `company.scorecard` (`company/intelligence/effectiveness.py`) computes daily cash spend, deduplicated `shift_id`-union initiative and outcome attribution, and prompt-cache/router-reason breakdowns with explicit `CoverageAccumulator` reporting (see [Effectiveness & Signals](effectiveness-and-signals.md) and [D-14](../engineering/decisions/D-14-readiness-effectiveness-rsi.md)).
