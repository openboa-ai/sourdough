"""Reconcile a pinned release plan with independent destination evidence. No deployment IO."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from pathlib import Path

IDENTITY = {"stage", "target", "revision", "artifact", "deployment", "restores"}
POLICY = {"window_seconds", "max_age_seconds", "cases"}
OBSERVATION = {"operator", "observer", "activated", "closed", "active_artifact", "continuous", "cases"}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "Duplicate evidence field.")
        result[key] = value
    return result


def label(value):
    return isinstance(value, str) and value.strip() == value and bool(value)


def fields(record, keys, what):
    require(isinstance(record, dict) and set(record) == keys, f"Missing or unexpected {what} fields.")


def validate(plan, stage, target, deployment):
    fields(plan, IDENTITY | POLICY, "plan")
    require(all(label(plan[k]) for k in IDENTITY - {"restores"}), "Missing deployment identity.")
    require(stage in ("preprod", "prod") and stage == plan["stage"]
            and target == plan["target"] and deployment == plan["deployment"], "Wrong destination or attempt.")
    require(re.fullmatch("[0-9a-f]{40}", plan["revision"])
            and re.fullmatch("[0-9a-f]{64}", plan["artifact"]), "Pin the full revision and artifact SHA-256.")
    prior = plan["restores"]
    require(prior is None or (label(prior) and prior != deployment), "Recovery needs a distinct incident deployment.")
    for key in ("window_seconds", "max_age_seconds"):
        require(type(plan[key]) is int and plan[key] > 0, f"Invalid {key}.")
    cases = plan["cases"]
    require(isinstance(cases, dict) and cases and all(map(label, cases)), "Supply named user journeys.")
    for case in cases.values():
        fields(case, {"result", "effects"}, "expected case")
        # A user-visible value can include significant indentation or a terminal LF.
        require(isinstance(case["result"], str) and case["result"].strip() and isinstance(case["effects"], list)
                and all(map(label, case["effects"])), "Give a result and ordered effect history for each case.")


def reconcile(plan, receipt, *, stage, target, deployment, now, recovery=None):
    validate(plan, stage, target, deployment)
    prior = plan["restores"]
    expected = None if prior is None else {
        "stage": stage, "target": target, "failed_deployment": prior,
        "known_good_artifact": plan["artifact"], "known_good_revision": plan["revision"],
    }
    require(recovery == expected, "Missing or mismatched independent recovery record.")
    fields(receipt, IDENTITY | OBSERVATION, "observation")
    require(all(receipt[k] == plan[k] for k in IDENTITY), "Destination does not match the reviewed subject.")
    require(receipt["active_artifact"] == plan["artifact"], "Active artifact changed during observation.")
    require(label(receipt["operator"]) and label(receipt["observer"])
            and receipt["operator"] != receipt["observer"], "Require an independent observer.")
    start, end = receipt["activated"], receipt["closed"]
    require(type(start) is int and type(end) is int and 0 < start <= end <= now, "Invalid observation interval.")
    require(end - start >= plan["window_seconds"] and now - end <= plan["max_age_seconds"],
            "Observation window is incomplete or stale.")
    require(receipt["continuous"] is True, "Gap in destination history. Reconcile before retry.")
    fields(receipt["cases"], set(plan["cases"]), "observed case")
    for key, expected in plan["cases"].items():
        actual = receipt["cases"][key]
        fields(actual, {"result", "effects", "at"}, "journey")
        require(type(actual["at"]) is int and start <= actual["at"] <= end, f"Out-of-window case {key}.")
        require(actual["result"] == expected["result"] and actual["effects"] == expected["effects"],
                f"User result or ordered effects differ for {key}.")
    return {**{k: plan[k] for k in sorted(IDENTITY)}, "verdict": "observed", "cases": len(plan["cases"]),
            "closed": end}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("plan", type=Path)
    cli.add_argument("observation", type=Path)
    cli.add_argument("--recovery", type=Path, help="Independent incident and known-good release record.")
    for arg in ("stage", "target", "deployment", "revision", "plan-sha256"):
        cli.add_argument("--" + arg, required=True)
    args = cli.parse_args()
    source = args.plan.read_bytes()
    require(hashlib.sha256(source).hexdigest() == args.plan_sha256, "Plan differs from the approved digest.")
    evidence = args.observation.read_bytes()
    plan = json.loads(source, object_pairs_hook=unique)
    require(isinstance(plan, dict) and plan.get("revision") == args.revision, "Different qualified revision.")
    record = args.recovery.read_bytes() if args.recovery else b"null"
    result = reconcile(plan, json.loads(evidence, object_pairs_hook=unique),
                       stage=args.stage, target=args.target, deployment=args.deployment, now=int(time.time()),
                       recovery=json.loads(record, object_pairs_hook=unique))
    if plan["restores"] is not None:
        result["recovery_sha256"] = hashlib.sha256(record).hexdigest()
    print(json.dumps({**result, "plan_sha256": args.plan_sha256,
                      "observation_sha256": hashlib.sha256(evidence).hexdigest()}, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, RecursionError) as error:
        sys.exit(f"Delivery unverified. {error}")
