# Using the repository starter

## Compare an existing project

From a clean starter checkout, run
`python3 -IB tools/verify.py --inspect /path/to/project --json`.
Compare committed decisions, existing change prefixes, native verification
inputs and differing managed sources. This reads Git objects at the target
without loading its tools. Check local edits separately. Preserve its own
review history and checks. Resolve discrepancies before proposing a scoped
update. Never bulk-initialize an existing project from this report.

## Create and initialize

1. Choose **Use this template** on the template's GitHub page. Select the destination owner, name and visibility. Copy the default branch only. Clone the new repository, create a topic branch, and work from its root.
2. Preview the project-specific files. Replace the example destination, description and existing reviewer with your values. Use `--default-branch` if the destination uses a branch other than `main`, and pass one or more `--lang <language>[=<target-dir>]` flags (see [Language coding templates](../templates/coding/README.md)) to materialize directory-scoped coding contracts (for example, `--lang python` writes `src/AGENTS.md`, `--lang typescript=apps/client` writes `apps/client/AGENTS.md`, and `--lang typescript=.` embeds into root `AGENTS.md`).

   ```sh
   python3 tools/initialize.py --repo example-org/my-service --description "A job scheduler" --reviewer @maintainer --lang python --dry-run
   python3 tools/initialize.py --repo example-org/my-service --description "A job scheduler" --reviewer @maintainer --lang python
   ```

   The reviewer must already have write access. The initializer updates marked sections in `README.md`, `AGENTS.md`, `WHITEPAPER.md`, `SECURITY.md`, `.github/CODEOWNERS`, `.github/ISSUE_TEMPLATE/config.yml`, the workflow's branch filters, any selected language `AGENTS.md` managed blocks, and `.github/starter.json`. It checks the origin, preserves text outside its markers, and stops on a conflicting edit. Before designing architecture or features, author and approve `WHITEPAPER.md` (removing the `<!-- starter:whitepaper-draft -->` callout) and review the diff in a PR. The generated seed initially contains the template source's reviewer. Set the intended reviewer before enrolling the destination. The generic reporting link explains how to open the destination's Security tab until initialization replaces it.

3. Confirm that source branch protection and GitHub Actions are supported for the destination's visibility and plan. New public repositories on GitHub Free for organizations support the branch rules used here. Private repositories on that plan require a separate decision about protection. [GitHub rulesets](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/about-rulesets)

## Recording the decision

Keep both whitepaper draft markers until the owner decides. A draft can
name the open choice and the first proof. Leave the project header intact.
After the decision, replace the entire draft callout with a single line
above the first section, using the real accountable role and review record.

```md
**Status** Accepted · **Owner** {accountable role} · **Review** {decision reference}
```

State the actual purpose in the body. For older briefs, confirm the existing
decision and add its reference in a separate reviewed change. Leave product
work on hold if it cannot be substantiated. Check the committed result with
`python3 -IB tools/check_design.py --purpose`. The check verifies the record's
structure. Independent review establishes whether the owner actually agreed.

## Exercise a generated project

The initializer records a digest of each installed language block in
`.github/starter.json`. Before refreshing a changed block, it compares the
current content with the last installation. If a local edit or an older
unrecorded block differs from the template, reconcile the two versions and
move local additions outside the markers before retrying. Preview and apply
use the same check.

The context check compares managed identity, owners, reporting routes,
branch filters and installed language blocks with the recorded installation.
It does not change files or contact the remote. To refresh a language,
preview the initializer with its original `--lang` target and inspect the diff.

Use Python 3.11+ for the repository checks. Verify the [project map](README.md),
local skill routes and language guidance from a fresh checkout. The three
project skills live under `.agents/skills/`. The entries in `.claude/skills/`
link to the same folders. Preserve symbolic links during checkout. If the client
cannot discover skills, the paths in `AGENTS.md` are directly readable.
No account-specific installation is required for these instructions.

Run `python3 -I tools/check_context.py --tasks` and the mandatory local suites.
On a disposable protected consumer test an uncovered product edit, a failing
case and a corrected implementation. Check the actual merge decision on the
latest revision, including the `Design and acceptance` prerequisite.
A release workflow must call `.github/workflows/qualify.yml` at the tested
revision, depend on its result, and build that exact output commit. Establish
the project's artifact and environment checks before enabling promotion.
Wire [destination verification](delivery.md) to authorized installation and recovery events.

## Apply GitHub settings

Use Python 3.9+ and the GitHub CLI signed in as an administrator of the destination on github.com. Run the settings commands from a **reviewed checkout of the template** at a known commit. The PR workflow has read-only permissions. Keep administrative credentials outside PR CI.

```sh
python3 tools/settings.py plan --repo example-org/my-service
python3 tools/settings.py apply --repo example-org/my-service
```

The plan shows the exact repository-level mutations. Apply reconciles the squash method, native auto-merge option, default-branch ruleset, Actions settings, secret scanning and private reporting, and Dependabot alerts and security updates. A failed API call identifies the endpoint. Run plan again after correcting the problem and apply the outstanding changes. Only the named ruleset is managed. Additional rulesets and additional required checks are retained. GitHub's per-repository controls and source files have separate lifecycles.

## Enroll and verify required checks

Open a same-repository PR targeting the default branch. Check that an invalid title fails, edit the title to a conventional one, and wait for **Contribution names**, **Repository hygiene** and **Required CI** on the same head to succeed. Supply that PR's actual number.

```sh
python3 tools/settings.py plan --repo example-org/my-service --qualify-pr 7
python3 tools/settings.py apply --repo example-org/my-service --qualify-pr 7
python3 tools/settings.py verify --repo example-org/my-service
```

The enrollment reads the workflow, latest attempt, PR head, jobs and GitHub Actions app identity. A missing producer leaves the initial repository in a pending state. Verify returns a nonzero exit code for drift or pending checks. After the onboarding PR merges, verify checks the live default-branch rules and GitHub's CODEOWNERS errors. A second plan should return an empty changes list. An ordinary documentation PR is enough to confirm merge blocking and the final squash subject on the default branch. Check fork contributions separately under the destination's contributor-approval policy.

## Update the starter

Use an issue and a protected PR to change this source. Record the source revision when distributing a change. Compare the relevant managed files and settings with each existing project, then open an update PR in that project. Preserve its README, reviewer, license, dependency lockfiles and project-specific tests. A repository generated from a template starts its own history and does not receive future file changes automatically. [GitHub template behavior](https://docs.github.com/en/repositories/creating-and-managing-repositories/creating-a-repository-from-a-template)

The seed uses immutable Actions pins and a pinned public OpenBoa tool installer. Review both action pins and explicit tool checkout revisions when updating CI. Select the project's license and language-specific test, build and release settings when those decisions apply.

## Upgrade an active design without a header

If an older active design begins with a title followed directly by its TOML
block, first land the updated `tools/check_design.py` on the protected base.
Keep the old document checks until the migration is complete. In a separate
owner review for all legacy designs, insert only these two paragraphs between the title
and the block, using the actual owner and a verified approval record.

```markdown
**Status** Accepted · **Owner** Receiving · **Review** Decision R3

**Basis** [Purpose](../../../WHITEPAPER.md)
```

Preserve the original title, block, prose and tests. The project index can
be updated alongside this record. Run `python3 -IB tools/check_design.py --base origin/main`
on the committed proposal. If the decision cannot be substantiated, hold
migration for the owner. Install the remaining document checks after all
active records have their reviewed headers.
