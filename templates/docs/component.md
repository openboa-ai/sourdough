# {Component} design

**Status** Draft · **Owner** {accountable role} · **Review** {pending or record}

**Basis** {responsibility, requirement IDs, accepted decisions and source revision}

## Responsibility and reuse

{Which caller needs this component? Identify inputs, owned state, allowed effects, exclusions and dependencies. Name an existing capability to reuse or a requirement it cannot satisfy.}

## Implementation map

{Follow one concrete input from a public call, command or message to a visible result. Label planned integration points separately from symbols present in this checkout.}

| Operation | Entry point | Caller and permission | Contract and state owner | Completion check |
|---|---|---|---|---|
| {ID} | {relative path and symbol} | {who may do what} | {clause and writer or stateless} | {case ID and observable result} |

## Behavior and transitions

{For a pure operation, compare a valid value with the closest defined boundary case and check that inputs stay unchanged. For a stateful operation, trace initialization, refusal, interruption, recovery and termination. Use a sequence or state diagram where ordering matters.}

| Prior state | Event and precondition | Atomic change | External effect | Next state |
|---|---|---|---|---|
| {state} | {event and guard} | {what commits together} | {effect or none} | {state and signal} |

## Limits and recovery

{Give workload limits, deadlines and overload behavior. If calls compete, identify which step orders them, what a losing caller and other readers see and how stale owners lose write access.}

{If effects can repeat, define operation identity, deduplication scope and retry limit. On restart, distinguish uncommitted work from irreversible effects. Check the destination before retrying. Specify when to resume, compensate or stop.}

## Verification and operation

{Link invariants and assumptions to independent expected results and trace fields. Name the signal of a violated limit, the rollout and recovery procedure if applicable, and the decision owner for each remaining risk.}
