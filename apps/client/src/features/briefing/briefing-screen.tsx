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
  BriefingSnapshot,
  PresenceState,
  ProposalRecord,
  ResolveProposalInput,
} from "../../api/types";
import { formatMicrosUsd, formatShortTimestamp } from "../../shared/money";
import { ProposalsSection } from "./proposals-section";

interface BriefingScreenProps {
  readonly briefing: BriefingSnapshot;
  readonly lastSyncedAt: string | null;
  readonly syncError: string | null;
  readonly onRefresh: () => void;
  readonly onPause: (reason: string) => Promise<void>;
  readonly onResume: () => Promise<void>;
  readonly onResolveProposal: (
    proposalId: string,
    input: ResolveProposalInput,
  ) => Promise<ProposalRecord>;
}

const PRESENCE_META: Record<PresenceState, { readonly label: string; readonly tone: Tone }> = {
  waiting_on_you: { label: "Waiting on you", tone: "warning" },
  working: { label: "Working autonomously", tone: "brand" },
  quiet: { label: "Quiet ($0 idle)", tone: "neutral" },
};

/** Calm `$0`-LLM Founder Briefing: Presence, Spend, and `0ms` Company Pause. */
export function BriefingScreen({
  briefing,
  lastSyncedAt,
  syncError,
  onRefresh,
  onPause,
  onResume,
  onResolveProposal,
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
            ? `Observed at ${formatShortTimestamp(lastSyncedAt)} · ${briefing.pending_proposals.length} pending stops`
            : `${briefing.pending_proposals.length} pending stops`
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

      {syncError !== null && (
        <HonestRealityTray
          title="Control Plane observation degraded"
          reason={syncError}
          tone="stale"
          retryLabel="Retry"
          onRetry={onRefresh}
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
          source="SQLite WAL"
        />
      </div>

      <ProposalsSection proposals={briefing.pending_proposals} onResolve={onResolveProposal} />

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
