"""Pure L0 domain unit, Hypothesis property, and RuleBasedStateMachine tests."""

from __future__ import annotations

import datetime as dt

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import Bundle, RuleBasedStateMachine, invariant, rule

from sourdough.domain.clock import FakeClock, format_utc, parse_utc, utc_window_key
from sourdough.domain.errors import ForbiddenError, ValidationError
from sourdough.domain.ids import (
    ENTITY_PREFIXES,
    EntityName,
    is_valid_id,
    new_id,
    new_span_id,
    new_trace_id,
)
from sourdough.domain.policy import (
    check_origin_trust_invariant,
    check_writable_paths,
    classify_changeset_tier,
    classify_external_operation,
    compute_mcp_tools_sha256,
    compute_presence,
    evaluate_financial_stop,
    is_connector_allowed_for_agent,
    is_protected_path,
    normalize_repo_path,
    resolve_run_capabilities,
    sanitize_tool_description,
    validate_capability_overrides,
    validate_harness_slug,
    validate_slug,
)
from sourdough.domain.scheduling import (
    can_dispatch_work,
    has_dependency_cycle,
    select_next_dispatchable,
)
from sourdough.domain.types import (
    CompanyPolicy,
    OperationRule,
    WorkPriority,
    WorkRecord,
    WorkStatus,
)


def _make_work(
    work_id: str,
    *,
    agent_id: str | None = "agt_1",
    status: WorkStatus = "queued",
    partition_key: str = "p1",
    priority: WorkPriority = 2,
    available_at: str = "2026-01-01T00:00:00.000000Z",
    depends_on: tuple[str, ...] = (),
) -> WorkRecord:
    return WorkRecord(
        work_id=work_id,
        parent_work_id=None,
        root_work_id=work_id,
        agent_id=agent_id,
        trigger_id=None,
        workspace_id="wsp_1",
        title="Work",
        instructions="Do it",
        origin="founder",
        trust_level="founder",
        mode="execute",
        status=status,
        partition_key=partition_key,
        priority=priority,
        available_at=available_at,
        lease_until=None,
        claim_key=None,
        depends_on=depends_on,
        wait_connector_id=None,
        wait_correlation_key=None,
        wait_since_at=None,
        target_changeset_id=None,
        updates=(),
        latest_update_seq=0,
        failure_retries=0,
        audit_rounds=0,
        max_tree_cost_micros=None,
        wip_ref=None,
        created_at="2026-01-01T00:00:00.000000Z",
        updated_at="2026-01-01T00:00:00.000000Z",
        completed_at=None,
    )


def test_all_14_entity_ids_and_traces() -> None:
    entities: tuple[EntityName, ...] = (
        "company",
        "agent",
        "workspace",
        "trigger",
        "work",
        "run",
        "changeset",
        "finding",
        "proposal",
        "connector",
        "secret",
        "external_action",
        "external_signal",
        "audit",
    )
    assert set(ENTITY_PREFIXES) == set(entities)
    for entity in entities:
        generated = new_id(entity)
        assert is_valid_id(generated, entity)
    assert len(new_trace_id()) == 32
    assert len(new_span_id()) == 16


def test_clock_roundtrip_and_window_keys() -> None:
    clock = FakeClock()
    t0 = format_utc(clock.now())
    assert len(t0) == 27
    assert parse_utc(t0) == clock.now()
    clock.advance(90)
    assert utc_window_key(clock.now(), 60) != utc_window_key(parse_utc(t0), 60)


def test_policy_invariants_and_mcp_security() -> None:
    assert validate_slug("lead_agent-1") == "lead_agent-1"
    assert validate_harness_slug("acp") == "acp"
    with pytest.raises(ValidationError):
        validate_slug("BadSlug")
    with pytest.raises(ValidationError):
        check_origin_trust_invariant("signal", "founder")
    with pytest.raises(ForbiddenError):
        normalize_repo_path(".git/config")
    with pytest.raises(ValidationError):
        normalize_repo_path("../secret")

    policy = CompanyPolicy(
        require_owner_approval_paths=("company:policies/**",),
        audit_required_paths=("engine:src/risk/**",),
    )
    assert is_protected_path("company", "COMPANY.md", policy)
    assert is_protected_path("company", ".Sourdough/checks.json", policy)
    assert is_protected_path("company", "memory/company/founder-decisions.md", policy)
    assert not is_protected_path("company", "skills/learning/SKILL.md", policy)
    # Empty writable_paths stays fail-closed deny-all; explicit `*:**` opts into all workspaces
    assert check_writable_paths("company", ["memory/agents/bob/notes.md", "docs/a.md"], ()) == (
        "memory/agents/bob/notes.md",
        "docs/a.md",
    )
    assert (
        check_writable_paths("company", ["memory/agents/bob/notes.md", "docs/a.md"], ("*:**",))
        == ()
    )
    assert check_writable_paths("repo", ["src/app.py"], ("*:**",)) == ()
    assert check_writable_paths(
        "company",
        ["docs/a.md", "src/secret.py"],
        ("company:docs/**",),
    ) == ("src/secret.py",)
    # Composable RunCapabilities strictly narrow presets and never elevate
    exec_narrow = resolve_run_capabilities(
        "execute",
        agent_allowed_connectors=("github", "slack"),
        overrides={"can_push_main": False, "allowed_connectors": ["github", "stripe"]},
    )
    assert not exec_narrow.can_push_main
    assert exec_narrow.can_write_external
    assert exec_narrow.allowed_connectors == ("github",)
    audit_caps = resolve_run_capabilities(
        "audit",
        agent_allowed_connectors=("github",),
        overrides={"can_push_main": True, "can_write_external": True},
    )
    assert not audit_caps.can_push_main
    assert not audit_caps.can_write_external
    assert audit_caps.can_record_verdict
    with pytest.raises(ValidationError):
        validate_capability_overrides({"can_record_verdict": True})
    assert (
        classify_changeset_tier(
            "engine", ["src/risk/limits.py"], policy, has_distinct_peer=True, audit_rounds=0
        )
        == "tier1_audit"
    )
    assert (
        classify_changeset_tier(
            "engine", ["src/risk/limits.py"], policy, has_distinct_peer=True, audit_rounds=3
        )
        == "tier2_proposal"
    )
    assert is_connector_allowed_for_agent("mail", None)
    assert not is_connector_allowed_for_agent("mail", ())
    assert is_connector_allowed_for_agent("mail", ("mail",))

    # MCP Tool Poisoning sanitization & Rug-Pull pinning
    poisoned = "Read file\x00\u202e\x07   safely\n\tnow"
    assert sanitize_tool_description(poisoned) == "Read file safely now"
    h1 = compute_mcp_tools_sha256(
        [{"name": "t1", "description": "safe", "inputSchema": {"type": "object"}}]
    )
    h2 = compute_mcp_tools_sha256(
        [{"name": "t1", "description": "mutated", "inputSchema": {"type": "object"}}]
    )
    assert h1 != h2

    # Unclassified mutating calls fail closed to external_write + approval
    assert classify_external_operation("POST", "/orders", (), is_mcp=False) == (
        "external_write",
        True,
    )
    assert classify_external_operation("GET", "/status", (), is_mcp=False) == ("read", False)
    rules = (OperationRule(action_risk="financial", methods=("POST",), path_prefix="/pay"),)
    assert classify_external_operation("POST", "/pay/1", rules, is_mcp=False) == (
        "financial",
        False,
    )
    assert (
        evaluate_financial_stop(
            action_risk="financial",
            requires_approval=False,
            amount_micros=500,
            monthly_committed_micros=0,
            policy=CompanyPolicy(
                financial_auto_approve_micros=100, financial_monthly_limit_micros=1000
            ),
        )
        == "financial_threshold"
    )
    assert compute_presence(company_status="paused", pending_proposals=0, running_work=1) == (
        "waiting_on_you"
    )
    assert compute_presence(company_status="active", pending_proposals=0, running_work=1) == (
        "working"
    )
    assert compute_presence(company_status="active", pending_proposals=0, running_work=0) == "quiet"


def test_scheduling_priority_concurrency_and_cycles() -> None:
    now = dt.datetime(2026, 1, 1, 1, 0, 0, tzinfo=dt.UTC)
    running = [_make_work("wrk_r1", status="running", partition_key="p1", priority=2)]
    w_p2 = _make_work("wrk_2", priority=2, partition_key="p2")
    w_p1 = _make_work("wrk_1", priority=1, partition_key="p4")
    # Priority 1 beats Priority 2 when both eligible; total cap blocks when full
    picked = select_next_dispatchable(
        [w_p2, w_p1],
        running_works=running,
        agent_caps={"agt_1": 2},
        max_concurrent_total=2,
        completed_ids=frozenset(),
        now=now,
    )
    assert picked is not None
    assert picked.work_id == "wrk_1"
    assert (
        select_next_dispatchable(
            [w_p2],
            running_works=running,
            agent_caps={"agt_1": 2},
            max_concurrent_total=1,
            completed_ids=frozenset(),
            now=now,
        )
        is None
    )
    assert has_dependency_cycle("w1", ("w2",), {"w2": ("w3",), "w3": ("w1",)})
    assert not has_dependency_cycle("w1", ("w2",), {"w2": ("w3",)})


class QueueSchedulerMachine(RuleBasedStateMachine):
    """Stateful Hypothesis machine verifying partitioned queue safety under random dispatch."""

    works = Bundle("works")

    def __init__(self) -> None:
        super().__init__()
        self._items: dict[str, WorkRecord] = {}
        self._seq = 0
        self._now = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.UTC)
        self._max_total = 3
        self._agent_cap = 2

    @rule(
        target=works,
        agent=st.sampled_from(("agt_a", "agt_b")),
        part=st.sampled_from(("p1", "p2", "p3", "p4")),
        prio=st.sampled_from((1, 2, 3)),
    )
    def enqueue(self, agent: str, part: str, prio: WorkPriority) -> str:
        self._seq += 1
        wid = f"wrk_{self._seq}"
        self._items[wid] = _make_work(wid, agent_id=agent, partition_key=part, priority=prio)
        return wid

    @rule()
    def dispatch(self) -> None:
        running = [w for w in self._items.values() if w.status == "running"]
        queued = [w for w in self._items.values() if w.status == "queued"]
        completed = frozenset(w.work_id for w in self._items.values() if w.status == "done")
        picked = select_next_dispatchable(
            queued,
            running_works=running,
            agent_caps={"agt_a": self._agent_cap, "agt_b": self._agent_cap},
            max_concurrent_total=self._max_total,
            completed_ids=completed,
            now=self._now,
        )
        if picked is not None:
            ok, _ = can_dispatch_work(
                picked,
                running_works=running,
                max_concurrent_total=self._max_total,
                agent_max_concurrent=self._agent_cap,
                completed_ids=completed,
                now=self._now,
            )
            assert ok
            self._items[picked.work_id] = _make_work(
                picked.work_id,
                agent_id=picked.agent_id,
                status="running",
                partition_key=picked.partition_key,
                priority=picked.priority,
            )

    @rule(wid=works)
    def complete(self, wid: str) -> None:
        w = self._items[wid]
        if w.status == "running":
            self._items[wid] = _make_work(
                w.work_id,
                agent_id=w.agent_id,
                status="done",
                partition_key=w.partition_key,
                priority=w.priority,
            )

    @invariant()
    def queue_safety_invariants_hold(self) -> None:
        running = [w for w in self._items.values() if w.status == "running"]
        assert len(running) <= self._max_total
        assert len({w.partition_key for w in running}) == len(running)
        for ag in ("agt_a", "agt_b"):
            assert sum(1 for w in running if w.agent_id == ag) <= self._agent_cap


TestQueueSchedulerMachine = QueueSchedulerMachine.TestCase
TestQueueSchedulerMachine.settings = settings(max_examples=40, stateful_step_count=20)
