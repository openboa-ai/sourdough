# Contributing

Start a short-lived branch from `main` and open a pull request for one narrow, reviewable slice. Every change follows the strict governing order **[TASTE.md](TASTE.md) → [WHITEPAPER.md](WHITEPAPER.md) → [PRINCIPLES.md](PRINCIPLES.md) → [docs/README.md](docs/README.md)** (with directory-scoped coding contracts in [`src/AGENTS.md`](src/AGENTS.md) and [`apps/client/AGENTS.md`](apps/client/AGENTS.md)). Include the rationale, linked RFC (if applicable), and the checks you ran.

| Item | Example | Rule |
| --- | --- | --- |
| Topic branch | `fix/42-retry-timeout` | Use `<type>/<lowercase-kebab-slug>`. An existing issue number is optional. |
| PR title | `fix(queue): retry interrupted jobs` | Use `type(scope): summary`. The scope is optional. Add `!` before the colon for a breaking change. |
| Working commits | `WIP`, `fixup! retry` | Choose messages that help you develop and review the change. |
| Squash commit on main | `fix(queue): retry interrupted jobs (#42)` | Keep the conventional PR title in the GitHub squash dialog. The PR number suffix is allowed. |

Types are `feat`, `fix`, `docs`, `refactor`, `test`, `ci`, `build`, `chore`, `perf`, `style`, and `revert`. Managed branches may use `codex/<kebab-slug>`. Dependabot can use its generated branch names and follows the same title convention.

## Required CI & Engineering Standards

All changes to `main` go through a squash PR with resolved review conversations. The designated code owner reviews changes to CI, ownership, scanner policy, and security reporting.

- **Contribution names & evergreen documentation gate:** Enforces Conventional Commits 1.0 branch and PR title rules plus unconditional wiki link, hygiene, and RFC lifecycle verification (`.github/scripts/check_docs.py`) on every PR including docs-only PRs.
- **Repository hygiene:** Runs `actionlint`, `git diff --check`, and `gitleaks` over reachable history and working tree. If a real credential is exposed, revoke it immediately and report via [SECURITY.md](SECURITY.md).
- **Product checks & mechanical gates ([Verification & Engineering Workflow](docs/reference/verification.md)):** Code PRs run on `ubuntu-24.04` executing `ruff format --check`, `ruff check`, strict static typing (`mypy --strict`), AST package-boundary checks (`tests/unit/test_architecture.py`), `pytest` unit/contract/`Hypothesis` suites, Web Client checks, and deterministic offline black-box `evals/`.

See [Proposed RFCs](docs/rfcs/README.md) and [Verification & Engineering Workflow](docs/reference/verification.md) for the RFC fold-and-delete workflow and review checklist.

## Running Checks Locally

```sh
git diff --check origin/main...HEAD
python -m scripts.verify --fast          # docs, ruff format/check, mypy --strict, architecture guards, client typecheck/Yogurt
python -m scripts.verify --all           # full pytest (unit/contracts/flows) + full client tests + production build
python -m evals.run_evals --suite dev    # deterministic $0 offline black-box evals
```

With Gitleaks CLI installed, scan committed history and working files (both commands redact detected values):

```sh
gitleaks git --redact --log-opts="--full-history HEAD" .
gitleaks dir --redact .
```
