import { useEffect, useMemo, useRef, useState } from "react";
import { useCompany } from "../state/companyStore";
import {
  formatNsTime,
  formatRelativeNs,
  humanActorName,
  normalizeAgentId,
} from "../state/format";
import { deriveAvatarStateForAgent } from "../state/graph";
import { AgentGlyph } from "./AgentGlyph";
import { StatusDot } from "./StatusDot";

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
  return h > 0 ? `T-${pad(h)}:${pad(m)}:${pad(s)}` : `T-${pad(m)}:${pad(s)}`;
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

export function LivePulseIsland() {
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
  const containerRef = useRef<HTMLDivElement>(null);

  const nextWakeNs = data.overview?.next_scheduled_wake_ns ?? null;
  const activeShifts = data.overview?.active_shifts ?? 0;
  const exceptions = data.overview?.exception_count ?? 0;

  useEffect(() => {
    if (!nextWakeNs) return;
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [nextWakeNs]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (e: PointerEvent) => {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    window.addEventListener("pointerdown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("pointerdown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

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
    <div ref={containerRef} className="sd-pulse-anchor">
      <button
        type="button"
        className="sd-pulse-island"
        data-tone={pillTone}
        aria-expanded={open}
        aria-label="Live autonomy telemetry"
        onClick={() => setOpen((v) => !v)}
      >
        <StatusDot
          tone={pillTone}
          pulse={!isPaused && (activeShifts > 0 || sseState === "live")}
        />
        <span className="sd-coord-cap sd-pulse-status">{primaryStatus}</span>
        {countdown && !isPaused && (
          <>
            <span className="sd-pulse-sep" aria-hidden="true">
              ·
            </span>
            <span className="sd-mono sd-tabular sd-pulse-countdown">
              {countdown}
            </span>
          </>
        )}
      </button>

      {open && (
        <div className="sd-pulse-popover" role="region" aria-label="Live telemetry feed">
          <div className="sd-pulse-head">
            <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <StatusDot tone={pillTone} pulse={!isPaused && sseState === "live"} />
              <span className="sd-coord-cap">TELEMETRY STREAM</span>
            </div>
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
              <span className="sd-muted-small" style={{ padding: "8px 4px" }}>
                Awaiting first autonomous event.
              </span>
            ) : (
              streamItems.map((item) => {
                const isKnownAgent = Boolean(
                  item.agentId && data.agents.some((a) => normalizeAgentId(a.agent_id) === item.agentId),
                );
                return (
                  <button
                    key={item.id}
                    type="button"
                    className="sd-pulse-row"
                    onClick={() => handleRowClick(item)}
                  >
                    <div className="sd-pulse-row-left">
                      {isKnownAgent && item.agentId ? (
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
                        <span style={{ marginTop: 4 }}>
                          <StatusDot tone={item.tone} />
                        </span>
                      )}
                      <div className="sd-pulse-row-body">
                        <span className="sd-pulse-row-title">{item.title}</span>
                        <span className="sd-muted-small">
                          {item.actor} · {item.source === "live" ? "SSE" : item.source}
                        </span>
                      </div>
                    </div>
                    <span className="sd-mono sd-muted-small sd-pulse-row-time">
                      {formatRelativeNs(item.tsNs)}
                    </span>
                  </button>
                );
              })
            )}
          </div>

          <div className="sd-pulse-foot">
            <button
              type="button"
              className="sd-link-btn"
              onClick={() => {
                setOpen(false);
                void refreshAll();
              }}
            >
              Refresh
            </button>
            <button
              type="button"
              className="sd-link-btn"
              onClick={() => {
                setOpen(false);
                setWorkspace("system");
              }}
            >
              System audit →
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
