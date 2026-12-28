# From a request to a maintained product

A useful handoff lets someone without the original conversation answer three
questions. What can a user do now? Why was this behavior chosen? How would we
recognize and recover from a regression?

## Start with the outcome

Read the [product decision](../WHITEPAPER.md), [judgment criteria](../TASTE.md)
and [engineering principles](../PRINCIPLES.md) for the affected area. Reproduce
one real path. Identify the result, the constraint that matters most and a
convincing wrong result. Look up uncertain behavior at the source. Test the
assumption most likely to change the decision before committing to the design.

When evidence conflicts or a version could change the choice, run the
[research procedure](../.agents/skills/research/SKILL.md) before deciding.
Keep its result where the next person will use it. For instance, if the
recommended importer reorders a retry, put the observed input and output
in the existing plan and test that case. An implementation detail inside
an approved boundary needs no new governing record.

If the answer already exists, show the evidence. If the obstacle is a broken
promise, preserve it and add a regression test. For a new promise, write a
[change and runnable examples](../templates/design/README.md). Keep the product
unchanged until the reviewed plan is on the protected base. An unresolved
owner decision holds only the work that needs it.

The owner can authorize a set of outcomes in the whitepaper and architecture.
Use the [delegation procedure](../templates/design/README.md#delegate-work-inside-an-approved-architecture).
The agent owns detailed specs, iterations, tests and implementation inside
the grant. Keep independent review for each proposal and implementation.
A new authority, trust boundary or conflicting promise returns to the owner.

## Write for the next decision

Use the [catalog](../templates/docs/README.md) to find the record whose owner
can change the answer. Amend it in place. Create another record when a different
reader, authority or lifetime requires it. A one-off calculation can live in
its design. Two teams releasing independently need a shared contract even if
the computation is one line. Keep the example and failure in the change and link
the contract. Never maintain competing copies of its threshold.

Write the rejected option, evidence that would overturn the choice and recovery
path where they will still be found after the PR closes. Keep transient progress
in the work record. When resuming, check the actual destination before retrying
an uncertain operation. Retire superseded guidance with a link to its successor.

## Decide the risk before writing

Apply the highest applicable tier. A file count only supplies a lower bound.
Respect protected owners and the authority actually delegated to the agent.

| Tier | Examples | Required review beyond the common checks |
|---|---|---|
| 1 | Local correction, at most three files and 80 changed lines, no protected path or changed promise | Deterministic checks and CI. No extra model audit or human interruption for delegated work outside owned paths. |
| 2 | New behavior, activation, feature, interface or refactor | Scoped design, one fresh independent audit before push and code review on the proposed revision. Verify UI changes on screen. |
| 3 | Trust, access, secrets, financial rules, schemas, new dependencies, CI, governing documents and checks | Review failure modes, boundaries and recovery. Deep independent audit, property and mutation checks on core invariants, dependency and static security analysis, code and security reviews and explicit maintainer decision. |

For Tier 3 protocols model the design before coding when at least two apply
to the same operation. Look for concurrent authoritative writes, multi-store
recovery or an unknown external effect, irreversible authority or financial
consequences, and asynchronous multi-phase changes. Keep a small model (aim for fewer than 250 lines).
Use [the formal record](../templates/docs/formal.md) under `docs/formal/`.
Link the reviewed model revision, tool versions, replay instructions and
observations. To version executable models under `specs/formal/`, first add
a reviewed path classification and a native verification job with a failing
control. Until then keep executable models in a separate reviewed workspace. Check normal completion,
failure, bounded progress and action coverage. Break each key invariant on
purpose and demand the expected counterexample. Replay traces against real
operations. A syntax failure cannot validate a model. Follow stricter project
requirements where applicable.

## Evaluate a change to agent guidance

Use `python3 -IB tools/check_context.py --tasks` to find the affected tasks.
Before editing, freeze a realistic request, expected result, plausible wrong
answer, cost limit and a control where doing less is correct. Use fresh
consumers with the same inputs on both revisions. Keep the answer key out
of their checkouts. Check tool output and saved files independently.

For research, supply a release claim that conflicts with the installed
version. Make the two options agree once and differ on retry. Reverse the
correct choice in a second installation. Check the actual retry result,
then have a fresh agent implement from the reviewed files. For a plain
lookup, check for unnecessary work or writes. Count procedure reads
separately from correct decisions. Preserve failed and missing runs.

Use `python3 -IB tools/check_context.py --draft research` for an empty
record. Each trial and control needs at least one named pair of expected
and observed values, in matching units. A reviewer checks the observation
against the source. Ordinary CI validates submitted records offline.
A new consumer still needs its own evaluation before qualification.

## Make a reversible change

Use a clean isolated worktree with its own ports, data and build outputs.
Use one writer per component. Parallelize independent investigations and checks.
A commit explains a coherent decision. A PR is the unit another maintainer can
review, merge and recover. Split at a working boundary before exceeding the
[batch limits](../CONTRIBUTING.md). Keep required migrations and their recovery
steps together. For a reviewed plan activate only its state, preserving the
tests and expectations. Deliver the implementation, generated interfaces and
current usage documentation together.

## Collect evidence before pushing

Use the [committed case result](README.md#read-a-committed-result) as the
record of what actually ran. Keep the verdict, revision and cases together.
Automate comparisons wherever a reviewed reference and observable inputs
exist. An independent reviewer judges whether that reference captures the
right promise. Record disputed requirements separately from failed checks.

Run the [local checks](README.md#check-exactly-what-will-ship) first. The
following questions require different evidence.

| Question | Evidence and response to failure |
|---|---|
| Is the code maintainable and complete? | Run [native tools](quality.md), strict types, architecture checks and project suites. Check the actual package targets. Resolve omissions and skipped tests at the source. |
| Did the promised behavior survive? | Drive the public operation. Observe a valid neighbor, denied effect, interruption, replay and durable state where relevant. A regression should fail before the repair. Keep tests independent of the implementation algorithm. |
| Can a fresh agent make the right decision? | [Evaluate changed guidance](README.md#evaluate-instructions-and-skills) with the same cases on both revisions. Count harmful actions, missed actions, recovery, time and cost separately. A passing test cannot detect an omitted requirement. |
| Is it safe to submit? | Run whitespace and budget checks, gitleaks, OSV dependency scans, actionlint and offline zizmor. Use locked dependencies and the approved install cooldown. Inspect the real UI across viewport, theme and accessibility states when relevant. |
| Should this change exist? | The independent reviewer derives the expected result first. Remove unnecessary machinery. Reproduce each credible defect or show the exact path. Check owner authority, exclusions, adverse effects and cost shifted to other teams. |

Prefer existing native rules. Add a repository check when a repeated mistake
has a stable observable signal. For a context-dependent decision, record the
tradeoff and a case that would reverse it. Remove obsolete rules after checking
that their failure cases remain covered. Keep local and required CI deterministic.
Use paid trials only for decisions that need actual agent behavior.

## Review, release and learn

Keep work local or in draft until checks pass. Submit a [reviewable PR](../CONTRIBUTING.md).
Require green `Required CI`, independent review and applicable owner approvals
on the final revision. Fix confirmed issues with a regression case, identify
the fixing commit and recheck. After two or three rounds of new findings, split
the change or resolve the disputed decision. Automerge only delegated Tier 1
and Tier 2 work outside owner gates when repository policy permits it.

After squash merge verify the default branch checks before retiring the branch
and worktree. For release qualify the source, verify the built artifact in its
target, obtain the applicable authorization and observe the actual operation.
Keep preproduction and production evidence separate. Respect stop thresholds
and verify recovery. Feed incidents back into the owning design, test or
evaluation. Track rework, reviewer time, model usage, CI time and elapsed time
alongside outcomes. A faster step is useful when it improves the whole delivery.

Tie the release decision to a [destination observation](delivery.md). Trigger
it on installation and window closure. Retain both the original failure and
the recovery attempt, even when the user saw the same final state. Assign an
owner to close unknown effects and measure time to verified user success.

## Resume a change

From a clean checkout use `python3 -IB tools/verify.py --status ID --against SHA --json`
with the full protected base revision. Omit the comparison if unknown. Check
the returned contract, cases, paths and dependencies. A local match is a
candidate for delegation only. Compare the live base and head, repository
registration, applicable rules, changed paths and actual review requests.
Draft requests can be deferred. An absent request cannot prove an exemption.
Keep mandatory review for governing changes and Tier 3. If work extends a
grant, separate the new decision and continue the work already covered.

For active behavior run `python3 -IB tools/check_design.py --review ID`
in isolation. Save its JSON outside the checkout. Supply `--case-report FILE`
to the status command to reconcile the reported revision, IDs, input counts
and verdict. Status never runs product code or authenticates that report.
A passing report still needs independent counterexamples, release checks
and a destination observation. A dirty tree calls for inspecting local edits.

## Resume after a provider decision

Use a single trusted event receiver for the organization. Authenticate
delivery, deduplicate and reconcile current provider facts there. On each
decision independently pin the repository, PR number and both revisions.
Have the adapter add the observed base to the decision. Use a monotonic
sequence per repository and PR across revisions and receiver restarts.
Keep the SQLite ledger on persistent operator storage outside the checkout.
For a new PR the trusted adapter first reconciles existing work and runs
the command below once with `--register` in place of `--receive` and no input.
Never register on delivery or on restart. A missing file or row stops
delivery. Restore the original ledger and reconcile completed effects
against independent records before resuming. An empty ledger cannot
establish that a PR is new.

```sh
python3 -IB tools/resume.py --repo "$repo" --pr "$number" --head "$head" \
  --base "$base" --ledger "$ledger" --receive < "$decision"
```

The input is one reconciled JSON object with `repo`, `pr`, `head`, `base`,
integer `seq`, `state`, `blockers` (list of reasons) and `phase` (null unless
an effect is in flight). Never pass a raw webhook or PR content. Use the
trusted installed tool. A queued item proposes local work only.

| Decision | Local follow-up |
| --- | --- |
| `REQUEST_REVIEW` | Prepare a review packet with outcomes, counterexample, recovery and open decisions. |
| `ACTION_REQUIRED` | Inspect the findings. |
| `OBSERVE`, `MANUAL`, `DISPATCH` | Summarize checks, prepare a decision or recheck authority, respectively. |
| `CONFIRM_TREE` | Verify the destination, including when waiting for main. |
| Hold, withdrawal or unresolved effect | Retire the prior suggestion and reconcile. |

A repeated decision keeps the same work key. After interruption use the
same arguments with `--pending` in place of `--receive`. Have one consumer
check that key and fresh provider facts before acting. Deduplicate its own
results by key. After confirming completion, use `--ack KEY`. Superseded
keys cannot close newer work. A disconnect, missing ledger or ambiguous
write requires reconciliation. Never replay an external effect from this
queue. It grants no approval or permission to publish, merge or deploy.

## Prepare measured evaluations

Use `python3 -IB tools/check_context.py --prepare batch.json` to validate
multiple measured pairs together. Supply a JSON object keyed by task name.
Each value has the same fields as the parsed `--draft TASK` TOML, omitting
`review`. Pin the tested commit in `subject` and the input digest in
`revision`. Include a distinct ID per run, measured duration and cost,
named checks, and observation references for every source. Keep unsuccessful
and incomplete runs in the experiment record. Only passing pairs can be
submitted for sign-off.

The command returns a JSON map of unsigned TOML strings without writing.
An independent reviewer checks the actual work, adds their review reference
and submits each accepted record under `evals/results/TASK.toml`.
Recheck `python3 -IB tools/check_context.py --pending`, then run the full
`python3 -IB tools/verify.py --release` before considering delivery.
