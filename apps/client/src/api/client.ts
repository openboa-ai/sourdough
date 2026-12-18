import {
  type BriefingSnapshot,
  type ProposalRecord,
  parseBriefingSnapshot,
  parseProposalRecord,
  type ResolveProposalInput,
} from "./types";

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
