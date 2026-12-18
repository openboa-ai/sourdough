import { type BriefingSnapshot, parseBriefingSnapshot } from "./types";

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

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function extractApiError(status: number, raw: unknown): ControlPlaneError {
  if (isObject(raw) && isObject(raw.error)) {
    const code = typeof raw.error.code === "string" ? raw.error.code : `http_${status}`;
    const msg = typeof raw.error.message === "string" ? raw.error.message : `HTTP ${status}`;
    return new ControlPlaneError(status, code, msg);
  }
  return new ControlPlaneError(
    status,
    `http_${status}`,
    `Control Plane request failed (${status}).`,
  );
}

function buildHeaders(token: string | null, hasJsonBody: boolean): Record<string, string> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (hasJsonBody) {
    headers["Content-Type"] = "application/json";
  }
  if (token && token.trim().length > 0) {
    headers.Authorization = `Bearer ${token.trim()}`;
  }
  return headers;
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
  const init: RequestInit = {
    method: options.method,
    headers: buildHeaders(options.token, options.body !== undefined),
  };
  if (options.body !== undefined) {
    init.body = JSON.stringify(options.body);
  }
  if (options.signal !== undefined) {
    init.signal = options.signal;
  }
  const response = await fetch(path, init);
  const text = await response.text();
  let parsed: unknown = null;
  if (text.trim().length > 0) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = null;
    }
  }
  if (!response.ok) {
    throw extractApiError(response.status, parsed);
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
  await requestControlPlaneJson("/api/v1/company/resume", {
    method: "POST",
    token,
  });
}
