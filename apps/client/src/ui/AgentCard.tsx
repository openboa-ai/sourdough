import { Icon } from "@openboa/yogurt";
import type { AgentItem } from "../api/types";
import {
  agentDisplayName,
  agentRoleLabel,
  humanRuntimeLabel,
  type DerivedEmployeeSummary,
} from "../state/format";
import { OpticalAvatarFrame } from "./OpticalAvatarFrame";
import { StatusDot } from "./StatusDot";

export type MicroPulseOutcome = "ok" | "active" | "fail";

export interface AgentCardProps {
  agent: AgentItem;
  allAgents: readonly AgentItem[];
  summary: DerivedEmployeeSummary;
  variant?: "executive" | "specialist";
  highlighted?: boolean;
  recentPulses?: readonly MicroPulseOutcome[];
  onSelect: () => void;
  onHoverChange?: (hovering: boolean) => void;
}

export function AgentCard({
  agent,
  allAgents,
  summary,
  variant = "specialist",
  highlighted = false,
  recentPulses = [],
  onSelect,
  onHoverChange,
}: AgentCardProps) {
  const displayName = agentDisplayName(agent);
  const roleLabel = agentRoleLabel(agent);
  const runtimeLabel = humanRuntimeLabel(agent.provider, agent.adapter);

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
      {/* Zone 1: Optical-Framed Identity + Single-Truth Status */}
      <div className="sd-agent-card-top">
        <div className="sd-agent-identity">
          <OpticalAvatarFrame
            agentId={agent.agent_id}
            agents={allAgents}
            size={34}
            frameSize="md"
            state={summary.avatarState}
          />
          <div className="sd-agent-title-block">
            <div style={{ display: "inline-flex", alignItems: "center", gap: 6, minWidth: 0 }}>
              <span className="sd-agent-name">{displayName}</span>
              {runtimeLabel && <span className="sd-runtime-chip">{runtimeLabel}</span>}
            </div>
            <span className="sd-agent-role">{roleLabel}</span>
          </div>
        </div>
        <StatusDot
          tone={summary.statusTone}
          label={summary.statusLabel}
          pulse={
            summary.statusTone === "brand" ||
            summary.statusTone === "warning" ||
            summary.statusTone === "danger"
          }
        />
      </div>

      {/* Zone 2: Current Focus */}
      <p className="sd-agent-focus">{summary.focusTitle}</p>

      {/* Zone 3: Quiet Precision Footer */}
      <div className="sd-agent-card-foot">
        <span className="sd-agent-foot-left">
          {summary.directionLabel ?? "Standing by"}
        </span>
        <span className="sd-agent-foot-right">
          {recentPulses.length > 0 && (
            <span
              className="sd-micro-pulses"
              title={`Last ${recentPulses.length} cycles`}
              aria-hidden="true"
            >
              {recentPulses.slice(0, 5).map((outcome, i) => (
                <span key={i} className="sd-micro-pulse-cell" data-outcome={outcome} />
              ))}
            </span>
          )}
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
