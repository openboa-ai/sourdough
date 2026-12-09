import { Button, Checkbox, TextField } from "@openboa/yogurt";
import { type FormEvent, useEffect, useMemo, useState } from "react";
import type { RepoFileContent, ShiftTranscript } from "../../api/types";
import { useCompany } from "../../state/companyStore";
import { extractWorkBranch, formatRelativeNs } from "../../state/format";
import { AgentGlyph } from "../../ui/AgentGlyph";
import { ShiftRhythmStrip } from "./DeskMiniVisual";
import type { AgentDeskViewport } from "./deskViewportModel";

interface SemiDetailDockProps {
  viewports: readonly AgentDeskViewport[];
  selectedId: string;
  onSelect: (agentId: string | null) => void;
  onOpenDesk: (agentId: string) => void;
  onOpenBoardSignOff: () => void;
}

/**
 * Zero-Drawer 1-Click Semi-Detail Studio Deck.
 * Top strip illuminates real linked peers with silky monochrome arcs while dimming unrelated
 * employees to 0.36; lower 3-zone deck surfaces live shift transcript, real Desk file preview,
 * active deliverable context, and governance-safe steering.
 */
export function SemiDetailDock({
  viewports,
  selectedId,
  onSelect,
  onOpenDesk,
  onOpenBoardSignOff,
}: SemiDetailDockProps) {
  const { client, data, openWorkDetail, openDiffReview, openRepoFile, refreshAll, pushToast } =
    useCompany();

  const selected = useMemo(
    () => viewports.find((v) => v.agentId === selectedId) ?? viewports[0] ?? null,
    [selectedId, viewports],
  );

  const [transcript, setTranscript] = useState<ShiftTranscript | null>(null);
  const [selectedFilePath, setSelectedFilePath] = useState<string | null>(null);
  const [filePreview, setFilePreview] = useState<RepoFileContent | null>(null);
  const [loadingFile, setLoadingFile] = useState(false);

  const [steerDraft, setSteerDraft] = useState("");
  const [overrideUnlocked, setOverrideUnlocked] = useState(false);
  const [sendingSteer, setSendingSteer] = useState(false);

  // Close Semi-Detail cleanly on Esc (only when not editing text)
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      const target = e.target as HTMLElement | null;
      if (
        target &&
        (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.isContentEditable)
      ) {
        return;
      }
      e.preventDefault();
      e.stopPropagation();
      onSelect(null);
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [onSelect]);

  // Reset per-employee transient controls on switch
  useEffect(() => {
    setSelectedFilePath(null);
    setFilePreview(null);
    setSteerDraft("");
    setOverrideUnlocked(false);
  }, [selected?.agentId]);

  // Fetch real shift transcript with 3.5s polling while a shift is actively running
  const activeShiftId = selected?.latestShift?.shift_id ?? null;
  const isShiftRunning = selected?.runningShift !== null;

  useEffect(() => {
    setTranscript(null);
    if (!client || !activeShiftId) {
      return;
    }
    let cancelled = false;
    const load = async () => {
      try {
        const res = await client.getShiftTranscript(activeShiftId);
        if (!cancelled) setTranscript(res);
      } catch {
        // fallback cleanly to viewport.recentTrace
        if (!cancelled) setTranscript(null);
      }
    };
    void load();
    if (!isShiftRunning) {
      return () => {
        cancelled = true;
      };
    }
    const timer = window.setInterval(() => {
      void load();
    }, 3500);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [client, activeShiftId, isShiftRunning]);

  // Load real repository file content on click
  useEffect(() => {
    if (!client || !selectedFilePath) {
      setFilePreview(null);
      return;
    }
    let cancelled = false;
    setLoadingFile(true);
    void client
      .readRepoFile(selectedFilePath)
      .then((res) => {
        if (!cancelled) setFilePreview(res);
      })
      .catch(() => {
        if (!cancelled) setFilePreview(null);
      })
      .finally(() => {
        if (!cancelled) setLoadingFile(false);
      });
    return () => {
      cancelled = true;
    };
  }, [client, selectedFilePath]);

  const selectedRecentTrace = selected?.recentTrace;

  // Build deduplicated real trace timeline (transcript audit/actions + live SSE pulseEvents fallback)
  const traceItems = useMemo(() => {
    const rows: Array<{ key: string; glyph: string; text: string; meta?: string; live?: boolean }> =
      [];
    const seen = new Set<string>();
    const pushUnique = (item: {
      key: string;
      glyph: string;
      text: string;
      meta?: string;
      live?: boolean;
    }) => {
      const sig = `${item.glyph}:${item.text}`;
      if (seen.has(sig)) return;
      seen.add(sig);
      rows.push(item);
    };
    if (transcript) {
      const actions = transcript.receipt?.actions ?? [];
      for (let i = Math.max(0, actions.length - 4); i < actions.length; i += 1) {
        const act = actions[i];
        pushUnique({
          key: `act-${i}`,
          glyph: act.outcome === "denied" || act.outcome === "error" ? "!" : "✓",
          text: act.resource ? `${act.action} · ${act.resource}` : act.action,
          meta: act.outcome,
        });
      }
      if (rows.length < 4 && transcript.audit_entries.length > 0) {
        for (const au of transcript.audit_entries) {
          if (rows.length >= 4) break;
          pushUnique({
            key: `au-${au.audit_id}`,
            glyph: au.outcome === "denied" || au.outcome === "error" ? "!" : "✓",
            text: au.resource ? `${au.action} · ${au.resource}` : au.action,
            meta: formatRelativeNs(au.occurred_at_ns).replace(/\s+ago$/, ""),
          });
        }
      }
    }
    if (rows.length === 0 && selectedRecentTrace) {
      for (let i = 0; i < selectedRecentTrace.length; i += 1) {
        const line = selectedRecentTrace[i];
        pushUnique({
          key: `tr-${i}`,
          glyph: line.glyph,
          text: line.text,
          live: line.tone === "live",
        });
      }
    }
    return rows.slice(0, 5);
  }, [selectedRecentTrace, transcript]);

  if (!selected) return null;

  const peerSet = new Set(selected.peerIds);
  const selectedIndex = viewports.findIndex((v) => v.agentId === selected.agentId);
  const workBranch = selected.activeWork ? extractWorkBranch(selected.activeWork) : null;

  const handleSteerSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const msg = steerDraft.trim();
    if (!client || !msg) return;
    if (!selected.isCeo && !overrideUnlocked) return;
    setSendingSteer(true);
    try {
      await client.steerAgent(selected.agentId, "follow_up", msg);
      setSteerDraft("");
      pushToast(`Queued note for ${selected.name}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not send note.");
    } finally {
      setSendingSteer(false);
    }
  };

  // Compute silky peer-arc coordinates in normalized 1000-unit strip viewBox
  const slotWidth = viewports.length > 0 ? 1000 / viewports.length : 1000;
  const selX = (selectedIndex + 0.5) * slotWidth;
  const arcTargets = viewports
    .map((v, idx) => ({ v, idx }))
    .filter(({ v }) => peerSet.has(v.agentId));

  return (
    <div className="sd-semi-shell" aria-label={`Semi-detail inspector for ${selected.name}`}>
      {/* Folded Top Peer-Illuminated Strip */}
      <div className="sd-peer-strip-wrap">
        {arcTargets.length > 0 && (
          <svg
            className="sd-peer-arcs"
            viewBox="0 0 1000 36"
            preserveAspectRatio="none"
            aria-hidden="true"
          >
            {arcTargets.map(({ v, idx }) => {
              const targetX = (idx + 0.5) * slotWidth;
              const midX = (selX + targetX) / 2;
              const span = Math.abs(targetX - selX);
              const lift = Math.max(6, 28 - Math.min(20, span * 0.024));
              return (
                <path
                  key={v.agentId}
                  d={`M ${selX} 34 Q ${midX} ${lift} ${targetX} 34`}
                  className="sd-peer-arc-path"
                />
              );
            })}
          </svg>
        )}

        <div className="sd-peer-strip" role="tablist" aria-label="Employee desks">
          {viewports.map((vp) => {
            const isSelected = vp.agentId === selected.agentId;
            const isPeer = peerSet.has(vp.agentId);
            const relation = isSelected ? "selected" : isPeer ? "peer" : "dimmed";
            return (
              <Button
                key={vp.agentId}
                type="button"
                role="tab"
                emphasis="quiet"
                aria-selected={isSelected}
                className="sd-peer-chip"
                data-relation={relation}
                onClick={() => onSelect(isSelected ? null : vp.agentId)}
              >
                <AgentGlyph
                  agentId={vp.agentId}
                  agents={data.agents}
                  state={vp.summary.avatarState}
                  size={26}
                  showOrbit={Boolean(vp.runningShift)}
                />
                <div className="sd-peer-chip-copy">
                  <span className="sd-peer-chip-name">{vp.name}</span>
                  <span className="sd-peer-chip-meta">
                    {vp.escalatedToBoard && <span className="sd-signal-pip" aria-hidden="true" />}
                    {vp.statusBadge}
                  </span>
                </div>
              </Button>
            );
          })}
        </div>
      </div>

      {/* Dense 3-Zone Semi-Detail Studio Deck (+Z) */}
      <section className="sd-semi-deck">
        {/* Zone 1: Live Shift Trace & Real Desk Files */}
        <div className="sd-semi-zone sd-semi-zone-trace">
          <div className="sd-semi-zone-head">
            <span className="sd-vis-subcap">
              {isShiftRunning ? "LIVE SHIFT TRACE" : "LATEST SHIFT & DESK FILES"}
            </span>
            {selected.latestShift && (
              <span className="sd-mono sd-semi-meta">
                {selected.latestShift.shift_id.slice(-8)}
              </span>
            )}
          </div>

          <div className="sd-trace-list">
            {traceItems.map((row) => (
              <div key={row.key} className="sd-trace-row" data-live={row.live ? "true" : "false"}>
                <span className="sd-mono sd-trace-glyph" aria-hidden="true">
                  {row.glyph}
                </span>
                <span className="sd-trace-text">{row.text}</span>
                {row.meta && <span className="sd-mono sd-trace-meta">{row.meta}</span>}
              </div>
            ))}
          </div>

          <div className="sd-semi-files-section">
            <div className="sd-vis-subcap">DESK FILES ({selected.deskFiles.length})</div>
            <div className="sd-semi-file-chips">
              {selected.deskFiles.slice(0, 5).map((f) => {
                const shortName = f.path.replace(`agents/${selected.agentId}/`, "");
                const active = selectedFilePath === f.path;
                return (
                  <Button
                    key={f.path}
                    type="button"
                    emphasis="quiet"
                    size="compact"
                    className="sd-semi-file-pill"
                    data-active={active ? "true" : "false"}
                    onClick={() => setSelectedFilePath(active ? null : f.path)}
                  >
                    <span className="sd-mono">{shortName}</span>
                  </Button>
                );
              })}
              {selected.deskFiles.length === 0 && (
                <span className="sd-muted-small">No workspace files indexed yet.</span>
              )}
            </div>

            {selectedFilePath && (
              <div className="sd-carved-well sd-file-preview-well">
                <div className="sd-file-preview-head">
                  <span className="sd-mono">{selectedFilePath}</span>
                  <Button
                    type="button"
                    emphasis="quiet"
                    size="compact"
                    onClick={() => openRepoFile(selectedFilePath)}
                  >
                    Open in Repo ↗
                  </Button>
                </div>
                <pre className="sd-file-preview-code sd-mono">
                  {loadingFile
                    ? "Loading file…"
                    : filePreview?.content
                      ? filePreview.content.slice(0, 420)
                      : "Preview unavailable."}
                </pre>
              </div>
            )}
          </div>
        </div>

        {/* Zone 2: Active Deliverable Context & Metrics */}
        <div className="sd-semi-zone sd-semi-zone-work">
          <div className="sd-semi-zone-head">
            <span className="sd-vis-subcap">ACTIVE WORK</span>
            {selected.escalatedToBoard && (
              <Button
                type="button"
                emphasis="quiet"
                size="compact"
                className="sd-signal-link"
                onClick={onOpenBoardSignOff}
              >
                <span className="sd-signal-pip" aria-hidden="true" />
                <span>Board sign-off ↗</span>
              </Button>
            )}
          </div>

          <h2 className="sd-semi-work-title">{selected.taskPhrase}</h2>

          {selected.activeWork?.description ? (
            <p className="sd-semi-work-desc">
              {selected.activeWork.description
                .replace(/[#*`>_]/g, "")
                .trim()
                .slice(0, 220)}
            </p>
          ) : (
            <p className="sd-semi-work-desc">{selected.agent.mission || selected.role}</p>
          )}

          <div className="sd-semi-metrics-grid">
            <div className="sd-desk-kpi-cell">
              <span className="sd-desk-kpi-label">Cycles</span>
              <span className="sd-desk-kpi-val sd-tabular">{selected.shiftCount}</span>
            </div>
            <div className="sd-desk-kpi-cell">
              <span className="sd-desk-kpi-label">Tokens</span>
              <span className="sd-desk-kpi-val sd-tabular">{selected.tokensLabel}</span>
            </div>
            <div className="sd-desk-kpi-cell">
              <span className="sd-desk-kpi-label">Cache hit</span>
              <span className="sd-desk-kpi-val sd-tabular">{selected.cachePct}%</span>
            </div>
          </div>

          <div className="sd-semi-rhythm-block">
            <span className="sd-vis-subcap">24H RHYTHM</span>
            <ShiftRhythmStrip buckets={selected.shiftRhythm} />
          </div>

          <div className="sd-semi-work-actions">
            {selected.activeWork && (
              <Button
                type="button"
                emphasis="quiet"
                size="compact"
                onClick={() => openWorkDetail(selected.activeWork!.work_id)}
              >
                Open work
              </Button>
            )}
            {selected.activeWork && workBranch && (
              <Button
                type="button"
                emphasis="quiet"
                size="compact"
                onClick={() => openDiffReview(selected.activeWork!.work_id)}
              >
                Review diff
              </Button>
            )}
          </div>
        </div>

        {/* Zone 3: Living Portrait, Peers, Open Desk & Governance-Safe Steer */}
        <div className="sd-semi-zone sd-semi-zone-identity">
          <div className="sd-semi-id-top">
            <AgentGlyph
              agentId={selected.agentId}
              agents={data.agents}
              state={selected.summary.avatarState}
              size={48}
              showOrbit={Boolean(selected.runningShift)}
            />
            <div className="sd-semi-id-copy">
              <div className="sd-semi-id-name">{selected.name}</div>
              <div className="sd-semi-id-role">{selected.role}</div>
              <div className="sd-mono sd-semi-id-model">{selected.modelFull}</div>
            </div>
            <Button
              type="button"
              emphasis="quiet"
              size="compact"
              className="sd-semi-close"
              aria-label="Close semi-detail"
              title="Close (Esc)"
              onClick={() => onSelect(null)}
            >
              Esc
            </Button>
          </div>

          {selected.relayPeers.length > 0 && (
            <div className="sd-semi-peers">
              <span className="sd-vis-subcap">LINKED PEERS</span>
              <div className="sd-semi-peer-pills">
                {selected.relayPeers.map((p) => (
                  <Button
                    key={p.id}
                    type="button"
                    emphasis="quiet"
                    size="compact"
                    className="sd-semi-file-pill"
                    onClick={() => onSelect(p.id)}
                  >
                    <span>
                      {p.direction === "out" ? "→" : p.direction === "in" ? "←" : "↔"} {p.name}
                    </span>
                  </Button>
                ))}
              </div>
            </div>
          )}

          {/* Governance-safe direct steer */}
          <form className="sd-semi-steer" onSubmit={(e) => void handleSteerSubmit(e)}>
            {!selected.isCeo && (
              <Checkbox
                label="Emergency Board override (bypass CEO chain)"
                checked={overrideUnlocked}
                onCheckedChange={(v) => setOverrideUnlocked(v === true)}
              />
            )}
            <div className="sd-semi-steer-row">
              <TextField
                label={`Queue follow-up for ${selected.name}`}
                hiddenLabel
                size="compact"
                placeholder={
                  selected.isCeo || overrideUnlocked
                    ? `Send follow-up to ${selected.name}…`
                    : `Enable Board override to steer ${selected.name} directly`
                }
                disabled={!selected.isCeo && !overrideUnlocked}
                value={steerDraft}
                onChange={(e) => setSteerDraft(e.target.value)}
              />
              <Button
                type="submit"
                emphasis="quiet"
                size="compact"
                disabled={
                  sendingSteer || !steerDraft.trim() || (!selected.isCeo && !overrideUnlocked)
                }
              >
                Send
              </Button>
            </div>
          </form>

          <div className="sd-semi-id-foot">
            <Button
              type="button"
              emphasis="filled"
              size="compact"
              onClick={() => onOpenDesk(selected.agentId)}
            >
              Open Desk ↗
            </Button>
          </div>
        </div>
      </section>
    </div>
  );
}
