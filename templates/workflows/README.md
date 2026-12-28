# Reusable CI Workflow Job Snippets

SHA-pinned, least-privilege (`contents: read`) GitHub Actions job snippets designed to extend `.github/workflows/repository.yml` with proven open-source quality and security floor tools.

## Security & Bottleneck-Efficiency Rules

1. **Keep the three baseline check names intact:** `Contribution names`, `Repository hygiene`, and `Required CI` are enrolled in branch rulesets by `tools/settings.py`. Add stack and security jobs as prerequisites of `Required CI` rather than replacing the baseline checks.
2. **Pin every Action to a full 40-char commit SHA** (with accurate version tag comments) and keep Dependabot `github-actions` updates enabled.
3. **Never execute untrusted PR code under `pull_request_target`**; always run builds, linters, and tests on `pull_request` with `permissions: contents: read` and `persist-credentials: false`.
4. **Filter CI per stack & cache dependencies:** Compute per-stack flags (`run_python`, `run_client`, `run_rust`) in `naming` so docs-only or single-stack PRs skip untouched builds (requiring `skipped` or `success` explicitly in `Required CI`), and cache locked packages (`uv` / `npm` / `Swatinem/rust-cache`) to minimize runner cost and latency.
5. **Borrow floor security scanners:** Run `actionlint`, `zizmor`, and `gitleaks` in `Repository hygiene`, layer `osv-scanner` (works on both public and private repos) + optional `dependency-review-action` (public repos) for lockfile CVEs, and pair with install-time package cooldown (`safe-chain` / `uv --exclude-newer`) against slopsquatting.

## Available Snippets

- [`python-jobs.yml.snippet`](python-jobs.yml.snippet) — Path-filtered, `uv`-cached Ruff format/lint, `mypy --strict`, optional `import-linter`/`deptry`, and `pytest`.
- [`typescript-jobs.yml.snippet`](typescript-jobs.yml.snippet) — Path-filtered, `npm`-cached `tsc --noEmit`, `biome check`, optional `knip`, `vitest run`, and production build.
- [`rust-jobs.yml.snippet`](rust-jobs.yml.snippet) — Path-filtered, `Swatinem/rust-cache`-cached `cargo fmt --check`, `cargo clippy -- -D warnings`, `cargo doc`, and locked `cargo test` with zero ignored tests.
- [`formal-jobs.yml.snippet`](formal-jobs.yml.snippet) — Opt-in, path-filtered (`specs/formal/**`) protocol verification for Triggered Tier-3 state machines (`Quint` Rust simulator + observations + negative mutants; optional SHA-256-pinned `TLA+`/`TLC` exhaustive BFS + coverage).
- [`security-jobs.yml.snippet`](security-jobs.yml.snippet) — SHA-pinned `google/osv-scanner-action` PR vulnerability diff scan (public + private) and optional `actions/dependency-review-action` (public repos).

For matching local polyglot Git hooks across all coding agents and humans, see [`templates/hooks/lefthook.yml`](../hooks/lefthook.yml).
