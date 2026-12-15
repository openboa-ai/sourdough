"""Real-substrate contract tests for L2 `company/validators.py`, `briefing.py`, and `git_cli.py`."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.company.briefing import build_briefing
from sourdough.company.validators import (
    parse_operation_rules,
    policy_from_mapping,
    policy_to_json,
    scrub_json_value,
    validate_allowed_hosts,
    validate_auth_injection,
    validate_connector_path_glob,
    validate_cron_min_interval,
    validate_operation_rules,
    validate_timer_schedule,
)
from sourdough.domain.clock import FixedClock, now_utc_str
from sourdough.domain.errors import ConflictError, InvariantError, ValidationError
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.secrets import SecretScrubber

if TYPE_CHECKING:
    import pathlib


def test_validators_cron_timer_connector_and_policy_guards() -> None:
    pol = policy_from_mapping(
        {"daily_budget_micros": 1_000_000, "min_trigger_interval_seconds": 300}
    )
    assert json.loads(policy_to_json(pol))["daily_budget_micros"] == 1_000_000
    with pytest.raises(ValidationError):
        policy_from_mapping({"typo_budget": 1})

    # Strict 5-field cron expansion catches range, wrap-around, calendar-aware gaps, and bad tokens.
    validate_cron_min_interval("*/5 * * * *", 300)
    validate_cron_min_interval("0 */2 * * *", 3600)
    # Calendar-restricted schedules honor actual matching day gaps instead of 24h wrap.
    validate_cron_min_interval("0 0,23 * * 1", 7200)
    validate_cron_min_interval("0 9 * * 1", 86400 * 3)
    with pytest.raises(ValidationError):
        validate_cron_min_interval("0 0,23 * * 1,2", 7200)
    with pytest.raises(ValidationError):
        validate_cron_min_interval("0 0 31 2 *", 300)
    for bad in ("0-59 * * * *", "0,59 * * * *", "99 99 99 99 99", "*** /// --- * *"):
        with pytest.raises(ValidationError):
            validate_cron_min_interval(bad, 300)

    now_dt = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    validate_timer_schedule(
        "2026-06-01T12:10:00.000000Z", "2026-06-01T12:10:00.000000Z", now_dt, 300
    )
    with pytest.raises(ValidationError):
        validate_timer_schedule(
            "2026-06-01T12:00:30.000000Z", "2026-06-01T12:00:30.000000Z", now_dt, 300
        )

    # Host, path glob, operation rules, and auth injection allowlists fail closed.
    assert validate_allowed_hosts(["API.Example.com."]) == ["api.example.com"]
    for bad_host in (".", "*", "https://a.com", "api.example.com:443"):
        with pytest.raises(ValidationError):
            validate_allowed_hosts([bad_host])
    assert validate_connector_path_glob("/v1/orders/*") == "/v1/orders/*"
    for bad_path in ("/api/#/../evil", "/a\\b", "/a/../b"):
        with pytest.raises(ValidationError):
            validate_connector_path_glob(bad_path)
    with pytest.raises(ValidationError):
        validate_operation_rules([{"action_risk": "financial", "amount_field": 123}])
    scrubber = SecretScrubber(("tok-live-secret-1234",))
    assert scrub_json_value(scrubber, {"k": "tok-live-secret-1234"}) == {"k": "[REDACTED:secret]"}
    with pytest.raises(ValidationError):
        validate_auth_injection(
            {"kind": "header", "name": "X-Auth", "prefix": "Bearer \r\nX: 1"},
            has_secret=True,
            scrubber=scrubber,
        )
    with pytest.raises(ValidationError):
        validate_auth_injection(
            {"kind": "bearer", "value": "leaked"}, has_secret=True, scrubber=scrubber
        )
    with pytest.raises(ValidationError):
        validate_auth_injection(
            {"kind": "query", "param": "api_key"}, has_secret=True, scrubber=scrubber
        )
    for forbidden_hdr in ("Host", "Content-Length", "Transfer-Encoding", "Connection"):
        with pytest.raises(ValidationError):
            validate_auth_injection(
                {"kind": "header", "name": forbidden_hdr}, has_secret=True, scrubber=scrubber
            )
    with pytest.raises(ValidationError) as secret_err:
        validate_auth_injection(
            {"kind": "bearer", "value": "unregistered-secret-value-999"},
            has_secret=True,
            scrubber=scrubber,
        )
    assert "unregistered-secret-value-999" not in str(secret_err.value)
    with pytest.raises(ValidationError) as tag_err:
        validate_auth_injection(
            {"kind": "unregistered-tag-secret-777"},
            has_secret=True,
            scrubber=scrubber,
        )
    assert "unregistered-tag-secret-777" not in str(tag_err.value)
    with pytest.raises(ValidationError):
        validate_operation_rules([{"action_risk": "read", "unknown_extra_key": True}])
    with pytest.raises(ValidationError):
        validate_operation_rules([{"action_risk": "read", "methods": None}])
    assert validate_operation_rules([{"action_risk": "read", "methods": (" GET ",)}]) == [
        {"action_risk": "read", "requires_approval": False, "methods": ["GET"]}
    ]
    assert validate_operation_rules([{"action_risk": "read", "methods": ("get",)}]) == [
        {"action_risk": "read", "requires_approval": False, "methods": ["GET"]}
    ]
    with pytest.raises(ValidationError):
        validate_auth_injection(
            {"kind": "header", "name": "X-Auth", "prefix": "토큰 "},
            has_secret=True,
            scrubber=scrubber,
        )
    with pytest.raises(ValidationError):
        policy_from_mapping({"daily_budget_micros": 10**25})
    for corrupt_rules in (
        "{not-json",
        "{}",
        "[123]",
        '[{"action_risk": "bad_risk"}]',
    ):
        with pytest.raises(InvariantError) as corrupt_err:
            parse_operation_rules(corrupt_rules)
        assert corrupt_err.value.code == "corrupt_operation_rules"


def test_briefing_presence_and_git_cli_cas_and_check_pinning(tmp_path: pathlib.Path) -> None:
    clock = FixedClock(datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC))
    now = now_utc_str(clock)
    db = CompanyDatabase(tmp_path)
    try:
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO company (company_id, singleton_slot, name, status, pause_reason, "
                "policy_json, created_at, updated_at) "
                "VALUES ('cmp_1', 1, 'Acme', 'active', NULL, '{}', ?, ?)",
                (now, now),
            )
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, harness, model, "
                "writable_path_globs_json, daily_budget_micros, status, created_at, updated_at) "
                "VALUES ('agt_1', 'lead', 'Lead', 'Lead', 'scripted', 'test-model', '[]', "
                "1000000, 'active', ?, ?)",
                (now, now),
            )
        assert build_briefing(db, clock)["presence"] == "quiet"
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, "
                "instructions, status, created_at, updated_at) "
                "VALUES ('tsk_1', 'agt_1', 'standard', 2, 0, 'T', 'I', 'blocked_proposal', ?, ?)",
                (now, now),
            )
            tx.execute(
                "INSERT INTO proposals (proposal_id, task_id, agent_id, stop_kind, action_kind, "
                "title, summary, payload_sha256, payload_json, status, fulfillment_status, "
                "created_at, resolved_at) VALUES ('prp_1', 'tsk_1', 'agt_1', "
                "'authority_expansion', 'gated_merge', 'M', 'S', ?, '{}', 'approved', "
                "'pending', ?, ?)",
                ("a" * 64, now, now),
            )
        assert build_briefing(db, clock)["presence"] == "working"
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO findings (finding_id, severity, title, summary, status, "
                "created_at, updated_at) VALUES ('fnd_crit', 'critical', 'C', 'S', 'open', ?, ?)",
                ("2026-06-01T11:00:00.000000Z", now),
            )
            for idx in range(55):
                tx.execute(
                    "INSERT INTO findings (finding_id, severity, title, summary, status, "
                    "created_at, updated_at) VALUES (?, 'info', 'N', 'S', 'open', ?, ?)",
                    (f"fnd_{idx}", now, now),
                )
        brief = build_briefing(db, clock)
        assert brief["presence"] == "waiting_on_you"
        assert brief["truncated"] == {
            "pending_proposals": False,
            "recent_merges": False,
            "open_findings": True,
        }
        totals = brief["totals"]
        assert isinstance(totals, dict)
        assert totals["open_findings"] == 56
        assert totals["open_critical_findings"] == 1
        assert totals["pending_fulfillments"] == 1
        assert totals["blocked_tasks"] == 0
        assert totals["unknown_external_actions"] == 0
        assert totals["active_tasks"] == 0
        assert totals["executing_external_actions"] == 0
        findings_page1 = brief["open_findings"]
        assert isinstance(findings_page1, list)
        assert len(findings_page1) == 50
        assert findings_page1[0]["finding_id"] == "fnd_crit"
        page2 = build_briefing(db, clock, open_findings_limit=50, open_findings_offset=50)
        findings_page2 = page2["open_findings"]
        assert isinstance(findings_page2, list)
        assert len(findings_page2) == 6
        assert page2["truncated"] == {
            "pending_proposals": False,
            "recent_merges": False,
            "open_findings": False,
        }

        # Tasks stranded on a paused agent must elevate Presence to waiting_on_you.
        with db.write_tx() as tx:
            tx.execute("DELETE FROM findings")
            tx.execute("DELETE FROM proposals")
            tx.execute("DELETE FROM tasks")
            tx.execute("UPDATE agents SET status = 'paused' WHERE agent_id = 'agt_1'")
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, "
                "instructions, status, created_at, updated_at) "
                "VALUES ('tsk_stranded', 'agt_1', 'standard', 2, 0, 'S', 'I', 'queued', ?, ?)",
                (now, now),
            )
        stranded_brief = build_briefing(db, clock)
        assert stranded_brief["presence"] == "waiting_on_you"
        stranded_totals = stranded_brief["totals"]
        assert isinstance(stranded_totals, dict)
        assert stranded_totals["stranded_paused_agent_tasks"] == 1

        # Monthly budget exhaustion elevates Presence to waiting_on_you even with 0 active tasks.
        with db.write_tx() as tx:
            tx.execute("DELETE FROM tasks")
            tx.execute("UPDATE agents SET status = 'active' WHERE agent_id = 'agt_1'")
            tx.execute(
                "INSERT INTO budget_windows (window_kind, scope_ref, window_key, spent_micros, "
                "financial_committed_micros, updated_at) "
                "VALUES ('company_monthly', 'cmp_1', '2026-06', 500000000, 0, ?)",
                (now,),
            )
        assert build_briefing(db, clock)["presence"] == "waiting_on_you"

        # Daily company budget exhaustion and agent_daily stranded queues elevate Presence too.
        with db.write_tx() as tx:
            tx.execute("DELETE FROM budget_windows")
            tx.execute(
                "INSERT INTO budget_windows (window_kind, scope_ref, window_key, spent_micros, "
                "financial_committed_micros, updated_at) "
                "VALUES ('company_daily', 'cmp_1', '2026-06-01', 25000000, 0, ?)",
                (now,),
            )
        assert build_briefing(db, clock)["presence"] == "waiting_on_you"

        with db.write_tx() as tx:
            tx.execute("DELETE FROM budget_windows")
            tx.execute("UPDATE agents SET daily_budget_micros = 1000 WHERE agent_id = 'agt_1'")
            tx.execute(
                "INSERT INTO budget_windows (window_kind, scope_ref, window_key, spent_micros, "
                "financial_committed_micros, updated_at) "
                "VALUES ('agent_daily', 'agt_1', '2026-06-01', 1000, 0, ?)",
                (now,),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, "
                "instructions, status, created_at, updated_at) "
                "VALUES ('tsk_ag_bud', 'agt_1', 'standard', 2, 0, 'B', 'I', 'queued', ?, ?)",
                (now, now),
            )
        ag_bud_brief = build_briefing(db, clock)
        assert ag_bud_brief["presence"] == "waiting_on_you"
        ag_bud_totals = ag_bud_brief["totals"]
        assert isinstance(ag_bud_totals, dict)
        assert ag_bud_totals["stranded_budget_agent_tasks"] == 1
    finally:
        db.close()

    # GitWorkspace CAS on write_protected_file and binary-safe read_blob_at_ref.
    ws = GitWorkspace(tmp_path / "ws")
    m0 = ws.init_workspace(charter_md="# C0\n")
    m1 = ws.write_protected_file(
        rel_path="COMPANY.md", content="# C1\n", message="v1", expected_main_sha=m0
    )
    assert ws.read_blob_at_ref(m1, "COMPANY.md") == b"# C1\n"
    with pytest.raises(ConflictError):
        ws.write_protected_file(
            rel_path="COMPANY.md", content="# C2\n", message="stale", expected_main_sha=m0
        )
