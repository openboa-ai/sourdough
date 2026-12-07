import { useEffect, useMemo, useState } from "react";
import { Button, List, ListRow, Status } from "@openboa/yogurt";
import { ActivityIsland } from "@openboa/yogurt/agent-kit";
import { useCompany } from "../../state/companyStore";
import {
  formatNsTime,
  formatRelativeNs,
  humanActorName,
  normalizeAgentId,
} from "../../state/format";
import { deriveAvatarStateForAgent } from "../../state/graph";
import { AgentGlyph } from "../../ui/AgentGlyph";

interface UnifiedPulseItem {
  id: string;
  source: "live" | "shift" | "audit";
  title: string;
  actor: string;
  tone: "success" | "brand" | "warning" | "danger" | "neutral";
  tsNs: number;
  shiftId?: string;
  workId?: string;
  agentId?: string;
}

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

function humanizeTopic(topic: string, payload: Record<string, unknown>): string {
  const title = typeof payload.title === "string" ? payload.title : null;
  switch (topic) {
    case "shift.started":
      return "Started autonomous cycle";
    case "shift.progress": {
      const action = typeof payload.action === "string" ? payload.action : "step";
      const resource = typeof payload.resource === "string" ? payload.resource : "";
      return resource ? `${action} · ${resource}` : `Progress · ${action}`;
    }
    case "shift.finished":
      return "Completed autonomous cycle";
    case "work.created":
      return title ? `Created work · ${title}` : "Created work item";
    case "work.review_requested":
      return title ? `Requested review · ${title}` : "Requested review";
    case "work.input_requested":
      return title ? `Needs input · ${title}` : "Requested input";
    case "work.completed":
      return title ? `Completed · ${title}` : "Completed work item";
    case "company.published":
      return "Published changes to main";
    case "ledger.posted":
      return "Posted ledger entry";
    case "company.paused":
      return "Company paused";
    case "company.resumed":
      return "Company resumed";
    default:
      return title ? `${topic.replace(/[._]/g, " ")} · ${title}` : topic.replace(/[._]/g, " ");
  }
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
  const isPaused = (data.status?.active_pauses ?? []).includes("company:all");
  const [open, setOpen] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());

  const nextWakeNs = data.overview?.next_scheduled_wake_ns ?? null;
  const activeShifts = data.overview?.active_shifts ?? 0;
  const exceptions = data.overview?.exception_count ?? 0;

  useEffect(() => {
    if (!nextWakeNs) return;
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [nextWakeNs]);

  const streamItems = useMemo<UnifiedPulseItem[]>(() => {
    const out: UnifiedPulseItem[] = [];
    const seen = new Set<string>();

    for (const ev of data.pulseEvents.slice(0, 12)) {
      const id = `live:${ev.event_id}`;
      if (seen.has(id)) continue;
      seen.add(id);
      const payload = ev.payload ?? {};
      const topic = ev.event_type;
      const actorId = ev.actor_id ? normalizeAgentId(ev.actor_id) : undefined;
      const workId = typeof payload.work_id === "string" ? payload.work_id : undefined;
      const shiftId = typeof payload.shift_id === "string" ? payload.shift_id : undefined;
      const tone: UnifiedPulseItem["tone"] =
        topic.includes("failed") || topic.includes("alert")
          ? "danger"
          : topic.includes("paused") || topic.includes("review") || topic.includes("input")
            ? "warning"
            : topic.includes("started")
              ? "brand"
              : "success";
      out.push({
        id,
        source: "live",
        title: humanizeTopic(topic, payload),
        actor: ev.actor_id ? humanActorName(ev.actor_id, data.agents) : "Control Plane",
        tone,
        tsNs: ev.occurred_at_ns ?? Date.now() * 1e6,
        shiftId,
        workId,
        agentId: actorId ?? undefined,
      });
    }

    for (const sh of data.shifts.slice(0, 6)) {
      const id = `shift:${sh.shift_id}`;
      if (seen.has(id)) continue;
      seen.add(id);
      const isFail = sh.status === "failed" || Boolean(sh.error_code);
      const isRun = sh.status === "running";
      out.push({
        id,
        source: "shift",
        title: isRun
          ? "Active autonomous cycle"
          : isFail
            ? `Cycle failed (${sh.error_code ?? "error"})`
            : "Cycle completed cleanly",
        actor: humanActorName(sh.agent_id, data.agents),
        tone: isFail ? "danger" : isRun ? "brand" : "success",
        tsNs: sh.finished_at_ns ?? sh.started_at_ns,
        shiftId: sh.shift_id,
        agentId: normalizeAgentId(sh.agent_id) ?? undefined,
      });
    }

    for (const au of data.auditEntries.slice(0, 6)) {
      const id = `audit:${au.audit_id}`;
      if (seen.has(id)) continue;
      seen.add(id);
      const denied = au.outcome === "denied" || au.outcome === "failed";
      const metaShiftId =
        typeof au.metadata?.shift_id === "string" ? au.metadata.shift_id : undefined;
      out.push({
        id,
        source: "audit",
        title: au.action.replace(/[._]/g, " "),
        actor: humanActorName(au.actor_id, data.agents),
        tone: denied ? "danger" : "neutral",
        tsNs: au.occurred_at_ns,
        shiftId: metaShiftId,
      });
    }

    return out.sort((a, b) => b.tsNs - a.tsNs).slice(0, 10);
  }, [data.agents, data.auditEntries, data.pulseEvents, data.shifts]);

  const countdown = formatTMinus(nextWakeNs, nowMs);
  const pillTone: "success" | "brand" | "warning" | "danger" | "neutral" = isPaused
    ? "warning"
    : exceptions > 0
      ? "danger"
      : activeShifts > 0
        ? "brand"
        : sseState === "live"
          ? "success"
          : "warning";

  const primaryStatus = isPaused
    ? "PAUSED"
    : activeShifts > 0
      ? `${activeShifts} ACTIVE`
      : sseState === "live"
        ? "LIVE"
        : sseState.toUpperCase();

  const summaryText = countdown && !isPaused ? countdown : "Synced";

  const handleRowClick = (item: UnifiedPulseItem) => {
    setOpen(false);
    if (item.shiftId) {
      openShiftTrace(item.shiftId, item.agentId);
    } else if (item.workId) {
      openWorkDetail(item.workId);
    } else if (item.agentId && data.agents.some((a) => normalizeAgentId(a.agent_id) === item.agentId)) {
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
            <div className="sd-telemetry-val">
              {nextWakeNs ? formatNsTime(nextWakeNs) : "—"}
            </div>
          </div>
        </div>

        <div className="sd-pulse-list">
          {streamItems.length === 0 ? (
            <span className="sd-muted-small">Awaiting first autonomous event.</span>
          ) : (
            <List label="Recent telemetry events">
              {streamItems.map((item) => {
                const isKnownAgent = Boolean(
                  item.agentId &&
                    data.agents.some((a) => normalizeAgentId(a.agent_id) === item.agentId),
                );
                return (
                  <ListRow
                    key={item.id}
                    title={item.title}
                    description={`${item.actor} · ${item.source === "live" ? "SSE" : item.source}`}
                    leading={
                      isKnownAgent && item.agentId ? (
                        <AgentGlyph
                          agentId={item.agentId}
                          agents={data.agents}
                          state={deriveAvatarStateForAgent(
                            item.agentId,
                            data.workItems,
                            data.shifts,
                            data.status?.active_pauses ?? [],
                            data.agents,
                          )}
                          size={22}
                          showOrbit={false}
                        />
                      ) : (
                        <Status tone={item.tone} dotOnly label={item.source} />
                      )
                    }
                    trailing={
                      <span className="sd-mono sd-muted-small">
                        {formatRelativeNs(item.tsNs)}
                      </span>
                    }
                    onActivate={() => handleRowClick(item)}
                  />
                );
              })}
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
