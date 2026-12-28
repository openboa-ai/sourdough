# {Metric name} definition

**Status** Draft · **Owner** {accountable role} · **Review** {pending or record}

**Basis** {requirement, reporting scope and source contracts}

## Interpretation

{Which decision uses this value? Define the population, unit of observation, reporting period and direction of improvement. Give a case where the value could improve without the intended outcome.}

## Inputs

| Symbol | Source and field | Unit and precision | Coverage |
|---|---|---|---|
| {variable} | {record key, field and revision} | {scale and conversion} | {eligibility, clock and inclusive or exclusive cutoff} |

## Calculation

{Write the equation. Define the numerator, denominator, signs, weights and order of grouping. Show where conversion and rounding occur and which unrounded value consumers use.}

{How do duplicates, missing observations, a zero denominator and events at either end of the period affect the value and its availability?}

## Reconciliation and corrections

{Describe an independent reconstruction and the permitted discrepancy in the same units. Who investigates a mismatch? For late or corrected inputs, identify the affected periods and link revised reports to the originals.}

## Reference cases

| Input records | Exact intermediate values | Expected value and status | Mistake exposed |
|---|---|---|---|
| {ordinary sample} | {counts, weights or subtotals} | {amount, unit and precision} | {wrong aggregation} |
| {record exactly at a boundary} | {inclusion decision and totals} | {result before and after rounding} | {cutoff or precision error} |
| {missing or invalid input} | {remaining eligible records} | {defined result or reason unavailable} | {misleading value} |

{Link the reports and evaluation protocols that consume this revision. Keep each adoption threshold in its protocol.}
