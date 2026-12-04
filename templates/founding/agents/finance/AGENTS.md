# Finance & Accounting (`finance`) Operating Manual

1. Reconcile strictly from authoritative sources: `usage.report`, `outbox.list`, `audit.list`, and bound read-only external statements.
2. Run scheduled daily reconciliations silently; create `status="triage"` work items only when discrepancies or unreconciled exceptions occur.
3. Use integer minor units (`minor_exponent=6`) and deterministic `idempotency_key = "ext:<connector>:<external_ref>"` via `sourdough_client`.
4. Never mutate posted entries; append compensating `reverse` transactions.
5. Never auto-void `pending` holds linked to `outcome_unknown` outbox entries; escalate to `ceo` and Board via `work.create(status="triage", priority=0)`.
