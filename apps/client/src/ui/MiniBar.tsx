export function ShareBar({
  pct,
  tone = "brand",
  label,
}: {
  pct: number;
  tone?: "brand" | "success" | "warning" | "neutral";
  label?: string;
}) {
  const clamped = Math.max(0, Math.min(100, Math.round(pct)));
  return (
    <div className="sd-share-bar-wrap">
      <div className="sd-share-track" aria-hidden="true">
        <div className="sd-share-fill" data-tone={tone} style={{ width: `${clamped}%` }} />
      </div>
      {label !== undefined && <span className="sd-share-label sd-tabular">{label}</span>}
    </div>
  );
}

export function ComparisonBar({
  positiveMinor,
  negativeMinor,
  positiveLabel,
  negativeLabel,
}: {
  positiveMinor: number;
  negativeMinor: number;
  positiveLabel: string;
  negativeLabel: string;
}) {
  const pos = Math.max(0, positiveMinor);
  const neg = Math.max(0, negativeMinor);
  const total = pos + neg;
  const posPct = total > 0 ? Math.round((pos / total) * 100) : 0;
  const negPct = total > 0 ? 100 - posPct : 0;
  return (
    <div className="sd-cmp-bar-wrap">
      <div className="sd-cmp-track" aria-hidden="true">
        {posPct > 0 && <div className="sd-cmp-seg" data-tone="success" style={{ width: `${posPct}%` }} />}
        {negPct > 0 && <div className="sd-cmp-seg" data-tone="warning" style={{ width: `${negPct}%` }} />}
      </div>
      <div className="sd-cmp-legend sd-tabular">
        <span>{positiveLabel}</span>
        <span>{negativeLabel}</span>
      </div>
    </div>
  );
}
