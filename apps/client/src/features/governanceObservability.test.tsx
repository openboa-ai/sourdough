import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import type { AgentDetailProjection, ControlPlaneMeta, OrgProjection } from "../api/types";
import { clearProjectionCache } from "../api/useProjection";
import { ControlPlaneProvider } from "../state/ControlPlaneContext";
import { OutboxProvider } from "../state/OutboxContext";
import { PreferencesProvider } from "../state/PreferencesContext";
import { RouterProvider } from "../state/RouterContext";
import { AgentDeskAuthoritySection } from "./agents/detail/AgentDeskAuthoritySection";
import { OrgReportsView } from "./company/OrgReportsView";
import { DaemonDiagnosticsPanel } from "./system/DaemonDiagnosticsPanel";

beforeAll(() => {
  if (typeof window.matchMedia !== "function") {
    Object.defineProperty(window, "matchMedia", {
      writable: true,
      value: (query: string) => ({
        matches: false,
        media: query,
        onchange: null,
        addListener: () => {},
        removeListener: () => {},
        addEventListener: () => {},
        removeEventListener: () => {},
        dispatchEvent: () => false,
      }),
    });
  }
  if (typeof globalThis.ResizeObserver === "undefined") {
    globalThis.ResizeObserver = class ResizeObserver {
      observe() {}
      unobserve() {}
      disconnect() {}
    };
  }
  if (typeof Element.prototype.getAnimations !== "function") {
    Element.prototype.getAnimations = () => [];
  }
});

function Providers({ children }: { children: ReactNode }) {
  return (
    <PreferencesProvider>
      <RouterProvider>
        <ControlPlaneProvider onClearCache={clearProjectionCache}>
          <OutboxProvider>{children}</OutboxProvider>
        </ControlPlaneProvider>
      </RouterProvider>
    </PreferencesProvider>
  );
}

const SAMPLE_META: ControlPlaneMeta = {
  control_plane_version: "1",
  company_id: "co-gov",
  company_name: "Gov Co",
  charter_revision: "1",
  founder_id: "agent-founder",
  store_key: "store-gov",
  service_incarnation_id: "inc-gov",
  schema_version: 1,
  operational_status: "live",
  active_pauses: [],
  active_domains: [],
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
  supported_projections: ["org", "agents-graph"],
  supported_commands: {
    "skill.rollback": ["1"],
    "desk.rollback_memory": ["1"],
  },
};

afterEach(() => {
  vi.restoreAllMocks();
  clearProjectionCache();
});

describe("Board Client governance & observability UI", () => {
  it("renders last_dream_skip_reason and memory_finalizer_error_count warning in DaemonDiagnosticsPanel", () => {
    render(
      <DaemonDiagnosticsPanel
        eventSeq={18}
        health={{
          running: true,
          ticks_completed: 9,
          runs_executed: 4,
          timers_fired: 1,
          events_routed: 6,
          last_tick_at_ns: 1_796_000_000_000_000_000,
          last_error: null,
          sleep_state: "awake",
          wake_count: 3,
          last_wake_reason: "channel_message",
          last_good_tick_at_ns: 1_796_000_000_000_000_000,
          recovered_runs_count: 0,
          last_dream_skip_reason: "cli_runtime_unavailable",
          memory_finalizer_error_count: 2,
        }}
      />
    );

    expect(screen.getByText("Last Dream Gate")).toBeTruthy();
    expect(screen.getByText("cli_runtime_unavailable")).toBeTruthy();
    expect(screen.getByText("Memory Finalizer Errors")).toBeTruthy();
    expect(
      screen.getByText("Post-Shift Memory Finalizer Errors Detected")
    ).toBeTruthy();
  });

  it("renders Shared Skills tab with project scope badge and inline rollback confirmation", async () => {
    const sampleOrg: OrgProjection = {
      projection: "org-v1",
      company_id: "co-gov",
      as_of_ns: 1_796_000_000_000_000_000,
      event_seq: 12,
      roster: [],
      publications: [],
      shared_skills: [
        {
          artifact_id: "skill:co-gov:alpha-check",
          slug: "alpha-check",
          title: "Alpha Check",
          scope_kind: "project",
          visibility: "project",
          channel_id: "ch-alpha",
          channel_name: "alpha-ops",
          revision: 2,
          status: "active",
          author_id: "agent-founder",
          updated_at_ns: 1_796_000_000_000_000_000,
        },
        {
          artifact_id: "skill:co-gov:daily-brief",
          slug: "daily-brief",
          title: "Daily Brief",
          scope_kind: "company",
          visibility: "company",
          channel_id: null,
          channel_name: null,
          revision: 1,
          status: "active",
          author_id: "agent-founder",
          updated_at_ns: 1_796_000_000_000_000_000,
        },
      ],
      delegated_hr_custody: {
        board_can_retire: false,
        policy_notice: "Custody preserved",
        archived_employees: [],
      },
    };

    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (url.includes("/v1/meta")) {
        return new Response(JSON.stringify(SAMPLE_META), { status: 200 });
      }
      if (url.includes("/v1/projections/org")) {
        return new Response(JSON.stringify(sampleOrg), { status: 200 });
      }
      if (url.includes("/v1/projections/agents-graph")) {
        return new Response(
          JSON.stringify({
            projection: "agents-graph-v1",
            company_id: "co-gov",
            as_of_ns: 1_796_000_000_000_000_000,
            event_seq: 12,
            default_view_mode: "graph",
            nodes: [],
            edges: [],
          }),
          { status: 200 }
        );
      }
      if (url.includes("/v1/commands")) {
        return new Response(
          JSON.stringify({
            status: "found",
            company_id: "co-gov",
            command_id: "cmd-1",
            state: "applied",
          }),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });

    render(
      <Providers>
        <OrgReportsView />
      </Providers>
    );

    const skillsTab = await screen.findByRole("tab", { name: /Shared Skills \(2\)/i });
    fireEvent.click(skillsTab);

    expect(await screen.findByText("Alpha Check")).toBeTruthy();
    expect(screen.getByText("Project · alpha-ops")).toBeTruthy();
    expect(screen.getByText("Daily Brief")).toBeTruthy();

    const rbButtons = screen.getAllByRole("button", { name: "Roll back" });
    expect(rbButtons.length).toBe(2);
    fireEvent.click(rbButtons[0]);
    expect(
      await screen.findByText(/Roll back shared skill "alpha-check"\?/i)
    ).toBeTruthy();

    // Switching directly to another active skill must re-latch confirmation cleanly.
    fireEvent.click(rbButtons[1]);
    expect(
      await screen.findByText(/Roll back shared skill "daily-brief"\?/i)
    ).toBeTruthy();
    const reasonInput = screen.getByPlaceholderText(/Reason for rolling back/i);
    fireEvent.change(reasonInput, { target: { value: "Supersede daily brief" } });
    const confirmBtn = screen.getByRole("button", { name: "Confirm Skill Rollback" });
    expect((confirmBtn as HTMLButtonElement).disabled).toBe(false);
    expect(fetchMock).toHaveBeenCalled();
  });

  it("renders Dream progress and snapshot rollback confirmation in AgentDeskAuthoritySection", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (url.includes("/v1/meta")) {
        return new Response(JSON.stringify(SAMPLE_META), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });

    const detail: AgentDetailProjection = {
      projection: "agent-detail-v1",
      company_id: "co-gov",
      as_of_ns: 1_796_000_000_000_000_000,
      event_seq: 12,
      profile: {
        agent_id: "agent-founder",
        display_name: "Founder CEO",
        role_label: "Founder",
        avatar_variant: "cobalt" as AgentDetailProjection["profile"]["avatar_variant"],
        avatar_state: "ready",
        live_status: "ready",
        archived: false,
        current_task: "Ready",
        last_event_seq: 12,
        active_run: null,
        monthly_budget_minor: 0,
        memory_summary: {
          file_count: 3,
          total_bytes: 1200,
          memory_md_lines: 20,
          memory_md_bytes: 500,
          last_episode_date: "2026-12-01",
          last_dream_at_ns: 1_796_000_000_000_000_000,
          completed_shifts_since_dream: 2,
          last_version_id: "1796000000_snap1",
          available_version_ids: ["1796000000_snap1"],
          notice: "Isolated Desk memory.",
        },
        published_count: 0,
        grant_scope: "founder",
        execution_profile: "default",
        grant_id: null,
        archive_reason: null,
        allocated_turns: null,
        is_ceo: true,
      },
      desk_workspace: {
        execution_profile: "default",
        desk_manifest_revision: "v1",
        memory_summary: {
          file_count: 3,
          total_bytes: 1200,
          memory_md_lines: 20,
          memory_md_bytes: 500,
          last_episode_date: "2026-12-01",
          last_dream_at_ns: 1_796_000_000_000_000_000,
          completed_shifts_since_dream: 2,
          last_version_id: "1796000000_snap2",
          available_version_ids: ["1796000000_snap2", "1796000000_snap1"],
          notice: "Isolated Desk memory.",
        },
        published_count: 0,
        work_run_count: 5,
      },
      authority_budget: {
        grant_id: null,
        grant_scope: "founder",
        can_hire: true,
        hiring_slots: null,
        hiring_turns: null,
        monthly_budget_minor: 0,
        allocated_turns: null,
        prohibitions: [],
      },
      tabs: {
        inbox_items: [],
        interactions_and_talks: [],
        published_reports: [],
      },
    };

    render(
      <Providers>
        <AgentDeskAuthoritySection data={detail} />
      </Providers>
    );

    expect(screen.getByText("Dream Consolidation")).toBeTruthy();
    expect(screen.getByText(/2 \/ 3 shifts/)).toBeTruthy();
    expect(screen.getByText("2 available")).toBeTruthy();

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Roll back memory" })).toBeTruthy();
    });
    fireEvent.click(screen.getByRole("button", { name: "Roll back memory" }));
    expect(
      await screen.findByText(/Roll back curated memory for Founder CEO\?/i)
    ).toBeTruthy();

    // Selecting a non-default snapshot pill must re-latch confirmation cleanly.
    fireEvent.click(screen.getByRole("button", { name: "1796000000_snap1" }));
    const reasonInput = screen.getByPlaceholderText(
      /Reason for rolling back curated memory/i
    );
    fireEvent.change(reasonInput, {
      target: { value: "Restore older verified snapshot" },
    });
    const confirmBtn = screen.getByRole("button", {
      name: "Confirm Memory Rollback",
    });
    expect((confirmBtn as HTMLButtonElement).disabled).toBe(false);
  });
});
