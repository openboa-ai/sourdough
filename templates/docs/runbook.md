# {Operational task and target}

**Status** Draft · **Owner** {accountable role} · **Review** {pending or record}

**Basis** {resource, environment, authority, last verified procedure revision and rehearsal record}

## Trigger and prerequisites

{State the observable trigger, intended outcome, authorized operator and permission limits. Verify the target, starting state and operation history. Identify when to take no action and who can stop the procedure.}

## Procedure

| Step | Action and bounds | Independent confirmation | Stop or recover |
|---|---|---|---|
| {order} | {command or interaction with safe parameters and operation ID} | {destination, expected value and deadline} | {conflict, timeout or next safe step} |

{Mark the last reversible step and the authorization required to cross it. Identify the checkpoint to preserve if interrupted.}

## Interrupted or uncertain operation

{Look up the original operation ID at the destination. Explain how to distinguish committed, absent, partial and unknown effects, including late completion.}

{For each result specify whether to continue, compensate or stop. For an authorized retry, include the actual operator step, identity, limit, late-completion guard and independent confirmation. Otherwise give the stopping condition. If the effect remains unknown, hold any repeat that could duplicate it and escalate to the named role.}

## Completion and handoff

{Verify the user outcome, durable state and side effects. Record remaining risk, duties that survive rollback, evidence location, next safe action, receiving role and trigger for another rehearsal.}
