import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import {
  AdminApiError,
  DEFAULT_REQUEST_TIMEOUT_MS,
  isAbortError,
  SourdoughAdminClient,
} from "../api/client";
import { type SseConnectionState, subscribeAdminEvents } from "../api/sse";
import { SnapshotProvider, useCompanySnapshot } from "../state/snapshotStore";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

interface SnapshotHarnessHandles {
  fetchSnapshot: () => Promise<void>;
  refreshTopics: (topics: Set<string>) => Promise<void>;
  loadMoreAudit: () => Promise<void>;
}

interface SnapshotHarnessProps {
  api: SourdoughAdminClient;
  callbacks: {
    onInstanceChanged: () => void;
    onCompanyMetadata: () => void;
  };
  handles: Partial<SnapshotHarnessHandles>;
  variant: "workTitle" | "workAndAccounts" | "auditCount" | "syncAndLastSynced" | "syncOnly";
}

function SnapshotTestHarness({ api, callbacks, handles, variant }: SnapshotHarnessProps) {
  const { data, syncError, lastSyncedAt, fetchSnapshot, refreshTopics, loadMoreAudit } =
    useCompanySnapshot();
  handles.fetchSnapshot = () => fetchSnapshot(api, callbacks);
  handles.refreshTopics = (topics) => refreshTopics(api, topics, callbacks);
  handles.loadMoreAudit = () => loadMoreAudit(api);

  if (variant === "workTitle") {
    return <div data-testid="work-title">{data.workItems[0]?.title ?? "none"}</div>;
  }
  if (variant === "workAndAccounts") {
    return (
      <div>
        <span data-testid="work-title">{data.workItems[0]?.title ?? "none"}</span>
        <span data-testid="acct-count">{data.accounts.length}</span>
      </div>
    );
  }
  if (variant === "auditCount") {
    return <div data-testid="audit-count">{data.auditEntries.length}</div>;
  }
  if (variant === "syncAndLastSynced") {
    return (
      <div>
        <span data-testid="sync-err">{syncError ?? "clean"}</span>
        <span data-testid="last-synced">{lastSyncedAt === null ? "never" : "synced"}</span>
      </div>
    );
  }
  return <div data-testid="sync-err">{syncError ?? "clean"}</div>;
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("REQ-REF-18 SourdoughAdminClient transport resilience", () => {
  it("aborts hung requests after the default timeout and maps them to HTTP 408 request_timeout", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn((_input: RequestInfo | URL, init?: RequestInit) => {
      return new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => {
          reject(new DOMException("The operation was aborted.", "AbortError"));
        });
      });
    });
    vi.stubGlobal("fetch", fetchMock);

    const client = new SourdoughAdminClient("http://127.0.0.1:8080", "tok");
    const pending = client.status().catch((err: unknown) => err);

    await vi.advanceTimersByTimeAsync(DEFAULT_REQUEST_TIMEOUT_MS + 50);

    const err = await pending;
    expect(err).toBeInstanceOf(AdminApiError);
    expect((err as AdminApiError).status).toBe(408);
    expect((err as AdminApiError).code).toBe("request_timeout");
  });

  it("composes caller AbortSignal and cancels promptly with code aborted", async () => {
    const fetchMock = vi.fn((_input: RequestInfo | URL, init?: RequestInit) => {
      return new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => {
          reject(new DOMException("The operation was aborted.", "AbortError"));
        });
      });
    });
    vi.stubGlobal("fetch", fetchMock);

    const client = new SourdoughAdminClient("http://127.0.0.1:8080", "tok", 30_000);
    const caller = new AbortController();
    const pending = client.status({ signal: caller.signal }).catch((err: unknown) => err);

    caller.abort();
    const err = await pending;
    expect(err).toBeInstanceOf(AdminApiError);
    expect((err as AdminApiError).status).toBe(0);
    expect((err as AdminApiError).code).toBe("aborted");
    expect(isAbortError(err)).toBe(true);
  });

  it("fails closed on truncated or malformed 2xx JSON responses instead of coercing to { detail }", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response('{"ok": true, "trunc', { status: 200 })),
    );

    const client = new SourdoughAdminClient("http://127.0.0.1:8080", "tok");
    const err = await client.status().catch((e: unknown) => e);
    expect(err).toBeInstanceOf(AdminApiError);
    expect((err as AdminApiError).status).toBe(200);
    expect((err as AdminApiError).code).toBe("invalid_json");
  });

  it("handles empty 2xx bodies cleanly and surfaces non-JSON 5xx proxy errors as AdminApiError", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(new Response(null, { status: 204 }))
      .mockResolvedValueOnce(new Response("Upstream gateway unavailable", { status: 503 }));
    vi.stubGlobal("fetch", fetchMock);

    const client = new SourdoughAdminClient("http://127.0.0.1:8080", "tok");
    await expect(client.health()).resolves.toEqual({});

    const err = await client.status().catch((e: unknown) => e);
    expect(err).toBeInstanceOf(AdminApiError);
    expect((err as AdminApiError).status).toBe(503);
    expect((err as AdminApiError).code).toBe("http_503");
    expect((err as AdminApiError).message).toContain("Upstream gateway unavailable");
  });
});

describe("REQ-REF-18 SSE transport resilience", () => {
  it("caps frame buffer growth, cancels reader, and reconnects cleanly when maxBufferChars is exceeded", async () => {
    const encoder = new TextEncoder();
    let callCount = 0;
    const cancelSpy = vi.fn();
    const receivedIds: string[] = [];
    const states: SseConnectionState[] = [];

    const mockFetch: typeof fetch = vi.fn(async () => {
      callCount += 1;
      if (callCount === 1) {
        const body = new ReadableStream<Uint8Array>({
          start(controller) {
            // Single oversized line with no \n\n delimiter exceeding maxBufferChars=64
            controller.enqueue(encoder.encode(`data: ${"x".repeat(128)}`));
          },
          cancel() {
            cancelSpy();
          },
        });
        return new Response(body, { status: 200 });
      }
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(
            encoder.encode('id: ev-recovered\nevent: work.updated\ndata: {"ok":true}\n\n'),
          );
        },
      });
      return new Response(body, { status: 200 });
    });

    const stop = subscribeAdminEvents({
      baseUrl: "https://board.example.com",
      token: "tok",
      fetchImpl: mockFetch,
      maxBufferChars: 64,
      baseBackoffMs: 10,
      onStateChange: (s) => states.push(s),
      onEvent: (ev) => {
        receivedIds.push(ev.event_id);
        stop();
      },
    });

    await vi.waitFor(() => {
      expect(receivedIds).toEqual(["ev-recovered"]);
    });
    expect(callCount).toBe(2);
    expect(cancelSpy).toHaveBeenCalledTimes(1);
    expect(states).toContain("reconnecting");
  });

  it.each([403, 404])(
    "halts permanently without retrying on HTTP %d and notifies onPermanentError",
    async (status) => {
      const states: SseConnectionState[] = [];
      const onUnauthorized = vi.fn();
      const onPermanentError = vi.fn();
      const mockFetch: typeof fetch = vi.fn(async () => new Response("Denied", { status }));

      subscribeAdminEvents({
        baseUrl: "https://board.example.com",
        token: "tok",
        fetchImpl: mockFetch,
        baseBackoffMs: 10,
        onStateChange: (s) => states.push(s),
        onEvent: () => undefined,
        onUnauthorized,
        onPermanentError,
      });

      await vi.waitFor(() => {
        expect(onPermanentError).toHaveBeenCalledWith(status);
      });
      // Allow any accidental timer to tick.
      await new Promise((r) => setTimeout(r, 40));
      expect(mockFetch).toHaveBeenCalledTimes(1);
      expect(onUnauthorized).not.toHaveBeenCalled();
      expect(states.at(-1)).toBe("disconnected");
    },
  );

  it("clears pending reconnect backoff timer immediately on unsubscribe with zero trailing callbacks", async () => {
    vi.useFakeTimers();
    const states: SseConnectionState[] = [];
    const mockFetch: typeof fetch = vi.fn(async () => new Response("Unavailable", { status: 503 }));

    const stop = subscribeAdminEvents({
      baseUrl: "https://board.example.com",
      token: "tok",
      fetchImpl: mockFetch,
      baseBackoffMs: 5_000,
      onStateChange: (s) => states.push(s),
      onEvent: () => undefined,
    });

    // Wait for first 503 attempt to settle and enter reconnecting backoff.
    await vi.waitFor(() => {
      expect(states).toContain("reconnecting");
    });
    const stateCountAtStop = states.length;
    stop();

    await vi.advanceTimersByTimeAsync(30_000);
    expect(mockFetch).toHaveBeenCalledTimes(1);
    expect(states.length).toBe(stateCountAtStop);
  });

  it("isolates synchronous onEvent exceptions without tearing down the live SSE stream", async () => {
    const encoder = new TextEncoder();
    const seen: string[] = [];
    const mockFetch: typeof fetch = vi.fn(async () => {
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(
            encoder.encode(
              'id: ev-1\nevent: work.updated\ndata: {"seq":1}\n\n' +
                'id: ev-2\nevent: work.updated\ndata: {"seq":2}\n\n',
            ),
          );
        },
      });
      return new Response(body, { status: 200 });
    });

    const stop = subscribeAdminEvents({
      baseUrl: "https://board.example.com",
      token: "tok",
      fetchImpl: mockFetch,
      onStateChange: () => undefined,
      onEvent: (ev) => {
        seen.push(ev.event_id);
        if (ev.event_id === "ev-1") {
          throw new Error("Simulated consumer render throw");
        }
        if (ev.event_id === "ev-2") {
          stop();
        }
      },
    });

    await vi.waitFor(() => {
      expect(seen).toEqual(["ev-1", "ev-2"]);
    });
    expect(mockFetch).toHaveBeenCalledTimes(1);
  });
});

function makeResilientSeedFetch(state: {
  failWorkAndBriefings: boolean;
  failTopicWork: boolean;
  workTitle: string;
  sseEmit?: (ev: { id: number; event: string; data: Record<string, unknown> }) => void;
}) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/healthz")) return jsonResponse({ ok: true, service: "sourdough-server" });
    if (url.endsWith("/v1/admin/status")) {
      return jsonResponse({
        instance_id: "sourdough-main",
        agent_count: 1,
        active_pauses: [],
        repo_backend: "local",
        repo_available: true,
        repo_error: null,
      });
    }
    if (url.endsWith("/v1/admin/overview")) {
      return jsonResponse({
        instance_id: "sourdough-main",
        company_name: "Acme Autonomous Co",
        agent_count: 1,
        active_agents: 1,
        running_shifts: 0,
        pending_board_decisions: 1,
        exception_count: 0,
        unknown_outbox_count: 0,
        escalation_branches_count: 0,
        dead_letter_count: 0,
        blocked_work_count: 0,
        active_pauses: [],
        next_scheduled_wake_ns: null,
        last_run_at_ns: Date.now() * 1_000_000,
      });
    }
    if (url.endsWith("/v1/admin/digest")) {
      return jsonResponse({
        ack_at_ns: null,
        work_completed: 1,
        shifts_completed: 2,
        shifts_failed: 0,
        new_briefings: 1,
        new_decisions: 1,
        new_exceptions: 0,
        ledger_posts: 0,
        last_run_at_ns: Date.now() * 1_000_000,
      });
    }
    if (url.includes("/v1/admin/briefings")) {
      if (state.failWorkAndBriefings) {
        return jsonResponse({ detail: "Database busy" }, 503);
      }
      return jsonResponse({
        briefings: [
          {
            entry_id: 1,
            work_id: "w-1",
            work_title: state.workTitle,
            work_kind: "initiative",
            work_status: "in_review",
            health: "on_track",
            outcome_status: "none",
            entry_kind: "status_update",
            author_id: "agent:ceo",
            body: "Quarterly briefing ready.",
            links: [],
            meta: { audience: "board" },
            created_at_ns: Date.now() * 1_000_000,
            reply_count: 0,
            replies: [],
          },
        ],
        next_cursor: null,
      });
    }
    if (url.includes("/v1/admin/inbox")) return jsonResponse({ items: [] });
    if (url.includes("/v1/admin/shifts")) {
      if (state.failWorkAndBriefings) {
        throw new TypeError("Failed to fetch");
      }
      return jsonResponse({ shifts: [], next_cursor: null });
    }
    if (url.endsWith("/v1/admin/events/stream")) {
      const encoder = new TextEncoder();
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(encoder.encode(": heartbeat\n\n"));
          state.sseEmit = (ev) => {
            controller.enqueue(
              encoder.encode(
                `id: ${ev.id}\nevent: ${ev.event}\ndata: ${JSON.stringify(ev.data)}\n\n`,
              ),
            );
          };
        },
      });
      return new Response(body, { status: 200 });
    }
    if (url.endsWith("/v1/admin/config")) {
      return jsonResponse({
        config: { company: { name: "Acme Autonomous Co" } },
        base_hash: "hash-1",
        json_schema: { type: "object", properties: {} },
        env_overrides: {},
        backend_health: {},
      });
    }
    if (url.includes("/v1/admin/connectors/catalog")) return jsonResponse({ adapters: [] });
    if (url.endsWith("/v1/admin/connectors")) return jsonResponse({ connectors: [] });
    if (url.includes("/v1/admin/repos/files")) return jsonResponse({ files: [] });
    if (url.includes("/v1/admin/repos/log")) return jsonResponse({ commits: [] });
    if (url.includes("/v1/admin/repos/branches")) return jsonResponse({ prefix: "", branches: [] });
    if (url.includes("/v1/admin/views")) return jsonResponse({ branch: "main", views: [] });
    if (url.endsWith("/v1/admin/actions/call")) {
      const parsed = JSON.parse(String(init?.body ?? "{}")) as { action: string };
      if (parsed.action === "agent.list") {
        return jsonResponse({
          ok: true,
          action: "agent.list",
          data: {
            agents: [
              {
                agent_id: "ceo",
                name: "Executive Lead",
                agent_dir: "agents/ceo",
                mission: "Deliver CHARTER.md objectives",
                adapter: "acp",
                provider: "openai_codex",
                execution_profile_ref: "default",
                status: "active",
              },
            ],
          },
        });
      }
      if (parsed.action === "work.list") {
        if (state.failWorkAndBriefings || state.failTopicWork) {
          return jsonResponse({ detail: "Temporary 503 outage" }, 503);
        }
        return jsonResponse({
          ok: true,
          action: "work.list",
          data: {
            items: [
              {
                work_id: "w-1",
                kind: "initiative",
                title: state.workTitle,
                status: "in_review",
                health: "on_track",
                priority: 1,
                assignee_id: "ceo",
                reviewer_id: "board:owner",
                version: 1,
                links: [],
                description: "Verify error-preserving state.",
                open_elicitations: [],
              },
            ],
            next_cursor: null,
          },
        });
      }
      if (parsed.action === "policy.list") {
        return jsonResponse({
          ok: true,
          action: "policy.list",
          data: { policies: [], bindings: [] },
        });
      }
      if (parsed.action === "timer.list") {
        return jsonResponse({ ok: true, action: "timer.list", data: { timers: [] } });
      }
      if (parsed.action === "ledger.accounts") {
        return jsonResponse({ ok: true, action: "ledger.accounts", data: { accounts: [] } });
      }
      if (parsed.action === "ledger.transactions") {
        return jsonResponse({
          ok: true,
          action: "ledger.transactions",
          data: { transactions: [], next_cursor: null },
        });
      }
      if (parsed.action === "ledger.report") {
        return jsonResponse({ ok: true, action: "ledger.report", data: {} });
      }
      if (parsed.action === "usage.report") {
        return jsonResponse({ ok: true, action: "usage.report", data: { records: [] } });
      }
      if (parsed.action === "outbox.list") {
        return jsonResponse({ ok: true, action: "outbox.list", data: { outbox: [] } });
      }
      if (parsed.action === "audit.list") {
        return jsonResponse({
          ok: true,
          action: "audit.list",
          data: { entries: [], next_cursor: null },
        });
      }
    }
    return jsonResponse({});
  });
}

describe("REQ-REF-18 Error-preserving snapshot state & sequence fencing", () => {
  it("preserves previously loaded data on transient 5xx/network errors during SSE topic refresh and full sync, then clears banner on recovery", async () => {
    const state: {
      failWorkAndBriefings: boolean;
      failTopicWork: boolean;
      workTitle: string;
      sseEmit?: (ev: { id: number; event: string; data: Record<string, unknown> }) => void;
    } = {
      failWorkAndBriefings: false,
      failTopicWork: false,
      workTitle: "Publish Q1 operating cadence",
    };
    vi.stubGlobal("fetch", makeResilientSeedFetch(state));

    render(<App />);

    await waitFor(() => {
      expect(screen.getAllByText("Publish Q1 operating cadence").length).toBeGreaterThan(0);
    });
    expect(screen.queryByText("Showing last verified snapshot")).toBeNull();

    // 1) Transient 503 during SSE topic refresh MUST preserve prior workItems & render banner
    state.failTopicWork = true;
    await waitFor(() => {
      expect(state.sseEmit).toBeDefined();
    });
    act(() => {
      state.sseEmit?.({ id: 101, event: "work.updated", data: { work_id: "w-1" } });
    });

    await waitFor(() => {
      expect(screen.getByText("Showing last verified snapshot")).toBeTruthy();
    });
    expect(screen.getAllByText("Publish Q1 operating cadence").length).toBeGreaterThan(0);

    // 2) Full sync encountering partial 503 + TypeError MUST still preserve prior arrays & keep banner
    state.failTopicWork = false;
    state.failWorkAndBriefings = true;
    fireEvent.click(screen.getByRole("button", { name: "Retry sync" }));

    await waitFor(() => {
      expect(screen.getByText(/Partial sync warning/i)).toBeTruthy();
    });
    expect(screen.getAllByText("Publish Q1 operating cadence").length).toBeGreaterThan(0);

    // 3) Clean recovery updates data and clears degraded-sync banner
    state.failWorkAndBriefings = false;
    state.workTitle = "Publish Q2 operating cadence";
    fireEvent.click(screen.getByRole("button", { name: "Retry sync" }));

    await waitFor(() => {
      expect(screen.getAllByText("Publish Q2 operating cadence").length).toBeGreaterThan(0);
    });
    expect(screen.queryByText("Showing last verified snapshot")).toBeNull();
  });

  it("fences out-of-order fetchSnapshot responses and aborts superseded in-flight requests", async () => {
    let firstWorkResolve: ((res: Response) => void) | null = null;
    let firstSignalAborted = false;
    let workCall = 0;

    const baseFetch = makeResilientSeedFetch({
      failWorkAndBriefings: false,
      failTopicWork: false,
      workTitle: "Fresh Title v2",
    });

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/v1/admin/actions/call")) {
          const parsed = JSON.parse(String(init?.body ?? "{}")) as { action: string };
          if (parsed.action === "work.list") {
            workCall += 1;
            if (workCall === 1) {
              init?.signal?.addEventListener("abort", () => {
                firstSignalAborted = true;
              });
              // Intentionally resolve late even after abort to prove BOTH signal abort AND seq fence.
              return new Promise<Response>((resolve) => {
                firstWorkResolve = resolve;
              });
            }
          }
        }
        return baseFetch(input, init);
      }),
    );

    const api = new SourdoughAdminClient("http://127.0.0.1:8080", "tok");
    const callbacks = {
      onInstanceChanged: () => undefined,
      onCompanyMetadata: () => undefined,
    };

    const handles: Partial<SnapshotHarnessHandles> = {};

    render(
      <SnapshotProvider>
        <SnapshotTestHarness
          api={api}
          callbacks={callbacks}
          handles={handles}
          variant="workTitle"
        />
      </SnapshotProvider>,
    );

    // Start slow refresh #1, then supersede immediately with fast refresh #2
    let p1: Promise<void> = Promise.resolve();
    act(() => {
      p1 = handles.fetchSnapshot?.() ?? Promise.resolve();
    });
    await waitFor(() => {
      expect(firstWorkResolve).not.toBeNull();
    });

    await act(async () => {
      await handles.fetchSnapshot?.();
    });
    expect(firstSignalAborted).toBe(true);
    expect(screen.getByTestId("work-title").textContent).toBe("Fresh Title v2");

    // Now resolve the stale refresh #1 with an old title; sequence fence MUST drop it.
    await act(async () => {
      firstWorkResolve?.(
        jsonResponse({
          ok: true,
          action: "work.list",
          data: {
            items: [
              {
                work_id: "w-1",
                kind: "initiative",
                title: "Stale Title v1",
                status: "in_review",
                priority: 1,
                assignee_id: "ceo",
                version: 1,
              },
            ],
            next_cursor: null,
          },
        }),
      );
      await p1;
    });

    expect(screen.getByTestId("work-title").textContent).toBe("Fresh Title v2");
  });

  it("queues disjoint SSE topics behind the active refresh without abort-starving forward progress", async () => {
    let firstWorkResolve: ((res: Response) => void) | null = null;
    let firstWorkAborted = false;
    let accountsFetched = false;
    const baseFetch = makeResilientSeedFetch({
      failWorkAndBriefings: false,
      failTopicWork: false,
      workTitle: "Queued Disjoint Work",
    });

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/v1/admin/actions/call")) {
          const parsed = JSON.parse(String(init?.body ?? "{}")) as { action: string };
          if (parsed.action === "work.list" && firstWorkResolve === null) {
            return new Promise<Response>((resolve, reject) => {
              firstWorkResolve = resolve;
              init?.signal?.addEventListener("abort", () => {
                firstWorkAborted = true;
                reject(new DOMException("Aborted", "AbortError"));
              });
            });
          }
          if (parsed.action === "ledger.accounts") {
            accountsFetched = true;
            return jsonResponse({
              ok: true,
              action: "ledger.accounts",
              data: {
                accounts: [
                  {
                    account_id: "acc-1",
                    code: "1000",
                    name: "Cash",
                    kind: "asset",
                    currency: "USD",
                    balance_minor: 500,
                  },
                ],
              },
            });
          }
        }
        return baseFetch(input, init);
      }),
    );

    const api = new SourdoughAdminClient("http://127.0.0.1:8080", "tok");
    const callbacks = {
      onInstanceChanged: () => undefined,
      onCompanyMetadata: () => undefined,
    };

    const handles: Partial<SnapshotHarnessHandles> = {};

    render(
      <SnapshotProvider>
        <SnapshotTestHarness
          api={api}
          callbacks={callbacks}
          handles={handles}
          variant="workAndAccounts"
        />
      </SnapshotProvider>,
    );

    // Kick off slow work.updated, then enqueue ledger.posted while it is active.
    let p1: Promise<void> = Promise.resolve();
    let p2: Promise<void> = Promise.resolve();
    act(() => {
      p1 = handles.refreshTopics?.(new Set(["work.updated"])) ?? Promise.resolve();
    });
    await waitFor(() => {
      expect(firstWorkResolve).not.toBeNull();
    });

    act(() => {
      p2 = handles.refreshTopics?.(new Set(["ledger.posted"])) ?? Promise.resolve();
    });
    expect(firstWorkAborted).toBe(false);

    // Complete first batch; queued ledger.posted MUST automatically drain next.
    await act(async () => {
      firstWorkResolve?.(
        jsonResponse({
          ok: true,
          action: "work.list",
          data: {
            items: [
              {
                work_id: "w-1",
                kind: "initiative",
                title: "Queued Disjoint Work",
                status: "in_review",
                priority: 1,
                assignee_id: "ceo",
                version: 1,
              },
            ],
            next_cursor: null,
          },
        }),
      );
      await Promise.all([p1, p2]);
    });

    expect(firstWorkAborted).toBe(false);
    expect(accountsFetched).toBe(true);
    expect(screen.getByTestId("work-title").textContent).toBe("Queued Disjoint Work");
    expect(screen.getByTestId("acct-count").textContent).toBe("1");
  });

  it("preserves audit pagination across unrelated topic refreshes while fencing replaced slices", async () => {
    let auditPage2Resolve: ((res: Response) => void) | null = null;
    const baseFetch = makeResilientSeedFetch({
      failWorkAndBriefings: false,
      failTopicWork: false,
      workTitle: "Work Page 1",
    });

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/v1/admin/actions/call")) {
          const parsed = JSON.parse(String(init?.body ?? "{}")) as {
            action: string;
            args?: Record<string, unknown>;
          };
          if (parsed.action === "audit.list") {
            if (parsed.args?.cursor === "cur-2") {
              return new Promise<Response>((resolve) => {
                auditPage2Resolve = resolve;
              });
            }
            return jsonResponse({
              ok: true,
              action: "audit.list",
              data: {
                entries: [
                  {
                    audit_id: "aud-1",
                    occurred_at_ns: 1,
                    actor_id: "agent:ceo",
                    action: "work.list",
                    resource: "work/*",
                    outcome: "allowed",
                    reason_code: "ok",
                  },
                ],
                next_cursor: "cur-2",
              },
            });
          }
        }
        return baseFetch(input, init);
      }),
    );

    const api = new SourdoughAdminClient("http://127.0.0.1:8080", "tok");
    const callbacks = {
      onInstanceChanged: () => undefined,
      onCompanyMetadata: () => undefined,
    };

    const handles: Partial<SnapshotHarnessHandles> = {};

    render(
      <SnapshotProvider>
        <SnapshotTestHarness
          api={api}
          callbacks={callbacks}
          handles={handles}
          variant="auditCount"
        />
      </SnapshotProvider>,
    );

    await act(async () => {
      await handles.fetchSnapshot?.();
    });
    expect(screen.getByTestId("audit-count").textContent).toBe("1");

    // Start audit pagination, then run an unrelated work.updated SSE refresh while page 2 is in flight.
    let pAudit: Promise<void> = Promise.resolve();
    act(() => {
      pAudit = handles.loadMoreAudit?.() ?? Promise.resolve();
    });
    await waitFor(() => {
      expect(auditPage2Resolve).not.toBeNull();
    });
    await act(async () => {
      await handles.refreshTopics?.(new Set(["work.updated"]));
    });

    // Resolving audit page 2 MUST NOT be discarded by unrelated work.updated refresh.
    await act(async () => {
      auditPage2Resolve?.(
        jsonResponse({
          ok: true,
          action: "audit.list",
          data: {
            entries: [
              {
                audit_id: "aud-2",
                occurred_at_ns: 2,
                actor_id: "agent:ceo",
                action: "work.get",
                resource: "work/w-1",
                outcome: "allowed",
                reason_code: "ok",
              },
            ],
            next_cursor: null,
          },
        }),
      );
      await pAudit;
    });
    expect(screen.getByTestId("audit-count").textContent).toBe("2");
  });

  it("retains top-level status sync errors across narrow topic refreshes until full sync recovers", async () => {
    let failStatus = true;
    const baseFetch = makeResilientSeedFetch({
      failWorkAndBriefings: false,
      failTopicWork: false,
      workTitle: "Publish Q1 operating cadence",
    });

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith("/v1/admin/status") && failStatus) {
          return jsonResponse({ detail: "Control Plane overloaded" }, 503);
        }
        return baseFetch(input, init);
      }),
    );

    const api = new SourdoughAdminClient("http://127.0.0.1:8080", "tok");
    const callbacks = {
      onInstanceChanged: () => undefined,
      onCompanyMetadata: () => undefined,
    };

    const handles: Partial<SnapshotHarnessHandles> = {};

    render(
      <SnapshotProvider>
        <SnapshotTestHarness
          api={api}
          callbacks={callbacks}
          handles={handles}
          variant="syncAndLastSynced"
        />
      </SnapshotProvider>,
    );

    await act(async () => {
      await handles.fetchSnapshot?.().catch(() => undefined);
    });
    expect(screen.getByTestId("sync-err").textContent).toContain("Control Plane overloaded");
    expect(screen.getByTestId("last-synced").textContent).toBe("never");

    // Ordinary narrow work.updated refresh MUST NOT clear the top-level snapshot failure.
    await act(async () => {
      await handles.refreshTopics?.(new Set(["work.updated"]));
    });
    expect(screen.getByTestId("sync-err").textContent).toContain("company snapshot");
    expect(screen.getByTestId("last-synced").textContent).toBe("never");

    // Recovering full sync clears syncError and marks lastSyncedAt.
    failStatus = false;
    await act(async () => {
      await handles.fetchSnapshot?.();
    });
    expect(screen.getByTestId("sync-err").textContent).toBe("clean");
    expect(screen.getByTestId("last-synced").textContent).toBe("synced");
  });

  it("renders permanent SSE 403 notice without misleading offline banner and keeps controls active", async () => {
    const baseFetch = makeResilientSeedFetch({
      failWorkAndBriefings: false,
      failTopicWork: false,
      workTitle: "Publish Q1 operating cadence",
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith("/v1/admin/events/stream")) {
          return new Response("Forbidden", { status: 403 });
        }
        return baseFetch(input, init);
      }),
    );

    render(<App />);

    await waitFor(() => {
      expect(screen.getByText("Live event stream unavailable")).toBeTruthy();
    });
    expect(screen.queryByText(/Reconnecting to/i)).toBeNull();
    expect(screen.getByRole("textbox", { name: /Direct /i }).hasAttribute("disabled")).toBe(false);
    expect(screen.getByRole("button", { name: "Pause" }).hasAttribute("disabled")).toBe(false);
    expect(screen.getAllByText("Publish Q1 operating cadence").length).toBeGreaterThan(0);

    // Manual Refresh now succeeds without hiding permanent SSE error banner.
    fireEvent.click(screen.getByRole("button", { name: "Refresh now" }));
    await waitFor(() => {
      expect(screen.getByText("Live event stream unavailable")).toBeTruthy();
    });
  });

  it("does not dispatch trailing frames in the same SSE chunk after stop() is called", async () => {
    const encoder = new TextEncoder();
    const seen: string[] = [];
    const mockFetch: typeof fetch = vi.fn(async () => {
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(
            encoder.encode(
              'id: ev-first\nevent: work.updated\ndata: {"n":1}\n\n' +
                'id: ev-second\nevent: work.updated\ndata: {"n":2}\n\n',
            ),
          );
        },
      });
      return new Response(body, { status: 200 });
    });

    const stop = subscribeAdminEvents({
      baseUrl: "https://board.example.com",
      token: "tok",
      fetchImpl: mockFetch,
      onStateChange: () => undefined,
      onEvent: (ev) => {
        seen.push(ev.event_id);
        stop();
      },
    });

    await vi.waitFor(() => {
      expect(seen).toEqual(["ev-first"]);
    });
    await new Promise((r) => setTimeout(r, 20));
    expect(seen).toEqual(["ev-first"]);
  });

  it("keeps an unresolved full-sync slice failure visible across unrelated narrow topic refreshes", async () => {
    const state = {
      failWorkAndBriefings: false,
      failTopicWork: false,
      workTitle: "Publish Q1 operating cadence",
    };
    const baseFetch = makeResilientSeedFetch(state);
    let failAudit = true;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/v1/admin/actions/call")) {
          const parsed = JSON.parse(String(init?.body ?? "{}")) as { action: string };
          if (parsed.action === "audit.list" && failAudit) {
            return jsonResponse({ detail: "Audit store unavailable" }, 503);
          }
        }
        return baseFetch(input, init);
      }),
    );

    const api = new SourdoughAdminClient("http://127.0.0.1:8080", "tok");
    const callbacks = {
      onInstanceChanged: () => undefined,
      onCompanyMetadata: () => undefined,
    };

    const handles: Partial<SnapshotHarnessHandles> = {};

    render(
      <SnapshotProvider>
        <SnapshotTestHarness api={api} callbacks={callbacks} handles={handles} variant="syncOnly" />
      </SnapshotProvider>,
    );

    await act(async () => {
      await handles.fetchSnapshot?.();
    });
    expect(screen.getByTestId("sync-err").textContent).toContain("audit log");

    // Narrow work.updated refresh succeeds, but MUST NOT clear the unresolved audit log failure.
    await act(async () => {
      await handles.refreshTopics?.(new Set(["work.updated"]));
    });
    expect(screen.getByTestId("sync-err").textContent).toContain("audit log");

    // Once audit log recovers and full sync runs, syncError clears cleanly.
    failAudit = false;
    await act(async () => {
      await handles.fetchSnapshot?.();
    });
    expect(screen.getByTestId("sync-err").textContent).toBe("clean");
  });
});
