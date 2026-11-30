import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ControlPlaneMeta } from "../api/types";
import { DaemonDiagnosticsPanel } from "../features/system/DaemonDiagnosticsPanel";
import { ControlPlaneProvider, useControlPlane } from "./ControlPlaneContext";
import { PreferencesProvider } from "./PreferencesContext";
import { RouterProvider } from "./RouterContext";

function makeMeta(overrides?: Partial<ControlPlaneMeta["resident_health"]>): ControlPlaneMeta {
  return {
    control_plane_version: "1",
    company_id: "co-p1",
    charter_revision: "charter-v1",
    founder_id: "agent-founder",
    store_key: "store-p1",
    service_incarnation_id: "inc-p1",
    schema_version: 1,
    active_domains: ["core"],
    daemon_pid: 1234,
    event_seq: 12,
    board_access: {
      bootstrap_locked: false,
      role: "board_control",
      principal_id: "board-owner",
      binding_revision: 1,
    },
    pending_approvals_count: 0,
    active_restrictions_count: 0,
    supported_projections: [],
    supported_commands: {},
    resident_health: {
      running: true,
      sleep_state: "awake",
      ticks_completed: 5,
      runs_executed: 1,
      triggers_enqueued: 0,
      wake_count: 2,
      last_wake_reason: "startup",
      recovered_runs_count: 0,
      last_tick_at_ns: 1_700_000_000_000_000_000,
      last_good_tick_at_ns: 1_700_000_000_000_000_000,
      last_error: null,
      ...overrides,
    },
  };
}

function HealthProbe() {
  const { meta } = useControlPlane();
  return <DaemonDiagnosticsPanel health={meta?.resident_health} eventSeq={meta?.event_seq ?? 0} />;
}

describe("ControlPlaneContext resident_health idle refresh", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("refreshes /api/v1/meta independently of audit events so sleep transitions and scheduler errors surface while live", async () => {
    let metaCalls = 0;
    let eventCalls = 0;
    const snapshots: ControlPlaneMeta[] = [
      makeMeta({ sleep_state: "awake", ticks_completed: 5, last_error: null }),
      makeMeta({
        sleep_state: "sleeping",
        ticks_completed: 9,
        last_error: "scheduler tick lease timeout",
      }),
    ];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.includes("/api/v1/meta")) {
        const idx = Math.min(metaCalls, snapshots.length - 1);
        metaCalls += 1;
        return new Response(JSON.stringify(snapshots[idx]), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.includes("/api/v1/events")) {
        eventCalls += 1;
        if (eventCalls > 2) {
          return await new Promise<Response>((_resolve, reject) => {
            init?.signal?.addEventListener("abort", () =>
              reject(new DOMException("Aborted", "AbortError"))
            );
          });
        }
        return new Response("", {
          status: 200,
          headers: { "Content-Type": "application/x-ndjson" },
        });
      }
      return new Response("{}", { status: 200 });
    });

    render(
      <PreferencesProvider>
        <RouterProvider>
          <ControlPlaneProvider idleMetaRefreshMs={25}>
            <HealthProbe />
          </ControlPlaneProvider>
        </RouterProvider>
      </PreferencesProvider>
    );

    await waitFor(() => {
      expect(screen.getAllByText("Awake").length).toBeGreaterThan(0);
    });

    await waitFor(
      () => {
        expect(metaCalls).toBeGreaterThanOrEqual(2);
        expect(screen.getAllByText("Sleeping").length).toBeGreaterThan(0);
        expect(screen.getByText("scheduler tick lease timeout")).toBeTruthy();
      },
      { timeout: 3000 }
    );
  });

  it("persists initial lastSeenSeq to host, paginates since-last-visit events, and dispatches exact daemon notifications", async () => {
    window.localStorage.clear();
    const putPrefsBodies: Array<Record<string, unknown>> = [];
    const postedNotifications: Array<Record<string, unknown>> = [];
    (window as unknown as Record<string, unknown>).webkit = {
      messageHandlers: {
        sdNotify: {
          postMessage: (msg: Record<string, unknown>) => {
            postedNotifications.push(msg);
          },
        },
      },
    };

    // Part A: First visit with empty host prefs must persist initial baseline lastSeenSeq to host.
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.includes("/api/v1/meta")) {
        return new Response(JSON.stringify({ ...makeMeta(), event_seq: 12 }), { status: 200 });
      }
      if (url === "/api/local/preferences" && method === "GET") {
        return new Response(JSON.stringify({ preferences: {} }), { status: 200 });
      }
      if (url === "/api/local/preferences" && method === "PUT") {
        if (typeof init?.body === "string") {
          putPrefsBodies.push(JSON.parse(init.body));
        }
        return new Response(JSON.stringify({ preferences: {} }), { status: 200 });
      }
      if (url.includes("/api/v1/events")) {
        return await new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () =>
            reject(new DOMException("Aborted", "AbortError"))
          );
        });
      }
      return new Response("{}", { status: 200 });
    });

    const first = render(
      <PreferencesProvider>
        <RouterProvider>
          <ControlPlaneProvider idleMetaRefreshMs={60_000}>
            <HealthProbe />
          </ControlPlaneProvider>
        </RouterProvider>
      </PreferencesProvider>
    );

    await waitFor(() => {
      expect(putPrefsBodies.some((p) => p.lastSeenSeq === 12)).toBe(true);
    });
    first.unmount();
    vi.restoreAllMocks();
    window.localStorage.clear();

    // Part B: Return visit with > 100 events paginates cleanly and live stream emits exact daemon event notifications.
    let liveStreamSent = false;
    function SummaryProbe() {
      const { sinceLastVisit } = useControlPlane();
      if (!sinceLastVisit) return <div>no-summary</div>;
      return (
        <div data-testid="summary">
          {`${sinceLastVisit.fromSeq}-${sinceLastVisit.toSeq}:${sinceLastVisit.totalEvents}:a${sinceLastVisit.newApprovals}:f${sinceLastVisit.newFills}:r${sinceLastVisit.newRestrictions}:c${sinceLastVisit.ceoReplies}`}
        </div>
      );
    }

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.includes("/api/v1/meta")) {
        return new Response(JSON.stringify({ ...makeMeta(), event_seq: 115 }), { status: 200 });
      }
      if (url === "/api/local/preferences" && method === "GET") {
        return new Response(
          JSON.stringify({
            preferences: {
              lastSeenSeq: 10,
              notificationsEnabled: true,
            },
          }),
          { status: 200 }
        );
      }
      if (url.includes("/api/v1/events")) {
        const parsedUrl = new URL(url, "http://127.0.0.1");
        const afterSeq = Number(parsedUrl.searchParams.get("after_seq") ?? "0");
        if (afterSeq === 10) {
          // Batch 1: events 11..110 (100 events)
          const lines: string[] = [];
          for (let seq = 11; seq <= 110; seq += 1) {
            const eventType =
              seq === 20
                ? "governance.decision_opened"
                : seq === 50
                  ? "company_paper.order_filled"
                  : "work.completed";
            lines.push(
              JSON.stringify({
                event_seq: seq,
                event_type: eventType,
                entity_id: `ent-${seq}`,
                recorded_at_ns: 1_700_000_000_000_000_000,
              })
            );
          }
          return new Response(lines.join("\n") + "\n", {
            status: 200,
            headers: { "Content-Type": "application/x-ndjson" },
          });
        }
        if (afterSeq === 110) {
          // Batch 2: events 111..115 (5 events across page boundary!)
          const lines = [
            { event_seq: 111, event_type: "governance.restriction_applied", entity_id: "r-1" },
            { event_seq: 112, event_type: "governance.system_restriction_applied", entity_id: "r-2" },
            { event_seq: 113, event_type: "governance.restriction_cleared", entity_id: "r-1" },
            { event_seq: 114, event_type: "ceo.message_replied", entity_id: "m-1" },
            { event_seq: 115, event_type: "company_live.order_filled", entity_id: "f-2" },
          ].map((e) => JSON.stringify({ ...e, recorded_at_ns: 1_700_000_000_000_000_000 }));
          return new Response(lines.join("\n") + "\n", {
            status: 200,
            headers: { "Content-Type": "application/x-ndjson" },
          });
        }
        if (afterSeq === 115 && !liveStreamSent) {
          liveStreamSent = true;
          const lines = [
            { event_seq: 116, event_type: "governance.decision_opened", entity_id: "q-live" },
            { event_seq: 117, event_type: "governance.system_restriction_applied", entity_id: "r-live" },
          ].map((e) => JSON.stringify({ ...e, recorded_at_ns: 1_700_000_000_000_000_000 }));
          return new Response(lines.join("\n") + "\n", {
            status: 200,
            headers: { "Content-Type": "application/x-ndjson" },
          });
        }
        return await new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () =>
            reject(new DOMException("Aborted", "AbortError"))
          );
        });
      }
      return new Response("{}", { status: 200 });
    });

    render(
      <PreferencesProvider>
        <RouterProvider>
          <ControlPlaneProvider idleMetaRefreshMs={60_000}>
            <SummaryProbe />
          </ControlPlaneProvider>
        </RouterProvider>
      </PreferencesProvider>
    );

    await waitFor(() => {
      expect(screen.getByTestId("summary").textContent).toBe("10-115:105:a1:f2:r2:c1");
    });

    await waitFor(() => {
      expect(postedNotifications).toEqual(
        expect.arrayContaining([
          expect.objectContaining({ category: "approval", route: "/approvals/q-live" }),
          expect.objectContaining({ category: "restriction", route: "/controls" }),
        ])
      );
    });

    delete (window as unknown as Record<string, unknown>).webkit;
  });

  it("hydrates host notificationsEnabled=false before evaluating startup daemon error alerts on macOS restart", async () => {
    window.localStorage.clear();
    document.documentElement.dataset.desktopHost = "macos";
    const postedNotifications: Array<Record<string, unknown>> = [];
    (window as unknown as Record<string, unknown>).webkit = {
      messageHandlers: {
        sdNotify: {
          postMessage: (msg: Record<string, unknown>) => {
            postedNotifications.push(msg);
          },
        },
      },
    };

    let resolvePrefs!: (res: Response) => void;
    const prefsPromise = new Promise<Response>((resolve) => {
      resolvePrefs = resolve;
    });

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.includes("/api/v1/meta")) {
        return new Response(
          JSON.stringify(makeMeta({ last_error: "broker websocket disconnected" })),
          { status: 200 }
        );
      }
      if (url === "/api/local/preferences" && method === "GET") {
        return await prefsPromise;
      }
      if (url.includes("/api/v1/events")) {
        return await new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () =>
            reject(new DOMException("Aborted", "AbortError"))
          );
        });
      }
      return new Response("{}", { status: 200 });
    });

    render(
      <PreferencesProvider>
        <RouterProvider>
          <ControlPlaneProvider idleMetaRefreshMs={60_000}>
            <HealthProbe />
          </ControlPlaneProvider>
        </RouterProvider>
      </PreferencesProvider>
    );

    await waitFor(() => {
      expect(screen.getByText("broker websocket disconnected")).toBeTruthy();
    });
    // Before preferences hydrate, no startup alert may fire.
    expect(postedNotifications).toHaveLength(0);

    // Resolve host preferences with notifications muted.
    resolvePrefs(
      new Response(
        JSON.stringify({ preferences: { notificationsEnabled: false, lastSeenSeq: 12 } }),
        { status: 200 }
      )
    );

    await new Promise((r) => setTimeout(r, 30));
    expect(postedNotifications).toHaveLength(0);

    delete document.documentElement.dataset.desktopHost;
    delete (window as unknown as Record<string, unknown>).webkit;
  });

  it("buffers live approval interrupts arriving before preference hydration and delivers them once enabled", async () => {
    window.localStorage.clear();
    const postedNotifications: Array<Record<string, unknown>> = [];
    (window as unknown as Record<string, unknown>).webkit = {
      messageHandlers: {
        sdNotify: {
          postMessage: (msg: Record<string, unknown>) => {
            postedNotifications.push(msg);
          },
        },
      },
    };

    let resolvePrefs!: (res: Response) => void;
    const prefsPromise = new Promise<Response>((resolve) => {
      resolvePrefs = resolve;
    });
    let liveSent = false;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.includes("/api/v1/meta")) {
        return new Response(JSON.stringify(makeMeta({ last_error: null })), { status: 200 });
      }
      if (url === "/api/local/preferences" && method === "GET") {
        return await prefsPromise;
      }
      if (url.includes("/api/v1/events")) {
        if (!liveSent) {
          liveSent = true;
          return new Response(
            JSON.stringify({
              event_seq: 13,
              event_type: "governance.decision_opened",
              entity_id: "q-early",
              recorded_at_ns: 1_700_000_000_000_000_000,
            }) + "\n",
            { status: 200, headers: { "Content-Type": "application/x-ndjson" } }
          );
        }
        return await new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () =>
            reject(new DOMException("Aborted", "AbortError"))
          );
        });
      }
      return new Response("{}", { status: 200 });
    });

    render(
      <PreferencesProvider>
        <RouterProvider>
          <ControlPlaneProvider idleMetaRefreshMs={60_000}>
            <HealthProbe />
          </ControlPlaneProvider>
        </RouterProvider>
      </PreferencesProvider>
    );

    // Wait for the early live event to be consumed while prefs are still pending.
    await waitFor(() => expect(liveSent).toBe(true));
    await new Promise((r) => setTimeout(r, 25));
    expect(postedNotifications).toHaveLength(0);

    // Hydrate host preferences with notificationsEnabled: true -> buffered interrupt delivers!
    resolvePrefs(
      new Response(
        JSON.stringify({ preferences: { notificationsEnabled: true, lastSeenSeq: 12 } }),
        { status: 200 }
      )
    );

    await waitFor(() => {
      expect(postedNotifications).toEqual(
        expect.arrayContaining([
          expect.objectContaining({ category: "approval", route: "/approvals/q-early" }),
        ])
      );
    });

    delete (window as unknown as Record<string, unknown>).webkit;
  });

  it("recognizes canonical approval:opened, company:pause_activated, message:posted, and trading:order_filled topics", async () => {
    const postedNotifications: unknown[] = [];
    (window as unknown as Record<string, unknown>).webkit = {
      messageHandlers: {
        sdNotify: {
          postMessage: (payload: unknown) => {
            postedNotifications.push(payload);
          },
        },
      },
    };

    let liveSent = false;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.includes("/api/v1/meta")) {
        return new Response(
          JSON.stringify({ ...makeMeta({ last_error: null }), event_seq: 16 }),
          { status: 200 }
        );
      }
      if (url === "/api/local/preferences" && method === "GET") {
        return new Response(
          JSON.stringify({ preferences: { notificationsEnabled: true, lastSeenSeq: 12 } }),
          { status: 200 }
        );
      }
      if (url.includes("/api/v1/events")) {
        if (url.includes("after_seq=12") && url.includes("wait_ms=0")) {
          const lines = [
            {
              event_seq: 13,
              event_type: "approval:opened",
              entity_id: "approval:apr-new-1",
              recorded_at_ns: 1_700_000_000_000_000_000,
              payload: { approval_id: "apr-new-1" },
            },
            {
              event_seq: 14,
              event_type: "company:pause_activated",
              entity_id: "pause:p-new-1",
              recorded_at_ns: 1_700_000_000_000_000_001,
              payload: { pause_id: "p-new-1" },
            },
            {
              event_seq: 15,
              event_type: "message:posted",
              entity_id: "channel:board",
              recorded_at_ns: 1_700_000_000_000_000_002,
              payload: { sender_id: "agent-founder" },
            },
            {
              event_seq: 16,
              event_type: "trading:order_filled",
              entity_id: "trading:book:b1",
              recorded_at_ns: 1_700_000_000_000_000_003,
              payload: { fill_id: "fill-1" },
            },
          ];
          return new Response(
            lines.map((l) => JSON.stringify(l)).join("\n") + "\n",
            { status: 200, headers: { "Content-Type": "application/x-ndjson" } }
          );
        }
        if (!liveSent) {
          liveSent = true;
          const live = [
            {
              event_seq: 17,
              event_type: "approval:opened",
              entity_id: "approval:apr-live-1",
              recorded_at_ns: 1_700_000_000_000_000_004,
              payload: { approval_id: "apr-live-1" },
            },
            {
              event_seq: 18,
              event_type: "company:pause_activated",
              entity_id: "pause:p-live-1",
              recorded_at_ns: 1_700_000_000_000_000_005,
              payload: { pause_id: "p-live-1" },
            },
          ];
          return new Response(
            live.map((l) => JSON.stringify(l)).join("\n") + "\n",
            { status: 200, headers: { "Content-Type": "application/x-ndjson" } }
          );
        }
        return await new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () =>
            reject(new DOMException("Aborted", "AbortError"))
          );
        });
      }
      return new Response("{}", { status: 200 });
    });

    render(
      <PreferencesProvider>
        <RouterProvider>
          <ControlPlaneProvider idleMetaRefreshMs={60_000}>
            <HealthProbe />
          </ControlPlaneProvider>
        </RouterProvider>
      </PreferencesProvider>
    );

    await waitFor(() => {
      expect(postedNotifications).toEqual(
        expect.arrayContaining([
          expect.objectContaining({ category: "approval", route: "/approvals/apr-live-1" }),
          expect.objectContaining({ category: "restriction", route: "/controls" }),
        ])
      );
    });

    delete (window as unknown as Record<string, unknown>).webkit;
  });
});
