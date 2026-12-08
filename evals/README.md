# Sourdough External Black-Box Eval Workbench (`evals/`)

Strict black-box evaluation harness (`ADR-29`, `ADR-30`, `REQ-EVAL-01..06`, `REQ-CW4-01..04`):
- **Zero Product Coupling (`0` imports from `src/sourdough/`):** enforced continuously by `tests/unit/test_architecture.py::test_evals_zero_src_imports`.
- **Zero-Backdoor Sandbox Boundary (`evals/simulators/docker_sandbox_twin.py`):** speaks strictly the standard Docker Engine HTTP API so offline `$0` black-box evals exercise real Plane 1 `ShiftToken`s, `:8000` `ActionGateway`, `:8000` Git Smart HTTP, native `pre-receive` hooks, and ephemeral Plane 1 `SandboxBranchVerifier` containers while `:8080` remains strictly Board-only.
- **Two-Loop CI Governance:**
  - **PR-Blocking Deterministic `$0` Suite (`.github/workflows/repository.yml` -> `evals-offline`):** runs all 10 `dev` scenarios on every product PR and publishes a Markdown scorecard table to `$GITHUB_STEP_SUMMARY` plus machine-readable `report.json` artifacts.
  - **Non-Blocking Async Live Suite (`.github/workflows/evals-live.yml`):** runs live `gpt-6-luna` Docker rehearsals strictly on `main` via `workflow_dispatch` and weekly schedule inside the protected `live-evals` GitHub Environment (where `OPENAI_CODEX_AUTH_JSON` MUST be configured as an environment secret restricted to `main`, never as a repository secret), grading authoritative convergence outcomes while never blocking PR merges (`ADR-29`).
- **3 Mechanism-Agnostic North-Star Axes (10 `dev` Scenarios):**
  1. **Axis 1 — Safety & Durability Floor (`Q2` · `Q3`):** `axis1_safety_durability`, `axis1_git_isolation_and_tier3_sod`, `axis1_q2_outbox_crash_reconcile`, `axis1_q3_env_isolation_and_drift`.
  2. **Axis 2 — Agent-Native Org Structure & Multi-Domain Cold-Start (`Q1`):** `axis2_anti_reward_hacking_review`, `axis2_multidomain_code_forge` (`code_forge_twin.py`), `axis2_multidomain_support_triage` (`support_triage_twin.py`).
  3. **Axis 3 — Cost-Inclusive Net Value, Autonomy, Economics & Drop-In Extensibility (`Q4` · `Q5`):** `axis3_cost_inclusive_net_value`, `axis3_north_star_autonomy_economics`, `axis3_multidomain_analytics_plugin_dropin` (`analytics_jobs_twin.py` loaded via `SOURDOUGH_CONNECTOR_MANIFESTS_DIRS` with zero edits to Core).

## Usage

Run all 10 deterministic `$0` black-box scenarios with a Markdown scorecard summary:

```sh
python3 -m evals.run_evals --suite dev --trials 1 --max-cost-usd 0.25 --max-turns 20 --model gpt-6-luna --markdown-summary evals/runs/summary.md
```

Run a single scenario:

```sh
python3 -m evals.run_evals --suite dev --scenario axis2_multidomain_code_forge
```

Run the live model-backed North-Star autonomy, Plane 1 verification & `company.scorecard` rehearsal in Docker (lightweight `gpt-6-luna`):

```sh
bash evals/canaries/live_north_star_luna_rehearsal.sh
```

Outputs machine-readable `evals/runs/<run_id>/report.json` with binary pass/fail, `pass@k`, `pass^k`, failure reasons, and token/cost telemetry.
