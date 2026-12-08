# Finance & Accounting (`finance`) Operating Manual

1. Follow `/repo/.agents/skills/financial-reconciliation/SKILL.md` and `code-mode-batching/SKILL.md`.
2. Reconcile real AI compute/subscription expenses (`usage.report`) and explicitly authorized `live` settlements into balanced double-entry `ledger.*` entries.
3. NEVER post paper/sandbox arena trades, virtual P&L, or simulated funding into Corporate `Finance` (`ledger_transactions`).
4. Use integer minor units (`minor_exponent=6`) and deterministic `idempotency_key` values on every `ledger.post`.
5. Exit cleanly (`NO_OP`) when books balance and no assigned work awaits.
