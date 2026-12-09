# D-09: Corporate Double-Entry Ledger, Usage Separation & Dual Budget Thermostat

- **Status:** Active
- **Owning Page:** [Economics & Budgets](../../capabilities/economics-and-budgets.md)

## Context & Forces
Autonomous companies incur real variable API costs, fixed subscriptions, and external financial settlements. Mutable balance counters, floating-point arithmetic, or mixing sandbox test activity with live books inevitably corrupt accounting truth.

## Chosen Boundary
1. **Immutable Double-Entry General Ledger:** `ledger_accounts` (integer minor units, USD exponent `6`), `ledger_transactions` (idempotency-keyed, reversible), and `ledger_entries` (`SUM(debit) == SUM(credit)` enforced in every write UoW; balances always derived).
2. **Usage vs. Subscription Separation (`usage_records`):** Separates `api_usage` variable spend from `subscription` fixed plans to prevent double-counting.
3. **Explicit `ledger_authority` Finance Wall:** Only `ledger_authority="authoritative"` connectors emit `financial.settled` and back corporate ledger postings; `simulated` rewrites to `simulated_settlement`, `none` rewrites to `non_ledger_settlement`, and non-authoritative or unknown references fail closed (`403 non_authoritative_connector_ledger_denied`).
4. **Dual Budget Thermostat, Per-Mission Delivery Budgets & 80% Soft Wrap-Up (`company/budgets.py`, `mission_budgets.py`):** Fail-closed USD and token daily ceilings at company scope (manual Board resume on breach) and per-agent scope (UTC midnight auto-resume or atomic SQLite `agents.budget_override_json` override), enforced with zero-I/O `ConfigManager` caching and O(1) RAM daily counters seeded once per UTC day. Optional per-mission ceilings (`work_items.{budget_usd_minor, budget_tokens, budget_max_shifts}`) roll up via deduplicated `shift_id` subtrees; reaching `>= 80%` emits a deduplicated `operational_signals(category='budget')` notice and delivers provider-agnostic wrap-up guidance via `wake_context.py` and `ActionGateway` (`meta.budget_notice`) without ever mutating LLM proxy request bodies or breaking prompt KV caches.
5. **Shift-Sticky Cache-Aware Routing (`company/dispatch/routing.py`):** Selects the execution profile once at shift start and logs `usage_records.router_reason` (never switching models mid-shift inside `llm.py`).

## Rejected Alternatives
- **Floating-Point Currency Columns or Mutable Cached Balances:** Introduces rounding drift and silent reconciliation errors.
- **Vertical Accounting Tables (Orders, Positions, Subscriptions) Inside Core:** Breaks industry neutrality; external financial data integrates via neutral `financial.settled` and 3-bucket reconciliation.
- **Mid-Shift Model Switching or Prompt Body Injection Inside `:8000 /v1/llm/*`:** Invalidates upstream prompt KV caches and couples Plane 1 proxy internals to provider-specific message formats.

## Accepted Trade-Offs
- External unrealized/volatile state (e.g., open mark-to-market balances) is displayed via Read-Through views rather than persisted in the General Ledger.

## Reconsideration Trigger
Multi-currency real-time FX conversion or sub-shift dynamic provider failover requirements across distributed Control Plane replicas.
