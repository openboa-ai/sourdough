# {User task} interaction specification

**Status** Draft · **Owner** {accountable role} · **Review** {pending or record}

**Basis** {user role, acceptance cases, design conventions and interface contracts}

## Task and information hierarchy

{What decision brings the user here? Show the entry point, information needed before acting, primary action, completion signal and ways to leave or return. Include a labeled flow or annotated sketch with a text description.}

## Display contract

| Element | Source field | Unit and format | Freshness and uncertainty | Permission |
|---|---|---|---|---|
| {visible label} | {contract and symbol} | {precision and rounding} | {timestamp, coverage and missing value treatment} | {who may see it and when} |

## State and interaction matrix

| State or event | What the user sees | Available action | Feedback, keyboard focus target and recovery |
|---|---|---|---|
| {loading, empty or complete} | {how each state is recognizable} | {enabled controls} | {next state and signal} |
| {partial, stale, denied or failed} | {known facts and withheld details} | {limits and alternatives} | {safe way to continue} |
| {submitted or pending} | {requested and currently effective values} | {when cancellation or retry is safe} | {where to check an uncertain result} |
| {effective or rejected} | {confirmed result and reason} | {next action} | {source of confirmation or correction} |

## Accessibility and validation

{Trace the task by keyboard and assistive technology. Name the receiving element for focus on each transition and the fallback if the original control disappears. Specify accessible names, cues beyond color and behavior across supported widths and themes.}

{Link the relevant components and case IDs. Label mockups separately from independent captures of the running client. For each capture give the build, environment, input, expected behavior and observed result.}
