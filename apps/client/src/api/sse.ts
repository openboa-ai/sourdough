import type { SsePulseEvent } from "./types";

export type SseConnectionState = "connecting" | "live" | "reconnecting" | "disconnected";

export interface SseSubscriptionOptions {
  baseUrl: string;
  token: string;
  onEvent: (event: SsePulseEvent) => void;
  onStateChange: (state: SseConnectionState) => void;
  onUnauthorized?: () => void;
  fetchImpl?: typeof fetch;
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

export function subscribeAdminEvents(opts: SseSubscriptionOptions): () => void {
  const controller = new AbortController();
  const fetcher = opts.fetchImpl ?? fetch;
  let lastEventId = "";
  let active = true;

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
        if (resp.status === 401) {
          active = false;
          opts.onStateChange("disconnected");
          opts.onUnauthorized?.();
          return;
        }
        if (!resp.ok || !resp.body) {
          throw new Error(`SSE HTTP ${resp.status}`);
        }
        attempt = 0;
        opts.onStateChange("live");
        const reader = resp.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        while (active) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const frames = buffer.split(/\r?\n\r?\n/);
          buffer = frames.pop() ?? "";
          for (const frame of frames) {
            const ev = parseSseFrame(frame);
            if (ev) {
              if (ev.event_id) lastEventId = ev.event_id;
              opts.onEvent(ev);
            }
          }
        }
      } catch {
        if (!active || controller.signal.aborted) break;
      }

      if (!active || controller.signal.aborted) break;
      attempt += 1;
      opts.onStateChange("reconnecting");
      const delayMs = Math.min(8000, 500 * 2 ** Math.min(attempt, 4));
      await new Promise((resolve) => setTimeout(resolve, delayMs));
    }
    opts.onStateChange("disconnected");
  }

  void loop();
  return () => {
    active = false;
    controller.abort();
  };
}
