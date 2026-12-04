/**
 * Sourdough Edge / Durable-Actor Control Plane Ingress & Single-Writer Coordinator.
 *
 * Preserves the identical Three-Plane architecture (ADR-01, ADR-05, ADR-16):
 * - 1 Instance = 1 Company routed deterministically via `CONTROL_PLANE.getByName(instanceId)`.
 * - Durable Object SQLite (Port 3) + Alarms for scheduled shifts/timers.
 * - Cloudflare Queues (Port 5) for durable `EventEnvelope` delivery & DLQ routing.
 * - Strict route/auth separation between Plane 2 sandbox proxy (`/v1/actions*`, `/v1/llm/*`,
 *   `/v1/git/repo.git/*`, Bearer ShiftToken) and external/Board admin ingress
 *   (`/v1/admin/*`, `/v1/webhooks/*`, `/healthz`).
 */

import { DurableObject } from "cloudflare:workers";

export interface EventEnvelopeMessage {
  event_id: string;
  topic: string;
  source: string;
  actor_id?: string | null;
  resource_ref?: string;
  dedupe_key?: string | null;
  occurred_at_ns: number;
  payload: Record<string, unknown>;
}

export interface Env {
  CONTROL_PLANE: DurableObjectNamespace<CompanyControlPlaneActor>;
  EVENT_QUEUE: Queue<EventEnvelopeMessage>;
  ARTIFACT_BUCKET: R2Bucket;
  SOURDOUGH_INSTANCE_ID: string;
  SOURDOUGH_SANDBOX_RUNTIME: string;
  SOURDOUGH_REPO_BACKEND: string;
  SOURDOUGH_EVENTS_TRANSPORT: string;
  SOURDOUGH_ALLOW_LIVE_CONNECTORS: string;
  SOURDOUGH_ADMIN_TOKEN?: string;
  SOURDOUGH_CONTROL_PLANE_UPSTREAM?: string;
}

function constantTimeEquals(a: string, b: string): boolean {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i += 1) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

function isSandboxProxyPath(pathname: string): boolean {
  return (
    pathname === "/v1/actions" ||
    pathname.startsWith("/v1/actions/") ||
    pathname.startsWith("/v1/llm/") ||
    pathname.startsWith("/v1/git/repo.git/")
  );
}

function isAdminIngressPath(pathname: string): boolean {
  return (
    pathname === "/healthz" ||
    pathname.startsWith("/v1/admin/") ||
    pathname.startsWith("/v1/webhooks/") ||
    pathname.startsWith("/v1/connectors/")
  );
}

export class CompanyControlPlaneActor extends DurableObject<Env> {
  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    ctx.blockConcurrencyWhile(async () => {
      this.ctx.storage.sql.exec(`
        CREATE TABLE IF NOT EXISTS edge_event_log (
          seq INTEGER PRIMARY KEY AUTOINCREMENT,
          event_id TEXT NOT NULL UNIQUE,
          topic TEXT NOT NULL,
          dedupe_key TEXT UNIQUE,
          envelope_json TEXT NOT NULL,
          received_at_ms INTEGER NOT NULL
        );
      `);
      this.ctx.storage.sql.exec(`
        CREATE TABLE IF NOT EXISTS edge_shift_tokens (
          token_sha256 TEXT PRIMARY KEY,
          agent_id TEXT NOT NULL,
          shift_id TEXT NOT NULL,
          fencing_token INTEGER NOT NULL,
          expires_at_ms INTEGER NOT NULL
        );
      `);
    });
  }

  async ingestEvent(envelope: EventEnvelopeMessage): Promise<{ accepted: boolean; duplicate: boolean }> {
    try {
      this.ctx.storage.sql.exec(
        `INSERT INTO edge_event_log (event_id, topic, dedupe_key, envelope_json, received_at_ms)
         VALUES (?, ?, ?, ?, ?)`,
        envelope.event_id,
        envelope.topic,
        envelope.dedupe_key ?? null,
        JSON.stringify(envelope),
        Date.now(),
      );
      return { accepted: true, duplicate: false };
    } catch {
      return { accepted: false, duplicate: true };
    }
  }

  async scheduleNextWake(atMs: number): Promise<void> {
    await this.ctx.storage.setAlarm(atMs);
  }

  async alarm(): Promise<void> {
    const nowNs = Date.now() * 1_000_000;
    await this.env.EVENT_QUEUE.send({
      event_id: `ev_alarm_${Date.now()}`,
      topic: "timer.fired",
      source: "edge.alarm",
      actor_id: "system",
      resource_ref: `instance:${this.env.SOURDOUGH_INSTANCE_ID}`,
      dedupe_key: `alarm:${this.env.SOURDOUGH_INSTANCE_ID}:${Math.floor(Date.now() / 1000)}`,
      occurred_at_ns: nowNs,
      payload: { instance_id: this.env.SOURDOUGH_INSTANCE_ID },
    });
  }

  async health(): Promise<Record<string, unknown>> {
    const row = this.ctx.storage.sql
      .exec<{ count: number }>("SELECT COUNT(*) AS count FROM edge_event_log")
      .one();
    return {
      ok: true,
      service: "sourdough-edge-control-plane",
      instance_id: this.env.SOURDOUGH_INSTANCE_ID,
      events_logged: row.count,
      transport: this.env.SOURDOUGH_EVENTS_TRANSPORT,
      sandbox_runtime: this.env.SOURDOUGH_SANDBOX_RUNTIME,
    };
  }
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    const instanceId = env.SOURDOUGH_INSTANCE_ID || "sourdough-main";
    const actor = env.CONTROL_PLANE.getByName(instanceId);

    if (url.pathname === "/healthz") {
      return Response.json(await actor.health());
    }

    if (isSandboxProxyPath(url.pathname)) {
      const authHeader = request.headers.get("Authorization") ?? "";
      if (!authHeader.startsWith("Bearer ") || authHeader.length < 24) {
        return Response.json(
          { error: { code: "unauthorized", message: "Valid ShiftToken Bearer header required." } },
          { status: 401 },
        );
      }
      if (!env.SOURDOUGH_CONTROL_PLANE_UPSTREAM) {
        return Response.json(
          { error: { code: "precondition_failed", message: "Upstream Control Plane not bound." } },
          { status: 503 },
        );
      }
      const upstream = new URL(url.pathname + url.search, env.SOURDOUGH_CONTROL_PLANE_UPSTREAM);
      return fetch(new Request(upstream.toString(), request));
    }

    if (isAdminIngressPath(url.pathname)) {
      if (url.pathname.startsWith("/v1/admin/")) {
        const expected = env.SOURDOUGH_ADMIN_TOKEN ?? "";
        const provided = (request.headers.get("Authorization") ?? "").replace(/^Bearer\s+/i, "");
        if (!expected || !constantTimeEquals(provided, expected)) {
          return Response.json(
            { type: "about:blank", title: "Unauthorized", status: 401, detail: "Invalid admin token." },
            { status: 401, headers: { "Content-Type": "application/problem+json" } },
          );
        }
      }
      if (!env.SOURDOUGH_CONTROL_PLANE_UPSTREAM) {
        return Response.json(
          { type: "about:blank", title: "Service Unavailable", status: 503 },
          { status: 503, headers: { "Content-Type": "application/problem+json" } },
        );
      }
      const upstream = new URL(url.pathname + url.search, env.SOURDOUGH_CONTROL_PLANE_UPSTREAM);
      return fetch(new Request(upstream.toString(), request));
    }

    return Response.json({ detail: "Not found" }, { status: 404 });
  },

  async queue(batch: MessageBatch<EventEnvelopeMessage>, env: Env): Promise<void> {
    const actor = env.CONTROL_PLANE.getByName(env.SOURDOUGH_INSTANCE_ID || "sourdough-main");
    for (const msg of batch.messages) {
      await actor.ingestEvent(msg.body);
      msg.ack();
    }
  },
};
