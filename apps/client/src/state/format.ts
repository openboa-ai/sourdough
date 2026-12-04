import type { AgentVariant } from "@openboa/yogurt";
import { getAgentFamily } from "@openboa/yogurt/agent-avatar";

const FAMILY_VARIANTS = Object.keys(getAgentFamily().variants) as AgentVariant[];

export function avatarForAgent(agentId: string): "Kai" | "Sol" | AgentVariant {
  if (agentId === "ceo") return "Kai";
  if (agentId === "finance") return "Sol";
  if (FAMILY_VARIANTS.length === 0) return "Kai";
  let hash = 0;
  for (let i = 0; i < agentId.length; i += 1) {
    hash = (hash * 31 + agentId.charCodeAt(i)) >>> 0;
  }
  return FAMILY_VARIANTS[hash % FAMILY_VARIANTS.length] ?? "Kai";
}

export function formatNsTime(ns?: number | null): string {
  if (!ns || !Number.isFinite(ns)) return "—";
  const ms = Math.floor(ns / 1_000_000);
  const date = new Date(ms);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

export function formatNsDateTime(ns?: number | null): string {
  if (!ns || !Number.isFinite(ns)) return "—";
  const ms = Math.floor(ns / 1_000_000);
  const date = new Date(ms);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString([], {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function formatMinorAmount(
  minor: number,
  currency = "USD",
  minorExponent = 6,
): string {
  const scale = 10 ** Math.max(0, Math.min(9, minorExponent));
  const major = minor / scale;
  const formatted = major.toLocaleString(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: Math.min(4, Math.max(2, minorExponent)),
  });
  return `${currency} ${formatted}`;
}

export function formatTokenCount(count: number): string {
  return count.toLocaleString();
}

export function encodeUtf8Base64(text: string): string {
  const bytes = new TextEncoder().encode(text);
  let binary = "";
  for (const byte of bytes) {
    binary += String.fromCharCode(byte);
  }
  return btoa(binary);
}
