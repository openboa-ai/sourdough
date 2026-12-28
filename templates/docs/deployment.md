# {System} deployment architecture

**Status** Draft · **Owner** {accountable role} · **Review** {pending or record}

**Basis** {logical design, quality targets, supported environments and artifact requirements}

## Runtime placement

{Map one target from artifact to running code. For a package, identify its host and supported versions. For a standalone program, show installation and local state. For multiple systems, diagram process placement, traffic direction, transport, persistence and external dependencies.}

| Artifact | Hosted components | Runtime and identity | Resources | Shared failure domain |
|---|---|---|---|---|
| {unit and digest} | {responsibilities} | {host and permissions} | {limits, endpoints and writers if any} | {what can fail together} |

## Environment differences

{Repeat for each actual target. Keep test and production identities, data, permissions and observations separate. Identify secrets by purpose only.}

| Target | Required match | Permitted difference | Forbidden fallback | Destination check |
|---|---|---|---|---|
| {environment or host} | {version or setting} | {approved variation} | {wrong resource or identity} | {inspect effective binding and exercise installed artifact} |

## Capacity and isolation

{Derive demand and cost in stated units from input size, concurrency, rate, bursts and retention where applicable. Which resource saturates first? Describe the visible failure, protected work and recovery after overload or dependency loss.}

## Delivery and recovery

{State prerequisites for installation or rollout, migration order, stop signal and last reversible step. How will a consumer detect the wrong version and verify recovery after rollback or repair?}

{For persistent state, specify backup and restore checks, maximum data loss and recovery time. For failover, specify detection, takeover eligibility and exclusion of former writers. Link qualification criteria, procedures and observed evidence separately for each target.}
