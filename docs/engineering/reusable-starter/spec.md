# Reusable repository starter

Create a GitHub template named `repo-template` in the OpenBoa organization. The template contains a stack-neutral initial tree and a maintainer-operated setup tool. A new repository should be usable on its first pull request and easy to verify after its settings change.

## Files and responsibilities

- The seed includes Git and editor defaults, the four-layer governing stack (`TASTE.md` operating mental model, `WHITEPAPER.md` mandatory purpose-and-vision template, `PRINCIPLES.md` universal system and software design principles, and root `AGENTS.md` with strict precedence order and passive routing map), the public AI-Native SDLC playbook (`docs/sdlc.md`), canonical language coding contracts and copy-ready native floor tool configs under `templates/coding/`, SHA-pinned reusable CI and security job snippets under `templates/workflows/`, polyglot local hook templates under `templates/hooks/`, minimal contribution and reporting guides, issue and PR forms, CODEOWNERS, a weekly GitHub Actions Dependabot group, and the tested read-only naming, PR batch budget & contract, workflow lint (`actionlint`) & security audit (`zizmor`), whitespace, and Gitleaks checks. Generic documentation explains how to initialize a generated repository. No application, package release, product name, product history, or default license belongs in the seed.
- Provide local initialization with explicit destination identity, description, default branch, existing reviewer, and optional language selections (`--lang <language>[=<target-dir>]`). Fill destination-specific README, AGENTS, WHITEPAPER, CODEOWNERS and private reporting links, and materialize selected language coding contracts inside managed markers (`<!-- coding:<lang>:managed:start/end -->`) while preserving managed mental-model and project sections. Validate inputs and preserve user-edited project files on repeat runs. Initialization only changes working-tree files and is reviewed in a normal PR.
- Keep trusted CI installers at an immutable reviewed revision. Do not introduce an organization-wide privileged workflow. Template updates reach existing repositories through explicit reviewed updates. The template itself has a documented update and release process.
- Check topic branch names and Conventional Commit-style PR titles. Check every published non-merge subject in the proposed range and require risk, design, recovery and observed evidence. Verify the actual squash subject after a default-branch push. Account for GitHub's single initial commit when generating a new repository, without exempting later commits from naming checks.

## GitHub setup tool

- Support plan, apply and verify for an explicit target using an existing authenticated admin via the GitHub CLI. Plan and verify are read-only. Only apply may change the following settings: the merge strategy, merged-branch cleanup, squash title/body defaults, the named branch ruleset, supported read-only Actions permissions and SHA pins, and supported repository security features.
- Preserve unrelated settings and rulesets. Compare normalized responses before writing, reconcile after partial failures, identify missing permissions and unavailable plan features, and provide a nonzero verification result when required safeguards are absent. Never delete a repository or branch, change visibility, add collaborators, configure credentials, publish packages, or modify organization policy through the tool.
- Enable PR-only squash merges, linear history, resolved threads, denied force pushes and deletion, sensitive path ownership, and no bypasses. Require the named checks from the verified GitHub Actions app only once there is live evidence from the expected workflow on a PR. Do not weaken an already enrolled required check.
- Keep the template source protected and enable the GitHub Template repository flag after its contents and live checks are verified. Distinguish template content from destination settings and from future language or release choices.

## Acceptance evidence

1. Identical second initialization and setup plans produce no changes, including against the two existing baseline repositories. A simulation covers a new repository, existing unrelated rules, unavailable features, missing producers and failed or partial requests.
2. A clean local generation with different destination information has the correct owner and reporting URL, retains no example product branding, and leaves existing user content intact.
3. Correct and invalid PR titles, branch types, Dependabot identity, invalid intermediate subjects, initial generated history and final squash subjects have tests. Workflow lint and secret checks pass.
4. Verify template status, effective default-branch protections, public or private visibility as selected, PR CI and main CI. Report local generation tests separately from a live GitHub generation if creating a separate remote test repository is outside scope.

## Required tests and native auto-merge

Each mandatory Python test directory must contain a runnable test. An empty suite, an import error, a failed test or any skipped test makes that suite fail. This includes class-level and subtest skips. Run the same command locally and on the pull request's merge candidate. Continue checking the final default-branch commit after a push.

The required `Required CI` job runs after `Contribution names`, `Repository hygiene` and `Design and acceptance`, even if a prerequisite fails. Each job must report `success`. Qualify this additional check against a real pull request before adding it to the strict branch ruleset. Keep both existing required checks throughout rollout.

Enable GitHub's repository-level **Allow auto-merge** option. A contributor with write access can select automatic squash on an individual README pull request. GitHub performs the merge after that pull request satisfies the branch rules. The option is available across the repository. Pull-request CI continues to use a read-only token. Existing code-owner reviews still apply.

Verify a passing suite, a failing suite, an empty suite and skips alongside passing tests. Observe a skipped-test failure and recovery on a pull request, and read back the native setting and effective required checks on the default branch.

## Design and independent handoff

The first useful result is a fresh contributor implementing the right behavior
from a reviewed project without a private conversation. The starter ships
[one route](../../README.md) and an executable example outside the product.
A new proposal co-locates the design and its acceptance checks. The owner or delegated independent reviewer
reviews the missing behavior and distinguishes an intentional failed assertion
from a broken setup. The following implementation keeps that contract intact.
Existing behavior can be characterized separately without inventing a failure.

Verify a good implementation, a plausible wrong neighbor, an uncovered path,
a concurrent expectation edit, a lost case, and a correct no-op. Test a fresh
consumer and a repeated initialization. Reject stale routes and unassigned
instruction files. Compare agent outcomes on matched requests separately from
offline tests. For uncertain behavior require a discriminating observation,
a competing explanation and a decision another engineer can reproduce.
Check a simple request where investigation adds nothing. Preview and review
a proposal using the risk of the declared product paths. The protected review
owns semantic decisions.
One owner decision can authorize a class of detailed designs. Test a
delegated revision, an independent activation and a repair with unchanged
governing files. A supporting decision may cover only named changes and
sections. Accept the reviewed pair and reject a cross-pair use even if
both names occur in the same record. Reject a self-grant, a wider component path, changed
acceptance criteria during implementation and activation after suspension. A passing source
check cannot attest to the delivered artifact or the timing of local edits.

The alternative of separate design and test trees required keeping two change
identifiers in sync. Co-location removes that failure mode. A separate registry
is unnecessary while the directories and independently executable cases identify
the obligations. Revisit this choice if several products share one contract.
