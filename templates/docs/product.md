# {Product or capability} requirements

**Status** Draft · **Owner** {accountable role} · **Review** {pending or record}

**Basis** {whitepaper clauses, scope decision and shared terms}

## Problem and intended outcome

{Describe one person’s task, what happens today and what they need to be able to do. What evidence shows the cost of leaving things as they are? Which parts remain assumptions?}

## Scope

{Where does the obligation start and end? Give the nearest excluded request and why it falls outside. Name a dependency, an observation that would invalidate it and the promise at risk.}

## Success criteria

{Walk through a successful user and a convincing false success. Which independent observations distinguish them? If the target is undecided, propose the calculation and unit now. Label the threshold as open.}

| User outcome | Metric | Evaluation protocol | Unacceptable harm |
|---|---|---|---|
| {observable improvement} | {link to definition and unit} | {link to population and decision rule} | {what must remain protected even if the metric improves} |

## Actors and delegated authority

| Actor | Delegated decision | Restricted action | Withdrawal or handoff |
|---|---|---|---|
| {role} | {who grants what scope} | {protected resource and limit} | {who can stop it and which duties remain} |

## Requirements

| ID | Starting state and trigger | Required behavior | Acceptance cases |
|---|---|---|---|
| {stable ID} | {preconditions and event} | {who observes which effect or failure response} | {comma-separated case IDs from Scenarios} |

## Quality attributes

{Under which workload, duration and environment must each quality target hold? Give the bound, unit and independent measurement point. How will you count completed user outcomes, including missing observations and retries? Flag any limit that still needs a decision.}

## Scenarios and unresolved decisions

| Case ID | Trigger and actor | Observable outcome | Must stay unchanged |
|---|---|---|---|
| {stable case ID} | {starting condition and request} | {result and who checks it} | {nearest forbidden effect} |

{Keep both four-column tables. Use unique IDs with letters, digits, dots, underscores or hyphens. List each link once in Requirements. Every case needs a requirement and every requirement needs a case. Cover success, justified refusal, interruption and recovery. Give the decision owner, evidence and scope on hold for each open question.}
