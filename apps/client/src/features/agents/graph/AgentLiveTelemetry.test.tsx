import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import type { AgentNodeItem } from "../../../api/types";
import { AgentListTable } from "./AgentListTable";

beforeAll(() => {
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

afterEach(cleanup);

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
