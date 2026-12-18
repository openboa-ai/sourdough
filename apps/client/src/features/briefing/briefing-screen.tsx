import {
  Badge,
  Button,
  ButtonGroup,
  ConfirmDialog,
  MetricCard,
  PageHeader,
  Stack,
  TextField,
  type Tone,
} from "@openboa/yogurt";
import { HonestRealityTray } from "@openboa/yogurt/agent-kit";
import { useState } from "react";
import type {
  AgentSummaryItem,
  BriefingSnapshot,
  ControlPlaneEvent,
  CreateWorkInput,
  PresenceState,
  ProposalRecord,
  ResolveProposalInput,
  WorkSummary,
} from "../../api/types";
import { formatMicrosUsd, formatShortTimestamp } from "../../shared/money";
import { ProposalsSection } from "./proposals-section";
import { WorkSection } from "./work-section";

interface BriefingScreenProps {
  readonly briefing: BriefingSnapshot;
  readonly workItems: readonly WorkSummary[];
  readonly workTruncated: boolean;
  readonly agents: readonly AgentSummaryItem[];
  readonly events: readonly ControlPlaneEvent[];
  readonly lastSyncedAt: string | null;
  readonly streamState: "live" | "connecting" | "degraded";
  readonly syncError: string | null;
  readonly onRefresh: () => void;
  readonly onReconnectStream: () => void;
  readonly onPause: (reason: string) => Promise<void>;
  readonly onResume: () => Promise<void>;
  readonly onResolveProposal: (
    proposalId: string,
    input: ResolveProposalInput,
  ) => Promise<ProposalRecord>;
  readonly onCreateWork: (input: CreateWorkInput) => Promise<void>;
  readonly onSteerWork: (workId: string, note: string) => Promise<void>;
  readonly onCancelWork: (workId: string, reason: string) => Promise<void>;
}

const PRESENCE_META: Record<PresenceState, { readonly label: string; readonly tone: Tone }> = {
  waiting_on_you: { label: "Waiting on you", tone: "warning" },
  working: { label: "Working autonomously", tone: "brand" },
  quiet: { label: "Quiet ($0 idle)", tone: "neutral" },
};

/** Calm `$0`-LLM Founder Briefing: Presence, Spend, Human Stops, Work Board, and `0ms` Pause. */
export function BriefingScreen({
  briefing,
  workItems,
  workTruncated,
  agents,
  events,
  lastSyncedAt,
  streamState,
  syncError,
  onRefresh,
  onReconnectStream,
  onPause,
  onResume,
  onResolveProposal,
  onCreateWork,
  onSteerWork,
  onCancelWork,
}: BriefingScreenProps) {
  const [pauseOpen, setPauseOpen] = useState(false);
  const [pauseReason, setPauseReason] = useState("Founder inspection pause");
  const [pauseBusy, setPauseBusy] = useState(false);

  const isPaused = briefing.status === "paused";
  const presenceMeta = PRESENCE_META[briefing.presence];

  async function handleResume(): Promise<void> {
    setPauseBusy(true);
    try {
      await onResume();
    } finally {
      setPauseBusy(false);
    }
  }

  return (
    <Stack gap={24}>
      <PageHeader
        eyebrow={`Company OS · ${briefing.company_id}`}
        title={briefing.company_name}
        detail={
          lastSyncedAt
            ? `Observed at ${formatShortTimestamp(lastSyncedAt)} · ${agents.length} registered agents`
            : `${agents.length} registered agents`
        }
        leading={
          <Badge tone={isPaused ? "danger" : presenceMeta.tone} dot>
            {isPaused ? "Paused (0ms)" : presenceMeta.label}
          </Badge>
        }
        action={
          <ButtonGroup label="Company controls">
            <Button emphasis="quiet" size="compact" onClick={onRefresh}>
              Refresh
            </Button>
            {isPaused ? (
              <Button
                tone="brand"
                size="compact"
                pending={pauseBusy}
                onClick={() => {
                  void handleResume();
                }}
              >
                Resume company
              </Button>
            ) : (
              <Button
                tone="danger"
                emphasis="soft"
                size="compact"
                onClick={() => {
                  setPauseOpen(true);
                }}
              >
                0ms Pause
              </Button>
            )}
          </ButtonGroup>
        }
      />

      {isPaused && (
        <HonestRealityTray
          title="Company paused at 0ms boundary"
          reason={
            briefing.pause_reason ??
            "All active worker tokens and outbound proxies are revoked until you resume."
          }
          tone="breach"
          retryLabel="Resume company"
          pending={pauseBusy}
          onRetry={() => {
            void handleResume();
          }}
        />
      )}

      {(streamState === "degraded" || syncError !== null) && (
        <HonestRealityTray
          title="Live Control Plane observation degraded"
          reason={
            syncError ??
            "SSE event stream interrupted; displayed counts reflect the last confirmed snapshot."
          }
          tone="stale"
          retryLabel={streamState === "degraded" ? "Reconnect" : "Retry"}
          onRetry={streamState === "degraded" ? onReconnectStream : onRefresh}
        />
      )}

      <div className="sd-metrics-grid">
        <MetricCard
          label="Daily spend"
          value={formatMicrosUsd(briefing.spend.daily_spent_micros)}
          source="SQLite ledger"
          asOf={briefing.spend.day_key}
        />
        <MetricCard
          label="Monthly spend"
          value={formatMicrosUsd(briefing.spend.monthly_spent_micros)}
          source="SQLite ledger"
          asOf={briefing.spend.month_key}
        />
        <MetricCard
          label="Financial committed"
          value={formatMicrosUsd(briefing.spend.financial_committed_micros)}
          detail="Committed and reserved monthly financial actions"
          source="OutboundGateway"
          asOf={briefing.spend.month_key}
        />
        <MetricCard
          label="Active work"
          value={briefing.counts.running}
          detail={`${briefing.counts.waiting} waiting · ${briefing.counts.open_board} open board`}
          source={streamState === "live" ? "SSE + 15s sync" : "15s snapshot"}
        />
      </div>

      <ProposalsSection proposals={briefing.pending_proposals} onResolve={onResolveProposal} />

      <WorkSection
        completedWork={briefing.completed_work}
        workItems={workItems}
        workTruncated={workTruncated}
        agents={agents}
        events={events}
        onCreateWork={onCreateWork}
        onSteerWork={onSteerWork}
        onCancelWork={onCancelWork}
      />

      <ConfirmDialog
        open={pauseOpen}
        onOpenChange={setPauseOpen}
        commitment="click"
        pending={pauseBusy}
        decision={{
          id: briefing.company_id,
          revision: briefing.status,
          title: "Trigger 0ms Company Pause",
          consequence:
            "Immediately revokes every active worker MCP and LLM proxy token and halts scheduled dispatch until you resume.",
          confirmLabel: "Pause company now",
          available: !isPaused,
          destructive: true,
          reversibility: "reversible",
        }}
        onConfirm={async () => {
          setPauseBusy(true);
          try {
            await onPause(pauseReason);
          } finally {
            setPauseBusy(false);
          }
        }}
      >
        <TextField
          id="sd-pause-reason"
          label="Pause reason"
          value={pauseReason}
          onChange={(event) => {
            setPauseReason(event.currentTarget.value);
          }}
        />
      </ConfirmDialog>
    </Stack>
  );
}
