const MICROS_PER_CENT = 10_000n;
const HALF_CENT_MICROS = 5_000n;

/**
 * Format exact integer micro-USD (`1 USD = 1_000_000` micros) using BigInt arithmetic only.
 * Never uses IEEE-754 floating-point division or rounding.
 */
export function formatMicrosUsd(micros: number): string {
  if (!Number.isSafeInteger(micros)) {
    return "Unavailable";
  }
  const raw = BigInt(micros);
  const negative = raw < 0n;
  const abs = negative ? -raw : raw;
  const sign = negative ? "\u2212" : "";

  if (abs === 0n) {
    return "$0.00";
  }
  if (abs < MICROS_PER_CENT) {
    const frac = abs.toString().padStart(6, "0").replace(/0+$/, "");
    return `${sign}$0.${frac}`;
  }
  const totalCents = (abs + HALF_CENT_MICROS) / MICROS_PER_CENT;
  const wholeDollars = totalCents / 100n;
  const cents = (totalCents % 100n).toString().padStart(2, "0");
  const grouped = groupThousands(wholeDollars.toString());
  return `${sign}$${grouped}.${cents}`;
}

function groupThousands(digits: string): string {
  let out = "";
  let count = 0;
  for (let i = digits.length - 1; i >= 0; i -= 1) {
    const ch = digits[i];
    if (ch === undefined) {
      continue;
    }
    if (count > 0 && count % 3 === 0) {
      out = `,${out}`;
    }
    out = `${ch}${out}`;
    count += 1;
  }
  return out;
}

/** Format an ISO-8601 UTC timestamp concisely for compact log and card rows. */
export function formatShortTimestamp(iso: string | null): string {
  if (!iso) {
    return "\u2014";
  }
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  return `${date.toISOString().replace("T", " ").slice(0, 16)} UTC`;
}
