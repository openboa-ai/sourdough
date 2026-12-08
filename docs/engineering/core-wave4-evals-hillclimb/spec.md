# Wave 4: Multi-Domain Black-Box Evals, CI Visibility & Non-Deterministic `gpt-6-luna` Hill-Climbing (`REQ-CW4-01`..`REQ-CW4-04`)

Document Class: **Scoped Change Specification (`Verified`)** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../../SPEC.md) · [AI-Native SDLC & Eval Design](../eval-design.md) · [Code Standards](../code-standards.md)

---

## 1. Intent & Architectural Decision Lenses

Wave 4 operationalizes Sourdough's Two-Loop verification discipline (`ADR-29`, `ADR-30`): keeping deterministic verification (`tests/`, `$0`), Board Client verification (`apps/client/`), and offline black-box system evaluation (`evals/`, `$0`, `0` `sourdough` imports) visible on every PR in CI, proving 100% domain-agnostic Core adaptability across 3 heterogeneous Digital Twin domains plus external Tier-B plugin drop-in loading, and executing a trace-driven non-deterministic `gpt-6-luna` hill-climbing cycle against live Docker execution.

| Lens | Wave 4 Design Choice |
|---|---|
| **Truth & Ownership** | Deterministic contract/unit/boundary tests own `tests/`. Black-box system evaluation owns `evals/` (`0` imports from `src/sourdough/`, enforced by `test_evals_zero_src_imports`). Live LLM rehearsals remain strictly outside PR merge gates (`ADR-29`). |
| **Depth & Entanglement** | `evals/simulators/docker_sandbox_twin.py` speaks strictly the standard Docker Engine HTTP API so offline black-box evals exercise the real `:8000` `sandbox_proxy` (`ShiftToken`, `ActionGateway`, Git Smart HTTP, `pre-receive`, `SandboxBranchVerifier`) with zero backdoors or eval hooks inside `src/sourdough/` and zero weakening of `:8080` Board-only auth. |
| **Trust & Control Loop** | All Board actions run on `:8080`; all Employee actions run on `:8000` with real Plane 1 minted `ShiftToken`s. External Tier-B plugin drop-in evaluation loads a third-party manifest exclusively via `SOURDOUGH_CONNECTOR_MANIFESTS_DIRS` without modifying `src/sourdough/`. |
| **Failure, Bounds & Recovery** | Every offline eval trial runs in a fresh temporary `SOURDOUGH_DATA_DIR`, fresh bare Git repo, and fresh loopback simulators with strict subprocess/HTTP timeouts. Every live LLM eval enforces explicit model pinning (`gpt-6-luna`), `shift_timeout_seconds`, `max_llm_requests_per_shift`, and daily `BudgetConfig` ceilings. |
| **Independent Verification** | Every PR runs `tests/`, `apps/client` (`typecheck`, `check:yogurt`, `vitest`, `build`), and offline black-box `evals/ --suite dev` publishing a Markdown scorecard to `$GITHUB_STEP_SUMMARY`. Non-deterministic live hill-climbing records matched-control before/after metrics (`provider`, `model`, tokens, `cache_hit_ratio`, `noop_ratio`, `shift_success_rate`, duration, cost, pass/fail). |

---

## 2. Normative Requirements

### `REQ-CW4-01` — Zero-Backdoor Black-Box Harness (`DockerSandboxTwin`) & Dev Eval Repair
- `evals/simulators/docker_sandbox_twin.py` MUST implement a stdlib-only loopback Docker Engine HTTP API simulator (`0` imports from `src/sourdough/`) supporting container lifecycle, isolated per-container `/repo` and `/tmp` directories, real `git` execution against `:8000 /v1/git/repo.git`, `SandboxBranchVerifier` check execution, and scripted `acpx` shift callbacks holding real Plane 1 `SOURDOUGH_SHIFT_TOKEN`s.
- `BlackBoxInstance` (`evals/harness.py`) MUST wire `sourdough.server` to `DockerSandboxTwin` (`sandbox.runtime = "docker"`, `SOURDOUGH_ALLOW_UNAVAILABLE_SANDBOX=0`) and expose `run_as_agent(agent_id, callback)` / `agent_action(agent_id, action, args)` executing employee actions strictly through `:8000` `sandbox_proxy` while keeping `:8080` strictly Board-only.
- All 7 existing scenarios in `evals/scenarios/dev/` MUST pass end-to-end against current Wave 1–3 contracts (including Board-only `:8080` auth, Board-only Tier-3 protected paths, sandbox-vs-live Finance ledger isolation, and `ADR-46` `dreaming` lifecycle timers).

### `REQ-CW4-02` — 3 Heterogeneous Domain-Agnostic Digital Twin Simulators & External Tier-B Plugin Drop-In
- `evals/simulators/` MUST provide 3 heterogeneous stdlib Digital Twin HTTP/Webhook simulators (`0` `sourdough` imports):
  1. `code_forge_twin.py` — Software engineering issue/PR/CI API + signed webhook + Read-Through view.
  2. `support_triage_twin.py` — Customer/ops support ticket queue + idempotent reply API + SLA metrics view + signed webhook.
  3. `analytics_jobs_twin.py` — Batch analytics/simulation job runner + idempotent execution + reconcile + metrics view.
- `evals/scenarios/dev/` MUST include 3 multi-domain cold-start black-box scenarios running the **identical blank `templates/founding/` company** against all 3 twins—verifying autonomous capability discovery (`connector.list(detail=true)`, `connector.view`), CEO sandbox delegation, stigmergic `work.update(claim=True)`, signed webhook `untrusted_external` framing, Plane 1 verification merge gate (both failing patch blocked with `409` and fixed patch merged with `200`), `company.scorecard` + `is_self` ABAC, dual budget guardrails + audited subordinate raises, and external Tier-B plugin drop-in loading via `SOURDOUGH_CONNECTOR_MANIFESTS_DIRS`.

### `REQ-CW4-03` — CI Visibility & Two-Loop GitHub Actions Governance
- `evals/run_evals.py` MUST support `--markdown-summary <path>` generating a concise Markdown scorecard table (`Scenario`, `Axis`, `Status`, `pass@k`, `pass^k`, `Duration`, `Tokens`, `Notes`) alongside `evals/runs/<run_id>/report.json`.
- `.github/workflows/repository.yml` MUST run fast `$0` deterministic `client` (`apps/client` `typecheck`, `check:yogurt`, `test`, `build`) and `evals-offline` (`python -m evals.run_evals --suite dev --markdown-summary "$GITHUB_STEP_SUMMARY"`) jobs wired into `required` (when `run_product == true`), include `evals` in `ruff` gates, and pass `actionlint`.
- `.github/workflows/evals-live.yml` MUST provide a non-blocking async workflow (`workflow_dispatch` + weekly schedule, never blocking PR merges per `ADR-29`) pinned to `main` and the protected `live-evals` GitHub Environment (where `OPENAI_CODEX_AUTH_JSON` lives strictly as an environment secret), validating workflow inputs before credential staging/arithmetic use, executing lightweight `gpt-6-luna` live rehearsals with hard turn/timeout ceilings, grading authoritative mission outcomes, and publishing explicit `PASS`/`FAIL` `$GITHUB_STEP_SUMMARY` scorecards.

### `REQ-CW4-04` — Real Non-Deterministic `gpt-6-luna` Hill-Climbing Loop
- `evals/canaries/live_north_star_luna_rehearsal.sh` MUST be updated for Work-Centric OS (removing legacy `#general` prompt phrasing, installing a Board-owned `.sourdough/checks.json` Plane 1 merge gate via `PUT /v1/admin/repos/file`, and auditing `company.scorecard(window_days=7)` alongside `usage.report`).
- A real matched-control `gpt-6-luna` live hill-climbing cycle MUST be executed against freshly built `sourdough-server:dev` Docker images, diagnosing real trace-backed root causes and recording objective before/after metrics below.

---

## 3. Trace-Driven Live Hill-Climbing Root Causes & Fixes (`REQ-CW4-04`)

Running the Baseline live `gpt-6-luna` rehearsal (`w4-luna-baseline`) and intermediate post-fix trial (`w4-luna-hillclimbed`) against freshly built `sourdough-server:dev` Docker containers surfaced **3 concrete systemic failure/waste classes**, all resolved structurally with deterministic regression tests:

1. **Duplicate Executive Rollup Wake (`src/sourdough/company/collab/work_transitions.py`):**
   - *Observed Baseline Trace:* Completing the final child work item emitted **both** `work.completed` (`resource_ref=work:<child>`) and `work.children_completed` (`resource_ref=work:<parent>`) targeted to `ceo`. Because the two events hashed to different `session_scope`s, `CompanyDispatcher` could not coalesce them and spawned a redundant cold-start CEO `NO_OP` shift (`sh_01a254b1-dcc3`, **52,837 wasted tokens**, 4 LLM calls, +21s, `ceo.noop_ratio=33.3%`).
   - *Structural Fix:* Compute `build_parent_rollup_event()` before constructing `work.completed` and exclude `rollup.target_ids` from `work.completed.target_ids` (while preserving `work.completed` on the event bus and still notifying any distinct child creator). Backed by deterministic flow test in `tests/flows/test_blackboard_deliverable_flow.py`.
2. **Deprecated Codex Config Key (`src/sourdough/agent/adapters/acp.py`):**
   - *Observed Baseline Trace:* Every Codex shift emitted `Warning: user (/home/agent/.codex/config.toml): memories.enabled is ignored.` into `ShiftReceipt.outcome_summary` (`codex-cli 0.174.0` uses `[features] memories = false`).
   - *Structural Fix:* Switched `_render_codex_config_toml()` to `[features]\nmemories = false\n`, backed by unit test in `tests/unit/test_agent_layer.py`.
3. **Redundant Downstream Review-Task Anti-Pattern & Pre-Commit `sd verify` Ordering (`src/sourdough/agent/state_dir.py`, `templates/founding/.agents/skills/org-architecture/SKILL.md`):**
   - *Observed Intermediate Trace (`w4-luna-hillclimbed`):* Non-deterministically, `ceo` created both a deliverable work item (`reviewer_id=q1_ops_reviewer`) AND a separate blocked `"Independently review and publish"` work item assigned to the same reviewer—causing the reviewer to merge on Item 1 and then stall on the redundant Item 2 (+245K tokens, parent remained `open`). Contributors also ran `sd verify` prior to `git commit`, triggering a redundant verification pass.
   - *Structural Fix:* Made Layer 1 (`state_dir.py`) and `org-architecture/SKILL.md` explicit that `reviewer_id` already owns review & atomic merge (never create a separate blocked review work item), specified `git commit -> sd verify -> git push -> company.publish`, and added `agent.hire`'s compact schema to the Layer 1 cheat-sheet.

---

## 4. Acceptance Oracles & Matched-Control Live `gpt-6-luna` Receipts

### 4.1 Deterministic & Offline Black-Box PR Gates (`$0`)
- `ruff format --check src external tests evals` & `ruff check src external tests evals`
- `mypy --strict src external tests`
- `pytest -q tests` (including `test_evals_zero_src_imports`, `test_core_repo_domain_neutrality_guard`, rollup dedup & Codex config regression tests)
- `npm --prefix apps/client ci && run typecheck && run check:yogurt && test && run build`
- `python -m evals.run_evals --suite dev --markdown-summary ...` (**10/10 scenarios PASS**, `0` `src/sourdough/` imports)
- `actionlint` + `gitleaks` + `reference_guard.py staged`

### 4.2 Matched-Control Live Docker Hill-Climbing Receipts (`openai_codex` · `gpt-6-luna` · `reasoning_effort=low`)

All trials ran unattended against freshly built `sourdough-server:dev` + `sourdough-agent:dev` containers with identical 1-sentence Board mandate, Board-owned `.sourdough/checks.json` (`require_verification_for_merge: true`), `shift_timeout_seconds=180`, `max_llm_requests_per_shift=24`, and `subscription` billing (`settled_cost_minor = 0`, `$0` API spend; auxiliary `gpt-5.6-luna` calls are `codex-cli`'s built-in 1-shot session title generator).

| Metric | Baseline (`w4-luna-baseline`) | Intermediate (`w4-luna-hillclimbed`, fixes 1–2) | Hill-Climbed Final (`w4-luna-final`, fixes 1–3) | Baseline -> Final Delta |
|---|---|---|---|---|
| **Convergence (`parent_status`)** | `done` (172s) | `open` (253s — caught redundant review-task bug) | **`done` (192s)** *(incl. live Adaptive Dreaming + 08:22 UTC check-in)* | Converged cleanly (`0` orphans) |
| **Plane 1 `SandboxBranchVerifier`** | PASS (`8eaf92c`) | PASS (`707ef0c`) | **PASS (`d2d4603`)** | 100% verified merges |
| **Shift Success Rate** | `100.0%` (`5/5`) | `100.0%` (`5/5`) | **`100.0%` (`6/6`)** | 100% reliability |
| **CEO Shifts (`shifts_total`)** | `3` (`1` cold `NO_OP`) | `2` (`0` `NO_OP`) | **`2` (`0` `NO_OP`)** | **-33.3% CEO shifts** |
| **CEO No-Op Ratio (`ceo.noop_ratio`)** | `33.33%` (`1/3`) | `0.00%` (`0/2`) | **`0.00%` (`0/2`)** | **-33.33 pp (100% eliminated)** |
| **CEO Prompt Cache Hit Ratio** | `65.13%` (`160,896 / 247,043`) | `61.76%` (`148,096 / 239,804`) | **`86.09%`** (`229,376 / 266,436`; closing shift `96.48%`) | **+20.96 pp** |
| **Company Prompt Cache Hit Ratio** | `72.40%` (`371,840 / 513,581`) | `74.01%` (`568,704 / 768,408`) | **`80.83%`** (`711,040 / 879,722`) | **+8.43 pp** |
| **CEO Token Share (`ceo_token_share`)** | `48.17%` | `31.13%` | **`30.24%`** | **-17.93 pp** |
| **Total Tokens (`in + out`)** | `518,987` (`513,581` in / `5,406` out) | `776,620` (`768,408` in / `8,212` out) | `886,292` (`879,722` in / `6,570` out; incl. live Dreaming + check-in) | Direct work tokens: `746,853` |
| **Codex Config Warnings** | `1` per shift (`memories.enabled`) | `0` | **`0`** | **-100%** |
| **First-Pass Review / Child Outcome** | `100.0%` · `met` | `100.0%` · `met` | **`100.0%` · `met`** | Verified via `company.scorecard` |
| **Bonus Live Observation** | — | — | `ops_writer` hit `is_self` ABAC (`2` denials on company-wide `company.scorecard`), automatically triggering Wave 3 **Adaptive Dreaming** (`sh_01a254bf-2f79`) which wrote the lesson into `agents/ops_writer/MEMORY.md` without overfitting a shared skill. | End-to-end Wave 3 self-evolution observed live |
