-- Authoritative 15-table STRICT SQLite 3.45+ WAL schema for Sourdough Sovereign Node.
-- Schema version: PRAGMA user_version = 1.

-- =============================================================================
-- 1. Organization, Work & Workspaces (8 Tables)
-- =============================================================================

CREATE TABLE IF NOT EXISTS company (
    company_id TEXT PRIMARY KEY,
    singleton_slot INTEGER NOT NULL UNIQUE CHECK (singleton_slot = 1),
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    status TEXT NOT NULL CHECK (status IN ('active', 'paused')),
    pause_reason TEXT,
    policy_json TEXT NOT NULL,
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (updated_at GLOB '????-??-??T??:??:??.??????Z')
) STRICT;

CREATE TABLE IF NOT EXISTS agents (
    agent_id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    mandate TEXT NOT NULL,
    harness TEXT NOT NULL CHECK (length(trim(harness)) > 0),
    harness_options_json TEXT NOT NULL DEFAULT '{}',
    model TEXT NOT NULL CHECK (length(trim(model)) > 0),
    writable_paths_json TEXT NOT NULL DEFAULT '[]',
    allowed_connectors_json TEXT,
    daily_budget_micros INTEGER NOT NULL CHECK (daily_budget_micros >= 0),
    max_concurrent_runs INTEGER NOT NULL CHECK (max_concurrent_runs >= 1),
    status TEXT NOT NULL CHECK (status IN ('active', 'paused', 'retired')),
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (updated_at GLOB '????-??-??T??:??:??.??????Z')
) STRICT;

CREATE TABLE IF NOT EXISTS workspaces (
    workspace_id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('company', 'attached_git')),
    root_path TEXT NOT NULL CHECK (length(trim(root_path)) > 0),
    default_branch TEXT NOT NULL DEFAULT 'main',
    check_policy_json TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (updated_at GLOB '????-??-??T??:??:??.??????Z')
) STRICT;

CREATE TABLE IF NOT EXISTS triggers (
    trigger_id TEXT PRIMARY KEY,
    agent_id TEXT REFERENCES agents(agent_id),
    kind TEXT NOT NULL CHECK (kind IN ('cron', 'timer', 'signal')),
    schedule_expr TEXT,
    connector_id TEXT REFERENCES connectors(connector_id),
    signal_filter_json TEXT,
    precheck_cmd_json TEXT,
    work_template_json TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    next_fire_at TEXT CHECK (next_fire_at IS NULL OR next_fire_at GLOB '????-??-??T??:??:??.??????Z'),
    last_fired_at TEXT CHECK (last_fired_at IS NULL OR last_fired_at GLOB '????-??-??T??:??:??.??????Z'),
    consecutive_failures INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (updated_at GLOB '????-??-??T??:??:??.??????Z')
) STRICT;

CREATE TABLE IF NOT EXISTS work (
    work_id TEXT PRIMARY KEY,
    parent_work_id TEXT REFERENCES work(work_id),
    root_work_id TEXT NOT NULL,
    agent_id TEXT REFERENCES agents(agent_id),
    trigger_id TEXT REFERENCES triggers(trigger_id),
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    instructions TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('founder', 'agent', 'peer', 'trigger', 'signal')),
    trust_level TEXT NOT NULL CHECK (
        trust_level IN ('founder', 'system', 'internal_peer', 'untrusted_external')
    ),
    mode TEXT NOT NULL CHECK (mode IN ('execute', 'audit', 'isolated_research')),
    status TEXT NOT NULL CHECK (
        status IN (
            'open', 'queued', 'running', 'waiting', 'blocked',
            'done', 'no_op', 'failed', 'cancelled'
        )
    ),
    partition_key TEXT NOT NULL CHECK (length(trim(partition_key)) > 0),
    priority INTEGER NOT NULL DEFAULT 2 CHECK (priority IN (1, 2, 3)),
    available_at TEXT NOT NULL CHECK (available_at GLOB '????-??-??T??:??:??.??????Z'),
    lease_until TEXT CHECK (lease_until IS NULL OR lease_until GLOB '????-??-??T??:??:??.??????Z'),
    claim_key TEXT,
    owned_paths_json TEXT NOT NULL DEFAULT '[]',
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    wait_connector_id TEXT REFERENCES connectors(connector_id),
    wait_correlation_key TEXT,
    wait_since_at TEXT CHECK (wait_since_at IS NULL OR wait_since_at GLOB '????-??-??T??:??:??.??????Z'),
    target_changeset_id TEXT,
    updates_json TEXT NOT NULL DEFAULT '[]',
    latest_update_seq INTEGER NOT NULL DEFAULT 0 CHECK (latest_update_seq >= 0),
    failure_retries INTEGER NOT NULL DEFAULT 0 CHECK (failure_retries >= 0),
    audit_rounds INTEGER NOT NULL DEFAULT 0 CHECK (audit_rounds >= 0),
    max_tree_cost_micros INTEGER CHECK (max_tree_cost_micros IS NULL OR max_tree_cost_micros >= 0),
    wip_ref TEXT,
    company_wip_ref TEXT,
    capabilities_json TEXT,
    harness_session_id TEXT,
    harness_session_harness TEXT,
    harness_session_agent_id TEXT,
    harness_session_update_seq INTEGER NOT NULL DEFAULT 0 CHECK (harness_session_update_seq >= 0),
    sandbox_base_sha TEXT,
    sandbox_company_base_sha TEXT,
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (updated_at GLOB '????-??-??T??:??:??.??????Z'),
    completed_at TEXT CHECK (completed_at IS NULL OR completed_at GLOB '????-??-??T??:??:??.??????Z'),
    CHECK (
        (origin = 'signal' AND trust_level = 'untrusted_external')
        OR (origin != 'signal' AND trust_level != 'untrusted_external')
    ),
    CHECK (
        (status = 'open' AND agent_id IS NULL)
        OR status = 'cancelled'
        OR (status NOT IN ('open', 'cancelled') AND agent_id IS NOT NULL)
    )
) STRICT;

CREATE UNIQUE INDEX IF NOT EXISTS idx_work_running_partition
    ON work(partition_key) WHERE status = 'running';

CREATE UNIQUE INDEX IF NOT EXISTS idx_work_active_claim_key
    ON work(claim_key)
    WHERE claim_key IS NOT NULL AND status IN ('open', 'queued', 'running', 'waiting', 'blocked');

CREATE INDEX IF NOT EXISTS idx_work_dispatch
    ON work(status, priority, available_at);

CREATE INDEX IF NOT EXISTS idx_work_wait_signal
    ON work(wait_connector_id, wait_correlation_key) WHERE status = 'waiting';

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    work_id TEXT NOT NULL REFERENCES work(work_id),
    agent_id TEXT NOT NULL REFERENCES agents(agent_id),
    harness TEXT NOT NULL,
    model TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('execute', 'audit', 'isolated_research')),
    status TEXT NOT NULL CHECK (
        status IN ('running', 'completed', 'failed', 'cancelled', 'interrupted')
    ),
    sandbox_id TEXT,
    trace_id TEXT NOT NULL,
    submit_attempts INTEGER NOT NULL DEFAULT 0 CHECK (submit_attempts >= 0),
    started_at TEXT NOT NULL CHECK (started_at GLOB '????-??-??T??:??:??.??????Z'),
    finished_at TEXT CHECK (finished_at IS NULL OR finished_at GLOB '????-??-??T??:??:??.??????Z'),
    input_tokens INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    cached_input_tokens INTEGER NOT NULL DEFAULT 0 CHECK (cached_input_tokens >= 0),
    output_tokens INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    cost_micros INTEGER CHECK (cost_micros IS NULL OR cost_micros >= 0),
    cost_basis TEXT NOT NULL CHECK (
        cost_basis IN (
            'exact_proxy', 'partial_proxy', 'harness_reported',
            'unpriced_tokens', 'unknown_killed'
        )
    ),
    exit_code INTEGER,
    log_path TEXT,
    summary TEXT
) STRICT;

CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_one_running_per_work
    ON runs(work_id) WHERE status = 'running';

CREATE INDEX IF NOT EXISTS idx_runs_work
    ON runs(work_id, started_at);

CREATE TABLE IF NOT EXISTS changesets (
    changeset_id TEXT PRIMARY KEY,
    work_id TEXT NOT NULL REFERENCES work(work_id),
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
    agent_id TEXT NOT NULL REFERENCES agents(agent_id),
    base_sha TEXT NOT NULL,
    checked_sha TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('pending_audit', 'pending_proposal', 'merging', 'merged', 'rejected', 'reverted')
    ),
    pending_merge_id TEXT,
    merge_sha TEXT,
    reverted_sha TEXT,
    undone_at TEXT CHECK (undone_at IS NULL OR undone_at GLOB '????-??-??T??:??:??.??????Z'),
    check_receipt_json TEXT,
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (updated_at GLOB '????-??-??T??:??:??.??????Z')
) STRICT;

CREATE INDEX IF NOT EXISTS idx_changesets_work
    ON changesets(work_id, created_at);

CREATE TABLE IF NOT EXISTS findings (
    finding_id TEXT PRIMARY KEY,
    work_id TEXT REFERENCES work(work_id),
    run_id TEXT REFERENCES runs(run_id),
    agent_id TEXT REFERENCES agents(agent_id),
    audited_changeset_id TEXT REFERENCES changesets(changeset_id),
    supersedes_finding_id TEXT REFERENCES findings(finding_id),
    dedup_key TEXT,
    severity TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'critical')),
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    summary TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    outcome TEXT CHECK (outcome IS NULL OR outcome IN ('approved', 'changes_requested')),
    status TEXT NOT NULL CHECK (status IN ('open', 'acknowledged', 'dismissed')),
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (updated_at GLOB '????-??-??T??:??:??.??????Z')
) STRICT;

CREATE UNIQUE INDEX IF NOT EXISTS idx_findings_open_dedup
    ON findings(dedup_key) WHERE status = 'open' AND dedup_key IS NOT NULL;

-- =============================================================================
-- 2. External World, Governance & Audit (7 Tables)
-- =============================================================================

CREATE TABLE IF NOT EXISTS secrets (
    secret_id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    scope TEXT NOT NULL CHECK (scope IN ('connector', 'llm_provider')),
    version INTEGER NOT NULL CHECK (version >= 1),
    status TEXT NOT NULL CHECK (status IN ('active', 'revoked')),
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??.??????Z'),
    rotated_at TEXT CHECK (rotated_at IS NULL OR rotated_at GLOB '????-??-??T??:??:??.??????Z'),
    revoked_at TEXT CHECK (revoked_at IS NULL OR revoked_at GLOB '????-??-??T??:??:??.??????Z')
) STRICT;

CREATE TABLE IF NOT EXISTS connectors (
    connector_id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('http', 'mcp')),
    base_url TEXT NOT NULL CHECK (length(trim(base_url)) > 0),
    allowed_hosts_json TEXT NOT NULL DEFAULT '[]',
    allowed_methods_json TEXT NOT NULL DEFAULT '[]',
    allowed_paths_json TEXT NOT NULL DEFAULT '[]',
    allowed_tools_json TEXT NOT NULL DEFAULT '[]',
    pinned_tools_sha256 TEXT,
    operation_rules_json TEXT NOT NULL DEFAULT '[]',
    reconcile_rules_json TEXT NOT NULL DEFAULT '[]',
    rate_limit_policy_json TEXT,
    secret_id TEXT REFERENCES secrets(secret_id),
    webhook_secret_id TEXT REFERENCES secrets(secret_id),
    auth_injection_json TEXT,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (updated_at GLOB '????-??-??T??:??:??.??????Z')
) STRICT;

CREATE TABLE IF NOT EXISTS external_actions (
    external_action_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    work_id TEXT NOT NULL REFERENCES work(work_id),
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    agent_id TEXT NOT NULL REFERENCES agents(agent_id),
    connector_id TEXT NOT NULL REFERENCES connectors(connector_id),
    action_risk TEXT NOT NULL CHECK (action_risk IN ('read', 'external_write', 'financial')),
    amount_micros INTEGER CHECK (amount_micros IS NULL OR amount_micros >= 0),
    budget_window_key TEXT,
    budget_reserved INTEGER NOT NULL DEFAULT 0 CHECK (budget_reserved IN (0, 1)),
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    request_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('held', 'executing', 'succeeded', 'failed', 'unknown', 'reconciled', 'cancelled')
    ),
    reconcile_probe_status TEXT NOT NULL DEFAULT 'none' CHECK (
        reconcile_probe_status IN ('none', 'matched_committed', 'matched_failed', 'inconclusive')
    ),
    response_status INTEGER,
    response_summary_json TEXT,
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??.??????Z'),
    updated_at TEXT NOT NULL CHECK (updated_at GLOB '????-??-??T??:??:??.??????Z'),
    CHECK (action_risk != 'read' OR status != 'unknown'),
    CHECK (action_risk != 'financial' OR (amount_micros IS NOT NULL AND amount_micros >= 0))
) STRICT;

CREATE INDEX IF NOT EXISTS idx_external_actions_work
    ON external_actions(work_id, connector_id, status);

CREATE TABLE IF NOT EXISTS proposals (
    proposal_id TEXT PRIMARY KEY,
    work_id TEXT REFERENCES work(work_id),
    run_id TEXT REFERENCES runs(run_id),
    agent_id TEXT REFERENCES agents(agent_id),
    changeset_id TEXT REFERENCES changesets(changeset_id),
    external_action_id TEXT REFERENCES external_actions(external_action_id),
    dedup_key TEXT,
    stop_kind TEXT NOT NULL CHECK (
        stop_kind IN (
            'financial_threshold', 'authority_expansion',
            'irreversible_external', 'unresolvable_deadlock'
        )
    ),
    action_kind TEXT NOT NULL CHECK (
        action_kind IN ('gated_changeset', 'external_action', 'decision')
    ),
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    summary TEXT NOT NULL,
    base_main_sha TEXT,
    payload_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('pending', 'approved', 'steered', 'rejected', 'reconciled', 'superseded')
    ),
    resolution_note TEXT,
    fulfillment_status TEXT NOT NULL DEFAULT 'none' CHECK (
        fulfillment_status IN ('none', 'pending', 'completed', 'failed')
    ),
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??.??????Z'),
    resolved_at TEXT CHECK (resolved_at IS NULL OR resolved_at GLOB '????-??-??T??:??:??.??????Z')
) STRICT;

CREATE UNIQUE INDEX IF NOT EXISTS idx_proposals_pending_changeset
    ON proposals(changeset_id) WHERE status = 'pending' AND changeset_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_proposals_pending_action
    ON proposals(external_action_id) WHERE status = 'pending' AND external_action_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_proposals_pending_dedup
    ON proposals(dedup_key) WHERE status = 'pending' AND dedup_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS external_signals (
    external_signal_id TEXT PRIMARY KEY,
    connector_id TEXT NOT NULL REFERENCES connectors(connector_id),
    external_event_id TEXT NOT NULL,
    correlation_key TEXT,
    occurred_at TEXT NOT NULL CHECK (occurred_at GLOB '????-??-??T??:??:??.??????Z'),
    received_at TEXT NOT NULL CHECK (received_at GLOB '????-??-??T??:??:??.??????Z'),
    payload_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    routed_work_id TEXT REFERENCES work(work_id),
    UNIQUE (connector_id, external_event_id)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_external_signals_corr
    ON external_signals(connector_id, correlation_key, received_at);

CREATE TABLE IF NOT EXISTS budget_windows (
    window_kind TEXT NOT NULL CHECK (
        window_kind IN (
            'company_daily', 'company_monthly', 'agent_daily', 'audit_daily',
            'connector_window', 'connector_agent_window', 'peer_post_window'
        )
    ),
    scope_ref TEXT NOT NULL,
    window_key TEXT NOT NULL,
    spent_micros INTEGER NOT NULL DEFAULT 0 CHECK (spent_micros >= 0),
    financial_committed_micros INTEGER NOT NULL DEFAULT 0 CHECK (financial_committed_micros >= 0),
    call_count INTEGER NOT NULL DEFAULT 0 CHECK (call_count >= 0),
    updated_at TEXT NOT NULL CHECK (updated_at GLOB '????-??-??T??:??:??.??????Z'),
    PRIMARY KEY (window_kind, scope_ref, window_key)
) STRICT;

CREATE TABLE IF NOT EXISTS audit_log (
    audit_id TEXT PRIMARY KEY,
    occurred_at TEXT NOT NULL CHECK (occurred_at GLOB '????-??-??T??:??:??.??????Z'),
    trace_id TEXT,
    span_id TEXT,
    actor_type TEXT NOT NULL CHECK (actor_type IN ('founder', 'agent', 'system')),
    actor_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}'
) STRICT;

CREATE INDEX IF NOT EXISTS idx_audit_log_occurred
    ON audit_log(occurred_at DESC);

CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_update
BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_delete
BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only');
END;
