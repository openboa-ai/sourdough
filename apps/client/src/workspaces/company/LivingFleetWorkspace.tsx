import { Button, DisclosureRow, Tabs } from "@openboa/yogurt";
import { type KeyboardEvent, useEffect, useMemo, useState } from "react";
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
import { DeskMiniVisual, ShiftRhythmStrip } from "./DeskMiniVisual";
import { type AgentDeskViewport, buildAgentDeskViewport } from "./deskViewportModel";
import { ExecutiveCommandBar } from "./ExecutiveCommandBar";
import { SemiDetailDock } from "./SemiDetailDock";

type FleetViewMode = "grid" | "floor";
type FleetFilter = "all" | "active" | "signoff" | "standby";

export function bentoSpanFor(index: number, count: number): 2 | 3 | 6 {
  if (count <= 1) return 6;
  if (count === 2) return 3;
  if (count === 3) return 2;
  if (count === 4) return 3;
  if (count === 5) return index < 2 ? 3 : 2;
  if (count === 6) return 2;
  return index < 2 ? 3 : 2;
}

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
    const arcDip = inRow >= 3 && (col === 0 || col === inRow - 1) ? -18 : 16;
    const x = Math.round(startX + col * xStep);
    const y = Math.round(350 + row * 155 + arcDip);
    map.set(vp.agentId, { x, y });
  });
  return map;
}

function handleCardActivateKey(e: KeyboardEvent<HTMLElement>, onActivate: () => void) {
  if (e.target !== e.currentTarget) return;
  if (e.key === "Enter" || e.key === " ") {
    e.preventDefault();
    onActivate();
  }
}

export function LivingFleetWorkspace({ initialMode = "grid" }: { initialMode?: FleetViewMode }) {
  const {
    data,
    activeRoute,
    digestAcknowledged,
    acknowledgeDigest,
    openEmployeeDesk,
    openDirectCeo,
    openCharterAuthority,
    replaceRoute,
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
      orderedAgents.map((agent) => buildAgentDeskViewport({ agent, data, connectionGraph, nowMs })),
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
    (data.usageSummary?.total_input_tokens ?? 0) + (data.usageSummary?.total_output_tokens ?? 0);
  const totalApiCostMinor = data.usageSummary?.total_api_cost_minor ?? 0;
  const apiExponent = data.usageRecords.find((u) => u.minor_exponent != null)?.minor_exponent ?? 6;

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
          <header className="sd-fleet-head">
            <div className="sd-fleet-head-left">
              <h1 className="sd-fleet-title">{companyName}</h1>
              <div className="sd-fleet-vitals sd-tabular">
                <span>
                  {allViewports.length} desk{allViewports.length === 1 ? "" : "s"}
                </span>
                <span className="sd-dot-sep" aria-hidden="true">
                  ·
                </span>
                <span>{runningCount} active</span>
                {totalTokens > 0 && (
                  <>
                    <span className="sd-dot-sep" aria-hidden="true">
                      ·
                    </span>
                    <span className="sd-mono">{formatCompactTokens(totalTokens)} tok</span>
                  </>
                )}
                {totalApiCostMinor > 0 && (
                  <>
                    <span className="sd-dot-sep" aria-hidden="true">
                      ·
                    </span>
                    <span className="sd-mono">
                      {formatMinorAmount(totalApiCostMinor, "USD", apiExponent)}
                    </span>
                  </>
                )}
                {showAckButton && (
                  <Button
                    size="compact"
                    emphasis="soft"
                    disabled={ackingDigest}
                    onClick={() => void handleAcknowledge()}
                  >
                    Acknowledge
                  </Button>
                )}
              </div>
            </div>

            <div className="sd-fleet-head-right">
              <Tabs
                label="Fleet layout mode"
                presentation="pill"
                value={viewMode}
                onValueChange={(next) => {
                  const nextMode = next as FleetViewMode;
                  setViewMode(nextMode);
                  setSelectedAgentId(null);
                  if (activeRoute.kind === "company") {
                    replaceRoute({ ...activeRoute, mode: nextMode });
                  }
                }}
                items={[
                  { id: "grid", label: "Grid" },
                  { id: "floor", label: "Floor" },
                ]}
              />

              <Button size="compact" emphasis="soft" onClick={() => openCharterAuthority()}>
                Charter &amp; Boundaries
              </Button>

              <Button size="compact" emphasis="soft" onClick={handleHireSpecialist}>
                + Hire
              </Button>
            </div>
          </header>

          {selectedAgentId ? (
            <SemiDetailDock
              viewports={allViewports}
              selectedId={selectedAgentId}
              onSelect={setSelectedAgentId}
              onOpenDesk={(id) => openEmployeeDesk(id)}
              onOpenBoardSignOff={() => setWorkspace("decisions")}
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
                  <DeskMiniVisual viewport={vp} wide />

                  <div className="sd-desk-foot">
                    <span className="sd-mono sd-desk-foot-meta">
                      {vp.modelCompact} · {vp.tokensLabel}
                    </span>
                    <ShiftRhythmStrip buckets={vp.shiftRhythm} />
                  </div>

                  <div className="sd-solo-actions">
                    <Button
                      size="compact"
                      emphasis="filled"
                      onClick={(e) => {
                        e.stopPropagation();
                        openEmployeeDesk(vp.agentId);
                      }}
                    >
                      Open Desk ↗
                    </Button>
                    <Button
                      size="compact"
                      emphasis="soft"
                      onClick={(e) => {
                        e.stopPropagation();
                        handleHireSpecialist();
                      }}
                    >
                      + Hire first specialist
                    </Button>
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
                  <div
                    key={vp.agentId}
                    role="button"
                    tabIndex={0}
                    className="sd-desk-card"
                    data-agent-id={vp.agentId}
                    data-span={span}
                    data-active={vp.isActive ? "true" : "false"}
                    aria-label={`${vp.name} — ${vp.role}`}
                    onClick={() => setSelectedAgentId(vp.agentId)}
                    onKeyDown={(e) =>
                      handleCardActivateKey(e, () => setSelectedAgentId(vp.agentId))
                    }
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
                  </div>
                );
              })}

              {filteredViewports.length === 0 && (
                <div className="sd-fleet-empty">
                  <span>No employee desks match this filter.</span>
                  <Button size="compact" emphasis="soft" onClick={() => setFilter("all")}>
                    Show all desks
                  </Button>
                </div>
              )}
            </div>
          ) : (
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
                  <div
                    key={vp.agentId}
                    role="button"
                    tabIndex={0}
                    className="sd-floor-desk"
                    data-agent-id={vp.agentId}
                    aria-label={`${vp.name} — ${vp.role}`}
                    style={{
                      left: `${(pos.x / 1000) * 100}%`,
                      top: `${(pos.y / floorHeight) * 100}%`,
                    }}
                    onClick={() => setSelectedAgentId(vp.agentId)}
                    onDoubleClick={() => openEmployeeDesk(vp.agentId)}
                    onKeyDown={(e) =>
                      handleCardActivateKey(e, () => setSelectedAgentId(vp.agentId))
                    }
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
                        {vp.escalatedToBoard && (
                          <span className="sd-signal-pip" aria-hidden="true" />
                        )}
                        {vp.statusBadge}
                      </span>
                    </div>
                    <div className="sd-floor-desk-role">{vp.role}</div>
                    <div className="sd-floor-desk-task">{vp.taskPhrase}</div>
                    <div className="sd-floor-desk-foot">
                      <span className="sd-mono">{vp.modelCompact}</span>
                      <ShiftRhythmStrip buckets={vp.shiftRhythm.slice(-10)} />
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          {retiredAgents.length > 0 && !selectedAgentId && (
            <div className="sd-retired-row">
              <DisclosureRow label={`Retired employees (${retiredAgents.length})`}>
                <div className="sd-org-chip-grid">
                  {retiredAgents.map((agent) => (
                    <Button
                      key={agent.agent_id}
                      size="compact"
                      emphasis="soft"
                      className="sd-org-chip"
                      onClick={() => openEmployeeDesk(agent.agent_id)}
                    >
                      <span className="sd-label">{agentDisplayName(agent)}</span>
                      <span className="sd-muted-small">{agentRoleLabel(agent)} · Retired</span>
                    </Button>
                  ))}
                </div>
              </DisclosureRow>
            </div>
          )}
        </section>
      </div>

      <footer className="sd-fleet-footer">
        <div className="sd-fleet-footer-inner">
          {!selectedAgentId && allViewports.length > 1 && (
            <div className="sd-fleet-filter-row">
              <Tabs
                label="Filter employee desks"
                presentation="pill"
                value={filter}
                onValueChange={(next) => setFilter(next as FleetFilter)}
                items={[
                  { id: "all", label: "All", count: allViewports.length },
                  { id: "active", label: "Active", count: runningCount },
                  ...(signOffCount > 0
                    ? [{ id: "signoff", label: "Sign-off", count: signOffCount }]
                    : []),
                  { id: "standby", label: "Standby" },
                ]}
              />
              <span className="sd-fleet-hint">Click any desk for Semi-Detail · ⌘K palette</span>
            </div>
          )}
          <ExecutiveCommandBar onOpenPalette={openCommandPalette} />
        </div>
      </footer>
    </div>
  );
}
