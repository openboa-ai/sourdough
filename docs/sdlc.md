# AI-Native Software Development Lifecycle (SDLC)

*How Humans and Autonomous Agents Build, Verify, and Ship Software Across OpenBoa Repositories*

> Every OpenBoa repository separates its **static constitution** (`TASTE.md -> WHITEPAPER.md -> PRINCIPLES.md -> scoped language AGENTS.md & executable configs`) from its **dynamic operating flow** (this 6-stage closed loop). **Borrow mature, deterministic floor tools** for security, dependency integrity, linting, and hooks rather than writing brittle custom scanners; write custom code only for repository-specific invariants no standard tool covers.

---

## 1. Risk-Tier Routing (Decide Before Writing Code)

Scale specification depth, verification rigor, and human review proportionally to blast radius:

| Tier | Typical Scope | Spec & Batch Rule | Mandatory Verification, Review & Human Cost |
|---|---|---|---|
| **Tier 1 (Micro)** | Typos, localized docs or tests, `<= 3` files & `<= 80` lines, zero Tier-3 paths | No new spec doc; add a deterministic regression test for bugfixes. | Local `$0` gates + `check_pr_budget.py` + green CI + **0 human interrupts** (auto-merge when non-CODEOWNERS) + **skip local skeptic & remote security review**. |
| **Tier 2 (Standard)** | Features, UI views, internal APIs, refactors within approved spec | Scoped change spec + same-change 1:1 update to evergreen `docs/`; Goldilocks reversible slice (`~400–900` added prod lines; hard cap `<= 1,000`). | Full local `$0` gates + `osv-scanner` (if deps touched) + UI visual verification (if UI) + **fast single-pass pre-push skeptic audit** + Draft-until-green **1 push -> 1 remote code review** (skip paid security review if no trust boundary touched) + auto-merge on delegated non-CODEOWNERS slices or batched milestone brief. |
| **Tier 3 (High-Risk)** | Auth, access control, secrets, financial math, schemas, CI/CD workflows, governing docs (`TASTE`/`WHITEPAPER`/`PRINCIPLES`), or **new dependencies** | `WHITEPAPER.md` Founder Gate (for new repos/core pivots) + design/FMEA review + **2-of-4 Formal Model Gate** *(when combining `>= 2` of: concurrent writes to shared authoritative state, multi-store crash recovery or `UNKNOWN` external effects, irreversible financial/authority boundaries, or async multi-phase interventions -> lightweight `specs/formal/**` model `< 250 LOC` verified before coding)* + same-change evergreen `docs/`. | All Tier 2 + **deep adversarial reproduce-or-drop pre-push audit** + property/mutation testing (`mutmut`/`Stryker`) on core invariants + formal model clean/coverage/negative-mutant/conformance checks (when triggered) + `osv-scanner` & install-time package cooldown (`safe-chain` / `uv --exclude-newer`) + SAST (`opengrep`/CodeQL) + remote **Code + Security Review** + **maintainer deep gate** (`CODEOWNERS`). |

---

## 2. Borrow-First Verifiable Floor Stack

Use mature, single-binary or native tools at every layer instead of hand-rolling regex scanners:

| Verification Layer | Canonical Floor Tools (`$0` Open Source) | Where Enforced |
|---|---|---|
| **Secrets & Git History** | `gitleaks` (pinned config) | `lefthook` (`pre-commit`) + CI `Repository hygiene` |
| **Vulnerability & Lockfile SCA** | `osv-scanner` v2 (`--allow-no-lockfiles`) + `actions/dependency-review-action` (public repos) | `lefthook` (`pre-push`) + CI security snippet |
| **Supply-Chain & Anti-Slopsquatting** | Install-time package cooldown (`safe-chain` 48h age + malware intel, `uv --exclude-newer`, locked `uv sync --locked` / `npm ci`) | Workstation / CI install boundary |
| **CI/CD Workflow Security** | `actionlint` + `zizmor` | `lefthook` + CI `Repository hygiene` |
| **Language Static Quality & SAST** | Python: `ruff` (`S`/`PGH003`/`PGH004`/`RUF100`/`TID252`/`PLR0915`/`C901`/`PT`), `mypy --strict`, `import-linter`, `deptry`; TS/React: `tsc --noEmit`, `biome` 2.x (`noSkippedTests`/`noFocusedTests`/`noFloatingPromises`/`a11y`/GritQL), `knip`; Swift: `swiftformat`, `swiftlint --strict`; Tier-3 SAST: `opengrep` / CodeQL | Single repo `verify` command + stack CI job |
| **Protocol & State-Machine Verification (Triggered Tier 3)** | `Quint` (`run --backend rust`, `--observation`, `ITF` MBT; optional `Apalache` SMT) or `TLA+` (`TLC -workers auto -coverage 1`) | Pre-implementation design gate + opt-in path-filtered CI (`templates/workflows/formal-jobs.yml.snippet`) |
| **Polyglot Local Hooks** | `lefthook` (`templates/hooks/lefthook.yml`) | Works identically across all coding agents and humans |
| **Cross-Language PR Budget & Contract** | `.github/scripts/check_pr_budget.py` | Local preflight + CI `Repository hygiene` |

---

## 3. The Six-Stage Closed Loop

### Stage 1 — Premise & Taste Interrogation
1. Apply [`TASTE.md`](../TASTE.md) (*Premise First*, *Atomic Floor & 5-Step Dissolution*, *Quiet Essence*, *Fast-Expiring World*). Challenge flawed premises plainly before speccing or coding.
2. Confirm [`WHITEPAPER.md`](../WHITEPAPER.md) is approved (no `<!-- starter:whitepaper-draft -->` marker) before designing schemas, boundaries, or features.

### Stage 2 — Right-Sized Spec & Small-Batch Slicing
1. Classify the task into Tier 1, Tier 2, or Tier 3.
2. If the task triggers the **Tier-3 2-of-4 Formal Model Gate**, author and verify a lightweight protocol + fault model under `specs/formal/**` (`< 250 LOC` target, passing all Stage 4 Layer 2 formal anti-gaming checks) **before implementing production code**.
3. Slice large initiatives into an ordered stack of small, independently green, reversible PRs targeting `main`—never accumulate multi-thousand-line monolith branches.
4. Keep specifications, evergreen `docs/`, generated schemas, implementation, and tests in strict 1:1 parity within the same PR.

### Stage 3 — Isolated Worktree Execution
1. Keep the repository root clean on the default branch. Implement every change on a short-lived topic branch in an isolated worktree.
2. Use a single focused builder for sequential write-compile-test-fix loops; reserve parallelism for disjoint modules, independent read-only research, or fresh-context auditing.
3. Isolate runtime state (ports, local databases, build artifacts, environment variables) per worktree so concurrent tasks never collide.

### Stage 4 — Five-Layer Local Verification (Before Pushing)
Never push unverified code to let CI act as a scratchpad. Run deterministically locally first:

1. **Layer 1 — Native Formatter, Linter, Strict Types & AST Fitness:** Run the repo's single verification command (`ruff`/`mypy`/`import-linter`/`deptry`, `tsc`/`biome`/`knip`, `swiftformat`/`swiftlint`) and domain AST fitness suite. Custom guards emit self-teaching diagnostics:
   `<file>:<line>: [Principle #N] <exact violation> -> HOW TO FIX: <concrete structural repair>`
   If a genuinely cohesive deep module requires a scoped exception from a numeric Tier-2 tripwire, record it explicitly in the AST suite's scoped exception ledger with rationale—never slice a deep module into shallow pass-through wrappers.
2. **Layer 2 — Public-Boundary, Property-Based & Formal Protocol Tests:** Verify normal, denied, boundary, concurrent, failure, and crash-recovery (`start == recover`) behavior across stable public seams—never coupling tests to mocked private internals. For Triggered Tier-3 protocols (`specs/formal/**`), run the clean model, verify zero dead actions / reached milestone observations, confirm every deliberate negative mutant fails specifically with an invariant violation (never a syntax/type error), and replay model-based tests (`ITF` traces) or trace conformance against the implementation.
3. **Layer 3 — Security, Supply-Chain & PR Budget Gate:** Run `gitleaks`, `osv-scanner scan source --allow-no-lockfiles -r .`, `actionlint`, `zizmor --offline`, `git diff --check`, and `.github/scripts/check_pr_budget.py --staged` locally (automated via `lefthook`).
4. **Layer 4 — Visual & Runtime Verification (UI Surfaces):** Verify design-system compliance, zero browser console/network errors, accessible semantics, and live multi-theme/viewport rendering before opening a UI PR.
5. **Layer 5 — Pre-Push Fresh-Context First-Principles Subtraction & Adversarial Audit (Tier 2/3 Code):** Before pushing non-trivial code, run an independent read-only skeptic review with zero authoring history and zero write tools in two strict passes:
   - **Pass A — First-Principles Subtraction (Delete First):** For every added file, helper, or script, ask what real failure would actually slip past native floor tools (`ruff`, `biome`, `swiftlint`, `gitleaks`, `osv-scanner`, `zizmor`, `actionlint`, Git hooks, branch rulesets) if it were deleted today. Delete redundant scaffolding or app-specific bloat BEFORE polishing it.
   - **Pass B — Reproduce-or-Drop Bug/Bypass Audit:** Require concrete reproduction or exact code-path proof for every reported defect on the lean remaining diff, then fix confirmed bugs with deterministic regression tests before opening or marking the PR Ready.

### Stage 5 — Bounded CI & Cross-Model PR Review
1. Push to a conventional topic branch and open a squash PR with concrete change summary, risk tier, and observed verification evidence.
2. Wait for `Required CI` (including `Contribution names`, `Repository hygiene`, and path-filtered project/security jobs) and independent automated review on the latest HEAD commit.
3. **Bounded Remediation Loop (Cap: 2–3 Focused Rounds):** Fix genuine findings at their owning root cause with regression tests, cite the fixing commit SHA on each review thread, and resolve addressed threads. If a PR still triggers cascading findings past round 3, **stop looping**—split the PR or escalate the design ambiguity.
4. Maintainers review intent, architecture seams, taste, security boundaries, and verification evidence—never mechanical style defects.

### Stage 6 — Post-Merge Compounding & Harness Subtraction
1. Squash-merge onto the default branch, delete the merged branch, and retire the local worktree immediately.
2. Every production defect starts with a failing deterministic regression test reproducing the exact failure class before patching.
3. **Compound Every Real Catch Upward (Five-Level Enforcement Ladder):**
   1. **Types, Formal Models & Architecture** — make illegal states unrepresentable at compile/parse time and verify high-consequence concurrent/crash-recovery protocols before implementation.
   2. **Native Floor Tool / Self-Teaching AST Guard** — enable an existing Ruff/Biome/SwiftLint/Zizmor/OSV rule first; write a custom AST guard only if no native rule exists.
   3. **Repro-First Boundary / Property Test** — lock behavioral invariants deterministically.
   4. **CI / PR Budget Gate** — enforce across every PR and sync upstream into `repo-template`.
   5. **Compact `AGENTS.md` Map** — prose guidance strictly as a last resort, never an encyclopedia.
4. Periodically audit rules, scripts, and templates to delete obsolete scaffolding as tooling and models improve (*less, but better*).

---

## 4. Total-Cost & Bottleneck Efficiency Laws

Every resource in an AI-native loop is a real cost: **human attention (scarcest)**, **paid remote code/security reviews**, **CI runner minutes**, **local model tokens**, and **wall-clock latency**. Never trade away quality—eliminate waste across all five currencies:

| Cost Currency | Anti-Pattern (Waste) | Bottleneck-Optimal Rule |
|---|---|---|
| **Human Attention** | Paging the maintainer to approve every micro-fix or mechanical intermediate slice. | **0 human interrupts** on Tier 1 and pre-approved delegated non-CODEOWNERS Tier 2 slices (use GitHub `auto-merge` after green CI + clean review). Reserve human interrupts strictly for `WHITEPAPER`/Taste milestones, UI checkpoints, and Tier 3 `CODEOWNERS`/security/release gates via a 1-screen executive brief. |
| **Paid Remote Reviews** | Pushing half-baked commits onto open PRs (triggering 5–17 billable remote review rounds) or running security review on docs/typos. | **Draft-Until-Green & Push-Once:** Keep PRs in Draft (or local) until all `$0` checks (`gitleaks`, `osv-scanner`, `zizmor`, linters, tests) + tiered local skeptic audit pass, then push **once** for a 1-round remote review. Reserve paid Security Review strictly for Tier 3 trust-boundary/security/dependency/CI changes. |
| **CI Compute & Latency** | Running full backend + frontend + eval pipelines on single-stack or docs-only PRs, or re-downloading packages every run. | **Per-stack path filtering** (`run_python`, `run_client`) + dependency caching (`uv`/`npm`) + `cancel-in-progress: true` on `pull_request`. |
| **Local Agent Tokens** | Running heavy adversarial audits on 20-line typo fixes, OR skipping pre-push audit on Tier 3 code and paying 4 remote CI/review rounds. | **Tiered Skeptic Depth:** Tier 1 = `$0` deterministic gates only; Tier 2 = fast single-pass bug/contract audit; Tier 3 = deep reproduce-or-drop adversarial security audit. |
| **Wall-Clock Throughput** | Over-slicing into 20 tiny serial PRs OR sitting idle while Slice `N` waits on remote CI/review. | **Goldilocks Slices (`~400–900` prod LOC) + Stacked Pipelining:** While Slice `N` runs remote CI/review, build and locally verify Slice `N+1` in a stacked worktree so remote wait time overlaps productive work. |
