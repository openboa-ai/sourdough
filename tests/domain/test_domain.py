"""Unit tests for pure L0 Sourdough v3 `domain/` (IDs, clock, errors, policy, ports)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest

from sourdough.domain.clock import (
    FixedClock,
    format_utc,
    is_canonical_utc_str,
    now_utc_str,
    parse_utc,
    utc_day_key,
    utc_month_key,
)
from sourdough.domain.errors import (
    BadGatewayError,
    GatewayTimeoutError,
    PayloadTooLargeError,
    ValidationError,
)
from sourdough.domain.ids import (
    ENTITY_PREFIXES,
    SLUG_PATTERN,
    Uuid7IdGenerator,
    canonical_json_sha256,
)
from sourdough.domain.policy import (
    classify_connector_operation,
    compute_proposal_payload_sha256,
    compute_task_idempotency_key,
    evaluate_external_action_policy,
    evaluate_operating_budget,
    find_peer_review_paths,
    find_protected_paths,
    find_unwritable_paths,
    normalize_repo_path,
    parse_checks_config,
    validate_skill_frontmatter,
)
from sourdough.domain.types import CompanyPolicy, ConnectorKind, ConnectorOperationRule

_UUID7_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z")


def test_ids_and_clock_invariants() -> None:
    clock = FixedClock(datetime(2026, 6, 15, 12, 30, 0, tzinfo=UTC))
    gen = Uuid7IdGenerator()
    for kind, prefix in ENTITY_PREFIXES.items():
        generated = gen.new_id(kind)
        assert generated.startswith(f"{prefix}_")
        assert _UUID7_RE.fullmatch(generated[len(prefix) + 1 :])

    assert gen.new_id("task") < gen.new_id("task")
    assert SLUG_PATTERN.fullmatch("lead-quant-1")
    assert not SLUG_PATTERN.fullmatch("Bad_Slug")
    assert canonical_json_sha256({"b": 1, "a": 2}) == canonical_json_sha256({"a": 2, "b": 1})

    ts = now_utc_str(clock)
    assert is_canonical_utc_str(ts)
    assert ts == "2026-06-15T12:30:00.000000Z"
    assert utc_day_key(clock.now_utc()) == "2026-06-15"
    assert utc_month_key(clock.now_utc()) == "2026-06"
    clock.advance(timedelta(seconds=90))
    assert parse_utc(format_utc(clock.now_utc())) == datetime(2026, 6, 15, 12, 31, 30, tzinfo=UTC)


def test_policy_globs_skills_checks_and_budgets() -> None:
    policy = CompanyPolicy(
        daily_budget_micros=10_000_000,
        monthly_budget_micros=100_000_000,
        financial_auto_approve_micros=50_000_000,
        financial_monthly_limit_micros=100_000_000,
        require_owner_approval_paths=("src/*/risk/**", "**/secrets/**"),
        require_non_author_review_paths=("src/**/strategy/**",),
    )
    assert normalize_repo_path("src\\a\\b.py") == "src/a/b.py"
    with pytest.raises(ValidationError):
        normalize_repo_path("../escape.txt")

    protected = find_protected_paths(
        (
            "company.md",
            ".sourdough",
            ".Sourdough/checks.json",
            "Skills/Learning/SKILL.md",
            "src/trading/risk/limit.py",
            "secrets/key.pem",
        ),
        policy,
    )
    assert protected == (
        ".Sourdough/checks.json",
        ".sourdough",
        "Skills/Learning/SKILL.md",
        "company.md",
        "secrets/key.pem",
        "src/trading/risk/limit.py",
    )
    assert find_peer_review_paths(("src/strategy",), policy) == ("src/strategy",)
    assert parse_utc("2026-01-01T00:00:00z") == datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    assert parse_utc("2026-01-01t00:00:00z") == datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    assert find_unwritable_paths(("docs/a.md", "docs/private/secret.md"), ("docs/*.md",)) == (
        "docs/private/secret.md",
    )
    assert find_peer_review_paths(("src/strategy/alpha.py", "COMPANY.md"), policy) == (
        "src/strategy/alpha.py",
    )

    assert validate_skill_frontmatter(
        "skills/foo/SKILL.md", "---\nname: foo\ndescription: |\n  ---\n  ok\n---\nbody\n"
    ) == ("foo", "---\nok")
    for bad_path, bad_body in (
        ("skills/foo/SKILL.md", "---\na: &x [1,2]\nname: foo\ndescription: *x\n---\nbody\n"),
        ("skills/foo/SKILL.md", "---\nname: wrong\ndescription: ok\n---\nbody\n"),
        ("skills/foo/SKILL.md", "---\nname: foo\ndescription: ok\n---\n   \n"),
        ("skills/Bad_Slug/SKILL.md", "---\nname: Bad_Slug\ndescription: ok\n---\nbody\n"),
        ("skills/foo/SKILL.md", f"---\nname: foo\ndescription: {'x' * 1025}\n---\nbody\n"),
    ):
        with pytest.raises(ValidationError):
            validate_skill_frontmatter(bad_path, bad_body)

    checks = parse_checks_config(
        '{"checks":[{"name":"unit","command":["pytest","-q"],"timeout_seconds":60}]}'
    )
    assert len(checks) == 1
    assert checks[0].command == ("pytest", "-q")
    for bad_cfg in (
        "{not json",
        '{"checks":[],"extra":1}',
        '{"checks":[{"name":"bad","command":["   "]}]}',
        '{"checks":[{"name":"bad","command":["py\x00"]}]}',
        '{"checks":[{"name":"bad","command":["pytest"],"timeout":10}]}',
    ):
        with pytest.raises(ValidationError):
            parse_checks_config(bad_cfg)

    assert evaluate_operating_budget(
        company_daily_spent_micros=9_999_999,
        company_monthly_spent_micros=50_000_000,
        agent_daily_spent_micros=0,
        agent_daily_budget_micros=5_000_000,
        policy=policy,
    ).allowed
    assert not evaluate_operating_budget(
        company_daily_spent_micros=10_000_000,
        company_monthly_spent_micros=50_000_000,
        agent_daily_spent_micros=0,
        agent_daily_budget_micros=5_000_000,
        policy=policy,
    ).allowed

    read_stop = evaluate_external_action_policy(
        action_risk="read",
        requires_approval=True,
        amount_micros=None,
        monthly_financial_committed_micros=0,
        policy=policy,
    )
    assert not read_stop.allowed
    with pytest.raises(ValidationError):
        evaluate_external_action_policy(
            action_risk="financial",
            requires_approval=False,
            amount_micros=10,
            monthly_financial_committed_micros=-5,
            policy=policy,
        )
    stop = evaluate_external_action_policy(
        action_risk="financial",
        requires_approval=False,
        amount_micros=60_000_000,
        monthly_financial_committed_micros=0,
        policy=policy,
    )
    assert not stop.allowed
    assert stop.stop_kind == "financial_threshold"

    rules = (
        ConnectorOperationRule(action_risk="read", tool_names=("get_balance",)),
        ConnectorOperationRule(action_risk="read"),
        ConnectorOperationRule(
            action_risk="financial",
            requires_approval=True,
            methods=("GET",),
            path_globs=("/v?/paid-report",),
            amount_field="price_micros",
        ),
    )
    assert classify_connector_operation(
        connector_kind="http", rules=rules, method="POST", path="/wire-transfer"
    ) == ("external_write", True, None)
    assert classify_connector_operation(
        connector_kind="http", rules=rules, method="GET", path="//v1/paid-report/?x=1"
    ) == ("financial", True, "price_micros")
    assert classify_connector_operation(
        connector_kind="mcp", rules=rules, method="POST", path="/mcp", tool_name="get_balance"
    ) == ("read", False, None)
    assert compute_task_idempotency_key("tsk_1", "con_1", "call_1") == compute_task_idempotency_key(
        "tsk_1", "con_1", "call_1"
    )
    assert len(compute_proposal_payload_sha256({"checked_sha": "abc"})) == 64

    # New HTTP error status codes & encoded path smuggling guard in L0 normalize_http_path.
    assert PayloadTooLargeError("too_large", "too big").http_status == 413
    assert BadGatewayError("bad_gw", "upstream").http_status == 502
    assert GatewayTimeoutError("gw_to", "timeout").http_status == 504
    for smuggled in ("/v1/%2e%2e/admin", "/v1/orders%2fsecret", "/v1/%252e%252e"):
        with pytest.raises(ValidationError):
            classify_connector_operation(
                connector_kind="http", rules=rules, method="GET", path=smuggled
            )
    assert classify_connector_operation(
        connector_kind=cast("ConnectorKind", "grpc"), rules=rules, method="GET", path="/v1/health"
    ) == ("external_write", True, None)
    # Multi-instance Uuid7IdGenerator keeps strict monotonicity across concurrent threads.
    import concurrent.futures

    def _gen_batch(_: int) -> list[str]:
        g = Uuid7IdGenerator()
        return [g.new_id("task") for _ in range(500)]

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        batches = list(pool.map(_gen_batch, range(4)))
    for batch in batches:
        assert batch == sorted(batch)
        assert len(set(batch)) == len(batch)
    sys_gen = Uuid7IdGenerator()
    a, b = sys_gen.new_id("task"), sys_gen.new_id("task")
    assert a.startswith("tsk_")
    assert _UUID7_RE.fullmatch(a[4:])
    assert b.startswith("tsk_")
    assert _UUID7_RE.fullmatch(b[4:])
    assert a < b


def test_commons_quota_policy_and_p1_reservation() -> None:
    from sourdough.domain.policy import (
        evaluate_commons_quota,
        parse_rate_limit_policy,
        rate_limit_bucket_key,
    )

    assert parse_rate_limit_policy(None) is None
    assert parse_rate_limit_policy({}) is None
    rl = parse_rate_limit_policy(
        {
            "window_seconds": 60,
            "max_calls_total": 4,
            "per_agent_max_calls": 2,
            "p1_reserved_calls": 1,
        }
    )
    assert rl is not None
    assert rate_limit_bucket_key(125, 60) == "b2"
    assert rate_limit_bucket_key(-10, 60) == "b0"

    # Bounds fail closed.
    for bad in (
        {"window_seconds": 0, "max_calls_total": 4, "per_agent_max_calls": 2},
        {"window_seconds": 60, "max_calls_total": 4, "per_agent_max_calls": 5},
        {
            "window_seconds": 60,
            "max_calls_total": 4,
            "per_agent_max_calls": 2,
            "p1_reserved_calls": 5,
        },
        {"window_seconds": 60, "max_calls_total": 4, "per_agent_max_calls": 2, "extra_key": 1},
    ):
        with pytest.raises(ValidationError):
            parse_rate_limit_policy(bad)

    # Routine P2 allowed while below non-P1 cap (3) and per-agent cap (2).
    assert evaluate_commons_quota(
        priority=2, window_calls=2, agent_window_calls=1, rate_limit=rl
    ).allowed
    # Per-agent fairness cap blocks noisy agent even when global window has room.
    ev_ag = evaluate_commons_quota(priority=2, window_calls=2, agent_window_calls=2, rate_limit=rl)
    assert not ev_ag.allowed
    assert ev_ag.code == "agent_rate_limit_exceeded"
    # P1 emergency band blocks P2/P3 when remaining == p1_reserved_calls, but admits P1!
    ev_res = evaluate_commons_quota(priority=3, window_calls=3, agent_window_calls=1, rate_limit=rl)
    assert not ev_res.allowed
    assert ev_res.code == "commons_reserved_for_p1"
    assert evaluate_commons_quota(
        priority=1, window_calls=3, agent_window_calls=1, rate_limit=rl
    ).allowed
    # Hard total window cap blocks everyone including P1.
    ev_tot = evaluate_commons_quota(priority=1, window_calls=4, agent_window_calls=0, rate_limit=rl)
    assert not ev_tot.allowed
    assert ev_tot.code == "connector_rate_limit_exceeded"
    # Emergency-only connector (p1_reserved_calls == max_calls_total) blocks P2 at 0 calls.
    p1_only = parse_rate_limit_policy(
        {
            "window_seconds": 60,
            "max_calls_total": 2,
            "per_agent_max_calls": 2,
            "p1_reserved_calls": 2,
        }
    )
    assert p1_only is not None
    assert (
        evaluate_commons_quota(
            priority=2, window_calls=0, agent_window_calls=0, rate_limit=p1_only
        ).code
        == "commons_reserved_for_p1"
    )
    assert evaluate_commons_quota(
        priority=1, window_calls=0, agent_window_calls=0, rate_limit=p1_only
    ).allowed
    with pytest.raises(ValidationError):
        evaluate_commons_quota(priority=4, window_calls=0, agent_window_calls=0, rate_limit=rl)
    with pytest.raises(ValidationError):
        evaluate_commons_quota(priority=2, window_calls=-1, agent_window_calls=0, rate_limit=rl)
