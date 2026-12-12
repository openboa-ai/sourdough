import {
  Badge,
  Button,
  ButtonGroup,
  Divider,
  EmptyResult,
  Grid,
  GuardbandTray,
  Heading,
  Inline,
  List,
  ListRow,
  MetricCard,
  Notice,
  Stack,
  Surface,
  Text,
  TextField,
} from "@openboa/yogurt";
import { HonestRealityTray } from "@openboa/yogurt/agent-kit";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import type {
  BriefingOutcomeItem,
  BriefingResponse,
  FindingItem,
  ProposalItem,
  SovereignQueueItem,
} from "../api/types";
import { ProposalDecisionCard } from "../components/ProposalDecisionCard";
import type { SurfaceId } from "../router/routes";
import {
  formatMicrosUsd,
  formatPercentOrDash,
  formatRateOrDash,
  formatUtcShort,
} from "../state/format";
import { useSovereignNode } from "../state/nodeStore";

function OutcomeGroup({
  title,
  tone,
  items,
  isDisconnected,
  checked,
  onUndo,
}: {
  readonly title: string;
  readonly tone: "success" | "neutral";
  readonly items: readonly BriefingOutcomeItem[];
  readonly isDisconnected: boolean;
  readonly checked: boolean;
  readonly onUndo: (taskId: string) => void;
}) {
  if (items.length === 0) return null;
  return (
    <Stack gap={8}>
      <Inline gap={8} align="center">
        <Text variant="label">{title}</Text>
        <Badge tone={tone}>{String(items.length)}</Badge>
      </Inline>
      <List label={title} divided>
        {items.map((item) => (
          <ListRow
            key={item.task_id}
            title={item.title}
            description={
              checked
                ? `${String(item.checks_passed)}/${String(item.checks_executed)} checks passed · ${formatUtcShort(item.completed_at)}`
                : `0 checks configured · ${formatUtcShort(item.completed_at)}`
            }
            actions={
              item.rollback_ref !== null && item.reverted_at === null ? (
                <Button
                  emphasis="quiet"
                  size="compact"
                  tone="danger"
                  disabled={isDisconnected}
                  onClick={() => onUndo(item.task_id)}
                >
                  Undo
                </Button>
              ) : item.reverted_at !== null ? (
                <Badge tone="neutral">Reverted</Badge>
              ) : null
            }
          />
        ))}
      </List>
    </Stack>
  );
}

function FindingsSection({
  findings,
  isPaused,
  isDisconnected,
  onPromote,
  onDismiss,
}: {
  readonly findings: readonly FindingItem[];
  readonly isPaused: boolean;
  readonly isDisconnected: boolean;
  readonly onPromote: (findingId: string) => void;
  readonly onDismiss: (findingId: string) => void;
}) {
  if (findings.length === 0) return null;
  return (
    <>
      <Divider />
      <Stack gap={8}>
        <Heading level={4}>Open Reality Findings</Heading>
        <List label="Open findings" divided>
          {findings.map((f) => (
            <ListRow
              key={f.finding_id}
              title={f.title}
              description={`${f.kind} — ${f.summary}`}
              actions={
                <ButtonGroup label={`Actions for ${f.title}`}>
                  <Button
                    emphasis="soft"
                    size="compact"
                    disabled={isPaused || isDisconnected}
                    onClick={() => onPromote(f.finding_id)}
                  >
                    Promote
                  </Button>
                  <Button
                    emphasis="quiet"
                    size="compact"
                    disabled={isDisconnected}
                    onClick={() => onDismiss(f.finding_id)}
                  >
                    Dismiss
                  </Button>
                </ButtonGroup>
              }
            />
          ))}
        </List>
      </Stack>
    </>
  );
}

function SovereignQueueSection({
  pendingProposals,
  nonProposalQueue,
  isPaused,
  isDisconnected,
  onNavigateSurface,
  onResolveProposal,
}: {
  readonly pendingProposals: readonly ProposalItem[];
  readonly nonProposalQueue: readonly SovereignQueueItem[];
  readonly isPaused: boolean;
  readonly isDisconnected: boolean;
  readonly onNavigateSurface: (surface: SurfaceId) => void;
  readonly onResolveProposal: (input: {
    readonly proposalId: string;
    readonly decision: "approve" | "steer" | "reject";
    readonly payloadSha256: string;
    readonly resolutionNote: string | null;
  }) => Promise<void>;
}) {
  const total = pendingProposals.length + nonProposalQueue.length;
  if (total === 0) return null;
  return (
    <Stack gap={12}>
      <Inline justify="between" align="center">
        <Heading level={3}>Sovereign Queue</Heading>
        <Badge tone="warning">{String(total)} waiting on you</Badge>
      </Inline>

      {pendingProposals.map((prop) => (
        <ProposalDecisionCard
          key={prop.proposal_id}
          proposal={prop}
          companyPaused={isPaused}
          disconnected={isDisconnected}
          onNavigateReconcile={() => onNavigateSurface("audit")}
          onResolve={onResolveProposal}
        />
      ))}

      {nonProposalQueue.length > 0 ? (
        <Surface variant="raised" className="sd-panel">
          <List label="Operational blockers" divided>
            {nonProposalQueue.map((item) => (
              <ListRow
                key={`${item.kind}-${item.id}`}
                title={item.summary}
                description={`${item.kind} · ${item.id}`}
                actions={
                  <Button
                    emphasis="soft"
                    size="compact"
                    onClick={() =>
                      onNavigateSurface(item.kind === "external_action_unknown" ? "audit" : "work")
                    }
                  >
                    Inspect
                  </Button>
                }
              />
            ))}
          </List>
        </Surface>
      ) : null}
    </Stack>
  );
}

function PulsePanel({ briefing }: { readonly briefing: BriefingResponse }) {
  const budget = briefing.budget;
  const vitals = briefing.vital_signs;
  const spentUsd = Math.round(budget.daily_spent_micros / 10_000) / 100;
  const limitUsd = Math.max(0.01, Math.round(budget.daily_budget_micros / 10_000) / 100);
  return (
    <Surface variant="raised" className="sd-panel">
      <Stack gap={16}>
        <Inline justify="between" align="center" wrap gap={8}>
          <Heading level={3}>Autonomy & Economics Pulse</Heading>
          <Text variant="meta" tabular>
            {`UTC ${budget.utc_date} · ${vitals.coverage_complete ? "Complete window" : "Sample capped"}`}
          </Text>
        </Inline>

        <GuardbandTray
          className="sd-meter-full"
          label="Daily operating spend"
          value={spentUsd}
          limit={limitUsd}
          max={limitUsd}
          unit="USD"
          slots={24}
          detail={`${formatMicrosUsd(budget.daily_spent_micros)} of ${formatMicrosUsd(budget.daily_budget_micros)}`}
        />

        {!vitals.coverage_complete ? (
          <HonestRealityTray
            title="Partial Telemetry Window"
            reason="Sample window reached its deterministic cap before covering the full 7-day range."
            elapsedLabel="capped"
            tone="stale"
          />
        ) : null}

        <Grid gap={12} className="sd-vital-grid">
          <MetricCard
            label="Autonomous Completion"
            value={formatPercentOrDash(
              vitals.autonomous_completion_rate.value,
              vitals.autonomous_completion_rate.sample_size,
            )}
            detail={`n = ${String(vitals.autonomous_completion_rate.sample_size)}`}
          />
          <MetricCard
            label="Human-Interrupt Rate"
            value={formatRateOrDash(
              vitals.human_interrupt_rate.value,
              vitals.human_interrupt_rate.sample_size,
            )}
            detail={`proposals / verified (n = ${String(vitals.human_interrupt_rate.sample_size)})`}
          />
          <MetricCard
            label="Merge Stability"
            value={formatPercentOrDash(
              vitals.stability_rate.value,
              vitals.stability_rate.sample_size,
            )}
            detail={`unreverted (n = ${String(vitals.stability_rate.sample_size)})`}
          />
          <MetricCard
            label="Verified / USD"
            value={formatRateOrDash(
              vitals.verified_outcomes_per_usd.value,
              vitals.verified_outcomes_per_usd.sample_size,
            )}
            detail={`n = ${String(vitals.verified_outcomes_per_usd.sample_size)}`}
          />
        </Grid>
      </Stack>
    </Surface>
  );
}

export function BriefingWorkspace() {
  const { client, activeCompany, briefing, connectionStatus, navigateSurface, refreshAll } =
    useSovereignNode();

  const [goalTitle, setGoalTitle] = useState("");
  const [goalBusy, setGoalBusy] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);

  const companyId = activeCompany?.company_id ?? null;
  const isPaused = activeCompany?.paused ?? false;
  const isDisconnected = connectionStatus === "disconnected";

  const proposalsQuery = useQuery({
    queryKey: ["company", companyId, "proposals", "pending"],
    enabled: companyId !== null,
    queryFn: async ({ signal }) =>
      companyId ? (await client.listPendingProposals(companyId, signal)).items : [],
  });

  if (!activeCompany || !briefing) {
    return (
      <EmptyResult
        title="No active sovereign company"
        description="Use New in the sidebar or run `sourdough company create` to initialize an isolated local company."
      />
    );
  }

  const pendingProposals = (proposalsQuery.data ?? []).filter((p) => p.status === "pending");
  const loadedPendingIds = new Set(pendingProposals.map((p) => p.proposal_id));
  const nonProposalQueue = briefing.sovereign_queue.filter(
    (q) => q.kind !== "proposal" || !loadedPendingIds.has(q.id),
  );
  const hasOutcomes =
    briefing.check_verified_merges.length > 0 ||
    briefing.unchecked_merges.length > 0 ||
    briefing.zero_diff_completions.length > 0;

  const handleLaunchGoal = async () => {
    const trimmed = goalTitle.trim();
    if (!trimmed) return;
    setGoalBusy(true);
    setFeedback(null);
    try {
      await client.createTask(activeCompany.company_id, { title: trimmed, description: trimmed });
      setGoalTitle("");
      setFeedback(`Launched goal: "${trimmed}"`);
      await refreshAll();
    } catch (err: unknown) {
      setFeedback(err instanceof Error ? err.message : "Failed to launch goal.");
    } finally {
      setGoalBusy(false);
    }
  };

  const handleUndo = async (taskId: string) => {
    setFeedback(null);
    try {
      await client.undoTask(activeCompany.company_id, taskId, null);
      await refreshAll();
    } catch (err: unknown) {
      setFeedback(err instanceof Error ? err.message : "Undo failed.");
    }
  };

  return (
    <Stack gap={24} className="sd-surface-stack">
      <Surface variant="raised" className="sd-panel">
        <Stack gap={12}>
          <Inline justify="between" align="center" wrap gap={8}>
            <Heading level={3}>Direct</Heading>
            <Text variant="meta">
              {`${briefing.last_visited_at ? `Since ${formatUtcShort(briefing.last_visited_at)}` : "Since company creation"} · As of ${formatUtcShort(briefing.as_of)}`}
            </Text>
          </Inline>
          <Inline gap={8} align="end" wrap>
            <div className="sd-grow">
              <TextField
                label="Goal"
                hiddenLabel
                placeholder="Give your company a clear outcome to verify and ship..."
                value={goalTitle}
                disabled={isPaused || isDisconnected}
                onChange={(e) => setGoalTitle(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") void handleLaunchGoal();
                }}
              />
            </div>
            <Button
              emphasis="filled"
              tone="brand"
              disabled={isPaused || isDisconnected || goalTitle.trim().length === 0}
              pending={goalBusy}
              onClick={() => void handleLaunchGoal()}
            >
              Launch Goal
            </Button>
          </Inline>
          {feedback ? (
            <Text as="p" variant="help">
              {feedback}
            </Text>
          ) : null}
        </Stack>
      </Surface>

      <SovereignQueueSection
        pendingProposals={pendingProposals}
        nonProposalQueue={nonProposalQueue}
        isPaused={isPaused}
        isDisconnected={isDisconnected}
        onNavigateSurface={navigateSurface}
        onResolveProposal={async (input) => {
          await client.resolveProposal(activeCompany.company_id, input.proposalId, {
            decision: input.decision,
            payload_sha256: input.payloadSha256,
            resolution_note: input.resolutionNote,
          });
          await refreshAll();
        }}
      />

      <Surface variant="raised" className="sd-panel">
        <Stack gap={16}>
          <Inline justify="between" align="center" wrap gap={8}>
            <Stack gap={2}>
              <Heading level={3}>Since Last Visit</Heading>
              <Text variant="meta">
                Zero-LLM structural delta — check-verified merges separated from unchecked work
              </Text>
            </Stack>
            <Button
              emphasis="soft"
              size="compact"
              disabled={isDisconnected}
              onClick={() =>
                void client
                  .ackBriefing(activeCompany.company_id)
                  .then(() => refreshAll())
                  .catch((err: unknown) =>
                    setFeedback(err instanceof Error ? err.message : "Failed to mark caught up."),
                  )
              }
            >
              Mark Caught Up
            </Button>
          </Inline>

          {!hasOutcomes ? (
            <EmptyResult
              title="All quiet since your last visit"
              description="Autonomous completions, check-verified merges, and self-evolution updates appear here when ready."
            />
          ) : (
            <Stack gap={12}>
              <OutcomeGroup
                title="Check-Verified Merges"
                tone="success"
                items={briefing.check_verified_merges}
                isDisconnected={isDisconnected}
                checked
                onUndo={(id) => void handleUndo(id)}
              />
              <OutcomeGroup
                title="Unchecked Merges"
                tone="neutral"
                items={briefing.unchecked_merges}
                isDisconnected={isDisconnected}
                checked={false}
                onUndo={(id) => void handleUndo(id)}
              />
              {briefing.learning_merges.length > 0 ? (
                <Notice title="Autonomous Self-Evolution" tone="neutral">
                  {String(briefing.learning_merges.length)} P3 learning updates merged cleanly since
                  your last visit.
                </Notice>
              ) : null}
            </Stack>
          )}

          <FindingsSection
            findings={briefing.open_findings}
            isPaused={isPaused}
            isDisconnected={isDisconnected}
            onPromote={(id) =>
              void client
                .promoteFinding(activeCompany.company_id, id)
                .then(() => refreshAll())
                .catch((err: unknown) =>
                  setFeedback(err instanceof Error ? err.message : "Failed to promote finding."),
                )
            }
            onDismiss={(id) =>
              void client
                .updateFinding(activeCompany.company_id, id, "dismissed")
                .then(() => refreshAll())
                .catch((err: unknown) =>
                  setFeedback(err instanceof Error ? err.message : "Failed to dismiss finding."),
                )
            }
          />
        </Stack>
      </Surface>

      <PulsePanel briefing={briefing} />
    </Stack>
  );
}
