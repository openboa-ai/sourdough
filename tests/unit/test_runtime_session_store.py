"""Unit tests for L3 session storage, monotonic child isolation, event scrubbing, and pagination."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from sourdough.foundation.ids import new_id
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.runtime.session_store import (
    append_session_event,
    create_session,
    get_session,
    list_all_session_events,
    list_session_events,
    list_sessions,
    session_has_untrusted_external,
    task_has_untrusted_external,
)

if TYPE_CHECKING:
    import pathlib


def test_session_store_crud_monotonic_isolation_scrubbing_and_bounded_pages(
    tmp_path: pathlib.Path,
) -> None:
    """Verify session creation, monotonic child scope, structured scrubbing, and pagination."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    db = CompanyDatabase(tmp_path / "companies" / cid)
    try:
        agt_id = new_id("agent")
        tsk_id = new_id("task")
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, model_preference, "
                "policy_json, version, created_at, updated_at) "
                "VALUES (?, 'a1', 'A1', '', 'active', 'm1', '{}', 1, ?, ?);",
                (agt_id, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                "VALUES (?, 'T', '', 'running', 2, ?, 'task/t1', ?, 1, ?, ?);",
                (tsk_id, agt_id, "a" * 40, now_iso, now_iso),
            )

            # Invalid limits fail closed via Pydantic boundary codec.
            with pytest.raises(ValidationError, match="Session limits"):
                create_session(
                    tx,
                    task_id=tsk_id,
                    agent_id=agt_id,
                    priority_lane=2,
                    limits={"max_cost_micros": True},
                    clock=clock,
                )

            root = create_session(
                tx,
                task_id=tsk_id,
                agent_id=agt_id,
                priority_lane=2,
                limits={"max_turns": 12, "max_cost_micros": 500_000},
                clock=clock,
            )
            assert get_session(tx, root.session_id).session_id == root.session_id
            assert root.limits_json is not None

            # Child cannot run in standard scope or missing parent.
            with pytest.raises(ValidationError):
                create_session(
                    tx,
                    task_id=tsk_id,
                    agent_id=agt_id,
                    priority_lane=2,
                    parent_session_id=root.session_id,
                    depth=1,
                    isolation_scope="standard",
                    clock=clock,
                )
            with pytest.raises(NotFoundError):
                create_session(
                    tx,
                    task_id=tsk_id,
                    agent_id=agt_id,
                    priority_lane=2,
                    parent_session_id=new_id("session"),
                    depth=1,
                    isolation_scope="read_only",
                    clock=clock,
                )

            blind = create_session(
                tx,
                task_id=tsk_id,
                agent_id=agt_id,
                priority_lane=2,
                parent_session_id=root.session_id,
                depth=1,
                isolation_scope="workspace_blind",
                clock=clock,
            )
            # Workspace-blind child cannot widen back to read_only!
            with pytest.raises(AuthorizationError):
                create_session(
                    tx,
                    task_id=tsk_id,
                    agent_id=agt_id,
                    priority_lane=2,
                    parent_session_id=blind.session_id,
                    depth=2,
                    isolation_scope="read_only",
                    clock=clock,
                )

            # Bounded list_sessions reports honest coverage_complete=False when capped.
            page = list_sessions(tx, task_id=tsk_id, limit=1)
            assert len(page.items) == 1
            assert page.has_more is True
            assert page.coverage_complete is False

            # Structured pre-serialization scrubbing preserves valid JSON even with quotes!
            scrubber = SecretScrubber()
            scrubber.register('tok_"quoted"_secret')
            e1 = append_session_event(
                tx,
                session_id=root.session_id,
                event_type="turn_input",
                provenance="internal_workspace",
                payload={"text": 'key=tok_"quoted"_secret'},
                clock=clock,
                scrubber=scrubber,
            )
            assert e1.event_seq == 1
            decoded = json.loads(e1.payload_json)
            assert 'tok_"quoted"_secret' not in e1.payload_json
            assert "[REDACTED:secret]" in decoded["text"]

            # Lease epoch check fails closed on mismatch!
            with pytest.raises(ConflictError):
                append_session_event(
                    tx,
                    session_id=root.session_id,
                    event_type="llm_output",
                    provenance="internal_workspace",
                    payload={"text": "nope"},
                    clock=clock,
                    expected_lease_epoch=99,
                    require_running=True,
                )

            # Taint propagation & paginated event iteration.
            assert session_has_untrusted_external(tx, root.session_id) is False
            append_session_event(
                tx,
                session_id=blind.session_id,
                event_type="tool_result",
                provenance="untrusted_external",
                payload={"summary": "external"},
                clock=clock,
            )
            assert session_has_untrusted_external(tx, blind.session_id) is True
            assert task_has_untrusted_external(tx, tsk_id) is True

            append_session_event(
                tx,
                session_id=root.session_id,
                event_type="llm_output",
                provenance="internal_workspace",
                payload={"text": "step 2"},
                clock=clock,
            )
            ev_page = list_session_events(tx, session_id=root.session_id, limit=1)
            assert len(ev_page.items) == 1
            assert ev_page.has_more is True
            all_evs = list_all_session_events(tx, session_id=root.session_id, page_size=1)
            assert [e.event_seq for e in all_evs] == [1, 2]

            # Child session MUST inherit parent task_id, priority_lane, and depth + 1.
            tsk2 = new_id("task")
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                "VALUES (?, 'T2', '', 'running', 2, ?, 'task/t2', ?, 1, ?, ?);",
                (tsk2, agt_id, "b" * 40, now_iso, now_iso),
            )
            with pytest.raises(ValidationError) as task_err:
                create_session(
                    tx,
                    task_id=tsk2,
                    agent_id=agt_id,
                    priority_lane=2,
                    isolation_scope="read_only",
                    parent_session_id=root.session_id,
                    depth=1,
                    clock=clock,
                )
            assert task_err.value.code == "child_task_mismatch"

            with pytest.raises(ValidationError) as prio_err:
                create_session(
                    tx,
                    task_id=tsk_id,
                    agent_id=agt_id,
                    priority_lane=1,
                    isolation_scope="read_only",
                    parent_session_id=root.session_id,
                    depth=1,
                    clock=clock,
                )
            assert prio_err.value.code == "child_priority_mismatch"

            with pytest.raises(ValidationError) as depth_err:
                create_session(
                    tx,
                    task_id=tsk_id,
                    agent_id=agt_id,
                    priority_lane=2,
                    isolation_scope="read_only",
                    parent_session_id=root.session_id,
                    depth=2,
                    clock=clock,
                )
            assert depth_err.value.code == "child_depth_mismatch"
    finally:
        db.close()
