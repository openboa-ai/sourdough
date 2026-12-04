import { describe, expect, it } from "vitest";
import type { AgentItem } from "../api/types";
import {
  agentDisplayName,
  agentRoleLabel,
  avatarPropsForAgent,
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
});
