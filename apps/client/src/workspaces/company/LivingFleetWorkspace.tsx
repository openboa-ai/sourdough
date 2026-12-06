import { useEffect, useMemo, useState } from "react";
import { DisclosureRow } from "@openboa/yogurt";
import { useCompany } from "../../state/companyStore";
import {
  activeAgentsOnly,
  agentDisplayName,
  agentRoleLabel,
  formatCompactTokens,
  formatMinorAmount,
} from "../../state/format";
import { deriveAgentConnections } from "../../state/graph";
import { AgentGlyph } from "../../ui/AgentGlyph";
import { CommandDock } from "../../ui/CommandDock";
import { DeskMiniVisual, ShiftRhythmStrip } from "./DeskMiniVisual";
import { SemiDetailDock } from "./SemiDetailDock";
import { buildAgentDeskViewport, type AgentDeskViewport } from "./deskViewportModel";

type FleetViewMode = "grid" | "floor";
type FleetFilter = "all" | "active" | "signoff" | "standby";

/**
 * Computes balanced 6-column bento spans for any fleet size (2, 3, 4, 5, 6, 7+)
 * with zero orphan gaps or fake Board filler tiles.
 */
function bentoSpanFor(index: number, count: number): 2 | 3 | 6 {
  if (count <= 1) return 6;
  if (count === 2) return 3;
  if (count === 3) return 2;
  if (count === 4) return 3;
  if (count === 5) return index < 2 ? 3 : 2;
  if (count === 6) return 2;
  // 7+: top 2 executive/lead desks span 3, remaining span 2
  return index < 2 ? 3 : 2;
}

/**
 * Pure Employee Organic Spatial Floor coordinates (normalized 1000x520 stage).
 * Strictly Employees ONLY — Board Governance lives in its separated workspace.
 */
function computeFloorPositions(
  viewports: readonly AgentDeskViewport[],
): Map<string, { x: number; y: number }> {
  const map = new Map<string, { x: number; y: number }>();
  const n = viewports.length;
  if (n === 0) return map;
  if (n === 1) {
    map.set(viewports[0].agentId, { x: 500, y: 260 });
    return map;
  }
  if (n === 2) {
    map.set(viewports[0].agentId, { x: 320, y: 255 });
    map.set(viewports[1].agentId, { x: 680, y: 255 });
    return map;
  }

  // Place CEO/lead softly centered near upper-center; specialists arc organically below/around
  const ceo = viewports[0];
  map.set(ceo.agentId, { x: 500, y: 126 });

  const rest = viewports.slice(1);
  const cols = Math.min(4, rest.length);
  rest.forEach((vp, idx) => {
    const row = Math.floor(idx / cols);
    const inRow = Math.min(cols, rest.length - row * cols);
    const col = idx % cols;
    const xStep = inRow === 1 ? 0 : 720 / (inRow - 1);
    const startX = inRow === 1 ? 500 : 140;
    // Slight organic arc offset so peers don't sit on a sterile mechanical ruler
    const arcDip = inRow >= 3 && (col === 0 || col === inRow - 1) ? -18 : 16;
    const x = Math.round(startX + col * xStep);
    const y = Math.round(350 + row * 155 + arcDip);
    map.set(vp.agentId, { x, y });
  });
  return map;
}

export function LivingFleetWorkspace({ initialMode = "grid" }: { initialMode?: FleetViewMode }) {
  const {
    data,
    digestAcknowledged,
    acknowledgeDigest,
    openEmployeeDesk,
    openDirectCeo,
    openCharterAuthority,
    setWorkspace,
  } = useCompany();

  const [viewMode, setViewMode] = useState<FleetViewMode>(initialMode);
  const [filter, setFilter] = useState<FleetFilter>("all");
  const [selectedAgentId, setSelectedAgentId] = useState<string | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [ackingDigest, setAckingDigest] = useState(false);

  useEffect(() => {
    setViewMode(initialMode);
  }, [initialMode]);

  useEffect(() => {
    const id = window.setInterval(() => setNowMs(Date.now()), 5000);
    return () => window.clearInterval(id);
  }, []);

  const activeAgents = useMemo(() => activeAgentsOnly(data.agents), [data.agents]);
  const retiredAgents = useMemo(
    () => data.agents.filter((a) => a.status === "retired"),
    [data.agents],
  );

  const connectionGraph = useMemo(
    () => deriveAgentConnections(data.agents, data.workItems, data.shifts),
    [data.agents, data.shifts, data.workItems],
  );

  const orderedAgents = useMemo(() => {
    const ceoId =
      activeAgents.find((a) => a.agent_id === "ceo")?.agent_id ?? activeAgents[0]?.agent_id;
    return [...activeAgents].sort((a, b) => {
      if (a.agent_id === ceoId) return -1;
      if (b.agent_id === ceoId) return 1;
      return a.name.localeCompare(b.name);
    });
  }, [activeAgents]);

  const allViewports = useMemo(
    () =>
      orderedAgents.map((agent) =>
        buildAgentDeskViewport({ agent, data, connectionGraph, nowMs }),
      ),
    [connectionGraph, data, nowMs, orderedAgents],
  );

  const filteredViewports = useMemo(() => {
    return allViewports.filter((vp) => {
      if (filter === "active") return vp.isActive;
      if (filter === "signoff") return vp.escalatedToBoard || vp.mode === "blocked";
      if (filter === "standby") return !vp.isActive;
      return true;
    });
  }, [allViewports, filter]);

  const runningCount = useMemo(
    () => allViewports.filter((vp) => Boolean(vp.runningShift) || vp.isActive).length,
    [allViewports],
  );
  const signOffCount = useMemo(
    () => allViewports.filter((vp) => vp.escalatedToBoard).length,
    [allViewports],
  );

  const totalTokens =
    (data.usageSummary?.total_input_tokens ?? 0) +
    (data.usageSummary?.total_output_tokens ?? 0);
  const totalApiCostMinor = data.usageSummary?.total_api_cost_minor ?? 0;
  const apiExponent =
    data.usageRecords.find((u) => u.minor_exponent != null)?.minor_exponent ?? 6;

  const companyName = data.overview?.company_name || data.status?.instance_id || "Company";
  const showAckButton =
    !digestAcknowledged &&
    Boolean(data.digest) &&
    ((data.digest?.shifts_completed ?? 0) > 0 ||
      (data.digest?.work_completed ?? 0) > 0 ||
      (data.digest?.commits_count ?? 0) > 0);

  const handleAcknowledge = async () => {
    setAckingDigest(true);
    try {
      await acknowledgeDigest();
    } finally {
      setAckingDigest(false);
    }
  };

  const handleHireSpecialist = () => {
    openDirectCeo({
      contextLabel: "Expand team",
      initialText: "Hire a new autonomous specialist to cover: ",
      createGoal: true,
    });
  };

  const openCommandPalette = () => {
    window.dispatchEvent(new Event("sourdough:open-palette"));
  };

  const floorPositions = useMemo(
    () => computeFloorPositions(filteredViewports),
    [filteredViewports],
  );
  const floorHeight = useMemo(() => {
    let maxY = 405;
    for (const pos of floorPositions.values()) {
      if (pos.y > maxY) maxY = pos.y;
    }
    return Math.max(520, maxY + 115);
  }, [floorPositions]);

  // Employee-to-employee links only for Spatial Floor (Board strictly excluded!)
  const employeeEdges = useMemo(
    () =>
      connectionGraph.edges.filter(
        (e) =>
          e.from !== "board" &&
          e.to !== "board" &&
          floorPositions.has(e.from) &&
          floorPositions.has(e.to),
      ),
    [connectionGraph.edges, floorPositions],
  );

  const isSoloDayOne = allViewports.length === 1 && selectedAgentId === null && viewMode === "grid";

  return (
    <div className="sd-fleet-shell">
      <div className="sd-fleet-scroll">
        <section className="sd-fleet-inner" aria-label="Living organization">
          {/* Compact Z=0 Header Ribbon */}
          <header className="sd-fleet-head">
            <div className="sd-fleet-head-left">
              <h1 className="sd-fleet-title">{companyName}</h1>
              <div className="sd-fleet-vitals sd-tabular">
                <span>
                  {allViewports.length} desk{allViewports.length === 1 ? "" : "s"}
                </span>
                <span className="sd-dot-sep" aria-hidden="true">·</span>
                <span>{runningCount} active</span>
                {totalTokens > 0 && (
                  <>
                    <span className="sd-dot-sep" aria-hidden="true">·</span>
                    <span className="sd-mono">{formatCompactTokens(totalTokens)} tok</span>
                  </>
                )}
                {totalApiCostMinor > 0 && (
                  <>
                    <span className="sd-dot-sep" aria-hidden="true">·</span>
                    <span className="sd-mono">
                      {formatMinorAmount(totalApiCostMinor, "USD", apiExponent)}
                    </span>
                  </>
                )}
                {showAckButton && (
                  <button
                    type="button"
                    className="sd-z-chip-btn"
                    disabled={ackingDigest}
                    onClick={() => void handleAcknowledge()}
                  >
                    Acknowledge
                  </button>
                )}
              </div>
            </div>

            <div className="sd-fleet-head-right">
              {/* Carved -Z Recessed Track + Raised +Z Thumb */}
              <div className="sd-seg-track" role="tablist" aria-label="Fleet layout mode">
                <button
                  type="button"
                  role="tab"
                  aria-selected={viewMode === "grid"}
                  className="sd-seg-thumb"
                  data-active={viewMode === "grid" ? "true" : "false"}
                  onClick={() => {
                    setViewMode("grid");
                    setSelectedAgentId(null);
                  }}
                >
                  Grid
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={viewMode === "floor"}
                  className="sd-seg-thumb"
                  data-active={viewMode === "floor" ? "true" : "false"}
                  onClick={() => {
                    setViewMode("floor");
                    setSelectedAgentId(null);
                  }}
                >
                  Floor
                </button>
              </div>

              <button
                type="button"
                className="sd-z-chip-btn"
                onClick={() => openCharterAuthority()}
              >
                Charter &amp; Boundaries
              </button>

              <button
                type="button"
                className="sd-z-chip-btn"
                onClick={handleHireSpecialist}
              >
                + Hire
              </button>
            </div>
          </header>

          {/* Main Stage: Semi-Detail OR Day-1 Solo Sanctuary OR Pure Employee Bento Grid OR Organic Spatial Floor */}
          {selectedAgentId ? (
            <SemiDetailDock
              viewports={allViewports}
              selectedId={selectedAgentId}
              onSelect={setSelectedAgentId}
              onOpenDesk={(id) => openEmployeeDesk(id)}
              onOpenBoardSignOff={() => setWorkspace("briefings")}
            />
          ) : isSoloDayOne ? (
            <div className="sd-solo-sanctuary">
              {allViewports.map((vp) => (
                <article
                  key={vp.agentId}
                  className="sd-desk-card sd-desk-card-solo"
                  onClick={() => setSelectedAgentId(vp.agentId)}
                >
                  <div className="sd-desk-head">
                    <AgentGlyph
                      agentId={vp.agentId}
                      agents={data.agents}
                      state={vp.summary.avatarState}
                      size={44}
                      showOrbit={Boolean(vp.runningShift)}
                    />
                    <div className="sd-desk-id">
                      <span className="sd-desk-name">{vp.name}</span>
                      <span className="sd-desk-role">{vp.role}</span>
                    </div>
                    <div className="sd-desk-status">
                      {vp.escalatedToBoard ? (
                        <span className="sd-signal-pip" aria-hidden="true" />
                      ) : (
                        <span className="sd-mono-dot" data-active={vp.isActive ? "true" : "false"} aria-hidden="true" />
                      )}
                      <span className="sd-mono sd-tabular">{vp.statusBadge}</span>
                    </div>
                  </div>

                  <div className="sd-desk-task">{vp.taskPhrase}</div>
                  <DeskMiniVisual viewport={vp} wide />

                  <div className="sd-desk-foot">
                    <span className="sd-mono sd-desk-foot-meta">
                      {vp.modelCompact} · {vp.tokensLabel}
                    </span>
                    <ShiftRhythmStrip buckets={vp.shiftRhythm} />
                  </div>

                  <div className="sd-solo-actions" onClick={(e) => e.stopPropagation()}>
                    <button
                      type="button"
                      className="sd-z-btn sd-z-btn-primary"
                      onClick={() => openEmployeeDesk(vp.agentId)}
                    >
                      Open Desk ↗
                    </button>
                    <button
                      type="button"
                      className="sd-z-btn"
                      onClick={handleHireSpecialist}
                    >
                      + Hire first specialist
                    </button>
                  </div>
                </article>
              ))}
            </div>
          ) : viewMode === "grid" ? (
            <div className="sd-fleet-grid">
              {filteredViewports.map((vp, idx) => {
                const span = bentoSpanFor(idx, filteredViewports.length);
                const wide = span >= 3;
                return (
                  <button
                    key={vp.agentId}
                    type="button"
                    className="sd-desk-card"
                    data-agent-id={vp.agentId}
                    data-span={span}
                    data-active={vp.isActive ? "true" : "false"}
                    aria-label={`${vp.name} — ${vp.role}`}
                    onClick={() => setSelectedAgentId(vp.agentId)}
                  >
                    <div className="sd-desk-head">
                      <AgentGlyph
                        agentId={vp.agentId}
                        agents={data.agents}
                        state={vp.summary.avatarState}
                        size={36}
                        showOrbit={Boolean(vp.runningShift)}
                      />
                      <div className="sd-desk-id">
                        <span className="sd-desk-name">{vp.name}</span>
                        <span className="sd-desk-role">{vp.role}</span>
                      </div>
                      <div className="sd-desk-status">
                        {vp.escalatedToBoard ? (
                          <span className="sd-signal-pip" aria-hidden="true" />
                        ) : (
                          <span
                            className="sd-mono-dot"
                            data-active={vp.isActive ? "true" : "false"}
                            aria-hidden="true"
                          />
                        )}
                        <span className="sd-mono sd-tabular">{vp.statusBadge}</span>
                      </div>
                    </div>

                    <div className="sd-desk-task">{vp.taskPhrase}</div>

                    <DeskMiniVisual viewport={vp} wide={wide} />

                    <div className="sd-desk-foot">
                      <span className="sd-mono sd-desk-foot-meta">
                        {vp.modelCompact} · {vp.tokensLabel}
                      </span>
                      <ShiftRhythmStrip buckets={vp.shiftRhythm} />
                    </div>
                  </button>
                );
              })}

              {filteredViewports.length === 0 && (
                <div className="sd-fleet-empty">
                  <span>No employee desks match this filter.</span>
                  <button
                    type="button"
                    className="sd-z-chip-btn"
                    onClick={() => setFilter("all")}
                  >
                    Show all desks
                  </button>
                </div>
              )}
            </div>
          ) : (
            /* Pure Employee Organic Spatial Floor (Zero dot-grid, Zero fake Board box) */
            <div
              className="sd-floor-canvas"
              aria-label="Spatial organization floor"
              style={{ minBlockSize: floorHeight }}
            >
              <svg
                className="sd-floor-links"
                viewBox={`0 0 1000 ${floorHeight}`}
                preserveAspectRatio="none"
                aria-hidden="true"
              >
                {employeeEdges.map((edge) => {
                  const p1 = floorPositions.get(edge.from);
                  const p2 = floorPositions.get(edge.to);
                  if (!p1 || !p2) return null;
                  const dy = p2.y - p1.y;
                  const c1x = p1.x;
                  const c1y = p1.y + dy * 0.48;
                  const c2x = p2.x;
                  const c2y = p2.y - dy * 0.48;
                  return (
                    <path
                      key={edge.id}
                      d={`M ${p1.x} ${p1.y} C ${c1x} ${c1y}, ${c2x} ${c2y}, ${p2.x} ${p2.y}`}
                      className="sd-floor-curve"
                      data-active={edge.active ? "true" : "false"}
                    />
                  );
                })}
              </svg>

              {filteredViewports.map((vp) => {
                const pos = floorPositions.get(vp.agentId) ?? { x: 500, y: 260 };
                return (
                  <button
                    key={vp.agentId}
                    type="button"
                    className="sd-floor-desk"
                    data-agent-id={vp.agentId}
                    aria-label={`${vp.name} — ${vp.role}`}
                    style={{
                      left: `${(pos.x / 1000) * 100}%`,
                      top: `${(pos.y / floorHeight) * 100}%`,
                    }}
                    onClick={() => setSelectedAgentId(vp.agentId)}
                    onDoubleClick={() => openEmployeeDesk(vp.agentId)}
                  >
                    <div className="sd-floor-avatar-perch">
                      <AgentGlyph
                        agentId={vp.agentId}
                        agents={data.agents}
                        state={vp.summary.avatarState}
                        size={42}
                        showOrbit={Boolean(vp.runningShift)}
                      />
                    </div>
                    <div className="sd-floor-desk-head">
                      <span className="sd-desk-name">{vp.name}</span>
                      <span className="sd-floor-status sd-mono sd-tabular">
                        {vp.escalatedToBoard && <span className="sd-signal-pip" aria-hidden="true" />}
                        {vp.statusBadge}
                      </span>
                    </div>
                    <div className="sd-floor-desk-role">{vp.role}</div>
                    <div className="sd-floor-desk-task">{vp.taskPhrase}</div>
                    <div className="sd-floor-desk-foot">
                      <span className="sd-mono">{vp.modelCompact}</span>
                      <ShiftRhythmStrip buckets={vp.shiftRhythm.slice(-10)} />
                    </div>
                  </button>
                );
              })}
            </div>
          )}

          {retiredAgents.length > 0 && !selectedAgentId && (
            <div className="sd-retired-row">
              <DisclosureRow label={`Retired employees (${retiredAgents.length})`}>
                <div className="sd-org-chip-grid">
                  {retiredAgents.map((agent) => (
                    <button
                      key={agent.agent_id}
                      type="button"
                      className="sd-org-chip"
                      onClick={() => openEmployeeDesk(agent.agent_id)}
                    >
                      <span className="sd-label">{agentDisplayName(agent)}</span>
                      <span className="sd-muted-small">{agentRoleLabel(agent)} · Retired</span>
                    </button>
                  ))}
                </div>
              </DisclosureRow>
            </div>
          )}
        </section>
      </div>

      {/* Bottom Filter Strip + Executive CommandDock */}
      <footer className="sd-fleet-footer">
        <div className="sd-fleet-footer-inner">
          {!selectedAgentId && allViewports.length > 1 && (
            <div className="sd-fleet-filter-row">
              <div className="sd-seg-track" role="tablist" aria-label="Filter employee desks">
                {(
                  [
                    { id: "all", label: `All (${allViewports.length})` },
                    { id: "active", label: `Active (${runningCount})` },
                    ...(signOffCount > 0 ? [{ id: "signoff", label: `Sign-off (${signOffCount})` }] : []),
                    { id: "standby", label: "Standby" },
                  ] as Array<{ id: FleetFilter; label: string }>
                ).map((tab) => (
                  <button
                    key={tab.id}
                    type="button"
                    role="tab"
                    aria-selected={filter === tab.id}
                    className="sd-seg-thumb"
                    data-active={filter === tab.id ? "true" : "false"}
                    onClick={() => setFilter(tab.id)}
                  >
                    {tab.label}
                  </button>
                ))}
              </div>
              <span className="sd-fleet-hint">Click any desk for Semi-Detail · ⌘K palette</span>
            </div>
          )}
          <CommandDock onOpenPalette={openCommandPalette} />
        </div>
      </footer>
    </div>
  );
}
