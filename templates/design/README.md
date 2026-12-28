# Write a change another agent can implement

Work from an approved [product purpose](../../WHITEPAPER.md). Pick a
specific person and outcome. Find the closest current implementation and
the strongest reason the proposed change could be wrong. Use the
[example design](example/spec.md) and [running assertions](example/test_example.py)
to see how much detail a handoff needs.

## Delegate work inside an approved architecture

A product owner can decide once which outcomes a component may deliver.
In the same governing review, accept the whitepaper and `docs/architecture.md`.
Name the preserved behavior, decision boundary and conditions for escalation.
For example, a team responsible for local imports can choose an algorithm or
add a recovery case without acquiring permission to contact another service.

Add one block to the architecture. Each lowercase area name reserves the
change ID prefix up to the first hyphen. Choose a new prefix and disjoint
component directories. Never use a product root as a catch-all.

````md
```delegation
[import]
roots = ["src/items/", "tests/items/"]
outcome = "Deduplicate a local import while preserving input order."
preserve = "Keep the input file unchanged and preserve the first occurrence."
escalate = "Any external write, new data retention or cross-batch identity."
```
````

1. Run `python3 -IB tools/check_design.py --owner-plan` to preview the exact
   optional CODEOWNERS block. The owner reviews this together with the architecture.
   In a destination that has authorized delegation, place it at the end of
   `.github/CODEOWNERS`, outside the managed section. Its two ownerless patterns
   per area cover only the component's change specs and colocated tests.
   Check for overlapping local ownership before adoption. Keep all protections on
   the whitepaper, architecture, tools and workflows. No command changes settings.
2. Land the governing review first. Confirm branch rules, source of required
   checks and effective review requests on a real PR. A repository requiring a
   human approval for every PR still requires one. A newly generated policy
   cannot grant authority to its own PR.
3. Run `python3 -IB tools/check_design.py --delegations` from the protected
   base. Read the outcome, invariant and escalation conditions. For work inside
   all three, run `python3 -IB tools/documents.py new change import-retry`.
   The generated `Delegated` record inherits both decisions. Search with
   `python3 -IB tools/documents.py find import`. The shared project index
   stays untouched even in a project using a manual map.
4. The agent drafts, revises and tests the proposal, obtains independent
   review and submits it through normal CI. After the plan lands, continue
   directly to implementation and activation. Keep the cases intact. An
   internal implementation note can change alone in the generated
   `### Implementation notes` section. Add a new plan for another behavior.
   Preserve both inherited links in Basis. Add any other governing inputs
   with their [exact approved scope](#partial-review).

Escalate a change to the promised outcome, shared contract, trust boundary,
permissions, data lifecycle, irreversible effects or an existing obligation.
Use the owner route for Tier 3 work. A path match cannot establish semantic
fit. The reviewer must compare the actual effect with the approved outcome
and exclusions. Continue unrelated in-scope work during that decision.

To stop an area, set `suspended = true` under its table and review the
regenerated ownership block in the same governing change. This restores the
previous owner rules for those paths and preserves existing tests. Suspension
freezes revisions, activation and repairs of covered work. To resume, review
the reopening and regenerated ownership separately on the protected base.
Keep the suspended entry for historical plans. For changes that have never
had a grant, the original owner process applies.

## Propose the behavior

Design work includes running the tests on the current product. Keep every
case inside the authorized domain. An undefined or excluded input cannot
justify a new requirement. Discuss any extension separately with the owner.

Keep the design and tests together in one directory. Choose a lowercase ID
with optional hyphens and digits. Start from [the change form](../docs/change.md).

```sh
python3 -IB tools/documents.py new change labels
```

Fill the header and link the governing sources under **Basis**. Keep the four sections
and the single TOML block. Link the whitepaper and any independently owned
contract with relative Markdown links. A shared definition must be Accepted
on the base before implementing against it. List the exact product paths the design covers.
Each lower_snake_case key under `[cases]` names one observable result.
Include the nearest valid case that could be accidentally rejected.

### Finite inputs

When the owner specifies a closed set of integers or strings and each can
be tried safely within the suite timeout, assign every input to one outcome.
For example, given cases `quiet` and `open` and hours 0 through 23, append
these tables **inside the existing TOML block** after `[cases]`.

```toml
[domain]
bounds = [0, 23]
[domain.inputs]
quiet = [[0, 7], [18, 23]]
open = [[8, 17]]
```

Both ends are inclusive. For strings use `values = ["on", "off"]` in place
of `bounds` and list strings per case, e.g. `quiet = ["off"]` and `open = ["on"]`.
Gaps, overlaps and extras fail. The runner calls `test_quiet(self, value)`
for each assigned value. Pass it through the real operation and assert the
independent result. Other cases still use `test_name(self)`. If the domain
is open or expensive, omit both tables, test boundaries and valid neighbors,
and explain remaining gaps. Do not extend the owner's input policy.

### Run the proposal

After completing the design, run `python3 -IB tools/documents.py cases labels`
with the actual ID. It creates one unfinished method per key and refuses to
overwrite a suite. Replace every `NotImplementedError` with a real observation.
Write `test_*.py` beside `spec.md` in the same directory using standard-library unittest.
Define exactly one `test_<key>` method per case. Exercise the public operation.
Use a subprocess to drive a CLI or a native test adapter for another stack.
Keep the check independent of the proposed algorithm. When bytes matter,
compare raw bytes. Text mode can silently normalize line endings. Observe attempted
effects separately when unchanged final state could conceal a forbidden write.
Use a bounded timeout and disposable fixtures. The suite has 120 seconds.

Run `python3 -IB tools/verify.py --preview labels` (use your ID) before
handoff. It checks this working copy without modifying Git. Then stage the
design, linked contracts and checks together, without product code. Confirm
discovery with `python3 -IB tools/documents.py records change`. Keep the
[project map](../docs/README.md#project-records) stable across independent
changes. Run the [staged check](../../docs/README.md#check-exactly-what-will-ship).
Each case must describe the desired result and remain valid after activation.
Keep a missing-entry assertion inside the relevant behavior tests. Never add
a case that requires the feature to stay absent. Keep setup diagnostics and
baseline observations outside the case list.
At least one assertion must fail on the existing product. Identify which one and
why. If the feature is absent, assert the expected public entry exists before
calling it. An import error, skip or crash invalidates the run. A wrong assertion
can satisfy the mechanical failure condition. The reviewer must inspect the
failure, check a valid neighbor and reject unrelated failures and tautologies.

Submit the proposal for independent review. Outside a delegation, the accountable owner
records `**Status** Accepted` and an actual decision reference in `**Review**`
before the plan lands on the base. Within a delegation keep the generated header.
For both routes keep `state = "planned"`. Review its assumptions, changed
obligations and reproduction. The protected base must contain the reviewed
`planned` revision before the implementation PR. Two commits in the same PR
do not provide this separation.

## Implement and observe

Start from that base. After implementing run
`python3 -IB tools/verify.py --implement labels` with the actual ID.
It checks the reviewed inputs, scoped edits, cases and quality before changing
only `state = "planned"` to `state = "active"` in the design. A failed check
leaves the pending change for repair. Preview alone never activates a plan.
An interrupted activation can be repeated. Check the diff before submission. Deliver the scoped product edits, current documentation, public
tests and generated interfaces together. Keep the reviewed acceptance tests
unchanged. The submission check replays the approved baseline on its actual
base and checks that each declared path exists before or after activation.
Run the staged check and the product itself. Every active case must
pass. A later repair within the same promise can reuse the active design.

To record existing behavior in an adopted repository, use a separate
design-only PR with `state = "active"`. Every listed file must already exist
on the base and every assertion must pass on that unchanged product.
Record owner acceptance before submitting this active contract. Do not
introduce an artificial defect just to get a failing baseline.

To cancel a plan, remove its pending design directory and any manual links in a separate
reviewed change under the applicable authority. Record the reason in the review. Keep product files
unchanged. A plan on a shared path otherwise blocks unrelated repairs there.

For an additional behavior use a new ID. Existing active cases remain mandatory.
If the new behavior conflicts with an existing contract, stop and seek a reviewed
migration of that obligation. The starter does not auto-retire contracts.
Do not change the expectation in the implementation PR to remove a failure.

For review, give the exact revision, cases, actual results, a counterexample,
remaining limitations and rollback or recovery instructions. A different agent
should be able to reproduce the result without the previous conversation.

## Partial review

A governing document can contain agreed behavior alongside open questions.
Use a full decision for the whitepaper, a delegation grant and the plan
itself. When an owner approves just one section for one change, record the
actual decision in the supporting document, for example

```md
**Status** Accepted in part · **Owner** Product · **Review** Decision 8 · **Scope** import-items#first-delivery
```

Under Basis in `docs/changes/import-items/spec.md`, link directly to that
section, for example `[Order](../../PRD.md#first-delivery)`.
Use a unique heading such as `## First delivery`. Separate additional
`change-id#section` pairs with a comma and a space. Each link must match its
own pair. Other changes, other sections and the whole document remain open.
Keep background outside Basis. Review the decision on the base before use.
