# Verify the user's result at the destination

A green source check answers whether to build. A release owner decides whether
to install on a particular target. Keep both decisions separate from evidence
that a user succeeded there.

## Before installation

1. Connect a [case](../templates/docs/acceptance.md) to its user-visible result,
   preserved rights, expected effects in order, and the failure that would
   stop rollout. For an uncertain outcome, freeze the eligible population,
   comparison, window, missing-data rule and threshold in an
   [evaluation](../templates/docs/evaluation.md). Have the independent
   observer compute that decision from raw data. Keep the evidence for review.
2. The release workflow calls [source qualification](../.github/workflows/qualify.yml).
   Build its output revision once. Bind the artifact digest, environment,
   destination, unique rollout ID, observer and recovery authority to the
   [release](../templates/docs/release.md). Keep the reviewed plan digest
   in a trusted release record outside the artifact. Obtain separate permission
   for live effects. Use distinct IDs and observations per target and stage.
3. Arrange independent observation before activation. Subscribe to installation
   completion, resolve the actual active digest and collect the user journey
   at the destination. Cover all attempts, including interrupted ones. Evaluate
   at window close. A missed event requires reconciliation with the destination.

## At window close

In a trusted job, invoke the checker from the reviewed source revision.
Use the scheduled target, stage, unique deployment and previously saved digest.
Do not derive them from incoming evidence.

```sh
python3 -IB tools/check_delivery.py plan.json observation.json \
  --stage "$STAGE" --target "$TARGET" --deployment "$DEPLOYMENT" \
  --revision "$QUALIFIED_REVISION" --plan-sha256 "$REVIEWED_PLAN_SHA256"
```

For CI, call [the reusable job](../.github/workflows/observe.yml) from the
trusted release workflow after the independent collector completes. Pass
the qualified revision as the caller's commit for this artifact, including
for recovery. The checkout, caller SHA and qualified revision must all
match before the job reads evidence. If the observer runs from a later
commit, stop and resume from the approved revision. Supply
`stage`, `target`, `deployment` and `plan_sha256` from the protected schedule,
`revision` from qualification for this artifact, and `plan` and `observation`
as compact UTF-8 JSON strings. Hash the exact bytes provided. Keep customer
data, secrets and raw logs outside job inputs. Require success and store
`observation_sha256` with the deployment before advancing. Fail closed for
a skipped, cancelled, stale or superseded attempt. The workflow performs
comparison only. A consumer supplies the trusted event and collector.

Both JSON objects carry `stage` (`preprod` or `prod`), `target`, `deployment`,
`revision` (40 lowercase hex), `artifact` (SHA-256, 64 lowercase hex) and
`restores` (null for rollout, failed deployment ID for recovery). For example,
add the following fields to the plan.

```json
{
  "window_seconds": 60,
  "max_age_seconds": 120,
  "cases": {
    "retry": {"result": "one receipt", "effects": ["issued"]},
    "denied": {"result": "refused", "effects": []}
  }
}
```

Add these fields instead to an independently collected observation. Times
are Unix seconds. Measure the minimum window from activation to close and
maximum age from close to evaluation, including both limits.

```json
{
  "operator": "installer",
  "observer": "desk-audit",
  "activated": 1800000000,
  "closed": 1800000060,
  "active_artifact": "the actual lowercase digest at close",
  "continuous": true,
  "cases": {
    "retry": {"at": 1800000010, "result": "one receipt", "effects": ["issued"]},
    "denied": {"at": 1800000050, "result": "refused", "effects": []}
  }
}
```

Set `continuous` only with complete coverage of this deployment, version,
population and attempts through close. Empty effects require positive evidence
of coverage. An unobserved interval is unknown. The checker compares the
supplied claims. The protected collector must authenticate the source and
observer, maintain a trustworthy clock, reject replay, validate completeness
and confirm the deployment is still current before using the verdict.

## Stop, recover and learn

Require exit zero and archive the verdict, both hashes and independent traces
with the [run record](../templates/docs/record.md). Limit the claim to the
observed cases and window. A mismatch or missing observation holds further
rollout. Preserve the first deviation. Distinguish a measured failure from an
unavailable observation and reconcile outstanding effects before a retry.

Follow the authorized [recovery procedure](../templates/docs/runbook.md).
Use a new plan, deployment ID and fresh observations of the restored artifact.
Supply `--recovery incident.json` (the `recovery` JSON string in CI) from
the protected incident history. It must identify the `stage`, `target` and
`failed_deployment` plus `known_good_revision` and `known_good_artifact`
from the last verified release there. Never construct this input from the
new plan or a failing application. A replacement build with a different
digest needs its own rollout decision. Omit this input for normal installs.
Reconcile any earlier irreversible effects separately. Keep the failed run.
Record affected users, elapsed time from request to verified outcome, reviewer
wait, intervention count and rework. Turn a reproducible miss into a regression
case. Re-evaluate changed instructions against the original failure and a
neighbor where no action is needed.
