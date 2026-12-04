export type WorkspaceId =
  | "company"
  | "briefings"
  | "work"
  | "app"
  | "finance"
  | "repository"
  | "system";

export interface ActiveAppView {
  connectorName: string;
  viewId: string;
}

export type AppearanceMode = "light" | "dark";

export interface ConnectionTarget {
  baseUrl: string;
  token: string;
}

export interface AdminStatus {
  instance_id: string;
  agent_count: number;
  active_pauses: string[];
  repo_backend: string;
  repo_available: boolean;
  repo_error: string | null;
}

export interface AgentItem {
  agent_id: string;
  display_name: string;
  agent_dir: string;
  mission: string;
  adapter: string;
  provider: string;
  execution_profile_ref: string;
  status: string;
}

export interface ChannelItem {
  channel_id: string;
  name: string;
  kind: "public" | "private" | "dm";
  topic: string;
}

export interface MessageItem {
  message_id: number;
  channel_id: string;
  sender_id: string;
  thread_root_id: number | null;
  body: string;
  mentions: string[];
  links: string[];
  created_at_ns?: number;
}

export interface WorkItem {
  work_id: string;
  title: string;
  status: "open" | "in_progress" | "in_review" | "blocked" | "done" | "cancelled";
  priority: number;
  assignee_id: string | null;
  reviewer_id: string | null;
  version: number;
  description?: string;
  links?: string[];
  thread_root_id?: number | null;
  parent_id?: string | null;
  blocked_by?: string[];
  dependents?: string[];
}

export interface ShiftItem {
  shift_id: string;
  agent_id: string;
  fencing_token: number;
  status: string;
  error_code: string | null;
  sandbox_id: string | null;
  repo_before_sha: string | null;
  repo_after_sha: string | null;
  started_at_ns: number;
  finished_at_ns: number | null;
}

export interface ShiftTranscript {
  shift: ShiftItem;
  session_entries: Array<{
    shift_id: string;
    agent_id: string;
    occurred_at_ns: number;
    kind: string;
    data: Record<string, unknown>;
  }>;
  audit_entries: AuditEntryItem[];
  usage: UsageRecordItem[];
}

export interface RepoFileEntry {
  path: string;
  kind: "file" | "dir";
  size_bytes: number;
}

export interface RepoFileContent {
  path: string;
  ref: string;
  content: string;
  size_bytes: number;
  truncated: boolean;
}

export interface RepoCommitItem {
  sha: string;
  author_name: string;
  author_email: string;
  timestamp_ns: number;
  subject: string;
}

export interface LedgerAccountItem {
  account_id: string;
  code: string;
  name: string;
  account_type: "asset" | "liability" | "equity" | "revenue" | "expense";
  currency: string;
  minor_exponent: number;
  posted_debit_minor: number;
  posted_credit_minor: number;
  pending_debit_minor: number;
  pending_credit_minor: number;
}

export interface LedgerTxItem {
  tx_id: string;
  status: string;
  description: string;
  actor_id: string;
  source_ref: string;
  idempotency_key: string;
  created_at_ns?: number;
  posted_at_ns?: number | null;
}

export interface TrialBalanceReport {
  kind: "trial_balance";
  rows: Array<{
    code: string;
    name: string;
    account_type: string;
    currency: string;
    posted_debit_minor: number;
    posted_credit_minor: number;
  }>;
  totals_by_currency: Record<string, { debit: number; credit: number }>;
  balanced: boolean;
}

export interface IncomeStatementReport {
  kind: "income_statement";
  by_currency: Record<
    string,
    { revenue_minor: number; expense_minor: number; net_income_minor: number }
  >;
}

export interface UsageRecordItem {
  usage_id: string;
  agent_id?: string;
  shift_id?: string;
  provider: string;
  model: string;
  billing_mode: "api_usage" | "subscription";
  request_count?: number;
  input_tokens: number;
  output_tokens: number;
  cached_tokens?: number;
  reasoning_tokens?: number;
  cost_minor: number | null;
  currency?: string | null;
  minor_exponent?: number | null;
}

export interface PolicyItem {
  policy_id: string;
  name: string;
  description: string;
  version: number;
}

export interface TimerItem {
  timer_id: string;
  agent_id: string;
  kind: string;
  label: string;
  due_at_ns: number;
  cron_expr: string | null;
  status: string;
}

export interface ConnectorViewSpec {
  view_id: string;
  title: string;
  layout: "metrics" | "table" | "series" | "json";
}

export interface ConnectorCatalogEntry {
  adapter_type: string;
  capabilities: {
    supports_outbound: boolean;
    supports_webhook_inbound: boolean;
    supports_idempotency_key: boolean;
    supports_reconcile: boolean;
    supports_views: boolean;
  };
  config_schema: Record<string, unknown>;
  oauth_config: {
    authorize_url: string;
    token_url: string;
    scopes: string[];
    pkce_required: boolean;
  } | null;
  views: ConnectorViewSpec[];
}

export interface ConnectorItem {
  connector_id: string;
  name: string;
  adapter_type: string;
  environment: "sandbox" | "test" | "live";
  auth_kind: string;
  inbound_mode: string;
  status: string;
  views: ConnectorViewSpec[];
}

export interface OutboxItem {
  outbox_id: string;
  idempotency_key: string;
  connector_id: string;
  action_name: string;
  actor_id: string;
  state: "pending" | "dispatching" | "outcome_unknown" | "succeeded" | "failed";
  external_ref_id: string | null;
}

export interface AuditEntryItem {
  audit_id: string;
  occurred_at_ns: number;
  actor_id: string;
  action: string;
  resource: string;
  outcome: string;
  reason_code: string;
  trace_id: string;
  metadata?: Record<string, unknown>;
}

export interface ConfigSnapshot {
  config: Record<string, unknown>;
  base_hash: string;
  json_schema: Record<string, unknown>;
  env_overrides: Record<string, string>;
  backend_health: Record<string, unknown>;
}

export interface ConnectorViewResponse {
  connector: string;
  view_id: string;
  layout: "metrics" | "table" | "series" | "json";
  cached_at_ns: number;
  stale: boolean;
  error_hint?: string | null;
  data: Record<string, unknown>;
}

export interface SsePulseEvent {
  event_id: string;
  event_type: string;
  occurred_at_ns?: number;
  actor_id?: string;
  resource_ref?: string;
  source?: string;
  payload?: Record<string, unknown>;
}
