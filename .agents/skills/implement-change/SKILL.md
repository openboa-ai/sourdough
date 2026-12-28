---
name: implement-change
description: Implement, repair or resume a reviewed behavior. Skip open proposals, design decisions and independent reviews.
---

Use the handoff's case IDs and paths to find the [owning decision](../../../docs/README.md#find-the-source) by path
or case. Read the actual base version of `docs/changes/ID/spec.md`, its Basis
and the nearest component guidance. A background draft may have a different
status from the implementation plan. For delegated work compare the effects
with the grant. Continue the approved part while isolating any new authority.
Resolve unfinished external actions at the destination before retrying.
For an interrupted write check both possibilities, including a committed
change whose reply was lost. Count attempts as well as accepted writes.

For uncertain runtime or dependency behavior, use [research](../research/SKILL.md)
to compare the installed version against the reviewed examples.

Reproduce the user's problem on the approved base. Run
`python3 -IB tools/verify.py --preview ID` and inspect the reason for any
failure. Preserve the expectations. For a new behavior that exceeds the
approved scope, identify the decision needed before implementing it.

Choose the smallest implementation that works through the public operation,
including the nearest valid alternative and recovery. Verify unfamiliar
interfaces at the source. **After editing the product**, finish a reviewed
plan with `python3 -IB tools/verify.py --implement ID`. This checks the
unchanged suite and quality before activating the design. Check the diff
for both the product and `state = "active"`. If still planned, resolve the
reported failure and rerun. Never treat a passing unit test alone as done.
For an already active repair keep the contract intact and repeat the preview.
Check the real outcome where a passing test could miss it.

Use the [submission checks](../../../docs/README.md#check-exactly-what-will-ship)
for the exact files when authorized. Report unresolved observations and
the first safe recovery step. Distinguish local verification from delivery.
