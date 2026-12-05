# Contributing

Start a short-lived branch from `main` and open a pull request for one narrow, reviewable slice. Include the reason, linked `REQ-*` IDs when applicable, and the checks you ran.

| Item | Example | Rule |
| --- | --- | --- |
| Topic branch | `fix/42-retry-timeout` | Use `<type>/<lowercase-kebab-slug>`. An existing issue number is optional. |
| PR title | `fix(queue): retry interrupted jobs` | Use `type(scope): summary`. The scope is optional. Add `!` before the colon for a breaking change. |
| Working commits | `WIP`, `fixup! retry` | Choose messages that help you develop and review the change. |
| Squash commit on main | `fix(queue): retry interrupted jobs (#42)` | Keep the conventional PR title in the GitHub squash dialog. The PR number suffix is allowed. |

Types are `feat`, `fix`, `docs`, `refactor`, `test`, `ci`, `build`, `chore`, `perf`, `style`, and `revert`. Use a short, nonempty scope and a descriptive summary. `Fix My Thing` fails as a branch name and `WIP` fails as a PR title. Managed branches may use `codex/<kebab-slug>`. Dependabot can use its generated branch names and follows the same title convention.

## Required CI & Code Standards

All changes to `main` go through a squash PR with resolved review conversations. The designated code owner reviews changes to CI, ownership, scanner policy, and security reporting.

- **Contribution names:** Enforces Conventional Commits 1.0 branch and PR title rules.
- **Repository hygiene:** Runs `actionlint`, `git diff --check`, and `gitleaks` over reachable history and working tree. If a real credential is exposed, revoke it immediately and report via [SECURITY.md](SECURITY.md).
- **Product checks & mechanical gates ([Code Standards §2](docs/engineering/code-standards.md#2-mechanical-ci-enforcement-four-practical-gates)):** Code PRs run on `ubuntu-24.04` executing `ruff format --check`, `ruff check`, strict static typing (`mypy --strict`), AST package-boundary checks (`tests/unit/test_architecture.py`), and `pytest` unit, Port/Adapter contract, and `Hypothesis` invariant suites.

## Running Checks Locally

```sh
git diff --check origin/main...HEAD
python -m ruff format --check src tests
python -m ruff check src tests
python -m mypy --strict src tests
python -m pytest tests/unit tests/contracts
```

With Gitleaks CLI installed, scan committed history and working files (both commands redact detected values):

```sh
gitleaks git --redact --log-opts="--full-history HEAD" .
gitleaks dir --redact .
```
