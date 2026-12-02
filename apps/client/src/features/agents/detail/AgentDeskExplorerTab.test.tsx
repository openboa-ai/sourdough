import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import type { AgentDeskProjection } from "../../../api/types";
import { AgentDeskExplorerTab } from "./AgentDeskExplorerTab";

const mockUseProjection = vi.fn();
const mockDispatchCommand = vi.fn();

vi.mock("../../../api/useProjection", () => ({
  useProjection: (...args: unknown[]) => mockUseProjection(...args),
  clearProjectionCache: vi.fn(),
}));

vi.mock("../../../state/store", () => ({
  useControlPlane: () => ({
    meta: { company_id: "co-desk-ui", founder_id: "agent-founder" },
  }),
  useOutbox: () => ({
    outbox: { lifecycle: "idle" },
    controlsLocked: false,
    canWrite: true,
    dispatchCommand: mockDispatchCommand,
  }),
}));

beforeAll(() => {
  if (typeof globalThis.ResizeObserver === "undefined") {
    globalThis.ResizeObserver = class ResizeObserver {
      observe() {}
      unobserve() {}
      disconnect() {}
    };
  }
});

afterEach(() => {
  mockUseProjection.mockReset();
  mockDispatchCommand.mockReset();
  cleanup();
});

const SAMPLE_DESK_PROJECTION: AgentDeskProjection = {
  projection: "agent-desk-v1",
  company_id: "co-desk-ui",
  agent_id: "agent-founder",
  as_of_ns: 1_700_000_000_000_000_000,
  event_seq: 12,
  files: [
    { path: "MEMORY.md", bytes: 42, kind: "memory_index" },
    { path: "memory/topics/risk.md", bytes: 80, kind: "memory" },
    { path: "AGENTS.md", bytes: 120, kind: "instruction" },
  ],
  selected_file: {
    path: "MEMORY.md",
    kind: "memory_index",
    content: "# Founder Index\n- Risk notes in memory/topics/risk.md\n",
    bytes: 56,
    line_count: 2,
    truncated: false,
  },
  commits: [
    {
      sha: "abcdef1234567890abcdef1234567890abcdef12",
      short_sha: "abcdef1",
      committed_at: "2026-12-02T03:00:00Z",
      author_name: "Founder",
      author_email: "agent-founder@company.local",
      subject: "shift: message:posted (run-1)",
      refs: ["HEAD -> main", "tag: dream/v1"],
    },
  ],
  selected_commit: {
    sha: "abcdef1234567890abcdef1234567890abcdef12",
    short_sha: "abcdef1",
    committed_at: "2026-12-02T03:00:00Z",
    author_name: "Founder",
    author_email: "agent-founder@company.local",
    subject: "shift: message:posted (run-1)",
    changed_files: ["MEMORY.md"],
    diff: "+- Risk notes in memory/topics/risk.md\n",
    truncated: false,
  },
  rollback_versions: ["v1"],
};

describe("AgentDeskExplorerTab", () => {
  it("renders Desk files, switches selected file, inspects Git commit diff, and dispatches Git rollback", async () => {
    const refetch = vi.fn();
    mockDispatchCommand.mockResolvedValue("applied");
    mockUseProjection.mockImplementation(() => ({
      data: SAMPLE_DESK_PROJECTION,
      loading: false,
      error: null,
      etag: '"desk-1"',
      notModifiedCount: 0,
      refetch,
    }));

    const onAfterRollback = vi.fn();
    render(
      <AgentDeskExplorerTab
        agentId="agent-founder"
        agentDisplayName="Founder"
        eventSeq={12}
        shiftRunning={false}
        archived={false}
        onAfterRollback={onAfterRollback}
      />
    );

    expect(screen.getByText(/Founder Index/)).toBeTruthy();
    expect(screen.getByText("abcdef1")).toBeTruthy();
    expect(screen.getByText(/agent-founder@company\.local/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "memory/topics/risk.md" }));
    expect(mockUseProjection).toHaveBeenLastCalledWith(
      "agent-desk/agent-founder?path=memory%2Ftopics%2Frisk.md",
      { enabled: true }
    );

    fireEvent.click(screen.getByRole("button", { name: "View Diff" }));
    expect(
      mockUseProjection.mock.calls.some(
        ([arg]) =>
          typeof arg === "string" &&
          arg.includes("commit=abcdef1234567890abcdef1234567890abcdef12")
      )
    ).toBe(true);
    expect(screen.getByText(/\+- Risk notes in memory\/topics\/risk\.md/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Roll Back Here" }));
    const reasonInput = screen.getByPlaceholderText(
      /Reason for rolling back Desk memory/i
    );
    fireEvent.change(reasonInput, { target: { value: "Revert bad memory note" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm Git Rollback" }));

    await waitFor(() => {
      expect(mockDispatchCommand).toHaveBeenCalledWith(
        expect.objectContaining({
          command_type: "desk.rollback_memory",
          payload: {
            agent_id: "agent-founder",
            version_id: "abcdef1234567890abcdef1234567890abcdef12",
            reason: "Revert bad memory note",
          },
        })
      );
    });
    // Selected file & commit reset after rollback so deleted notes are never refetched with stale ?path=...
    await waitFor(() => {
      expect(mockUseProjection).toHaveBeenLastCalledWith(
        "agent-desk/agent-founder",
        { enabled: true }
      );
    });
    expect(onAfterRollback).toHaveBeenCalled();
  });

  it("auto-clears stale file selection when projection returns an error for an inaccessible path", async () => {
    mockUseProjection.mockImplementation((path: string) => {
      if (path.includes("path=")) {
        return {
          data: SAMPLE_DESK_PROJECTION,
          loading: false,
          error: "Desk file not accessible: 'memory/topics/risk.md'",
          etag: '"desk-1"',
          notModifiedCount: 0,
          refetch: vi.fn(),
        };
      }
      return {
        data: SAMPLE_DESK_PROJECTION,
        loading: false,
        error: null,
        etag: '"desk-2"',
        notModifiedCount: 0,
        refetch: vi.fn(),
      };
    });

    render(
      <AgentDeskExplorerTab
        agentId="agent-founder"
        agentDisplayName="Founder"
        eventSeq={12}
        shiftRunning={false}
        archived={false}
      />
    );

    fireEvent.click(screen.getByRole("button", { name: "memory/topics/risk.md" }));
    await waitFor(() => {
      expect(mockUseProjection).toHaveBeenLastCalledWith(
        "agent-desk/agent-founder",
        { enabled: true }
      );
    });
  });

  it("disables Roll Back Here while an employee shift is actively running", () => {
    mockUseProjection.mockReturnValue({
      data: SAMPLE_DESK_PROJECTION,
      loading: false,
      error: null,
      etag: '"desk-2"',
      notModifiedCount: 0,
      refetch: vi.fn(),
    });

    render(
      <AgentDeskExplorerTab
        agentId="agent-founder"
        agentDisplayName="Founder"
        eventSeq={12}
        shiftRunning
        archived={false}
      />
    );

    const btn = screen.getByRole("button", {
      name: "Roll Back Here",
    }) as HTMLButtonElement;
    expect(btn.disabled).toBe(true);
  });
});
