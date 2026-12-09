/// <reference types="vite/client" />

import type { OpenAPI3 } from "openapi-typescript";
import openapiTS, { astToString, COMMENT_HEADER } from "openapi-typescript";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AdminApiError, isAbortError, SourdoughAdminClient } from "../api/client";
import openapiRaw from "../api/openapi.json?raw";
import schemaRaw from "../api/schema.d.ts?raw";
import { deriveVerificationBadge } from "../pages/work/WorkDetailPage";
import {
  approvalsQueryKey,
  readinessQueryKey,
  scorecardQueryKey,
  signalsQueryKey,
} from "../state/queryKeys";

function makeJsonResponse(body: unknown, status = 200, contentType = "application/json"): Response {
  const payload = typeof body === "string" ? body : JSON.stringify(body);
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers({ "content-type": contentType }),
    text: async () => payload,
    json: async () => JSON.parse(payload),
    clone() {
      return makeJsonResponse(body, status, contentType);
    },
  } as unknown as Response;
}

describe("OpenAPI generated schema & openapi-fetch typed client", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("keeps apps/client/src/api/schema.d.ts strictly up-to-date with openapi.json (zero drift)", async () => {
    const spec = JSON.parse(openapiRaw) as OpenAPI3;
    const ast = await openapiTS(spec, { silent: true });
    const generated = `${COMMENT_HEADER}${astToString(ast)}`;

    expect(schemaRaw).toBe(generated);
  });

  it("executes typed openapi-fetch requests with dynamic globalThis.fetch, auth headers, and base URL normalization", async () => {
    const client = new SourdoughAdminClient(
      "http://127.0.0.1:8080///",
      "secret-board-token",
      5000,
      "board:chair",
    );
    expect(client.baseUrl).toBe("http://127.0.0.1:8080");

    const calls: Array<{
      url: string;
      method: string;
      headers: Record<string, string>;
      body?: string;
    }> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
        const url =
          typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
        const headers = (init?.headers ?? {}) as Record<string, string>;
        calls.push({
          url,
          method: init?.method ?? "GET",
          headers,
          ...(typeof init?.body === "string" ? { body: init.body } : {}),
        });

        if (url.endsWith("/v1/admin/status")) {
          return makeJsonResponse({
            instance_id: "acme-01",
            agent_count: 3,
            active_pauses: [],
            repo_available: true,
            repo_backend: "git",
            repo_error: null,
          });
        }
        if (url.endsWith("/v1/admin/views")) {
          return makeJsonResponse({
            views: [
              {
                id: "ops-overview",
                path: "company/widgets/ops.view.json",
                title: "Operations Overview",
                description: "Live company summary",
                refresh_seconds: 30,
                blocks: [{ id: "kpi", title: "KPIs", layout: "metrics" }],
                parse_error: null,
              },
            ],
          });
        }
        if (url.endsWith("/v1/admin/views/ops-overview/render")) {
          return makeJsonResponse({
            id: "ops-overview",
            path: "company/widgets/ops.view.json",
            title: "Operations Overview",
            description: "Live company summary",
            rendered_at_ns: 1_700_000_000_000_000_000,
            blocks: [
              {
                id: "kpi",
                title: "KPIs",
                layout: "metrics",
                source_kind: "core_metric",
                data: { open_work: 2 },
                error: null,
              },
            ],
          });
        }
        if (url.endsWith("/v1/admin/actions/call")) {
          return makeJsonResponse({
            ok: true,
            action: "company.scorecard",
            data: { window_days: 7, by_agent: [] },
          });
        }
        return makeJsonResponse({ detail: "not found" }, 404, "application/problem+json");
      }),
    );

    const status = await client.status();
    expect(status.instance_id).toBe("acme-01");
    expect(status.agent_count).toBe(3);
    expect(status.repo_available).toBe(true);

    const views = await client.listAppViews();
    expect(views.views).toHaveLength(1);
    expect(views.views[0]?.id).toBe("ops-overview");

    const rendered = await client.renderAppView("ops-overview");
    expect(rendered.title).toBe("Operations Overview");
    expect(rendered.blocks[0]?.source_kind).toBe("core_metric");

    const actionRes = await client.actionCall<{ window_days: number; by_agent: unknown[] }>(
      "company.scorecard",
      { window_days: 7 },
      { actorId: "board:override" },
    );
    expect(actionRes.window_days).toBe(7);

    expect(calls[0]?.url).toBe("http://127.0.0.1:8080/v1/admin/status");
    expect(calls[0]?.headers.Authorization).toBe("Bearer secret-board-token");
    expect(calls[0]?.headers["X-Sourdough-Actor"]).toBe("board:chair");

    expect(calls[3]?.url).toBe("http://127.0.0.1:8080/v1/admin/actions/call");
    expect(calls[3]?.method).toBe("POST");
    expect(calls[3]?.headers["X-Sourdough-Actor"]).toBe("board:override");
    expect(JSON.parse(calls[3]?.body ?? "{}")).toEqual({
      action: "company.scorecard",
      args: { window_days: 7 },
      dry_run: false,
    });
  });

  it("parses RFC 9457 application/problem+json 422, 409, and 503 errors into AdminApiError with retryClass", async () => {
    const client = new SourdoughAdminClient("http://127.0.0.1:8080", "tok");

    const cases = [
      {
        status: 422,
        problem: {
          type: "https://sourdough.openboa.ai/problems/validation_error",
          title: "Validation Error",
          status: 422,
          code: "validation_error",
          detail: "Field 'budget_usd' must be non-negative.",
          hint: "Pass a value >= 0.",
          retryable: false,
          retry_class: "non_retryable",
          trace_id: "trc_422",
        },
      },
      {
        status: 409,
        problem: {
          type: "https://sourdough.openboa.ai/problems/merge_conflict",
          title: "Conflict",
          status: 409,
          code: "merge_conflict",
          detail: "Work branch cannot fast-forward onto main.",
          hint: "Request rebase before approving again.",
          retryable: false,
          retry_class: "conflict",
          trace_id: "trc_409",
        },
      },
      {
        status: 503,
        problem: {
          type: "https://sourdough.openboa.ai/problems/runtime_unavailable",
          title: "Service Unavailable",
          status: 503,
          code: "runtime_unavailable",
          detail: "Company runtime is restarting.",
          hint: "Retry after backoff.",
          retryable: true,
          retry_class: "transient",
          trace_id: "trc_503",
        },
      },
    ];

    for (const c of cases) {
      vi.stubGlobal(
        "fetch",
        vi.fn(async () => makeJsonResponse(c.problem, c.status, "application/problem+json")),
      );

      let caught: unknown = null;
      try {
        await client.approveWork("wrk_1", 1);
      } catch (err) {
        caught = err;
      }

      expect(caught).toBeInstanceOf(AdminApiError);
      const apiErr = caught as AdminApiError;
      expect(apiErr.status).toBe(c.status);
      expect(apiErr.code).toBe(c.problem.code);
      expect(apiErr.detail).toBe(c.problem.detail);
      expect(apiErr.message).toBe(c.problem.detail);
      expect(apiErr.hint).toBe(c.problem.hint);
      expect(apiErr.retryable).toBe(c.problem.retryable);
      expect(apiErr.retryClass).toBe(c.problem.retry_class);
      expect(apiErr.traceId).toBe(c.problem.trace_id);
    }
  });

  it("handles empty 204 responses, malformed 200 JSON, and caller aborts cleanly", async () => {
    const client = new SourdoughAdminClient("http://127.0.0.1:8080", "tok");

    // Empty 204 response
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => makeJsonResponse("", 204, "application/json")),
    );
    await expect(client.engagePause("company", "maintenance")).resolves.toEqual({});

    // Truncated/invalid JSON on 200 OK
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => makeJsonResponse('{"instance_id": "acme"', 200, "application/json")),
    );
    await expect(client.status()).rejects.toMatchObject({
      name: "AdminApiError",
      status: 200,
      code: "invalid_json",
    });

    // Caller abort signal short-circuits BEFORE invoking globalThis.fetch
    const controller = new AbortController();
    controller.abort();
    const fetchSpy = vi.fn(async () => makeJsonResponse({ instance_id: "acme" }));
    vi.stubGlobal("fetch", fetchSpy);
    let abortCaught: unknown = null;
    try {
      await client.status({ signal: controller.signal });
    } catch (err) {
      abortCaught = err;
    }
    expect(isAbortError(abortCaught)).toBe(true);
    expect(fetchSpy).not.toHaveBeenCalled();

    // Direct client.raw carries default Bearer auth & X-Sourdough-Actor headers
    const rawClient = new SourdoughAdminClient(
      "http://127.0.0.1:8080",
      "raw-secret",
      5000,
      "board:raw",
    );
    const rawHeaders: Record<string, string> = {};
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string | URL | Request) => {
        if (input instanceof Request) {
          input.headers.forEach((v, k) => {
            rawHeaders[k.toLowerCase()] = v;
          });
        }
        return makeJsonResponse({ ok: true, service: "sourdough-server" });
      }),
    );
    const rawRes = await rawClient.raw.GET("/healthz");
    expect(rawRes.data?.ok).toBe(true);
    expect(rawHeaders.authorization).toBe("Bearer raw-secret");
    expect(rawHeaders["x-sourdough-actor"]).toBe("board:raw");
  });

  it("isolates company vs agent scorecard query keys and derives truthful verification badges", () => {
    // An employee literally named "company" must never collide with the company-wide cache key.
    expect(scorecardQueryKey("company", 7)).not.toEqual(scorecardQueryKey(undefined, 7));
    expect(scorecardQueryKey("company", 7)).toEqual([
      "sourdough",
      "scorecard",
      "agent",
      "company",
      7,
    ]);
    expect(scorecardQueryKey(undefined, 7)).toEqual(["sourdough", "scorecard", "company", 7]);

    // Verification status reflects authoritative Plane 1 outcome rather than entry.kind alone.
    expect(deriveVerificationBadge({ author_id: "system", meta: { passed: true } })).toEqual({
      tone: "success",
      label: "Plane 1 verified",
    });
    expect(deriveVerificationBadge({ author_id: "system", meta: { passed: false } })).toEqual({
      tone: "danger",
      label: "Verification failed",
    });
    expect(deriveVerificationBadge({ author_id: "agent:dev", meta: { passed: true } })).toEqual({
      tone: "neutral",
      label: "Employee reported",
    });
    expect(deriveVerificationBadge({ author_id: "agent:dev", meta: { passed: false } })).toEqual({
      tone: "danger",
      label: "Reported failed",
    });

    // Readiness, signals, and approvals query keys isolate parameters cleanly.
    expect(readinessQueryKey()).toEqual(["sourdough", "readiness", "live"]);
    expect(readinessQueryKey(true)).toEqual(["sourdough", "readiness", "persist"]);
    expect(signalsQueryKey()).toEqual(["sourdough", "signals", "all", "all", "all"]);
    expect(signalsQueryKey({ status: "open", category: "friction", severity: "warning" })).toEqual([
      "sourdough",
      "signals",
      "open",
      "friction",
      "warning",
    ]);
    expect(approvalsQueryKey()).toEqual(["sourdough", "approvals", "all"]);
    expect(approvalsQueryKey("pending")).toEqual(["sourdough", "approvals", "pending"]);
  });

  it("calls typed readiness, signals, approvals, and connector readiness-override endpoints", async () => {
    const client = new SourdoughAdminClient(
      "http://127.0.0.1:8080",
      "board-tok",
      5000,
      "board:owner",
    );
    const calls: Array<{ url: string; method: string; body?: unknown }> = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
        const url =
          typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
        const method = init?.method ?? "GET";
        const body =
          typeof init?.body === "string" && init.body.trim() ? JSON.parse(init.body) : undefined;
        calls.push({ url, method, body });

        const parsed = new URL(url);
        if (parsed.pathname === "/v1/admin/readiness") {
          return makeJsonResponse({
            level: "L4",
            level_label: "Optimized",
            overall_score: 0.85,
            live_gate_ready: false,
            evaluated_at_ns: 1_700_000_000_000_000_000,
            pillars: [],
            levels: [],
            checks: [],
            custom_criteria: [],
            custom_summary: { total: 0, passed: 0, failed: 0, skipped: 0, score: 1 },
            coverage: { status: "complete", reasons: [], omitted_counts: {} },
          });
        }
        if (parsed.pathname === "/v1/admin/readiness/assign-fix") {
          return makeJsonResponse({
            check_id: "l5_checks",
            work_id: "wrk_fix_1",
            title: "Fix L5 checks manifest",
            status: "open",
            assignee_id: "eng",
            deduplicated: false,
          });
        }
        if (parsed.pathname === "/v1/admin/signals") {
          return makeJsonResponse({
            items: [
              {
                signal_id: "sig_1",
                category: "friction",
                severity: "warning",
                dedupe_key: "friction:tool_retry",
                resource_ref: "agent:eng",
                status: "open",
                summary: "Repeated tool timeout in build loop",
                details: {},
                detected_at_ns: 1_700_000_000_000_000_000,
                updated_at_ns: 1_700_000_000_000_000_000,
                acked_by: null,
                resolved_at_ns: null,
              },
            ],
            coverage: { status: "complete" },
          });
        }
        if (parsed.pathname === "/v1/admin/signals/sig_1/ack") {
          return makeJsonResponse({
            signal_id: "sig_1",
            category: "friction",
            severity: "warning",
            dedupe_key: "friction:tool_retry",
            resource_ref: "agent:eng",
            status: "acked",
            summary: "Repeated tool timeout in build loop",
            details: {},
            detected_at_ns: 1_700_000_000_000_000_000,
            updated_at_ns: 1_700_000_001_000_000_000,
            acked_by: "board:owner",
            resolved_at_ns: null,
          });
        }
        if (parsed.pathname === "/v1/admin/signals/sig_1/resolve") {
          return makeJsonResponse({
            signal_id: "sig_1",
            category: "friction",
            severity: "warning",
            dedupe_key: "friction:tool_retry",
            resource_ref: "agent:eng",
            status: "resolved",
            summary: "Repeated tool timeout in build loop",
            details: {},
            detected_at_ns: 1_700_000_000_000_000_000,
            updated_at_ns: 1_700_000_002_000_000_000,
            acked_by: "board:owner",
            resolved_at_ns: 1_700_000_002_000_000_000,
          });
        }
        if (parsed.pathname === "/v1/admin/approvals") {
          return makeJsonResponse({
            items: [
              {
                approval_id: "apr_1",
                requester_id: "agent:ceo",
                action: "connector.call",
                resource: "connector:broker/live",
                args_hash: "sha256:abc",
                args_redacted: { symbol: "TEST" },
                preview: { action: "submit_order" },
                required_approver: "board",
                status: "pending",
                decision_note: "",
                has_local_payload: true,
                created_at_ns: 1_700_000_000_000_000_000,
              },
            ],
          });
        }
        if (parsed.pathname === "/v1/admin/approvals/apr_1/decide") {
          return makeJsonResponse({
            approval: {
              approval_id: "apr_1",
              requester_id: "agent:ceo",
              action: "connector.call",
              resource: "connector:broker/live",
              args_hash: "sha256:abc",
              args_redacted: { symbol: "TEST" },
              preview: { action: "submit_order" },
              required_approver: "board",
              status: "approved",
              decided_by: "board:owner",
              decision_note: "Approved after audit",
              has_local_payload: true,
              created_at_ns: 1_700_000_000_000_000_000,
            },
            execution_result: { ok: true },
            execution_error: null,
          });
        }
        if (parsed.pathname === "/v1/admin/connectors" && method === "POST") {
          return makeJsonResponse({
            connector_id: "conn_auth_1",
            name: "billing_api",
            adapter_type: "http_webhook",
            ledger_authority: "authoritative",
            target_binding: {
              account_label: "prod-billing",
              resource_scopes: [],
              allowed_auth_hosts: [],
            },
            status: "active",
            actions: [],
          });
        }
        if (parsed.pathname === "/v1/admin/connectors/billing_api" && method === "PATCH") {
          return makeJsonResponse({
            connector_id: "conn_auth_1",
            name: "billing_api",
            adapter_type: "http_webhook",
            ledger_authority: "authoritative",
            target_binding: {
              account_label: "prod-billing",
              resource_scopes: [],
              allowed_auth_hosts: [],
            },
            auth_kind: "bearer",
            inbound_mode: "none",
            status: "active",
          });
        }
        return makeJsonResponse({ detail: "not found" }, 404, "application/problem+json");
      }),
    );

    const readiness = await client.getReadiness({ persistReport: true });
    expect(readiness.level).toBe("L4");
    expect(readiness.live_gate_ready).toBe(false);

    const assigned = await client.assignReadinessFix("l5_checks", { assigneeId: "eng" });
    expect(assigned.work_id).toBe("wrk_fix_1");
    expect(assigned.deduplicated).toBe(false);

    const sigs = await client.listSignals({
      status: "open",
      category: "friction",
      severity: "warning",
      limit: 25,
    });
    expect(sigs.items).toHaveLength(1);
    expect(sigs.items?.[0]?.signal_id).toBe("sig_1");

    const acked = await client.ackSignal("sig_1");
    expect(acked.status).toBe("acked");
    expect(acked.acked_by).toBe("board:owner");

    const resolved = await client.resolveSignal("sig_1", "Fixed retry backoff");
    expect(resolved.status).toBe("resolved");

    const approvals = await client.listApprovals({
      status: "pending",
      requesterId: "agent:ceo",
      workId: "wrk_9",
      limit: 10,
    });
    expect(approvals.items).toHaveLength(1);
    expect(approvals.items[0]?.approval_id).toBe("apr_1");

    const decided = await client.decideApproval("apr_1", "approve", "Approved after audit");
    expect(decided.approval.status).toBe("approved");
    expect(decided.execution_result).toEqual({ ok: true });

    await client.registerConnector({
      name: "billing_api",
      adapter_type: "http_webhook",
      ledger_authority: "authoritative",
      target_binding: { account_label: "prod-billing" },
      override_readiness_gate: true,
      override_reason: "Board emergency rollout approval",
    });
    await client.patchConnector("billing_api", {
      ledger_authority: "authoritative",
      override_readiness_gate: true,
      override_reason: "Board confirmed readiness override",
    });

    expect(calls[0]?.url).toBe("http://127.0.0.1:8080/v1/admin/readiness?persist_report=true");
    expect(calls[1]).toMatchObject({
      url: "http://127.0.0.1:8080/v1/admin/readiness/assign-fix",
      method: "POST",
      body: { check_id: "l5_checks", assignee_id: "eng" },
    });
    expect(calls[2]?.url).toBe(
      "http://127.0.0.1:8080/v1/admin/signals?status=open&category=friction&severity=warning&limit=25",
    );
    expect(calls[3]).toMatchObject({
      url: "http://127.0.0.1:8080/v1/admin/signals/sig_1/ack",
      method: "POST",
    });
    expect(calls[4]).toMatchObject({
      url: "http://127.0.0.1:8080/v1/admin/signals/sig_1/resolve",
      method: "POST",
      body: { note: "Fixed retry backoff" },
    });
    expect(calls[5]?.url).toBe(
      "http://127.0.0.1:8080/v1/admin/approvals?status=pending&requester_id=agent%3Aceo&work_id=wrk_9&limit=10",
    );
    expect(calls[6]).toMatchObject({
      url: "http://127.0.0.1:8080/v1/admin/approvals/apr_1/decide",
      method: "POST",
      body: { decision: "approve", note: "Approved after audit" },
    });
    expect(calls[7]?.body).toMatchObject({
      override_readiness_gate: true,
      override_reason: "Board emergency rollout approval",
    });
    expect(calls[8]?.body).toMatchObject({
      override_readiness_gate: true,
      override_reason: "Board confirmed readiness override",
    });
  });
});
