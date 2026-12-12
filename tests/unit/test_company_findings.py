"""Unit tests for L4 `Findings` scoped dedupe, session-task consistency, and promotion."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.company.agents import create_agent
from sourdough.company.findings import (
    list_findings,
    promote_finding_to_task,
    record_finding,
    resolve_finding,
)
from sourdough.company.tasks import create_task, prepare_task_creation_git_context
from sourdough.foundation.clock import FixedClock
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import ConflictError, ValidationError
from sourdough.foundation.ids import new_id
from sourdough.foundation.types import AgentPolicy, CompanyPolicy, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.runtime.sessions import append_session_event, list_all_session_events

if TYPE_CHECKING:
    from pathlib import Path


def test_finding_scoped_dedupe_notes_and_promotion_provenance(tmp_path: Path) -> None:
    """Verify incident-scoped dedupe, scalar ref rejection, note preservation, & provenance."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
    cfg = RuntimeConfig()
    db = CompanyDatabase(tmp_path / "companies" / cid)
    git = DulwichGitProvider(tmp_path / "git")
    assert git.init_company_repo(cid) is not None
    git_ctx = prepare_task_creation_git_context(git, company_id=cid)
    try:
        with db.write_tx() as tx:
            _comp, owner_rec, dev_rec = insert_company_bootstrap(
                tx,
                company_id=cid,
                slug="acme",
                name="Acme",
                policy=CompanyPolicy(),
                node_public_key_ed25519="node-pub",
                owner_recovery_key_sha256=sha256_hex("rec"),
                owner_display_name="Founder",
                owner_device_name="Mac",
                owner_device_kind="browser",
                owner_public_key_ed25519="owner-pub",
                relay_url=None,
                clock=clock,
            )
            owner_id = owner_rec.member_id
            dev_id = dev_rec.device_id
            a1, _ = create_agent(
                tx,
                slug="eng",
                name="Eng",
                role_summary="Builds",
                model_preference="gpt-5",
                policy=AgentPolicy(),
                actor_id=owner_id,
                device_id=dev_id,
                trace_id="trc_1",
                clock=clock,
            )
            # Scalar string passed as evidence_refs is rejected!
            with pytest.raises(ValidationError) as scalar_err:
                record_finding(
                    tx, kind="risk", title="Bad", summary="x", evidence_refs="blb_01", clock=clock
                )
            assert scalar_err.value.code == "invalid_evidence_refs"

            # Reusable anomaly key deduplicates while open, and RE-OPENS after dismissal!
            f1 = record_finding(
                tx,
                kind="anomaly",
                title="Drift",
                summary="MCP manifest drift",
                evidence_refs=("con_01",),
                dedupe_key="critical:mcp.manifest_drift:con_01",
                clock=clock,
            )
            f1_ack = resolve_finding(
                tx,
                finding_id=f1.finding_id,
                status="acknowledged",
                member_id=owner_id,
                device_id=dev_id,
                trace_id="trc_2",
                clock=clock,
                resolution_note="checking vendor rotation",
            )
            # Repeated acknowledgment without note is idempotent and preserves resolution_note!
            f1_ack2 = resolve_finding(
                tx,
                finding_id=f1.finding_id,
                status="acknowledged",
                member_id=owner_id,
                device_id=dev_id,
                trace_id="trc_2b",
                clock=clock,
            )
            assert f1_ack2.resolution_note == "checking vendor rotation"
            assert f1_ack2.resolved_at == f1_ack.resolved_at

            resolve_finding(
                tx,
                finding_id=f1.finding_id,
                status="dismissed",
                member_id=owner_id,
                device_id=dev_id,
                trace_id="trc_2c",
                clock=clock,
            )
            f1_reopened = record_finding(
                tx,
                kind="anomaly",
                title="Drift again",
                summary="New drift incident",
                evidence_refs=("con_01",),
                dedupe_key="critical:mcp.manifest_drift:con_01",
                clock=clock,
            )
            assert f1_reopened.finding_id != f1.finding_id
            assert f1_reopened.status == "open"

            # Windowed alert with dedupe_across_resolved=True stays suppressed after dismissal!
            fw = record_finding(
                tx,
                kind="anomaly",
                title="Monthly cap",
                summary="Exhausted",
                evidence_refs=("2026-06-01",),
                dedupe_key="company_monthly_exhausted:2026-06-01",
                dedupe_across_resolved=True,
                clock=clock,
            )
            resolve_finding(
                tx,
                finding_id=fw.finding_id,
                status="dismissed",
                member_id=owner_id,
                device_id=dev_id,
                trace_id="trc_2d",
                clock=clock,
            )
            fw_dup = record_finding(
                tx,
                kind="anomaly",
                title="Monthly cap",
                summary="Exhausted again",
                evidence_refs=("2026-06-01",),
                dedupe_key="company_monthly_exhausted:2026-06-01",
                dedupe_across_resolved=True,
                clock=clock,
            )
            assert fw_dup.finding_id == fw.finding_id

            # Source session derives source_task_id and rejects mismatched task IDs!
            t_int, s_int = create_task(
                tx,
                title="Internal",
                description="Audit",
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=owner_id,
                trace_id="trc_3a",
                git_context=git_ctx,
            )
            with pytest.raises(ValidationError) as mis_err:
                record_finding(
                    tx,
                    kind="opportunity",
                    title="Mismatch",
                    summary="Wrong task",
                    evidence_refs=("blb_1",),
                    source_session_id=s_int.session_id,
                    source_task_id="tsk_other",
                    clock=clock,
                )
            assert mis_err.value.code == "finding_source_mismatch"

            f_int = record_finding(
                tx,
                kind="opportunity",
                title="Internal finding",
                summary="Improve index",
                evidence_refs=("blb_1",),
                source_session_id=s_int.session_id,
                clock=clock,
            )
            assert f_int.source_task_id == t_int.task_id
            # Promoting internal finding tags prompt as internal_workspace (not human_judgment)!
            _pf_int, new_int_task = promote_finding_to_task(
                tx,
                finding_id=f_int.finding_id,
                member_id=owner_id,
                device_id=dev_id,
                trace_id="trc_3b",
                config=cfg,
                clock=clock,
                git_context=git_ctx,
                owner_agent_id=a1.agent_id,
            )
            ses_int_row = tx.fetchone(
                "SELECT session_id FROM sessions WHERE task_id = ?;", (new_int_task.task_id,)
            )
            assert ses_int_row is not None
            int_evs = list_all_session_events(tx, session_id=str(ses_int_row["session_id"]))
            assert int_evs[0].provenance == "internal_workspace"

            # Promoting finding from untrusted session carries untrusted_external provenance!
            append_session_event(
                tx,
                session_id=s_int.session_id,
                event_type="tool_result",
                provenance="untrusted_external",
                payload={"tool_call_id": "tc_1", "text": "web snippet"},
                clock=clock,
            )
            f_ext = record_finding(
                tx,
                kind="opportunity",
                title="External lead",
                summary="Web lead",
                evidence_refs=("blb_2",),
                source_session_id=s_int.session_id,
                clock=clock,
            )
            promoted_f, new_ext_task = promote_finding_to_task(
                tx,
                finding_id=f_ext.finding_id,
                member_id=owner_id,
                device_id=dev_id,
                trace_id="trc_4",
                config=cfg,
                clock=clock,
                git_context=git_ctx,
                owner_agent_id=a1.agent_id,
            )
            assert promoted_f.status == "promoted"
            assert promoted_f.promoted_task_id == new_ext_task.task_id
            ses_ext_row = tx.fetchone(
                "SELECT session_id FROM sessions WHERE task_id = ?;", (new_ext_task.task_id,)
            )
            assert ses_ext_row is not None
            ext_evs = list_all_session_events(tx, session_id=str(ses_ext_row["session_id"]))
            assert ext_evs[0].provenance == "untrusted_external"

            with pytest.raises(ConflictError):
                promote_finding_to_task(
                    tx,
                    finding_id=f_ext.finding_id,
                    member_id=owner_id,
                    device_id=dev_id,
                    trace_id="trc_5",
                    config=cfg,
                    clock=clock,
                    git_context=git_ctx,
                )
            listed = list_findings(tx, status="promoted", limit=1)
            assert len(listed.items) == 1
            assert listed.has_more is True
            cur = listed.items[0]
            page2 = list_findings(
                tx, status="promoted", after_cursor=(cur.created_at, cur.finding_id), limit=1
            )
            assert len(page2.items) == 1
            assert page2.has_more is False
    finally:
        db.close()
