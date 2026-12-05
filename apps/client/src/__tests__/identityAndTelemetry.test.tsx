import { describe, expect, it } from "vitest";
import type { AgentItem, WorkItem } from "../api/types";
import {
  agentDisplayName,
  agentRoleLabel,
  avatarPropsForAgent,
  countBoardDecisions,
  formatDeliverableChip,
  humanActorName,
} from "../state/format";

describe("REQ-SYS-17 server-pinned employee identity (name, role, avatar)", () => {
  const agents: AgentItem[] = [
    {
      agent_id: "ceo",
      name: "Nilo",
      display_name: "Nilo",
      role: "Executive Lead",
      avatar: { type: "kai-top", color: "slate.300" },
      agent_dir: "agents/ceo",
      mission: "Lead",
      adapter: "acp",
      provider: "openai_codex",
      execution_profile_ref: "default",
      status: "active",
    },
    {
      agent_id: "researcher",
      name: "Melo",
      display_name: "Melo",
      role: "Market Analyst",
      avatar: { type: "drop-bottom", color: "teal.300" },
      agent_dir: "agents/researcher",
      mission: "Research",
      adapter: "acp",
      provider: "openai_codex",
      execution_profile_ref: "default",
      status: "active",
    },
    {
      agent_id: "legacy",
      display_name: "Legacy Worker",
      agent_dir: "agents/legacy",
      mission: "Legacy",
      adapter: "acp",
      provider: "openai_codex",
      execution_profile_ref: "default",
      status: "active",
    },
  ];

  it("renders server-pinned avatar type and color without client hash drift", () => {
    expect(avatarPropsForAgent("ceo", agents)).toEqual({
      agent: "kai-top",
      color: "slate.300",
    });
    expect(avatarPropsForAgent("agent:researcher", agents)).toEqual({
      agent: "drop-bottom",
      color: "teal.300",
    });
    // Graceful fallback when server avatar is absent.
    const fallback = avatarPropsForAgent("legacy", agents);
    expect(fallback.agent).toBeTruthy();
    expect(fallback.color).toBeUndefined();
  });

  it("prefers canonical name and descriptive role with backward-compatible fallback", () => {
    expect(agentDisplayName(agents[0]!)).toBe("Nilo");
    expect(agentRoleLabel(agents[0]!)).toBe("Executive Lead");
    expect(humanActorName("agent:researcher", agents)).toBe("Melo");
    expect(agentRoleLabel(agents[1]!)).toBe("Market Analyst");
    expect(agentDisplayName(agents[2]!)).toBe("Legacy Worker");
  });

  it("REQ-EVL-17: counts Board elicitations in decision badge parity and formats long paths", () => {
    const workItems: WorkItem[] = [
      {
        work_id: "w-rev",
        kind: "work",
        title: "Board Review Work",
        description: "",
        priority: 1,
        status: "in_review",
        assignee_id: "ceo",
        reviewer_id: "board:owner",
        created_by: "board:owner",
        links: ["branch:work/ceo/long-feature-branch"],
        version: 2,
        due_at_ns: null,
        created_at_ns: 1,
        updated_at_ns: 1,
      },
      {
        work_id: "w-ask",
        kind: "work",
        title: "Needs Board Input",
        description: "",
        priority: 1,
        status: "needs_input",
        assignee_id: "ceo",
        reviewer_id: null,
        created_by: "board:owner",
        links: [],
        version: 2,
        due_at_ns: null,
        created_at_ns: 2,
        updated_at_ns: 2,
        open_elicitations: [
          {
            entry_id: 7,
            work_id: "w-ask",
            author_id: "agent:ceo",
            kind: "elicitation",
            reply_to_entry_id: null,
            body: "Approve Q1 scope?",
            mentions: [],
            links: [],
            meta: { target_id: "board:owner", await_input: true, resolved: false },
            created_at_ns: 2,
          },
        ],
      },
    ];
    expect(
      countBoardDecisions({ workItems, agents, outbox: [], repoBranches: [] }),
    ).toBe(2);
    expect(formatDeliverableChip("branch:work/ceo/brief")).toBe("work/ceo/brief");
    expect(
      formatDeliverableChip("path:company/reports/2026-q1-revenue-reconciliation.md").length,
    ).toBeLessThanOrEqual(29);
  });
});
