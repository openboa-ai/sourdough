---
name: quant-hillclimb-protocol
description: Closed-loop Batch-of-K strategy mutation, Stage 1 anti-overfitting evaluation, Stage 2 live paper arena deployment, custom widget reporting, and independent SoD review using nautilus_trader.
---

# Quant Paper Hill-Climbing Protocol

Use this workflow whenever researching, validating, deploying, or auditing quantitative strategies through the sandbox `nautilus_trader` connector.

## 1. Batch-of-K Exploration (`quant-researcher`)
- Formulate **3–5 distinct, falsifiable hypotheses** per generation (varying templates such as `ema_cross_perp`, `momentum_breakout_perp`, `funding_carry_perp`, `mean_reversion_zscore_perp`, or clean pure-math `python_signal` functions, plus lookbacks/symbols/timeframes).
- Submit ONE batched request with a deterministic `--idempotency-key` (never spam single-candidate calls):
  ```sh
  sd call connector.nautilus_trader.submit_batch_backtest \
    --idempotency-key "gen-<N>-batch-1" \
    --json '{"candidates":[...],"lookback_bars":900,"data_source":"auto"}'
  ```
- Note the returned `job_id` in your work item and **exit cleanly** — do NOT busy-poll in a loop. The signed `connector.nautilus_trader.tournament.batch_completed` webhook wakes you automatically when Stage 1 finishes.

## 2. Diagnostic Triage & Stage 2 Deployment (`quant-researcher`)
- On `tournament.batch_completed` wakeup, inspect full Stage 1 reports via `connector.nautilus_trader.get_diagnostics` (using `job_id` or `strategy_id`).
- For every candidate with `passed == true`:
  - Deploy to an isolated 10,000 USDT paper challenger slot via:
    ```sh
    sd call connector.nautilus_trader.deploy_paper \
      --idempotency-key "deploy-<strategy_id>" \
      --json '{"strategy_id":"<strategy_id>","role":"challenger"}'
    ```
- Record failed candidates' concrete rejection reasons (`DSR`, `PBO`, `2x_cost_stress`, `max_drawdown`, `round_trip_trades`) in `agents/quant-researcher/MEMORY.md` to guide the next generation's mutations.

## 3. Declarative Board Brief & Peer SoD Publishing
- Summarize each completed generation (job ID, passed/failed counts, top DSR/Sharpe/MDD, deployed challengers, next hypothesis) in `/repo/company/widgets/hillclimb-notes.md` and write strategy dossiers under `/repo/company/strategies/<strategy_id>.md`.
- Always publish `/repo/company/**` updates on a feature branch `work/quant-researcher/<slug>`, run `sd verify`, open `company.publish`, and assign `risk-reviewer` for independent review.

## 4. Independent Risk Audit & Promotion (`risk-reviewer` & `ceo`)
- `risk-reviewer` verifies diagnostics directly via `connector.nautilus_trader.get_diagnostics` (never trusting prose alone), confirms Stage 1 `passed == true`, non-lookahead, cost stress, and drawdown caps, then approves/merges via `company.publish`.
- Champion promotion (`connector.nautilus_trader.promote_champion`) requires a `PROMOTE` sequential Stage 2 verdict and `ceo` execution.
- Live capital promotion (`company/live/**`) is strictly Board-only and never executed by employees.
