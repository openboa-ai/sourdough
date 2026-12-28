# {Scope} acceptance criteria

**Status** Draft · **Owner** {accountable role} · **Review** {pending or record}

**Basis** {requirement IDs, scenario IDs and definitions that determine the outcome}

## Observation rules

{Name the independent observer, allowed fixtures, clock, observation window and completion signal. Which history would reveal a forbidden attempt even if the final state were restored? How will you check its coverage?}

## Cases

### {Case ID} · {Observable behavior}

**Requirement** {governing clause} · **Environment** {scope} · **Executable case** {design and case key}

| Stage | Inputs or event | Required state and output | Forbidden effect | Independent observation |
|---|---|---|---|---|
| Start | {identity, authority, revision and units} | {initial values} | {unwanted setup change} | {source of starting state} |
| Trigger | {ordered input or action} | {visible result and deadline} | {even a temporary violation} | {evidence at the destination} |
| Recovery | {interruption or correction} | {remaining duties and safe retry condition} | {what must never repeat} | {history across attempts} |

#### Counterexamples

| Change one fact | Expected difference | What stays true |
|---|---|---|
| {boundary value, missing proof or revoked right} | {new decision and observable effect} | {nearby valid behavior to preserve} |

#### Permitted variation

{Give a different sequence or implementation that would still pass. Identify the essential observations and incidental details. If order matters, cite the constraint.}

#### Verdict

{What evidence establishes a pass, a violation or an inconclusive result? Cover both a required action and a correct refusal or no-op where applicable. Link the check procedure and keep actual results in the run record.}
