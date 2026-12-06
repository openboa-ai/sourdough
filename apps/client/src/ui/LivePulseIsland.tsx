import { useEffect, useMemo, useRef, useState } from "react";
import { useCompany } from "../state/companyStore";
import {
  formatNsTime,
  formatRelativeNs,
  humanActorName,
  normalizeAgentId,
} from "../state/format";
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
  return `T-${pad(h)}:${pad(m)}:${pad(s)}`;
}

function humanizeTopic(topic: string, payload: Record<string, unknown>): string {
  const title = typeof payload.title === "string" ? payload.title : null;
  switch (topic) {
    case "shift.started":
      return "Started autonomous cycle";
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
  } = useCompany();
  const isPaused = (data.status?.active_pauses ?? []).includes("company:all");
  const [open, setOpen] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const containerRef = useRef<HTMLDivElement>(null);

  const nextWakeNs = data.overview?.next_scheduled_wake_ns ?? null;
  const activeShifts = data.overview?.active_shifts ?? 0;
  const exceptions = data.overview?.exception_count ?? 0;

  // Live 1s T-minus ticker only when a future wake exists within 24h
  useEffect(() => {
    if (!nextWakeNs) return;
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [nextWakeNs]);

  // Close popover on outside click or Escape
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

  // Hydrate immediately from shifts + auditEntries and merge real-time SSE pulseEvents on top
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
      ? `${activeShifts} RUNNING`
      : sseState === "live"
        ? "AUTONOMY LIVE"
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
    <div ref={containerRef} className="sd-topbar-center">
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
        <span className="sd-coord-cap" style={{ color: "var(--yg-text)" }}>
          {primaryStatus}
        </span>
        {countdown && !isPaused && (
          <>
            <span className="sd-pulse-sep" aria-hidden="true">
              ·
            </span>
            <span className="sd-mono sd-tabular" style={{ fontSize: 11.5, color: "var(--yg-muted)" }}>
              {countdown}
            </span>
          </>
        )}
        {activeShifts > 0 && !isPaused && (
          <span className="sd-pulse-island-scan" aria-hidden="true">
            <span className="sd-scan-rail-bar" />
          </span>
        )}
      </button>

      {open && (
        <div className="sd-pulse-popover" role="region" aria-label="Live telemetry feed">
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <StatusDot tone={pillTone} pulse={!isPaused && sseState === "live"} />
              <span className="sd-coord-cap" style={{ color: "var(--yg-text)" }}>
                TELEMETRY STREAM
              </span>
            </div>
            <span className="sd-mono sd-muted-small" style={{ fontSize: 11 }}>
              {data.pulseEvents.length > 0 ? `${data.pulseEvents.length} live` : "Snapshot hydrated"}
            </span>
          </div>

          <div
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(3, minmax(0, 1fr))",
              gap: 6,
              padding: "8px 10px",
              borderRadius: 8,
              border: "1px solid var(--yg-border-subtle)",
              background: "var(--yg-field)",
            }}
          >
            <div>
              <div className="sd-coord-cap">ACTIVE</div>
              <div className="sd-telemetry-val">{activeShifts}</div>
            </div>
            <div>
              <div className="sd-coord-cap">EXCEPTIONS</div>
              <div
                className="sd-telemetry-val"
                style={{ color: exceptions > 0 ? "var(--yg-danger)" : "var(--yg-text)" }}
              >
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
              streamItems.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  className="sd-pulse-row"
                  onClick={() => handleRowClick(item)}
                >
                  <div style={{ display: "flex", alignItems: "flex-start", gap: 8, minWidth: 0 }}>
                    <span style={{ marginTop: 4 }}>
                      <StatusDot tone={item.tone} />
                    </span>
                    <div style={{ display: "flex", flexDirection: "column", gap: 2, minWidth: 0 }}>
                      <span
                        style={{
                          fontSize: 12.5,
                          fontWeight: 500,
                          color: "var(--yg-text)",
                          overflow: "hidden",
                          textOverflow: "ellipsis",
                          whiteSpace: "nowrap",
                        }}
                      >
                        {item.title}
                      </span>
                      <span className="sd-muted-small" style={{ fontSize: 11 }}>
                        {item.actor} · {item.source === "live" ? "SSE" : item.source}
                      </span>
                    </div>
                  </div>
                  <span className="sd-mono sd-muted-small" style={{ fontSize: 11, flexShrink: 0 }}>
                    {formatRelativeNs(item.tsNs)}
                  </span>
                </button>
              ))
            )}
          </div>

          <div
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              paddingTop: 6,
              borderTop: "1px solid var(--yg-border-subtle)",
            }}
          >
            <span className="sd-muted-small sd-mono" style={{ fontSize: 11 }}>
              SSE: {sseState}
            </span>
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
