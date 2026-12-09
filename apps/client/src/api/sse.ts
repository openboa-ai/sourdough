import type { JsonObject, SsePulseEvent } from "./types";

export type SseConnectionState = "connecting" | "live" | "reconnecting" | "disconnected";

const MAX_SSE_BUFFER_CHARS = 1_048_576; // 1 MiB frame accumulation cap (REQ-REF-18)
const PERMANENT_STOP_STATUSES = new Set([401, 403, 404]);

interface SseSubscriptionOptions {
  baseUrl: string;
  token: string;
  onEvent: (event: SsePulseEvent) => void;
  onStateChange: (state: SseConnectionState) => void;
  onUnauthorized?: () => void;
  onPermanentError?: (status: number) => void;
  fetchImpl?: typeof fetch;
  maxBufferChars?: number;
  baseBackoffMs?: number;
}

interface ParsedSseFields {
  id: string;
  eventType: string;
  dataLines: string[];
}

interface SseStreamState {
  controller: AbortController;
  lastEventId: string;
  active: boolean;
  attempt: number;
  activeReader: ReadableStreamDefaultReader<Uint8Array> | null;
}

function isJsonObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function readOptionalString(obj: JsonObject, key: string): string | undefined {
  const val = obj[key];
  return typeof val === "string" ? val : undefined;
}

function parseSseFieldLines(rawFrame: string): ParsedSseFields {
  let id = "";
  let eventType = "message";
  const dataLines: string[] = [];

  for (const rawLine of rawFrame.split(/\r?\n/)) {
    if (!rawLine || rawLine.startsWith(":")) continue;
    const colon = rawLine.indexOf(":");
    const field = colon === -1 ? rawLine : rawLine.slice(0, colon);
    const val = colon === -1 ? "" : rawLine.slice(colon + 1).replace(/^ /, "");
    if (field === "id") id = val;
    else if (field === "event") eventType = val;
    else if (field === "data") dataLines.push(val);
  }

  return { id, eventType, dataLines };
}

function assignOptionalSseMetadata(event: SsePulseEvent, parsed: JsonObject): void {
  if (typeof parsed.occurred_at_ns === "number") {
    event.occurred_at_ns = parsed.occurred_at_ns;
  }
  const actorId = readOptionalString(parsed, "actor_id");
  if (actorId !== undefined) event.actor_id = actorId;
  const resourceRef = readOptionalString(parsed, "resource_ref");
  if (resourceRef !== undefined) event.resource_ref = resourceRef;
  const source = readOptionalString(parsed, "source");
  if (source !== undefined) event.source = source;
}

export function parseSseFrame(rawFrame: string): SsePulseEvent | null {
  const { id, eventType, dataLines } = parseSseFieldLines(rawFrame);
  if (!dataLines.length) return null;
  try {
    const parsed: unknown = JSON.parse(dataLines.join("\n"));
    if (!isJsonObject(parsed)) return null;
    const event: SsePulseEvent = {
      event_id: id || String(parsed.event_id ?? ""),
      event_type: eventType,
      payload: isJsonObject(parsed.payload) ? parsed.payload : parsed,
    };
    assignOptionalSseMetadata(event, parsed);
    return event;
  } catch {
    return null;
  }
}

function waitAbortable(delayMs: number, signal: AbortSignal): Promise<boolean> {
  if (signal.aborted) return Promise.resolve(false);
  return new Promise((resolve) => {
    const onAbort = () => {
      clearTimeout(timer);
      resolve(false);
    };
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", onAbort);
      resolve(true);
    }, delayMs);
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

function computeBackoffMs(attempt: number, baseMs: number): number {
  const capped = Math.min(8_000, baseMs * 2 ** Math.min(attempt, 4));
  // Small bounded jitter (0.85x..1.0x) to avoid synchronized reconnect bursts.
  return Math.max(10, Math.round(capped * (0.85 + Math.random() * 0.15)));
}

function isStreamRunning(state: SseStreamState): boolean {
  return state.active && !state.controller.signal.aborted;
}

function buildSseHeaders(token: string, lastEventId: string): Record<string, string> {
  const headers: Record<string, string> = { Accept: "text/event-stream" };
  const trimmedToken = token.trim();
  if (trimmedToken) {
    headers.Authorization = `Bearer ${trimmedToken}`;
  }
  if (lastEventId) {
    headers["Last-Event-ID"] = lastEventId;
  }
  return headers;
}

function dispatchSseFrames(
  frames: string[],
  state: SseStreamState,
  onEvent: (event: SsePulseEvent) => void,
): void {
  for (const frame of frames) {
    if (!isStreamRunning(state)) break;
    const ev = parseSseFrame(frame);
    if (!ev) continue;
    if (ev.event_id) state.lastEventId = ev.event_id;
    try {
      onEvent(ev);
    } catch {
      // Isolate consumer errors so a single handler fault never tears down the stream.
    }
  }
}

async function consumeSseStream(
  reader: ReadableStreamDefaultReader<Uint8Array>,
  state: SseStreamState,
  maxBuffer: number,
  onEvent: (event: SsePulseEvent) => void,
): Promise<void> {
  state.activeReader = reader;
  const decoder = new TextDecoder();
  let buffer = "";

  try {
    while (isStreamRunning(state)) {
      const { value, done } = await reader.read();
      if (done || !isStreamRunning(state)) break;
      buffer += decoder.decode(value, { stream: true });
      if (buffer.length > maxBuffer) {
        throw new Error(`SSE buffer exceeded ${maxBuffer} chars`);
      }
      const frames = buffer.split(/\r?\n\r?\n/);
      buffer = frames.pop() ?? "";
      dispatchSseFrames(frames, state, onEvent);
    }
  } finally {
    if (state.activeReader === reader) {
      state.activeReader = null;
    }
    await reader.cancel().catch(() => undefined);
  }
}

function handlePermanentStopStatus(
  status: number,
  state: SseStreamState,
  opts: SseSubscriptionOptions,
): void {
  state.active = false;
  opts.onStateChange("disconnected");
  if (status === 401) {
    opts.onUnauthorized?.();
  } else {
    opts.onPermanentError?.(status);
  }
}

async function runSseAttempt(
  state: SseStreamState,
  opts: SseSubscriptionOptions,
  fetcher: typeof fetch,
  maxBuffer: number,
): Promise<"permanent_stop" | "continue"> {
  opts.onStateChange(state.attempt === 0 ? "connecting" : "reconnecting");
  const headers = buildSseHeaders(opts.token, state.lastEventId);

  try {
    const resp = await fetcher(`${opts.baseUrl.replace(/\/+$/, "")}/v1/admin/events/stream`, {
      method: "GET",
      headers,
      signal: state.controller.signal,
    });
    if (!isStreamRunning(state)) return "continue";
    if (PERMANENT_STOP_STATUSES.has(resp.status)) {
      handlePermanentStopStatus(resp.status, state, opts);
      return "permanent_stop";
    }
    if (!resp.ok || !resp.body) {
      throw new Error(`SSE HTTP ${resp.status}`);
    }
    state.attempt = 0;
    opts.onStateChange("live");
    await consumeSseStream(resp.body.getReader(), state, maxBuffer, opts.onEvent);
  } catch {
    // Reconnect after bounded backoff while the subscription remains active.
  }
  return "continue";
}

export function subscribeAdminEvents(opts: SseSubscriptionOptions): () => void {
  const fetcher = opts.fetchImpl ?? fetch;
  const maxBuffer = opts.maxBufferChars ?? MAX_SSE_BUFFER_CHARS;
  const baseBackoffMs = opts.baseBackoffMs ?? 500;
  const state: SseStreamState = {
    controller: new AbortController(),
    lastEventId: "",
    active: true,
    attempt: 0,
    activeReader: null,
  };

  async function loop(): Promise<void> {
    while (isStreamRunning(state)) {
      const outcome = await runSseAttempt(state, opts, fetcher, maxBuffer);
      if (outcome === "permanent_stop") return;
      if (!isStreamRunning(state)) break;
      state.attempt += 1;
      opts.onStateChange("reconnecting");
      const delayMs = computeBackoffMs(state.attempt, baseBackoffMs);
      const completed = await waitAbortable(delayMs, state.controller.signal);
      if (!completed || !isStreamRunning(state)) break;
    }
    if (!state.controller.signal.aborted) {
      opts.onStateChange("disconnected");
    }
  }

  void loop();
  return () => {
    state.active = false;
    state.controller.abort();
    const reader = state.activeReader;
    state.activeReader = null;
    if (reader) {
      void reader.cancel().catch(() => undefined);
    }
  };
}
