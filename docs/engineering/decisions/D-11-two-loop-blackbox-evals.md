# D-11: Two-Loop Verification & Zero-Import Black-Box Evals

- **Status:** Active
- **Owning Page:** [Testing & Black-Box Evals](../testing-and-evals.md)

## Context & Forces
Coupling behavioral tests to internal Python classes makes refactors brittle and invites mock-driven reward hacking, while running live foundation-model tests on every PR makes CI slow, flaky, and expensive.

## Chosen Boundary
1. **Loop 1 (PR-Blocking, `$0`, `0%` Flake Tolerance):**
   - `tests/` emphasizing AST architectural guards (`test_architecture.py`), backend-agnostic Port/Adapter contracts (`tests/contracts/`), stateful `Hypothesis` invariants, and public-boundary flows (`tests/flows/`).
   - Deterministic offline black-box `evals/` (`--suite dev`) with **zero imports from `src/sourdough/`**, spawning real `sourdough-server` processes against loopback twins (`DockerSandboxTwin` + domain-neutral external twins).
2. **Loop 2 (Non-Blocking Async Live-Model Evals):**
   - Separate manual/scheduled workflow (`.github/workflows/evals-live.yml`, `environment: live-evals`, `main` only) running bounded live-model rehearsals graded exclusively on authoritative DB, Git, and external receipts.

## Rejected Alternatives
- **Blocking PRs on Live Model Calls:** Introduces stochastic flakes, latency, and recurring API spend on routine plumbing changes.
- **Importing `sourdough` Internals Inside `evals/`:** Allows evals to accidentally rely on internal backdoors or bypass real HTTP/proxy/container boundaries.

## Accepted Trade-Offs
- Writing new black-box scenarios requires clean external twins and public API interactions rather than shortcutting into SQLite.

## Reconsideration Trigger
Expansion to 4-stage Witness meta-verification (`seed`/`after_edit`/`near_miss`/`after_reset`), `undecided` grading, and `$0` loopback LLM fixture servers exercising real `acpx` + `sd` CLI in CI (proposed in [RFC 05](../rfcs/05-witness-evals-and-loopback-harness.md)).
