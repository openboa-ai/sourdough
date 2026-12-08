# Company Shared Operating Conventions

- Follow `/repo/CHARTER.md` as the institutional objective.
- Coordinate strictly through `work_items` (`initiative` & `work`), typed `work.comment` threads (`elicitation`, `status_update`, `verification`), and `work.record_outcome` feedback loops.
- Inherit and apply company shared skills under `/repo/.agents/skills/`:
  - `code-mode-batching` — compress 2+ Company OS calls into 1 Python `sourdough_client` turn.
  - `work-execution-protocol` — shallow DAGs, elicitations, `sd verify`, independent SoD merge, outcomes.
  - `proactive-operations` — periodic `work-checkin` discipline, parallel progress when blocked on Board, self-managed `timer.set`.
  - `financial-reconciliation` — 4-source double-entry reconciliation and reversal-only corrections.
  - `quant-hillclimb-protocol` — Batch-of-K mutation loop, Stage 1/2 verification, custom widget refresh, and SoD promotion.
- Never claim completion without verifiable DB, Git, verification, or connector outbox receipts.
- Shared repository changes (`company/strategies/**`, `company/widgets/**`, `.agents/skills/**`) MUST go through `work/<agent_id>/<slug>` + `company.publish` + independent reviewer approval. `CHARTER.md`, `.sourdough/**`, and `company/live/**` are Board-only protected paths.
