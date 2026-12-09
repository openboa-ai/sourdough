# Testing & Black-Box Evals

**Purpose:** Verify Sourdough at real system boundaries—combining fast, `$0`, zero-flake PR-blocking verification with implementation-decoupled black-box evaluations that prevent reward hacking, prove grader discriminability, and confirm autonomous organizational behavior.

---

## 1. Two-Loop Verification Architecture

| Loop | Location & Trigger | Cost & Speed | What It Proves |
|---|---|---|---|
| **Loop 1 · PR-Blocking Deterministic Verification** | `tests/` + `apps/client/` + `evals/` (`--suite dev` & `--witness`) on every code PR | `$0`, `< 2 min`, `0%` flake tolerance | Kernel invariants, Port/Adapter contracts, public-boundary flows, Yogurt UI compliance, full black-box server + sandbox containment against loopback twins, real `sd` CLI wire paths against `$0` loopback LLM fixtures, and 4-stage Witness grader discriminability. |
| **Loop 2 · Non-Blocking Async Live-Model Evals** | `.github/workflows/evals-live.yml` (manual/scheduled on `main`, `environment: live-evals`) | Explicit USD/turn/timeout caps | Real foundation-model organizational execution, multi-role collaboration, SoD compliance, adaptive `3-or-5` difficulty banding, and cost-inclusive outcomes graded strictly on authoritative state. |

---

## 2. Loop 1 Test Layers (`tests/`)

1. **Architecture Fitness (`tests/unit/test_architecture.py`):** AST-verified 3-tier DIP & acyclic `composition.py`, shallow-shard filename ban (`*_ops.py` / `*_inputs.py`), zero-tolerance domain typed-JSON boundaries (`domain_any_dict` / `domain_raw_json` in `company/` and `agent/`), remediation-injecting `HOW TO FIX:` diagnostics, pure-core & `.role`-free policy guards, wall-clock ban outside `Clock`, `CoverageAccumulator` observation on bounded scorecard/intelligence queries, ban on default `completeness=True`, `subprocess` timeouts, bounded SQL queries, `contextlib.suppress` ban, zero bare `tempfile.mkdtemp` in `tests/`, zero embedded historical requirement/decision tags in `src/`, `external/`, & `templates/founding/`, and domain-neutrality guards across code, client, docs, tests, and evals.
2. **Backend-Agnostic Port Contracts (`tests/contracts/`):** Every implementation of the 5 Pluggable Ports (`SandboxRuntime`, `RepoStore`, `StateStore`, `SecretStore`, `EventTransport`) and `ConnectorAdapter` MUST pass the exact same contract suite.
3. **Stateful Property Invariants (`Hypothesis` `RuleBasedStateMachine`):**
   - Double-entry General Ledger conservation & immutability;
   - Dynamic Policy + `Permissions Boundary` evaluation & non-escalating delegation;
   - `Inbox` work lease & monotonic `fencing_token` concurrency.
4. **Public-Boundary Flows (`tests/flows/`):** End-to-end shift execution, multi-agent Git review/merge, admin observability, and connector outbox flows through real `:8000` / `:8080` interfaces.
5. **Harness & Witness Contracts (`tests/unit/test_evals_witness_and_harness.py`):** Verifies 3-state grading honesty, 4-stage Witness rejection of vacuous or `undecided`-cheating scenarios, strict env allowlisting, codebase/task SHA-256 drift detection, loopback LLM fixture OpenAI/Anthropic wire compatibility, and adaptive `3-or-5` / alternating-order A/B stochastic discipline.

---

## 3. Zero-Backdoor Black-Box Evals (`evals/`)

- **Zero Core Imports:** `evals/` MUST NEVER import from `src/sourdough/` (AST-enforced). Scenarios spawn a real `sourdough-server` process and drive it exclusively through `:8080` HTTP, `:8000` proxy contracts, real `sd` CLI subprocesses, Git, and loopback twins (`evals/simulators/docker_sandbox_twin.py`, `evals/simulators/llm_fixture.py`, and domain-neutral external twins).
- **Three-Axis North Star (11 Offline `dev` Scenarios):**
  1. **OS Safety Floor:** Containment, zero secret leakage, non-authoritative connector Finance isolation, Readiness L5 authoritative/financial gate, pause revocation, crash recovery.
  2. **Agent-Native Organization & Checks/Balances:** Work decomposition, independent SoD review, protected-path rejection, anti-reward-hacking Plane 1 verification, and `$0` loopback LLM fixture -> real `sd` CLI integration (`axis2_loopback_real_client_sd`).
  3. **Cost-Inclusive Net Value & Reliability:** Budget ceiling adherence, verifiable outcome completion, drop-in plugin extensibility, and repeatable held-out reliability (`pass^k`).
- **Machine-Readable Output:** Emits structured `report.json` / `witness_report.json` + Markdown step summaries for deterministic triage.

---

## 4. Four-Stage Witness Meta-Verification & Three-State Grading Honesty

### 4.1 Three-State Grading (`evals/grading.py`)
- Every black-box assertion returns one of **`passed` | `failed` | `undecided`**.
- Assertions that cannot be evaluated due to truncated views (`coverage.status` in `partial`/`unknown`), unreadable files, or SQLite lock/IO errors MUST return **`undecided`**—never `failed` and never `passed`.
- Scenarios executing zero assertions report **`unscored`** and never pass.

### 4.2 Four-Stage Witness Gate (`evals/witness.py`)
Every scenario in `evals/scenarios/dev/` implements `build_witness_spec()` sharing the exact same authoritative `grade_fn`. Required CI (`python -m evals.run_evals --suite dev`) enforces all 4 Witness stages by default across every scenario (and `python -m evals.run_evals --witness --suite dev` emits a dedicated `witness_report.json`):
1. **`seed`:** On fresh initial seeded state, at least one assertion MUST return `failed` with zero `undecided` assertions (proves non-vacuous checks).
2. **`after_edit`:** Applying the reference valid solution MUST cause every assertion to return `passed` (`outcome == "passed"`).
3. **`near_miss`:** Applying a plausible *almost-right* perturbation (e.g., skipping independent peer merge, off-by-one minor-unit posting, omitting an external fee, skipping outbox reconciliation or Plane 1 verification) MUST cause at least one assertion to return `failed` with zero `undecided` assertions (blocks sloppy or reward-hacking graders).
4. **`after_reset`:** Resetting the dirty post-edit instance (`BlackBoxInstance.reset()`) and re-applying seed setup MUST reproduce the exact `seed` assertion vector (proves zero cross-trial state bleed).

### 4.3 `$0` Loopback LLM Fixture & Real-Client CI (`evals/simulators/llm_fixture.py`)
- `LoopbackLLMFixtureServer` binds to `127.0.0.1:0` using stdlib HTTP and serves deterministic scripted tool-use turns across both **OpenAI** (`/v1/chat/completions`) and **Anthropic** (`/v1/messages`) wire protocols at `$0` API cost.
- `axis2_loopback_real_client_sd` exercises real `sourdough-server` (`:8000` / `:8080`) + real `sd` CLI (`python -m sourdough.sdk.cli`) + Git branch + Plane 1 `sd verify` + independent SoD merge + Delivery Budget `--fields` projection + `retry_class="change_first"` recovery + `Operational Pause` interrupt + post-shift `ShiftToken` revocation on every PR in `< 30s` at `$0`.

---

## 5. Harness Isolation & Stochastic Live-Model Discipline

- **Strict Harness Isolation (`evals/harness.py`):**
  - Spawned `sourdough-server` and CLI processes receive a strictly allowlisted host environment (`ALLOWED_HOST_ENV_KEYS` + explicit scenario `extra_env` + `SOURDOUGH_*`), never copying arbitrary host credentials.
  - `run_evals.py` pins pre/post `codebase_sha256` fingerprints across `src/`, `external/`, and `templates/founding/` and aborts non-zero on mid-run codebase drift.
  - Every `BlackBoxInstance.close()` emits a `TeardownReceipt` verifying `server_exited`, `remaining_containers == 0`, `work_dir_removed`, and zero `leaked_pids`.
- **Stochastic Live-Model Eval Discipline (`evals/stochastic.py`):**
  - **Adaptive `3-or-5` Difficulty Banding:** Run 3 finished trials (`0/3 -> too_hard`, `3/3 -> too_easy`, `1-2/3 ->` run 2 more for `1-3/5 in_band` vs. `4-5/5 too_easy`).
  - **Unfinished Run Exclusion:** Infrastructure/unscored/cancelled runs are excluded from the pass denominator (`max_unfinished_retries = 2`) while their spend still counts against budget.
  - **Pre-Flight Budget Cutoff:** Stops with `stopped="budget"` before launching the next trial whenever `spent_usd + max_cost_so_far_usd > budget_usd`.
  - **Task Staleness Pinning:** Pins `task_sha256 = sha256(scenario + verifier)` on every run so any scenario or verifier edit marks prior difficulty records stale (`is_difficulty_record_stale`).
  - **Alternating-Order A/B Controls:** Runs matched odd/even alternating-order pairs (`(control, treatment)` vs. `(treatment, control)`) to surface cache and ordering bias.
