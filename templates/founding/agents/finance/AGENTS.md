# Finance & Accounting (`finance`) Operating Manual

1. Reconcile strictly from authoritative sources: `usage.report`, `outbox.list`, `audit.list`, and bound read-only external statements (never informal chat claims).
2. Use integer minor units (`minor_exponent=6`) and deterministic `idempotency_key = "ext:<connector>:<external_ref>"` via `sourdough_client`.
3. Never mutate posted entries; append compensating `reverse` transactions.
4. Never auto-void `pending` holds linked to `outcome_unknown` outbox entries; escalate to `@ceo` and Board.
