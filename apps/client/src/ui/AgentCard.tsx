import { AgentAvatar, Icon } from "@openboa/yogurt";
import type { AgentItem } from "../api/types";
import {
  agentDisplayName,
  agentRoleLabel,
  avatarPropsForAgent,
  type DerivedEmployeeSummary,
} from "../state/format";
import { StatusDot } from "./StatusDot";

export interface AgentCardProps {
  agent: AgentItem;
  allAgents: readonly AgentItem[];
  summary: DerivedEmployeeSummary;
  variant?: "executive" | "specialist";
  highlighted?: boolean;
  onSelect: () => void;
  onHoverChange?: (hovering: boolean) => void;
}

export function AgentCard({
  agent,
  allAgents,
  summary,
  variant = "specialist",
  highlighted = false,
  onSelect,
  onHoverChange,
}: AgentCardProps) {
  const displayName = agentDisplayName(agent);
  const roleLabel = agentRoleLabel(agent);
  const avatarSpec = avatarPropsForAgent(agent.agent_id, allAgents);

  return (
    <button
      type="button"
      className="sd-agent-card"
      data-variant={variant}
      data-tone={summary.statusTone}
      data-highlighted={highlighted ? "true" : "false"}
      aria-label={`${displayName}, ${roleLabel}, ${summary.statusLabel}`}
      onClick={onSelect}
      onMouseEnter={() => onHoverChange?.(true)}
      onMouseLeave={() => onHoverChange?.(false)}
      onFocus={() => onHoverChange?.(true)}
      onBlur={() => onHoverChange?.(false)}
    >
      {/* Zone 1: Identity + Single-Truth Status */}
      <div className="sd-agent-card-top">
        <div className="sd-agent-identity">
          <AgentAvatar
            agent={avatarSpec.agent}
            color={avatarSpec.color}
            size={36}
            state={summary.avatarState}
            label=""
          />
          <div className="sd-agent-title-block">
            <span className="sd-agent-name">{displayName}</span>
            <span className="sd-agent-role">{roleLabel}</span>
          </div>
        </div>
        <StatusDot
          tone={summary.statusTone}
          label={summary.statusLabel}
          pulse={summary.statusTone === "brand"}
        />
      </div>

      {/* Zone 2: Current Focus */}
      <p className="sd-agent-focus">{summary.focusTitle}</p>

      {/* Zone 3: Quiet Zero-Pill Metadata Footer */}
      <div className="sd-agent-card-foot">
        <span className="sd-agent-foot-left">
          {summary.directionLabel ?? "Standing by"}
        </span>
        <span className="sd-agent-foot-right">
          {summary.artifactSummary && (
            <span className="sd-agent-artifact sd-mono">{summary.artifactSummary}</span>
          )}
          <span className="sd-agent-arrow" aria-hidden="true">
            <Icon name="next" />
          </span>
        </span>
      </div>
    </button>
  );
}
