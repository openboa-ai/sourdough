import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ControlPlaneMeta } from "../../api/types";
import { clearProjectionCache } from "../../api/useProjection";
import { ApprovalsCacheProvider } from "../../state/ApprovalsCacheContext";
import { ControlPlaneProvider } from "../../state/ControlPlaneContext";
import { OutboxProvider } from "../../state/OutboxContext";
import { PreferencesProvider } from "../../state/PreferencesContext";
import { RouterProvider } from "../../state/RouterContext";
import { AppShell } from "./AppShell";

function buildMeta(overrides: Partial<ControlPlaneMeta> = {}): ControlPlaneMeta {
  return {
    control_plane_version: "control-plane-v1",
    company_id: "co-sysctrl-1",
    company_name: "Sourdough Capital",
    charter_revision: "charter-v1",
    founder_id: "founder-1",
    store_key: "1:100",
    service_incarnation_id: "inc-1",
    schema_version: 1,
    active_domains: ["core", "trading"],
    daemon_pid: 12345,
    event_seq: 10,
    board_access: {
      bootstrap_locked: false,
      principal_id: "board-owner",
      role: "board_control",
      binding_revision: 1,
    },
    pending_approvals_count: 0,
    active_restrictions_count: 0,
    operational_status: {
      state: "running",
      company_paused: false,
      active_company_pauses: [],
      active_runs_count: 0,
    },
    supported_projections: ["trading-desk-v1", "restrictions-v1"],
    supported_commands: {
      pause_company: ["restriction-command-v1"],
      resume_company: ["restriction-command-v1"],
      emergency_shutdown: ["system-control-v1"],
    },
    resident_health: null,
    ...overrides,
  };
}

function Providers({ children }: { children: ReactNode }) {
  return (
    <PreferencesProvider>
      <RouterProvider>
        <ControlPlaneProvider onClearCache={clearProjectionCache}>
          <OutboxProvider>
            <ApprovalsCacheProvider>{children}</ApprovalsCacheProvider>
          </OutboxProvider>
        </ControlPlaneProvider>
      </RouterProvider>
    </PreferencesProvider>
  );
}

describe("SystemControlBar & Emergency Kill Switch", () => {
  beforeEach(() => {
    clearProjectionCache();
    window.history.replaceState({}, "", "/");
    vi.restoreAllMocks();
    if (typeof Element.prototype.getAnimations !== "function") {
      Element.prototype.getAnimations = () => [];
    }
    if (typeof globalThis.ResizeObserver !== "function") {
      globalThis.ResizeObserver = class ResizeObserver {
        observe() {}
        unobserve() {}
        disconnect() {}
      };
    }
    if (typeof window.matchMedia !== "function") {
      Object.defineProperty(window, "matchMedia", {
        writable: true,
        configurable: true,
        value: (query: string) => ({
          matches: false,
          media: query,
          onchange: null,
          addListener: () => undefined,
          removeListener: () => undefined,
          addEventListener: () => undefined,
          removeEventListener: () => undefined,
          dispatchEvent: () => false,
        }),
      });
    }
  });

  afterEach(() => {
    vi.restoreAllMocks();
    delete (window as unknown as { webkit?: unknown }).webkit;
    delete (window as unknown as { __sdManagedRestartSupported?: unknown })
      .__sdManagedRestartSupported;
  });

  it("renders Live pill and dispatches pause_company on Pause click", async () => {
    const submitted: Array<Record<string, unknown>> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.startsWith("/api/v1/meta")) {
        return new Response(JSON.stringify(buildMeta()), { status: 200 });
      }
      if (url.startsWith("/api/v1/events")) {
        return await new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () =>
            reject(new DOMException("Aborted", "AbortError"))
          );
        });
      }
      if (url === "/api/local/pending") {
        return new Response(JSON.stringify({ pending: null }), { status: 200 });
      }
      if (url === "/api/local/preferences") {
        return new Response(JSON.stringify({ preferences: {} }), { status: 200 });
      }
      if (url === "/api/v1/commands" && init?.method === "POST") {
        const body = JSON.parse(String(init.body ?? "{}"));
        submitted.push(body);
        return new Response(
          JSON.stringify({
            status: "found",
            company_id: "co-sysctrl-1",
            command_id: body.command_id,
            command_type: body.command_type,
            state: "applied",
            disposition: "applied",
            effective_revision: 1,
            recorded_at_ns: 1000,
            result: { restriction_id: body.preconditions.restriction_id },
          }),
          { status: 200 }
        );
      }
      return new Response("Not found", { status: 404 });
    });

    render(
      <Providers>
        <AppShell>
          <div>Dashboard body</div>
        </AppShell>
      </Providers>
    );

    const statusBtn = await screen.findByRole("button", {
      name: /System status: Live/i,
    });
    expect(statusBtn).toBeInTheDocument();

    const pauseBtn = screen.getByRole("button", {
      name: "Pause company operations",
    });
    await waitFor(() => expect(pauseBtn).not.toBeDisabled());
    fireEvent.click(pauseBtn);

    await waitFor(() => expect(submitted.length).toBe(1));
    expect(submitted[0].command_type).toBe("pause_company");
    expect(submitted[0].contract_version).toBe("restriction-command-v1");
    expect((submitted[0].payload as Record<string, unknown>).cause_category).toBe(
      "board_pause"
    );
    expect((submitted[0].payload as Record<string, unknown>).scope_ref).toBe(
      "company:all"
    );
  });

  it("renders Paused pill and dispatches resume_company for a single releasable pause", async () => {
    const submitted: Array<Record<string, unknown>> = [];
    const pausedMeta = buildMeta({
      active_restrictions_count: 1,
      operational_status: {
        state: "paused",
        company_paused: true,
        active_company_pauses: [
          {
            restriction_id: "kill-switch-1",
            cause_category: "emergency_shutdown",
            scope_ref: "company:all",
            restriction_revision: 1,
            operator_releasable: true,
            reason: "Prior kill switch halt",
          },
        ],
        active_runs_count: 0,
      },
    });
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.startsWith("/api/v1/meta")) {
        return new Response(JSON.stringify(pausedMeta), { status: 200 });
      }
      if (url.startsWith("/api/v1/events")) {
        return await new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () =>
            reject(new DOMException("Aborted", "AbortError"))
          );
        });
      }
      if (url === "/api/local/pending") {
        return new Response(JSON.stringify({ pending: null }), { status: 200 });
      }
      if (url === "/api/local/preferences") {
        return new Response(JSON.stringify({ preferences: {} }), { status: 200 });
      }
      if (url === "/api/v1/commands" && init?.method === "POST") {
        const body = JSON.parse(String(init.body ?? "{}"));
        submitted.push(body);
        return new Response(
          JSON.stringify({
            status: "found",
            company_id: "co-sysctrl-1",
            command_id: body.command_id,
            command_type: body.command_type,
            state: "applied",
            disposition: "applied",
            effective_revision: 2,
            recorded_at_ns: 2000,
            result: { restriction_id: "kill-switch-1", remaining_active_causes: 0 },
          }),
          { status: 200 }
        );
      }
      return new Response("Not found", { status: 404 });
    });

    render(
      <Providers>
        <AppShell>
          <div>Dashboard body</div>
        </AppShell>
      </Providers>
    );

    expect(
      await screen.findByRole("button", { name: /System status: Paused/i })
    ).toBeInTheDocument();

    const resumeBtn = screen.getByRole("button", {
      name: "Resume company operations",
    });
    await waitFor(() => expect(resumeBtn).not.toBeDisabled());
    fireEvent.click(resumeBtn);

    await waitFor(() => expect(submitted.length).toBe(1));
    expect(submitted[0].command_type).toBe("resume_company");
    expect(submitted[0].preconditions).toEqual({
      charter_revision: "charter-v1",
      restriction_id: "kill-switch-1",
      expected_restriction_revision: 1,
    });
  });

  it("clears stacked operator-releasable pauses (e.g. board_pause + emergency_shutdown) on single Resume click", async () => {
    const submitted: Array<Record<string, unknown>> = [];
    const stackedMeta = buildMeta({
      active_restrictions_count: 2,
      operational_status: {
        state: "paused",
        company_paused: true,
        active_company_pauses: [
          {
            restriction_id: "kill-switch-2",
            cause_category: "emergency_shutdown",
            scope_ref: "company:all",
            restriction_revision: 1,
            operator_releasable: true,
            reason: "Board emergency kill switch",
          },
          {
            restriction_id: "rest-board-2",
            cause_category: "board_pause",
            scope_ref: "company:all",
            restriction_revision: 1,
            operator_releasable: true,
            reason: "Paused from top bar",
          },
        ],
        active_runs_count: 0,
      },
    });
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.startsWith("/api/v1/meta")) {
        return new Response(JSON.stringify(stackedMeta), { status: 200 });
      }
      if (url.startsWith("/api/v1/events")) {
        return await new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () =>
            reject(new DOMException("Aborted", "AbortError"))
          );
        });
      }
      if (url === "/api/local/pending") {
        return new Response(JSON.stringify({ pending: null }), { status: 200 });
      }
      if (url === "/api/local/preferences") {
        return new Response(JSON.stringify({ preferences: {} }), { status: 200 });
      }
      if (url === "/api/v1/commands" && init?.method === "POST") {
        const body = JSON.parse(String(init.body ?? "{}"));
        submitted.push(body);
        return new Response(
          JSON.stringify({
            status: "found",
            company_id: "co-sysctrl-1",
            command_id: body.command_id,
            command_type: body.command_type,
            state: "applied",
            disposition: "applied",
            effective_revision: 2,
            recorded_at_ns: 2000,
            result: {
              restriction_id: body.preconditions.restriction_id,
              remaining_active_causes: Math.max(0, 2 - submitted.length),
            },
          }),
          { status: 200 }
        );
      }
      return new Response("Not found", { status: 404 });
    });

    render(
      <Providers>
        <AppShell>
          <div>Stacked pause body</div>
        </AppShell>
      </Providers>
    );

    const resumeBtn = await screen.findByRole("button", {
      name: /Resume company operations \(clear 2 pauses\)/i,
    });
    await waitFor(() => expect(resumeBtn).not.toBeDisabled());
    fireEvent.click(resumeBtn);

    await waitFor(() => expect(submitted.length).toBe(2));
    expect(submitted.map((c) => (c.preconditions as Record<string, unknown>).restriction_id)).toEqual([
      "kill-switch-2",
      "rest-board-2",
    ]);
  });

  it("disables Pause and Kill Switch fail-closed for board_viewer", async () => {
    const viewerMeta = buildMeta({
      board_access: {
        bootstrap_locked: false,
        principal_id: "auditor",
        role: "board_viewer",
        binding_revision: 1,
      },
    });
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.startsWith("/api/v1/meta")) {
        return new Response(JSON.stringify(viewerMeta), { status: 200 });
      }
      if (url.startsWith("/api/v1/events")) {
        return await new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () =>
            reject(new DOMException("Aborted", "AbortError"))
          );
        });
      }
      if (url === "/api/local/pending") {
        return new Response(JSON.stringify({ pending: null }), { status: 200 });
      }
      if (url === "/api/local/preferences") {
        return new Response(JSON.stringify({ preferences: {} }), { status: 200 });
      }
      return new Response("Not found", { status: 404 });
    });

    render(
      <Providers>
        <AppShell>
          <div>Viewer body</div>
        </AppShell>
      </Providers>
    );

    expect(
      await screen.findByRole("button", { name: /System status: Live/i })
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Pause company operations" })
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Emergency kill switch" })
    ).toBeDisabled();
  });

  it("requires 1-step popover confirmation for Kill Switch, keeps client open on Halted screen, and triggers sdRestart", async () => {
    const submitted: Array<Record<string, unknown>> = [];
    const nativeRestart = vi.fn();
    (window as unknown as { __sdManagedRestartSupported?: boolean }).__sdManagedRestartSupported =
      true;
    (window as unknown as { webkit?: unknown }).webkit = {
      messageHandlers: {
        sdRestart: { postMessage: nativeRestart },
      },
    };

    const busyMeta = buildMeta({
      operational_status: {
        state: "running",
        company_paused: false,
        active_company_pauses: [],
        active_runs_count: 2,
      },
    });

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.startsWith("/api/v1/meta")) {
        return new Response(JSON.stringify(busyMeta), { status: 200 });
      }
      if (url.startsWith("/api/v1/events")) {
        return await new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () =>
            reject(new DOMException("Aborted", "AbortError"))
          );
        });
      }
      if (url === "/api/local/pending") {
        return new Response(JSON.stringify({ pending: null }), { status: 200 });
      }
      if (url === "/api/local/preferences") {
        return new Response(JSON.stringify({ preferences: {} }), { status: 200 });
      }
      if (url === "/api/v1/commands" && init?.method === "POST") {
        const body = JSON.parse(String(init.body ?? "{}"));
        submitted.push(body);
        return new Response(
          JSON.stringify({
            status: "found",
            company_id: "co-sysctrl-1",
            command_id: body.command_id,
            command_type: body.command_type,
            state: "applied",
            disposition: "applied",
            effective_revision: 1,
            recorded_at_ns: 9999,
            result: {
              restriction_id: body.preconditions.restriction_id,
              interrupted_count: 2,
              interrupted_run_ids: ["run-1", "run-2"],
              reason: body.payload.reason,
              shutdown_scheduled: true,
            },
          }),
          { status: 200 }
        );
      }
      return new Response("Not found", { status: 404 });
    });

    render(
      <Providers>
        <AppShell>
          <div>Live workspace</div>
        </AppShell>
      </Providers>
    );

    const killTrigger = await screen.findByRole("button", {
      name: "Emergency kill switch",
    });
    await waitFor(() => expect(killTrigger).not.toBeDisabled());

    // First click opens popover without submitting anything.
    fireEvent.click(killTrigger);
    expect(await screen.findByText("Emergency Kill Switch")).toBeInTheDocument();
    expect(killTrigger).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText(/2 active \(will interrupt\)/i)).toBeInTheDocument();
    expect(submitted.length).toBe(0);

    // Cancel closes popover cleanly with zero submission.
    fireEvent.click(screen.getByRole("button", { name: "Cancel", hidden: true }));
    await waitFor(() =>
      expect(killTrigger).toHaveAttribute("aria-expanded", "false")
    );
    expect(submitted.length).toBe(0);

    // Reopen and confirm kill switch.
    fireEvent.click(killTrigger);
    await waitFor(() =>
      expect(killTrigger).toHaveAttribute("aria-expanded", "true")
    );
    const confirmBtn = screen.getByRole("button", {
      name: "Kill & Stop Engine",
      hidden: true,
    });
    fireEvent.click(confirmBtn);

    await waitFor(() => expect(submitted.length).toBe(1));
    expect(submitted[0].command_type).toBe("emergency_shutdown");
    expect(submitted[0].contract_version).toBe("system-control-v1");
    expect(nativeRestart).not.toHaveBeenCalled();

    // Client remains open on calm Halted screen instead of closing or erroring.
    expect(
      await screen.findByText("Engine Halted & Stopped")
    ).toBeInTheDocument();
    expect(screen.getByText("Boots safely in Paused state")).toBeInTheDocument();

    // Managed desktop restart button spawns a fresh daemon in Paused state.
    const restartBtn = screen.getByRole("button", {
      name: "Restart Engine (Paused)",
    });
    fireEvent.click(restartBtn);
    expect(nativeRestart).toHaveBeenCalledTimes(1);
  });
});
