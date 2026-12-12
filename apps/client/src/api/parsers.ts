import {
  type ApiErrorBody,
  type BriefingOutcomeItem,
  type BriefingResponse,
  type BudgetSummary,
  type CompanySummary,
  type FindingItem,
  isPlainObject,
  type JsonObject,
  type ProposalItem,
  parsePresence,
  readBool,
  readNumber,
  readObjectList,
  readOptNumber,
  readOptString,
  readString,
  readStringList,
  type SovereignQueueItem,
  type VitalSignReading,
} from "./types";

export function parseErrorBody(raw: unknown, fallbackStatus: number): ApiErrorBody {
  if (isPlainObject(raw) && isPlainObject(raw.error)) {
    const err = raw.error;
    return {
      code: readString(err, "code", `http_${fallbackStatus}`),
      message: readString(err, "message", `Request failed with HTTP ${fallbackStatus}`),
      retryable: readBool(err, "retryable", fallbackStatus >= 500),
      remediation: readOptString(err, "remediation"),
      trace_id: readString(err, "trace_id", ""),
    };
  }
  return {
    code: `http_${fallbackStatus}`,
    message: `Request failed with HTTP ${fallbackStatus}`,
    retryable: fallbackStatus >= 500,
    remediation: null,
    trace_id: "",
  };
}

export function parseCompanySummary(raw: JsonObject): CompanySummary {
  return {
    company_id: readString(raw, "company_id"),
    slug: readString(raw, "slug"),
    name: readString(raw, "name"),
    status: readString(raw, "status", "active") === "deleted" ? "deleted" : "active",
    paused: readBool(raw, "paused"),
    node_public_key_ed25519: readString(raw, "node_public_key_ed25519"),
    node_id: readString(raw, "node_id"),
    relay_url: readOptString(raw, "relay_url"),
    presence: parsePresence(readString(raw, "presence", "quiet")),
    presence_reasons: [...readStringList(raw, "presence_reasons")],
    version: readNumber(raw, "version", 1),
    created_at: readString(raw, "created_at"),
    updated_at: readString(raw, "updated_at"),
  };
}

export function parseVitalReading(raw: JsonObject, key: string): VitalSignReading {
  const sub = raw[key];
  if (!isPlainObject(sub)) return { value: null, sample_size: 0 };
  return {
    value: readOptNumber(sub, "value"),
    sample_size: readNumber(sub, "sample_size", 0),
  };
}

export function parseBudget(raw: JsonObject): BudgetSummary {
  return {
    utc_date: readString(raw, "utc_date"),
    utc_month: readString(raw, "utc_month"),
    daily_budget_micros: readNumber(raw, "daily_budget_micros"),
    daily_spent_micros: readNumber(raw, "daily_spent_micros"),
    daily_reserved_micros: readNumber(raw, "daily_reserved_micros"),
    monthly_budget_micros: readOptNumber(raw, "monthly_budget_micros"),
    monthly_spent_micros: readNumber(raw, "monthly_spent_micros"),
    monthly_reserved_micros: readNumber(raw, "monthly_reserved_micros"),
    daily_financial_limit_micros: readNumber(raw, "daily_financial_limit_micros"),
    daily_autonomous_financial_spent_micros: readNumber(
      raw,
      "daily_autonomous_financial_spent_micros",
    ),
    monthly_financial_limit_micros: readOptNumber(raw, "monthly_financial_limit_micros"),
    monthly_autonomous_financial_spent_micros: readNumber(
      raw,
      "monthly_autonomous_financial_spent_micros",
    ),
    daily_approved_financial_spent_micros: readNumber(raw, "daily_approved_financial_spent_micros"),
  };
}

export function parseOutcomeItems(raw: JsonObject, key: string): readonly BriefingOutcomeItem[] {
  return readObjectList(raw, key).map((item) => ({
    task_id: readString(item, "task_id"),
    title: readString(item, "title"),
    rollback_ref: readOptString(item, "rollback_ref"),
    reverted_at: readOptString(item, "reverted_at"),
    checks_executed: readNumber(item, "checks_executed"),
    checks_passed: readNumber(item, "checks_passed"),
    completed_at: readString(item, "completed_at"),
  }));
}

export function parseQueueItems(raw: JsonObject): readonly SovereignQueueItem[] {
  return readObjectList(raw, "sovereign_queue").map((q) => {
    const base: SovereignQueueItem = {
      kind: readString(q, "kind"),
      id: readString(q, "id"),
      summary: readString(q, "summary"),
      amount_micros: readOptNumber(q, "amount_micros"),
    };
    const taskId = readOptString(q, "task_id");
    const stopKind = readOptString(q, "stop_kind");
    const actionKind = readOptString(q, "action_kind");
    const requiredRole = readOptString(q, "required_role");
    const expiresAt = readOptString(q, "expires_at");
    const actionRisk = readOptString(q, "action_risk");
    return {
      ...base,
      ...(taskId !== null ? { task_id: taskId } : {}),
      ...(stopKind !== null ? { stop_kind: stopKind } : {}),
      ...(actionKind !== null ? { action_kind: actionKind } : {}),
      ...(requiredRole !== null ? { required_role: requiredRole } : {}),
      ...(expiresAt !== null ? { expires_at: expiresAt } : {}),
      ...(actionRisk !== null ? { action_risk: actionRisk } : {}),
    };
  });
}

export function parseFinding(item: JsonObject): FindingItem {
  const status = readOptString(item, "status");
  return {
    finding_id: readString(item, "finding_id"),
    kind: readString(item, "kind"),
    title: readString(item, "title"),
    summary: readString(item, "summary"),
    evidence_refs: readStringList(item, "evidence_refs"),
    created_at: readString(item, "created_at"),
    ...(status !== null ? { status } : {}),
  };
}

export function parseBriefing(raw: JsonObject): BriefingResponse {
  const vitalsRaw = isPlainObject(raw.vital_signs) ? raw.vital_signs : {};
  const budgetRaw = isPlainObject(raw.budget) ? raw.budget : {};
  return {
    presence: parsePresence(readString(raw, "presence", "quiet")),
    presence_reasons: readStringList(raw, "presence_reasons"),
    sovereign_queue: parseQueueItems(raw),
    queue_truncated: readBool(raw, "queue_truncated", false),
    since: readString(raw, "since"),
    as_of: readString(raw, "as_of"),
    last_visited_at: readOptString(raw, "last_visited_at"),
    check_verified_merges: parseOutcomeItems(raw, "check_verified_merges"),
    unchecked_merges: parseOutcomeItems(raw, "unchecked_merges"),
    zero_diff_completions: parseOutcomeItems(raw, "zero_diff_completions"),
    learning_merges: parseOutcomeItems(raw, "learning_merges"),
    done_tasks_truncated: readBool(raw, "done_tasks_truncated", false),
    open_findings: readObjectList(raw, "open_findings").map(parseFinding),
    open_findings_truncated: readBool(raw, "open_findings_truncated", false),
    budget: parseBudget(budgetRaw),
    vital_signs: {
      window_start_at: readString(vitalsRaw, "window_start_at"),
      window_end_at: readString(vitalsRaw, "window_end_at"),
      coverage_complete: readBool(vitalsRaw, "coverage_complete", true),
      autonomous_completion_rate: parseVitalReading(vitalsRaw, "autonomous_completion_rate"),
      human_interrupt_rate: parseVitalReading(vitalsRaw, "human_interrupt_rate"),
      stability_rate: parseVitalReading(vitalsRaw, "stability_rate"),
      verified_outcomes_per_usd: parseVitalReading(vitalsRaw, "verified_outcomes_per_usd"),
    },
  };
}

export function parseProposalItem(p: JsonObject): ProposalItem {
  return {
    proposal_id: readString(p, "proposal_id"),
    task_id: readString(p, "task_id"),
    session_id: readString(p, "session_id"),
    stop_kind: readString(p, "stop_kind"),
    action_kind: readString(p, "action_kind"),
    required_role: readString(p, "required_role"),
    summary: readString(p, "summary"),
    proposed_action: isPlainObject(p.proposed_action) ? p.proposed_action : {},
    payload_sha256: readString(p, "payload_sha256"),
    status: readString(p, "status"),
    fulfillment_status: readOptString(p, "fulfillment_status"),
    resolution_note: readOptString(p, "resolution_note"),
    expires_at: readString(p, "expires_at"),
    resolved_at: readOptString(p, "resolved_at"),
    created_at: readString(p, "created_at"),
  };
}

export function buildProposalsQuery(options: {
  readonly status?: string;
  readonly cursor?: string | null;
  readonly limit?: number;
}): string {
  const params = new URLSearchParams();
  if (options.status !== undefined && options.status.length > 0) {
    params.set("status", options.status);
  }
  if (options.cursor !== undefined && options.cursor !== null && options.cursor.length > 0) {
    params.set("cursor", options.cursor);
  }
  if (options.limit !== undefined) {
    params.set("limit", String(options.limit));
  }
  const qs = params.toString();
  return qs.length > 0 ? `?${qs}` : "";
}
