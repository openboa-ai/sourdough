import type { AgentVariant, GazeState } from "@openboa/yogurt";
import type { AgentSandboxPortfolioDetail } from "./trading";

export interface AgentSandboxActivitySummary {
  account_id: string;
  currency: string;
  fill_count: number;
  open_positions_count: number;
  cash_minor_units: number;
  gross_exposure_minor_units: number;
}

export type AgentWaitingOn =
  | {
      kind: "peer";
      agent_id: string;
      agent_name: string;
      request_id: string;
      question: string;
    }
  | {
      kind: "board";
      question_id: string;
      title: string;
    };

export interface AgentNodeItem {
  agent_id: string;
  display_name: string;
  role_label: string;
  is_ceo: boolean;
  avatar_variant: AgentVariant;
  avatar_state: GazeState;
  live_status: string;
  waiting_on?: AgentWaitingOn | null;
  archived: boolean;
  current_task: string;
  active_run: {
    run_id: string;
    work_item_id: string;
    duty_kind: string;
    status: string;
    fencing_token: number;
    budget_ceiling_minor: number;
    updated_at_ns: number;
  } | null;
  monthly_budget_minor: number;
  private_draft_count: number;
  published_count: number;
  grant_scope: string;
  sandbox_authorized?: boolean;
  sandbox_activity?: AgentSandboxActivitySummary | null;
}

export interface AgentEdgeItem {
  edge_id: string;
  source_agent_id: string;
  target_agent_id: string;
  kind: "peer_request" | "handoff" | "channel";
  state: string;
  active?: boolean;
  label: string;
  latest_preview?: string;
  latest_sender_name?: string;
  message_count?: number;
  channel_id: string;
  updated_at_ns: number;
}

export interface AgentQueueEnvelopeItem {
  envelope_id: string;
  agent_id: string;
  source_kind: string;
  priority_tier: number;
  state: string;
  trigger_id?: string | null;
  resource_ref: string;
  attempt_count: number;
  next_attempt_at_ns: number;
  run_id?: string | null;
  fencing_token?: number | null;
  last_error?: string | null;
  created_at_ns: number;
  updated_at_ns: number;
}

export interface ArmedTriggerItem {
  trigger_id: string;
  target_agent_id: string;
  trigger_kind: "timer" | "event" | string;
  rule_revision: number;
  enabled: number;
  topic_pattern?: string | null;
  resource_filter?: string | null;
  next_fire_at_ns?: number | null;
  interval_ns?: number | null;
  cooldown_ns?: number | null;
  max_fires?: number | null;
  fire_count: number;
  misfire_policy: string;
  overlap_policy: string;
  label: string;
}

export interface CompanyControlSummary {
  operational_status: "live" | "paused";
  active_pauses: Array<{
    pause_id?: string;
    restriction_id: string;
    cause_category: string;
    scope_ref: string;
    revision?: number;
    restriction_revision: number;
    reason: string;
    active: boolean;
  }>;
  per_agent_controls_allowed: false;
}

export interface AgentsGraphProjection {
  projection: string;
  company_id: string;
  as_of_ns: number;
  event_seq: number;
  default_view_mode: "graph" | "list";
  company_control?: CompanyControlSummary;
  roles_summary?: Array<{ role_id: string; name: string; action_count: number }>;
  agent_queues?: AgentQueueEnvelopeItem[];
  armed_triggers?: ArmedTriggerItem[];
  nodes: AgentNodeItem[];
  edges: AgentEdgeItem[];
}

export interface AgentRuntimeBindingItem {
  provider: string;
  model: string;
  revision: string;
  sandbox_backend: string;
  profile_id: string;
  updated_at_ns: number;
}

export interface AgentResponsibilityItem {
  responsibility_id: string;
  duty_kind: string;
  remit: string;
  status: string;
  consecutive_noops: number;
  cooldown_until_ns: number;
  window_started_ns: number;
  window_wakes: number;
  updated_at_ns: number;
}

export interface AgentActiveMethodItem {
  delta_id?: string;
  method_id: string;
  method_id_redacted?: boolean;
  revision_sha256: string;
  item_kind?: string;
  target_kind?: string;
  audience_scope: string;
  audience_target_id?: string | null;
  activation_seq?: number;
  parent_method_ids?: string[];
  body_text?: string | null;
  body_redacted?: boolean;
  body_digest?: string;
  trigger_spec?: Record<string, unknown>;
}

export interface AgentWorkDecisionItem {
  decision_id: string;
  work_item_id: string;
  run_id: string;
  action_id: string;
  action_id_redacted?: boolean;
  action_kind: string;
  action_kind_redacted?: boolean;
  evidence_refs: Array<Record<string, unknown>>;
  evidence_digest: string;
  rationale: string | null;
  rationale_redacted?: boolean;
  rationale_digest: string;
  next_condition_id: string | null;
  active_snapshot_id: string | null;
  decision_at_ns: number;
}

export interface AgentEpisodeItem {
  episode_id: string;
  work_item_id: string;
  run_id: string;
  duty_kind: string;
  outcome_status: string;
  active_snapshot_id: string | null;
  summary_text: string;
  summary_redacted?: boolean;
  summary_digest: string;
  tool_calls_count: number;
  input_tokens: number;
  output_tokens: number;
  cost_minor_units: number;
  recorded_at_ns: number;
}

export interface AgentDreamingSummary {
  total_runs: number;
  completed_runs: number;
  failed_runs: number;
  last_run_id: string | null;
  last_status: string | null;
  last_run_at_ns: number | null;
  last_outcome: Record<string, unknown> | null;
  recent_runs_count: number;
}

export interface AgentDetailProjection {
  projection: string;
  company_id: string;
  as_of_ns: number;
  event_seq: number;
  company_control?: CompanyControlSummary;
  agent_queue?: AgentQueueEnvelopeItem[];
  armed_triggers?: ArmedTriggerItem[];
  active_grants?: Array<{
    grant_id: string;
    role_name?: string | null;
    action_pattern?: string | null;
    resource_pattern: string;
    expires_at_ns?: number | null;
  }>;
  profile: AgentNodeItem & {
    execution_profile: string;
    grant_id: string | null;
    archive_reason: string | null;
    onboarding_state: string | null;
    onboarding_purpose: string | null;
    onboarding_attempts: number;
    allocated_turns: number | null;
  };
  sandbox_authorized?: boolean;
  agent_sandbox?: AgentSandboxPortfolioDetail | null;
  runtime_binding?: AgentRuntimeBindingItem | null;
  responsibilities?: AgentResponsibilityItem[];
  dreaming_summary?: AgentDreamingSummary | null;
  active_methods?: AgentActiveMethodItem[];
  active_snapshot_id?: string | null;
  armed_conditions?: Array<{
    condition_id: string;
    trigger_kind: string;
    due_at_ns: number | null;
    source_identity: string | null;
    status: string;
    condition_revision?: number;
    responsibility_id?: string | null;
    work_item_id?: string | null;
    cooldown_ns?: number;
    max_fires?: number | null;
    fire_count?: number;
  }>;
  desk_workspace: {
    execution_profile: string;
    runtime_binding?: AgentRuntimeBindingItem | null;
    desk_manifest_revision: string | null;
    private_draft_count: number;
    private_draft_notice: string;
    published_count: number;
    work_run_count: number;
  };
  authority_budget: {
    grant_id: string | null;
    grant_scope: string;
    can_hire: boolean;
    hiring_slots: number | null;
    hiring_turns: number | null;
    monthly_budget_minor: number;
    allocated_turns: number | null;
    prohibitions: string[];
  };
  tabs: {
    work_activity: Array<{
      run_id: string;
      work_item_id: string;
      duty_kind: string;
      status: string;
      fencing_token: number;
      budget_ceiling_minor: number;
      outcome: Record<string, unknown> | null;
      created_at_ns: number;
      updated_at_ns: number;
    }>;
    work_items: Array<{
      work_item_id: string;
      duty_kind: string;
      state: string;
      source_kind: string;
      source_id: string;
      payload: Record<string, unknown>;
      attempt_count?: number;
      next_retry_at_ns?: number | null;
      updated_at_ns: number;
    }>;
    conditions: Array<{
      condition_id: string;
      trigger_kind: string;
      due_at_ns: number | null;
      source_identity: string | null;
      status: string;
      condition_revision?: number;
      responsibility_id?: string | null;
      work_item_id?: string | null;
      cooldown_ns?: number;
      max_fires?: number | null;
      fire_count?: number;
    }>;
    armed_conditions?: Array<{
      condition_id: string;
      trigger_kind: string;
      due_at_ns: number | null;
      source_identity: string | null;
      status: string;
      condition_revision?: number;
      responsibility_id?: string | null;
      work_item_id?: string | null;
      cooldown_ns?: number;
      max_fires?: number | null;
      fire_count?: number;
    }>;
    responsibilities?: AgentResponsibilityItem[];
    work_decisions?: AgentWorkDecisionItem[];
    agent_episodes?: AgentEpisodeItem[];
    interactions_and_talks: Array<{
      message_id: string;
      project_id: string;
      sender_id: string;
      sender_name: string;
      sender_role: string;
      body: string;
      asset_id: string | null;
      audience: string[];
    }>;
    published_reports: Array<{
      asset_id: string;
      project_id: string;
      work_item_id: string;
      audience: string[];
      content: string;
    }>;
    peer_requests: Array<{
      request_id: string;
      direction: string;
      requester_agent_id: string;
      requester_name: string;
      recipient_agent_id: string;
      recipient_name: string;
      project_id: string | null;
      question: string;
      expected_decision: string;
      state: string;
      response: Record<string, unknown> | null;
      created_at_ns: number;
      hop_count?: number;
      chain_depth?: number;
      root_work_item_id?: string | null;
      delegation_path_length?: number;
    }>;
    handoffs: Array<{
      offer_id: string;
      direction: string;
      sender_id: string;
      sender_name: string;
      recipient_id: string;
      recipient_name: string;
      asset_id: string;
      expected_result: string;
      state: "offered" | "accepted" | "declined" | "expired" | "withdrawn" | string;
      accepted: boolean;
      expires_at: number;
      successor_work_item_id: string | null;
    }>;
  };
}
