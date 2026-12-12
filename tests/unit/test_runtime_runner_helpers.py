"""Unit tests for `SessionRunner` pure helpers, unpaired-call scanning, and budget fitting."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sourdough.foundation.clock import FixedClock
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import LlmMessage, LlmRequest, LlmResponse
from sourdough.foundation.types import AgentPolicy, CompanyPolicy, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.runtime.runner_helpers import (
    check_post_settle_deferral,
    effective_session_max_turns,
    find_unpaired_tool_calls,
    has_identical_thrash,
    infer_adapter_kind,
    make_budget_fitter,
)
from sourdough.runtime.session_store import SessionEventRecord, SessionRecord

if TYPE_CHECKING:
    import pathlib


class _LinearCostGateway:
    def estimate_max_cost_micros(self, request: LlmRequest) -> int:
        search_cost = (
            request.max_native_search_calls * 5000 if request.enable_native_web_search else 0
        )
        return 100 + request.max_output_tokens * 10 + search_cost

    async def complete(
        self,
        request: LlmRequest,
        *,
        cancel_token: object = None,
        on_delta: object = None,
    ) -> LlmResponse:
        _ = (request, cancel_token, on_delta)
        return LlmResponse(text="", tool_calls=(), input_tokens=0, output_tokens=0, cost_micros=0)


def test_adapter_inference_unpaired_calls_max_turns_thrash_and_budget_fitter() -> None:
    """Verify adapter routing, unpaired tool call detection, thrash check, and binary-search fit."""
    assert infer_adapter_kind("claude-sonnet-4") == "anthropic-native"
    assert infer_adapter_kind("gemini-2.5-flash") == "google-native"
    assert infer_adapter_kind("gpt-6-luna") == "openai-native"
    assert infer_adapter_kind("llama-3.3-70b") == "openai-compat"

    events = [
        SessionEventRecord(
            session_id="ses_1",
            event_seq=1,
            event_type="llm_output",
            provenance="internal_workspace",
            payload_json=(
                '{"text":"","tool_calls":['
                '{"tool_call_id":"c1","name":"workspace_read","arguments":{"path":"a.md"}},'
                '{"tool_call_id":"c2","name":"workspace_write","arguments":{"path":"b.md"}}'
                "]}"
            ),
            provider_opaque_json=None,
            blob_ref=None,
            cost_micros=10,
            created_at="2026-12-01T00:00:00.000000Z",
        ),
        SessionEventRecord(
            session_id="ses_1",
            event_seq=2,
            event_type="tool_result",
            provenance="internal_workspace",
            payload_json='{"tool_call_id":"c1","status":"ok"}',
            provider_opaque_json=None,
            blob_ref=None,
            cost_micros=0,
            created_at="2026-12-01T00:00:01.000000Z",
        ),
    ]
    missing = find_unpaired_tool_calls(events)
    assert len(missing) == 1
    assert missing[0].tool_call_id == "c2"

    ses_bool = SessionRecord(
        session_id="ses_1",
        task_id="tsk_1",
        agent_id="agt_1",
        parent_session_id=None,
        priority_lane=2,
        depth=0,
        isolation_scope="standard",
        fresh_context=False,
        model_override=None,
        limits_json='{"max_turns": true}',
        status="running",
        wait_spec_json=None,
        wait_expires_at=None,
        not_before_at=None,
        sandbox_id=None,
        sandbox_created_at=None,
        lease_holder=None,
        lease_epoch=1,
        lease_expires_at=None,
        last_event_seq=0,
        turn_count=0,
        active_duration_ms=0,
        input_tokens=0,
        output_tokens=0,
        cost_micros=0,
        active_reservation_micros=0,
        active_reservation_window_date=None,
        active_reservation_call_id=None,
        created_at="2026-12-01T00:00:00.000000Z",
        updated_at="2026-12-01T00:00:00.000000Z",
        ended_at=None,
    )
    assert effective_session_max_turns(ses_bool, 40) == 40
    assert has_identical_thrash(["err_a", "err_a", "err_a"]) is True
    assert has_identical_thrash(["err_a", "err_b", "err_a"]) is False

    req = LlmRequest(
        model="gpt-6-luna",
        messages=(LlmMessage(role="user", content="hi"),),
        max_output_tokens=1000,
    )
    call_max, min_viable, slot, fit = make_budget_fitter(_LinearCostGateway(), req)
    assert call_max == 10_100
    assert min_viable == 740
    assert fit(500) is None
    assert fit(2100) == 2100
    assert slot[0].max_output_tokens == 200

    # Native search cost narrows down (and disables search cleanly) when budget is tight!
    search_req = LlmRequest(
        model="gpt-6-luna",
        messages=(LlmMessage(role="user", content="search"),),
        max_output_tokens=1000,
        enable_native_web_search=True,
        max_native_search_calls=4,
    )
    s_max, s_min, s_slot, s_fit = make_budget_fitter(_LinearCostGateway(), search_req)
    assert s_max == 30_100
    assert s_min == 740  # disables native search at minimum viable request
    assert s_fit(2100) == 2100
    fitted_no_search = s_slot[0]
    assert fitted_no_search.enable_native_web_search is False
    assert fitted_no_search.max_native_search_calls == 0
    assert fitted_no_search.max_output_tokens == 200
    assert s_fit(12_100) == 12_100
    fitted_two_search = s_slot[0]
    assert fitted_two_search.enable_native_web_search is True
    assert fitted_two_search.max_native_search_calls == 2
    assert fitted_two_search.max_output_tokens == 200


def test_post_settle_deferral_respects_utc_rollover_and_agent_cap(tmp_path: pathlib.Path) -> None:
    """Verify deferral triggers on active UTC day/month cap and skips stale rolled-over days."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 2, 0, 5, 0, tzinfo=UTC))
    db = CompanyDatabase(tmp_path / "companies" / cid)
    try:
        with db.write_tx() as tx:
            insert_company_bootstrap(
                tx,
                company_id=cid,
                slug="acme",
                name="Acme",
                policy=CompanyPolicy(daily_budget_micros=1000, monthly_budget_micros=5000),
                node_public_key_ed25519="node-pub",
                owner_recovery_key_sha256=sha256_hex("rec-pub"),
                owner_display_name="Founder",
                owner_device_name="Laptop",
                owner_device_kind="browser",
                owner_public_key_ed25519="owner-pub",
                relay_url=None,
                clock=clock,
            )
            tx.execute(
                "INSERT INTO budget_windows (period_kind, window_date, scope_kind, scope_ref, "
                "spent_micros, reserved_micros, updated_at) "
                "VALUES ('daily', '2026-12-01', 'operating', '', 1000, 0, "
                "'2026-12-01T23:59:59.000000Z');"
            )
            # Yesterday's exhausted window MUST NOT defer today's fresh UTC day!
            assert (
                check_post_settle_deferral(
                    tx,
                    agent_id="agt_1",
                    window_date="2026-12-01",
                    company_policy=CompanyPolicy(daily_budget_micros=1000),
                    agent_policy=AgentPolicy(),
                    clock=clock,
                )
                is None
            )
            tx.execute(
                "INSERT INTO budget_windows (period_kind, window_date, scope_kind, scope_ref, "
                "spent_micros, reserved_micros, updated_at) "
                "VALUES ('daily', '2026-12-02', 'operating', 'agt_1', 500, 0, "
                "'2026-12-02T00:05:00.000000Z');"
            )
            defer_until = check_post_settle_deferral(
                tx,
                agent_id="agt_1",
                window_date="2026-12-02",
                company_policy=CompanyPolicy(daily_budget_micros=1000),
                agent_policy=AgentPolicy(daily_operating_budget_micros=500),
                clock=clock,
            )
            assert defer_until == "2026-12-03T00:00:00.000000Z"

            # Simultaneous daily + monthly exhaustion MUST select next UTC month start!
            tx.execute(
                "INSERT INTO budget_windows (period_kind, window_date, scope_kind, scope_ref, "
                "spent_micros, reserved_micros, updated_at) "
                "VALUES ('monthly', '2026-12-01', 'operating', '', 5000, 0, "
                "'2026-12-02T00:05:00.000000Z');"
            )
            defer_both = check_post_settle_deferral(
                tx,
                agent_id="agt_1",
                window_date="2026-12-02",
                company_policy=CompanyPolicy(daily_budget_micros=1000, monthly_budget_micros=5000),
                agent_policy=AgentPolicy(daily_operating_budget_micros=500),
                clock=clock,
            )
            assert defer_both == "2027-01-01T00:00:00.000000Z"
    finally:
        db.close()
