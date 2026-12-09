import { type AgentRelayStep, AgentRelay as YogurtAgentRelay } from "@openboa/yogurt";
import { useMemo } from "react";
import type { AgentItem } from "../api/types";
import { avatarPropsForAgent } from "../state/format";
import type { RelayStep } from "../state/graph";

export interface AgentRelayProps {
  steps: readonly RelayStep[];
  agents: readonly AgentItem[];
  size?: "sm" | "md";
  onSelectAgent?: (agentId: string) => void;
  className?: string;
}

/**
 * Sourdough domain adapter for @openboa/yogurt's SSOT <AgentRelay />.
 */
export function AgentRelay({
  steps,
  agents,
  size = "md",
  onSelectAgent,
  className = "",
}: AgentRelayProps) {
  const mapped = useMemo<AgentRelayStep[]>(
    () =>
      steps.map((step) => {
        const av = step.agentId ? avatarPropsForAgent(step.agentId, agents) : undefined;
        return {
          id: step.id,
          name: step.name,
          caption: step.caption,
          agent: av?.agent,
          color: av?.color,
          state: step.avatarState,
          isBoard: step.isBoard,
          tone: step.tone,
          edgeLabel: step.edgeLabel,
          edgeActive: step.edgeActive,
        };
      }),
    [agents, steps],
  );

  return (
    <YogurtAgentRelay
      steps={mapped}
      size={size}
      label="Agent collaboration chain"
      className={className}
      onSelectStep={
        onSelectAgent
          ? (clicked) => {
              const matched = steps.find((s) => s.id === clicked.id);
              if (matched?.agentId) onSelectAgent(matched.agentId);
            }
          : undefined
      }
    />
  );
}
