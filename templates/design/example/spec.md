# Print one label per specimen

**Status** Draft · **Owner** Lab lead · **Review** Pending owner review

**Basis** [Product decision](../../../WHITEPAPER.md) for the illustrative tray exercise only.

```toml
state = "planned"
paths = ["src/labels.py"]

[cases]
first_seen = "Repeated scans produce one label per identifier in first scan order."
distinct_codes = "Letter case and leading zeros distinguish specimens."
empty_batch = "An empty batch succeeds without printing a label."
retry_batch = "An invalid line rejects the whole batch and a corrected eight-character code succeeds on retry."
```

## Outcome

A technician scans a tray from left to right. A second scan of the same
specimen must not shift the remaining labels. The technician can pipe a
validated list to the printer in tray order.

## Design

Run `python3 src/labels.py` from the repository root. Standard input holds
one code per line, separated by LF with an optional final LF. Each code
contains one to eight ASCII letters or digits. Compare the original bytes.
`A1`, `a1` and `A01` identify three specimens.

Keep the first occurrence of each code in insertion order. After validating
the whole tray, write each retained code followed by LF to standard output.
Exit 0 with empty standard error. The caller controls printing. The command
has no permission to operate a printer, save a batch or contact a service.

## Failure and recovery

On the first invalid line, including a blank line, exit 2 with empty
standard output. Write `invalid line N` followed by LF to standard error,
counting from 1. Correct that line and resubmit the whole tray. Each
invocation starts empty, so earlier valid codes appear on the retry.

Run `python3 -m unittest discover -s docs/changes/labels` from the root
for the change named `labels`. Before implementation, Python cannot open
`src/labels.py`. The first valid batch must fail its exit-code assertion.

## Decision

Buffer the distinct codes in memory for one tray. Streaming each new code
immediately would print part of a rejected batch. Revisit streaming if the
printer can stage a whole job and discard it on validation failure.
