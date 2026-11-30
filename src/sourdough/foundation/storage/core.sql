-- Canonical clean-sheet v1 Sourdough Core OS schema (15 STRICT SQLite tables).

-- ============================================================================
-- PRIMITIVE 1: IDENTITY & POLICY (Part 1: principal, role)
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
-- PRIMITIVE 5: INTERACTION (channel, artifact, request, message)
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

CREATE TABLE request (
    request_id          TEXT PRIMARY KEY,
    company_id          TEXT NOT NULL REFERENCES principal(principal_id),
    request_kind        TEXT NOT NULL CHECK (request_kind IN ('peer_request', 'handoff', 'permission', 'board_approval')),
    requester_id        TEXT NOT NULL REFERENCES principal(principal_id),
    target_principal_id TEXT REFERENCES principal(principal_id),
    channel_id          TEXT REFERENCES channel(channel_id),
    artifact_id         TEXT REFERENCES artifact(artifact_id),
    status              TEXT NOT NULL CHECK (status IN ('open', 'accepted', 'answered', 'declined', 'withdrawn', 'expired', 'cancelled')) DEFAULT 'open',
    revision            INTEGER NOT NULL DEFAULT 1,
    hop_count           INTEGER NOT NULL DEFAULT 0,
    payload_json        TEXT NOT NULL DEFAULT '{}',
    resolution_json     TEXT,
    decided_by          TEXT REFERENCES principal(principal_id),
    expires_at_ns       INTEGER,
    created_at_ns       INTEGER NOT NULL,
    updated_at_ns       INTEGER NOT NULL
) STRICT;

CREATE INDEX idx_request_target
    ON request(company_id, target_principal_id, status, request_kind);
CREATE INDEX idx_request_requester
    ON request(company_id, requester_id, status);

CREATE TABLE message (
    message_id    TEXT PRIMARY KEY,
    company_id    TEXT NOT NULL REFERENCES principal(principal_id),
    channel_id    TEXT NOT NULL REFERENCES channel(channel_id),
    sender_id     TEXT NOT NULL REFERENCES principal(principal_id),
    reply_to_id   TEXT REFERENCES message(message_id),
    body          TEXT NOT NULL,
    artifact_id   TEXT REFERENCES artifact(artifact_id),
    wake_policy   TEXT NOT NULL CHECK (wake_policy IN ('default', 'notify_only')) DEFAULT 'notify_only',
    created_at_ns INTEGER NOT NULL
) STRICT;

CREATE INDEX idx_message_channel
    ON message(company_id, channel_id, created_at_ns);

-- ============================================================================
-- PRIMITIVE 1: IDENTITY & POLICY (Part 2: grant, pause)
-- ============================================================================

CREATE TABLE "grant" (
    grant_id         TEXT PRIMARY KEY,
    company_id       TEXT NOT NULL REFERENCES principal(principal_id),
    principal_id     TEXT NOT NULL REFERENCES principal(principal_id),
    role_id          TEXT REFERENCES role(role_id),
    action_pattern   TEXT,
    resource_pattern TEXT NOT NULL DEFAULT '*',
    granted_by       TEXT NOT NULL REFERENCES principal(principal_id),
    request_id       TEXT REFERENCES request(request_id),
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
-- PRIMITIVE 2: GATEWAY + VAULT (gateway_call; Host CompanyVault outside SQLite)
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
-- PRIMITIVE 4: EVENT & TRIGGER (event, trigger_rule)
-- ============================================================================

CREATE TABLE event (
    seq               INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id          TEXT NOT NULL,
    company_id        TEXT NOT NULL REFERENCES principal(principal_id),
    topic             TEXT NOT NULL,
    producer_domain   TEXT NOT NULL,
    producer_actor_id TEXT REFERENCES principal(principal_id),
    resource_ref      TEXT NOT NULL DEFAULT '',
    source_event_id   TEXT,
    correlation_id    TEXT NOT NULL,
    causation_id      TEXT,
    loop_depth        INTEGER NOT NULL DEFAULT 0,
    payload_json      TEXT NOT NULL DEFAULT '{}',
    occurred_at_ns    INTEGER NOT NULL,
    UNIQUE (company_id, event_id)
) STRICT;

CREATE UNIQUE INDEX idx_event_source_dedupe
    ON event(company_id, producer_domain, source_event_id)
    WHERE source_event_id IS NOT NULL;
CREATE INDEX idx_event_topic_seq
    ON event(company_id, topic, seq);

CREATE TABLE trigger_rule (
    trigger_id      TEXT PRIMARY KEY,
    company_id      TEXT NOT NULL REFERENCES principal(principal_id),
    target_agent_id TEXT NOT NULL REFERENCES principal(principal_id),
    trigger_kind    TEXT NOT NULL CHECK (trigger_kind IN ('timer', 'event')),
    rule_revision   INTEGER NOT NULL DEFAULT 1,
    enabled         INTEGER NOT NULL CHECK (enabled IN (0, 1)) DEFAULT 1,
    topic_pattern   TEXT,
    resource_filter TEXT,
    last_event_seq  INTEGER NOT NULL DEFAULT 0,
    next_fire_at_ns INTEGER,
    interval_ns     INTEGER,
    cooldown_ns     INTEGER,
    max_fires       INTEGER,
    fire_count      INTEGER NOT NULL DEFAULT 0,
    expires_at_ns   INTEGER,
    misfire_policy  TEXT NOT NULL CHECK (misfire_policy IN ('coalesce_single', 'skip_missed')) DEFAULT 'coalesce_single',
    overlap_policy  TEXT NOT NULL CHECK (overlap_policy IN ('buffer_one', 'skip')) DEFAULT 'buffer_one',
    label           TEXT NOT NULL,
    created_by      TEXT NOT NULL REFERENCES principal(principal_id),
    created_at_ns   INTEGER NOT NULL,
    updated_at_ns   INTEGER NOT NULL
) STRICT;

CREATE INDEX idx_trigger_active
    ON trigger_rule(company_id, enabled, trigger_kind, next_fire_at_ns);
CREATE INDEX idx_trigger_agent
    ON trigger_rule(company_id, target_agent_id, enabled);

-- ============================================================================
-- PRIMITIVE 3: AGENT QUEUE (agent_queue; Desk is FS, Runner is stateless)
-- ============================================================================

CREATE TABLE agent_queue (
    envelope_id          TEXT PRIMARY KEY,
    company_id           TEXT NOT NULL REFERENCES principal(principal_id),
    agent_id             TEXT NOT NULL REFERENCES principal(principal_id),
    source_kind          TEXT NOT NULL CHECK (source_kind IN ('onboarding', 'board_message', 'peer_message', 'request', 'handoff', 'timer', 'domain_event')),
    priority_tier        INTEGER NOT NULL CHECK (priority_tier BETWEEN 0 AND 4),
    state                TEXT NOT NULL CHECK (state IN ('queued', 'running', 'waiting', 'done', 'failed', 'cancelled', 'dead_letter')) DEFAULT 'queued',
    dedupe_key           TEXT,
    trigger_id           TEXT REFERENCES trigger_rule(trigger_id),
    trigger_revision     INTEGER,
    occurrence_key       TEXT,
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
    private_desk_tainted INTEGER NOT NULL DEFAULT 0 CHECK (private_desk_tainted IN (0, 1)),
    last_error           TEXT,
    created_at_ns        INTEGER NOT NULL,
    updated_at_ns        INTEGER NOT NULL
) STRICT;

CREATE UNIQUE INDEX idx_agent_queue_one_running
    ON agent_queue(company_id, agent_id)
    WHERE state = 'running';
CREATE UNIQUE INDEX idx_agent_queue_queued_dedupe
    ON agent_queue(company_id, agent_id, dedupe_key)
    WHERE state = 'queued' AND dedupe_key IS NOT NULL;
CREATE UNIQUE INDEX idx_agent_queue_trigger_occ
    ON agent_queue(trigger_id, occurrence_key)
    WHERE trigger_id IS NOT NULL AND occurrence_key IS NOT NULL;
CREATE INDEX idx_agent_queue_claim
    ON agent_queue(company_id, agent_id, state, priority_tier, next_attempt_at_ns, created_at_ns);
CREATE INDEX idx_agent_queue_run
    ON agent_queue(company_id, run_id)
    WHERE run_id IS NOT NULL;

-- ============================================================================
-- PRIMITIVE 6: LEDGER (journal)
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
-- PRIMITIVE 7: EXTERNAL PLUGIN (connector, domain_plugin)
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
