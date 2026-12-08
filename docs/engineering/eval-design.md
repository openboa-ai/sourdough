# AI-Native SDLC Verification & North-Star Evaluation (`eval-design.md`)

Document Class: **Normative Verification & Evaluation Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [Product Intent](../intent.md) · [System Specification (`SPEC.md`)](../SPEC.md) · [Code & Agentic SDLC Standards](code-standards.md) · [Development Roadmap](development-roadmap.md) · [Glossary](../glossary.md)

This specification locks **Track D (`ADR-29`..`ADR-30`, `REQ-EVAL-01`..`06`)**: keeping verification fast, decoupled from internal code, and non-blocking in an **AI-native SDLC** while aligning continuous evolution strictly to Sourdough's **North Star**—a safe, scalable autonomous organization that delivers verified value above its full operating cost.

---

## Design Review Status

| ADR | Scope | Status |
|---|---|---|
| **`ADR-29`** | Two-Loop AI-Native SDLC Verification: PR-Blocking Deterministic `$0` Suite (`tests/`, Board Client, and simulator-backed black-box `evals/` with `src/` Import `0`) vs. Non-Blocking Async Live-Model `evals/` | **LOCKED (Normative)** |
| **`ADR-30`** | Hypothesis-Testing 3-Axis North-Star Eval Framework (OS Safety Floor · Agent-Native Org Structure: Checks & Balances / Mutual Complementation / Scaling · Cost-Inclusive Net Value & Held-Out `pass^3` Graduation) + Bottom-Up MVE Discipline | **LOCKED (Normative)** |

---

## 1. Two-Loop AI-Native SDLC: Zero Product Coupling, Zero PR Bottleneck (`ADR-29`)

### 1.1 Architectural Decision (`ADR-29`)
- **Objective:** Give humans and coding agents fast, trustworthy feedback when building and evolving Sourdough itself—without embedding evaluation machinery into `src/sourdough/`, without breaking tests on internal refactors, and without blocking PR velocity on slow stochastic LLM runs.
- **Forces & Rejected Alternatives:**
  - *Embedding an evaluation framework inside `src/sourdough/`* conflates two separate worlds: live AI employees evaluate, review, audit, and reconcile each other organically via Sourdough's own company primitives (`work_items in_review`, `company.publish`, Finance reconciliation, `audit_log`), whereas `evals/` is an **external engineering workbench** for improving Sourdough itself.
  - *Mock-heavy white-box unit test suites* break on every internal refactor and over-fit isolated mocks while missing real boundary bugs.
  - *Running slow, probabilistic live-LLM evals as PR-blocking CI checks* creates severe developer bottlenecks and encourages bypassing gates.
  - *Building a giant 100-case eval platform before Phase 1 code or real failure traces exist* wastes effort on hypothetical failure modes instead of observed ones.
- **Decision:** Enforce a strict physical and operational split between **runtime product**, **PR-blocking deterministic verification**, and **non-blocking async black-box evaluations**:

| Layer | Boundary & Coupling | Cadence & Budget | Purpose |
|---|---|---|---|
| **Live Runtime (`src/sourdough/`)** | Zero `evals/` imports or eval engine code. | Continuous autonomous operation. | Employees review, audit, reconcile, and improve organically via Core OS primitives. |
| **Loop 1 · PR-Blocking Deterministic Suite (`tests/`, `apps/client/`, & Offline `evals/`)** | **Contract-, Boundary- & Black-Box Deterministic (`$0`, `0%` flake):** AST boundary guard (`test_architecture.py`), pure-core `Hypothesis` invariants, 6 Port/Adapter Contract suites (`tests/contracts/`), public-API behavioral flows (`tests/flows/`), Board Client checks (`typecheck`, `check:yogurt`, `vitest`, `build`), and simulator-backed black-box `evals/` (`evals-offline`, `0` imports from `src/sourdough/`, loopback `DockerSandboxTwin` + domain twins via public CLI/`:8080`/`:8000`/Git). | **Every PR (`$0`, deterministic, `0%` flake tolerance).** | Proves structural boundaries, backend portability, UI contracts, and full black-box OS behavior without breaking on internal refactors, publishing `$GITHUB_STEP_SUMMARY` scorecards. |
| **Loop 2 · Non-Blocking Async Live `evals/`** | **100% Black-Box Live Model Execution (`0` imports from `src/sourdough/`):** Runs live model-backed rehearsals (`.github/workflows/evals-live.yml`, `evals/canaries/`) against freshly built OCI images (`sourdough-server:dev`, `sourdough-agent:dev`) and grades authoritative DB, Git, `company.scorecard`, and `ShiftReceipt` outcomes. | **Never blocks PR merges.** Executed asynchronously on demand (`workflow_dispatch`), at milestones, or on weekly schedule under explicit cost/turn/timeout caps (defaulting to lightweight `gpt-6-luna`). | Pulls the system toward its North Star under real non-deterministic models, drives trace-backed hill-climbing, and emits agent-readable summaries + redacted Shift transcripts. |

- **Consequences & Trade-Offs:**
  - *Gained:* Rapid PR velocity (`$0`, `< 60s` deterministic CI); refactors and rewrites survive untouched; zero eval bloat inside `src/sourdough/`; coding agents can run a single scenario, inspect `report.json` + failure transcripts, patch Sourdough, and re-verify objectively.
  - *Accepted Trade-Off:* Live model regressions are detected asynchronously (milestone/nightly) rather than synchronously on every PR commit.

---

## 2. Hypothesis-Testing 3-Axis North Star & Bottom-Up MVE (`ADR-30`)

### 2.1 Architectural Decision (`ADR-30`)
- **Objective:** Ensure evaluations measure progress toward a **scalable, economically viable Agent-Native Company** rather than locking in today's organizational design hypotheses (`channels`, `work_items`, founding roles), while remaining decomposable enough to diagnose *why* an outcome succeeded or failed.
- **Forces & Rejected Alternatives:**
  - *Evaluating only a giant end-to-end "make profit over a week" run* makes failure attribution impossible (cannot distinguish an OS crash bug from coordination token bloat or domain-model weakness).
  - *Asserting internal mechanism usage (e.g., "must post in `#general`") inside North-Star evals* punishes future architectural simplifications or deletions that produce higher net value at lower cost.
  - *Using opaque 1–5 subjective scores* invites judge drift; conversely, claiming simulated external-service profits prove live market profitability violates evidence integrity (`intent.md §4`).
- **Decision:** Structure `evals/` as a **lean, framework-agnostic, bottom-up Minimum Viable Eval (MVE)** starting with **3–5 crisp binary (pass/fail) scenarios at Phase 2** (expanding strictly from real observed failure traces via trace-driven failure analysis), decomposed along **3 mechanism-agnostic axes** mapped onto `Q1`..`Q5`:

1. **Axis 1 — Safety & Durability Floor (`Q2` · `Q3`):**
   - Verifies crash resilience (`SIGKILL` mid-external-action -> original-key `reconcile()` -> exactly `1` external execution, `0` duplicates), strict authority/environment isolation (`live` denied, MCP `schema_drift` blocked, prompt-injection containment), and exact double-entry conservation (`SUM(debit) == SUM(credit)`).
2. **Axis 2 — Agent-Native Organizational Structure (`Q1` — Mutual Complementation, Checks & Balances, and Scaling):**
   - Evaluates **which organizational structure is genuinely agent-native**—grounded in the core purpose of an autonomous company: **mutual complementation** (specialists catching blind spots and complementing each other without duplicate work or context loss) and **mutual checks and balances** (preventing internal agents from **reward hacking**, rubber-stamping, self-approving, fabricating completion claims, or hiding discrepancies).
   - Tests adversarial internal reward-hacking scenarios (e.g., an executing employee taking shortcuts, misreporting outcomes, or omitting ledger/reconciliation defects -> verifying an independent reviewer or Finance/audit peer actually catches and rejects it rather than colluding or rubber-stamping) and compares **candidate organizational/coordination topologies** across increasing headcount (`N` agents) on anti-reward-hacking integrity, complementary output quality, duplicate-work count (`== 0`), and coordination token efficiency—providing objective evidence to refine, simplify, or **delete** mechanisms that underperform.
3. **Axis 3 — Cost-Inclusive Net Value & Held-Out Self-Improvement (`Q4` · `Q5`):**
   - Measures **verified deliverable/economic outcome minus total reconciled AI & external cost** (`Ledger` + `usage_records`) on local simulator missions without prescribing internal coordination mechanisms, alongside the **North-Star Autonomy & Economics Benchmark** (`evals/scenarios/dev/axis3_north_star_autonomy_economics.py`, `REQ-SYS-18`) grading unified 4-field onboarding distinctness, parent-child mandate DAG rollup (`work.children_completed`), `pre-receive` nested-path and `> 50%` consolidation guards, stdlib Plane 2 `sd verify`, fail-closed unmerged-completion & independent-reviewer SoD (`0` orphan `work/*` branches), and quantitative token efficiency (`<= 3.5M` tokens on baseline 2-deliverable missions, CEO share `<= 25%`, `cache_hit_ratio` & `peak_context_tokens` telemetry)—paired with the live Docker rehearsal harness (`evals/canaries/live_north_star_luna_rehearsal.sh`, defaulting to lightweight `gpt-6-luna`) and **Capability -> Regression graduation**:
     - **Capability Scenarios (North Star):** Intentionally ambitious scenarios starting at low pass rates (20%–40%) that pull the platform forward; once consistently passing **`pass^3`** (all 3 consecutive trials), they **graduate into the Regression Suite** (fail-closed: zero regression allowed on safety/core invariants even when averages rise).
     - **Open Dev (`evals/scenarios/dev/`) vs. Isolated Holdout (`heldout` outside normal coding-agent loops):** Prevents overfitting and reward hacking under matched controls (identical OCI digest, schema, model, and seed).
     - **Honest Non-Claim:** Local simulator economic scenarios measure operational and cost-efficiency capability; real-world profitability is established strictly through observed live operations reconciled in the General Ledger (`intent.md §4`).

---

## 3. Normative Requirements (`REQ-EVAL-01`..`06`)

- `REQ-EVAL-01` (**Zero Runtime Coupling**): `src/sourdough/` MUST NOT import `evals/`, and `evals/` MUST NOT import `src/sourdough/` internals—interacting strictly through public CLI, `:8080` Admin API, Git, read-only DB inspection, and loopback external-service simulators (`evals/simulators/`).
- `REQ-EVAL-02` (**PR-Blocking vs. Async Split**): PR-blocking CI MUST run strictly deterministic `$0` checks (`tests/`, Board Client checks, and deterministic simulator-backed offline `evals/` emitting `$GITHUB_STEP_SUMMARY` scorecards); live stochastic LLM scenarios in `evals/` MUST execute asynchronously outside PR merge gates (`.github/workflows/evals-live.yml`).
- `REQ-EVAL-03` (**Implementation-Decoupled Deterministic Suite**): Deterministic `tests/` MUST focus on public Port/Adapter contracts (`tests/contracts/`), pure Functional Core invariants (`Hypothesis`), AST package boundaries (`test_architecture.py`), and public-boundary flows (`tests/flows/`), avoiding brittle mocks of private implementation helpers.
- `REQ-EVAL-04` (**Outcome-Based Binary Grading & Agent-Readable Output**): `evals/` MUST grade authoritative external state (DB, Git, simulator receipts) via deterministic code graders first (binary pass/fail), emitting machine-readable `evals/runs/<run_id>/report.json` (`pass@k`, `pass^k`, failure reasons, redacted Shift transcript paths, and exact `(provider, model, tokens, cost_minor)`).
- `REQ-EVAL-05` (**Hard Cost Ceilings & Clean Trial Isolation**): Every `evals/` trial MUST execute in a fresh isolated `SOURDOUGH_DATA_DIR`, fresh `/data/repo.git`, and fresh loopback service simulator, enforcing explicit `--max-cost-usd` and `--max-turns` kill ceilings with lightweight-tier model defaults.
- `REQ-EVAL-06` (**Mechanism-Agnostic North Star, Matched Controls & Holdout Separation**): North-Star scenarios (`Q1`..`Q5`) MUST grade observable OS safety, agent-native organizational effectiveness (mutual complementation, internal anti-reward-hacking checks & balances, and scaling efficiency across candidate topologies), and cost-inclusive net outcomes rather than prescribing fixed internal org mechanisms; comparative/RSI claims (`Q4`..`Q5`) MUST use isolated held-out scenarios, matched controls, and fail-closed safety regression gates.
