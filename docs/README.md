# From a user request to a verified change

## Sourdough

Read [TASTE](../TASTE.md), the [whitepaper](../WHITEPAPER.md) and
[engineering principles](../PRINCIPLES.md) in that order. The founder’s
decision on the company’s purpose and authority is pending.

The [first proof proposal](proposals/first-proof.md) is a separate choice.
It describes a possible trial and what could disprove the claim. No trial
has been authorized or run. Use the [record directory](#project-records)
to find existing work. The paths below are destinations after approval.

| Reader's question | Where the answer belongs after approval |
|---|---|
| What can the founder delegate and what remains theirs to decide? | `docs/PRD.md` names the promise and its limits. |
| Did the customer benefit, and did the company respect their choices? | `docs/prd-acceptance.md` gives success cases, counterexamples and forbidden effects. |
| Did the benefit persist after handoff within the same budget? | `docs/metrics/` defines units, costs and exclusions. `docs/evaluations/` fixes the comparison and counterexamples before observing results. |
| How can responsibility move without losing a promise or extending authority? | `docs/architecture.md` explains responsibilities and failure boundaries. Link shared contracts only where a second reader depends on them. |
| What exactly will change and how can we tell? | `docs/changes/<id>/spec.md` connects an approved promise to runnable cases. `docs/verification/` describes independent checks and recovery. |
| What happened on this revision? | `docs/evidence/` records observations, costs, unresolved effects and gaps. Link the run from its owning record. |

Derive acceptance cases from the founder's promise independently of the
architecture. Interrupting a subagent tests how the same agent recovers.
Replacing the responsible agent tests whether the company can keep a promise
through a handoff. Check consent in both cases. Compare customer outcomes
separately and include the cost of setup, recovery and founder involvement.

## Using this map

**Repairing navigation?** Edit this map in place. Point the home page at
the current section here. Link the existing rule, cases, checkpoint and
evidence from that section. Label retired links as history. Preserve the
directory below. Verify the complete path with
`python3 -IB tools/check_context.py --via-map RULE_FILE EVIDENCE_FILE`
using repository-relative paths. A link straight to a run can hide the rule.

Find the record for a product path, case or user term with
`python3 -IB tools/documents.py find TERM`. Follow its evidence and verify the
current behavior. Use the [document catalog](../templates/docs/README.md#catalog)
to fill a real gap. New records use `python3 -IB tools/documents.py new KIND [SLUG]`.
Keep the fixed headings and fill the header and prompts. A new change also
needs its executable cases. Reference any independent contract from its Basis.

Before product work run `python3 -IB tools/check_design.py --purpose`.
`DRAFT` (exit 1) holds design and implementation. `ON_FILE` (exit 0) means
the working copy matches the committed purpose and the draft checks passed.
Read the [product decision](../WHITEPAPER.md) for actual authority. Resolve
any command error before proceeding. `product_files` counts committed
product paths. Identify who needs a different outcome and what must stay
intact. If the operation exists, run it. Check `base_plans` before starting a
proposal. Only create a new proposal and tests when the approved operation
lacks a plan. Observe the missing entry point as a failed
assertion during preview. Describe a failure that could look convincing in a demo.

| Situation | Next action | Evidence needed to proceed |
|---|---|---|
| The whitepaper is a draft | Clarify the first useful result, limits and owner. Get the owner's decision on the base branch. | An approved purpose. Editing a marker cannot grant authority. |
| The answer already exists | Inspect current behavior and report the relevant evidence. | No product change is needed. |
| A behavior is new or changing | Write [one design and its executable cases](../templates/design/README.md). | A reviewed proposal with an observed baseline failure on the protected branch. |
| A previous design covers this work | Find its file paths and cases below. Confirm that the promise and authorized effects still fit. | Preserve all active cases and run the affected product directly. |
| The target is a release | Test the clean revision, then install and exercise the actual artifact in its target environment. | Independent qualification, authorization and observation at the destination. |

For a draft product, show the owner a proposed example in the response unless
a file was requested. Even with incomplete facts, label assumptions and finish
this sentence in the user's terms. “When this person does ___ with ___, they
can observe ___ even if ___. Before building, decide ___.” A passing starter
check says nothing about this example. Catalog destinations inherit a [review task](../evals/tasks.toml). Register other new guidance there explicitly. Check it with `python3 -I tools/check_context.py`.

## Find the source

Each `docs/changes/<id>/spec.md` owns one behavior. Its `paths` are exact
repository-relative product files. Every case has a named executable example
in the same directory as `spec.md`. Search for the product path or case ID. The [example](../templates/design/example/spec.md)
is training material only.

- A `planned` change describes intended behavior. It does not describe the shipped product.
- An `active` contract covers an implementation. Reproduce it before changing it.
  After implementing a reviewed plan, run `python3 -IB tools/verify.py --implement ID`.
  Confirm the diff includes the approved state change alongside the product.
- One design may be sufficient. Split out a product requirement, architecture,
  component, interface, decision or verification plan when another reader, independent consumer or change
  depends on it. Link the owning section from the design. Keep one source
  per decision. The directory discovers each saved record.

For long work, leave the last verified revision, command, observed result, open
decision and next safe check in the work record. On restart inspect the target
before repeating any operation. An unanswered request may have taken effect.

Run `python3 -IB tools/check_design.py --delegations`
for the committed boundaries and `python3 -IB tools/documents.py find TERM`
to locate their designs. See [delegation](../templates/design/README.md#delegate-work-inside-an-approved-architecture).

## Check exactly what will ship

Use Python 3.11+ and the [native toolchain](quality.md) in a clean isolated
checkout. Review executable changes first. Use disposable data and no production
credentials. Stage the complete intended slice. Choose one command for the stage.

```sh
python3 -IB tools/verify.py --staged
python3 -IB tools/verify.py --base origin/main --pr
python3 -IB tools/verify.py --release
```

Staged checks use HEAD as the base. A local plan commit alone cannot establish
approval. For submission use the actual target branch as the base, update
the topic branch first and verify the full committed range. This runs the
budget and history checks, context checks, native tools, design suites in
fresh copies and both repository test suites. The optional PR draft identifies
the checked revision and governing files. Supply the user effect, choices,
risk and recovery from the actual work. Follow [contribution rules](../CONTRIBUTING.md)
and the [risk policy](sdlc.md) for independent review and other required gates.

Without Git writes, use `python3 -IB tools/verify.py --preview ID` for the
context, that suite and native checks including new, non-ignored files.
A preview cannot verify a staged tree. Release checks require current independent
evaluations, active coverage and a clean checkout. Missing evidence blocks release.

## Read a committed result

Run `python3 -IB tools/check_design.py --review [ID]` in a disposable clean
checkout. Omit ID only when there is one active contract. Tests execute
project code. Use a read-only sandbox where compatible and no live credentials.
The command sends diagnostics to stderr and a single JSON result to stdout.

| Verdict | Exit | What the next contributor can conclude |
|---|---:|---|
| PASS | 0 | The named cases passed on this revision. Consider missing requirements separately. |
| FAIL | 1 | The completed suite has failed assertions. Inspect `failures` and the first mismatch. |
| UNKNOWN | 2 | The contract, inputs or observations are incomplete. Resolve `reason` before relying on the result. |

For [finite inputs](../templates/design/README.md#finite-inputs), `inputs`
counts completed invocations by case. Verify the declared set against the
decision and inspect how each method uses its argument.
Use the exact revision when citing a result. The registered cases bound this
claim. Inspect omissions, denied effects, recovery and evidence at the real
destination independently.

## Evaluate instructions and skills

Run `python3 -I tools/check_context.py --tasks` to get each task, its sources
and a digest of the input. Every project document and skill needs a matching
[task and counterexample](../evals/tasks.toml). Change designs have their own
executable cases. Keep hidden evaluation inputs outside the project under test.

For each affected task use fresh sessions with the previous and new tree, the
same approved facts, client, model, time and cost limits. Give the agent only
the request and its fixture. Separately observe the sources it found, decisions,
commands, saved files and effects. Replay a close valid control. Record task
digest, commit, client, model, observations, expected and actual result, elapsed
time, cost and unresolved limits with the review. Report omissions and forbidden
actions separately. A changed digest invalidates a previous behavior claim.
A successful catalog check establishes coverage, not agent performance.

Plan a rerun with `python3 -IB tools/check_context.py --impact BASE`.
It lists changed inputs for current tasks against a Git commit. Shared
authority and routing changes apply across their readers. Keep a phase's
execution details in its procedure. Keep document-specific guidance in its
own form. Only redundant terminal blank lines in Markdown are ignored.
For rollout evidence, follow [destination verification](delivery.md).

Use `python3 -IB tools/check_context.py --pending` to find missing or stale
reviews and their causes. For one affected task run
`python3 -IB tools/check_context.py --draft design` with the actual task ID.
It prints a failing TOML skeleton with the current digest and input paths.
Populate it from independent observations. Preserve prior evidence when
retesting. Neither command runs a model or grants qualification.

Before release, `python3 -I tools/check_context.py --qualify` also requires a
reviewed `evals/results/<task>.toml` per task. The top level contains the
`revision` from `--tasks`, the full tested `subject` commit ID, `client`, `model` and
independent `review` reference. Each of the `[trial]` and `[control]` tables
records a distinct run `id`, `expected`, a concrete `observation`, boolean
`passed`, nonnegative integer `elapsed_ms` and `cost_microusd` (millionths
of a US dollar). Record genuine zeroes only. List `missing` observations
and `forbidden_effects`, both empty for qualification. For exact facts
add named `[trial.checks]` or `[control.checks]` entries such as
`files_created = [0, 0]`. Expected and observed values must agree in
both type and value. Retain the source of each fact in the reviewed evidence.

New and edited result files are checked at submission. Historical results
can remain while a change is under evaluation. Missing, failed, stale and incomplete results
block qualification. Use a full checkout. The subject must belong to this history
and contain the same task definition and sources as the release. Protect these
files. Include an `[evidence]` table keyed by every quoted source path from
`--tasks`. Each value points to the observation that tested that input. One
observation may test several sources. For an unobserved route, run a focused
probe before marking it covered. The independent reviewer must check
the actual runs and identity. The parser cannot authenticate a report or infer
correctness from prose. Keep private logs, credentials and account data out of Git.

## What can block a change

The repository workflow compares the tested merge candidate with its base on PRs
and checks the new default branch against its previous revision on push.
`Required CI` needs a successful design job. Protect the workflow, checks, decisions
and test owners through the [repository settings](starter.md). A test cannot
decide that the product owner agreed, that the design is useful or that nobody
wrote code earlier. Review the actual problem, case quality and decision history.

Keep product work out of the reserved starter paths `.github/`, `tools/`,
`templates/`, `evals/`, the two client skill directories and `docs/changes/`. Documentation Markdown under `docs/`,
the starter's root guidance and standard metadata are outside the product path
check. Root `LICENSE` and `NOTICE` files may also use `.txt` or `.md`.
New files elsewhere, including build inputs and assets, require coverage.
A repository that ships files from a reserved path must first extend the classifier
and its controls under separate review.

Before a release, run `python3 -I tools/check_design.py --release` on the exact
clean, protected commit. This requires active coverage for the whole product and
replays its active cases. The [reusable workflow](../.github/workflows/qualify.yml)
provides that prerequisite to the project's release workflow. Bind the build,
installed smoke test, rollback check and destination observation to the same
revision and artifact digest. Hold production promotion if any observation is
missing. The starter does not build or deploy an application.

## Project records

- [Browse all project records](../templates/docs/README.md#project-records)

Run `python3 -IB tools/documents.py records` for saved documents or append
a kind such as `change`. Open the file for its scope, status and evidence.
Use this page for durable starting points. New records appear automatically.
