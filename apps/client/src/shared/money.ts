const MICROS_PER_CENT = 10_000n;
const HALF_CENT_MICROS = 5_000n;
const INT_GROUPER = new Intl.NumberFormat("en-US", { useGrouping: true });

/** Format exact integer micro-USD (`1 USD = 1_000_000`) using BigInt arithmetic only. */
export function formatMicrosUsd(micros: number): string {
  if (!Number.isSafeInteger(micros)) {
    return "Unavailable";
  }
  const raw = BigInt(micros);
  const abs = raw < 0n ? -raw : raw;
  const sign = raw < 0n ? "\u2212" : "";
  if (abs === 0n) {
    return "$0.00";
  }
  if (abs < MICROS_PER_CENT) {
    return `${sign}$0.${abs.toString().padStart(6, "0").replace(/0+$/, "")}`;
  }
  const totalCents = (abs + HALF_CENT_MICROS) / MICROS_PER_CENT;
  const cents = (totalCents % 100n).toString().padStart(2, "0");
  return `${sign}$${INT_GROUPER.format(totalCents / 100n)}.${cents}`;
}

/** Format an ISO-8601 UTC timestamp concisely for compact log and card rows. */
export function formatShortTimestamp(iso: string | null): string {
  if (!iso) {
    return "\u2014";
  }
  const date = new Date(iso);
  return Number.isNaN(date.getTime())
    ? iso
    : `${date.toISOString().replace("T", " ").slice(0, 16)} UTC`;
}
