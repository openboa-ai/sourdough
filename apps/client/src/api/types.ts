export type CompanyStatus = "active" | "paused";
export type PresenceState = "waiting_on_you" | "working" | "quiet";
export type StopKind =
  | "financial_threshold"
  | "authority_expansion"
  | "irreversible_external"
  | "unresolvable_deadlock";
export type ProposalActionKind = "external_action" | "decision";
export type ProposalStatus =
  | "pending"
  | "approved"
  | "steered"
  | "rejected"
  | "reconciled"
  | "superseded";

export interface ProposalRecord {
  readonly proposal_id: string;
  readonly work_id: string | null;
  readonly stop_kind: StopKind;
  readonly action_kind: ProposalActionKind;
  readonly title: string;
  readonly summary: string;
  readonly payload_json: string;
  readonly payload_sha256: string;
  readonly status: ProposalStatus;
  readonly created_at: string;
  readonly resolved_at: string | null;
}

export interface CompletedWorkSummary {
  readonly work_id: string;
  readonly title: string;
  readonly completed_at: string | null;
}

export interface BriefingCounts {
  readonly running: number;
  readonly waiting: number;
  readonly open_board: number;
}

export interface BriefingSpend {
  readonly day_key: string;
  readonly month_key: string;
  readonly daily_spent_micros: number;
  readonly monthly_spent_micros: number;
  readonly financial_committed_micros: number;
}

export interface BriefingSnapshot {
  readonly company_id: string;
  readonly company_name: string;
  readonly status: CompanyStatus;
  readonly pause_reason: string | null;
  readonly presence: PresenceState;
  readonly pending_proposals: readonly ProposalRecord[];
  readonly completed_work: readonly CompletedWorkSummary[];
  readonly counts: BriefingCounts;
  readonly spend: BriefingSpend;
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function readString(obj: Record<string, unknown>, key: string): string {
  const val = obj[key];
  if (typeof val !== "string") {
    throw new Error(`Expected string field '${key}'.`);
  }
  return val;
}

function readNullableString(obj: Record<string, unknown>, key: string): string | null {
  const val = obj[key];
  if (val === null || val === undefined) {
    return null;
  }
  if (typeof val !== "string") {
    throw new Error(`Expected nullable string field '${key}'.`);
  }
  return val;
}

function readInt(obj: Record<string, unknown>, key: string): number {
  const val = obj[key];
  if (typeof val !== "number" || !Number.isInteger(val)) {
    throw new Error(`Expected integer field '${key}'.`);
  }
  return val;
}

function parseEnum<T extends string>(value: string, allowed: readonly T[], label: string): T {
  for (const item of allowed) {
    if (item === value) {
      return item;
    }
  }
  throw new Error(`Unsupported ${label}: ${value}`);
}

const COMPANY_STATUSES = ["active", "paused"] as const;
const PRESENCE_STATES = ["waiting_on_you", "working", "quiet"] as const;
const STOP_KINDS = [
  "financial_threshold",
  "authority_expansion",
  "irreversible_external",
  "unresolvable_deadlock",
] as const;
const ACTION_KINDS = ["external_action", "decision"] as const;
const PROPOSAL_STATUSES = [
  "pending",
  "approved",
  "steered",
  "rejected",
  "reconciled",
  "superseded",
] as const;

/** Parse one proposal record returned by Control Plane endpoints. */
export function parseProposalRecord(raw: unknown): ProposalRecord {
  if (!isObject(raw)) {
    throw new Error("Proposal payload must be an object.");
  }
  return {
    proposal_id: readString(raw, "proposal_id"),
    work_id: readNullableString(raw, "work_id"),
    stop_kind: parseEnum(readString(raw, "stop_kind"), STOP_KINDS, "stop kind"),
    action_kind: parseEnum(readString(raw, "action_kind"), ACTION_KINDS, "proposal action kind"),
    title: readString(raw, "title"),
    summary: readString(raw, "summary"),
    payload_json: readString(raw, "payload_json"),
    payload_sha256: readString(raw, "payload_sha256"),
    status: parseEnum(readString(raw, "status"), PROPOSAL_STATUSES, "proposal status"),
    created_at: readString(raw, "created_at"),
    resolved_at: readNullableString(raw, "resolved_at"),
  };
}

/** Parse the `$0`-LLM Briefing payload from `GET /api/v1/briefing`. */
export function parseBriefingSnapshot(raw: unknown): BriefingSnapshot {
  if (!isObject(raw)) {
    throw new Error("Briefing response must be a JSON object.");
  }
  const { pending_proposals: rawProps, completed_work: rawDone, counts, spend } = raw;
  if (!Array.isArray(rawProps) || !Array.isArray(rawDone)) {
    throw new Error("Briefing arrays missing.");
  }
  if (!isObject(counts) || !isObject(spend)) {
    throw new Error("Briefing counts or spend missing.");
  }
  return {
    company_id: readString(raw, "company_id"),
    company_name: readString(raw, "company_name"),
    status: parseEnum(readString(raw, "status"), COMPANY_STATUSES, "company status"),
    pause_reason: readNullableString(raw, "pause_reason"),
    presence: parseEnum(readString(raw, "presence"), PRESENCE_STATES, "presence state"),
    pending_proposals: rawProps.map(parseProposalRecord),
    completed_work: rawDone.map((item) => {
      if (!isObject(item)) {
        throw new Error("Completed work entry must be an object.");
      }
      return {
        work_id: readString(item, "work_id"),
        title: readString(item, "title"),
        completed_at: readNullableString(item, "completed_at"),
      };
    }),
    counts: {
      running: readInt(counts, "running"),
      waiting: readInt(counts, "waiting"),
      open_board: readInt(counts, "open_board"),
    },
    spend: {
      day_key: readString(spend, "day_key"),
      month_key: readString(spend, "month_key"),
      daily_spent_micros: readInt(spend, "daily_spent_micros"),
      monthly_spent_micros: readInt(spend, "monthly_spent_micros"),
      financial_committed_micros: readInt(spend, "financial_committed_micros"),
    },
  };
}
