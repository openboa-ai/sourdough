# RFC 05: 4-Stage Witness Meta-Verification, `undecided` Grading & `$0` Loopback Real-Client Eval Harness

- **Status:** Proposed
- **Target Schema Impact:** **0 Core tables** (strictly inside zero-import `evals/`).
- **Owning Wiki Pages (on merge):** `engineering/testing-and-evals.md`, `decisions/D-11-two-loop-blackbox-evals.md`.

---

## 1. Purpose & Problem Statement

Sourdough's `evals/` suite already enforces zero `src/sourdough/` imports and runs 10 offline black-box scenarios against loopback twins. Four structural integrity gaps remain:

1. **No Scenario Discriminability Proof:** New scenarios lack automated proof that their checks fail on the initial seed state, fail on a plausible *almost-right* edit (`near_miss`), and return cleanly to the exact seed vector after reset (`after_reset`).
2. **Binary Pass/Fail Hides Unreadable/Locked Grading Errors:** If a grader encounters a truncated view, unreadable file, or locked DB, forcing `failed` can make a broken `near_miss` appear to "discriminate" falsely.
3. **No `$0` Real-Client CI Regression Lane:** Actual `acpx` / CLI harness -> `:8000` `sandbox_proxy` -> `sd` CLI integration is currently verified only during paid live rehearsals, not on every PR.
4. **Environment Drift & Uncalibrated Stochastic Runs:** `evals/harness.py` inherits full `os.environ`, lacks pre/post source SHA-256 pinning and teardown receipts, and lacks adaptive difficulty banding or pre-flight budget cutoffs for live-model runs.

---

## 2. Target Architectural Contracts

### 2.1 Four-Stage Witness Meta-Verification (`evals/witness.py`)
Every scenario in `evals/scenarios/` MUST support deterministic 4-stage witnessing:
1. **`seed`:** On fresh initial company state, at least one scenario assertion MUST return `failed` (proves non-vacuous checks).
2. **`after_edit`:** Applying the scenario's reference valid solution MUST cause every assertion to return `passed` (proves solvability).
3. **`near_miss`:** Applying a plausible *almost-right* perturbation (e.g., skipping independent review, touching a protected path, misstating a minor unit) MUST cause at least one assertion to return `failed` (blocks sloppy or reward-hacking graders).
4. **`after_reset`:** Resetting the scenario environment MUST reproduce the exact `seed` assertion vector (proves zero cross-trial state bleed).

### 2.2 Three-State Grading Honesty (`passed | failed | undecided`)
- Assertions that cannot be evaluated due to view truncation, unreadable artifacts, or lock timeouts MUST return **`undecided`**—never `failed` and never `passed`.
- A `seed` or `near_miss` stage that "fails" solely via `undecided` assertions MUST fail witness validation.
- Scenarios executing zero assertions report `unscored`, never `passed`.

### 2.3 `$0` Loopback LLM Fixture Server (`evals/simulators/llm_fixture.py`)
- Add a deterministic local `127.0.0.1:0` OpenAI/Anthropic-compatible HTTP fixture server inside `evals/simulators/` serving scripted tool-use turns.
- Exercise real `sourdough-server` (`:8000` / `:8080`) + real `sd` CLI / `sourdough_client` / ACP harness wire paths in PR-blocking CI at **`$0` API cost**, verifying token injection, `ShiftToken` revocation, Delivery Budget paging, `retry_class` handling, and `Operational Pause` interrupts end-to-end.

### 2.4 Harness Integrity, Alternating Controls & Adaptive `3-or-5` Banding
- **Strict Harness Isolation (`evals/harness.py`):** Pass an explicit environment allowlist to spawned `sourdough-server` processes; compute and verify pre/post codebase SHA-256 fingerprints (aborting on mid-run drift); emit a teardown receipt verifying zero leaked child processes, containers, or temp directories.
- **Stochastic Live-Model Eval Discipline:**
  - Adaptive **`3-or-5` difficulty banding** (`0/3 -> too_hard`, `3/3 -> too_easy`, `1-2/3 ->` run 2 more for `1-3/5 in_band` vs. `4/5 too_easy`).
  - Exclude unfinished runs (`failed`/`unscored`/`cancelled`, max 2 retries) from the pass denominator while still counting their spend against budget.
  - Pre-flight cutoff (`stopped: "budget"`) before launching the next trial whenever `spent + max_cost_so_far > budget_usd`.
  - Pin `task_sha256 = sha256(scenario + verifier)` so any scenario edit marks prior difficulty records stale.
  - Run A/B comparisons (e.g., Delivery Budget token impact) with **matched alternating-order controls** across odd/even iterations to expose cache/order bias.

---

## 3. Acceptance Oracles

1. **Witness Gate:** `python -m evals.run_evals --witness --suite dev` passes all 4 stages (`seed`, `after_edit`, `near_miss`, `after_reset`) across every offline scenario with zero `undecided` false failures.
2. **`$0` Loopback Real-Client CI:** Loopback LLM fixture scenario completes a real `:8000` -> `sd call` -> Git branch -> Plane 1 verify -> SoD merge flow in `< 30s` at `$0`.
3. **Zero Core Imports Preserved:** `tests/unit/test_architecture.py` confirms `evals/` still has zero imports from `src/sourdough/`.
