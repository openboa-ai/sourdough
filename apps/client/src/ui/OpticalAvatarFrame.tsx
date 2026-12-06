import { useId } from "react";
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
 * 2.5D Soft Glassmorphism / Clear Frosted Ice Squircle for <AgentAvatar />.
 * Pure colorless optical glass with backdrop translucency, subsurface color diffusion
 * derived from the avatar itself (never tinted by warning/status colors), and soft
 * curved specular glass reflections.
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

  return (
    <span
      className={`sd-avatar-aperture ${className}`.trim()}
      data-size={frameSize}
    >
      {/* Layer 1: Subsurface Color Bloom — avatar's own pigment diffusing softly inside frosted glass */}
      <span className="sd-glass-bloom" aria-hidden="true">
        <AgentAvatar
          agent={resolved.agent}
          color={resolved.color}
          state="ready"
          size={size}
          animated={false}
          label=""
        />
      </span>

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

      {/* Layer 3: Pure Colorless Curved Glass Specular Reflections & Rim */}
      <svg
        className="sd-acrylic-front"
        viewBox="0 0 100 100"
        preserveAspectRatio="none"
        aria-hidden="true"
      >
        <defs>
          {/* Soft top-left studio light diffusion across curved glass face */}
          <radialGradient id={`glass-sheen-${uid}`} cx="22%" cy="12%" r="72%">
            <stop offset="0%" stopColor="var(--sd-glass-spec)" stopOpacity="var(--sd-glass-sheen-op)" />
            <stop offset="48%" stopColor="var(--sd-glass-spec)" stopOpacity="var(--sd-glass-sheen-mid)" />
            <stop offset="100%" stopColor="var(--sd-glass-spec)" stopOpacity="0" />
          </radialGradient>

          {/* Soft lower-right internal Fresnel edge bounce */}
          <radialGradient id={`glass-bounce-${uid}`} cx="78%" cy="92%" r="48%">
            <stop offset="0%" stopColor="var(--sd-glass-spec)" stopOpacity="var(--sd-glass-bounce-op)" />
            <stop offset="100%" stopColor="var(--sd-glass-spec)" stopOpacity="0" />
          </radialGradient>

          {/* Diagonal optical rim: luminous top-left -> whisper mid -> crystalline bottom-right */}
          <linearGradient id={`glass-rim-${uid}`} x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="var(--sd-glass-spec)" stopOpacity="var(--sd-glass-rim-hi)" />
            <stop offset="38%" stopColor="var(--sd-glass-spec)" stopOpacity="var(--sd-glass-rim-mid)" />
            <stop offset="72%" stopColor="var(--sd-glass-spec)" stopOpacity="0.06" />
            <stop offset="100%" stopColor="var(--sd-glass-spec)" stopOpacity="var(--sd-glass-rim-lo)" />
          </linearGradient>

          {/* Upper curved glossy meniscus fade */}
          <linearGradient id={`glass-dome-${uid}`} x1="0.25" y1="0" x2="0.55" y2="1">
            <stop offset="0%" stopColor="var(--sd-glass-spec)" stopOpacity="var(--sd-glass-dome-op)" />
            <stop offset="100%" stopColor="var(--sd-glass-spec)" stopOpacity="0" />
          </linearGradient>
        </defs>

        {/* Soft top-left curved glass reflection */}
        <rect x="0" y="0" width="100" height="100" fill={`url(#glass-sheen-${uid})`} />

        {/* Subtle organic curved upper lens highlight */}
        <path
          d="M 4 28 Q 50 42 96 28 L 96 0 L 4 0 Z"
          fill={`url(#glass-dome-${uid})`}
        />

        {/* Delicate lower-right Fresnel bounce inside thick glass edge */}
        <rect x="0" y="0" width="100" height="100" fill={`url(#glass-bounce-${uid})`} />

        {/* Smooth specular perimeter rim */}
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
