# {Scope} security design

**Status** Draft · **Owner** {accountable role} · **Review** {pending or record}

**Basis** {assets, trust assumptions, authority rules and affected boundaries}

## Trust boundaries

{Trace a sensitive value or untrusted input from entry to use or export. Diagram trust transitions, naming principals, data classification and dependencies. Include caller privileges, local files or remote services only where present. Name the custodian of each credential without recording its value.}

## Authority and delegation

{How is identity established? Who can delegate which rights, who can revoke them and who audits the decision? Identify duties that must stay separate. For a library, distinguish its own checks from those its host must enforce.}

| Principal | Resource and scope | Permitted action | Enforcement point | Expiry and revocation |
|---|---|---|---|---|
| {identity or role} | {specific resource} | {minimum operation} | {component that checks before acting} | {when authority ends, including pending work} |

{If required identity, policy, time or permission evidence is missing or stale, identify which actions stop, the visible denial and the conditions for safe resumption.}

## Risks and controls

| Failure or misuse | Protected property | Prevention | Detection and recovery | Residual risk |
|---|---|---|---|---|
| {concrete scenario} | {forbidden disclosure or effect} | {enforced limit} | {signal, containment and restoration check} | {owner and disposition} |

## Verification

{Link allowed, denied, revoked and unavailable-authority cases. Change one permission while keeping the request fixed. Where does an independent observer see an attempted operation and its effects, even if a later write restores the original value?}

{Use an allowed case to verify that observation works at the destination. Mark gaps in coverage. Reference restricted evidence through approved locations and keep sensitive details out of shared records.}
