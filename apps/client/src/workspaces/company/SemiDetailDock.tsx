import { Button, Checkbox, TextField } from "@openboa/yogurt";
import { useQuery } from "@tanstack/react-query";
import { type FormEvent, useMemo, useState } from "react";
import type { AgentItem, RepoFileContent, ShiftTranscript } from "../../api/types";
import { useWindowEvent } from "../../state/browserSync";
import { useCompany } from "../../state/companyStore";
import { extractWorkBranch, formatRelativeNs } from "../../state/format";
import { REPO_DETAIL_QUERY_ROOT, SHIFT_TRANSCRIPT_QUERY_ROOT } from "../../state/queryKeys";
import { AgentGlyph } from "../../ui/AgentGlyph";
import { ShiftRhythmStrip } from "./DeskMiniVisual";
import type { AgentDeskViewport, DeskTraceLine } from "./deskViewportModel";

interface SemiDetailDockProps {
  viewports: readonly AgentDeskViewport[];
  selectedId: string;
  onSelect: (agentId: string | null) => void;
  onOpenDesk: (agentId: string) => void;
  onOpenBoardSignOff: () => void;
}

interface SemiDetailTraceRow {
  key: string;
  glyph: string;
  text: string;
  meta?: string;
  live?: boolean;
}

interface AgentDraftState {
  agentId: string;
  selectedFilePath: string | null;
  steerDraft: string;
  overrideUnlocked: boolean;
}

function emptyDraft(agentId: string): AgentDraftState {
  return {
    agentId,
    selectedFilePath: null,
    steerDraft: "",
    overrideUnlocked: false,
  };
}

function pushUniqueTraceRow(
  rows: SemiDetailTraceRow[],
  seen: Set<string>,
  item: SemiDetailTraceRow,
): void {
  const sig = `${item.glyph}:${item.text}`;
  if (seen.has(sig)) return;
  seen.add(sig);
  rows.push(item);
}

function traceGlyphForOutcome(outcome: string): string {
  return outcome === "denied" || outcome === "error" ? "!" : "✓";
}

function formatTraceLabel(action: string, resource: string | null | undefined): string {
  return resource ? `${action} · ${resource}` : action;
}

function appendReceiptActionTraces(
  rows: SemiDetailTraceRow[],
  seen: Set<string>,
  transcript: ShiftTranscript,
): void {
  const actions = transcript.receipt?.actions ?? [];
  const startIdx = Math.max(0, actions.length - 4);
  for (const [offset, act] of actions.slice(startIdx).entries()) {
    pushUniqueTraceRow(rows, seen, {
      key: `act-${startIdx + offset}`,
      glyph: traceGlyphForOutcome(act.outcome),
      text: formatTraceLabel(act.action, act.resource),
      meta: act.outcome,
    });
  }
}

function appendAuditTraces(
  rows: SemiDetailTraceRow[],
  seen: Set<string>,
  transcript: ShiftTranscript,
): void {
  for (const au of transcript.audit_entries) {
    if (rows.length >= 4) break;
    pushUniqueTraceRow(rows, seen, {
      key: `au-${au.audit_id}`,
      glyph: traceGlyphForOutcome(au.outcome),
      text: formatTraceLabel(au.action, au.resource),
      meta: formatRelativeNs(au.occurred_at_ns).replace(/\s+ago$/, ""),
    });
  }
}

function appendTranscriptTraces(
  rows: SemiDetailTraceRow[],
  seen: Set<string>,
  transcript: ShiftTranscript,
): void {
  appendReceiptActionTraces(rows, seen, transcript);
  if (rows.length < 4) {
    appendAuditTraces(rows, seen, transcript);
  }
}

function buildSemiDetailTraceItems(
  transcript: ShiftTranscript | null,
  selectedRecentTrace: readonly DeskTraceLine[] | undefined,
): SemiDetailTraceRow[] {
  const rows: SemiDetailTraceRow[] = [];
  const seen = new Set<string>();
  if (transcript) {
    appendTranscriptTraces(rows, seen, transcript);
  }
  if (rows.length === 0 && selectedRecentTrace) {
    for (const [idx, line] of selectedRecentTrace.entries()) {
      pushUniqueTraceRow(rows, seen, {
        key: `tr-${idx}`,
        glyph: line.glyph,
        text: line.text,
        live: line.tone === "live",
      });
    }
  }
  return rows.slice(0, 5);
}

function isEditableEventTarget(target: EventTarget | null): boolean {
  return (
    target instanceof HTMLElement &&
    (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.isContentEditable)
  );
}

function PeerIlluminatedStrip({
  viewports,
  selected,
  agents,
  onSelect,
}: {
  viewports: readonly AgentDeskViewport[];
  selected: AgentDeskViewport;
  agents: readonly AgentItem[];
  onSelect: (agentId: string | null) => void;
}) {
  const peerSet = new Set(selected.peerIds);
  const selectedIndex = viewports.findIndex((v) => v.agentId === selected.agentId);
  const slotWidth = viewports.length > 0 ? 1000 / viewports.length : 1000;
  const selX = (selectedIndex + 0.5) * slotWidth;
  const arcTargets = viewports
    .map((v, idx) => ({ v, idx }))
    .filter(({ v }) => peerSet.has(v.agentId));

  return (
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
                agents={agents}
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
  );
}

function SemiDetailTraceZone({
  selected,
  isShiftRunning,
  traceItems,
  selectedFilePath,
  filePreview,
  loadingFile,
  onSelectFile,
  onOpenRepoFile,
}: {
  selected: AgentDeskViewport;
  isShiftRunning: boolean;
  traceItems: readonly SemiDetailTraceRow[];
  selectedFilePath: string | null;
  filePreview: RepoFileContent | null;
  loadingFile: boolean;
  onSelectFile: (path: string | null) => void;
  onOpenRepoFile: (path: string) => void;
}) {
  return (
    <div className="sd-semi-zone sd-semi-zone-trace">
      <div className="sd-semi-zone-head">
        <span className="sd-vis-subcap">
          {isShiftRunning ? "LIVE SHIFT TRACE" : "LATEST SHIFT & DESK FILES"}
        </span>
        {selected.latestShift && (
          <span className="sd-mono sd-semi-meta">{selected.latestShift.shift_id.slice(-8)}</span>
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
                onClick={() => onSelectFile(active ? null : f.path)}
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
                onClick={() => onOpenRepoFile(selectedFilePath)}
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
  );
}

function SemiDetailWorkZone({
  selected,
  onOpenBoardSignOff,
  onOpenWorkDetail,
  onOpenDiffReview,
}: {
  selected: AgentDeskViewport;
  onOpenBoardSignOff: () => void;
  onOpenWorkDetail: (workId: string) => void;
  onOpenDiffReview: (workId: string) => void;
}) {
  const activeWork = selected.activeWork;
  const workBranch = activeWork ? extractWorkBranch(activeWork) : null;

  return (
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

      {activeWork?.description ? (
        <p className="sd-semi-work-desc">
          {activeWork.description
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
        {activeWork && (
          <Button
            type="button"
            emphasis="quiet"
            size="compact"
            onClick={() => onOpenWorkDetail(activeWork.work_id)}
          >
            Open work
          </Button>
        )}
        {activeWork && workBranch && (
          <Button
            type="button"
            emphasis="quiet"
            size="compact"
            onClick={() => onOpenDiffReview(activeWork.work_id)}
          >
            Review diff
          </Button>
        )}
      </div>
    </div>
  );
}

function SemiDetailIdentityZone({
  selected,
  agents,
  steerDraft,
  overrideUnlocked,
  sendingSteer,
  onSelect,
  onOpenDesk,
  onChangeSteerDraft,
  onChangeOverrideUnlocked,
  onSteerSubmit,
}: {
  selected: AgentDeskViewport;
  agents: readonly AgentItem[];
  steerDraft: string;
  overrideUnlocked: boolean;
  sendingSteer: boolean;
  onSelect: (agentId: string | null) => void;
  onOpenDesk: (agentId: string) => void;
  onChangeSteerDraft: (value: string) => void;
  onChangeOverrideUnlocked: (value: boolean) => void;
  onSteerSubmit: (e: FormEvent) => void;
}) {
  const canSteer = selected.isCeo || overrideUnlocked;

  return (
    <div className="sd-semi-zone sd-semi-zone-identity">
      <div className="sd-semi-id-top">
        <AgentGlyph
          agentId={selected.agentId}
          agents={agents}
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

      <form className="sd-semi-steer" onSubmit={onSteerSubmit}>
        {!selected.isCeo && (
          <Checkbox
            label="Emergency Board override (bypass CEO chain)"
            checked={overrideUnlocked}
            onCheckedChange={(v) => onChangeOverrideUnlocked(v === true)}
          />
        )}
        <div className="sd-semi-steer-row">
          <TextField
            label={`Queue follow-up for ${selected.name}`}
            hiddenLabel
            size="compact"
            placeholder={
              canSteer
                ? `Send follow-up to ${selected.name}…`
                : `Enable Board override to steer ${selected.name} directly`
            }
            disabled={!canSteer}
            value={steerDraft}
            onChange={(e) => onChangeSteerDraft(e.target.value)}
          />
          <Button
            type="submit"
            emphasis="quiet"
            size="compact"
            disabled={sendingSteer || !steerDraft.trim() || !canSteer}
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
  );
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

  const selectedAgentKey = selected?.agentId ?? "";
  const [draftState, setDraftState] = useState<AgentDraftState>(() => emptyDraft(selectedAgentKey));
  const [sendingSteer, setSendingSteer] = useState(false);

  const activeDraft =
    draftState.agentId === selectedAgentKey ? draftState : emptyDraft(selectedAgentKey);

  const updateDraft = (patch: Partial<Omit<AgentDraftState, "agentId">>) => {
    setDraftState((prev) => ({
      ...(prev.agentId === selectedAgentKey ? prev : emptyDraft(selectedAgentKey)),
      ...patch,
    }));
  };

  useWindowEvent(
    "keydown",
    (e) => {
      if (e.key !== "Escape" || isEditableEventTarget(e.target)) return;
      e.preventDefault();
      e.stopPropagation();
      onSelect(null);
    },
    { enabled: selected !== null, capture: true },
  );

  const activeShiftId = selected?.latestShift?.shift_id ?? null;
  const isShiftRunning = selected?.runningShift !== null;
  const instanceId = data.status?.instance_id ?? "";

  const transcriptQuery = useQuery({
    queryKey: [
      ...SHIFT_TRANSCRIPT_QUERY_ROOT,
      client?.baseUrl ?? "",
      instanceId,
      activeShiftId ?? "",
    ],
    queryFn: async ({ signal }) => {
      if (!client || !activeShiftId) {
        throw new Error("Missing shift transcript query context.");
      }
      return client.getShiftTranscript(activeShiftId, { signal });
    },
    enabled: Boolean(client && activeShiftId),
    refetchInterval: isShiftRunning ? 3500 : false,
    staleTime: 0,
  });

  const filePreviewQuery = useQuery({
    queryKey: [
      ...REPO_DETAIL_QUERY_ROOT,
      "preview",
      client?.baseUrl ?? "",
      instanceId,
      activeDraft.selectedFilePath ?? "",
    ],
    queryFn: async ({ signal }) => {
      if (!client || !activeDraft.selectedFilePath) {
        throw new Error("Missing file preview query context.");
      }
      return client.readRepoFile(activeDraft.selectedFilePath, "main", { signal });
    },
    enabled: Boolean(client && activeDraft.selectedFilePath),
    staleTime: 0,
  });

  const transcript = transcriptQuery.data ?? null;
  const selectedRecentTrace = selected?.recentTrace;
  const traceItems = useMemo(
    () => buildSemiDetailTraceItems(transcript, selectedRecentTrace),
    [selectedRecentTrace, transcript],
  );

  if (!selected) return null;

  const handleSteerSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const msg = activeDraft.steerDraft.trim();
    if (!client || !msg || (!selected.isCeo && !activeDraft.overrideUnlocked)) return;
    setSendingSteer(true);
    try {
      await client.steerAgent(selected.agentId, "follow_up", msg);
      updateDraft({ steerDraft: "" });
      pushToast(`Queued note for ${selected.name}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not send note.");
    } finally {
      setSendingSteer(false);
    }
  };

  return (
    <section className="sd-semi-shell" aria-label={`Semi-detail inspector for ${selected.name}`}>
      <PeerIlluminatedStrip
        viewports={viewports}
        selected={selected}
        agents={data.agents}
        onSelect={onSelect}
      />

      <section className="sd-semi-deck">
        <SemiDetailTraceZone
          selected={selected}
          isShiftRunning={isShiftRunning}
          traceItems={traceItems}
          selectedFilePath={activeDraft.selectedFilePath}
          filePreview={filePreviewQuery.data ?? null}
          loadingFile={filePreviewQuery.isPending}
          onSelectFile={(path) => updateDraft({ selectedFilePath: path })}
          onOpenRepoFile={openRepoFile}
        />

        <SemiDetailWorkZone
          selected={selected}
          onOpenBoardSignOff={onOpenBoardSignOff}
          onOpenWorkDetail={openWorkDetail}
          onOpenDiffReview={openDiffReview}
        />

        <SemiDetailIdentityZone
          selected={selected}
          agents={data.agents}
          steerDraft={activeDraft.steerDraft}
          overrideUnlocked={activeDraft.overrideUnlocked}
          sendingSteer={sendingSteer}
          onSelect={onSelect}
          onOpenDesk={onOpenDesk}
          onChangeSteerDraft={(value) => updateDraft({ steerDraft: value })}
          onChangeOverrideUnlocked={(value) => updateDraft({ overrideUnlocked: value })}
          onSteerSubmit={(e) => void handleSteerSubmit(e)}
        />
      </section>
    </section>
  );
}
