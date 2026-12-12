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
    delete_connector,
    list_connectors,
    list_external_actions,
    register_external_action,
    settle_executing_external_action,
    update_connector,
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


def test_connector_update_allowed_hosts_rebind_guard_and_guarded_delete(
    tmp_path: pathlib.Path,
) -> None:
    """Verify allowed_hosts rebind guard on update and secret/action guards on delete."""
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    cid = new_id("company")
    db = CompanyDatabase(tmp_path / "companies" / cid)
    try:
        agt_id = new_id("agent")
        tsk_id = new_id("task")
        ses_id = new_id("session")
        sec_id = new_id("secret")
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
            conn = create_connector(
                tx,
                slug="billing-http",
                kind="http",
                config={
                    "endpoint": "https://api.billing.example",
                    "allowed_hosts": ["api.billing.example"],
                },
                clock=clock,
            )
            tx.execute(
                "INSERT INTO secrets (secret_id, name, connector_id, store_ref, status, "
                "version, created_at, updated_at) "
                "VALUES (?, 'billing_key', ?, 'vault-handle-1', 'active', 1, ?, ?);",
                (sec_id, conn.connector_id, now_iso, now_iso),
            )
            # Changing only allowed_hosts with an active bound secret must fail closed.
            with pytest.raises(ConflictError) as rebind_exc:
                update_connector(
                    tx,
                    connector_id=conn.connector_id,
                    expected_version=conn.version,
                    config={
                        "endpoint": "https://api.billing.example",
                        "allowed_hosts": ["api.billing.example", "evil.example"],
                    },
                    clock=clock,
                )
            assert rebind_exc.value.code == "connector_secret_rebind_required"

            # Equivalent normalized allowed_hosts update succeeds without rebind error.
            conn = update_connector(
                tx,
                connector_id=conn.connector_id,
                expected_version=conn.version,
                config={
                    "endpoint": "https://api.billing.example",
                    "allowed_hosts": ["API.BILLING.EXAMPLE."],
                    "note": "ok",
                },
                clock=clock,
            )
            assert conn.version == 2

            # Deleting while secret is unrevoked (even awaiting_rebind) fails closed.
            with pytest.raises(ConflictError) as sec_del_exc:
                delete_connector(tx, connector_id=conn.connector_id)
            assert sec_del_exc.value.code == "connector_has_unrevoked_secrets"

            tx.execute(
                "UPDATE secrets SET status = 'awaiting_rebind', store_ref = NULL, updated_at = ? "
                "WHERE secret_id = ?;",
                (now_iso, sec_id),
            )
            with pytest.raises(ConflictError) as rebind_del_exc:
                delete_connector(tx, connector_id=conn.connector_id)
            assert rebind_del_exc.value.code == "connector_has_unrevoked_secrets"

            # Revoke secret -> update allowed_hosts now succeeds.
            tx.execute(
                "UPDATE secrets SET status = 'revoked', revoked_at = ?, updated_at = ? "
                "WHERE secret_id = ?;",
                (now_iso, now_iso, sec_id),
            )
            conn = update_connector(
                tx,
                connector_id=conn.connector_id,
                expected_version=conn.version,
                config={
                    "endpoint": "https://api.billing.example",
                    "allowed_hosts": ["api.billing.example", "v2.billing.example"],
                },
                clock=clock,
            )
            assert conn.version == 3

            # Unresolved external action (held / executing / unknown) blocks deletion.
            ea, _ = register_external_action(
                tx,
                session_id=ses_id,
                connector_id=conn.connector_id,
                lease_epoch=1,
                action_risk="financial",
                amount_micros=5_000_000,
                idempotency_key="fin-1",
                request_payload={"op": "charge"},
                status="executing",
                clock=clock,
            )
            for unresolved_status in ("held", "executing", "unknown"):
                tx.execute(
                    "UPDATE external_actions SET status = ? WHERE external_action_id = ?;",
                    (unresolved_status, ea.external_action_id),
                )
                with pytest.raises(ConflictError) as ea_del_exc:
                    delete_connector(tx, connector_id=conn.connector_id)
                assert ea_del_exc.value.code == "connector_has_unresolved_external_actions"

            # Settling external action unblocks connector deletion.
            tx.execute(
                "UPDATE external_actions SET status = 'confirmed' WHERE external_action_id = ?;",
                (ea.external_action_id,),
            )
            delete_connector(tx, connector_id=conn.connector_id)
            assert list_connectors(tx).items == ()
    finally:
        db.close()
