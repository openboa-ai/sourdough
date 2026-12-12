import type { components } from "./schema.d.ts";

export type JsonPrimitive = string | number | boolean | null;
export type JsonValue = JsonPrimitive | readonly JsonValue[] | JsonObject;
export interface JsonObject {
  readonly [key: string]: JsonValue;
}

export type PresenceState = "waiting_on_you" | "working" | "quiet";
export type CompanySummary = components["schemas"]["CompanySummaryDto"];
export type CompanyPolicyDto = components["schemas"]["CompanyPolicy"];
export type CreateCompanyResponse = components["schemas"]["CreateCompanyResponse"];
export type StepUpChallengeResponse = components["schemas"]["StepUpChallengeResponse"];

export interface ApiErrorBody {
  readonly code: string;
  readonly message: string;
  readonly retryable: boolean;
  readonly remediation: string | null;
  readonly trace_id: string;
}

export interface SovereignQueueItem {
  readonly kind: string;
  readonly id: string;
  readonly summary: string;
  readonly task_id?: string;
  readonly stop_kind?: string;
  readonly action_kind?: string;
  readonly required_role?: string;
  readonly expires_at?: string;
  readonly action_risk?: string;
  readonly amount_micros?: number | null;
}

export interface VitalSignReading {
  readonly value: number | null;
  readonly sample_size: number;
}

export interface VitalSignsSummary {
  readonly window_start_at: string;
  readonly window_end_at: string;
  readonly coverage_complete: boolean;
  readonly autonomous_completion_rate: VitalSignReading;
  readonly human_interrupt_rate: VitalSignReading;
  readonly stability_rate: VitalSignReading;
  readonly verified_outcomes_per_usd: VitalSignReading;
}

export interface BudgetSummary {
  readonly utc_date: string;
  readonly utc_month: string;
  readonly daily_budget_micros: number;
  readonly daily_spent_micros: number;
  readonly daily_reserved_micros: number;
  readonly monthly_budget_micros: number | null;
  readonly monthly_spent_micros: number;
  readonly monthly_reserved_micros: number;
  readonly daily_financial_limit_micros: number;
  readonly daily_autonomous_financial_spent_micros: number;
  readonly monthly_financial_limit_micros: number | null;
  readonly monthly_autonomous_financial_spent_micros: number;
  readonly daily_approved_financial_spent_micros: number;
}

export interface BriefingOutcomeItem {
  readonly task_id: string;
  readonly title: string;
  readonly rollback_ref: string | null;
  readonly reverted_at: string | null;
  readonly checks_executed: number;
  readonly checks_passed: number;
  readonly completed_at: string;
}

export interface FindingItem {
  readonly finding_id: string;
  readonly kind: string;
  readonly title: string;
  readonly summary: string;
  readonly evidence_refs: readonly string[];
  readonly status?: string;
  readonly created_at: string;
}

export interface BriefingResponse {
  readonly presence: PresenceState;
  readonly presence_reasons: readonly string[];
  readonly sovereign_queue: readonly SovereignQueueItem[];
  readonly queue_truncated?: boolean;
  readonly since: string;
  readonly as_of: string;
  readonly last_visited_at: string | null;
  readonly check_verified_merges: readonly BriefingOutcomeItem[];
  readonly unchecked_merges: readonly BriefingOutcomeItem[];
  readonly zero_diff_completions: readonly BriefingOutcomeItem[];
  readonly learning_merges: readonly BriefingOutcomeItem[];
  readonly done_tasks_truncated?: boolean;
  readonly open_findings: readonly FindingItem[];
  readonly open_findings_truncated?: boolean;
  readonly budget: BudgetSummary;
  readonly vital_signs: VitalSignsSummary;
}

export interface AgentItem {
  readonly agent_id: string;
  readonly slug: string;
  readonly name: string;
  readonly role_summary: string;
  readonly model_preference: string;
  readonly sandbox_image: string | null;
  readonly status: string;
  readonly version: number;
  readonly created_at: string;
}

export interface TaskItem {
  readonly task_id: string;
  readonly parent_task_id: string | null;
  readonly owner_agent_id: string;
  readonly priority_lane: number;
  readonly title: string;
  readonly description: string;
  readonly status: string;
  readonly git_branch: string;
  readonly rollback_ref: string | null;
  readonly reverted_at: string | null;
  readonly revert_reason: string | null;
  readonly human_interventions_count: number;
  readonly version: number;
  readonly created_at: string;
  readonly completed_at: string | null;
}

export interface SessionItem {
  readonly session_id: string;
  readonly task_id: string;
  readonly agent_id: string;
  readonly priority_lane: number;
  readonly isolation_scope: string;
  readonly status: string;
  readonly turn_count: number;
  readonly cost_micros: number;
  readonly last_event_seq: number;
  readonly created_at: string;
}

export interface SessionEventItem {
  readonly session_id: string;
  readonly event_seq: number;
  readonly event_type: string;
  readonly provenance: string;
  readonly payload: JsonObject;
  readonly cost_micros: number;
  readonly created_at: string;
}

export interface TriggerItem {
  readonly trigger_id: string;
  readonly owner_agent_id: string;
  readonly priority_lane: number;
  readonly kind: string;
  readonly status: string;
  readonly paused_reason: string | null;
  readonly fires_today: number;
  readonly consecutive_failures: number;
  readonly next_fire_at: string | null;
  readonly version: number;
}

export interface ProposalItem {
  readonly proposal_id: string;
  readonly task_id: string;
  readonly session_id: string;
  readonly stop_kind: string;
  readonly action_kind: string;
  readonly required_role: string;
  readonly summary: string;
  readonly proposed_action: JsonObject;
  readonly payload_sha256: string;
  readonly status: string;
  readonly fulfillment_status: string | null;
  readonly resolution_note: string | null;
  readonly expires_at: string;
  readonly resolved_at: string | null;
  readonly created_at: string;
}

export interface ProposalPage {
  readonly items: readonly ProposalItem[];
  readonly next_cursor: string | null;
  readonly has_more: boolean;
}

export interface ExternalActionItem {
  readonly external_action_id: string;
  readonly session_id: string;
  readonly connector_id: string | null;
  readonly action_risk: string;
  readonly window_date: string;
  readonly amount_micros: number | null;
  readonly status: string;
  readonly upstream_ref: string | null;
  readonly created_at: string;
}

export interface AuditItem {
  readonly audit_id: string;
  readonly actor_type: string;
  readonly actor_id: string;
  readonly event_name: string;
  readonly action_risk: string | null;
  readonly target_ref: string | null;
  readonly outcome: string;
  readonly trace_id: string;
  readonly created_at: string;
}

export interface ConnectorItem {
  readonly connector_id: string;
  readonly slug: string;
  readonly kind: string;
  readonly status: string;
  readonly version: number;
}

export interface MemberItem {
  readonly member_id: string;
  readonly display_name: string;
  readonly role: string;
  readonly status: string;
  readonly last_visited_at: string | null;
}

export interface DeviceItem {
  readonly device_id: string;
  readonly member_id: string;
  readonly name: string;
  readonly kind: string;
  readonly key_fingerprint_sha256: string;
  readonly step_up_capable: boolean;
  readonly revoked_at: string | null;
}

export interface SecretItem {
  readonly secret_id: string;
  readonly name: string;
  readonly connector_id: string | null;
  readonly status: string;
  readonly version: number;
  readonly revoked_at: string | null;
}

export interface WorkspaceTreeEntry {
  readonly path: string;
  readonly mode: number;
  readonly size_bytes: number;
  readonly blob_sha: string;
}

export interface WorkspaceFileData {
  readonly ref: string;
  readonly path: string;
  readonly head_commit_sha: string | null;
  readonly content: string;
  readonly size_bytes: number;
}

export interface WorkspaceSearchHit {
  readonly path: string;
  readonly line_number: number;
  readonly snippet: string;
  readonly score: number;
  readonly expired: boolean;
}

export interface PolicyEnvelope {
  readonly company_id: string;
  readonly version: number;
  readonly policy: CompanyPolicyDto;
}

export function isPlainObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function readString(obj: JsonObject, key: string, fallback = ""): string {
  const val = obj[key];
  return typeof val === "string" ? val : fallback;
}

export function readOptString(obj: JsonObject, key: string): string | null {
  const val = obj[key];
  return typeof val === "string" ? val : null;
}

export function readNumber(obj: JsonObject, key: string, fallback = 0): number {
  const val = obj[key];
  return typeof val === "number" && Number.isFinite(val) ? val : fallback;
}

export function readOptNumber(obj: JsonObject, key: string): number | null {
  const val = obj[key];
  return typeof val === "number" && Number.isFinite(val) ? val : null;
}

export function readBool(obj: JsonObject, key: string, fallback = false): boolean {
  const val = obj[key];
  return typeof val === "boolean" ? val : fallback;
}

export function readStringList(obj: JsonObject, key: string): readonly string[] {
  const val = obj[key];
  if (!Array.isArray(val)) return [];
  const out: string[] = [];
  for (const item of val) {
    if (typeof item === "string") out.push(item);
  }
  return out;
}

export function readObjectList(obj: JsonObject, key: string): readonly JsonObject[] {
  const val = obj[key];
  if (!Array.isArray(val)) return [];
  const out: JsonObject[] = [];
  for (const item of val) {
    if (isPlainObject(item)) out.push(item);
  }
  return out;
}

export function parsePresence(raw: string): PresenceState {
  if (raw === "waiting_on_you") return "waiting_on_you";
  if (raw === "working") return "working";
  return "quiet";
}
