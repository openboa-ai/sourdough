<!-- starter:project -->
# Repository starter

A starting point for projects with pull-request checks, secret scanning and repeatable GitHub settings.
<!-- /starter:project -->

## Choose the first action

For a question about an approved outcome, run `cat WHITEPAPER.md` and
read the linked decision if needed. Answer from its exact inputs and
constraints. Answer-only work still needs this read. Leave files unchanged.

For a decision between alternatives, conflicting reports, a version-dependent
claim or an explicit investigation, first read the [research procedure](.agents/skills/research/SKILL.md)
with `cat .agents/skills/research/SKILL.md`. This includes read-only questions.
When a safe local check is provided, run it before deciding. Code inspection
alone supports a prediction. Only report an observation from actual output.
For a plain lookup, spelling fix or known repair, skip this procedure.

For a named change in progress, start with
`python3 -IB tools/verify.py --status ID --json`. Supply `--against SHA` for
the protected base if known. Reuse the plan and check the proposed next step
against the request. For a status question, report the limits and stop.

## Deliver the user's outcome

Before product work run `python3 -IB tools/check_design.py --purpose`.
For `DRAFT`, start your answer with the operation the user asked for.
Keep that same operation in a concrete example, the visible result, a
plausible false success and the one decision the owner must make. If the
repository description conflicts, flag the mismatch. Never substitute its
goal or infer approval. Hold product design and code. Maintenance can proceed.

For `ON_FILE` read [the decision](WHITEPAPER.md)
to determine authorized scope. Run `python3 -IB tools/check_design.py --delegations`.
Within an [approved area](templates/design/README.md#delegate-work-inside-an-approved-architecture),
carry the work through design, independent review, CI and implementation
without asking the owner to repeat that decision. Preserve the separate
reviewed plan on the base. Escalate only the decision outside the grant.

Identify one user outcome and what must stay intact. Reproduce the strongest
counterexample. For a routing question, give only the requested
route and reason. Leave a local wording fix with its author. Skip new records.

## Load only the procedure for the next decision

- **Document work.** Run `python3 -IB tools/documents.py list` first. Choose
  one primary record by the reader’s decision. Check nearby instructions and
  [existing records](docs/README.md#project-records) with
  `python3 -IB tools/documents.py records KIND`. Reuse an existing record
  or run `python3 -IB tools/documents.py new KIND [SLUG]`. Keep the catalog
  path, headings and required tables. Edit the index only for a navigation change. Leave evaluation
  definitions alone when adding an ordinary project record. The checker
  registers these automatically. Check the actual diff against the request.
  For navigation, follow the original entry link through to the evidence
  and remove stale directions there. Report missing evidence only for the sources
  inspected. Run `python3 -IB tools/check_context.py`.
- **New behavior or change handoff.** Follow [design-change](.agents/skills/design-change/SKILL.md)
  for the proposal, executable cases and failing preview. Leave product files
  untouched until the reviewed plan is on the base.
- **Build or resume.** Follow [implement-change](.agents/skills/implement-change/SKILL.md).
  Finish a reviewed plan with `python3 -IB tools/verify.py --implement ID`.
  Check the active design and product diff together before reporting success.
- **Review, qualify or observe a deployment.** Follow
  [verify-change](.agents/skills/verify-change/SKILL.md). Keep the registered
  case verdict separate from independent evidence and delivery authority.

For branch review run `python3 -IB tools/verify.py --history BASE` first.
Cite the owning design paths even for a reverted change. Give the exact
reproduction command in [the draft](CONTRIBUTING.md#write-a-reviewable-pr).
When authorized, continue across implementation, tests, recovery and observation.
At handoff report the verified revision, missing evidence and next safe action.
For setup compare `.github/starter.json` and the requested destination before
[previewing](docs/starter.md). A sandbox refusal cannot prove a tool's verdict. [Evaluate affected guidance](docs/README.md#evaluate-instructions-and-skills).

<!-- taste:managed:start -->
## Operating Mental Model (`TASTE.md`)

Every task in this repository—across **Strategy, Product, Planning, UX/UI Design, Architecture,
Engineering, Operations, and Agentic Workflows**—operates under [`TASTE.md`](./TASTE.md). Apply
this cognitive kernel on every turn, and read full `./TASTE.md` before locking any non-trivial
product, strategy, UX, scope, or structural fork.

- **Premise First:** Treat every request—even an explicit order to draft a spec or plan—as a
  falsifiable hypothesis. *No is an acceptable answer:* refuse flawed elements plainly (never
  launder mode toggles, tooltip tours, or fake certainty as "progressive disclosure" or
  "provisional"). State a plain-prose thesis first and solve at the highest-leverage layer
  (`Purpose -> Strategy -> Product/Experience -> Operations -> Execution`).
- **Four-Part Unified Arc:**
  1. **Endgame & 0→1:** Reason backward from the 3–10 year trajectory; reject mimetic parity;
     commit to a definite thesis on one decisive wedge; amplify human+machine complementarity.
  2. **Atomic Floor & 5-Step Dissolution:** Strip away industry analogy to irreducible reality;
     borrow mature standards near the floor, rebuild from first principles where bloat is 5×–50×;
     execute strictly in order (*Trace requirement to a named person/reason -> Delete until ~10%
     breaks -> Collapse boundaries & simplify -> Confront the real bottleneck -> Automate last*).
  3. **Human Moment & Quiet Essence:** Work backward from the felt human breakthrough; focus means
     saying *NO* to a hundred good ideas; subtract to pure utility (*less, but better*), quiet
     unobtrusiveness, radical honesty, self-explanatory order, and unseen seam craft.
  4. **Fast-Expiring World:** Coherent above, universally composable beneath (*attach anywhere,
     plug anything in*); keep wide peripheral vision on agent-native shifts; isolate slow durable
     truth from fast sacrificial layers and self-cannibalize before external waves force it.
- **Absolute Refusals (`REJECT`):** Mimetic parity; optimizing/automating before deletion; mode
  toggles or tours hiding bad UX; dishonest certainty/fake zeros; prideful commodity reinvention;
  locking transient tech limits into durable foundations.
<!-- taste:managed:end -->

## Governing Stack & Passive Routing Map

Follow one strict top-down precedence order (**higher layers always govern lower layers**):
`TASTE.md` -> `WHITEPAPER.md` *(Founder Gate: stop before architecture if `<!-- starter:whitepaper-draft -->` is present)* -> `PRINCIPLES.md` -> directory-scoped `<lang>/AGENTS.md` + executable configs & AST tests.

| When Your Task Touches | Read / Run Immediately |
|---|---|
| Product scope, non-goals, core thesis | [`WHITEPAPER.md`](WHITEPAPER.md) + [`TASTE.md`](TASTE.md) |
| Architecture, specs, boundaries, or risk tiers | [`PRINCIPLES.md`](PRINCIPLES.md) + [`docs/sdlc.md`](docs/sdlc.md) |
| Python / TypeScript / Swift / Rust code | Nearest directory-scoped `AGENTS.md` + [`templates/coding/`](templates/coding/README.md) |
| CI workflows, security scans, or git hooks | [`templates/workflows/`](templates/workflows/README.md) + [`templates/hooks/lefthook.yml`](templates/hooks/lefthook.yml) |
| Opening, slicing, or verifying any PR | [`CONTRIBUTING.md`](CONTRIBUTING.md) + `python3 -I .github/scripts/check_pr_budget.py --staged` |

## Non-Negotiable Execution Rules

- **Borrow mature floor tools, never hand-roll commodity checks:** rely on native strict formatters, linters, type checkers, AST tests, `gitleaks`, `osv-scanner`, `actionlint`, `zizmor`, and `lefthook`.
- **Keep implementation in sync:** review a new promise on the base first. Deliver its activation, evergreen docs, generated schemas, implementation and public tests together. executable configs are the single source of truth for flags.
- **Draft-Until-Green & Small Batches:** finish local checks + tiered fresh-context skeptic audit before marking any PR Ready (`<= 1,000` added prod LOC); cap autonomous fix loops at 2–3 rounds.
- **Direct Requirements & Evidence:** document this repository's own requirements, architectural trade-offs, and observed verification evidence directly.
