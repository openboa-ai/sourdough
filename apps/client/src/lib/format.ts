/* Honest numeric & temporal formatters: NEVER coerce null/undefined to 0. */

export function normalizeToNs(epoch: number | null | undefined): number | null {
  if (!epoch || !Number.isFinite(epoch)) return null;
  if (epoch < 1e12) return epoch * 1_000_000_000;
  if (epoch < 1e15) return epoch * 1_000_000;
  return epoch;
}

export const ISO_FIAT_CODES = new Set([
  "USD",
  "EUR",
  "GBP",
  "JPY",
  "KRW",
  "CHF",
  "CAD",
  "AUD",
  "NZD",
  "SGD",
  "HKD",
  "CNY",
  "SEK",
  "NOK",
  "DKK",
]);

export function formatMinorCurrency(
  minor: number | null | undefined,
  currency = "USD",
  opts?: { signed?: boolean; unitsPerWhole?: number }
): string {
  if (minor === null || minor === undefined || !Number.isFinite(minor)) {
    return "Unavailable";
  }
  const unitsPerWhole =
    opts?.unitsPerWhole && Number.isFinite(opts.unitsPerWhole) && opts.unitsPerWhole > 0
      ? opts.unitsPerWhole
      : 100;
  const major = minor / unitsPerWhole;
  const normalizedCode = (currency || "USD").trim().toUpperCase();
  const minFraction = unitsPerWhole === 1 ? 0 : 2;
  const maxFraction =
    unitsPerWhole <= 1
      ? 0
      : unitsPerWhole <= 100
        ? 2
        : Math.min(8, Math.max(2, Math.ceil(Math.log10(unitsPerWhole))));

  let absFormatted: string;
  if (ISO_FIAT_CODES.has(normalizedCode)) {
    absFormatted = new Intl.NumberFormat("en-US", {
      style: "currency",
      currency: normalizedCode,
      minimumFractionDigits: minFraction,
      maximumFractionDigits: maxFraction,
    }).format(Math.abs(major));
  } else if (/^[A-Z][A-Z0-9]{1,4}$/.test(normalizedCode)) {
    const num = new Intl.NumberFormat("en-US", {
      minimumFractionDigits: minFraction,
      maximumFractionDigits: maxFraction,
    }).format(Math.abs(major));
    absFormatted = `${num} ${normalizedCode}`;
  } else {
    absFormatted = new Intl.NumberFormat("en-US", {
      style: "currency",
      currency: "USD",
      minimumFractionDigits: minFraction,
      maximumFractionDigits: maxFraction,
    }).format(Math.abs(major));
  }
  if (minor < 0) return `-${absFormatted}`;
  if (opts?.signed && minor > 0) return `+${absFormatted}`;
  return absFormatted;
}

export function formatSignedPct(pct: number | null | undefined): string {
  if (pct === null || pct === undefined || !Number.isFinite(pct)) {
    return "Unavailable";
  }
  const prefix = pct > 0 ? "+" : "";
  return `${prefix}${pct.toFixed(2)}%`;
}

export function formatRelativeNs(ns: number | null | undefined): string {
  const normalized = normalizeToNs(ns);
  if (!normalized) return "Not scheduled";
  const ms = normalized / 1_000_000;
  const deltaSec = Math.max(0, Math.floor((Date.now() - ms) / 1000));
  if (deltaSec < 5) return "just now";
  if (deltaSec < 60) return `${deltaSec}s ago`;
  const mins = Math.floor(deltaSec / 60);
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  return `${Math.floor(hrs / 24)}d ago`;
}

export function formatNsClock(ns: number | null | undefined): string {
  const normalized = normalizeToNs(ns);
  if (!normalized) return "No reading";
  const d = new Date(normalized / 1_000_000);
  if (Number.isNaN(d.getTime())) return "No reading";
  return d.toLocaleTimeString("en-US", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

export function formatNsWithClock(
  ns: number | null | undefined,
  emptyLabel = "No reading"
): string {
  const normalized = normalizeToNs(ns);
  if (!normalized) return emptyLabel;
  return `${formatRelativeNs(normalized)} · ${formatNsClock(normalized)}`;
}

export function formatTimestamp(
  epoch: number | null | undefined,
  emptyLabel = "—"
): string {
  const normalized = normalizeToNs(epoch);
  if (!normalized) return emptyLabel;
  const d = new Date(normalized / 1_000_000);
  if (Number.isNaN(d.getTime())) return emptyLabel;
  return d.toLocaleString("en-US", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

export function formatDeadlineNs(ns: number | null | undefined): string {
  const normalized = normalizeToNs(ns);
  if (!normalized) return "No deadline";
  const deltaSec = Math.round((normalized / 1_000_000 - Date.now()) / 1000);
  if (deltaSec <= 0) {
    const ago = Math.abs(deltaSec);
    if (ago < 60) return "Expired just now";
    const mins = Math.floor(ago / 60);
    if (mins < 60) return `Expired ${mins}m ago`;
    const hrs = Math.floor(mins / 60);
    if (hrs < 24) return `Expired ${hrs}h ago`;
    return `Expired ${Math.floor(hrs / 24)}d ago`;
  }
  if (deltaSec < 60) return `in ${deltaSec}s`;
  const mins = Math.floor(deltaSec / 60);
  if (mins < 60) return `in ${mins}m`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `in ${hrs}h`;
  return `in ${Math.floor(hrs / 24)}d`;
}

export function safeIsoFromNs(ns: number | null | undefined): string | undefined {
  const normalized = normalizeToNs(ns);
  if (!normalized) return undefined;
  const d = new Date(normalized / 1_000_000);
  if (Number.isNaN(d.getTime())) return undefined;
  try {
    return d.toISOString();
  } catch {
    return undefined;
  }
}

export function formatFutureNsWithClock(
  ns: number | null | undefined,
  emptyLabel = "Not scheduled"
): string {
  const normalized = normalizeToNs(ns);
  if (!normalized) return emptyLabel;
  return `${formatDeadlineNs(normalized)} · ${formatNsClock(normalized)}`;
}

export function formatPlural(
  count: number,
  singular: string,
  plural = `${singular}s`
): string {
  return `${count} ${count === 1 ? singular : plural}`;
}

const KNOWN_GL_ACCOUNT_LABELS: Record<string, string> = {
  cash: "Cash",
  "equity:paid_in": "Paid-In Capital",
  "equity:retained_earnings": "Retained Earnings",
  "expense:inference_compute": "Inference & Compute Opex",
  "expense:llm_compute": "Agent LLM & Compute Opex",
  "expense:trading_fees": "Trading & Venue Fees",
  "expense:funding": "Perp Funding Expense",
  "revenue:funding": "Perp Funding Income",
  "revenue:trading_pnl": "Trading P&L",
  "asset:margin_collateral": "Margin Collateral",
  "asset:trading_cash": "Trading Cash",
  "liability:accounts_payable": "Accounts Payable",
};

export function formatHumanAccountLabel(account: string): string {
  const trimmed = account.trim();
  const known = KNOWN_GL_ACCOUNT_LABELS[trimmed.toLowerCase()];
  if (known) return known;
  return trimmed
    .split(":")
    .map((part) =>
      part
        .replace(/_/g, " ")
        .replace(/\b\w/g, (ch) => ch.toUpperCase())
    )
    .join(" · ");
}

export function formatLiveStatusLabel(
  liveStatus: string | null | undefined,
  waitingOn?:
    | { kind: "peer"; agent_name: string }
    | { kind: "board"; title?: string }
    | null,
  archived = false
): string {
  if (archived || liveStatus === "archived") return "Archived";
  if (liveStatus === "blocked") return "Blocked";
  if (liveStatus === "working" || liveStatus === "running") return "Working";
  if (liveStatus === "waiting") {
    if (waitingOn?.kind === "peer") {
      return `Waiting on ${waitingOn.agent_name}`;
    }
    if (waitingOn?.kind === "board") {
      return "Needs Board";
    }
    return "Waiting";
  }
  if (liveStatus === "ready" || liveStatus === "idle" || !liveStatus) {
    return "Ready";
  }
  return liveStatus.replace(/_/g, " ").replace(/\b\w/g, (ch) => ch.toUpperCase());
}

const IMPACT_META_KEYS = new Set([
  "what_changes",
  "what_stays_untouched",
  "consequence_note",
  "confirm_verb",
  "destructive",
]);

function formatImpactScalar(key: string, val: unknown, currency: string): string {
  if (val === null || val === undefined) return "Unavailable";
  if (typeof val === "number") {
    if (/(minor|_minor_units|_cents)$/i.test(key)) {
      return formatMinorCurrency(val, currency);
    }
    if (/(usd|amount|budget|limit|cap|exposure|notional)$/i.test(key) && Math.abs(val) >= 100) {
      return new Intl.NumberFormat("en-US", {
        style: "currency",
        currency: ISO_FIAT_CODES.has(currency) ? currency : "USD",
        maximumFractionDigits: 2,
      }).format(val);
    }
    if (/bps$/i.test(key)) return `${val} bps`;
    return String(val);
  }
  if (typeof val === "boolean") return val ? "Yes" : "No";
  if (typeof val === "string") return val;
  return JSON.stringify(val);
}

function humanizeKey(key: string): string {
  return key
    .replace(/_(minor_units|minor|usd|bps)$/i, "")
    .replace(/_/g, " ")
    .replace(/\b\w/g, (ch) => ch.toUpperCase());
}

export function extractApprovalImpactRows(
  impact: Record<string, unknown> | null | undefined
): Array<{ label: string; value: string }> {
  if (!impact || typeof impact !== "object") return [];
  const explicit = impact.what_changes;
  if (Array.isArray(explicit) && explicit.length > 0) {
    return explicit
      .filter(
        (item): item is { label: string; value: string } =>
          typeof item === "object" &&
          item !== null &&
          typeof (item as { label?: unknown }).label === "string" &&
          typeof (item as { value?: unknown }).value === "string"
      )
      .map((item) => ({ label: item.label, value: item.value }));
  }
  const currency =
    typeof impact.currency === "string" && impact.currency.trim()
      ? impact.currency.trim().toUpperCase()
      : "USD";
  const rows: Array<{ label: string; value: string }> = [];
  const consumed = new Set<string>();
  const keys = Object.keys(impact).filter((k) => !IMPACT_META_KEYS.has(k));

  for (const key of keys) {
    if (consumed.has(key)) continue;
    const match = /^(current|before|old|previous)_(.+)$/i.exec(key);
    if (match) {
      const stemLower = match[2].toLowerCase();
      const proposedPrefixes = ["proposed_", "after_", "new_", "requested_", "target_"];
      const proposedKey = keys.find((k) => {
        const lower = k.toLowerCase();
        return proposedPrefixes.some((p) => lower === `${p}${stemLower}`);
      });
      if (proposedKey) {
        consumed.add(key);
        consumed.add(proposedKey);
        rows.push({
          label: humanizeKey(match[2]),
          value: `${formatImpactScalar(key, impact[key], currency)} → ${formatImpactScalar(proposedKey, impact[proposedKey], currency)}`,
        });
        continue;
      }
    }
  }
  for (const key of keys) {
    if (consumed.has(key) || key === "currency") continue;
    const val = impact[key];
    if (val === null || val === undefined || val === "") continue;
    rows.push({
      label: humanizeKey(key),
      value: formatImpactScalar(key, val, currency),
    });
  }
  return rows;
}

export function formatScaledQuantity(
  wholeQty: number,
  scaledQty?: number | null,
  scale?: number | null
): string {
  if (
    typeof scaledQty === "number" &&
    Number.isFinite(scaledQty) &&
    typeof scale === "number" &&
    Number.isFinite(scale) &&
    scale > 0
  ) {
    const sign = scaledQty < 0 ? "-" : "";
    const absScaled = Math.abs(Math.trunc(scaledQty));
    const intScale = Math.trunc(scale);
    const whole = Math.floor(absScaled / intScale);
    const rem = absScaled % intScale;
    if (rem === 0) return `${sign}${whole}`;
    const decimals = Math.max(1, Math.round(Math.log10(intScale)));
    const frac = String(rem).padStart(decimals, "0").replace(/0+$/, "");
    return frac ? `${sign}${whole}.${frac}` : `${sign}${whole}`;
  }
  return String(wholeQty);
}

export function isHighImpactApproval(item: {
  kind: string;
  impact?: { destructive?: boolean } | Record<string, unknown>;
}): boolean {
  if (item.impact && Boolean((item.impact as { destructive?: boolean }).destructive)) {
    return true;
  }
  return /budget|capital|exposure|limit|live_promotion|paper_to_live|execution_promotion|charter|mandate|pause|retire/i.test(
    item.kind
  );
}

export function newCommandId(prefix = "cmd"): string {
  const bytes = new Uint8Array(8);
  crypto.getRandomValues(bytes);
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return `${prefix}-${Date.now()}-${hex}`;
}
