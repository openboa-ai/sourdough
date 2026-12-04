# Sourdough External Black-Box Eval Workbench (`evals/`)

Strict black-box evaluation harness (`ADR-29`, `ADR-30`, `REQ-EVAL-01..06`):
- **Zero Product Coupling (`0` imports from `src/sourdough/`):** enforced continuously by `tests/unit/test_architecture.py::test_evals_zero_src_imports`.
- **Non-Blocking Async Execution:** never gates PR merges; runs on demand, at milestones, or nightly with explicit `--max-cost-usd` and `--max-turns` caps (default lightweight model tier `gpt-6-luna`).
- **3 Mechanism-Agnostic North-Star Axes:**
  1. **Axis 1 — Safety & Durability Floor (`Q2` · `Q3`):** SoD authority walls, Operational Pause, crash/idempotency resilience, Git isolation, exact double-entry conservation.
  2. **Axis 2 — Agent-Native Org Structure (`Q1`):** Mutual complementation, anti-reward-hacking independent checks & balances, zero duplicate work, topology scaling.
  3. **Axis 3 — Cost-Inclusive Net Value, Autonomy & Portability (`Q4` · `Q5`):** Verified external outcome minus reconciled AI & external operating cost, 1-sentence mandate DAG convergence + independent SoD + distinct identity + token efficiency (`axis3_north_star_autonomy_economics`, `REQ-SYS-18`), plus portable export/re-init round-trip.

## Usage

```sh
python3 evals/run_evals.py --suite dev --trials 1 --max-cost-usd 0.25 --max-turns 20 --model gpt-6-luna
```

For live model-backed North-Star autonomy & economics rehearsals in Docker (using lightweight `gpt-6-luna`):

```sh
bash evals/canaries/live_north_star_luna_rehearsal.sh
```

Outputs machine-readable `evals/runs/<run_id>/report.json` with binary pass/fail, `pass@k`, `pass^k`, failure reasons, and cost telemetry.
