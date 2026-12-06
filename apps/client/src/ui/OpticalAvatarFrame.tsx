import { useId, useMemo } from "react";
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

/**
 * Deterministic, subtle optical light-projection parameters per agent.
 * Keeps the glass material 100% uniform colorless crystal across all employees
 * while letting natural pure white light catch and refract slightly differently per block.
 */
function lightGeometryForKey(key: string) {
  let h = 2166136261;
  for (let i = 0; i < key.length; i += 1) {
    h ^= key.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  const slot = Math.abs(h) % 5;
  // Smooth spread of natural upper light angles & projected floor caustic positions
  const presets = [
    { lightX: 20, lightY: 12, rayX1: 0, rayY1: 0.1, rayX2: 0.9, rayY2: 1, causticX: 62, rimX1: 0, rimY1: 0, rimX2: 1, rimY2: 1 },
    { lightX: 34, lightY: 10, rayX1: 0.15, rayY1: 0, rayX2: 0.85, rayY2: 1, causticX: 54, rimX1: 0.15, rimY1: 0, rimX2: 0.85, rimY2: 1 },
    { lightX: 74, lightY: 12, rayX1: 1, rayY1: 0.08, rayX2: 0.1, rayY2: 1, causticX: 38, rimX1: 1, rimY1: 0, rimX2: 0, rimY2: 1 },
    { lightX: 58, lightY: 10, rayX1: 0.78, rayY1: 0, rayX2: 0.22, rayY2: 1, causticX: 44, rimX1: 0.8, rimY1: 0, rimX2: 0.2, rimY2: 1 },
    { lightX: 28, lightY: 14, rayX1: 0.06, rayY1: 0.16, rayX2: 0.94, rayY2: 0.92, causticX: 58, rimX1: 0.08, rimY1: 0.04, rimX2: 0.92, rimY2: 0.96 },
  ] as const;
  return presets[slot];
}

/**
 * 2.5D Uniform Clear Soft-Glass Squircle for <AgentAvatar />.
 * Every employee shares the exact same pure colorless crystal glass material,
 * with natural pure-white optical light projection & caustic refraction angled per agent.
 */
export function OpticalAvatarFrame({
  agentId,
  agents,
  agent,
  color,
  state = "ready",
  size = 30,
  frameSize = "md",
  animated = true,
  label = "",
  className = "",
}: OpticalAvatarFrameProps) {
  const uid = useId().replace(/:/g, "");
  const resolved = agentId ? avatarPropsForAgent(agentId, agents) : { agent: agent ?? "Kai", color };
  const isCompact = frameSize === "sm";
  const light = useMemo(
    () => lightGeometryForKey(agentId ?? resolved.agent),
    [agentId, resolved.agent],
  );

  return (
    <span
      className={`sd-avatar-aperture ${className}`.trim()}
      data-size={frameSize}
    >
      {/* Layer 1: Pure-Light Projected Caustic Pool Inside Uniform Clear Glass */}
      <svg
        className="sd-acrylic-back"
        viewBox="0 0 100 100"
        preserveAspectRatio="none"
        aria-hidden="true"
      >
        <defs>
          <radialGradient id={`glass-caustic-${uid}`} cx={`${light.causticX}%`} cy="86%" r="54%">
            <stop offset="0%" stopColor="var(--sd-glass-spec)" stopOpacity="var(--sd-glass-caustic-op)" />
            <stop offset="55%" stopColor="var(--sd-glass-spec)" stopOpacity="var(--sd-glass-caustic-mid)" />
            <stop offset="100%" stopColor="var(--sd-glass-spec)" stopOpacity="0" />
          </radialGradient>
          <linearGradient
            id={`glass-beam-${uid}`}
            x1={light.rayX1}
            y1={light.rayY1}
            x2={light.rayX2}
            y2={light.rayY2}
          >
            <stop offset="0%" stopColor="var(--sd-glass-spec)" stopOpacity="0" />
            <stop offset="32%" stopColor="var(--sd-glass-spec)" stopOpacity="var(--sd-glass-beam-op)" />
            <stop offset="52%" stopColor="var(--sd-glass-spec)" stopOpacity="var(--sd-glass-beam-peak)" />
            <stop offset="76%" stopColor="var(--sd-glass-spec)" stopOpacity="0" />
          </linearGradient>
        </defs>

        {/* Soft pure-white light beam refracting through the clear glass interior */}
        <rect x="0" y="0" width="100" height="100" fill={`url(#glass-beam-${uid})`} />

        {/* Focused neutral caustic light spot projected onto the lower crystal plane */}
        <ellipse
          cx={light.causticX}
          cy="86"
          rx="42"
          ry="18"
          fill={`url(#glass-caustic-${uid})`}
        />
      </svg>

      {/* Layer 2: Suspended Living Avatar (Mid Z-Plane) */}
      <span className="sd-acrylic-subject">
        <AgentAvatar
          agent={resolved.agent}
          color={resolved.color}
          state={state}
          size={size}
          animated={animated}
          label={label}
        />
      </span>

      {/* Layer 3: Front Pure Colorless Curved Glass Reflections & Directional Specular Rim */}
      <svg
        className="sd-acrylic-front"
        viewBox="0 0 100 100"
        preserveAspectRatio="none"
        aria-hidden="true"
      >
        <defs>
          {/* Soft overhead natural light catch on curved front glass */}
          <radialGradient
            id={`glass-sheen-${uid}`}
            cx={`${light.lightX}%`}
            cy={`${light.lightY}%`}
            r="68%"
          >
            <stop offset="0%" stopColor="var(--sd-glass-spec)" stopOpacity="var(--sd-glass-sheen-op)" />
            <stop offset="46%" stopColor="var(--sd-glass-spec)" stopOpacity="var(--sd-glass-sheen-mid)" />
            <stop offset="100%" stopColor="var(--sd-glass-spec)" stopOpacity="0" />
          </radialGradient>

          {/* Subtle opposite-edge Fresnel rim bounce */}
          <radialGradient
            id={`glass-bounce-${uid}`}
            cx={`${100 - light.lightX}%`}
            cy="92%"
            r="46%"
          >
            <stop offset="0%" stopColor="var(--sd-glass-spec)" stopOpacity="var(--sd-glass-bounce-op)" />
            <stop offset="100%" stopColor="var(--sd-glass-spec)" stopOpacity="0" />
          </radialGradient>

          {/* Directional pure-white specular glass rim */}
          <linearGradient
            id={`glass-rim-${uid}`}
            x1={light.rimX1}
            y1={light.rimY1}
            x2={light.rimX2}
            y2={light.rimY2}
          >
            <stop offset="0%" stopColor="var(--sd-glass-spec)" stopOpacity="var(--sd-glass-rim-hi)" />
            <stop offset="36%" stopColor="var(--sd-glass-spec)" stopOpacity="var(--sd-glass-rim-mid)" />
            <stop offset="72%" stopColor="var(--sd-glass-spec)" stopOpacity="0.06" />
            <stop offset="100%" stopColor="var(--sd-glass-spec)" stopOpacity="var(--sd-glass-rim-lo)" />
          </linearGradient>

          {/* Soft upper liquid-glass meniscus curve */}
          <linearGradient id={`glass-dome-${uid}`} x1="0.3" y1="0" x2="0.5" y2="1">
            <stop offset="0%" stopColor="var(--sd-glass-spec)" stopOpacity="var(--sd-glass-dome-op)" />
            <stop offset="100%" stopColor="var(--sd-glass-spec)" stopOpacity="0" />
          </linearGradient>
        </defs>

        <rect x="0" y="0" width="100" height="100" fill={`url(#glass-sheen-${uid})`} />
        <path
          d="M 4 27 Q 50 40 96 27 L 96 0 L 4 0 Z"
          fill={`url(#glass-dome-${uid})`}
        />
        <rect x="0" y="0" width="100" height="100" fill={`url(#glass-bounce-${uid})`} />

        <rect
          x="1.25"
          y="1.25"
          width="97.5"
          height="97.5"
          rx={isCompact ? "28" : "33"}
          fill="none"
          stroke={`url(#glass-rim-${uid})`}
          strokeWidth={isCompact ? "2.6" : "2"}
        />
      </svg>
    </span>
  );
}
