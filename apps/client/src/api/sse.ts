import type { SsePulseEvent } from "./types";

export type SseConnectionState = "connecting" | "live" | "reconnecting" | "disconnected";

export const MAX_SSE_BUFFER_CHARS = 1_048_576; // 1 MiB frame accumulation cap (REQ-REF-18)
const PERMANENT_STOP_STATUSES = new Set([401, 403, 404]);

export interface SseSubscriptionOptions {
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

export function parseSseFrame(rawFrame: string): SsePulseEvent | null {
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
  if (!dataLines.length) return null;
  try {
    const parsed = JSON.parse(dataLines.join("\n")) as Record<string, unknown>;
    return {
      event_id: id || String(parsed.event_id ?? ""),
      event_type: eventType,
      occurred_at_ns:
        typeof parsed.occurred_at_ns === "number" ? parsed.occurred_at_ns : undefined,
      actor_id: typeof parsed.actor_id === "string" ? parsed.actor_id : undefined,
      resource_ref: typeof parsed.resource_ref === "string" ? parsed.resource_ref : undefined,
      source: typeof parsed.source === "string" ? parsed.source : undefined,
      payload:
        parsed.payload && typeof parsed.payload === "object"
          ? (parsed.payload as Record<string, unknown>)
          : parsed,
    };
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

export function subscribeAdminEvents(opts: SseSubscriptionOptions): () => void {
  const controller = new AbortController();
  const fetcher = opts.fetchImpl ?? fetch;
  const maxBuffer = opts.maxBufferChars ?? MAX_SSE_BUFFER_CHARS;
  const baseBackoffMs = opts.baseBackoffMs ?? 500;
  let lastEventId = "";
  let active = true;
  let activeReader: ReadableStreamDefaultReader<Uint8Array> | null = null;

  async function loop(): Promise<void> {
    let attempt = 0;
    while (active && !controller.signal.aborted) {
      opts.onStateChange(attempt === 0 ? "connecting" : "reconnecting");
      const headers: Record<string, string> = { Accept: "text/event-stream" };
      if (opts.token.trim()) {
        headers.Authorization = `Bearer ${opts.token.trim()}`;
      }
      if (lastEventId) {
        headers["Last-Event-ID"] = lastEventId;
      }

      try {
        const resp = await fetcher(`${opts.baseUrl.replace(/\/+$/, "")}/v1/admin/events/stream`, {
          method: "GET",
          headers,
          signal: controller.signal,
        });
        if (!active || controller.signal.aborted) break;
        if (PERMANENT_STOP_STATUSES.has(resp.status)) {
          active = false;
          opts.onStateChange("disconnected");
          if (resp.status === 401) {
            opts.onUnauthorized?.();
          } else {
            opts.onPermanentError?.(resp.status);
          }
          return;
        }
        if (!resp.ok || !resp.body) {
          throw new Error(`SSE HTTP ${resp.status}`);
        }
        attempt = 0;
        opts.onStateChange("live");
        const reader = resp.body.getReader();
        activeReader = reader;
        const decoder = new TextDecoder();
        let buffer = "";
        try {
          while (active && !controller.signal.aborted) {
            const { value, done } = await reader.read();
            if (done || !active || controller.signal.aborted) break;
            buffer += decoder.decode(value, { stream: true });
            if (buffer.length > maxBuffer) {
              throw new Error(`SSE buffer exceeded ${maxBuffer} chars`);
            }
            const frames = buffer.split(/\r?\n\r?\n/);
            buffer = frames.pop() ?? "";
            for (const frame of frames) {
              if (!active || controller.signal.aborted) break;
              const ev = parseSseFrame(frame);
              if (!ev) continue;
              if (ev.event_id) lastEventId = ev.event_id;
              try {
                opts.onEvent(ev);
              } catch {
                // Isolate consumer errors so a single handler fault never tears down the stream.
              }
            }
          }
        } finally {
          if (activeReader === reader) {
            activeReader = null;
          }
          await reader.cancel().catch(() => undefined);
        }
      } catch {
        if (!active || controller.signal.aborted) break;
      }

      if (!active || controller.signal.aborted) break;
      attempt += 1;
      opts.onStateChange("reconnecting");
      const delayMs = computeBackoffMs(attempt, baseBackoffMs);
      const completed = await waitAbortable(delayMs, controller.signal);
      if (!completed || !active || controller.signal.aborted) break;
    }
    if (!controller.signal.aborted) {
      opts.onStateChange("disconnected");
    }
  }

  void loop();
  return () => {
    active = false;
    controller.abort();
    const reader = activeReader;
    activeReader = null;
    if (reader) {
      void reader.cancel().catch(() => undefined);
    }
  };
}
