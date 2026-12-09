import { Button, List, ListRow, Status } from "@openboa/yogurt";
import { ActivityIsland } from "@openboa/yogurt/agent-kit";
import { useMemo, useState } from "react";
import type {
  AgentItem,
  AuditEntryItem,
  JsonObject,
  ShiftItem,
  SsePulseEvent,
  WorkItem,
} from "../../api/types";
import { useClockTick } from "../../state/browserSync";
import { useCompany } from "../../state/companyStore";
import {
  formatNsTime,
  formatRelativeNs,
  humanActorName,
  normalizeAgentId,
} from "../../state/format";
import { deriveAvatarStateForAgent } from "../../state/graph";
import type { CompanyDataState } from "../../state/snapshotStore";
import { AgentGlyph } from "../../ui/AgentGlyph";

type PulseTone = "success" | "brand" | "warning" | "danger" | "neutral";

interface UnifiedPulseItem {
  id: string;
  source: "live" | "shift" | "audit";
  title: string;
  actor: string;
  tone: PulseTone;
  tsNs: number;
  shiftId?: string;
  workId?: string;
  agentId?: string;
}

const STATIC_TOPIC_LABELS: Readonly<Record<string, string>> = {
  "shift.started": "Started autonomous cycle",
  "shift.finished": "Completed autonomous cycle",
  "company.published": "Published changes to main",
  "ledger.posted": "Posted ledger entry",
  "company.paused": "Company paused",
  "company.resumed": "Company resumed",
};

const TITLED_TOPIC_TEMPLATES: Readonly<Record<string, readonly [string, string]>> = {
  "work.created": ["Created work", "Created work item"],
  "work.review_requested": ["Requested review", "Requested review"],
  "work.input_requested": ["Needs input", "Requested input"],
  "work.completed": ["Completed", "Completed work item"],
};

function formatTMinus(targetNs: number | null | undefined, nowMs: number): string | null {
  if (!targetNs) return null;
  const diffSec = Math.floor(targetNs / 1e9 - nowMs / 1000);
  if (diffSec <= 0) return "WAKE DUE";
  if (diffSec >= 86_400) return `NEXT ${formatNsTime(targetNs)}`;
  const h = Math.floor(diffSec / 3600);
  const m = Math.floor((diffSec % 3600) / 60);
  const s = diffSec % 60;
  const pad = (n: number) => String(n).padStart(2, "0");
  return h > 0 ? `T−${pad(h)}:${pad(m)}:${pad(s)}` : `T−${pad(m)}:${pad(s)}`;
}

function humanizeTopic(topic: string, payload: JsonObject): string {
  const staticLabel = STATIC_TOPIC_LABELS[topic];
  if (staticLabel) return staticLabel;

  if (topic === "shift.progress") {
    const action = typeof payload.action === "string" ? payload.action : "step";
    const resource = typeof payload.resource === "string" ? payload.resource : "";
    return resource ? `${action} · ${resource}` : `Progress · ${action}`;
  }

  const title = typeof payload.title === "string" ? payload.title : null;
  const template = TITLED_TOPIC_TEMPLATES[topic];
  if (template) {
    return title ? `${template[0]} · ${title}` : template[1];
  }

  const readable = topic.replace(/[._]/g, " ");
  return title ? `${readable} · ${title}` : readable;
}

function toneForLiveTopic(topic: string): PulseTone {
  if (topic.includes("failed") || topic.includes("alert")) return "danger";
  if (topic.includes("paused") || topic.includes("review") || topic.includes("input")) {
    return "warning";
  }
  if (topic.includes("started")) return "brand";
  return "success";
}

function liveEventToPulseItem(ev: SsePulseEvent, agents: readonly AgentItem[]): UnifiedPulseItem {
  const payload = ev.payload ?? {};
  const topic = ev.event_type;
  const actorId = ev.actor_id ? normalizeAgentId(ev.actor_id) : null;
  const workId = typeof payload.work_id === "string" ? payload.work_id : undefined;
  const shiftId = typeof payload.shift_id === "string" ? payload.shift_id : undefined;
  return {
    id: `live:${ev.event_id}`,
    source: "live",
    title: humanizeTopic(topic, payload),
    actor: ev.actor_id ? humanActorName(ev.actor_id, agents) : "Control Plane",
    tone: toneForLiveTopic(topic),
    tsNs: ev.occurred_at_ns ?? Date.now() * 1e6,
    ...(shiftId ? { shiftId } : {}),
    ...(workId ? { workId } : {}),
    ...(actorId ? { agentId: actorId } : {}),
  };
}

function shiftToPulseItem(sh: ShiftItem, agents: readonly AgentItem[]): UnifiedPulseItem {
  const isFail = sh.status === "failed" || Boolean(sh.error_code);
  const isRun = sh.status === "running";
  const normalizedAgent = normalizeAgentId(sh.agent_id);
  const title = isRun
    ? "Active autonomous cycle"
    : isFail
      ? `Cycle failed (${sh.error_code ?? "error"})`
      : "Cycle completed cleanly";
  const tone: PulseTone = isFail ? "danger" : isRun ? "brand" : "success";
  return {
    id: `shift:${sh.shift_id}`,
    source: "shift",
    title,
    actor: humanActorName(sh.agent_id, agents),
    tone,
    tsNs: sh.finished_at_ns ?? sh.started_at_ns,
    shiftId: sh.shift_id,
    ...(normalizedAgent ? { agentId: normalizedAgent } : {}),
  };
}

function auditToPulseItem(au: AuditEntryItem, agents: readonly AgentItem[]): UnifiedPulseItem {
  const denied = au.outcome === "denied" || au.outcome === "failed";
  const metaShiftId = typeof au.metadata?.shift_id === "string" ? au.metadata.shift_id : undefined;
  return {
    id: `audit:${au.audit_id}`,
    source: "audit",
    title: au.action.replace(/[._]/g, " "),
    actor: humanActorName(au.actor_id, agents),
    tone: denied ? "danger" : "neutral",
    tsNs: au.occurred_at_ns,
    ...(metaShiftId ? { shiftId: metaShiftId } : {}),
  };
}

function buildUnifiedPulseItems(
  pulseEvents: readonly SsePulseEvent[],
  shifts: readonly ShiftItem[],
  auditEntries: readonly AuditEntryItem[],
  agents: readonly AgentItem[],
): UnifiedPulseItem[] {
  const out: UnifiedPulseItem[] = [];
  const seen = new Set<string>();

  const appendUnique = (item: UnifiedPulseItem) => {
    if (seen.has(item.id)) return;
    seen.add(item.id);
    out.push(item);
  };

  for (const ev of pulseEvents.slice(0, 12)) {
    appendUnique(liveEventToPulseItem(ev, agents));
  }
  for (const sh of shifts.slice(0, 6)) {
    appendUnique(shiftToPulseItem(sh, agents));
  }
  for (const au of auditEntries.slice(0, 6)) {
    appendUnique(auditToPulseItem(au, agents));
  }

  return out.sort((a, b) => b.tsNs - a.tsNs).slice(0, 10);
}

function deriveTelemetryStatus(
  isPaused: boolean,
  exceptions: number,
  activeShifts: number,
  sseState: string,
): { pillTone: PulseTone; primaryStatus: string } {
  if (isPaused) {
    return { pillTone: "warning", primaryStatus: "PAUSED" };
  }
  const primaryStatus =
    activeShifts > 0
      ? `${activeShifts} ACTIVE`
      : sseState === "live"
        ? "LIVE"
        : sseState.toUpperCase();
  if (exceptions > 0) return { pillTone: "danger", primaryStatus };
  if (activeShifts > 0) return { pillTone: "brand", primaryStatus };
  return { pillTone: sseState === "live" ? "success" : "warning", primaryStatus };
}

function PulseStreamRow({
  item,
  agents,
  workItems,
  shifts,
  activePauses,
  onActivate,
}: {
  item: UnifiedPulseItem;
  agents: readonly AgentItem[];
  workItems: readonly WorkItem[];
  shifts: readonly ShiftItem[];
  activePauses: readonly string[];
  onActivate: (item: UnifiedPulseItem) => void;
}) {
  const isKnownAgent = Boolean(
    item.agentId && agents.some((a) => normalizeAgentId(a.agent_id) === item.agentId),
  );
  const leading =
    isKnownAgent && item.agentId ? (
      <AgentGlyph
        agentId={item.agentId}
        agents={agents}
        state={deriveAvatarStateForAgent(item.agentId, workItems, shifts, activePauses, agents)}
        size={22}
        showOrbit={false}
      />
    ) : (
      <Status tone={item.tone} dotOnly label={item.source} />
    );

  return (
    <ListRow
      title={item.title}
      description={`${item.actor} · ${item.source === "live" ? "SSE" : item.source}`}
      leading={leading}
      trailing={<span className="sd-mono sd-muted-small">{formatRelativeNs(item.tsNs)}</span>}
      onActivate={() => onActivate(item)}
    />
  );
}

function isKnownAgentId(agentId: string | undefined, data: CompanyDataState): agentId is string {
  return Boolean(agentId && data.agents.some((a) => normalizeAgentId(a.agent_id) === agentId));
}

export function ShellTelemetryIsland() {
  const {
    data,
    sseState,
    openShiftTrace,
    openWorkDetail,
    openEmployeeDesk,
    setWorkspace,
    refreshAll,
  } = useCompany();
  const activePauses = data.status?.active_pauses ?? [];
  const isPaused = activePauses.includes("company:all");
  const [open, setOpen] = useState(false);

  const nextWakeNs = data.overview?.next_scheduled_wake_ns ?? null;
  const activeShifts = data.overview?.active_shifts ?? 0;
  const exceptions = data.overview?.exception_count ?? 0;
  const nowMs = useClockTick(1000, Boolean(nextWakeNs));

  const streamItems = useMemo(
    () => buildUnifiedPulseItems(data.pulseEvents, data.shifts, data.auditEntries, data.agents),
    [data.agents, data.auditEntries, data.pulseEvents, data.shifts],
  );

  const countdown = formatTMinus(nextWakeNs, nowMs);
  const { pillTone, primaryStatus } = deriveTelemetryStatus(
    isPaused,
    exceptions,
    activeShifts,
    sseState,
  );
  const summaryText = countdown && !isPaused ? countdown : "Synced";

  const handleRowClick = (item: UnifiedPulseItem) => {
    setOpen(false);
    if (item.shiftId) {
      openShiftTrace(item.shiftId, item.agentId);
    } else if (item.workId) {
      openWorkDetail(item.workId);
    } else if (isKnownAgentId(item.agentId, data)) {
      openEmployeeDesk(item.agentId);
    } else {
      setWorkspace("system");
    }
  };

  return (
    <ActivityIsland
      compact
      label={primaryStatus}
      summary={summaryText}
      tone={pillTone}
      pulse={!isPaused && (activeShifts > 0 || sseState === "live")}
      open={open}
      onOpenChange={setOpen}
      align="end"
    >
      <div className="sd-pulse-panel">
        <div className="sd-pulse-head">
          <Status tone={pillTone} pulse={!isPaused && sseState === "live"}>
            Telemetry stream
          </Status>
          <span className="sd-mono sd-muted-small">
            {data.pulseEvents.length > 0 ? `${data.pulseEvents.length} live` : "Synced"}
          </span>
        </div>

        <div className="sd-pulse-stats">
          <div>
            <div className="sd-coord-cap">ACTIVE</div>
            <div className="sd-telemetry-val">{activeShifts}</div>
          </div>
          <div>
            <div className="sd-coord-cap">EXCEPTIONS</div>
            <div className="sd-telemetry-val" data-danger={exceptions > 0 ? "true" : "false"}>
              {exceptions}
            </div>
          </div>
          <div>
            <div className="sd-coord-cap">NEXT WAKE</div>
            <div className="sd-telemetry-val">{nextWakeNs ? formatNsTime(nextWakeNs) : "—"}</div>
          </div>
        </div>

        <div className="sd-pulse-list">
          {streamItems.length === 0 ? (
            <span className="sd-muted-small">Awaiting first autonomous event.</span>
          ) : (
            <List label="Recent telemetry events">
              {streamItems.map((item) => (
                <PulseStreamRow
                  key={item.id}
                  item={item}
                  agents={data.agents}
                  workItems={data.workItems}
                  shifts={data.shifts}
                  activePauses={activePauses}
                  onActivate={handleRowClick}
                />
              ))}
            </List>
          )}
        </div>

        <div className="sd-pulse-foot">
          <Button
            size="compact"
            emphasis="quiet"
            onClick={() => {
              setOpen(false);
              void refreshAll();
            }}
          >
            Refresh
          </Button>
          <Button
            size="compact"
            emphasis="quiet"
            onClick={() => {
              setOpen(false);
              setWorkspace("system");
            }}
          >
            System audit →
          </Button>
        </div>
      </div>
    </ActivityIsland>
  );
}
