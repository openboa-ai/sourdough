"""Unit tests for L2 Zero-Trust Gateway connector persistence and external action ledger."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.errors import ConflictError
from sourdough.foundation.ids import new_id
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.security.gateway import (
    bind_http_connector_operation,
    compute_tool_manifest_sha256,
    create_connector,
    list_connectors,
    list_external_actions,
    register_external_action,
    settle_executing_external_action,
    verify_mcp_manifest_pin,
)

if TYPE_CHECKING:
    import pathlib


def test_connector_mcp_pin_and_external_actions_ledger_bounded_listing(
    tmp_path: pathlib.Path,
) -> None:
    """Verify connector CRUD, MCP manifest pinning, HTTP binding, and bounded ledger listing."""
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    cid = new_id("company")
    db = CompanyDatabase(tmp_path / "companies" / cid)
    try:
        manifest = [{"name": "search", "description": "Search", "inputSchema": {"type": "object"}}]
        pin = compute_tool_manifest_sha256(manifest)
        agt_id = new_id("agent")
        tsk_id = new_id("task")
        ses_id = new_id("session")
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, model_preference, "
                "policy_json, version, created_at, updated_at) "
                "VALUES (?, 'ops', 'Ops', '', 'active', 'm1', '{}', 1, ?, ?);",
                (agt_id, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                "VALUES (?, 'T1', '', 'running', 2, ?, 'task/t1', ?, 1, ?, ?);",
                (tsk_id, agt_id, "a" * 40, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, status, isolation_scope, "
                "priority_lane, depth, created_at, updated_at) "
                "VALUES (?, ?, ?, 'running', 'standard', 2, 0, ?, ?);",
                (ses_id, tsk_id, agt_id, now_iso, now_iso),
            )
            c1 = create_connector(
                tx,
                slug="crm-http",
                kind="http",
                config={
                    "endpoint": "https://api.crm.example",
                    "operations": {
                        "create_lead": {
                            "method": "POST",
                            "path_prefix": "/v1/leads",
                            "risk": "external_write",
                            "allow_body": True,
                        }
                    },
                },
                clock=clock,
            )
            c2 = create_connector(
                tx,
                slug="docs-mcp",
                kind="mcp",
                config={"url": "https://mcp.example", "tool_manifest_sha256": pin},
                clock=clock,
            )
            verify_mcp_manifest_pin(c2, manifest)
            with pytest.raises(ConflictError):
                verify_mcp_manifest_pin(c2, [{"name": "mutated"}])

            bound = bind_http_connector_operation(
                connector=c1,
                action_name="create_lead",
                arguments={"method": "POST", "path": "/v1/leads", "body": {"name": "Acme"}},
            )
            assert bound.method == "POST"
            assert bound.canonical_url == "https://api.crm.example/v1/leads"

            con_partial = list_connectors(tx, limit=1)
            assert len(con_partial.items) == 1
            assert con_partial.has_more is True
            assert con_partial.coverage_complete is False

            a1, created = register_external_action(
                tx,
                session_id=ses_id,
                connector_id=c1.connector_id,
                lease_epoch=1,
                action_risk="external_write",
                idempotency_key="ext-k-1",
                request_payload={"op": "create_lead"},
                status="executing",
                clock=clock,
            )
            assert created is True
            settled = settle_executing_external_action(
                tx,
                external_action_id=a1.external_action_id,
                dispatched_lease_epoch=1,
                new_status="confirmed",
                clock=clock,
                upstream_ref="lead_99",
            )
            assert settled is not None
            assert settled.status == "confirmed"
            listed_actions = list_external_actions(tx, status="confirmed", limit=10)
            assert len(listed_actions.items) == 1
            assert listed_actions.coverage_complete is True
    finally:
        db.close()
