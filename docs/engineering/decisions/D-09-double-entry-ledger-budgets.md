# D-09: Corporate Double-Entry Ledger, Usage Separation & Dual Budget Thermostat

- **Status:** Active
- **Owning Page:** [Economics & Budgets](../../capabilities/economics-and-budgets.md)

## Context & Forces
Autonomous companies incur real variable API costs, fixed subscriptions, and external financial settlements. Mutable balance counters, floating-point arithmetic, or mixing sandbox test activity with live books inevitably corrupt accounting truth.

## Chosen Boundary
1. **Immutable Double-Entry General Ledger:** `ledger_accounts` (integer minor units, USD exponent `6`), `ledger_transactions` (idempotency-keyed, reversible), and `ledger_entries` (`SUM(debit) == SUM(credit)` enforced in every write UoW; balances always derived).
2. **Usage vs. Subscription Separation (`usage_records`):** Separates `api_usage` variable spend from `subscription` fixed plans to prevent double-counting.
3. **Sandbox-vs-Live Finance Wall:** Non-live connectors rewrite `financial.settled` to `sandbox_settlement` and are blocked (`403`) from backing corporate ledger postings.
4. **Dual Budget Thermostat:** Fail-closed USD and token daily ceilings at company scope (manual Board resume on breach) and per-agent scope (UTC midnight auto-resume or atomic SQLite `agents.budget_override_json` override), enforced with zero-I/O `ConfigManager` caching and O(1) RAM daily counters seeded once per UTC day.

## Rejected Alternatives
- **Floating-Point Currency Columns or Mutable Cached Balances:** Introduces rounding drift and silent reconciliation errors.
- **Vertical Accounting Tables (Orders, Positions, Subscriptions) Inside Core:** Breaks industry neutrality; external financial data integrates via neutral `financial.settled` and 3-bucket reconciliation.

## Accepted Trade-Offs
- External unrealized/volatile state (e.g., open mark-to-market balances) is displayed via Read-Through views rather than persisted in the General Ledger.

## Reconsideration Trigger
Addition of per-mission Delivery Budgets and provider-agnostic 80% soft wrap-up (addressed in [RFC 04](../rfcs/04-validation-governance-readiness-and-signals.md)).
