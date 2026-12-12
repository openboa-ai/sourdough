const MINUS = "\u2212";

export function formatMicrosUsd(micros: number | null | undefined): string {
  if (micros === null || micros === undefined || !Number.isFinite(micros)) {
    return "—";
  }
  const negative = micros < 0;
  const abs = Math.trunc(Math.abs(micros));
  const whole = Math.floor(abs / 1_000_000);
  const cents = Math.floor((abs % 1_000_000) / 10_000);
  const centsStr = String(cents).padStart(2, "0");
  return `${negative ? MINUS : ""}$${whole.toLocaleString("en-US")}.${centsStr}`;
}

export function formatPercentOrDash(value: number | null, sampleSize: number): string {
  if (value === null || sampleSize <= 0) {
    return "—";
  }
  return `${Math.round(value * 100)}%`;
}

export function formatRateOrDash(value: number | null, sampleSize: number, suffix = ""): string {
  if (value === null || sampleSize <= 0) {
    return "—";
  }
  return `${value.toFixed(2)}${suffix}`;
}

export function formatUtcShort(iso: string | null | undefined): string {
  if (!iso) return "—";
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  return parsed.toISOString().replace("T", " ").slice(0, 16).concat(" UTC");
}

export function presenceLabel(presence: "waiting_on_you" | "working" | "quiet"): string {
  if (presence === "waiting_on_you") return "Waiting on you";
  if (presence === "working") return "Working";
  return "Quiet";
}

export function presenceTone(
  presence: "waiting_on_you" | "working" | "quiet",
): "warning" | "neutral" | "success" {
  if (presence === "waiting_on_you") return "warning";
  if (presence === "working") return "neutral";
  return "success";
}
