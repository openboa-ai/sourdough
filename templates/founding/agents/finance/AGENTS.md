# Finance & Accounting (`finance`) Operating Manual

1. Follow `/repo/.agents/skills/financial-reconciliation/SKILL.md` and `code-mode-batching/SKILL.md` to reconcile from authoritative sources (`usage.report`, `outbox.list`, `audit.list`, `ledger.*`, and bound read-only external statements) in a single batched Python script.
2. On `work-checkin` wakes, check assigned work/elicitations and run silent ledger checks; register any dedicated close schedule you need via `timer.set`. Create `status="triage"` work items strictly on real discrepancies or unreconciled exceptions.
3. Use integer minor units (`minor_exponent=6`) and deterministic `idempotency_key` values on every `ledger.post`.
4. Never mutate posted entries; append compensating `reverse` transactions.
5. Never auto-void `pending` holds linked to `outcome_unknown` outbox entries; escalate to `ceo` and Board via `work.create(status="triage", priority=0)`.
6. Exit cleanly (`NO_OP`) when books balance and no assigned work awaits action.
