export type BoardRole = "board_viewer" | "board_control" | null;

export type ExecutionEnvironment = "agent_sandbox" | "paper" | "external_test" | "live";

export interface BoardAccess {
  bootstrap_locked: boolean;
  role: BoardRole;
  principal_id: string | null;
  binding_revision: number;
  bootstrap_challenge?: string;
}

export interface ResidentHealth {
  running: boolean;
  ticks_completed: number;
  runs_executed: number;
  triggers_enqueued: number;
  last_tick_at_ns: number | null;
  last_error: string | null;
  sleep_state: "awake" | "sleeping" | string;
  wake_count: number;
  last_wake_reason: string | null;
  last_good_tick_at_ns: number | null;
  recovered_runs_count: number;
}

export interface ControlPlaneMeta {
  control_plane_version: string;
  company_id: string;
  company_name?: string | null;
  charter_revision: string;
  founder_id: string | null;
  store_key: string;
  service_incarnation_id: string;
  schema_version: number;
  active_domains: string[];
  daemon_pid: number;
  event_seq: number;
  board_access: BoardAccess;
  pending_approvals_count: number;
  active_restrictions_count: number;
  supported_projections: string[];
  supported_commands: Record<string, string[]>;
  resident_health?: ResidentHealth | null;
}

export interface LocalPreferences {
  appearance?: "auto" | "light" | "dark";
  material?: "neutral" | "paper" | "mist";
  lastSeenSeq?: number;
  lastMessagesSeq?: number;
  sinceLastVisitDismissedSeq?: number;
  notificationsEnabled?: boolean;
}

export interface AuditEventItem {
  event_seq: number;
  company_id?: string;
  domain: string;
  entity_type: string;
  entity_id: string;
  event_type: string;
  recorded_at_ns: number;
}

export interface RestrictionItem {
  restriction_id: string;
  cause_category: string;
  scope_ref: string;
  restriction_revision: number;
  active: boolean;
  operator_releasable: boolean;
  reason: string;
  recorded_at_ns: number;
  cleared_at_ns: number | null;
  last_command_id: string | null;
}

export interface ContextRef {
  kind: string;
  id: string;
  label: string;
}

export type AskContext = ContextRef;

export type CommandLifecycle =
  | "idle"
  | "draft"
  | "submitting"
  | "unknown"
  | "accepted"
  | "applied"
  | "denied"
  | "not_found_retry_choice";

export interface LocalCommandIntent {
  company_id: string;
  principal_id?: string;
  command_id: string;
  command_type: string;
  contract_version: string;
  preconditions: Record<string, unknown>;
  payload: Record<string, unknown>;
  label: string;
  sent_ns: number;
}

export interface CommandReceiptResponse {
  status: "found" | "not_found";
  company_id: string;
  command_id: string;
  command_type?: string;
  state?: "accepted" | "applied" | "denied";
  disposition?: string;
  denial_code?: string | null;
  effective_revision?: number;
  recorded_at_ns?: number;
  peer_pid?: number;
  result?: Record<string, unknown>;
}

export interface HostRuntimeLoginChallenge {
  verification_url: string | null;
  user_code: string | null;
  started_at_ns: number;
  status_text: string | null;
}

export interface HostRuntimeProviderItem {
  provider: string;
  label: string;
  kind: "local_cli" | "remote_api";
  default_model: string;
  suggested_models: string[];
  sandbox_backend: string;
  install_hint: string;
  updated_at_ns: number | null;
  isolated_home: string | null;
  installed: boolean;
  executable_path: string | null;
  executable_override: string | null;
  detected_version: string | null;
  auth_state:
    | "signed_in"
    | "signed_out"
    | "login_pending"
    | "not_installed"
    | "configured"
    | "unconfigured";
  auth_detail: string;
  login_challenge: HostRuntimeLoginChallenge | null;
  credential_handle_ref: string | null;
  key_hint: string | null;
  ready: boolean;
}

export interface HostRuntimeProvidersSnapshot {
  isolation_policy: string;
  runtime_root: string;
  providers: HostRuntimeProviderItem[];
}
