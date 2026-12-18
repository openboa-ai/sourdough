"""Verify client TypeScript wire schema matches canonical Control Plane Pydantic models."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

import httpx
import pytest
from scripts.generate_client_schema import OUTPUT_PATH, render_client_schema

from sourdough.api.schemas import BriefingResponse, ProposalResponse
from sourdough.company.company import init_company
from sourdough.server import ServerConfig, SourdoughServer

if TYPE_CHECKING:
    import pathlib


def test_generated_client_schema_is_in_sync() -> None:
    """Generated TS schema must match canonical server Pydantic models byte-for-byte."""
    assert OUTPUT_PATH.exists(), "Run scripts/generate_client_schema.py to generate client schema."
    assert OUTPUT_PATH.read_text("utf-8") == render_client_schema()


@pytest.mark.asyncio
async def test_live_briefing_and_proposal_resolve_conform_to_canonical_schema(
    tmp_path: pathlib.Path,
) -> None:
    """Live Briefing and Proposal CAS resolution responses validate strictly."""
    srv = SourdoughServer(ServerConfig(company_dir=tmp_path / "company"))
    try:
        rt = srv.runtime
        await init_company(rt, name="Schema Parity Co")
        payload_json = json.dumps({"scope": "monthly_limit"}, sort_keys=True)
        payload_sha = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        now = rt.now_iso()
        with rt.db.write_tx() as tx:
            tx.execute(
                """
                INSERT INTO proposals (
                    proposal_id, work_id, run_id, agent_id, external_action_id, dedup_key,
                    stop_kind, action_kind, title, summary, payload_sha256, payload_json,
                    status, resolution_note, fulfillment_status, created_at, resolved_at
                ) VALUES (
                    ?, NULL, NULL, NULL, NULL, NULL, ?, ?, ?, ?, ?, ?,
                    'pending', NULL, 'none', ?, NULL
                )
                """,
                (
                    "prp_company_level_01",
                    "authority_expansion",
                    "decision",
                    "Approve company-level authority",
                    "Company proposal without an attached work item",
                    payload_sha,
                    payload_json,
                    now,
                ),
            )
        headers = {"Authorization": f"Bearer {srv.host_token}"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=srv.control_app),
            base_url="http://127.0.0.1:4310",
        ) as client:
            briefing_resp = await client.get("/api/v1/briefing", headers=headers)
            assert briefing_resp.status_code == 200
            briefing = BriefingResponse.model_validate(briefing_resp.json())
            resolve_resp = await client.post(
                "/api/v1/proposals/prp_company_level_01/resolve",
                headers=headers,
                json={
                    "action": "approve",
                    "expected_payload_sha256": payload_sha,
                    "resolution_note": "Confirmed",
                },
            )
            assert resolve_resp.status_code == 200
            resolved = ProposalResponse.model_validate(resolve_resp.json())
        assert briefing.company_name == "Schema Parity Co"
        assert briefing.pending_proposals[0].work_id is None
        assert resolved.status == "approved"
    finally:
        srv.db.close()
