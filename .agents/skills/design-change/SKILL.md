---
name: design-change
description: Select or write project documents and design a new behavior with executable acceptance cases. Skip explanation-only tasks and repairs covered by an active design.
---

Run `python3 -IB tools/check_design.py --purpose` before product design.
For `DRAFT` identify the first observable proof and the owner's decision.
For `ON_FILE` read the committed decision. Separate permission to propose
from permission to implement. Identify who needs the outcome and what must
stay intact. Search the [project map](../../../docs/README.md) and existing definitions.

If plausible approaches disagree, use [research](../research/SKILL.md).
Record the decisive observation and what would reverse it in the plan.

Read `python3 -IB tools/check_design.py --delegations` before choosing an ID.
If the outcome and effects fit an active grant, use its prefix and keep the
generated Delegated header. Otherwise identify the owner's decision.
Check `python3 -IB tools/documents.py records change` for existing plans.
Check shared paths and incomplete plans before splitting work. Reuse the same plan
for the same outcome. Coordinate overlapping edits with the other author.
Let the catalog handle discovery. Avoid appending links for routine work.

Use the [catalog](../../../templates/docs/README.md#catalog) to choose the
smallest record that can own the decision. A single operation usually fits
inside its change. Independently shipped readers need a shared contract.
Link it from Basis instead of copying thresholds. Basis links govern the
change. Keep raw inputs, logs and background links in the discussion. Add another document only
for a different reader, decision or lifetime. Use
`python3 -IB tools/documents.py new KIND [SLUG]` for a missing record.

For a document-only task, follow the [handoff check](../../../templates/docs/README.md#handoff-without-the-conversation).
Read the saved document and run `python3 -IB tools/check_context.py --document KIND PATH`.
Resolve conflicting examples against the owner's rule. Keep unverified
history separate from the proposed result.

For the first operation run `python3 -IB tools/documents.py new change ID`.
Write the tests before running the baseline. Include a presence assertion in the behavior test for the absent
entry point. Follow the [change and executable cases](../../../templates/design/README.md).
Predict a convincing wrong outcome and the nearest valid control before
choosing a design. Name what would reverse that choice. Identify the owner
of state changes. When a write can fail without a reply, design two
executable cases before implementation. Interrupt just before persistence
and just after it. For each predict what the caller sees, what survives,
and the ordered attempts on retry. A correct final count can hide extra
writes. If a case is outside the contract, cite the constraint instead.

When every approved input can safely be tried in the time budget, declare
the [finite inputs](../../../templates/design/README.md#finite-inputs).
Group them by independently expected outcome. Otherwise explain what your
sample misses. Use `python3 -IB tools/documents.py cases ID` for a new suite, then write
real observations. Keep assertions within approved preconditions.
Run `python3 -IB tools/verify.py --preview ID` without creating a product stub.
Check the [risk tier](../../../docs/sdlc.md#decide-the-risk-before-writing)
against the printed minimum. A new promise needs at least Tier 2 even if
the implementation fits in one line. Record any reason for deeper review.
Repair setup errors. Explain why the failing observation isolates the user
need and what remains undecided. Refine the cases through independent review and CI.
Continue after the delegated plan lands.
