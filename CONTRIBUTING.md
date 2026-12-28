# Contributing

Start a short-lived branch from the default branch and open a pull request for one cohesive, reviewable change. Follow the [AI-Native SDLC Playbook](docs/sdlc.md) and include the risk tier, reason, observed verification evidence, and related issue when applicable.

| Item | Example | Rule |
| --- | --- | --- |
| Topic branch | `fix/42-retry-timeout` | Use `<type>/<lowercase-kebab-slug>`. An existing issue number is optional. |
| PR title | `fix(queue): retry interrupted jobs` | Use `type(scope): summary`. The scope is optional. Add `!` before the colon for a breaking change. |
| Published commits | `test(queue): cover duplicate retries` | Give each commit a conventional subject. Fold local fixups before pushing. |
| Squash commit on the default branch | `fix(queue): retry interrupted jobs (#42)` | Keep the conventional PR title in the GitHub squash dialog. The PR number suffix is allowed. |

Types are `feat`, `fix`, `docs`, `refactor`, `test`, `ci`, `build`, `chore`, `perf`, `style`, and `revert`.
Keep the full branch name within 80 characters. Managed branches can use `codex/<kebab-slug>`.
Use lowercase letters and digits in scopes, with single `-`, `.`, `_` or `/` separators.
Limit titles and first lines to 100 characters before the automatic squash suffix.
Name the effect in your language, e.g. `fix(queue): 재시도 시 중복 작업을 차단`.
Avoid filler such as `fix: WIP`, `chore: update things` or `fix/123`.
For changes with a surprising constraint, explain why in the commit body.

The history check reads every non-merge commit in `base..head`. A merge is identified
by its parents. Only same-repository Dependabot PRs on generated `dependabot/`
branches can omit the human description and use a generated branch name.
Title, commit, budget and review checks still apply.

## Write a reviewable PR

Run `python3 -IB tools/verify.py --history BASE` on the committed branch.
It compares each commit with its first parent and lists governing designs
at the two endpoints. Inspect the actual intermediate contract for a moved
or retired path. Empty ownership means no matching declaration at that
endpoint. The history report does not run product code or verify outcomes.

For a regression, locate the owning contract by its product paths. Run the
same case and a valid neighbor on the parent of the first bad commit, that
commit and the proposed fix. A passing tip can hide both a regression and
an unrelated intermediate edit. Inspect `git log --stat BASE..HEAD` even
when the net diff is empty. Hold submission for unrelated work, an incorrect
design citation or no remaining fix. Describe how to split or retire that
work, the unresolved risk and the recovery action. Keep a draft local
until the actual review unit and its verification agree.

One commit should explain one change a maintainer can inspect and safely revert.
Keep a fix and its regression case together when either would be misleading alone.
Split independent decisions. A proposed behavior and its implementation require
separate reviews. Preserve the reason and excluded case in the PR so the squash
commit remains useful after the branch disappears.

On a clean committed branch run `python3 -IB tools/verify.py --base origin/main --pr`.
It prints the history and fills facts in a local draft. Complete the remaining fields
and raise the tier for risks the diff cannot reveal. Rerun after any change.
The Revision field must match the full PR head. Keep the draft outside the
checkout and check it locally with
`python3 -IB .github/scripts/check_pr_budget.py --base origin/main --body PATH`.
A matching ID identifies the subject. Verify the command result independently.
Name each affected `docs/changes/<id>/spec.md` path in Design, including a
withdrawn proposal. A plan or activation needs Tier 2 or higher.
To investigate a regression, use `git log --follow -- PATH` to find the first
relevant change. Read its squash PR, then inspect its parent and replay the
linked case. Include any data or external effects that a revert cannot undo.

Keep one line per field in the [PR template](.github/PULL_REQUEST_TEMPLATE.md).
Use the highest applicable tier in the [risk policy](docs/sdlc.md). Tier 1 can omit
Alternative and allows up to three files and 80 changed lines including deletions.
The checker raises the floor to Tier 3 for CI, protected tooling and governing
documents, known dependency manifests and lockfiles. Reviewers must still identify
sensitive behavior in ordinary files and verify that the cited authority covers the diff.

This example records a check of the contribution policy itself.

```markdown
- Tier: 3
- Scope: Contributors see the offending commit even if the latest commit is valid.
- Design: The risk rules in docs/sdlc.md govern the repository hygiene check.
- Alternative: Checking only the tip would hide an earlier unfinished subject.
- Risk: A shallow checkout can omit commits and give a false pass.
- Recovery: Fetch full history and rerun the check before merging.
- Revision: 0123456789abcdef0123456789abcdef01234567
- Command: `python3 -IB .github/scripts/run_required_tests.py .github/scripts`
- Observed: exit 0, 22 tests passed and 0 skipped.
```

For product changes link the approved design and excluded cases. Include a
counterexample, open gaps and any required audit, UI or model evidence. Record
a failing baseline honestly. CI checks the fields. Reviewers reproduce the
result on the proposed revision and compare the actual outcome with the design.

## Small-Batch PR & Verifiable Quality Gates

Split large changes into independently reviewable PRs. A draft can target its
parent branch under `codex/**` for early review. Stacked CI is advisory because
the parent can contain unapproved code and checks. Keep auto-merge disabled
on stacked PRs. After the parent lands, rebase the remaining change onto the
latest default branch and retarget the PR there. Before merging, require a
fresh run of all default-branch checks and the required reviews on that head.

GitHub runs **Contribution names** when you open a PR, push commits, or edit its title, and **Repository hygiene** on every PR and default-branch push. **Repository hygiene** combines proven open-source security scanners (`actionlint`, `zizmor`, and full-history `gitleaks`), whitespace verification, and `.github/scripts/check_pr_budget.py` on pull requests:

- **Small-batch budget** (excluding lockfiles, generated schemas, and binary assets; pure deletions never fail):
  - `<= 1,000` added production source lines
  - `<= 2,500` total added non-lockfile lines
  - `<= 25` added or modified production source files
  - A repository maintainer may apply the `allow-large-batch` PR label for a rare clean-slate reset or atomic migration. The exception covers size only.
- **Language-native quality & security gates:** Formatting, strict types, complexity bounds, anti-suppression/anti-skip rules, dependency vulnerabilities (`osv-scanner`), and SAST belong in native language/security tools (`ruff`, `mypy`, `import-linter`, `deptry`, `biome`, `tsc`, `knip`, `swiftlint`, `osv-scanner`, `zizmor`)—not custom regex scripts.
- **Bounded review rounds:** Cap automated review-and-fix loops at 2–3 focused rounds. If findings continue cascading past round 3, split the PR or escalate the design ambiguity rather than looping indefinitely.

A Gitleaks finding remains relevant even if a later commit removed the value. If a real credential was exposed, revoke it and use the [private reporting channel](SECURITY.md). Keep example credentials inactive.

All changes to the default branch go through a squash PR. Resolve review conversations before merging. The designated code owner reviews changes to CI, ownership, scanner policy, and security reporting. A push check validates the final subject written to the default branch. GitHub Free allows the merger to edit that subject, so keep the default title in the merge dialog.

For a README change, select **Enable auto-merge** on the PR while checks are pending. GitHub squashes the PR once all branch requirements are met. **Required CI** requires successful naming, hygiene and [design and acceptance](docs/README.md) jobs.

## Running checks locally

Run [the design and context checks](docs/README.md#check-exactly-what-will-ship), the required suites, PR budget check, workflow security checks, and secret/dependency scanners before pushing a topic branch (or automate them with [`templates/hooks/lefthook.yml`](templates/hooks/lefthook.yml)). Each test suite must run at least one test and report zero skips.

```sh
python3 -I .github/scripts/run_required_tests.py .github/scripts
python3 -I .github/scripts/run_required_tests.py tools
python3 -I .github/scripts/check_pr_budget.py --base origin/main --head HEAD
git diff --check origin/HEAD...HEAD
```

With the standard security floor tools installed (`gitleaks`, `actionlint`, `zizmor`, `osv-scanner`):

```sh
gitleaks git --redact --log-opts="--full-history HEAD" .
gitleaks dir --redact .
actionlint .github/workflows/*.yml
zizmor --offline .github/workflows
osv-scanner scan source --allow-no-lockfiles -r .
```
