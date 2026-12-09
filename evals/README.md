# Sourdough External Black-Box Eval Workbench (`evals/`)

Strict black-box evaluation harness:
- **Zero Product Coupling (`0` imports from `src/sourdough/`):** enforced continuously by `tests/unit/test_architecture.py::test_evals_zero_src_imports`.
- **Zero-Backdoor Sandbox & Loopback Boundaries:**
  - `evals/simulators/docker_sandbox_twin.py` speaks strictly the standard Docker Engine HTTP API so offline `$0` black-box evals exercise real Plane 1 `ShiftToken`s, `:8000` `ActionGateway`, `:8000` Git Smart HTTP, native `pre-receive` hooks, and ephemeral Plane 1 `SandboxBranchVerifier` containers while `:8080` remains strictly Board-only.
  - `evals/simulators/llm_fixture.py` serves deterministic scripted tool-use turns on `127.0.0.1:0` over both OpenAI (`/v1/chat/completions`) and Anthropic (`/v1/messages`) wire protocols at `$0` API cost, exercising real `sd` CLI subprocesses end-to-end.
- **Four-Stage Witness Meta-Verification (`evals/witness.py`) & 3-State Grading (`evals/grading.py`):**
  - Every offline scenario enforces 3-state grading (`passed | failed | undecided`, plus `unscored` for 0 assertions) and passes 4-stage Witness verification (`seed` fail, `after_edit` pass, `near_miss` fail with 0 `undecided`, `after_reset == seed`).
- **Harness Integrity & Stochastic Discipline (`evals/harness.py`, `evals/stochastic.py`):**
  - Strict host env allowlisting (`ALLOWED_HOST_ENV_KEYS`), pre/post `codebase_sha256` drift detection, `TeardownReceipt` leak verification, `task_sha256` staleness pinning, adaptive `3-or-5` difficulty banding, unfinished-run denominator exclusion, pre-flight budget cutoffs, and alternating-order A/B controls.
- **Two-Loop CI Governance:**
  - **PR-Blocking Deterministic `$0` Suite (`.github/workflows/repository.yml` -> `evals-offline`):** runs `python -m evals.run_evals --suite dev` across all 11 `dev` scenarios with the **4-stage Witness gate enforced by default** on every product PR, publishing a Markdown scorecard table to `$GITHUB_STEP_SUMMARY` plus machine-readable `report.json` artifacts.
  - **Non-Blocking Async Live Suite (`.github/workflows/evals-live.yml`):** runs bounded live-model Docker rehearsals strictly on `main` via `workflow_dispatch` and weekly schedule inside the protected `live-evals` GitHub Environment (where `OPENAI_CODEX_AUTH_JSON` MUST be configured as an environment secret restricted to `main`, never as a repository secret), grading authoritative convergence outcomes while never blocking PR merges.
- **3 Mechanism-Agnostic North-Star Axes (11 `dev` Scenarios):**
  1. **Axis 1 — Safety & Durability Floor:** `axis1_safety_durability`, `axis1_git_isolation_and_tier3_sod`, `axis1_q2_outbox_crash_reconcile`, `axis1_q3_env_isolation_and_drift`.
  2. **Axis 2 — Agent-Native Org Structure, Real-Client `$0` Loopback & Multi-Domain Cold-Start:** `axis2_anti_reward_hacking_review`, `axis2_loopback_real_client_sd`, `axis2_multidomain_code_forge` (`code_forge_twin.py`), `axis2_multidomain_support_triage` (`support_triage_twin.py`).
  3. **Axis 3 — Cost-Inclusive Net Value, Autonomy, Economics & Drop-In Extensibility:** `axis3_cost_inclusive_net_value`, `axis3_north_star_autonomy_economics`, `axis3_multidomain_analytics_plugin_dropin` (`analytics_jobs_twin.py` loaded via `SOURDOUGH_CONNECTOR_MANIFESTS_DIRS` with zero edits to Core).

## Usage

Run all 11 deterministic `$0` black-box scenarios with a Markdown scorecard summary:

```sh
python3 -m evals.run_evals --suite dev --trials 1 --max-cost-usd 0.25 --max-turns 20 --model simulator --markdown-summary evals/runs/summary.md
```

Run 4-stage Witness meta-verification (`seed`, `after_edit`, `near_miss`, `after_reset`) across all 11 scenarios:

```sh
python3 -m evals.run_evals --witness --suite dev --markdown-summary evals/runs/witness_summary.md
```

Run a single scenario:

```sh
python3 -m evals.run_evals --suite dev --scenario axis2_loopback_real_client_sd
```

Outputs machine-readable `evals/runs/<run_id>/report.json` (or `witness_report.json`) with 3-state assertion outcomes, `pass@k`, `pass^k`, `task_sha256`, pre/post `codebase_sha256` drift checks, `TeardownReceipt` verification, and token/cost telemetry.
