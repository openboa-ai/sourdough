-- Canonical Sourdough Core OS schema (16 normalized STRICT SQLite tables).
-- Timer (Follow-up & Schedule) -> Event Bus (Append-Only Log + Stateless Filters) -> Inbox (Single Actor Mailbox with Batching).

-- ============================================================================
-- 1. IDENTITY & POLICY (Part 1: principal, role)
-- ============================================================================

CREATE TABLE principal (
    principal_id         TEXT PRIMARY KEY,
    company_id           TEXT NOT NULL REFERENCES principal(principal_id),
    kind                 TEXT NOT NULL CHECK (kind IN ('company', 'board', 'agent', 'service')),
    display_name         TEXT NOT NULL,
    title                TEXT NOT NULL DEFAULT '',
    manager_id           TEXT REFERENCES principal(principal_id),
    status               TEXT NOT NULL CHECK (status IN ('active', 'retired')) DEFAULT 'active',
    runtime_binding_json TEXT,
    desk_path            TEXT,
    next_fencing_token   INTEGER NOT NULL DEFAULT 1 CHECK (next_fencing_token >= 1),
    last_event_seq       INTEGER NOT NULL DEFAULT 0 CHECK (last_event_seq >= 0),
    metadata_json        TEXT NOT NULL DEFAULT '{}',
    created_at_ns        INTEGER NOT NULL,
    retired_at_ns        INTEGER
) STRICT;

CREATE INDEX idx_principal_company_kind
    ON principal(company_id, kind, status);

CREATE TABLE role (
    role_id              TEXT PRIMARY KEY,
    company_id           TEXT NOT NULL REFERENCES principal(principal_id),
    name                 TEXT NOT NULL,
    action_patterns_json TEXT NOT NULL,
    revision             INTEGER NOT NULL DEFAULT 1,
    created_by           TEXT NOT NULL REFERENCES principal(principal_id),
    created_at_ns        INTEGER NOT NULL,
    UNIQUE (company_id, name)
) STRICT;

-- ============================================================================
-- 5. COMMUNICATION, ASSETS & GOVERNANCE (channel, artifact, message, approval)
-- ============================================================================

CREATE TABLE channel (
    channel_id    TEXT PRIMARY KEY,
    company_id    TEXT NOT NULL REFERENCES principal(principal_id),
    kind          TEXT NOT NULL CHECK (kind IN ('board', 'project', 'direct')),
    name          TEXT NOT NULL,
    visibility    TEXT NOT NULL CHECK (visibility IN ('company', 'members')) DEFAULT 'members',
    members_json  TEXT NOT NULL DEFAULT '[]',
    created_by    TEXT NOT NULL REFERENCES principal(principal_id),
    created_at_ns INTEGER NOT NULL,
    UNIQUE (company_id, name)
) STRICT;

CREATE TABLE artifact (
    artifact_id              TEXT PRIMARY KEY,
    company_id               TEXT NOT NULL REFERENCES principal(principal_id),
    channel_id               TEXT REFERENCES channel(channel_id),
    author_id                TEXT NOT NULL REFERENCES principal(principal_id),
    custodian_id             TEXT NOT NULL REFERENCES principal(principal_id),
    title                    TEXT NOT NULL,
    kind                     TEXT NOT NULL CHECK (kind IN ('document', 'code', 'dataset', 'skill', 'report')),
    revision                 INTEGER NOT NULL DEFAULT 1,
    visibility               TEXT NOT NULL CHECK (visibility IN ('company', 'project', 'board')) DEFAULT 'project',
    content_ref              TEXT NOT NULL,
    content_sha256           TEXT NOT NULL,
    owner_epoch              INTEGER NOT NULL DEFAULT 1,
    published_from_desk_hash TEXT,
    created_at_ns            INTEGER NOT NULL,
    updated_at_ns            INTEGER NOT NULL
) STRICT;

CREATE INDEX idx_artifact_custodian
    ON artifact(company_id, custodian_id, kind);

-- Governance approvals strictly for atomic permission grants and Board decisions.
-- All agent-to-agent collaboration flows exclusively through channel messages.
CREATE TABLE approval (
    approval_id         TEXT PRIMARY KEY,
    company_id          TEXT NOT NULL REFERENCES principal(principal_id),
    approval_kind       TEXT NOT NULL CHECK (approval_kind IN ('permission', 'board_approval')),
    requester_id        TEXT NOT NULL REFERENCES principal(principal_id),
    target_principal_id TEXT REFERENCES principal(principal_id),
    status              TEXT NOT NULL CHECK (status IN ('open', 'approved', 'declined', 'withdrawn', 'cancelled')) DEFAULT 'open',
    revision            INTEGER NOT NULL DEFAULT 1,
    payload_json        TEXT NOT NULL DEFAULT '{}',
    resolution_json     TEXT,
    decided_by          TEXT REFERENCES principal(principal_id),
    created_at_ns       INTEGER NOT NULL,
    updated_at_ns       INTEGER NOT NULL
) STRICT;

CREATE INDEX idx_approval_target
    ON approval(company_id, target_principal_id, status, approval_kind);
CREATE INDEX idx_approval_requester
    ON approval(company_id, requester_id, status);
CREATE INDEX IF NOT EXISTS idx_approval_company_status_updated
    ON approval(company_id, status, updated_at_ns DESC);

-- Single unified message path across board, project, and direct channels.
CREATE TABLE message (
    message_id           TEXT PRIMARY KEY,
    company_id           TEXT NOT NULL REFERENCES principal(principal_id),
    channel_id           TEXT NOT NULL REFERENCES channel(channel_id),
    sender_id            TEXT NOT NULL REFERENCES principal(principal_id),
    reply_to_id          TEXT REFERENCES message(message_id),
    body                 TEXT NOT NULL,
    artifact_id          TEXT REFERENCES artifact(artifact_id),
    created_at_ns        INTEGER NOT NULL
) STRICT;

CREATE INDEX idx_message_channel
    ON message(company_id, channel_id, created_at_ns);

-- ============================================================================
-- 1. IDENTITY & POLICY (Part 2: grant, pause)
-- ============================================================================

CREATE TABLE "grant" (
    grant_id         TEXT PRIMARY KEY,
    company_id       TEXT NOT NULL REFERENCES principal(principal_id),
    principal_id     TEXT NOT NULL REFERENCES principal(principal_id),
    role_id          TEXT REFERENCES role(role_id),
    action_pattern   TEXT,
    resource_pattern TEXT NOT NULL DEFAULT '*',
    granted_by       TEXT NOT NULL REFERENCES principal(principal_id),
    approval_id      TEXT REFERENCES approval(approval_id),
    expires_at_ns    INTEGER,
    revoked_at_ns    INTEGER,
    created_at_ns    INTEGER NOT NULL,
    CHECK ((role_id IS NOT NULL AND action_pattern IS NULL) OR (role_id IS NULL AND action_pattern IS NOT NULL))
) STRICT;

CREATE INDEX idx_grant_active_principal
    ON "grant"(company_id, principal_id, revoked_at_ns, expires_at_ns);

CREATE TABLE pause (
    pause_id       TEXT PRIMARY KEY,
    company_id     TEXT NOT NULL REFERENCES principal(principal_id),
    scope_ref      TEXT NOT NULL DEFAULT 'company:all',
    revision       INTEGER NOT NULL DEFAULT 1,
    cause_category TEXT NOT NULL CHECK (cause_category IN ('board_pause', 'emergency_shutdown', 'safety_hold')),
    reason         TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('active', 'released')) DEFAULT 'active',
    triggered_by   TEXT NOT NULL REFERENCES principal(principal_id),
    released_by    TEXT REFERENCES principal(principal_id),
    created_at_ns  INTEGER NOT NULL,
    released_at_ns INTEGER
) STRICT;

CREATE INDEX idx_pause_active
    ON pause(company_id, status, scope_ref);

-- ============================================================================
-- 2. GATEWAY + VAULT (gateway_call; Host CompanyVault outside SQLite)
-- ============================================================================

CREATE TABLE gateway_call (
    seq                    INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id                TEXT NOT NULL,
    company_id             TEXT NOT NULL REFERENCES principal(principal_id),
    actor_id               TEXT NOT NULL REFERENCES principal(principal_id),
    run_id                 TEXT,
    action                 TEXT NOT NULL,
    resource_ref           TEXT NOT NULL DEFAULT '',
    decision               TEXT NOT NULL CHECK (decision IN ('allow', 'deny', 'forbid', 'error')),
    effect_state           TEXT NOT NULL CHECK (effect_state IN ('none', 'prepared', 'dispatch_started', 'outcome_unknown', 'settled', 'failed')) DEFAULT 'none',
    dispatch_count         INTEGER NOT NULL DEFAULT 0,
    idempotency_key        TEXT,
    connector_id           TEXT REFERENCES connector(connector_id),
    correlation_id         TEXT,
    causation_id           TEXT,
    loop_depth             INTEGER NOT NULL DEFAULT 0,
    request_redacted_json  TEXT NOT NULL DEFAULT '{}',
    response_redacted_json TEXT,
    error_code             TEXT,
    created_at_ns          INTEGER NOT NULL,
    updated_at_ns          INTEGER NOT NULL,
    UNIQUE (company_id, call_id)
) STRICT;

CREATE UNIQUE INDEX idx_gateway_call_idemp
    ON gateway_call(company_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;
CREATE INDEX idx_gateway_call_outbox
    ON gateway_call(company_id, effect_state)
    WHERE effect_state IN ('prepared', 'dispatch_started', 'outcome_unknown');

-- ============================================================================
-- 4. TIMER (Follow-up & Schedule) & EVENT BUS (Append-Only Log + Stateless Filters)
-- ============================================================================

CREATE TABLE event (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id        TEXT NOT NULL,
    company_id      TEXT NOT NULL REFERENCES principal(principal_id),
    topic           TEXT NOT NULL,
    producer_domain TEXT NOT NULL,
    actor_id        TEXT REFERENCES principal(principal_id),
    resource_ref    TEXT NOT NULL DEFAULT '',
    target_ids_json TEXT NOT NULL DEFAULT '[]',
    source_event_id TEXT,
    correlation_id  TEXT NOT NULL,
    causation_id    TEXT,
    loop_depth      INTEGER NOT NULL DEFAULT 0,
    payload_json    TEXT NOT NULL DEFAULT '{}',
    occurred_at_ns  INTEGER NOT NULL,
    UNIQUE (company_id, event_id)
) STRICT;

CREATE UNIQUE INDEX idx_event_source_dedupe
    ON event(company_id, producer_domain, source_event_id)
    WHERE source_event_id IS NOT NULL;
CREATE INDEX idx_event_topic_seq
    ON event(company_id, topic, seq);
CREATE INDEX IF NOT EXISTS idx_event_company_topic_time
    ON event(company_id, topic, occurred_at_ns);

-- Durable timer store separate from Inbox (Inbox holds only immediately actionable events).
-- Supports one-shot follow_ups (status -> 'done' on fire) and recurring schedules
-- (due_at_ns advanced to next occurrence with automatic Pause/downtime catch-up coalescing).
CREATE TABLE timer (
    timer_id      TEXT PRIMARY KEY,
    company_id    TEXT NOT NULL REFERENCES principal(principal_id),
    owner_id      TEXT NOT NULL REFERENCES principal(principal_id),
    timer_kind    TEXT NOT NULL CHECK (timer_kind IN ('follow_up', 'schedule')),
    label         TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('active', 'done', 'cancelled')) DEFAULT 'active',
    due_at_ns     INTEGER NOT NULL,
    interval_ns   INTEGER,
    payload_json  TEXT NOT NULL DEFAULT '{}',
    fire_count    INTEGER NOT NULL DEFAULT 0,
    created_by    TEXT NOT NULL REFERENCES principal(principal_id),
    created_at_ns INTEGER NOT NULL,
    updated_at_ns INTEGER NOT NULL,
    CHECK (
        (timer_kind = 'follow_up' AND interval_ns IS NULL)
        OR (timer_kind = 'schedule' AND interval_ns IS NOT NULL AND interval_ns > 0)
    )
) STRICT;

CREATE UNIQUE INDEX idx_timer_active_schedule_label
    ON timer(company_id, owner_id, label)
    WHERE status = 'active' AND timer_kind = 'schedule';
CREATE INDEX idx_timer_due
    ON timer(company_id, status, due_at_ns);
CREATE INDEX idx_timer_owner
    ON timer(company_id, owner_id, status);

-- Stateless broadcast subscription filters per agent.
-- Consumer offset lives 1-per-agent on principal.last_event_seq; direct target_ids
-- delivery is built into every agent's single Inbox automatically.
CREATE TABLE subscription (
    subscription_id TEXT PRIMARY KEY,
    company_id      TEXT NOT NULL REFERENCES principal(principal_id),
    agent_id        TEXT NOT NULL REFERENCES principal(principal_id),
    label           TEXT NOT NULL,
    enabled         INTEGER NOT NULL CHECK (enabled IN (0, 1)) DEFAULT 1,
    topic_pattern   TEXT NOT NULL,
    resource_filter TEXT,
    created_by      TEXT NOT NULL REFERENCES principal(principal_id),
    created_at_ns   INTEGER NOT NULL,
    updated_at_ns   INTEGER NOT NULL,
    UNIQUE (company_id, agent_id, label)
) STRICT;

CREATE INDEX idx_subscription_agent
    ON subscription(company_id, agent_id, enabled);

-- ============================================================================
-- 3. AGENT INBOX (Single Actor Mailbox per Agent; Desk is FS, Runner is stateless)
-- Every inbox item references a committed Event row; at most one item per (agent, event).
-- Multiple due items for the same agent batch under one run_id (1 'running' + sibling 'batched').
-- ============================================================================

CREATE TABLE inbox (
    item_id              TEXT PRIMARY KEY,
    company_id           TEXT NOT NULL REFERENCES principal(principal_id),
    agent_id             TEXT NOT NULL REFERENCES principal(principal_id),
    event_id             TEXT NOT NULL,
    topic                TEXT NOT NULL,
    priority_tier        INTEGER NOT NULL CHECK (priority_tier BETWEEN 0 AND 4),
    state                TEXT NOT NULL CHECK (state IN ('queued', 'running', 'batched', 'waiting', 'done', 'failed', 'cancelled', 'dead_letter')) DEFAULT 'queued',
    resource_ref         TEXT NOT NULL DEFAULT '',
    payload_json         TEXT NOT NULL DEFAULT '{}',
    correlation_id       TEXT NOT NULL,
    causation_id         TEXT,
    loop_depth           INTEGER NOT NULL DEFAULT 0,
    attempt_count        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at_ns   INTEGER NOT NULL,
    run_id               TEXT,
    fencing_token        INTEGER,
    lease_expires_at_ns  INTEGER,
    last_error           TEXT,
    created_at_ns        INTEGER NOT NULL,
    updated_at_ns        INTEGER NOT NULL,
    FOREIGN KEY (company_id, event_id) REFERENCES event(company_id, event_id),
    UNIQUE (company_id, agent_id, event_id)
) STRICT;

CREATE UNIQUE INDEX idx_inbox_one_running
    ON inbox(company_id, agent_id)
    WHERE state = 'running';
CREATE INDEX idx_inbox_claim
    ON inbox(company_id, agent_id, state, priority_tier, next_attempt_at_ns, created_at_ns);
CREATE INDEX idx_inbox_run
    ON inbox(company_id, run_id)
    WHERE run_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_inbox_company_state_priority
    ON inbox(company_id, state, priority_tier);
CREATE INDEX IF NOT EXISTS idx_inbox_company_topic_created
    ON inbox(company_id, topic, created_at_ns);

-- ============================================================================
-- 6. LEDGER (journal)
-- ============================================================================

CREATE TABLE journal (
    entry_id        TEXT PRIMARY KEY,
    company_id      TEXT NOT NULL REFERENCES principal(principal_id),
    tx_id           TEXT NOT NULL,
    entry_kind      TEXT NOT NULL CHECK (entry_kind IN ('provider_cost', 'connector_fee', 'capital', 'settlement', 'adjustment')),
    actor_id        TEXT REFERENCES principal(principal_id),
    run_id          TEXT,
    account         TEXT NOT NULL,
    currency        TEXT NOT NULL DEFAULT 'USD',
    amount_minor    INTEGER NOT NULL,
    idempotency_key TEXT NOT NULL,
    leg_index       INTEGER NOT NULL DEFAULT 0 CHECK (leg_index >= 0),
    reference_id    TEXT,
    metadata_json   TEXT NOT NULL DEFAULT '{}',
    occurred_at_ns  INTEGER NOT NULL,
    posted_at_ns    INTEGER NOT NULL,
    UNIQUE (company_id, idempotency_key, leg_index)
) STRICT;

CREATE INDEX idx_journal_tx
    ON journal(company_id, tx_id);
CREATE INDEX idx_journal_account
    ON journal(company_id, account, posted_at_ns);

-- ============================================================================
-- 7. EXTERNAL PLUGIN (connector, domain_plugin)
-- ============================================================================

CREATE TABLE connector (
    connector_id            TEXT PRIMARY KEY,
    company_id              TEXT NOT NULL REFERENCES principal(principal_id),
    plugin_name             TEXT NOT NULL,
    environment             TEXT NOT NULL CHECK (environment IN ('sandbox', 'external_test', 'live', 'internal')),
    endpoint_allowlist_json TEXT NOT NULL DEFAULT '[]',
    vault_key_ref           TEXT,
    rate_limit_json         TEXT NOT NULL DEFAULT '{}',
    budget_limit_minor      INTEGER,
    status                  TEXT NOT NULL CHECK (status IN ('active', 'disabled')) DEFAULT 'active',
    created_at_ns           INTEGER NOT NULL,
    UNIQUE (company_id, plugin_name, environment)
) STRICT;

CREATE TABLE domain_plugin (
    domain_name     TEXT NOT NULL,
    company_id      TEXT NOT NULL REFERENCES principal(principal_id),
    version         TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('installed', 'active', 'disabled')) DEFAULT 'active',
    manifest_json   TEXT NOT NULL,
    installed_at_ns INTEGER NOT NULL,
    PRIMARY KEY (company_id, domain_name)
) STRICT;
