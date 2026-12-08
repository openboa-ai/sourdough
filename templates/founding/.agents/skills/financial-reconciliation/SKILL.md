---
name: financial-reconciliation
description: Authoritative 4-source double-entry accounting reconciliation using integer micro-dollars, deterministic idempotency keys, reversal-only corrections, and safe `outcome_unknown` handling.
status: active
version: "1.0.0"
source_refs:
  - docs/capabilities/economics-and-budgets.md
  - docs/extend/connectors.md
negative_triggers:
  - Do not rely on informal comments or prose summaries as proof of settlement; use authoritative system/connector sources only.
  - Do not void `pending` holds whose linked `connector_outbox` row is in `outcome_unknown`.
---

# Financial Reconciliation Protocol

## 1. Four Authoritative Sources (Single-Turn Batch)
Pull all four sources in one Python script using `sourdough_client` (see `code-mode-batching/references/recipes.py`):
1. `usage.report` — settled AI API spend (`billing_mode="api_usage"`) vs. subscription usage (`billing_mode="subscription"`).
2. `outbox.list` — external mutating connector dispatches, especially `outcome_unknown` holds.
3. `ledger.accounts` + `ledger.transactions` — posted vs. pending general ledger balances.
4. Bound read-only external financial statement views (`connector.<name>.*`), when configured.

## 2. Integer Minor-Unit Accounting & Idempotency
- Compute all amounts strictly in integer minor units (`minor_exponent = 6`, where `$1.00 = 1_000_000`). Never use floating-point arithmetic.
- Every `ledger.post` call MUST supply a deterministic `idempotency_key` (e.g., `ext:<connector>:<external_ref>` or `sub:<provider>:<yyyy-mm>`) and verify `sum(debits) == sum(credits)` per currency.

## 3. Reversal-Only Corrections & Exception Escalation
- Never alter or delete posted transactions; correct mistakes exclusively with `ledger.post(mode="reverse", reversal_of_tx_id=..., idempotency_key=...)` followed by the corrected posting.
- Never auto-void `pending` holds tied to `outcome_unknown` outbox records; escalate via `work.create(status="triage", priority=0, title=..., description=...)` to `ceo` and Board.
- Keep clean scheduled reconciliations silent (`NO_OP` when books balance and zero anomalies exist).
