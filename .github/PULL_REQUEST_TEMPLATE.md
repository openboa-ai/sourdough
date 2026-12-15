## Change & Scope

- **Risk Tier:** `Tier 1 (Micro)` | `Tier 2 (Standard)` | `Tier 3 (High-Risk)`
- **Summary:** Describe the problem, affected authoritative state or trust boundaries, and what this slice changes. Link the owning issue, spec, or stacked PR sequence when applicable.

## Design & Trade-Offs

- State key invariants preserved, notable alternatives rejected (for Tier 2/3 changes), and rollback or additive migration safety.

## Verification Evidence

- List exact local checks and test commands run, observed pass/fail counts (zero skipped required tests), and confirm 1:1 parity across specs, evergreen docs, generated schemas, code, and tests.
- For UI changes: note design-system checks and live visual verification across themes/viewports.
- For Triggered Tier-3 protocols (`specs/formal/**`): note clean model pass, zero dead actions / reached observations, caught negative mutants, and spec-to-code conformance checks.
- For Tier 2/3 code changes: note any pre-push fresh-context adversarial audit findings resolved before opening/updating this PR.
