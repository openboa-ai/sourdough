export type WorkspaceId =
  | "company"
  | "briefings"
  | "work"
  | "app"
  | "finance"
  | "repository"
  | "system";

export type FleetLayoutMode = "grid" | "floor";
export type DecisionsMode = "action" | "updates";
export type WorkViewMode = "list" | "board" | "dag" | "routines";
export type EmployeeDeskTab = "overview" | "cycles" | "files" | "authority" | "direct";
export type RepoTabMode = "files" | "branches" | "history";
export type SystemSectionId = "settings" | "apps" | "policies" | "audit" | "backup";

export interface DirectCeoPrefill {
  contextLabel?: string;
  initialText?: string;
  urgent?: boolean;
  createGoal?: boolean;
}

export type Route =
  | { kind: "company"; mode?: FleetLayoutMode }
  | { kind: "briefings"; selectedId?: string; mode?: DecisionsMode }
  | { kind: "work"; view?: WorkViewMode }
  | { kind: "work_detail"; workId: string }
  | { kind: "work_new"; parentId?: string }
  | { kind: "employee"; agentId: string; tab?: EmployeeDeskTab }
  | { kind: "direct_ceo"; prefill?: DirectCeoPrefill }
  | { kind: "diff_review"; workId: string }
  | { kind: "shift_trace"; shiftId: string; agentId?: string }
  | { kind: "charter"; agentId?: string }
  | { kind: "app_view"; connectorName: string; viewId: string }
  | { kind: "company_widget"; widgetPath: string }
  | { kind: "app_connect" }
  | { kind: "app_settings"; connectorName: string }
  | { kind: "finance" }
  | { kind: "repository"; path?: string; mode?: RepoTabMode }
  | { kind: "system"; section?: SystemSectionId };

export interface ActiveAppView {
  connectorName: string;
  viewId: string;
}

export type AppearanceMode = "light" | "dark";

export interface SavedCompanyEntry {
  baseUrl: string;
  label: string;
  instanceId?: string;
}

export type FullscreenInspector =
  | { kind: "diff"; workId: string }
  | { kind: "trace"; shiftId: string; agentId?: string }
  | { kind: "authority"; agentId?: string };

export interface AdminStatus {
  instance_id: string;
  agent_count: number;
  active_pauses: string[];
  repo_backend: string;
  repo_available: boolean;
  repo_error: string | null;
}

export interface ActiveAlertItem {
  kind: string;
  severity?: "warning" | "danger" | string;
  resource_ref: string;
  summary: string;
  details?: Record<string, unknown>;
}

export interface BudgetAgentStatus {
  agent_id: string;
  usd_used_minor: number;
  usd_limit_minor: number;
  tokens_used: number;
  tokens_limit: number;
  has_override: boolean;
  override_reason: string;
  override_by: string;
  override_work_id: string | null;
  paused_until_ns: number | null;
}

export interface BudgetStatusSnapshot {
  enabled: boolean;
  day_start_ns: number;
  resets_at_ns: number;
  company: {
    usd_used_minor: number;
    usd_limit_minor: number;
    tokens_used: number;
    tokens_limit: number;
  };
  defaults: {
    agent_daily_usd_minor: number;
    agent_daily_tokens: number;
  };
  by_agent: BudgetAgentStatus[];
}

export interface ScorecardMetricsRow {
  agent_id?: string;
  name?: string;
  role?: string;
  status?: string;
  shifts_total: number;
  shifts_succeeded: number;
  shift_success_rate: number | null;
  error_counts_by_code: Record<string, number>;
  noop_shifts: number;
  noop_ratio: number | null;
  total_llm_requests: number;
  avg_llm_requests_per_shift: number | null;
  total_input_tokens: number;
  total_output_tokens: number;
  total_cached_tokens: number;
  cache_hit_ratio: number | null;
  api_cost_minor: number;
  direct_work_tokens: number;
  all_in_tokens_per_completed_work: number | null;
  policy_denials: number;
  thrashing_count: number;
  works_completed: number;
  first_pass_review_rate: number | null;
  avg_review_rounds: number | null;
  escalation_rate: number | null;
  outcome_verdicts: Record<string, number>;
  reviews_completed: number;
  changes_requested_rate: number | null;
  post_merge_miss_rate: number | null;
  elicitation_turnaround_s: number | null;
}

export interface CompanyScorecardResponse {
  window_days: number;
  since_ns: number;
  until_ns: number;
  scope: string;
  company_totals: ScorecardMetricsRow;
  by_agent: ScorecardMetricsRow[];
}

export interface AdminOverview {
  instance_id: string;
  company_name: string;
  agent_count: number;
  retired_agent_count: number;
  active_pauses: string[];
  active_shifts: number;
  board_decision_count: number;
  board_elicitation_count?: number;
  triage_count?: number;
  pending_outcomes_count?: number;
  exception_count: number;
  outcome_unknown_count: number;
  dead_letter_count: number;
  pending_branch_count: number;
  next_scheduled_wake_ns: number | null;
  board_ack_at_ns: number | null;
  active_alerts?: ActiveAlertItem[];
  budget_status?: BudgetStatusSnapshot | null;
}

interface DigestHighlight {
  kind: "decision" | "exception" | "outcome" | string;
  title: string;
  ref: string;
  at_ns: number;
}

export interface BoardDigest {
  since_ns: number;
  ack_at_ns: number | null;
  ack_actor_id: string | null;
  now_ns: number;
  shifts_completed: number;
  shifts_failed: number;
  work_completed: number;
  decisions_pending: number;
  exceptions_count: number;
  commits_count: number;
  api_cost_delta_minor: number;
  tokens_delta: number;
  last_run_at_ns: number | null;
  next_wake_at_ns: number | null;
  highlights: DigestHighlight[];
}

interface AgentAvatarSpec {
  type: string;
  color: string;
}

export interface AgentItem {
  agent_id: string;
  name: string;
  role?: string;
  avatar?: AgentAvatarSpec;
  agent_dir: string;
  mission: string;
  adapter: string;
  provider: string;
  execution_profile_ref: string;
  status: string;
}

type WorkKind = "initiative" | "work";
export type WorkHealth = "on_track" | "at_risk" | "off_track";
export type WorkOutcomeStatus = "none" | "pending" | "exceeded" | "met" | "missed" | "mixed";
type WorkStatus =
  | "triage"
  | "open"
  | "blocked"
  | "in_progress"
  | "needs_input"
  | "in_review"
  | "done"
  | "cancelled";
type WorkEntryKind =
  | "comment"
  | "elicitation"
  | "status_update"
  | "review_feedback"
  | "verification"
  | "escalation"
  | "outcome";

export interface WorkEntryItem {
  entry_id: number;
  work_id: string;
  author_id: string;
  kind: WorkEntryKind;
  reply_to_entry_id: number | null;
  body: string;
  mentions: string[];
  links: string[];
  meta: Record<string, unknown>;
  shift_id?: string | null;
  created_at_ns: number;
}

interface WorkExecutionStats {
  shift_count: number;
  total_input_tokens: number;
  total_cached_tokens: number;
  total_output_tokens: number;
  total_api_cost_minor: number;
  last_shift_id: string | null;
  last_shift_at_ns: number | null;
}

interface WorkChildSummary {
  work_id: string;
  kind: WorkKind;
  title: string;
  status: WorkStatus;
  assignee_id: string | null;
  outcome_status: WorkOutcomeStatus;
}

interface BriefingReplyItem {
  entry_id: number;
  author_id: string;
  body: string;
  created_at_ns: number;
}

export interface BriefingItem {
  entry_id: number;
  work_id: string;
  work_title: string;
  work_kind: WorkKind;
  work_status: WorkStatus | string;
  health: WorkHealth | null;
  outcome_status: WorkOutcomeStatus;
  entry_kind: "status_update" | "outcome" | "escalation" | string;
  author_id: string;
  body: string;
  links: string[];
  meta: Record<string, unknown>;
  created_at_ns: number;
  reply_count: number;
  replies: BriefingReplyItem[];
}

export interface WorkItem {
  work_id: string;
  kind?: WorkKind;
  title: string;
  status: WorkStatus;
  health?: WorkHealth | null;
  priority: number;
  assignee_id: string | null;
  reviewer_id: string | null;
  version: number;
  description?: string;
  created_by?: string;
  links?: string[];
  expected_outcome?: string;
  outcome_status?: WorkOutcomeStatus;
  outcome_summary?: string;
  outcome_review_at_ns?: number | null;
  parent_id?: string | null;
  parent_title?: string | null;
  children?: WorkChildSummary[];
  blocked_by?: string[];
  blocked_by_count?: number;
  dependents?: string[];
  blocks?: string[];
  follows_up?: string[];
  followed_by?: string[];
  relates_to?: string[];
  open_elicitations?: WorkEntryItem[];
  entries?: WorkEntryItem[];
  execution_stats?: WorkExecutionStats;
  created_at_ns?: number;
  updated_at_ns?: number;
  due_at_ns?: number | null;
  completed_at_ns?: number | null;
}

interface ShiftActionTrace {
  action: string;
  mutating: boolean;
  outcome: "allowed" | "denied" | "error" | string;
  error_code?: string | null;
  resource?: string;
}

interface ShiftReceiptItem {
  shift_id: string;
  agent_id: string;
  shift_kind: "standard" | "consolidation" | string;
  session_scope: string;
  status: string;
  no_op: boolean;
  error_code?: string | null;
  mutating_action_count: number;
  actions: ShiftActionTrace[];
  llm_requests: number;
  input_tokens: number;
  cached_tokens: number;
  peak_context_tokens: number;
  output_tokens: number;
  reasoning_tokens: number;
  changed_files: string[];
  branches_pushed: string[];
  outcome_summary: string;
}

export interface ShiftItem {
  shift_id: string;
  agent_id: string;
  fencing_token: number;
  status: string;
  work_id?: string | null;
  session_scope?: string;
  error_code: string | null;
  sandbox_id: string | null;
  repo_before_sha: string | null;
  repo_after_sha: string | null;
  started_at_ns: number;
  finished_at_ns: number | null;
  receipt?: ShiftReceiptItem | null;
}

export interface ShiftTranscript {
  shift: ShiftItem;
  receipt?: ShiftReceiptItem | null;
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

export interface InboxItem {
  item_id: string;
  agent_id: string;
  event_id: string;
  topic: string;
  priority: number;
  state: "queued" | "running" | "batched" | "done" | "cancelled" | "dead_letter";
  attempt_count: number;
  next_attempt_at_ns: number;
  shift_id: string | null;
  last_error: string | null;
  created_at_ns: number;
  updated_at_ns: number;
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
  blob_sha?: string;
}

export interface RepoFileWriteResponse {
  path: string;
  ref: string;
  commit_sha: string;
  blob_sha: string;
  size_bytes: number;
}

export interface RepoCommitItem {
  sha: string;
  author_name: string;
  author_email: string;
  timestamp_ns: number;
  subject: string;
  shift_id?: string | null;
  agent_id?: string | null;
}

export interface RepoBranchItem {
  name: string;
  sha: string;
  timestamp_ns: number;
  subject: string;
  kind: "work" | "consolidation" | "conflict" | "other";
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
  shift_id?: string | null;
  outbox_id?: string | null;
  amount_minor?: number;
  currency?: string;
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
  peak_context_tokens?: number;
  cost_minor: number | null;
  currency?: string | null;
  minor_exponent?: number | null;
  recorded_at_ns?: number;
}

interface UsageAgentBreakdown {
  agent_id: string;
  records: number;
  request_count: number;
  input_tokens: number;
  output_tokens: number;
  cached_tokens: number;
  reasoning_tokens: number;
  max_peak_context_tokens: number;
  cache_hit_ratio: number;
  api_cost_minor: number;
}

export interface UsageSummary {
  total_records: number;
  total_request_count?: number;
  total_input_tokens: number;
  total_output_tokens: number;
  total_cached_tokens?: number;
  total_reasoning_tokens?: number;
  max_peak_context_tokens?: number;
  cache_hit_ratio?: number;
  total_api_cost_minor: number;
  by_agent?: UsageAgentBreakdown[];
}

interface PolicyStatementItem {
  statement_id: string;
  effect: "allow" | "deny";
  action_pattern: string;
  resource_pattern: string;
  condition?: Record<string, unknown>;
}

export interface PolicyItem {
  policy_id: string;
  name: string;
  description: string;
  version: number;
  statements?: PolicyStatementItem[];
}

export interface PolicyBindingItem {
  binding_id: string;
  subject_id: string;
  policy_id: string;
  policy_name: string;
  binding_kind: "grant" | "boundary";
  resource_scope: string;
  granted_by: string;
  reason: string;
  expires_at_ns: number | null;
  statements: PolicyStatementItem[];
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
  layout: "metrics" | "table" | "series" | "json" | "markdown" | "progress";
  ttl_seconds?: number;
}

export interface CredentialFieldSpec {
  field_id: string;
  label: string;
  kind?: string;
  required: boolean;
  description?: string;
  target: "secret_ref" | "webhook_secret_ref";
  suggested_key: string;
}

export interface PermissionPresetSpec {
  preset_id: string;
  label: string;
  description: string;
  action_patterns: string[];
}

export interface ConnectorPresetManifest {
  preset_id: string;
  display_name: string;
  category: string;
  description: string;
  adapter_type: string;
  default_environment: "sandbox" | "test" | "live";
  default_auth_kind: "none" | "bearer" | "oauth2";
  default_inbound_mode: "none" | "webhook" | "stream" | "transport";
  default_config: Record<string, unknown>;
  default_call_policy: Record<string, unknown>;
  auth_fields: CredentialFieldSpec[];
  permission_presets: PermissionPresetSpec[];
  default_views_hint?: string[];
}

export interface ConnectorCatalogEntry {
  adapter_type: string;
  capabilities: {
    supports_outbound: boolean;
    supports_webhook_inbound: boolean;
    supports_stream_inbound?: boolean;
    supports_idempotency_key: boolean;
    supports_reconcile: boolean;
    supports_views: boolean;
    supports_pinning?: boolean;
    requires_explicit_read_only_policy?: boolean;
    supports_oauth_discovery?: boolean;
  };
  config_schema: Record<string, unknown>;
  oauth_config: {
    authorize_url: string;
    token_url: string;
    scopes: string[];
    pkce_required: boolean;
    client_id?: string | null;
    resource?: string | null;
    discovery_url?: string | null;
  } | null;
  views: ConnectorViewSpec[];
}

export interface ConnectorItem {
  connector_id: string;
  name: string;
  adapter_type: string;
  preset_id?: string | null;
  environment: "sandbox" | "test" | "live";
  auth_kind: string;
  inbound_mode: string;
  status: string;
  config?: Record<string, unknown>;
  call_policy?: Record<string, unknown>;
  secret_ref?: string | null;
  webhook_secret_ref?: string | null;
  secret_present?: boolean;
  webhook_secret_present?: boolean;
  stream_status?: string | null;
  actions?: string[];
  views: ConnectorViewSpec[];
}

export interface CompanyWidgetBlockSpec {
  id: string;
  title: string;
  layout: "metrics" | "table" | "series" | "json" | "markdown" | "progress";
  span?: number;
  source:
    | { kind: "connector_view"; connector: string; view_id: string; params?: Record<string, unknown> }
    | { kind: "repo_file"; path: string; format?: "json" | "markdown" }
    | { kind: "core_metric"; metric: string; params?: Record<string, unknown> };
}

export interface CompanyWidgetManifest {
  version?: number;
  id?: string;
  title: string;
  description?: string;
  refresh_seconds?: number;
  blocks: CompanyWidgetBlockSpec[];
}

export interface LoadedRepoWidget {
  id?: string;
  path: string;
  title: string;
  description?: string;
  manifest: CompanyWidgetManifest | null;
  parseError?: string;
}

export interface AppViewSummary {
  id: string;
  path: string;
  title: string;
  description?: string;
  refresh_seconds?: number | null;
  blocks: CompanyWidgetBlockSpec[];
  parse_error?: string | null;
}

export interface AppViewListResponse {
  branch: string;
  views: AppViewSummary[];
}

export interface AppViewRenderedBlock {
  id: string;
  title: string;
  layout: "metrics" | "table" | "series" | "json" | "markdown" | "progress";
  span?: number | null;
  source_kind: "connector_view" | "repo_file" | "core_metric";
  source_label: string;
  connector?: string | null;
  view_id?: string | null;
  cached_at_ns: number;
  stale: boolean;
  data?: Record<string, unknown> | null;
  error?: string | null;
  error_code?: string | null;
  error_hint?: string | null;
}

export interface AppViewRenderResponse {
  id: string;
  path: string;
  title: string;
  description?: string;
  refresh_seconds?: number | null;
  parse_error?: string | null;
  rendered_at_ns: number;
  blocks: AppViewRenderedBlock[];
}

export interface OutboxItem {
  outbox_id: string;
  idempotency_key: string;
  connector_id: string;
  action_name: string;
  actor_id: string;
  state: "pending" | "dispatching" | "outcome_unknown" | "succeeded" | "failed";
  external_ref_id: string | null;
  error_code?: string | null;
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

export interface BackendHealthEntry {
  backend: string;
  ok: boolean;
  detail: string | null;
}

export interface ConfigSnapshot {
  config: Record<string, unknown>;
  base_hash: string;
  json_schema: Record<string, unknown>;
  env_overrides: Record<string, string>;
  backend_health: Record<string, BackendHealthEntry | unknown>;
  secret_presence?: Record<string, boolean>;
}

export interface ConnectorViewResponse {
  connector: string;
  view_id: string;
  layout: "metrics" | "table" | "series" | "json" | "markdown" | "progress";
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
