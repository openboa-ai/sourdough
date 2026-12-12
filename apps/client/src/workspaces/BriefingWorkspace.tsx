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
  AgentItem,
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

function OutcomeGroup(p: {
  readonly title: string;
  readonly tone: "success" | "neutral";
  readonly items: readonly BriefingOutcomeItem[];
  readonly isDisconnected: boolean;
  readonly mode: "checked" | "unchecked" | "zero_diff";
  readonly onUndo: (taskId: string) => void;
}) {
  if (p.items.length === 0) return null;
  const formatDesc = (item: BriefingOutcomeItem): string => {
    const when = formatUtcShort(item.completed_at);
    if (p.mode === "checked") {
      return `${String(item.checks_passed)}/${String(item.checks_executed)} checks passed · ${when}`;
    }
    return p.mode === "zero_diff"
      ? `Zero-diff completion · ${when}`
      : `0 checks configured · ${when}`;
  };
  return (
    <Stack gap={8}>
      <Inline gap={8} align="center">
        <Text variant="label">{p.title}</Text>
        <Badge tone={p.tone}>{String(p.items.length)}</Badge>
      </Inline>
      <List label={p.title} divided>
        {p.items.map((item) => (
          <ListRow
            key={item.task_id}
            title={item.title}
            description={formatDesc(item)}
            actions={
              item.rollback_ref !== null && item.reverted_at === null ? (
                <Button
                  emphasis="quiet"
                  size="compact"
                  tone="danger"
                  disabled={p.isDisconnected}
                  onClick={() => p.onUndo(item.task_id)}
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

function FindingsSection(p: {
  readonly findings: readonly FindingItem[];
  readonly isPaused: boolean;
  readonly isDisconnected: boolean;
  readonly onPromote: (findingId: string) => void;
  readonly onDismiss: (findingId: string) => void;
}) {
  if (p.findings.length === 0) return null;
  return (
    <>
      <Divider />
      <Stack gap={8}>
        <Heading level={4}>Open Reality Findings</Heading>
        <List label="Open findings" divided>
          {p.findings.map((f) => (
            <ListRow
              key={f.finding_id}
              title={f.title}
              description={`${f.kind} — ${f.summary}`}
              actions={
                <ButtonGroup label={`Actions for ${f.title}`}>
                  <Button
                    emphasis="soft"
                    size="compact"
                    disabled={p.isPaused || p.isDisconnected}
                    onClick={() => p.onPromote(f.finding_id)}
                  >
                    Promote
                  </Button>
                  <Button
                    emphasis="quiet"
                    size="compact"
                    disabled={p.isDisconnected}
                    onClick={() => p.onDismiss(f.finding_id)}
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

function SovereignQueueSection(p: {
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
  const total = p.pendingProposals.length + p.nonProposalQueue.length;
  if (total === 0) return null;
  return (
    <Stack gap={12}>
      <Inline justify="between" align="center">
        <Heading level={3}>Sovereign Queue</Heading>
        <Badge tone="warning">{String(total)} waiting on you</Badge>
      </Inline>
      {p.pendingProposals.map((prop) => (
        <ProposalDecisionCard
          key={prop.proposal_id}
          proposal={prop}
          companyPaused={p.isPaused}
          disconnected={p.isDisconnected}
          onNavigateReconcile={() => p.onNavigateSurface("audit")}
          onResolve={p.onResolveProposal}
        />
      ))}
      {p.nonProposalQueue.length > 0 ? (
        <Surface variant="raised" className="sd-panel">
          <List label="Operational blockers" divided>
            {p.nonProposalQueue.map((item) => (
              <ListRow
                key={`${item.kind}-${item.id}`}
                title={item.summary}
                description={`${item.kind} · ${item.id}`}
                actions={
                  <Button
                    emphasis="soft"
                    size="compact"
                    onClick={() =>
                      p.onNavigateSurface(
                        item.kind === "external_action_unknown" ? "audit" : "work",
                      )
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
  const { budget, vital_signs: v } = briefing;
  const spentUsd = Math.round(budget.daily_spent_micros / 10_000) / 100;
  const limitUsd = Math.max(0.01, Math.round(budget.daily_budget_micros / 10_000) / 100);
  const cards: readonly (readonly [string, string, string])[] = [
    [
      "Autonomous Completion",
      formatPercentOrDash(
        v.autonomous_completion_rate.value,
        v.autonomous_completion_rate.sample_size,
      ),
      `n = ${String(v.autonomous_completion_rate.sample_size)}`,
    ],
    [
      "Human-Interrupt Rate",
      formatRateOrDash(v.human_interrupt_rate.value, v.human_interrupt_rate.sample_size),
      `proposals / verified (n = ${String(v.human_interrupt_rate.sample_size)})`,
    ],
    [
      "Merge Stability",
      formatPercentOrDash(v.stability_rate.value, v.stability_rate.sample_size),
      `unreverted (n = ${String(v.stability_rate.sample_size)})`,
    ],
    [
      "Verified / USD",
      formatRateOrDash(v.verified_outcomes_per_usd.value, v.verified_outcomes_per_usd.sample_size),
      `n = ${String(v.verified_outcomes_per_usd.sample_size)}`,
    ],
  ];
  return (
    <Surface variant="raised" className="sd-panel">
      <Stack gap={16}>
        <Inline justify="between" align="center" wrap gap={8}>
          <Heading level={3}>Autonomy & Economics Pulse</Heading>
          <Text variant="meta" tabular>
            {`UTC ${budget.utc_date} · ${v.coverage_complete ? "Complete window" : "Sample capped"}`}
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
        {!v.coverage_complete ? (
          <HonestRealityTray
            title="Partial Telemetry Window"
            reason="Sample window reached its deterministic cap before covering the full 7-day range."
            elapsedLabel="capped"
            tone="stale"
          />
        ) : null}
        <Grid gap={12} className="sd-vital-grid">
          {cards.map(([label, value, detail]) => (
            <MetricCard key={label} label={label} value={value} detail={detail} />
          ))}
        </Grid>
      </Stack>
    </Surface>
  );
}

function GoalLaunchPanel(p: {
  readonly briefing: BriefingResponse;
  readonly activeAgents: readonly AgentItem[];
  readonly isPaused: boolean;
  readonly isDisconnected: boolean;
  readonly feedback: string | null;
  readonly onLaunch: (title: string, ownerAgentId?: string) => Promise<boolean>;
}) {
  const [goalTitle, setGoalTitle] = useState("");
  const [goalBusy, setGoalBusy] = useState(false);
  const [selectedOwnerId, setSelectedOwnerId] = useState<string | null>(null);
  const locked = p.isPaused || p.isDisconnected || goalBusy;
  const resolvedOwnerId =
    p.activeAgents.length > 1
      ? (p.activeAgents.find((a) => a.agent_id === selectedOwnerId)?.agent_id ??
        p.activeAgents[0]?.agent_id)
      : undefined;
  const submit = async () => {
    const trimmed = goalTitle.trim();
    if (locked || !trimmed) return;
    setGoalBusy(true);
    try {
      if (await p.onLaunch(trimmed, resolvedOwnerId)) setGoalTitle("");
    } finally {
      setGoalBusy(false);
    }
  };
  return (
    <Surface variant="raised" className="sd-panel">
      <Stack gap={12}>
        <Inline justify="between" align="center" wrap gap={8}>
          <Heading level={3}>Direct</Heading>
          <Text variant="meta">
            {`${p.briefing.last_visited_at ? `Since ${formatUtcShort(p.briefing.last_visited_at)}` : "Since creation"} · As of ${formatUtcShort(p.briefing.as_of)}`}
          </Text>
        </Inline>
        <Inline gap={8} align="end" wrap>
          <div className="sd-grow">
            <TextField
              label="Goal"
              hiddenLabel
              placeholder="Give your company a clear outcome to verify and ship..."
              value={goalTitle}
              disabled={locked}
              onChange={(e) => setGoalTitle(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !goalBusy) void submit();
              }}
            />
          </div>
          <Button
            emphasis="filled"
            tone="brand"
            disabled={locked || goalTitle.trim().length === 0}
            pending={goalBusy}
            onClick={() => void submit()}
          >
            Launch Goal
          </Button>
        </Inline>
        {p.activeAgents.length > 1 ? (
          <Inline gap={8} align="center" wrap>
            <Text variant="meta">Owner:</Text>
            <ButtonGroup label="Goal owner agent">
              {p.activeAgents.map((a) => (
                <Button
                  key={a.agent_id}
                  emphasis={a.agent_id === resolvedOwnerId ? "filled" : "quiet"}
                  size="compact"
                  disabled={goalBusy}
                  onClick={() => setSelectedOwnerId(a.agent_id)}
                >
                  {a.name}
                </Button>
              ))}
            </ButtonGroup>
          </Inline>
        ) : null}
        {p.feedback ? (
          <Text as="p" variant="help">
            {p.feedback}
          </Text>
        ) : null}
      </Stack>
    </Surface>
  );
}

export function BriefingWorkspace() {
  const { client, activeCompany, briefing, connectionStatus, navigateSurface, refreshAll } =
    useSovereignNode();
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
  const agentsQuery = useQuery({
    queryKey: ["company", companyId, "agents", "active"],
    enabled: companyId !== null,
    queryFn: async ({ signal }) => {
      if (!companyId) return [];
      const out: AgentItem[] = [];
      for (let cursor: string | null = null, i = 0; i < 10; i++) {
        const pg = await client.listAgents(companyId, { cursor, limit: 100, signal });
        out.push(...pg.items);
        if (!pg.has_more || !pg.next_cursor) break;
        cursor = pg.next_cursor;
      }
      return out.filter((a) => a.status === "active");
    },
  });
  if (!activeCompany || !briefing) {
    return (
      <EmptyResult
        title="No active sovereign company"
        description="Use New in the sidebar or run `sourdough company create` to initialize a company."
      />
    );
  }
  const pendingProposals = (proposalsQuery.data ?? []).filter((p) => p.status === "pending");
  const loadedPendingIds = new Set(pendingProposals.map((p) => p.proposal_id));
  const nonProposalQueue = briefing.sovereign_queue.filter(
    (q) => q.kind !== "proposal" || !loadedPendingIds.has(q.id),
  );
  const outcomeGroups = [
    ["Check-Verified Merges", "success", briefing.check_verified_merges, "checked"],
    ["Unchecked Merges", "neutral", briefing.unchecked_merges, "unchecked"],
    ["Zero-Diff Completions", "neutral", briefing.zero_diff_completions, "zero_diff"],
  ] as const;
  const hasOutcomes = outcomeGroups.some(([, , items]) => items.length > 0);
  const cid = activeCompany.company_id;
  const runAction = (promise: Promise<unknown>, fallback: string) =>
    void promise
      .then(() => refreshAll())
      .catch((err: unknown) => setFeedback(err instanceof Error ? err.message : fallback));
  return (
    <Stack gap={24} className="sd-surface-stack">
      <GoalLaunchPanel
        key={cid}
        briefing={briefing}
        activeAgents={agentsQuery.data ?? []}
        isPaused={isPaused}
        isDisconnected={isDisconnected}
        feedback={feedback}
        onLaunch={async (title, ownerAgentId) => {
          setFeedback(null);
          try {
            await client.createTask(cid, {
              title,
              description: title,
              ...(ownerAgentId ? { owner_agent_id: ownerAgentId } : {}),
            });
            setFeedback(`Launched goal: "${title}"`);
            await refreshAll();
            return true;
          } catch (err: unknown) {
            setFeedback(err instanceof Error ? err.message : "Failed to launch goal.");
            return false;
          }
        }}
      />
      <SovereignQueueSection
        pendingProposals={pendingProposals}
        nonProposalQueue={nonProposalQueue}
        isPaused={isPaused}
        isDisconnected={isDisconnected}
        onNavigateSurface={navigateSurface}
        onResolveProposal={async (input) => {
          await client.resolveProposal(cid, input.proposalId, {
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
                runAction(client.ackBriefing(cid, briefing.as_of), "Failed to mark caught up.")
              }
            >
              Mark Caught Up
            </Button>
          </Inline>
          {briefing.done_tasks_truncated ? (
            <Notice
              title="Partial Outcome Coverage"
              tone="warning"
              action={
                <Button emphasis="quiet" size="compact" onClick={() => navigateSurface("work")}>
                  Inspect All Work
                </Button>
              }
            >
              More than 100 tasks completed since your last visit. Review the full task list before
              marking this snapshot caught up.
            </Notice>
          ) : null}
          {!hasOutcomes ? (
            <EmptyResult
              title="All quiet since your last visit"
              description="Autonomous completions, check-verified merges, and self-evolution updates appear here when ready."
            />
          ) : (
            <Stack gap={12}>
              {outcomeGroups.map(([title, tone, items, mode]) => (
                <OutcomeGroup
                  key={mode}
                  title={title}
                  tone={tone}
                  items={items}
                  isDisconnected={isDisconnected}
                  mode={mode}
                  onUndo={(id) => runAction(client.undoTask(cid, id, null), "Undo failed.")}
                />
              ))}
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
            onPromote={(id) => runAction(client.promoteFinding(cid, id), "Promote failed.")}
            onDismiss={(id) =>
              runAction(client.updateFinding(cid, id, "dismissed"), "Dismiss failed.")
            }
          />
        </Stack>
      </Surface>
      <PulsePanel briefing={briefing} />
    </Stack>
  );
}
