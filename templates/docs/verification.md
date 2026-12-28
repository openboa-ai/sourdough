# {Scope and claim to verify}

**Status** Draft · **Owner** {accountable role} · **Review** {pending or record}

**Basis** {requirement and case IDs, subject revision, target environments and accepted plan revision to freeze before execution}

## Coverage

{State the claim, exclusions and evidence required to settle it. Separate proof, model behavior, implementation tests, observations in each environment, comparative evaluation and user outcomes. Explain omissions.}

| Claim or case | Method | Independent expectation | Evidence required |
|---|---|---|---|
| {ID} | {check or protocol} | {input and governing clause} | {required effect, forbidden attempts and trace location} |

## Reproduction

| Case | Starting conditions | Command or interaction | Decisive signal |
|---|---|---|---|
| {ID} | {working directory, dependencies, fixture and reset} | {exact steps} | {first observable success or failure} |

{Identify the shortest local check and the end-to-end check. Name the observer, what it can miss and who will independently review the raw evidence.}

## Procedure

{Separate the experiment from operational recovery. If the case deliberately
interrupts a reply or repeats an operation, give the authorized isolated
setup, exact injection point, repeat identity and number of attempts.
Specify what the caller knows then and what the independent observer checks
afterwards. A stop rule for additional attempts must still allow the planned
case to run. If the environment cannot safely support that case, mark it
blocked and give the evidence needed to unblock it.}

1. {Set the clock, permissions and initial state. Confirm the observer can detect a known violation.}
2. {Apply the ordered inputs. Capture attempts, intermediate states and the final outcome at the destination.}
3. {Vary one decisive input. Repeat with an irrelevant change, a required refusal, a valid alternative requiring action and a valid no-op within the agreed scope.}
4. {Where operations can overlap or stop midway, inject that condition. Reconcile effects by operation ID before any retry or comparison of totals.}
5. {Preserve the shortest trace showing the first divergence and the observations after recovery.}

## Verdict rules

{Define pass, failure, timeout and inconclusive results. Set the closing event, deadline, resource limits and rerun policy. Identify any missing check and the claim it blocks. Withhold a pass if required coverage is incomplete.}
