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
 * 2.5D Clear Optical Acrylic / Polished Ice Specimen Capsule.
 * Suspends <AgentAvatar /> between a recessed crystal back chamber (with retracted 3D wall
 * and caustic floor pool) and a front curved acrylic specular dome + edge-lit refraction rim.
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
      data-state={state}
    >
      {/* Layer 1: Recessed 3D Ice / Acrylic Back Chamber + Retracted Wall + Caustic Floor */}
      <svg
        className="sd-acrylic-back"
        viewBox="0 0 100 100"
        preserveAspectRatio="none"
        aria-hidden="true"
      >
        <defs>
          <linearGradient id={`ice-core-${uid}`} x1="0" y1="0" x2="0.15" y2="1">
            <stop offset="0%" stopColor="var(--sd-ice-core-top)" stopOpacity="0.96" />
            <stop offset="68%" stopColor="var(--sd-ice-core-mid)" stopOpacity="0.82" />
            <stop offset="100%" stopColor="var(--sd-ice-core-bot)" stopOpacity="0.92" />
          </linearGradient>
          <radialGradient id={`ice-caustic-${uid}`} cx="50%" cy="84%" r="48%">
            <stop offset="0%" stopColor="var(--sd-ice-accent)" stopOpacity="0.34" />
            <stop offset="60%" stopColor="var(--sd-ice-accent)" stopOpacity="0.1" />
            <stop offset="100%" stopColor="var(--sd-ice-accent)" stopOpacity="0" />
          </radialGradient>
        </defs>

        {/* Translucent ice body */}
        <rect x="0" y="0" width="100" height="100" fill={`url(#ice-core-${uid})`} />

        {/* Subtle retracted 3D back-wall plane (creates immediate thick-block depth cue) */}
        {!isCompact && (
          <rect
            x="11"
            y="11"
            width="78"
            height="72"
            rx="16"
            fill="none"
            stroke="var(--sd-ice-inner-wall)"
            strokeWidth="1.4"
          />
        )}

        {/* Internal perspective corner depth seams linking front corners to back chamber */}
        {!isCompact && (
          <g stroke="var(--sd-ice-inner-wall)" strokeWidth="1" opacity="0.65">
            <line x1="4" y1="4" x2="15" y2="15" />
            <line x1="96" y1="4" x2="85" y2="15" />
            <line x1="4" y1="92" x2="15" y2="79" />
            <line x1="96" y1="92" x2="85" y2="79" />
          </g>
        )}

        {/* Luminous internal caustic pool on the acrylic floor beneath the creature */}
        <ellipse cx="50" cy="84" rx="38" ry="12" fill={`url(#ice-caustic-${uid})`} />
      </svg>

      {/* Layer 2: Floating Suspended Creature (Mid Z-Plane) */}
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

      {/* Layer 3: Front Curved Glass Specular Dome, Diagonal Glint & Thick Edge-Lit Bevel */}
      <svg
        className="sd-acrylic-front"
        viewBox="0 0 100 100"
        preserveAspectRatio="none"
        aria-hidden="true"
      >
        <defs>
          <linearGradient id={`ice-dome-${uid}`} x1="0.2" y1="0" x2="0.5" y2="1">
            <stop offset="0%" stopColor="var(--sd-ice-highlight)" stopOpacity="var(--sd-ice-dome-top-op)" />
            <stop offset="55%" stopColor="var(--sd-ice-highlight)" stopOpacity="var(--sd-ice-dome-mid-op)" />
            <stop offset="100%" stopColor="var(--sd-ice-highlight)" stopOpacity="0" />
          </linearGradient>
          <linearGradient id={`ice-glint-${uid}`} x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="var(--sd-ice-highlight)" stopOpacity="0" />
            <stop offset="38%" stopColor="var(--sd-ice-highlight)" stopOpacity="var(--sd-ice-glint-op)" />
            <stop offset="52%" stopColor="var(--sd-ice-highlight)" stopOpacity="var(--sd-ice-glint-peak)" />
            <stop offset="68%" stopColor="var(--sd-ice-highlight)" stopOpacity="0" />
          </linearGradient>
          <linearGradient id={`ice-bottom-rim-${uid}`} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="var(--sd-ice-accent)" stopOpacity="0" />
            <stop offset="65%" stopColor="var(--sd-ice-accent)" stopOpacity="0.24" />
            <stop offset="100%" stopColor="var(--sd-ice-accent)" stopOpacity="0.52" />
          </linearGradient>
          <linearGradient id={`ice-rim-stroke-${uid}`} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="var(--sd-ice-highlight)" stopOpacity="0.88" />
            <stop offset="45%" stopColor="var(--sd-ice-highlight)" stopOpacity="0.16" />
            <stop offset="82%" stopColor="var(--sd-ice-accent)" stopOpacity="0.28" />
            <stop offset="100%" stopColor="var(--sd-ice-highlight)" stopOpacity="0.6" />
          </linearGradient>
        </defs>

        {/* Curved upper glossy dome meniscus */}
        <path
          d="M 3 32 Q 50 47 97 32 L 97 0 L 3 0 Z"
          fill={`url(#ice-dome-${uid})`}
        />

        {/* Diagonal crystal prism reflection band (glides slightly on card hover) */}
        <polygon
          className="sd-acrylic-glint"
          points="-10,36 42,-10 64,-10 -10,58"
          fill={`url(#ice-glint-${uid})`}
        />

        {/* Thick bottom edge-lit acrylic slab refraction */}
        <path
          d="M 0 82 Q 50 93 100 82 L 100 100 L 0 100 Z"
          fill={`url(#ice-bottom-rim-${uid})`}
        />

        {/* Crisp top specular meniscus hairline */}
        <path
          d="M 14 4.5 L 86 4.5"
          stroke="var(--sd-ice-highlight)"
          strokeWidth={isCompact ? "2.4" : "1.8"}
          strokeLinecap="round"
          opacity="0.85"
        />

        {/* Bottom internal Fresnel bounce line */}
        <path
          d="M 18 94.5 Q 50 97.5 82 94.5"
          fill="none"
          stroke="var(--sd-ice-highlight)"
          strokeWidth={isCompact ? "2" : "1.4"}
          strokeLinecap="round"
          opacity="0.58"
        />

        {/* Full polished beveled glass perimeter */}
        <rect
          x="1.5"
          y="1.5"
          width="97"
          height="97"
          rx={isCompact ? "24" : "22"}
          fill="none"
          stroke={`url(#ice-rim-stroke-${uid})`}
          strokeWidth={isCompact ? "3" : "2.2"}
        />
      </svg>
    </span>
  );
}
