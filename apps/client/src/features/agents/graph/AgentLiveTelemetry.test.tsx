import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import type {
  AgentDetailProjection,
  AgentNodeItem,
  AgentsGraphProjection,
} from "../../../api/types";
import { AgentDetailView } from "../detail/AgentDetailView";
import { AgentListTable } from "./AgentListTable";
import { AgentsActivityView } from "./AgentsActivityView";

const mockUseProjection = vi.fn();
const mockNavigate = vi.fn();
const mockAskCeo = vi.fn();

vi.mock("../../../api/useProjection", () => ({
  useProjection: (...args: unknown[]) => mockUseProjection(...args),
  clearProjectionCache: vi.fn(),
}));

vi.mock("../../../state/store", () => ({
  useRouter: () => ({ navigate: mockNavigate, askCeo: mockAskCeo }),
  useControlPlane: () => ({
    meta: { company_id: "co-live", founder_id: "agent-founder" },
    metaReady: true,
    linkState: "connected",
    refreshSeq: 0,
    reportApiError: vi.fn(),
  }),
  useEscapeBack: vi.fn(),
}));

vi.mock("../../../components/ContextualApprovalCard", () => ({
  ContextualApprovalList: () => null,
  usePendingApprovals: () => [],
}));

vi.mock("../detail/AgentDeskAuthoritySection", () => ({
  AgentDeskAuthoritySection: () => null,
}));

vi.mock("../detail/AgentDeskExplorerTab", () => ({
  AgentDeskExplorerTab: () => null,
}));

vi.mock("../detail/AgentWorkTab", () => ({
  AgentWorkTab: () => null,
}));

vi.mock("../detail/AgentTalksTab", () => ({
  AgentTalksTab: () => null,
}));

vi.mock("../detail/AgentReportsTab", () => ({
  AgentReportsTab: () => null,
}));

beforeAll(() => {
  if (typeof globalThis.ResizeObserver === "undefined") {
    globalThis.ResizeObserver = class ResizeObserver {
      observe() {}
      unobserve() {}
      disconnect() {}
    };
  }
  Object.defineProperty(window, "matchMedia", {
    writable: true,
    value: vi.fn().mockImplementation((query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  });
});

afterEach(() => {
  vi.useRealTimers();
  mockUseProjection.mockReset();
  cleanup();
});

function makeWorkingNode(overrides: Partial<AgentNodeItem> = {}): AgentNodeItem {
  return {
    agent_id: "agent-founder",
    display_name: "Founder",
    role_label: "Founder & CEO",
    is_ceo: true,
    avatar_variant: "wide-oval-top",
    avatar_state: "working",
    live_status: "working",
    archived: false,
    current_task: "message:posted · channel.post",
    active_run: {
      run_id: "run-live-1",
      item_id: "inb-1",
      event_id: "ev-1",
      topic: "message:posted",
      status: "running",
      fencing_token: 4,
      budget_ceiling_minor: 0,
      updated_at_ns: 1_700_000_000_000_000_000,
      current_phase: "tool_call",
      last_tool_action: "channel.post",
      last_tool_ok: true,
      tool_calls_count: 3,
      started_at_ns: 1_699_999_995_000_000_000,
      last_activity_at_ns: 1_700_000_000_000_000_000,
    },
    monthly_budget_minor: 0,
    memory_summary: {
      file_count: 2,
      total_bytes: 512,
      memory_md_lines: 12,
      memory_md_bytes: 256,
      last_episode_date: "2026-12-02",
      last_dream_at_ns: null,
      notice: "Metadata only",
    },
    published_count: 1,
    grant_scope: "founder",
    ...overrides,
  };
}

describe("AgentListTable live shift telemetry", () => {
  it("renders live active_run tool action and call count while an employee shift is executing", () => {
    const node = makeWorkingNode();
    render(
      <AgentListTable
        filteredNodes={[node]}
        nodeById={new Map([[node.agent_id, node]])}
        query=""
        statusFilter="all"
        prefersReducedMotion
        onOpenAgent={vi.fn()}
        onClearFilter={vi.fn()}
      />
    );

    expect(screen.getByText(/message:posted · channel\.post \(3\)/)).toBeTruthy();
  });

  it("renders current_phase when no tool call has executed yet", () => {
    const node = makeWorkingNode({
      current_task: "timer:due (agent:agent-founder)",
      active_run: {
        run_id: "run-live-2",
        topic: "timer:due",
        status: "running",
        fencing_token: 5,
        budget_ceiling_minor: 0,
        updated_at_ns: 1_700_000_000_000_000_000,
        current_phase: "thinking",
        last_tool_action: null,
        tool_calls_count: 0,
      },
    });
    render(
      <AgentListTable
        filteredNodes={[node]}
        nodeById={new Map([[node.agent_id, node]])}
        query=""
        statusFilter="all"
        prefersReducedMotion
        onOpenAgent={vi.fn()}
        onClearFilter={vi.fn()}
      />
    );

    expect(screen.getByText(/timer:due · thinking/)).toBeTruthy();
  });
});

function makeGraphProjection(node: AgentNodeItem): AgentsGraphProjection {
  return {
    projection: "agents-graph-v1",
    company_id: "co-live",
    as_of_ns: 1_700_000_000_000_000_000,
    event_seq: 10,
    default_view_mode: "list",
    nodes: [node],
    edges: [],
    inbox: [],
    timers: [],
    subscriptions: [],
    company_control: {
      operational_status: "running",
      active_pauses: [],
      per_agent_controls_allowed: true,
    },
  } as unknown as AgentsGraphProjection;
}

function makeDetailProjection(
  overrides: Partial<AgentDetailProjection["profile"]> = {}
): AgentDetailProjection {
  return {
    projection: "agent-detail-v1",
    company_id: "co-live",
    as_of_ns: 1_700_000_000_000_000_000,
    event_seq: 10,
    profile: {
      agent_id: "agent-founder",
      display_name: "Founder",
      role_label: "Founder & CEO",
      avatar_variant: "wide-oval-top",
      avatar_state: "working",
      live_status: "working",
      current_task: "message:posted · desk.read",
      last_event_seq: 10,
      published_count: 0,
      is_ceo: true,
      archived: false,
      grant_scope: "founder",
      monthly_budget_minor: 0,
      memory_summary: {
        file_count: 1,
        total_bytes: 128,
        memory_md_lines: 4,
        memory_md_bytes: 128,
        last_episode_date: "2026-12-02",
        last_dream_at_ns: null,
        notice: "Metadata only",
      },
      active_run: {
        run_id: "run-live-1",
        topic: "message:posted",
        status: "running",
        fencing_token: 4,
        budget_ceiling_minor: 0,
        updated_at_ns: 1_700_000_000_000_000_000,
        current_phase: "tool_call",
        last_tool_action: "desk.read",
        tool_calls_count: 2,
      },
      execution_profile: "p-1",
      grant_id: "g-1",
      archive_reason: null,
      allocated_turns: 20,
      ...overrides,
    },
    runtime_binding: {
      provider: "openai",
      model: "gpt-6-luna",
      revision: "rev-1",
      sandbox_backend: "seatbelt",
      updated_at_ns: 1_700_000_000_000_000_000,
    },
    active_snapshot_id: null,
    active_methods: [],
    responsibilities: [],
    inbox: [],
    timers: [],
    subscriptions: [],
    tabs: {
      recent_runs: [],
      interactions_and_talks: [],
      published_reports: [],
      approvals: [],
      inbox_items: [],
      timers: [],
      subscriptions: [],
    },
  } as unknown as AgentDetailProjection;
}

describe("Bounded live shift telemetry refresh (PR #220 R2 P2)", () => {
  it("AgentsActivityView polls refetch while a shift is active and schedules zero timers when idle", () => {
    vi.useFakeTimers();
    const refetchActive = vi.fn();
    mockUseProjection.mockReturnValue({
      data: makeGraphProjection(makeWorkingNode()),
      loading: false,
      error: null,
      etag: '"e1"',
      notModifiedCount: 0,
      refetch: refetchActive,
    });

    const { unmount } = render(<AgentsActivityView />);
    act(() => {
      vi.advanceTimersByTime(3100);
    });
    expect(refetchActive).toHaveBeenCalledTimes(2);
    unmount();

    const refetchIdle = vi.fn();
    mockUseProjection.mockReturnValue({
      data: makeGraphProjection(
        makeWorkingNode({
          live_status: "ready",
          avatar_state: "ready",
          active_run: null,
        })
      ),
      loading: false,
      error: null,
      etag: '"e2"',
      notModifiedCount: 0,
      refetch: refetchIdle,
    });

    render(<AgentsActivityView />);
    act(() => {
      vi.advanceTimersByTime(5000);
    });
    expect(refetchIdle).not.toHaveBeenCalled();
  });

  it("AgentDetailView polls refetch while the employee shift is active and stops when idle", () => {
    vi.useFakeTimers();
    const refetchActive = vi.fn();
    mockUseProjection.mockReturnValue({
      data: makeDetailProjection(),
      loading: false,
      error: null,
      etag: '"d1"',
      notModifiedCount: 0,
      refetch: refetchActive,
    });

    const { unmount } = render(<AgentDetailView agentId="agent-founder" />);
    expect(screen.getByText(/desk\.read \(2 calls\)/)).toBeTruthy();
    act(() => {
      vi.advanceTimersByTime(3100);
    });
    expect(refetchActive).toHaveBeenCalledTimes(2);
    unmount();

    const refetchIdle = vi.fn();
    mockUseProjection.mockReturnValue({
      data: makeDetailProjection({
        live_status: "ready",
        avatar_state: "ready",
        active_run: null,
      }),
      loading: false,
      error: null,
      etag: '"d2"',
      notModifiedCount: 0,
      refetch: refetchIdle,
    });

    render(<AgentDetailView agentId="agent-founder" />);
    act(() => {
      vi.advanceTimersByTime(5000);
    });
    expect(refetchIdle).not.toHaveBeenCalled();
  });
});
