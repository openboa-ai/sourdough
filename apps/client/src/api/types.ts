import {
  AGENT_STATUSES,
  type AgentSummaryResponse,
  type BriefingResponse,
  COMPANY_STATUSES,
  FULFILLMENT_STATUSES,
  PRESENCE_STATES,
  PROPOSAL_ACTION_KINDS,
  PROPOSAL_STATUSES,
  type ProposalResponse,
  STOP_KINDS,
  WORK_PRIORITIES,
  WORK_STATUSES,
  type WorkPriority,
  type WorkSummaryResponse,
} from "./schema.generated.ts";

export type {
  AgentSummaryResponse as AgentSummaryItem,
  BriefingResponse as BriefingSnapshot,
  CompletedWorkSummaryResponse as CompletedWorkSummary,
  CreateWorkRequest as CreateWorkInput,
  PresenceState,
  ProposalResponse as ProposalRecord,
  ResolveProposalRequest as ResolveProposalInput,
  StopKind,
  WorkStatus,
  WorkSummaryResponse as WorkSummary,
} from "./schema.generated.ts";

export interface ControlPlaneEvent {
  readonly event_id: string;
  readonly cursor_id: string | null;
  readonly event_type: string;
  readonly occurred_at: string;
  readonly summary: string;
}

const isObj = (v: unknown): v is Record<string, unknown> =>
  typeof v === "object" && v !== null && !Array.isArray(v);

function str(o: Record<string, unknown>, k: string): string {
  const v = o[k];
  if (typeof v !== "string") {
    throw new Error(`Expected string field '${k}'.`);
  }
  return v;
}

function optStr(o: Record<string, unknown>, k: string): string | null {
  const v = o[k];
  if (v === null || v === undefined) {
    return null;
  }
  if (typeof v !== "string") {
    throw new Error(`Expected nullable string field '${k}'.`);
  }
  return v;
}

function int(o: Record<string, unknown>, k: string): number {
  const v = o[k];
  if (typeof v !== "number" || !Number.isInteger(v)) {
    throw new Error(`Expected integer field '${k}'.`);
  }
  return v;
}

function pick<T extends string | number>(v: unknown, allowed: readonly T[], label: string): T {
  const found = allowed.find((item) => item === v);
  if (found === undefined) {
    throw new Error(`Unsupported ${label}: ${String(v)}`);
  }
  return found;
}

/** Validate one proposal record against the generated `ProposalResponse` contract. */
export function parseProposalRecord(raw: unknown): ProposalResponse {
  if (!isObj(raw)) {
    throw new Error("Proposal payload must be an object.");
  }
  return {
    proposal_id: str(raw, "proposal_id"),
    work_id: optStr(raw, "work_id"),
    run_id: optStr(raw, "run_id"),
    agent_id: optStr(raw, "agent_id"),
    external_action_id: optStr(raw, "external_action_id"),
    dedup_key: optStr(raw, "dedup_key"),
    stop_kind: pick(str(raw, "stop_kind"), STOP_KINDS, "stop kind"),
    action_kind: pick(str(raw, "action_kind"), PROPOSAL_ACTION_KINDS, "action kind"),
    title: str(raw, "title"),
    summary: str(raw, "summary"),
    payload_sha256: str(raw, "payload_sha256"),
    payload_json: str(raw, "payload_json"),
    status: pick(str(raw, "status"), PROPOSAL_STATUSES, "proposal status"),
    resolution_note: optStr(raw, "resolution_note"),
    fulfillment_status: pick(str(raw, "fulfillment_status"), FULFILLMENT_STATUSES, "fulfillment"),
    created_at: str(raw, "created_at"),
    resolved_at: optStr(raw, "resolved_at"),
  };
}

/** Validate `GET /api/v1/briefing` against the generated `BriefingResponse` contract. */
export function parseBriefingSnapshot(raw: unknown): BriefingResponse {
  if (!isObj(raw)) {
    throw new Error("Briefing response must be a JSON object.");
  }
  const { pending_proposals: props, completed_work: done, counts, spend } = raw;
  if (!Array.isArray(props) || !Array.isArray(done)) {
    throw new Error("Briefing arrays missing.");
  }
  if (!isObj(counts) || !isObj(spend)) {
    throw new Error("Briefing counts or spend missing.");
  }
  return {
    company_id: str(raw, "company_id"),
    company_name: str(raw, "company_name"),
    status: pick(str(raw, "status"), COMPANY_STATUSES, "company status"),
    pause_reason: optStr(raw, "pause_reason"),
    presence: pick(str(raw, "presence"), PRESENCE_STATES, "presence state"),
    pending_proposals: props.map(parseProposalRecord),
    completed_work: done.map((item) => {
      if (!isObj(item)) {
        throw new Error("Completed work entry must be an object.");
      }
      return {
        work_id: str(item, "work_id"),
        title: str(item, "title"),
        completed_at: optStr(item, "completed_at"),
      };
    }),
    counts: {
      running: int(counts, "running"),
      waiting: int(counts, "waiting"),
      open_board: int(counts, "open_board"),
    },
    spend: {
      day_key: str(spend, "day_key"),
      month_key: str(spend, "month_key"),
      daily_spent_micros: int(spend, "daily_spent_micros"),
      monthly_spent_micros: int(spend, "monthly_spent_micros"),
      financial_committed_micros: int(spend, "financial_committed_micros"),
    },
  };
}

/** Validate `GET /api/v1/work` against `WorkListResponse`. */
export function parseWorkList(raw: unknown): readonly WorkSummaryResponse[] {
  if (!isObj(raw) || !Array.isArray(raw.items)) {
    throw new Error("Work list payload missing items array.");
  }
  return raw.items.map((item) => {
    if (!isObj(item)) {
      throw new Error("Work list entry must be an object.");
    }
    return {
      work_id: str(item, "work_id"),
      title: str(item, "title"),
      status: pick(str(item, "status"), WORK_STATUSES, "work status"),
      agent_id: optStr(item, "agent_id"),
      priority: pick<WorkPriority>(int(item, "priority"), WORK_PRIORITIES, "work priority"),
      updated_at: str(item, "updated_at"),
      completed_at: optStr(item, "completed_at"),
    };
  });
}

/** Validate `GET /api/v1/agents` against `AgentListResponse`. */
export function parseAgentList(raw: unknown): readonly AgentSummaryResponse[] {
  if (!isObj(raw) || !Array.isArray(raw.items)) {
    throw new Error("Agent list payload missing items array.");
  }
  return raw.items.map((item) => {
    if (!isObj(item)) {
      throw new Error("Agent list entry must be an object.");
    }
    return {
      agent_id: str(item, "agent_id"),
      slug: str(item, "slug"),
      name: str(item, "name"),
      status: pick(str(item, "status"), AGENT_STATUSES, "agent status"),
      harness: str(item, "harness"),
      model: str(item, "model"),
    };
  });
}

function formatPayloadValue(value: unknown): string {
  const text = typeof value === "object" && value !== null ? JSON.stringify(value) : String(value);
  return text.length > 80 ? `${text.slice(0, 77)}...` : text;
}

/** Parse one SSE event frame emitted by `GET /api/v1/events`. */
export function parseEventEnvelope(eventId: string, rawJson: string): ControlPlaneEvent | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(rawJson);
  } catch {
    return null;
  }
  if (!isObj(parsed)) {
    return null;
  }
  const eventType = typeof parsed.event_type === "string" ? parsed.event_type : "event";
  const occurredAt = typeof parsed.occurred_at === "string" ? parsed.occurred_at : "";
  const payload = isObj(parsed.payload) ? parsed.payload : {};
  const summary = Object.entries(payload)
    .slice(0, 3)
    .map(([k, v]) => `${k}=${formatPayloadValue(v)}`)
    .join(" · ");
  const cursorId = /^\d+$/.test(eventId) ? eventId : null;
  return {
    event_id: eventId || `${eventType}:${occurredAt}`,
    cursor_id: cursorId,
    event_type: eventType,
    occurred_at: occurredAt,
    summary: summary || eventType,
  };
}
