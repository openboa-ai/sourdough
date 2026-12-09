import { MetricValue, Progress } from "@openboa/yogurt";
import { formatCompactTokens, formatMinorAmount } from "../../state/format";

function HeroAmount({
  minor,
  currency = "USD",
  exponent = 6,
}: {
  minor: number;
  currency?: string;
  exponent?: number;
}) {
  const scale = 10 ** Math.max(0, Math.min(9, exponent));
  const major = minor / scale;
  return (
    <div className="sd-hero-amount">
      <MetricValue
        value={major}
        currency={currency}
        splitDecimals
        minimumFractionDigits={2}
        maximumFractionDigits={Math.min(4, Math.max(2, exponent))}
      />
    </div>
  );
}

function UsageSparkline({ points }: { points: readonly number[] }) {
  if (points.length === 0) return null;
  const max = Math.max(1, ...points);
  if (points.length === 1) {
    return (
      <svg className="sd-sparkline-svg" viewBox="0 0 160 28" aria-hidden="true">
        <line
          x1="0"
          y1="22"
          x2="160"
          y2="22"
          stroke="var(--yg-z-groove)"
          strokeWidth="1"
          strokeDasharray="3 3"
        />
        <circle cx="80" cy="14" r="2.5" fill="var(--yg-text)" />
      </svg>
    );
  }
  const coords = points.map((v, i) => {
    const x = (i / (points.length - 1)) * 156 + 2;
    const y = 24 - (v / max) * 20;
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });
  const last = coords[coords.length - 1].split(",");
  return (
    <svg className="sd-sparkline-svg" viewBox="0 0 160 28" aria-hidden="true">
      <polyline
        fill="none"
        stroke="var(--yg-text)"
        strokeWidth="1.4"
        strokeLinejoin="round"
        strokeLinecap="round"
        points={coords.join(" ")}
      />
      <circle cx={last[0]} cy={last[1]} r="2.2" fill="var(--yg-text)" />
    </svg>
  );
}

export interface FinanceHeroRowProps {
  operatingCash: { minor: number; currency: string; exponent: number; code: string } | null;
  primaryPnl: {
    currency: string;
    revenue_minor: number;
    expense_minor: number;
    net_income_minor: number;
  } | null;
  totalApiCostMinor: number;
  sparklinePoints: readonly number[];
  totalTokens: number;
  totalRequests: number;
  subUsageCount: number;
  subTotalTokens: number;
  burn24hMinor: number;
  cacheHitPct: number;
  totalCachedTokens: number;
  maxPeakContext: number;
}

export function FinanceHeroRow({
  operatingCash,
  primaryPnl,
  totalApiCostMinor,
  sparklinePoints,
  totalTokens,
  totalRequests,
  subUsageCount,
  subTotalTokens,
  burn24hMinor,
  cacheHitPct,
  totalCachedTokens,
  maxPeakContext,
}: FinanceHeroRowProps) {
  return (
    <section className="sd-finance-hero" aria-label="Financial summary">
      <div className="sd-finance-hero-cell">
        <span className="sd-kpi-label">Operating Cash</span>
        {operatingCash ? (
          <>
            <HeroAmount
              minor={operatingCash.minor}
              currency={operatingCash.currency}
              exponent={operatingCash.exponent}
            />
            <span className="sd-muted-small sd-mono">{operatingCash.code}</span>
          </>
        ) : (
          <>
            <span className="sd-kpi-val">No cash account</span>
            <span className="sd-muted-small">Create an asset:cash ledger account</span>
          </>
        )}
      </div>

      <div className="sd-finance-hero-cell">
        <span className="sd-kpi-label">Net Income (Posted)</span>
        {primaryPnl ? (
          <>
            <HeroAmount minor={primaryPnl.net_income_minor} currency={primaryPnl.currency} />
            <Progress
              label="Revenue vs expense"
              presentation="comparison"
              items={[
                {
                  id: "rev",
                  label: `Rev ${formatMinorAmount(primaryPnl.revenue_minor, primaryPnl.currency, 6)}`,
                  value: Math.max(0, primaryPnl.revenue_minor),
                  tone: "success",
                },
                {
                  id: "exp",
                  label: `Exp ${formatMinorAmount(primaryPnl.expense_minor, primaryPnl.currency, 6)}`,
                  value: Math.max(0, primaryPnl.expense_minor),
                  tone: "warning",
                },
              ]}
            />
          </>
        ) : (
          <>
            <span className="sd-kpi-val">No entries yet</span>
            <span className="sd-muted-small">Awaiting revenue or expense postings</span>
          </>
        )}
      </div>

      <div className="sd-finance-hero-cell">
        <span className="sd-kpi-label">Observed AI Spend (API)</span>
        <HeroAmount minor={totalApiCostMinor} currency="USD" />
        <UsageSparkline points={sparklinePoints} />
        <span className="sd-muted-small sd-tabular">
          {formatCompactTokens(totalTokens)} tok · {totalRequests} turns
          {subUsageCount > 0
            ? ` · +${formatCompactTokens(subTotalTokens)} sub`
            : ` · 24h ${formatMinorAmount(burn24hMinor, "USD", 6)}`}
        </span>
      </div>

      <div className="sd-finance-hero-cell">
        <span className="sd-kpi-label">Cache Efficiency &amp; Peak Context</span>
        <span className="sd-hero-amount sd-tabular">
          <MetricValue value={`${cacheHitPct}%`} />
        </span>
        <div className="sd-seg-compact" style={{ marginBlock: 2 }}>
          <Progress
            label={`Cache efficiency ${cacheHitPct}%`}
            presentation="segmented"
            segments={12}
            value={cacheHitPct}
            max={100}
          />
        </div>
        <span className="sd-muted-small sd-tabular">
          {formatCompactTokens(totalCachedTokens)} cached · peak{" "}
          {formatCompactTokens(maxPeakContext)}
        </span>
      </div>
    </section>
  );
}
