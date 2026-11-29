"""Build a read-only company timeline for the local board boundary."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Sequence
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from time import time_ns
from typing import Any

from ...company.founding import FoundingRefused
from ...storage.company_identity import read_company_identity as _identity
from ...runtime.domains import DomainPlugin
from ...storage.db import open_reader, read_tx
from ...storage.kernel import max_event_seq


WORK_TIMELINE_REVISION = "work-timeline-v1"


def _rows(connection: Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict]:
    cursor = connection.execute(sql, params)
    labels = [column[0] for column in cursor.description]
    return [dict(zip(labels, row, strict=True)) for row in cursor]


def read_local_board_timeline_with_seq(
    store: Path,
    company_id: str,
    *,
    contract_revision: str = WORK_TIMELINE_REVISION,
    domain_plugins: Sequence[DomainPlugin] = (),
) -> tuple[dict, int]:
    """Read the local board timeline and matching committed event_seq in one snapshot."""
    if contract_revision != WORK_TIMELINE_REVISION:
        raise FoundingRefused("Unsupported work timeline contract")
    initial = store.stat(follow_symlinks=False)
    if not stat.S_ISREG(initial.st_mode) or initial.st_uid != os.geteuid():
        raise FoundingRefused(
            "Only the local company store owner can inspect this timeline"
        )

    with closing(open_reader(store)) as connection, read_tx(connection):
        if _identity(connection) != company_id:
            raise FoundingRefused("Company identity mismatch")
        as_of_ns = time_ns()
        event_seq = max_event_seq(connection, company_id)
        duties = _rows(
            connection,
            """
            SELECT wi.work_item_id AS duty_id,
                   wi.owner_agent_id AS owner_id,
                   wi.state,
                   (
                       SELECT MIN(wc.due_at_ns) / 1000000000
                       FROM work_conditions wc
                       WHERE wc.work_item_id = wi.work_item_id
                         AND wc.status = 'armed'
                         AND wc.due_at_ns IS NOT NULL
                   ) AS due_at,
                   active.run_id AS run_id
            FROM work_items wi
            LEFT JOIN work_runs active
                   ON active.work_item_id = wi.work_item_id
                  AND active.status = 'running'
            WHERE wi.company_id = ?
            ORDER BY wi.rowid
        """,
            (company_id,),
        )
        decisions = _decisions(connection, company_id)
        domains: dict[str, Any] = {}
        for plugin in domain_plugins:
            contrib = plugin.contribute_work_timeline(connection, company_id)
            if contrib is None:
                continue
            if contrib.decisions_by_duty_id:
                decisions.update(contrib.decisions_by_duty_id)
            if contrib.domain_payload is not None:
                domains[plugin.domain_name] = dict(contrib.domain_payload)
        for duty in duties:
            duty["decision"] = decisions.get(duty["duty_id"])
        body = {
            "company_id": company_id,
            "access": "local_store_owner",
            "duties": duties,
            "domains": domains,
        }
        current = store.stat(follow_symlinks=False)
        if (initial.st_dev, initial.st_ino, initial.st_uid) != (
            current.st_dev,
            current.st_ino,
            current.st_uid,
        ):
            raise FoundingRefused("Company store changed while inspecting its timeline")
    revision = sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    return (
        body
        | {
            "contract_revision": WORK_TIMELINE_REVISION,
            "revision": revision,
            "as_of_ns": as_of_ns,
        },
        event_seq,
    )


def read_local_board_timeline(
    store: Path,
    company_id: str,
    *,
    contract_revision: str = WORK_TIMELINE_REVISION,
    domain_plugins: Sequence[DomainPlugin] = (),
) -> dict:
    timeline, _ = read_local_board_timeline_with_seq(
        store,
        company_id,
        contract_revision=contract_revision,
        domain_plugins=domain_plugins,
    )
    return timeline


def _decisions(connection: Connection, company_id: str) -> dict:
    decisions = {}
    for row in _rows(
        connection,
        """
        SELECT work_item_id AS duty_id,
               action_id AS decision_id,
               evidence_digest AS result_revision,
               action_kind AS action,
               rationale,
               decision_at_ns / 1000000000 AS decided_at
        FROM work_decision
        WHERE company_id = ?
        ORDER BY decision_at_ns ASC, rowid ASC
    """,
        (company_id,),
    ):
        decisions[row["duty_id"]] = row
    return decisions
