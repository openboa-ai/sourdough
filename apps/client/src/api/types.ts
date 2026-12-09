import type { components } from "./schema";

type Schemas = components["schemas"];

/** Extract explicit schema keys from OpenAPI types that also allow additionalProperties. */
type KnownKeys<T> = {
  [K in keyof T as string extends K ? never : number extends K ? never : K]: T[K];
};
type SchemaOmit<T, K extends keyof KnownKeys<T>> = Omit<KnownKeys<T>, K>;

/** Open JSON object payload for schema-polymorphic wire fields and ActionGateway arguments. */
export type JsonObject = { [key: string]: unknown };

export type WorkspaceId =
  | "company"
  | "decisions"
  | "missions"
  | "apps"
  | "finance"
  | "repo"
  | "system";

export type LegacyWorkspaceId = WorkspaceId | "briefings" | "work" | "flow" | "app" | "repository";

export type CompanyTabId = "desks" | "effectiveness" | "readiness";
export type AppsTabId = "views" | "connectors" | "outbox";
export type FleetLayoutMode = "grid" | "floor";
export type DecisionsMode = "action" | "updates";
export type WorkViewMode = "list" | "board" | "dag" | "routines";
export type EmployeeDeskTab = "overview" | "cycles" | "files" | "authority" | "direct";
export type RepoTabMode = "files" | "branches" | "history";
export type SystemSectionId = "settings" | "policies" | "audit" | "backup";
export type ViewLayout = "metrics" | "table" | "series" | "json" | "markdown" | "progress";

export interface DirectCeoPrefill {
  contextLabel?: string | undefined;
  initialText?: string | undefined;
  urgent?: boolean | undefined;
  createGoal?: boolean | undefined;
}

export type Route =
  | { kind: "company"; tab?: CompanyTabId | undefined; mode?: FleetLayoutMode | undefined }
  | { kind: "decisions"; selectedId?: string | undefined; mode?: DecisionsMode | undefined }
  | { kind: "missions"; view?: WorkViewMode | undefined }
  | { kind: "work_detail"; workId: string }
  | { kind: "work_new"; parentId?: string | undefined }
  | { kind: "employee"; agentId: string; tab?: EmployeeDeskTab | undefined }
  | { kind: "direct_ceo"; prefill?: DirectCeoPrefill | undefined }
  | { kind: "diff_review"; workId: string }
  | { kind: "shift_trace"; shiftId: string; agentId?: string | undefined }
  | { kind: "charter"; agentId?: string | undefined }
  | { kind: "apps"; tab?: AppsTabId | undefined }
  | { kind: "app_view"; connectorName: string; viewId: string }
  | { kind: "company_widget"; widgetPath: string }
  | { kind: "app_connect" }
  | { kind: "app_settings"; connectorName: string }
  | { kind: "finance" }
  | {
      kind: "repo";
      path?: string | undefined;
      mode?: RepoTabMode | undefined;
      filter?: string | undefined;
    }
  | { kind: "system"; section?: SystemSectionId | undefined };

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
  | { kind: "trace"; shiftId: string; agentId?: string | undefined }
  | { kind: "authority"; agentId?: string | undefined };

// ---------------------------------------------------------------------------
// Wire DTOs derived directly from OpenAPI schema.d.ts (components["schemas"])
// ---------------------------------------------------------------------------

export type ProblemDetails = Schemas["ProblemDetailsResponse"];
export type AdminStatus = Schemas["SystemStatusResponse"];
export type ActiveAlertItem = Schemas["ActiveAlertResponse"];
export type BudgetAgentStatus = Schemas["BudgetAgentStatusResponse"];
export type BudgetStatusSnapshot = Schemas["BudgetStatusResponse"];
export type AdminOverview = Schemas["BoardOverviewResponse"];
export type BoardDigest = Schemas["BoardDigestResponse"];
export type BriefingItem = Schemas["BriefingItemResponse"];
export type ShiftTranscript = Schemas["ShiftTranscriptResponse"];
export type InboxItem = Schemas["InboxItemResponse"];
export type RepoFileEntry = Schemas["RepoFileEntryResponse"];
export type RepoFileContent = Schemas["RepoFileContentResponse"];
export type RepoFileWriteResponse = Schemas["RepoFileWriteResponse"];
export type RepoCommitItem = Schemas["RepoCommitEntryResponse"];
export type AuditEntryItem = Schemas["AuditEntryResponse"];
export type BackendHealthEntry = Schemas["BackendPortHealthResponse"];
export type ConfigSnapshot = Schemas["ConfigResponse"];
export type CredentialFieldSpec = Schemas["CredentialFieldSpecResponse"];
export type PermissionPresetSpec = Schemas["PermissionPresetSpecResponse"];
export type ConnectorCatalogEntry = Schemas["ConnectorCatalogEntryResponse"];
export type AppViewSummary = Schemas["AppViewSummaryResponse"];
export type AppViewListResponse = Schemas["AppViewListResponse"];
export type ReadinessCheckDto = Schemas["ReadinessCheckResponse"];
export type ReadinessPillarDto = Schemas["ReadinessPillarResponse"];
export type ReadinessLevelSummaryDto = Schemas["ReadinessLevelSummaryResponse"];
export type ReadinessCustomSummaryDto = Schemas["ReadinessCustomSummaryResponse"];
export type CompanyReadinessReportDto = Schemas["CompanyReadinessResponse"];
export type AssignReadinessFixResponseDto = Schemas["AssignReadinessFixResponse"];
export type OperationalSignalItem = Schemas["OperationalSignalResponse"];
export type OperationalSignalListResponse = Schemas["OperationalSignalListResponse"];
export type ApprovalItem = Schemas["ApprovalItemResponse"];
export type ApprovalListResponse = Schemas["ApprovalListResponse"];
export type ApprovalDecideResponse = Schemas["ApprovalDecideResponse"];

export type LedgerAuthority = Schemas["ConnectorSummaryResponse"]["ledger_authority"];
export type ConnectorTargetBinding = Schemas["ConnectorTargetBindingSchema"];

export type ConfigPatchPayload = Omit<
  Schemas["ConfigPatchRequest"],
  "override_readiness_gate" | "override_reason"
> & {
  override_readiness_gate?: boolean;
  override_reason?: string | null;
};

export type RegisterConnectorPayload = Omit<
  Schemas["RegisterConnectorRequest"],
  | "ledger_authority"
  | "target_binding"
  | "auth_kind"
  | "inbound_mode"
  | "override_readiness_gate"
  | "override_reason"
> & {
  ledger_authority?: LedgerAuthority;
  target_binding?: Partial<ConnectorTargetBinding> | null;
  auth_kind?: Schemas["RegisterConnectorRequest"]["auth_kind"];
  inbound_mode?: Schemas["RegisterConnectorRequest"]["inbound_mode"];
  override_readiness_gate?: boolean;
  override_reason?: string | null;
};

export type ConnectorPatchPayload = Omit<
  Schemas["ConnectorPatchRequest"],
  "override_readiness_gate" | "override_reason"
> & {
  override_readiness_gate?: boolean;
  override_reason?: string | null;
};

export type ShiftItem = SchemaOmit<Schemas["ShiftItemResponse"], "no_op" | "session_scope"> & {
  no_op?: boolean;
  session_scope?: string;
};

export type RepoBranchItem = SchemaOmit<Schemas["RepoBranchResponse"], "merged"> & {
  merged?: boolean;
};

export type UsageRecordItem = SchemaOmit<
  Schemas["UsageRecordResponse"],
  "billing_mode" | "cached_tokens" | "peak_context_tokens" | "reasoning_tokens" | "request_count"
> & {
  agent_id?: string;
  shift_id?: string;
  recorded_at_ns?: number;
  billing_mode: "api_usage" | "subscription";
  cached_tokens?: number;
  peak_context_tokens?: number;
  reasoning_tokens?: number;
  request_count?: number;
};

export type ConnectorViewSpec = SchemaOmit<Schemas["ConnectorViewSpecResponse"], "layout"> & {
  layout: ViewLayout;
  ttl_seconds?: number;
};

export type ConnectorPresetManifest = SchemaOmit<
  Schemas["ConnectorPresetManifestResponse"],
  "agent_guide" | "auth_fields" | "permission_presets" | "default_target_binding"
> & {
  default_target_binding?: Partial<ConnectorTargetBinding>;
  agent_guide?: string;
  auth_fields: Array<
    SchemaOmit<CredentialFieldSpec, "description" | "kind" | "target"> & {
      description?: string;
      kind?: string;
      target: "secret_ref" | "webhook_secret_ref" | string;
    }
  >;
  permission_presets: PermissionPresetSpec[];
};

export type ConnectorItem = SchemaOmit<
  Schemas["ConnectorSummaryResponse"],
  | "target_binding"
  | "call_policy"
  | "config"
  | "secret_present"
  | "webhook_secret_present"
  | "views"
> & {
  target_binding?: Partial<ConnectorTargetBinding>;
  call_policy?: Schemas["ConnectorSummaryResponse"]["call_policy"];
  config?: Schemas["ConnectorSummaryResponse"]["config"];
  secret_present?: boolean;
  webhook_secret_present?: boolean;
  views: ConnectorViewSpec[];
};

export type ConnectorViewResponse = SchemaOmit<
  Schemas["ConnectorViewResponse"],
  "layout" | "cached_at_ns"
> & {
  connector: string;
  layout: ViewLayout;
  cached_at_ns: number;
};

export type AppViewRenderedBlock = SchemaOmit<
  Schemas["AppViewRenderedBlockResponse"],
  "layout" | "source_kind"
> & {
  layout: ViewLayout;
  source_kind: "connector_view" | "repo_file" | "core_metric";
};

export type AppViewRenderResponse = SchemaOmit<
  Schemas["AppViewRenderResponse"],
  "blocks" | "description"
> & {
  description?: string;
  blocks: AppViewRenderedBlock[];
};

// ---------------------------------------------------------------------------
// ActionGateway (`POST /v1/admin/actions/call`) & UI-only domain types
// ---------------------------------------------------------------------------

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

export interface ScorecardCoverage {
  status: "complete" | "partial" | "unknown";
  reasons?: string[];
  omitted_counts?: Record<string, number>;
}

export interface ScorecardThroughput {
  cycle_time_p50_s: number | null;
  cycle_time_p90_s: number | null;
  autonomy_ratio: number | null;
  board_elicitations: number;
  verified_outcomes: number;
  cost_per_verified_outcome_minor: number | null;
  deliverable_shelf_life_days: number | null;
}

export interface ScorecardIntentBucket {
  count: number;
  share: number;
  tokens: number;
  api_cost_minor: number;
}

export interface ScorecardStrategicOutput {
  by_intent: Record<string, ScorecardIntentBucket>;
  noise_ratio: number;
  charter_alignment_note: string;
}

export interface ScorecardInitiativeAttribution {
  work_id: string;
  title: string;
  unique_shift_count: number;
  tokens_total: number;
  api_cost_minor: number;
  outcome_status: string;
  children_done: number;
  children_total: number;
}

export interface ScorecardDailySpend {
  day: string;
  api_cost_minor: number;
  tokens_total: number;
}

export interface ScorecardOutcomeAttributionBucket {
  work_count: number;
  unique_shift_count: number;
  tokens_total: number;
  api_cost_minor: number;
}

export interface ScorecardAttribution {
  daily_cash_spend_minor: number;
  daily_spend_by_day: ScorecardDailySpend[];
  initiatives: ScorecardInitiativeAttribution[];
  outcome_attribution: Record<string, ScorecardOutcomeAttributionBucket>;
  coverage?: ScorecardCoverage;
}

export interface ScorecardRouterReasonRow {
  records: number;
  requests: number;
  input_tokens: number;
  output_tokens: number;
  cached_tokens: number;
  api_cost_minor: number;
  cache_hit_ratio: number | null;
}

export interface ScorecardRouterAndCache {
  cache_hit_ratio: number | null;
  total_cached_tokens: number;
  total_input_tokens: number;
  by_router_reason: Record<string, ScorecardRouterReasonRow>;
}

export interface CompanyScorecardResponse {
  window_days: number;
  since_ns: number;
  until_ns: number;
  scope: string;
  company_totals: ScorecardMetricsRow;
  by_agent: ScorecardMetricsRow[];
  coverage?: ScorecardCoverage;
  throughput?: ScorecardThroughput;
  strategic_output?: ScorecardStrategicOutput;
  attribution?: ScorecardAttribution;
  router_and_cache?: ScorecardRouterAndCache;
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
  meta: JsonObject;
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
  effect: "allow" | "deny" | "require_approval";
  action_pattern: string;
  resource_pattern: string;
  condition?: JsonObject;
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

export interface CompanyWidgetBlockSpec {
  id: string;
  title: string;
  layout: ViewLayout;
  span?: number;
  source:
    | {
        kind: "connector_view";
        connector: string;
        view_id: string;
        params?: JsonObject;
      }
    | { kind: "repo_file"; path: string; format?: "json" | "markdown" }
    | { kind: "core_metric"; metric: string; params?: JsonObject };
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

export interface SsePulseEvent {
  event_id: string;
  event_type: string;
  occurred_at_ns?: number;
  actor_id?: string;
  resource_ref?: string;
  source?: string;
  payload?: JsonObject;
}
