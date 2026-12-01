import {
  agentPresenceLabels,
  getAgentFamily,
  type AgentVariant,
  type GazeState,
} from "@openboa/yogurt";

const VALID_AVATAR_VARIANTS = new Set(Object.keys(getAgentFamily().variants));
const DEFAULT_AVATAR_VARIANT: AgentVariant = "wide-oval-top";

const VALID_AVATAR_STATES = new Set<string>(Object.keys(agentPresenceLabels));
const LEGACY_AVATAR_STATE_MAP: Record<string, GazeState> = {
  idle: "ready",
  active: "ready",
  running: "working",
  sleeping: "blocked",
  paused: "blocked",
  archived: "done",
};
const DEFAULT_AVATAR_STATE: GazeState = "ready";

export function normalizeAvatarVariant(raw: string | null | undefined): AgentVariant {
  if (typeof raw === "string") {
    const trimmed = raw.trim();
    if (VALID_AVATAR_VARIANTS.has(trimmed)) {
      return trimmed as AgentVariant;
    }
  }
  return DEFAULT_AVATAR_VARIANT;
}

export function normalizeAvatarState(raw: string | null | undefined): GazeState {
  if (typeof raw === "string") {
    const trimmed = raw.trim().toLowerCase();
    if (VALID_AVATAR_STATES.has(trimmed)) {
      return trimmed as GazeState;
    }
    const mapped = LEGACY_AVATAR_STATE_MAP[trimmed];
    if (mapped && VALID_AVATAR_STATES.has(mapped)) {
      return mapped;
    }
  }
  return DEFAULT_AVATAR_STATE;
}
