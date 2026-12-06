import { AgentAvatar, type AgentColor, type AgentVariant } from "@openboa/yogurt";
import type { AgentItem } from "../api/types";
import { avatarPropsForAgent, type DerivedEmployeeSummary } from "../state/format";

export interface OpticalAvatarFrameProps {
  agentId?: string;
  agents?: readonly AgentItem[];
  agent?: "Kai" | "Sol" | AgentVariant;
  color?: AgentColor;
  state?: DerivedEmployeeSummary["avatarState"];
  size?: number;
  frameSize?: "sm" | "md" | "lg";
  animated?: boolean;
  label?: string;
  className?: string;
}

export function OpticalAvatarFrame({
  agentId,
  agents,
  agent,
  color,
  state = "ready",
  size = 34,
  frameSize = "md",
  animated = true,
  label = "",
  className = "",
}: OpticalAvatarFrameProps) {
  const resolved = agentId ? avatarPropsForAgent(agentId, agents) : { agent: agent ?? "Kai", color };
  return (
    <span
      className={`sd-avatar-aperture ${className}`.trim()}
      data-size={frameSize}
      data-state={state}
    >
      <span className="sd-aperture-corner" data-pos="tl" aria-hidden="true" />
      <span className="sd-aperture-corner" data-pos="br" aria-hidden="true" />
      <AgentAvatar
        agent={resolved.agent}
        color={resolved.color}
        state={state}
        size={size}
        animated={animated}
        label={label}
      />
    </span>
  );
}
