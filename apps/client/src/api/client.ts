import {
  type AgentSummaryItem,
  type BriefingSnapshot,
  type ControlPlaneEvent,
  type CreateWorkInput,
  type ProposalRecord,
  parseAgentList,
  parseBriefingSnapshot,
  parseEventEnvelope,
  parseProposalRecord,
  parseWorkList,
  type ResolveProposalInput,
  type WorkSummary,
} from "./types";

const MAX_SSE_BUFFER_CHARS = 256 * 1024;

export class ControlPlaneError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = "ControlPlaneError";
    this.status = status;
    this.code = code;
  }
}

function isRec(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function extractApiError(status: number, raw: unknown): ControlPlaneError {
  if (isRec(raw) && isRec(raw.error)) {
    const code = typeof raw.error.code === "string" ? raw.error.code : `http_${status}`;
    const msg = typeof raw.error.message === "string" ? raw.error.message : `HTTP ${status}`;
    return new ControlPlaneError(status, code, msg);
  }
  return new ControlPlaneError(status, `http_${status}`, `Control Plane error (${status}).`);
}

/** Shared JSON transport over loopback Control Plane `/api/v1` endpoints. */
export async function requestControlPlaneJson(
  path: string,
  options: {
    readonly method: "GET" | "POST";
    readonly token: string | null;
    readonly body?: unknown;
    readonly signal?: AbortSignal;
  },
): Promise<unknown> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  const trimmed = options.token?.trim();
  if (trimmed) {
    headers.Authorization = `Bearer ${trimmed}`;
  }
  const init: RequestInit = { method: options.method, headers };
  if (options.body !== undefined) {
    init.body = JSON.stringify(options.body);
  }
  if (options.signal !== undefined) {
    init.signal = options.signal;
  }
  const res = await fetch(path, init);
  const text = await res.text();
  let parsed: unknown = null;
  if (text.trim().length > 0) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = null;
    }
  }
  if (!res.ok) {
    throw extractApiError(res.status, parsed);
  }
  return parsed;
}

/** Fetch the authoritative `$0`-LLM Briefing snapshot. */
export async function fetchBriefing(
  token: string | null,
  signal?: AbortSignal,
): Promise<BriefingSnapshot> {
  const opts = signal
    ? { method: "GET" as const, token, signal }
    : { method: "GET" as const, token };
  return parseBriefingSnapshot(await requestControlPlaneJson("/api/v1/briefing", opts));
}

/** Trigger an immediate `0ms` Company Pause. */
export async function pauseCompany(token: string | null, reason: string): Promise<void> {
  await requestControlPlaneJson("/api/v1/company/pause", {
    method: "POST",
    token,
    body: { reason: reason.trim() || "Founder pause" },
  });
}

/** Resume a paused company so scheduled work can proceed. */
export async function resumeCompany(token: string | null): Promise<void> {
  await requestControlPlaneJson("/api/v1/company/resume", { method: "POST", token });
}

/** Resolve one pending Human Stop proposal using canonical `expected_payload_sha256` CAS. */
export async function resolveProposal(
  token: string | null,
  proposalId: string,
  input: ResolveProposalInput,
): Promise<ProposalRecord> {
  const body: ResolveProposalInput = {
    action: input.action,
    expected_payload_sha256: input.expected_payload_sha256,
    ...(input.resolution_note !== undefined
      ? { resolution_note: input.resolution_note.trim() }
      : {}),
    ...(input.reconcile_outcome !== undefined
      ? { reconcile_outcome: input.reconcile_outcome }
      : {}),
  };
  const raw = await requestControlPlaneJson(
    `/api/v1/proposals/${encodeURIComponent(proposalId)}/resolve`,
    { method: "POST", token, body },
  );
  return parseProposalRecord(raw);
}

function getOpts(token: string | null, signal?: AbortSignal) {
  return signal ? { method: "GET" as const, token, signal } : { method: "GET" as const, token };
}

const ACTIVE_WORK_STATUSES = ["running", "waiting", "queued", "blocked"] as const;
const WORK_STATUS_LIMIT = 200;

export interface ActiveWorkSnapshot {
  readonly items: readonly WorkSummary[];
  readonly truncated: boolean;
}

/** Fetch active work per status before server limits so history cannot hide active items. */
export async function fetchWorkList(
  token: string | null,
  signal?: AbortSignal,
): Promise<ActiveWorkSnapshot> {
  const opts = getOpts(token, signal);
  const buckets = await Promise.all(
    ACTIVE_WORK_STATUSES.map((s) =>
      requestControlPlaneJson(`/api/v1/work?status=${s}&limit=${WORK_STATUS_LIMIT}`, opts).then(
        parseWorkList,
      ),
    ),
  );
  const items = [...new Map(buckets.flat().map((item) => [item.work_id, item])).values()];
  return { items, truncated: buckets.some((list) => list.length >= WORK_STATUS_LIMIT) };
}

/** Fetch registered company agents. */
export async function fetchAgentList(
  token: string | null,
  signal?: AbortSignal,
): Promise<readonly AgentSummaryItem[]> {
  return parseAgentList(await requestControlPlaneJson("/api/v1/agents", getOpts(token, signal)));
}

/** Create one founder-directed Work item. */
export async function createFounderWork(
  token: string | null,
  input: CreateWorkInput,
): Promise<void> {
  const slug = input.agent_slug?.trim();
  const body: CreateWorkInput = {
    title: input.title.trim(),
    instructions: input.instructions.trim(),
    ...(slug ? { agent_slug: slug } : {}),
  };
  await requestControlPlaneJson("/api/v1/work", { method: "POST", token, body });
}

/** Append one founder steering note to an active Work item. */
export async function steerWorkItem(
  token: string | null,
  workId: string,
  note: string,
): Promise<void> {
  await requestControlPlaneJson(`/api/v1/work/${encodeURIComponent(workId)}/steer`, {
    method: "POST",
    token,
    body: { note: note.trim() },
  });
}

/** Cancel a Work item and its unfinished descendants. */
export async function cancelWorkItem(
  token: string | null,
  workId: string,
  reason: string,
): Promise<void> {
  await requestControlPlaneJson(`/api/v1/work/${encodeURIComponent(workId)}/cancel`, {
    method: "POST",
    token,
    body: { reason: reason.trim() || "Cancelled by founder" },
  });
}

function parseSseBlock(rawBlock: string): ControlPlaneEvent | null {
  let eventId = "";
  const dataLines: string[] = [];
  for (const rawLine of rawBlock.split("\n")) {
    const line = rawLine.trimEnd();
    if (line.startsWith("id:")) {
      eventId = line.slice(3).trim();
    } else if (line.startsWith("data:")) {
      dataLines.push(line.slice(5).trim());
    }
  }
  return dataLines.length === 0 ? null : parseEventEnvelope(eventId, dataLines.join("\n"));
}

function consumeSseFrames(buffer: string, onEvent: (event: ControlPlaneEvent) => void): string {
  let cursor = buffer;
  for (let idx = cursor.indexOf("\n\n"); idx !== -1; idx = cursor.indexOf("\n\n")) {
    const parsed = parseSseBlock(cursor.slice(0, idx));
    cursor = cursor.slice(idx + 2);
    if (parsed !== null) {
      onEvent(parsed);
    }
  }
  return cursor.length > MAX_SSE_BUFFER_CHARS ? "" : cursor;
}

/** Stream `/api/v1/events` via `fetch()` Bearer auth so tokens never appear in URLs. */
export async function streamControlPlaneEvents(options: {
  readonly token: string;
  readonly lastEventId: string | null;
  readonly signal: AbortSignal;
  readonly onOpen: () => void;
  readonly onEvent: (event: ControlPlaneEvent) => void;
}): Promise<void> {
  const headers: Record<string, string> = {
    Accept: "text/event-stream",
    Authorization: `Bearer ${options.token.trim()}`,
    ...(options.lastEventId ? { "Last-Event-ID": options.lastEventId } : {}),
  };
  const response = await fetch("/api/v1/events", {
    method: "GET",
    headers,
    signal: options.signal,
  });
  if (!response.ok || response.body === null) {
    let parsed: unknown = null;
    try {
      const text = await response.text();
      parsed = text.trim().length > 0 ? JSON.parse(text) : null;
    } catch {
      parsed = null;
    }
    throw extractApiError(response.status, parsed);
  }
  options.onOpen();
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (!options.signal.aborted) {
      const chunk = await reader.read();
      if (chunk.done) {
        consumeSseFrames((buffer + decoder.decode()).replaceAll("\r\n", "\n"), options.onEvent);
        break;
      }
      buffer = consumeSseFrames(
        (buffer + decoder.decode(chunk.value, { stream: true })).replaceAll("\r\n", "\n"),
        options.onEvent,
      );
    }
  } finally {
    await reader.cancel().catch(() => undefined);
  }
}
