-- Sourdough Sovereign Node SQLite 3.45+ WAL Schema (12 STRICT Tables, Strictly Acyclic FKs)

CREATE TABLE IF NOT EXISTS company (
    company_id TEXT PRIMARY KEY,
    singleton_slot INTEGER NOT NULL UNIQUE CHECK (singleton_slot = 1),
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    status TEXT NOT NULL CHECK (status IN ('active', 'paused')),
    pause_reason TEXT,
    policy_json TEXT NOT NULL CHECK (json_valid(policy_json)),
    created_at TEXT NOT NULL CHECK (created_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    updated_at TEXT NOT NULL CHECK (updated_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z')
) STRICT;

CREATE TABLE IF NOT EXISTS agents (
    agent_id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE CHECK (length(trim(slug)) > 0),
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    role_summary TEXT NOT NULL DEFAULT '',
    harness TEXT NOT NULL CHECK (harness IN ('codex', 'claude', 'gemini', 'scripted')),
    model TEXT NOT NULL CHECK (length(trim(model)) > 0),
    writable_path_globs_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(writable_path_globs_json)),
    allowed_connectors_json TEXT DEFAULT NULL CHECK (allowed_connectors_json IS NULL OR (json_valid(allowed_connectors_json) AND json_type(allowed_connectors_json) = 'array')),
    daily_budget_micros INTEGER NOT NULL CHECK (daily_budget_micros >= 0),
    status TEXT NOT NULL CHECK (status IN ('active', 'paused', 'retired')),
    created_at TEXT NOT NULL CHECK (created_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    updated_at TEXT NOT NULL CHECK (updated_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z')
) STRICT;

CREATE TABLE IF NOT EXISTS triggers (
    trigger_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(agent_id),
    kind TEXT NOT NULL CHECK (kind IN ('cron', 'timer')),
    schedule_expr TEXT NOT NULL CHECK (length(trim(schedule_expr)) > 0),
    precheck_cmd_json TEXT CHECK (precheck_cmd_json IS NULL OR json_valid(precheck_cmd_json)),
    task_template_json TEXT NOT NULL CHECK (json_valid(task_template_json)),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    next_fire_at TEXT CHECK (next_fire_at IS NULL OR next_fire_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    last_fired_at TEXT CHECK (last_fired_at IS NULL OR last_fired_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    consecutive_failures INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
    created_at TEXT NOT NULL CHECK (created_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    updated_at TEXT NOT NULL CHECK (updated_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z')
) STRICT;

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    parent_task_id TEXT REFERENCES tasks(task_id),
    agent_id TEXT NOT NULL REFERENCES agents(agent_id),
    trigger_id TEXT REFERENCES triggers(trigger_id),
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    instructions TEXT NOT NULL,
    claim_key TEXT DEFAULT NULL CHECK (claim_key IS NULL OR (length(trim(claim_key)) > 0 AND length(claim_key) <= 128)),
    owned_paths_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(owned_paths_json) AND json_type(owned_paths_json) = 'array'),
    updates_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(updates_json)),
    latest_update_seq INTEGER NOT NULL DEFAULT 0 CHECK (latest_update_seq >= 0),
    mode TEXT NOT NULL CHECK (mode IN ('standard', 'review', 'blind_research')),
    priority INTEGER NOT NULL CHECK (priority IN (1, 2, 3)),
    depth INTEGER NOT NULL DEFAULT 0 CHECK (depth BETWEEN 0 AND 3),
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'waiting_children', 'blocked_proposal', 'done', 'failed', 'cancelled')),
    target_sha TEXT,
    base_sha TEXT,
    head_sha TEXT,
    pending_merge_id TEXT,
    rollback_sha TEXT,
    reverted_sha TEXT,
    undone_at TEXT CHECK (undone_at IS NULL OR undone_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    failure_retries INTEGER NOT NULL DEFAULT 0 CHECK (failure_retries >= 0),
    merge_receipt_json TEXT CHECK (merge_receipt_json IS NULL OR json_valid(merge_receipt_json)),
    created_at TEXT NOT NULL CHECK (created_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    updated_at TEXT NOT NULL CHECK (updated_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    completed_at TEXT CHECK (completed_at IS NULL OR completed_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    CHECK (parent_task_id IS NULL OR parent_task_id != task_id),
    CHECK ((parent_task_id IS NULL AND depth = 0) OR (parent_task_id IS NOT NULL AND depth > 0))
) STRICT;

CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_active_claim_key
    ON tasks(claim_key)
    WHERE claim_key IS NOT NULL
      AND status IN ('queued', 'running', 'waiting_children', 'blocked_proposal');

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    agent_id TEXT NOT NULL REFERENCES agents(agent_id),
    harness TEXT NOT NULL CHECK (harness IN ('codex', 'claude', 'gemini', 'scripted')),
    model TEXT NOT NULL CHECK (length(trim(model)) > 0),
    mode TEXT NOT NULL CHECK (mode IN ('standard', 'review', 'blind_research')),
    status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed', 'cancelled', 'interrupted')),
    sandbox_id TEXT,
    submit_attempts INTEGER NOT NULL DEFAULT 0 CHECK (submit_attempts >= 0),
    started_at TEXT NOT NULL CHECK (started_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    finished_at TEXT CHECK (finished_at IS NULL OR finished_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    input_tokens INTEGER CHECK (input_tokens IS NULL OR input_tokens >= 0),
    cached_input_tokens INTEGER CHECK (cached_input_tokens IS NULL OR cached_input_tokens >= 0),
    output_tokens INTEGER CHECK (output_tokens IS NULL OR output_tokens >= 0),
    cost_micros INTEGER CHECK (cost_micros IS NULL OR cost_micros >= 0),
    cost_basis TEXT NOT NULL CHECK (cost_basis IN ('exact_proxy', 'partial_proxy', 'harness_reported', 'unknown_killed')),
    exit_code INTEGER,
    log_path TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT ''
) STRICT;

CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_one_running_per_task
    ON sessions(task_id) WHERE status = 'running';

CREATE TABLE IF NOT EXISTS findings (
    finding_id TEXT PRIMARY KEY,
    task_id TEXT REFERENCES tasks(task_id),
    session_id TEXT REFERENCES sessions(session_id),
    agent_id TEXT REFERENCES agents(agent_id),
    supersedes_finding_id TEXT DEFAULT NULL REFERENCES findings(finding_id),
    dedup_key TEXT,
    severity TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'critical')),
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    summary TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(evidence_json)),
    status TEXT NOT NULL CHECK (status IN ('open', 'acknowledged', 'dismissed')),
    created_at TEXT NOT NULL CHECK (created_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    updated_at TEXT NOT NULL CHECK (updated_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    CHECK (supersedes_finding_id IS NULL OR supersedes_finding_id != finding_id)
) STRICT;

CREATE UNIQUE INDEX IF NOT EXISTS idx_findings_open_dedup
    ON findings(dedup_key) WHERE status = 'open' AND dedup_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS secrets (
    secret_id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE CHECK (length(trim(slug)) > 0),
    scope TEXT NOT NULL CHECK (scope IN ('connector', 'llm_provider')),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    status TEXT NOT NULL CHECK (status IN ('active', 'revoked')),
    created_at TEXT NOT NULL CHECK (created_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    rotated_at TEXT CHECK (rotated_at IS NULL OR rotated_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    revoked_at TEXT CHECK (revoked_at IS NULL OR revoked_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z')
) STRICT;

CREATE TABLE IF NOT EXISTS connectors (
    connector_id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE CHECK (length(trim(slug)) > 0),
    kind TEXT NOT NULL CHECK (kind IN ('http', 'mcp')),
    base_url TEXT NOT NULL CHECK (length(trim(base_url)) > 0),
    allowed_hosts_json TEXT NOT NULL CHECK (json_valid(allowed_hosts_json)),
    allowed_methods_json TEXT NOT NULL CHECK (json_valid(allowed_methods_json)),
    allowed_paths_json TEXT NOT NULL CHECK (json_valid(allowed_paths_json)),
    allowed_tools_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(allowed_tools_json)),
    operation_rules_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(operation_rules_json)),
    rate_limit_policy_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(rate_limit_policy_json)),
    secret_id TEXT REFERENCES secrets(secret_id),
    auth_injection_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(auth_injection_json)),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    created_at TEXT NOT NULL CHECK (created_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    updated_at TEXT NOT NULL CHECK (updated_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z')
) STRICT;

CREATE TABLE IF NOT EXISTS external_actions (
    external_action_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    agent_id TEXT NOT NULL REFERENCES agents(agent_id),
    connector_id TEXT NOT NULL REFERENCES connectors(connector_id),
    action_risk TEXT NOT NULL CHECK (action_risk IN ('read', 'external_write', 'financial')),
    amount_micros INTEGER CHECK (amount_micros IS NULL OR amount_micros >= 0),
    budget_window_key TEXT CHECK (budget_window_key IS NULL OR budget_window_key GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]'),
    budget_reserved INTEGER NOT NULL DEFAULT 0 CHECK (budget_reserved IN (0, 1)),
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    request_json TEXT NOT NULL CHECK (json_valid(request_json)),
    status TEXT NOT NULL CHECK (status IN ('held', 'executing', 'succeeded', 'failed', 'unknown', 'reconciled', 'cancelled')),
    response_status INTEGER,
    response_summary_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(response_summary_json)),
    created_at TEXT NOT NULL CHECK (created_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    updated_at TEXT NOT NULL CHECK (updated_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    CHECK (action_risk != 'financial' OR (amount_micros IS NOT NULL AND amount_micros >= 0)),
    CHECK (budget_reserved = 0 OR (action_risk = 'financial' AND budget_window_key IS NOT NULL))
) STRICT;

CREATE TABLE IF NOT EXISTS proposals (
    proposal_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    session_id TEXT REFERENCES sessions(session_id),
    agent_id TEXT NOT NULL REFERENCES agents(agent_id),
    external_action_id TEXT REFERENCES external_actions(external_action_id),
    dedup_key TEXT DEFAULT NULL CHECK (dedup_key IS NULL OR (action_kind = 'decision' AND length(trim(dedup_key)) > 0 AND length(dedup_key) <= 128)),
    stop_kind TEXT NOT NULL CHECK (stop_kind IN ('financial_threshold', 'authority_expansion', 'irreversible_external', 'unresolvable_deadlock')),
    action_kind TEXT NOT NULL CHECK (action_kind IN ('gated_merge', 'external_action', 'decision')),
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    summary TEXT NOT NULL,
    base_main_sha TEXT,
    payload_sha256 TEXT NOT NULL CHECK (length(payload_sha256) = 64 AND payload_sha256 NOT GLOB '*[^0-9a-f]*'),
    payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'steered', 'rejected', 'reconciled', 'superseded')),
    resolution_note TEXT NOT NULL DEFAULT '',
    fulfillment_status TEXT NOT NULL DEFAULT 'none' CHECK (fulfillment_status IN ('none', 'pending', 'completed', 'failed')),
    created_at TEXT NOT NULL CHECK (created_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    resolved_at TEXT CHECK (resolved_at IS NULL OR resolved_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    CHECK (action_kind != 'external_action' OR external_action_id IS NOT NULL),
    CHECK ((status = 'pending' AND resolved_at IS NULL) OR (status != 'pending' AND resolved_at IS NOT NULL))
) STRICT;

CREATE UNIQUE INDEX IF NOT EXISTS idx_proposals_pending_external_action
    ON proposals(external_action_id) WHERE status = 'pending' AND external_action_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_proposals_open_dedup
    ON proposals(dedup_key) WHERE status = 'pending' AND dedup_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS budget_windows (
    window_kind TEXT NOT NULL CHECK (window_kind IN ('company_daily', 'company_monthly', 'agent_daily', 'review_daily', 'connector_window', 'connector_agent_window')),
    scope_ref TEXT NOT NULL CHECK (length(trim(scope_ref)) > 0),
    window_key TEXT NOT NULL CHECK (
        (window_kind = 'company_monthly' AND window_key GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]')
        OR (window_kind IN ('company_daily', 'agent_daily', 'review_daily') AND window_key GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]')
        OR (window_kind IN ('connector_window', 'connector_agent_window') AND window_key GLOB 'b[0-9]*' AND length(window_key) >= 2 AND substr(window_key, 2) NOT GLOB '*[^0-9]*')
    ),
    spent_micros INTEGER NOT NULL DEFAULT 0 CHECK (spent_micros >= 0),
    financial_committed_micros INTEGER NOT NULL DEFAULT 0 CHECK (financial_committed_micros >= 0),
    call_count INTEGER NOT NULL DEFAULT 0 CHECK (call_count >= 0),
    updated_at TEXT NOT NULL CHECK (updated_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    PRIMARY KEY (window_kind, scope_ref, window_key)
) STRICT;

CREATE TABLE IF NOT EXISTS audit_log (
    audit_id TEXT PRIMARY KEY,
    occurred_at TEXT NOT NULL CHECK (occurred_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    actor_type TEXT NOT NULL CHECK (actor_type IN ('founder', 'agent', 'system')),
    actor_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(detail_json))
) STRICT;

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

CREATE INDEX IF NOT EXISTS idx_tasks_status_priority ON tasks(status, priority, created_at);
CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_task_id);
CREATE INDEX IF NOT EXISTS idx_sessions_task ON sessions(task_id, started_at);
CREATE INDEX IF NOT EXISTS idx_external_actions_task_connector ON external_actions(task_id, connector_id, status);
CREATE INDEX IF NOT EXISTS idx_proposals_status ON proposals(status, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_occurred ON audit_log(occurred_at);
