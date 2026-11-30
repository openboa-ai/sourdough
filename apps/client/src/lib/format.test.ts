import { describe, expect, it } from "vitest";
import {
  extractApprovalImpactRows,
  formatDeadlineNs,
  formatFutureNsWithClock,
  formatHumanAccountLabel,
  formatLiveStatusLabel,
  formatMinorCurrency,
  formatNsClock,
  formatPlural,
  formatRelativeNs,
  formatScaledQuantity,
  formatSignedPct,
  formatTimestamp,
  isHighImpactApproval,
  newCommandId,
  normalizeToNs,
  safeIsoFromNs,
} from "./format";

describe("lib/format", () => {
  it("never coerces null, undefined, or non-finite values to zero", () => {
    expect(formatMinorCurrency(null)).toBe("Unavailable");
    expect(formatMinorCurrency(undefined)).toBe("Unavailable");
    expect(formatMinorCurrency(Number.NaN)).toBe("Unavailable");
    expect(formatMinorCurrency(Number.POSITIVE_INFINITY)).toBe("Unavailable");
    expect(formatSignedPct(null)).toBe("Unavailable");
    expect(formatSignedPct(undefined)).toBe("Unavailable");
    expect(formatSignedPct(Number.NaN)).toBe("Unavailable");
  });

  it("formats signed and unsigned minor-unit currencies honestly", () => {
    expect(formatMinorCurrency(0)).toBe("$0.00");
    expect(formatMinorCurrency(123456)).toBe("$1,234.56");
    expect(formatMinorCurrency(123456, "USD", { signed: true })).toBe("+$1,234.56");
    expect(formatMinorCurrency(-5025, "USD", { signed: true })).toBe("-$50.25");
    expect(formatMinorCurrency(1000, "INVALID")).toBe("$10.00");
    expect(
      formatMinorCurrency(150_000_000, "USDT", { signed: true, unitsPerWhole: 100_000_000 })
    ).toBe("+1.50 USDT");
    expect(
      formatMinorCurrency(-25_000_000, "BTC", { signed: true, unitsPerWhole: 100_000_000 })
    ).toBe("-0.25 BTC");
    expect(formatMinorCurrency(1234567, "USDC", { unitsPerWhole: 1_000_000 })).toBe(
      "1.234567 USDC"
    );
  });

  it("formats signed percentages accurately", () => {
    expect(formatSignedPct(0)).toBe("0.00%");
    expect(formatSignedPct(4.25)).toBe("+4.25%");
    expect(formatSignedPct(-1.5)).toBe("-1.50%");
  });

  it("normalizes seconds, milliseconds, and nanoseconds to ns", () => {
    expect(normalizeToNs(null)).toBeNull();
    expect(normalizeToNs(0)).toBeNull();
    expect(normalizeToNs(1_700_000_000)).toBe(1_700_000_000_000_000_000);
    expect(normalizeToNs(1_700_000_000_000)).toBe(1_700_000_000_000_000_000);
    expect(normalizeToNs(1_700_000_000_000_000_000)).toBe(1_700_000_000_000_000_000);
  });

  it("handles missing temporal readings safely", () => {
    expect(formatRelativeNs(null)).toBe("Not scheduled");
    expect(formatNsClock(null)).toBe("No reading");
    expect(formatDeadlineNs(null)).toBe("No deadline");
    expect(formatTimestamp(null)).toBe("—");
  });

  it("generates unique prefixed command ids", () => {
    const a = newCommandId("paper");
    const b = newCommandId("paper");
    expect(a.startsWith("paper-")).toBe(true);
    expect(b.startsWith("paper-")).toBe(true);
    expect(a).not.toBe(b);
  });

  it("formats safe ISO timestamps, future clocks, plurals, GL labels, and unified statuses", () => {
    expect(safeIsoFromNs(null)).toBeUndefined();
    expect(safeIsoFromNs(0)).toBeUndefined();
    expect(safeIsoFromNs(1_700_000_000_000_000_000)).toBe("2023-11-14T22:13:20.000Z");

    expect(formatFutureNsWithClock(null)).toBe("Not scheduled");
    const futureNs = (Date.now() + 90 * 60 * 1000) * 1_000_000;
    expect(formatFutureNsWithClock(futureNs)).toContain("in ");
    expect(formatFutureNsWithClock(futureNs)).toContain(" · ");

    expect(formatPlural(1, "item")).toBe("1 item");
    expect(formatPlural(2, "item")).toBe("2 items");
    expect(formatPlural(0, "approval")).toBe("0 approvals");

    expect(formatHumanAccountLabel("expense:inference_compute")).toBe(
      "Inference & Compute Opex"
    );
    expect(formatHumanAccountLabel("equity:paid_in")).toBe("Paid-In Capital");
    expect(formatHumanAccountLabel("asset:custom_reserve")).toBe("Asset · Custom Reserve");

    expect(formatLiveStatusLabel("idle")).toBe("Ready");
    expect(formatLiveStatusLabel("working")).toBe("Working");
    expect(
      formatLiveStatusLabel("waiting", { kind: "peer", agent_name: "Quant Lead" })
    ).toBe("Waiting on Quant Lead");
    expect(formatLiveStatusLabel("waiting", { kind: "board" })).toBe("Needs Board");
    expect(formatLiveStatusLabel("ready", null, true)).toBe("Archived");
  });

  it("extracts structured approval impact diff rows and classifies high-impact kinds", () => {
    const paired = extractApprovalImpactRows({
      currency: "USD",
      current_exposure_limit_minor_units: 2_500_000,
      proposed_exposure_limit_minor_units: 5_000_000,
      max_slippage_bps: 15,
    });
    expect(paired).toEqual([
      { label: "Exposure Limit", value: "$25,000.00 → $50,000.00" },
      { label: "Max Slippage", value: "15 bps" },
    ]);

    const explicit = extractApprovalImpactRows({
      what_changes: [{ label: "Active strategy", value: "v3 → v4" }],
    });
    expect(explicit).toEqual([{ label: "Active strategy", value: "v3 → v4" }]);

    expect(isHighImpactApproval({ kind: "capital_limit_increase" })).toBe(true);
    expect(isHighImpactApproval({ kind: "live_promotion" })).toBe(true);
    expect(isHighImpactApproval({ kind: "routine_note", impact: { destructive: true } })).toBe(
      true
    );
    expect(isHighImpactApproval({ kind: "strategy_promotion" })).toBe(false);
  });

  it("formats fixed-point scaled trading quantities without whole-unit truncation", () => {
    expect(formatScaledQuantity(0, 10_000_000, 100_000_000)).toBe("0.1");
    expect(formatScaledQuantity(0, 99_900_000, 100_000_000)).toBe("0.999");
    expect(formatScaledQuantity(0, -10_000_000, 100_000_000)).toBe("-0.1");
    expect(formatScaledQuantity(2, 200_000_000, 100_000_000)).toBe("2");
    expect(formatScaledQuantity(5, undefined, undefined)).toBe("5");
  });
});
