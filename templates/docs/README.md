# Choose a document by the decision it owns

Start at the [project index](../../docs/README.md#project-records).
Read the current authority and reuse its identifiers. Answer questions without
creating files. Update an existing definition in place. A simple new behavior
normally needs just one change and its tests. Add a separate record when a
different decision, reader, lifecycle or independent consumer needs it.

## Project records

Run `python3 -IB tools/documents.py records` from the repository root.
Append a kind to narrow the list or `--json` for automation. Pass `index`
or `whitepaper` explicitly for those two entry points. It reads the
same catalog paths as CI, including new files before staging and excluding
ignored or deleted files. Use `python3 -IB tools/documents.py find TERM`
to search by ID or content. Open the file for its current decision. Listing
a draft grants no authority. `records change` shows declared product paths.
`shared` marks exact overlap between local plans, including active ones.
Read the shared rules before editing. An incomplete plan may hide overlaps.
Other branches become visible only once their files reach this checkout.

Give independent records distinct IDs. Each author edits the owning file
and its checks. Reserve the project map for real navigation changes. When
two changes need the same rule, settle its definition together and link it
from both. Never combine conflicting approvals automatically.

Older projects with a manual map still require one link per ordinary record.
To switch, preserve curated links and put this single visible line under
`## Project records` in `docs/README.md`. Run the listing and context checks
before and after the switch. Check the same files and their approval state.

```md
- [Browse all project records](../templates/docs/README.md#project-records)
```

## Partial review

For a decision covering only part of a document, follow the [scope rules](../design/README.md#partial-review). Keep all other decisions open.

## Catalog

Use the first column as the kind for `python3 -IB tools/documents.py new KIND [SLUG]`.
The command creates a discoverable draft. Supply a lowercase hyphenated slug
only where indicated. The index and whitepaper already exist. Edit those in
place, preserving managed regions, approval markers and existing navigation.
Never treat a reserved path or a template as an approved design.

| Kind | Destination | Create or consult when |
|---|---|---|
| [index](index.md) | `docs/README.md` | Repair navigation in place. Bound missing evidence to sources inspected. Link the current rule, cases, checkpoint and evidence. Preserve retired history. |
| [whitepaper](whitepaper.md) | `WHITEPAPER.md` | Draft the requested outcome. Flag a mismatch with the repository summary. The owner decides purpose, authority and first proof. |
| [glossary](glossary.md) | `docs/glossary.md` | Resolve conflicting shared terms, aliases, identifiers or units across readers. |
| [product](product.md) | `docs/PRD.md` | Cross-team user promises and limits. Link requirements to observed cases by ID in both tables. Use security for enforcement at a trust boundary. |
| [acceptance](acceptance.md) | `docs/prd-acceptance.md` | Worked examples settle which outcomes satisfy an agreed rule, including refusals and replays. |
| [metric](metric.md) | `docs/metrics/{slug}.md` | A calculation, population or denominator needs a single definition. |
| [evaluation](evaluation.md) | `docs/evaluations/{slug}.md` | Freeze the comparator, sampling and decision rule before measuring an uncertain outcome. |
| [architecture](architecture.md) | `docs/architecture.md` | Decisions about responsibilities, dependencies or system boundaries affect multiple parts. |
| [deployment](deployment.md) | `docs/architecture/deployment.md` | Runtime placement, replicas, shared failure or isolation matters. |
| [component](component.md) | `docs/design/{slug}.md` | Explain how existing code works inside a module, including concurrency and restart. |
| [interface](interface.md) | `docs/interfaces/{slug}.md` | Independently released consumers need one wire, command, event or API contract. |
| [data](data.md) | `docs/data/{slug}.md` | Persistent identity, ownership, constraints or migrations need agreement. |
| [security](security.md) | `docs/security/{slug}.md` | Who may access protected data, when authority expires and where permission must be rechecked. |
| [client](client.md) | `docs/client/{slug}.md` | Define client feedback, including denial wording, interaction states, accessibility and recovery. |
| [investigation](investigation.md) | `docs/investigations/{slug}.md` | Investigate causes. Test competing explanations against the actual source data. |
| [proposal](proposal.md) | `docs/proposals/{slug}.md` | Material alternatives are still open and need a decision. |
| [decision](decision.md) | `docs/decisions/{slug}.md` | Preserve an actual choice, its authority, rationale and conditions for reconsideration. |
| [change](change.md) | `docs/changes/{slug}/spec.md` | Plan one behavior before coding. Supply runnable acceptance cases and preview the failing baseline. |
| [formal](formal.md) | `docs/formal/{slug}.md` | Scope of supplied proofs or state exploration, including assumptions, bounds and vacuity. |
| [verification](verification.md) | `docs/verification/{slug}.md` | How a tester will run the checks, reset state and collect independent evidence. |
| [record](record.md) | `docs/evidence/{slug}.md` | Preserve observed attempts and gaps in a particular run. Use formal for proof coverage. |
| [release](release.md) | `docs/releases/{slug}.md` | Decide eligibility for one artifact and target. Prepare its user notice and link the shipped release notes. |
| [runbook](runbook.md) | `docs/runbooks/{slug}.md` | An operator needs a repeatable procedure with stop and recovery conditions, including installation. |
| [incident](incident.md) | `docs/incidents/{slug}.md` | Preserve an actual disruption, response, impact and follow-up. |

## Write and review

1. State what must remain true and a counterexample before choosing the approach.
   Separate observed facts, assumptions and proposed decisions. Mark unknowns
   with their owner, resolution evidence and the action they block.
2. Preserve the headings, fill in the prompts and keep identifiers stable. For
   an inapplicable section explain why. Use ordinary relative Markdown links
   from the destination. A change links its governing records under **Basis**.
   Keep the actual cases and failure observation beside the change.
3. For a new public boundary, an interface owns compatibility. An architecture
   view is useful only if responsibilities change. A verification plan sets
   expectations, a record preserves results and a release decision names the
   exact artifact and target. Link these when needed. Avoid copying thresholds.
4. Find the saved path with `python3 -IB tools/documents.py records`.
   Run `python3 -IB tools/check_context.py`. Follow the governing links.
   Check the rendered text, tables and [figures](figures.md). Give a fresh
   reader the checkout to locate the entry point, reproduce the decisive case
   and identify the next safe step. Use [repository profiles](repository.md)
   when editing managed documents or working across sessions.

## Handoff without the conversation

Give the next person one authoritative rule. Preserve the public entry point,
valid domain, units, exact result on every branch, dependencies and forbidden
effects. Name what can be retried safely. Separate observed history from the
new promise. Keep the status from the form until the appropriate decision.
If something is unknown, say which decision is blocked.

Before handing off, derive one expected result on each side of every boundary
directly from the owner's rule. Check the prose, tables, diagrams, accessible
descriptions and examples against those results. For a named result, preserve
the exact token. Formatting a number applies only to a numeric result. Remove
duplicate copies where the reader can use one definition. A counterexample
should produce a different outcome under the mistaken rule.

Read the saved file back. Run
`python3 -IB tools/check_context.py --document KIND PATH` on the actual record
before the full inventory check. For a project-specific catalog, visual guide
or maintenance handoff use `README`, `figures` or `repository`. This checks
structure and links. Have a fresh reader derive behavior from that file
without the original brief, then compare it to the owner's expectations.

## Authority and history

References move from Draft through In review to Accepted or Superseded.
Proposals and decisions can be Declined. A decision begins as Proposed.
Preserve alternatives and link successors. A plan is fixed before execution.
A record moves to Recorded and corrections remain traceable. An incident
closes only after follow-up or explicit disposition. A release starts Pending.
Assess Eligible, Blocked or Inconclusive separately from permission to deploy.

Only the accountable reviewer can accept a reference. Cite the decision in
**Review**. A change's protected review is the authority for its frozen inputs.
Its operational state is separate from that decision. Never edit a reviewed
expectation to make an implementation pass. Keep later checkpoints and
[observations](record.md) outside the frozen specification. Preserve all
required [risk controls](../../docs/sdlc.md).
