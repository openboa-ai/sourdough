import { Button, DisclosureRow, Tabs } from "@openboa/yogurt";
import { type CSSProperties, useMemo, useState } from "react";
import type { AgentItem } from "../../api/types";
import { useClockTick } from "../../state/browserSync";
import { useCompany } from "../../state/companyStore";
import {
  activeAgentsOnly,
  agentDisplayName,
  agentRoleLabel,
  formatCompactTokens,
  formatMinorAmount,
} from "../../state/format";
import { type AgentConnectionEdge, deriveAgentConnections } from "../../state/graph";
import { AgentGlyph } from "../../ui/AgentGlyph";
import { DeskMiniVisual, ShiftRhythmStrip } from "./DeskMiniVisual";
import { type AgentDeskViewport, buildAgentDeskViewport } from "./deskViewportModel";
import { ExecutiveCommandBar } from "./ExecutiveCommandBar";
import styles from "./LivingFleetWorkspace.module.css";
import { SemiDetailDock } from "./SemiDetailDock";

type FleetViewMode = "grid" | "floor";
type FleetFilter = "all" | "active" | "signoff" | "standby";

function isFleetViewMode(value: string): value is FleetViewMode {
  return value === "grid" || value === "floor";
}

function isFleetFilter(value: string): value is FleetFilter {
  return value === "all" || value === "active" || value === "signoff" || value === "standby";
}

function cssVars(vars: Record<`--${string}`, string>): CSSProperties {
  return Object.assign({}, vars);
}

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
  const first = viewports[0];
  if (!first) return map;
  if (viewports.length === 1) {
    map.set(first.agentId, { x: 500, y: 260 });
    return map;
  }
  const second = viewports[1];
  if (viewports.length === 2 && second) {
    map.set(first.agentId, { x: 320, y: 255 });
    map.set(second.agentId, { x: 680, y: 255 });
    return map;
  }

  map.set(first.agentId, { x: 500, y: 126 });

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

function DeskCardHeader({
  vp,
  agents,
  avatarSize,
}: {
  vp: AgentDeskViewport;
  agents: readonly AgentItem[];
  avatarSize: number;
}) {
  return (
    <div className="sd-desk-head">
      <AgentGlyph
        agentId={vp.agentId}
        agents={agents}
        state={vp.summary.avatarState}
        size={avatarSize}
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
  );
}

function SoloDeskSanctuary({
  viewports,
  agents,
  onSelectAgent,
  onOpenDesk,
  onHireSpecialist,
}: {
  viewports: readonly AgentDeskViewport[];
  agents: readonly AgentItem[];
  onSelectAgent: (agentId: string) => void;
  onOpenDesk: (agentId: string) => void;
  onHireSpecialist: () => void;
}) {
  return (
    <div className="sd-solo-sanctuary">
      {viewports.map((vp) => (
        <article key={vp.agentId} className="sd-desk-card sd-desk-card-solo">
          <Button
            emphasis="quiet"
            className={styles.soloTrigger}
            aria-label={`${vp.name} — ${vp.role}`}
            onClick={() => onSelectAgent(vp.agentId)}
          >
            <DeskCardHeader vp={vp} agents={agents} avatarSize={44} />
            <div className="sd-desk-task">{vp.taskPhrase}</div>
            <DeskMiniVisual viewport={vp} wide />
            <div className="sd-desk-foot">
              <span className="sd-mono sd-desk-foot-meta">
                {vp.modelCompact} · {vp.tokensLabel}
              </span>
              <ShiftRhythmStrip buckets={vp.shiftRhythm} />
            </div>
          </Button>

          <div className="sd-solo-actions">
            <Button size="compact" emphasis="filled" onClick={() => onOpenDesk(vp.agentId)}>
              Open Desk ↗
            </Button>
            <Button size="compact" emphasis="soft" onClick={onHireSpecialist}>
              + Hire first specialist
            </Button>
          </div>
        </article>
      ))}
    </div>
  );
}

function FleetGridView({
  viewports,
  agents,
  onSelectAgent,
  onResetFilter,
}: {
  viewports: readonly AgentDeskViewport[];
  agents: readonly AgentItem[];
  onSelectAgent: (agentId: string) => void;
  onResetFilter: () => void;
}) {
  return (
    <div className="sd-fleet-grid">
      {viewports.map((vp, idx) => {
        const span = bentoSpanFor(idx, viewports.length);
        const wide = span >= 3;
        return (
          <Button
            key={vp.agentId}
            emphasis="quiet"
            className={`sd-desk-card ${styles.cardButton}`}
            data-agent-id={vp.agentId}
            data-span={span}
            data-active={vp.isActive ? "true" : "false"}
            aria-label={`${vp.name} — ${vp.role}`}
            onClick={() => onSelectAgent(vp.agentId)}
          >
            <DeskCardHeader vp={vp} agents={agents} avatarSize={36} />
            <div className="sd-desk-task">{vp.taskPhrase}</div>
            <DeskMiniVisual viewport={vp} wide={wide} />
            <div className="sd-desk-foot">
              <span className="sd-mono sd-desk-foot-meta">
                {vp.modelCompact} · {vp.tokensLabel}
              </span>
              <ShiftRhythmStrip buckets={vp.shiftRhythm} />
            </div>
          </Button>
        );
      })}

      {viewports.length === 0 && (
        <div className="sd-fleet-empty">
          <span>No employee desks match this filter.</span>
          <Button size="compact" emphasis="soft" onClick={onResetFilter}>
            Show all desks
          </Button>
        </div>
      )}
    </div>
  );
}

function FloorCanvasView({
  viewports,
  agents,
  floorPositions,
  floorHeight,
  employeeEdges,
  onSelectAgent,
  onOpenDesk,
}: {
  viewports: readonly AgentDeskViewport[];
  agents: readonly AgentItem[];
  floorPositions: ReadonlyMap<string, { x: number; y: number }>;
  floorHeight: number;
  employeeEdges: readonly AgentConnectionEdge[];
  onSelectAgent: (agentId: string) => void;
  onOpenDesk: (agentId: string) => void;
}) {
  return (
    <section
      className={`sd-floor-canvas ${styles.floorCanvas}`}
      aria-label="Spatial organization floor"
      style={cssVars({ "--sd-floor-height": `${floorHeight}px` })}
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

      {viewports.map((vp) => {
        const pos = floorPositions.get(vp.agentId) ?? { x: 500, y: 260 };
        return (
          <Button
            key={vp.agentId}
            emphasis="quiet"
            className={`sd-floor-desk ${styles.floorNode}`}
            data-agent-id={vp.agentId}
            aria-label={`${vp.name} — ${vp.role}`}
            style={cssVars({
              "--sd-node-x": `${(pos.x / 1000) * 100}%`,
              "--sd-node-y": `${(pos.y / floorHeight) * 100}%`,
            })}
            onClick={() => onSelectAgent(vp.agentId)}
            onDoubleClick={() => onOpenDesk(vp.agentId)}
          >
            <div className="sd-floor-avatar-perch">
              <AgentGlyph
                agentId={vp.agentId}
                agents={agents}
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
          </Button>
        );
      })}
    </section>
  );
}

function FleetHeaderBar({
  companyName,
  deskCount,
  runningCount,
  totalTokens,
  totalApiCostMinor,
  apiExponent,
  showAckButton,
  ackingDigest,
  viewMode,
  onAcknowledge,
  onChangeMode,
  onOpenCharter,
  onHireSpecialist,
}: {
  companyName: string;
  deskCount: number;
  runningCount: number;
  totalTokens: number;
  totalApiCostMinor: number;
  apiExponent: number;
  showAckButton: boolean;
  ackingDigest: boolean;
  viewMode: FleetViewMode;
  onAcknowledge: () => void;
  onChangeMode: (nextMode: FleetViewMode) => void;
  onOpenCharter: () => void;
  onHireSpecialist: () => void;
}) {
  return (
    <header className="sd-fleet-head">
      <div className="sd-fleet-head-left">
        <h1 className="sd-fleet-title">{companyName}</h1>
        <div className="sd-fleet-vitals sd-tabular">
          <span>
            {deskCount} desk{deskCount === 1 ? "" : "s"}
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
            <Button size="compact" emphasis="soft" disabled={ackingDigest} onClick={onAcknowledge}>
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
            if (isFleetViewMode(next)) onChangeMode(next);
          }}
          items={[
            { id: "grid", label: "Grid" },
            { id: "floor", label: "Floor" },
          ]}
        />

        <Button size="compact" emphasis="soft" onClick={onOpenCharter}>
          Charter &amp; Boundaries
        </Button>

        <Button size="compact" emphasis="soft" onClick={onHireSpecialist}>
          + Hire
        </Button>
      </div>
    </header>
  );
}

function hasAckableDigest(
  digest: { shifts_completed?: number; work_completed?: number; commits_count?: number } | null,
  digestAcknowledged: boolean,
): boolean {
  if (digestAcknowledged || !digest) return false;
  return (
    (digest.shifts_completed ?? 0) > 0 ||
    (digest.work_completed ?? 0) > 0 ||
    (digest.commits_count ?? 0) > 0
  );
}

function RetiredEmployeesSection({
  retiredAgents,
  onOpenDesk,
}: {
  retiredAgents: readonly AgentItem[];
  onOpenDesk: (agentId: string) => void;
}) {
  if (retiredAgents.length === 0) return null;

  return (
    <div className="sd-retired-row">
      <DisclosureRow label={`Retired employees (${retiredAgents.length})`}>
        <div className="sd-org-chip-grid">
          {retiredAgents.map((agent) => (
            <Button
              key={agent.agent_id}
              size="compact"
              emphasis="soft"
              className="sd-org-chip"
              onClick={() => onOpenDesk(agent.agent_id)}
            >
              <span className="sd-label">{agentDisplayName(agent)}</span>
              <span className="sd-muted-small">{agentRoleLabel(agent)} · Retired</span>
            </Button>
          ))}
        </div>
      </DisclosureRow>
    </div>
  );
}

function FleetFooterBar({
  showFilterRow,
  filter,
  totalCount,
  runningCount,
  signOffCount,
  onChangeFilter,
  onOpenPalette,
}: {
  showFilterRow: boolean;
  filter: FleetFilter;
  totalCount: number;
  runningCount: number;
  signOffCount: number;
  onChangeFilter: (next: FleetFilter) => void;
  onOpenPalette: () => void;
}) {
  return (
    <footer className="sd-fleet-footer">
      <div className="sd-fleet-footer-inner">
        {showFilterRow && (
          <div className="sd-fleet-filter-row">
            <Tabs
              label="Filter employee desks"
              presentation="pill"
              value={filter}
              onValueChange={(next) => {
                if (isFleetFilter(next)) onChangeFilter(next);
              }}
              items={[
                { id: "all", label: "All", count: totalCount },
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
        <ExecutiveCommandBar onOpenPalette={onOpenPalette} />
      </div>
    </footer>
  );
}

function FleetMainStage({
  selectedAgentId,
  isSoloDayOne,
  viewMode,
  allViewports,
  filteredViewports,
  agents,
  floorPositions,
  floorHeight,
  employeeEdges,
  onSelectAgent,
  onOpenDesk,
  onOpenBoardSignOff,
  onHireSpecialist,
  onResetFilter,
}: {
  selectedAgentId: string | null;
  isSoloDayOne: boolean;
  viewMode: FleetViewMode;
  allViewports: readonly AgentDeskViewport[];
  filteredViewports: readonly AgentDeskViewport[];
  agents: readonly AgentItem[];
  floorPositions: ReadonlyMap<string, { x: number; y: number }>;
  floorHeight: number;
  employeeEdges: readonly AgentConnectionEdge[];
  onSelectAgent: (agentId: string | null) => void;
  onOpenDesk: (agentId: string) => void;
  onOpenBoardSignOff: () => void;
  onHireSpecialist: () => void;
  onResetFilter: () => void;
}) {
  if (selectedAgentId) {
    return (
      <SemiDetailDock
        viewports={allViewports}
        selectedId={selectedAgentId}
        onSelect={onSelectAgent}
        onOpenDesk={onOpenDesk}
        onOpenBoardSignOff={onOpenBoardSignOff}
      />
    );
  }
  if (isSoloDayOne) {
    return (
      <SoloDeskSanctuary
        viewports={allViewports}
        agents={agents}
        onSelectAgent={onSelectAgent}
        onOpenDesk={onOpenDesk}
        onHireSpecialist={onHireSpecialist}
      />
    );
  }
  if (viewMode === "grid") {
    return (
      <FleetGridView
        viewports={filteredViewports}
        agents={agents}
        onSelectAgent={onSelectAgent}
        onResetFilter={onResetFilter}
      />
    );
  }
  return (
    <FloorCanvasView
      viewports={filteredViewports}
      agents={agents}
      floorPositions={floorPositions}
      floorHeight={floorHeight}
      employeeEdges={employeeEdges}
      onSelectAgent={onSelectAgent}
      onOpenDesk={onOpenDesk}
    />
  );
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

  const [modeState, setModeState] = useState<{
    source: FleetViewMode;
    current: FleetViewMode;
  }>({ source: initialMode, current: initialMode });
  const viewMode = modeState.source === initialMode ? modeState.current : initialMode;

  const [filter, setFilter] = useState<FleetFilter>("all");
  const [selectedAgentId, setSelectedAgentId] = useState<string | null>(null);
  const [ackingDigest, setAckingDigest] = useState(false);
  const nowMs = useClockTick(5000);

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
  const showAckButton = hasAckableDigest(data.digest, digestAcknowledged);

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

  const handleModeChange = (nextMode: FleetViewMode) => {
    setModeState({ source: initialMode, current: nextMode });
    setSelectedAgentId(null);
    if (activeRoute.kind === "company") {
      replaceRoute({ ...activeRoute, mode: nextMode });
    }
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
          <FleetHeaderBar
            companyName={companyName}
            deskCount={allViewports.length}
            runningCount={runningCount}
            totalTokens={totalTokens}
            totalApiCostMinor={totalApiCostMinor}
            apiExponent={apiExponent}
            showAckButton={showAckButton}
            ackingDigest={ackingDigest}
            viewMode={viewMode}
            onAcknowledge={() => void handleAcknowledge()}
            onChangeMode={handleModeChange}
            onOpenCharter={() => openCharterAuthority()}
            onHireSpecialist={handleHireSpecialist}
          />

          <FleetMainStage
            selectedAgentId={selectedAgentId}
            isSoloDayOne={isSoloDayOne}
            viewMode={viewMode}
            allViewports={allViewports}
            filteredViewports={filteredViewports}
            agents={data.agents}
            floorPositions={floorPositions}
            floorHeight={floorHeight}
            employeeEdges={employeeEdges}
            onSelectAgent={setSelectedAgentId}
            onOpenDesk={(id) => openEmployeeDesk(id)}
            onOpenBoardSignOff={() => setWorkspace("decisions")}
            onHireSpecialist={handleHireSpecialist}
            onResetFilter={() => setFilter("all")}
          />

          {!selectedAgentId && (
            <RetiredEmployeesSection
              retiredAgents={retiredAgents}
              onOpenDesk={(id) => openEmployeeDesk(id)}
            />
          )}
        </section>
      </div>

      <FleetFooterBar
        showFilterRow={!selectedAgentId && allViewports.length > 1}
        filter={filter}
        totalCount={allViewports.length}
        runningCount={runningCount}
        signOffCount={signOffCount}
        onChangeFilter={setFilter}
        onOpenPalette={openCommandPalette}
      />
    </div>
  );
}
