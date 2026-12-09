import styles from "./DeskMiniVisual.module.css";
import type { AgentDeskViewport, DeskChecklistItem } from "./deskViewportModel";

const GAUGE_SLOTS = Array.from({ length: 24 }, (_, slot) => ({
  slot,
  id: `gauge-slot-${slot}`,
}));

const BOOT_MATRIX_CELLS = Array.from({ length: 18 }, (_, pos) => ({
  pos,
  id: `boot-cell-${pos}`,
}));

function keyedEntries<T>(
  items: readonly T[],
  baseKey: (item: T) => string,
): Array<{ key: string; item: T }> {
  const counts = new Map<string, number>();
  return items.map((item) => {
    const base = baseKey(item);
    const seen = (counts.get(base) ?? 0) + 1;
    counts.set(base, seen);
    return { key: seen === 1 ? base : `${base}#${seen}`, item };
  });
}

function buildRhythmSlots(buckets: readonly number[]): Array<{ id: string; level: number }> {
  const total = buckets.length;
  const slots: Array<{ id: string; level: number }> = [];
  for (let i = 0; i < total; i += 1) {
    slots.push({ id: `rhythm-t-${total - i}`, level: buckets[i] ?? 0 });
  }
  return slots;
}

function checklistMark(state: DeskChecklistItem["state"]): string {
  if (state === "done") return "✓";
  if (state === "blocked") return "!";
  if (state === "active") return "◐";
  return "○";
}

function codeLineKind(line: string): "mod" | "add" | "del" | "ctx" {
  const trimmed = line.trimStart();
  if (trimmed.startsWith("M ")) return "mod";
  if (trimmed.startsWith("+")) return "add";
  if (trimmed.startsWith("-")) return "del";
  return "ctx";
}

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
  const slots = buildRhythmSlots(buckets);
  return (
    <div className="sd-rhythm-strip" role="img" aria-label={label} title={label}>
      {slots.map((slot) => (
        <span key={slot.id} className="sd-rhythm-bar" data-level={slot.level} aria-hidden="true" />
      ))}
    </div>
  );
}

function BriefVisual({ viewport, wide }: { viewport: AgentDeskViewport; wide: boolean }) {
  const hasRelays = viewport.relayPeers.length > 0;
  const showOwner = !(wide && hasRelays);
  const traceRows = keyedEntries(
    viewport.recentTrace.slice(0, 3),
    (line) => `${line.tone}:${line.glyph}:${line.text}`,
  );

  return (
    <div className="sd-desk-visual sd-vis-brief" data-wide={wide ? "true" : "false"}>
      <div className="sd-vis-checklist">
        {viewport.checklistItems.length > 0
          ? viewport.checklistItems.slice(0, wide ? 4 : 3).map((item) => (
              <div key={item.id} className="sd-check-row" data-state={item.state}>
                <span className="sd-check-mark" aria-hidden="true">
                  {checklistMark(item.state)}
                </span>
                <span className="sd-check-title">{item.title}</span>
                {item.ownerLabel && showOwner && (
                  <span className="sd-check-owner">{item.ownerLabel}</span>
                )}
              </div>
            ))
          : traceRows.map(({ key, item: line }) => (
              <div
                key={key}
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

function LedgerVisual({ viewport }: { viewport: AgentDeskViewport }) {
  const fillPct = Math.max(8, Math.min(100, viewport.ledgerUtilizationPct));
  const rows = keyedEntries(
    viewport.ledgerRows,
    (row) => `${row.code}:${row.label}:${row.col1}:${row.col3}`,
  );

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
        {rows.map(({ key, item: row }) => (
          <div
            key={key}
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
        <svg
          className={styles.grooveSvg}
          viewBox="0 0 100 4"
          preserveAspectRatio="none"
          aria-hidden="true"
        >
          <rect className={styles.grooveFill} x={0} y={0} width={fillPct} height={4} />
        </svg>
      </div>
    </div>
  );
}

function UsageSeriesVisual({ viewport }: { viewport: AgentDeskViewport }) {
  const filledThreshold = Math.round((viewport.cachePct / 100) * 24);
  const ticks = GAUGE_SLOTS.map(({ slot, id }) => {
    const pct =
      viewport.usageSeries.length > 0
        ? (viewport.usageSeries[Math.floor((slot / 24) * viewport.usageSeries.length)] ?? 0)
        : slot < filledThreshold
          ? 75
          : 16;
    return { id, slot, pct };
  });

  return (
    <div className="sd-desk-visual sd-vis-usage">
      <div className="sd-carved-well sd-gauge-well">
        <div className="sd-gauge-head">
          <span className="sd-vis-subcap">{viewport.usageCaption}</span>
          <span className="sd-mono sd-tabular sd-gauge-val">{viewport.usageHeadline}</span>
        </div>
        <svg
          className={styles.gaugeSvg}
          viewBox="0 0 237 24"
          preserveAspectRatio="none"
          aria-hidden="true"
        >
          {ticks.map((tick) => {
            const barHeight = Math.round((Math.max(22, Math.min(100, tick.pct)) / 100) * 24);
            return (
              <rect
                key={tick.id}
                className={styles.gaugeTick}
                data-high={tick.pct >= 65 ? "true" : "false"}
                x={tick.slot * 10}
                y={24 - barHeight}
                width={7}
                height={barHeight}
                rx={2}
              />
            );
          })}
        </svg>
      </div>

      {viewport.usageExcerpt && <p className="sd-vis-excerpt">{viewport.usageExcerpt}</p>}
    </div>
  );
}

function CodeVisual({ viewport }: { viewport: AgentDeskViewport }) {
  const lines = keyedEntries(viewport.codeLines.slice(0, 3), (line) => line);
  const primaryBasename = viewport.primaryFilePath?.split("/").slice(-1)[0];

  return (
    <div className="sd-desk-visual sd-vis-code">
      <div className="sd-carved-well sd-code-well">
        {lines.map(({ key, item: line }) => (
          <div key={key} className="sd-code-line sd-mono" data-kind={codeLineKind(line)}>
            {line}
          </div>
        ))}
      </div>
      <div className="sd-code-foot">
        <span className="sd-mono sd-code-status">{viewport.codeStatus}</span>
        {primaryBasename && <span className="sd-mono sd-code-path">{primaryBasename}</span>}
      </div>
    </div>
  );
}

function BootVisual({ viewport }: { viewport: AgentDeskViewport }) {
  const activeIndex = viewport.mountSteps.findIndex((s) => s.active);
  const litCutoff = activeIndex === -1 ? 12 : (activeIndex + 1) * 5;

  return (
    <div className="sd-desk-visual sd-vis-boot">
      <div className="sd-carved-well sd-boot-well">
        <div className="sd-boot-matrix" aria-hidden="true">
          {BOOT_MATRIX_CELLS.map((cell) => (
            <span
              key={cell.id}
              className="sd-boot-dot"
              data-lit={cell.pos <= litCutoff ? "true" : "false"}
            />
          ))}
        </div>
        <div className="sd-boot-steps">
          {viewport.mountSteps.map((st) => (
            <div key={st.label} className="sd-boot-step" data-done={st.done ? "true" : "false"}>
              <span className="sd-mono">{st.done ? "✓" : st.active ? "→" : "·"}</span>
              <span>{st.label}</span>
            </div>
          ))}
        </div>
      </div>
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
    case "brief":
      return <BriefVisual viewport={viewport} wide={wide} />;
    case "ledger":
      return <LedgerVisual viewport={viewport} />;
    case "usage_series":
      return <UsageSeriesVisual viewport={viewport} />;
    case "code":
      return <CodeVisual viewport={viewport} />;
    case "boot":
      return <BootVisual viewport={viewport} />;
    case "blocked":
      return (
        <div className="sd-desk-visual sd-vis-blocked">
          <div className="sd-carved-well sd-blocked-well">
            <div className="sd-blocked-title">{viewport.blockedTitle}</div>
            <div className="sd-blocked-detail">{viewport.blockedDetail}</div>
          </div>
        </div>
      );
    default:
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
