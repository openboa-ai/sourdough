# {Candidate, target and release scope}

**Status** Pending · **Owner** {accountable role} · **Review** {pending or record}

**Basis** {release request, artifact digest, source revision, applicable policy revision and decision authority}

## Scope

{Name the release class, current and proposed versions, target environment, affected users, scope limits and expiry. Identify separate permissions for installation and activation.}

## Required evidence

| Condition | Subject and target | Record and validity interval | Finding |
|---|---|---|---|
| {criterion} | {digest, configuration and scope} | {independent observation and expiry} | {satisfied, failed or missing} |

{Trace the clean revision through build, installation, operation and recovery checks. Keep observations for each environment separate. Mark stale or mismatched evidence as missing.}

## Eligibility

{State the decision rule and set the status to Eligible, Blocked or Inconclusive after review. Record the independent reviewer, failed or unknown conditions, residual risks and changes that invalidate the result. Missing required evidence prevents eligibility.}

## Authorization and rollout

{Link the separate authorization for each permitted action, operator, target and time window. Eligibility alone grants no permission to execute.}

{Identify the procedure, effective configuration check, observation period, stop authority, stop thresholds and last reversible step. Define recovery and how to reconcile uncertain effects before retrying.}

## User notice

{Draft the change users will observe, compatibility, migration or recovery steps and known limits. After deployment, link the versioned public notes. Remove internal approvals, private evidence and implementation details from the notice.}

## Destination observations

{Use the destination check in `docs/delivery.md` for the pinned deployment. Record what was installed and activated, when, for whom and with what observed result. Link independent evidence for the deployed digest, user outcome and any rollback. Assign unresolved effects and remaining obligations.}
