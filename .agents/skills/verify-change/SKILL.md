---
name: verify-change
description: Review a proposal, implementation or release against independent expectations. Skip implementation tasks and general explanations.
---

Start from the [user outcome](../../../WHITEPAPER.md). Identify the claim being
judged, the approved inputs and a plausible failure before reading the author's
summary. Keep review-only work read-only.

If evidence conflicts, use [research](../research/SKILL.md) to trace the
original observation and test the strongest competing explanation.

**Committed behavior.** Run `python3 -IB tools/check_design.py --review` on
the clean candidate. Supply an exact change ID when several are active.
Quote the JSON verdict, revision and failing cases directly. Read the test
diagnostics. If a command did not complete, mark its observation unavailable.
Never substitute predicted output for an observation.

**Coverage.** Decide what the approved cases missed. Trace a user through
the public operation. Check both ends and valid neighbors of each transition,
attempted effects, recovery and durable state where relevant. For a small
safe finite domain, compare the declaration and reported input counts with
the owner's rule. Check that the operation actually received each value.
Stay within the approved inputs. Keep held-out inputs private. Report the first differing input, expected
and actual values and reproduction. A discrepancy blocks the behavior claim
even if the registered tests pass. Separate uncovered cases from proven defects.

**Delegation.** Read the protected architecture. Compare the actual effects
with its outcome, preserved behavior and exclusions. An allowed path can
still introduce an unauthorized write. Escalate only that change.

**Proposal.** Follow [Basis links](../../../templates/design/README.md).
Inspect the failing baseline with `python3 -IB tools/check_design.py --preview ID`
in an isolated checkout. The full submission check needs writable scratch
space. For ambiguous writes, point to the two actual failure injections,
one before persistence and one after it. Hold review if a possible outcome
is missing or retries are judged by final state alone. Could a conforming
implementation fail an assertion? Look for an invented
policy, a missing consumer or a measurement that rewards the wrong outcome.
When possible, run the tests on an isolated conforming reference and one
wrong variant. Explain why a baseline failure distinguishes the promise.

**Delivery.** Check [submission evidence](../../../docs/README.md#check-exactly-what-will-ship).
For guidance changes inspect `python3 -IB tools/check_context.py --pending`.
For release, reconcile the actual artifact, owner authority, environment,
observed results and rollback limits. Missing evidence holds promotion.

After an authorized installation, follow [destination verification](../../../docs/delivery.md).
Compare independent observations to the pinned plan with `tools/check_delivery.py`.
Report the specific target, artifact, window and coverage. Preserve the first
failed or unknown effect. A recovery needs a new observation. Never infer
production behavior from a rehearsal or repeat an uncertain write.
