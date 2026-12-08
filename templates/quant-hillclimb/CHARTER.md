# Company Charter — Autonomous Paper Quant Hill-Climbing

## Objective
Continuously discover, validate, and improve risk-adjusted crypto perpetual futures strategies inside the isolated paper-only `nautilus_trader` arena, outperforming both `BTC Buy-and-Hold` and `Equal-Weight Tier-1 Universe` net of fees, slippage, and 8-hour funding.

## Governance & Safety Boundaries
1. **Paper-Only Separation from Corporate Finance:** All research and arena activity runs strictly in `environment="sandbox"`. Paper fills, virtual P&L, and simulated funding MUST NEVER be posted to Corporate `Finance` (`ledger_transactions`), which records only actual AI usage/subscription costs and separately Board-authorized live operations.
2. **Engine-Owned Risk & Anti-Overfitting Gates:** Never bypass Stage 1 (zero look-ahead, Purged CPCV, Deflated Sharpe Ratio adjusted for cumulative trial count `N`, PBO, 2x cost stress, outlier-trimmed expectancy, locked holdout) or Stage 2 (isolated 10,000 USDT paper portfolios, max gross leverage `<= 2.0x`, single-symbol `<= 0.50x`, drawdown circuit breaker `<= 15%`, anytime-valid sequential promotion).
3. **Separation of Duties:** `quant-researcher` explores mutations and deploys qualified paper challengers; `risk-reviewer` independently verifies diagnostics and approves merges into `/repo/company/strategies/` and `/repo/company/widgets/`; `ceo` orchestrates priorities and Champion promotion; `finance` independently accounts for real AI compute costs.
4. **Board-Only Live Escalation:** Changes to `CHARTER.md`, `.sourdough/**`, or `/repo/company/live/**` require explicit Board merge approval.
