import {
  type AgentColor,
  type AgentVariant,
  AgentGlyph as YogurtAgentGlyph,
} from "@openboa/yogurt";
import type { AgentItem } from "../api/types";
import {
  avatarPropsForAgent,
  type DerivedEmployeeSummary,
  type EmployeeStatusTone,
} from "../state/format";

export interface AgentGlyphProps {
  agentId?: string;
  agents?: readonly AgentItem[];
  agent?: "Kai" | "Sol" | AgentVariant;
  color?: AgentColor;
  state?: DerivedEmployeeSummary["avatarState"];
  size?: number;
  animated?: boolean;
  showOrbit?: boolean;
  statusTone?: EmployeeStatusTone;
  isBoard?: boolean;
  label?: string;
  className?: string;
}

/**
 * Sourdough domain adapter for @openboa/yogurt's SSOT <AgentGlyph />.
 * Resolves pinned Control Plane employee avatars (`agentId` + `agents`) and delegates
 * all rendering, motion, and monochrome working-orbit staging to Yogurt.
 */
export function AgentGlyph({
  agentId,
  agents,
  agent,
  color,
  state = "ready",
  size = 40,
  animated = true,
  showOrbit,
  statusTone,
  isBoard = false,
  label = "",
  className = "",
}: AgentGlyphProps) {
  const resolved = agentId
    ? avatarPropsForAgent(agentId, agents)
    : { agent: agent ?? "Kai", ...(color !== undefined ? { color } : {}) };

  return (
    <YogurtAgentGlyph
      agent={resolved.agent}
      {...(resolved.color !== undefined ? { color: resolved.color } : {})}
      state={state}
      size={size}
      animated={animated}
      {...(showOrbit !== undefined ? { showOrbit } : {})}
      {...(statusTone !== undefined ? { statusTone } : {})}
      isBoard={isBoard}
      label={label}
      className={className}
    />
  );
}
