# D-11: Two-Loop Verification, Zero-Import Black-Box Evals & 4-Stage Witness Gate

- **Status:** Active
- **Owning Page:** [Testing & Black-Box Evals](../testing-and-evals.md)

## Context & Forces
Coupling behavioral tests to internal Python classes makes refactors brittle and invites mock-driven reward hacking, while running live foundation-model tests on every PR makes CI slow, flaky, and expensive. Even black-box scenarios can silently degrade into vacuous checks, hide unreadable/locked probe errors as false failures, or leak host environment secrets unless harness isolation and grader discriminability are verified mechanically.

## Chosen Boundary
1. **Loop 1 (PR-Blocking, `$0`, `0%` Flake Tolerance):**
   - `tests/` emphasizing AST architectural guards (`test_architecture.py`), backend-agnostic Port/Adapter contracts (`tests/contracts/`), stateful `Hypothesis` invariants, and public-boundary flows (`tests/flows/`).
   - Deterministic offline black-box `evals/` (`--suite dev` and `--witness --suite dev`) with **zero imports from `src/sourdough/`**, spawning real `sourdough-server` processes under a strictly allowlisted environment against loopback twins (`DockerSandboxTwin`, `LoopbackLLMFixtureServer` speaking OpenAI/Anthropic wire protocols, real `sd` CLI subprocesses, and domain-neutral external twins).
   - **Three-State Grading Honesty (`passed | failed | undecided` + `unscored` for 0 assertions)** and **Four-Stage Witness Meta-Verification (`seed`, `after_edit`, `near_miss`, `after_reset`)** proving every scenario is non-vacuous, solvable, discriminating against plausible almost-right perturbations, and free of cross-trial state bleed, backed by pre/post `codebase_sha256` drift pinning and `TeardownReceipt` leak verification.
2. **Loop 2 (Non-Blocking Async Live-Model Evals):**
   - Separate manual/scheduled workflow (`.github/workflows/evals-live.yml`, `environment: live-evals`, `main` only) running bounded live-model rehearsals graded exclusively on authoritative DB, Git, and external receipts with adaptive `3-or-5` difficulty banding, unfinished-run denominator exclusion, pre-flight budget cutoffs, `task_sha256` staleness pinning, and alternating-order A/B controls (`evals/stochastic.py`).

## Rejected Alternatives
- **Blocking PRs on Live Model Calls:** Introduces stochastic flakes, latency, and recurring API spend on routine plumbing changes.
- **Importing `sourdough` Internals Inside `evals/`:** Allows evals to accidentally rely on internal backdoors or bypass real HTTP/proxy/container boundaries.
- **Binary Pass/Fail on Probe Errors:** Converts SQLite locks, unreadable files, or truncated views into false `failed` signals that can make broken `near_miss` stages appear to discriminate.

## Accepted Trade-Offs
- Authoring a new black-box scenario requires clean external twins, public API interactions, and an explicit 4-stage `WitnessSpec` with a meaningful `near_miss` perturbation rather than shortcutting into SQLite.

## Reconsideration Trigger
Revisit only if the Loop 1 PR-blocking budget exceeds 2 minutes or if additional external sandbox/LLM wire protocols require dedicated loopback fixtures.
