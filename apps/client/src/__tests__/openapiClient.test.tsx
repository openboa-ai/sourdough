/// <reference types="vite/client" />
import { afterEach, describe, expect, it, vi } from "vitest";
import openapiTS, { astToString, COMMENT_HEADER } from "openapi-typescript";
import type { OpenAPI3 } from "openapi-typescript";
import openapiRaw from "../api/openapi.json?raw";
import schemaRaw from "../api/schema.d.ts?raw";
import { AdminApiError, isAbortError, SourdoughAdminClient } from "../api/client";
import { deriveVerificationBadge } from "../pages/work/WorkDetailPage";
import { scorecardQueryKey } from "../state/queryKeys";

function makeJsonResponse(
  body: unknown,
  status = 200,
  contentType = "application/json",
): Response {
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
          body: typeof init?.body === "string" ? init.body : undefined,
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
    expect(scorecardQueryKey("company", 7)).toEqual(["sourdough", "scorecard", "agent", "company", 7]);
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
  });
});
