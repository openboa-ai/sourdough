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

function toYogurtRelayStep(step: RelayStep, agents: readonly AgentItem[]): AgentRelayStep {
  const av = step.agentId ? avatarPropsForAgent(step.agentId, agents) : undefined;
  return {
    id: step.id,
    name: step.name,
    ...(step.caption !== undefined ? { caption: step.caption } : {}),
    ...(av?.agent !== undefined ? { agent: av.agent } : {}),
    ...(av?.color !== undefined ? { color: av.color } : {}),
    state: step.avatarState,
    ...(step.isBoard !== undefined ? { isBoard: step.isBoard } : {}),
    tone: step.tone,
    ...(step.edgeLabel !== undefined ? { edgeLabel: step.edgeLabel } : {}),
    ...(step.edgeActive !== undefined ? { edgeActive: step.edgeActive } : {}),
  };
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
    () => steps.map((step) => toYogurtRelayStep(step, agents)),
    [agents, steps],
  );

  return (
    <YogurtAgentRelay
      steps={mapped}
      size={size}
      label="Agent collaboration chain"
      className={className}
      {...(onSelectAgent !== undefined
        ? {
            onSelectStep: (clicked: AgentRelayStep) => {
              const matched = steps.find((s) => s.id === clicked.id);
              if (matched?.agentId) onSelectAgent(matched.agentId);
            },
          }
        : {})}
    />
  );
}
