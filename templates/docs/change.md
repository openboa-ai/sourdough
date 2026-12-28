# {Observable outcome}

**Status** Draft · **Owner** {accountable role} · **Review** {pending owner decision or protected review reference}

**Basis** {link the approved purpose and any shared governing records using relative Markdown links}

```toml
state = "planned"
paths = ["REPLACE_ME"]

[cases]
normal = "REPLACE_ME with a valid input and observable result."
counterexample = "REPLACE_ME with a plausible mistake and a distinguishing result."
```

## Outcome

{Identify the governing clause in the Basis link above. Use the existing
section anchor when available. If a clause has an ID without its own heading,
name the ID next to the link. Do not invent a decision or edit its source.}

{Who can do what after this change? Name the current obstacle, smallest useful
result, protected behavior, forbidden effects and exclusions. Give an example
that would appear successful while missing the goal.}

## Design

{Give the starting revision, first entry point or proposed symbol and safe
reproduction. Trace one input to the owner of each decision, changed state and
user-visible result. Link shared contracts. Explain inputs, ordering and the
public boundary. Separate constraints from choices left to the implementer.}

{Run the preview on the unchanged product. Record the actual base revision,
command, first failing case with expected and observed output, and the result
of the neighboring control. For each case identify its independent expectation,
close valid neighbor and decisive test. Add test_*.py here with one method
per case and no extras. For example, normal maps to test_normal. Keep
preconditions intact. Put new policy questions outside the cases.}

## Failure and recovery

{Interrupt the highest-impact step. What can the user observe? Which source
settles an unknown effect? What must never be repeated? Describe recovery,
rollback limits and the next safe action. Explain the observed failure.}

## Decision

{Compare the simplest viable alternative under the same constraints. Give a
reason to revisit the choice, approval boundary, risk tier (at least Tier 2 for
a new behavior, Tier 3 for sensitive effects), release conditions
and evidence required at the target. For long work identify the durable place
for checkpoints and completion evidence outside this frozen specification.}
