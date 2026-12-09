import type { AgentDeskViewport } from "./deskViewportModel";

/**
 * Compact 20-slot 24-hour shift rhythm strip built deterministically from real shift timestamps.
 * Uses carved -Z groove for idle slots and crisp monochrome ink for completed/active shifts.
 */
export function ShiftRhythmStrip({
  buckets,
  label = "24h shift rhythm",
}: {
  buckets: readonly number[];
  label?: string;
}) {
  return (
    <div className="sd-rhythm-strip" role="img" aria-label={label} title={label}>
      {buckets.map((level, idx) => (
        <span key={idx} className="sd-rhythm-bar" data-level={level} aria-hidden="true" />
      ))}
    </div>
  );
}

/**
 * Flush-content + carved -Z instrument well visualizers for Employee Desk Cards.
 * Strictly 100% real Control Plane data, zero static 1px borders, zero box-in-box nesting,
 * and 99% pure achromatic monochrome UI.
 */
export function DeskMiniVisual({
  viewport,
  wide = false,
}: {
  viewport: AgentDeskViewport;
  wide?: boolean;
}) {
  switch (viewport.mode) {
    case "brief": {
      const hasRelays = viewport.relayPeers.length > 0;
      return (
        <div className="sd-desk-visual sd-vis-brief" data-wide={wide ? "true" : "false"}>
          <div className="sd-vis-checklist">
            {viewport.checklistItems.length > 0
              ? viewport.checklistItems.slice(0, wide ? 4 : 3).map((item) => (
                  <div key={item.id} className="sd-check-row" data-state={item.state}>
                    <span className="sd-check-mark" aria-hidden="true">
                      {item.state === "done"
                        ? "✓"
                        : item.state === "blocked"
                          ? "!"
                          : item.state === "active"
                            ? "◐"
                            : "○"}
                    </span>
                    <span className="sd-check-title">{item.title}</span>
                    {item.ownerLabel && !(wide && hasRelays) && (
                      <span className="sd-check-owner">{item.ownerLabel}</span>
                    )}
                  </div>
                ))
              : viewport.recentTrace.slice(0, 3).map((line, i) => (
                  <div
                    key={i}
                    className="sd-check-row"
                    data-state={line.tone === "live" ? "active" : "done"}
                  >
                    <span className="sd-check-mark" aria-hidden="true">
                      {line.glyph}
                    </span>
                    <span className="sd-check-title">{line.text}</span>
                  </div>
                ))}
          </div>

          {wide && hasRelays && (
            <div className="sd-vis-relays">
              <div className="sd-vis-subcap">ACTIVE RELAYS</div>
              {viewport.relayPeers.map((peer) => (
                <div
                  key={peer.id}
                  className="sd-relay-line"
                  data-active={peer.active ? "true" : "false"}
                >
                  <span className="sd-relay-dir" aria-hidden="true">
                    {peer.direction === "out" ? "→" : peer.direction === "in" ? "←" : "↔"}
                  </span>
                  <span className="sd-relay-peer">{peer.name}</span>
                  <span className="sd-relay-kind">{peer.label}</span>
                </div>
              ))}
            </div>
          )}
        </div>
      );
    }

    case "ledger": {
      return (
        <div className="sd-desk-visual sd-vis-ledger">
          {viewport.financeKpis.length > 0 && (
            <div className="sd-desk-kpi-strip">
              {viewport.financeKpis.slice(0, 3).map((kpi) => (
                <div key={kpi.label} className="sd-desk-kpi-cell">
                  <span className="sd-desk-kpi-label">{kpi.label}</span>
                  <span className="sd-desk-kpi-val sd-tabular">
                    {kpi.value}
                    {kpi.frac && <span className="sd-desk-kpi-frac">{kpi.frac}</span>}
                  </span>
                </div>
              ))}
            </div>
          )}

          <div className="sd-ledger-rows">
            {viewport.ledgerRows.map((row, idx) => (
              <div
                key={`${row.code}-${idx}`}
                className="sd-ledger-row"
                data-highlight={row.highlight ? "true" : "false"}
              >
                <span className="sd-ledger-code sd-mono">{row.code}</span>
                <span className="sd-ledger-name">{row.label}</span>
                <span className="sd-ledger-num sd-mono sd-tabular">
                  {row.col1}
                  {row.col1Frac && <span className="sd-desk-kpi-frac">{row.col1Frac}</span>}
                </span>
                <span className="sd-ledger-tag sd-mono">
                  {row.highlight && <span className="sd-signal-pip" aria-hidden="true" />}
                  {row.col3}
                </span>
              </div>
            ))}
          </div>

          <div className="sd-groove-track" aria-hidden="true">
            <div
              className="sd-groove-fill"
              style={{
                inlineSize: `${Math.max(8, Math.min(100, viewport.ledgerUtilizationPct))}%`,
              }}
            />
          </div>
        </div>
      );
    }

    case "usage_series": {
      // 24-tick carved -Z calibration gauge mapped deterministically from real usageSeries / cachePct
      const ticks = Array.from({ length: 24 }, (_, idx) => {
        if (viewport.usageSeries.length > 0) {
          const mapped =
            viewport.usageSeries[Math.floor((idx / 24) * viewport.usageSeries.length)] ?? 0;
          return mapped;
        }
        return idx < Math.round((viewport.cachePct / 100) * 24) ? 75 : 16;
      });
      return (
        <div className="sd-desk-visual sd-vis-usage">
          <div className="sd-carved-well sd-gauge-well">
            <div className="sd-gauge-head">
              <span className="sd-vis-subcap">{viewport.usageCaption}</span>
              <span className="sd-mono sd-tabular sd-gauge-val">{viewport.usageHeadline}</span>
            </div>
            <div className="sd-gauge-ticks" aria-hidden="true">
              {ticks.map((pct, i) => (
                <span
                  key={i}
                  className="sd-gauge-tick"
                  data-high={pct >= 65 ? "true" : "false"}
                  style={{ blockSize: `${Math.max(22, Math.min(100, pct))}%` }}
                />
              ))}
            </div>
          </div>

          {viewport.usageExcerpt && <p className="sd-vis-excerpt">{viewport.usageExcerpt}</p>}
        </div>
      );
    }

    case "code": {
      return (
        <div className="sd-desk-visual sd-vis-code">
          <div className="sd-carved-well sd-code-well">
            {viewport.codeLines.slice(0, 3).map((line, i) => {
              const trimmed = line.trimStart();
              const prefix = trimmed.startsWith("M ")
                ? "mod"
                : trimmed.startsWith("+")
                  ? "add"
                  : trimmed.startsWith("-")
                    ? "del"
                    : "ctx";
              return (
                <div key={i} className="sd-code-line sd-mono" data-kind={prefix}>
                  {line}
                </div>
              );
            })}
          </div>
          <div className="sd-code-foot">
            <span className="sd-mono sd-code-status">{viewport.codeStatus}</span>
            {viewport.primaryFilePath && (
              <span className="sd-mono sd-code-path">
                {viewport.primaryFilePath.split("/").slice(-1)[0]}
              </span>
            )}
          </div>
        </div>
      );
    }

    case "boot": {
      const activeIndex = viewport.mountSteps.findIndex((s) => s.active);
      return (
        <div className="sd-desk-visual sd-vis-boot">
          <div className="sd-carved-well sd-boot-well">
            <div className="sd-boot-matrix" aria-hidden="true">
              {Array.from({ length: 18 }, (_, i) => (
                <span
                  key={i}
                  className="sd-boot-dot"
                  data-lit={
                    i <= (activeIndex === -1 ? 12 : (activeIndex + 1) * 5) ? "true" : "false"
                  }
                />
              ))}
            </div>
            <div className="sd-boot-steps">
              {viewport.mountSteps.map((st, idx) => (
                <div key={idx} className="sd-boot-step" data-done={st.done ? "true" : "false"}>
                  <span className="sd-mono">{st.done ? "✓" : st.active ? "→" : "·"}</span>
                  <span>{st.label}</span>
                </div>
              ))}
            </div>
          </div>
        </div>
      );
    }

    case "blocked": {
      return (
        <div className="sd-desk-visual sd-vis-blocked">
          <div className="sd-carved-well sd-blocked-well">
            <div className="sd-blocked-title">{viewport.blockedTitle}</div>
            <div className="sd-blocked-detail">{viewport.blockedDetail}</div>
          </div>
        </div>
      );
    }

    default: {
      return (
        <div className="sd-desk-visual sd-vis-standby">
          <div className="sd-standby-row">
            <span className="sd-mono sd-standby-cap">{viewport.standbyLabel}</span>
            <span className="sd-standby-sub">{viewport.standbySub}</span>
          </div>
          {viewport.recentTrace[0] && (
            <div className="sd-check-row" data-state="done">
              <span className="sd-check-mark" aria-hidden="true">
                {viewport.recentTrace[0].glyph}
              </span>
              <span className="sd-check-title">{viewport.recentTrace[0].text}</span>
            </div>
          )}
        </div>
      );
    }
  }
}
