"""Queue a local follow-up from a trusted review decision. No webhook, shell or GitHub writes."""

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_delivery import require, unique

SUBJECT = ("repo", "pr", "base", "head")
ACTIONS = {
    "REQUEST_REVIEW": "prepare_review",
    "OBSERVE": "summarize_checks",
    "MANUAL": "prepare_decision",
    "DISPATCH": "recheck_authority",
    "CONFIRM_TREE": "verify_destination",
}
WAIT = {"HOLD", "WAIT_OWNER", "STOP", "SECURITY_UNKNOWN", "ALERT", "ACTION_REQUIRED", "RECONCILE"}


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def validate(subject, event):
    """The relay has already authenticated the event and reconciled it against the provider."""
    require(isinstance(event, dict) and set(event) == {*SUBJECT, "seq", "state", "blockers", "phase"},
            "Use a complete reconciled decision, not a webhook payload.")
    require(all(event[key] == subject[key] for key in SUBJECT), "Different task or revision.")
    require(type(event["pr"]) is int and event["pr"] > 0 and type(event["seq"]) is int
            and 0 <= event["seq"] < 2**63, "Invalid pull request or decision sequence.")
    blockers = event["blockers"]
    require(isinstance(blockers, list) and all(isinstance(v, str) and v for v in blockers),
            "Invalid blockers.")
    state = event["state"]
    require(isinstance(state, str) and (state in ACTIONS or state in WAIT), "Unknown decision.")
    require(state in WAIT or not blockers, "Resolve blockers before resuming.")
    require(event["phase"] is None or isinstance(event["phase"], str), "Invalid effect phase.")
    if event["phase"] is not None:
        if event["phase"] == "WAIT_MAIN" and state == "CONFIRM_TREE":
            return ACTIONS[state]
        return None
    return "inspect_findings" if state == "ACTION_REQUIRED" else ACTIONS.get(state)


def advance(db, subject, event=None, ack=None, *, register=False):
    """One durable slot per PR. A newer hold retracts a pending action, even after a restart."""
    require(re.fullmatch(r"[\w.-]+/[\w.-]+", subject["repo"]) and type(subject["pr"]) is int
            and 0 < subject["pr"] < 2**63 and all(re.fullmatch("[a-f0-9]{40}", subject[k]) for k in ("head", "base")),
            "Pin the repository, pull request and full base and head revisions.")
    require(event is None or ack is None, "Separate receipt and acknowledgement.")
    key = (subject["repo"], subject["pr"])
    if register:
        require(event is None and ack is None, "Separate registration from delivery.")
        return enroll(db, key, digest(subject))
    action = validate(subject, event) if event is not None else None
    return record(db, subject, key, event, ack, action)


def enroll(db, key, identity):
    """Register a new PR once, separately from all message handling."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS cursor (
            repo TEXT, pr INTEGER, subject TEXT, seq INTEGER, fingerprint TEXT, action TEXT, token TEXT,
            PRIMARY KEY (repo, pr))""")
        new = db.execute("INSERT OR IGNORE INTO cursor VALUES(?,?,?,-1,NULL,NULL,NULL)", (*key, identity))
        require(new.rowcount == 1, "Already registered. Recover the original decision with --pending.")
        return {"state": "registered"}


def record(db, subject, key, event, ack, action):
    with db:
        db.execute("BEGIN IMMEDIATE")
        prev = db.execute("SELECT subject,seq,fingerprint,action,token FROM cursor WHERE repo=? AND pr=?", key).fetchone()
        require(prev is not None, "Missing PR record. Reconcile the ledger before delivery.")
        identity = digest(subject)
        if event is None:
            require(prev[0] == identity, "No current decision for these revisions.")
            if ack is not None:
                require(ack and prev[4] == ack, "Acknowledge only the current pending action.")
                db.execute("UPDATE cursor SET token=NULL WHERE repo=? AND pr=?", key)
                return {"state": "acknowledged"}
            return result(prev[1], prev[3], prev[4])
        seq = event["seq"]
        # Sequence orders arrivals. The outstanding work includes the actual findings.
        fingerprint = digest(dict(event, seq=None, blockers=sorted(event["blockers"])))
        if seq <= prev[1]:
            require(seq != prev[1] or fingerprint == prev[2], "Conflicting decision at this sequence.")
            return {"state": "ignored", "seq": seq}
        repeated = fingerprint == prev[2]
        token = prev[4] if repeated else digest([identity, seq, action]) if action else None
        db.execute("INSERT OR REPLACE INTO cursor VALUES(?,?,?,?,?,?,?)",
                   (*key, identity, seq, fingerprint, action, token))
        if repeated:
            return {"state": "unchanged", "seq": seq}
        return result(seq, action, token)


def result(seq, action, token):
    if action is None:
        return {"state": "held", "seq": seq, "next": "reconcile"}
    if token:
        return {"state": "pending", "seq": seq, "action": action, "key": token}
    return {"state": "idle", "seq": seq}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in SUBJECT:
        parser.add_argument("--" + name, required=True, type=int if name == "pr" else str)
    parser.add_argument("--ledger", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--register", action="store_true", help="Enroll a new PR once after reconciliation.")
    mode.add_argument("--receive", action="store_true", help="Read a reconciled decision on stdin.")
    mode.add_argument("--pending", action="store_true", help="Recover a queued action with its original key.")
    mode.add_argument("--ack", help="Record confirmed completion of this exact action key.")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    require(not args.ledger.resolve().is_relative_to(root), "Keep the operator ledger outside the checkout.")
    event = json.load(sys.stdin, object_pairs_hook=unique) if args.receive else None
    require(not args.receive or isinstance(event, dict), "Missing decision.")
    subject = {k: getattr(args, k) for k in SUBJECT}
    # SQLite's default open mode recreates a lost file. Only enrollment may create one.
    mode = "rwc" if args.register else "rw"
    uri = f"{args.ledger.resolve().as_uri()}?mode={mode}"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        print(json.dumps(advance(db, subject, event, args.ack, register=args.register)))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, sqlite3.Error, RecursionError) as error:
        sys.exit(f"Hold follow-up. {error}")
