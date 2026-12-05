"""Reusable stdlib sourdough_client Code Mode recipes (run directly via python3)."""

from __future__ import annotations

import json
from typing import Any

from sourdough_client import SourdoughClient


def company_snapshot() -> dict[str, Any]:
    """Fetch active employees, open/triage works, and pending outcomes in one turn."""
    client = SourdoughClient()
    agents = client.call("agent.list", {"status": "active"}).get("data", {}).get("agents", [])
    works = (
        client.call("work.list", {"concise": True, "limit": 100}).get("data", {}).get("items", [])
    )
    return {
        "agents": [
            {"id": a["agent_id"], "name": a.get("name"), "role": a.get("role")}
            for a in agents
        ],
        "triage": [w for w in works if w["status"] == "triage"],
        "unassigned_open": [
            w for w in works if w["status"] == "open" and not w.get("assignee_id")
        ],
        "in_progress": [w for w in works if w["status"] == "in_progress"],
        "needs_input": [w for w in works if w["status"] == "needs_input"],
        "in_review": [w for w in works if w["status"] == "in_review"],
        "pending_outcomes": [w for w in works if w.get("outcome_status") == "pending"],
    }


def create_initiative_with_tasks(
    *,
    title: str,
    description: str,
    expected_outcome: str,
    tasks: list[dict[str, Any]],
    reviewer_id: str = "board:owner",
) -> dict[str, Any]:
    """Create a root initiative and child work items atomically in a single turn."""
    client = SourdoughClient()
    init = client.call(
        "work.create",
        {
            "kind": "initiative",
            "title": title,
            "description": description,
            "expected_outcome": expected_outcome,
            "assignee_id": "ceo",
            "reviewer_id": reviewer_id,
        },
    )["data"]
    parent_id = init["work_id"]
    created_children: list[dict[str, Any]] = []
    for task in tasks:
        payload = {"kind": "work", "parent_id": parent_id, **task}
        created_children.append(client.call("work.create", payload)["data"])
    return {"initiative": init, "children": created_children}


def four_source_reconciliation_snapshot() -> dict[str, Any]:
    """Pull usage, outbox, ledger accounts, and recent transactions in one turn."""
    client = SourdoughClient()
    return {
        "usage": client.call("usage.report", {})["data"],
        "outbox_unknown": client.call("outbox.list", {"state": "outcome_unknown"})["data"],
        "accounts": client.call("ledger.accounts", {"mode": "list"})["data"],
        "pending_txs": client.call("ledger.transactions", {"status": "pending"})["data"],
    }


if __name__ == "__main__":
    print(json.dumps(company_snapshot(), indent=2))
