import {
  Badge,
  Button,
  DisclosureRow,
  EmptyResult,
  Notice,
  Progress,
  Select,
  Status,
  Tabs,
  Textarea,
} from "@openboa/yogurt";
import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import type {
  AgentItem,
  DirectCeoPrefill,
  EmployeeDeskTab,
  JsonObject,
  PolicyBindingItem,
  RepoFileContent,
  RepoFileEntry,
  ShiftItem,
  TimerItem,
  UsageRecordItem,
  WorkItem,
} from "../../api/types";
import { ConsequenceConfirmDialog } from "../../components/ConsequenceConfirmDialog";
import { useCompany } from "../../state/companyStore";
import {
  type AgentModelProfile,
  agentDisplayName,
  agentRoleLabel,
  type ConfiguredExecutionProfileLike,
  deriveEmployeeSummary,
  formatCompactTokens,
  formatMinorAmount,
  humanRuntimeLabel,
  normalizeAgentId,
  resolveAgentModelProfile,
} from "../../state/format";
import { DESK_FILE_QUERY_ROOT } from "../../state/queryKeys";
import { AgentGlyph } from "../../ui/AgentGlyph";
import { ShiftRhythmStrip } from "../../workspaces/company/DeskMiniVisual";
import { EmployeeAuthorityTab } from "./EmployeeAuthorityTab";
import { EmployeeCyclesTab } from "./EmployeeCyclesTab";
import styles from "./EmployeeDesk.module.css";
import { EmployeeFilesTab } from "./EmployeeFilesTab";
import { EmployeeOverviewTab } from "./EmployeeOverviewTab";

type SteerMode = "follow_up" | "interrupt_redirect";

const STEER_MODE_OPTIONS = [
  { id: "follow_up", label: "Queue for next cycle" },
  { id: "interrupt_redirect", label: "Interrupt & redirect" },
];

const OVERRIDE_MODE_OPTIONS = [
  { id: "follow_up", label: "Queue for next cycle" },
  { id: "interrupt_redirect", label: "Interrupt active work" },
];

function isJsonObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isEmployeeDeskTab(value: string): value is EmployeeDeskTab {
  return (
    value === "overview" ||
    value === "cycles" ||
    value === "files" ||
    value === "authority" ||
    value === "direct"
  );
}

function isSteerMode(value: string): value is SteerMode {
  return value === "follow_up" || value === "interrupt_redirect";
}

function parseExecutionProfiles(
  raw: unknown,
): Record<string, ConfiguredExecutionProfileLike> | null {
  if (!isJsonObject(raw)) return null;
  const out: Record<string, ConfiguredExecutionProfileLike> = {};
  for (const [key, entry] of Object.entries(raw)) {
    if (!isJsonObject(entry)) continue;
    out[key] = {
      ...(typeof entry.provider === "string" ? { provider: entry.provider } : {}),
      ...(typeof entry.model === "string" ? { model: entry.model } : {}),
      ...(typeof entry.billing_mode === "string" ? { billing_mode: entry.billing_mode } : {}),
    };
  }
  return out;
}

function build24hBuckets(
  shifts: ReadonlyArray<{ started_at_ns: number; status: string }>,
): number[] {
  const buckets = new Array<number>(20).fill(0);
  const nowNs = Date.now() * 1_000_000;
  const windowNs = 24 * 60 * 60 * 1000 * 1_000_000;
  const startNs = nowNs - windowNs;
  for (const s of shifts) {
    if (s.started_at_ns < startNs) continue;
    const idx = Math.min(
      19,
      Math.max(0, Math.floor(((s.started_at_ns - startNs) / windowNs) * 20)),
    );
    buckets[idx] = s.status === "running" ? 2 : Math.max(buckets[idx] ?? 0, 1);
  }
  return buckets;
}

function formatBillingModeLabel(billingMode: AgentModelProfile["billingMode"]): string {
  if (billingMode === "subscription") return "subscription";
  if (billingMode === "api_usage") return "metered api";
  return billingMode;
}

function buildGovernanceDialogCopy(
  action: "pause" | "retire",
  agentPaused: boolean,
  displayName: string,
): { title: string; whatChanges: string; confirmLabel: string; tone: "danger" | "brand" } {
  if (action === "retire") {
    return {
      title: `Retire ${displayName}?`,
      whatChanges: `Marks ${displayName} retired and moves them out of the active organization.`,
      confirmLabel: `Retire ${displayName}`,
      tone: "danger",
    };
  }
  if (agentPaused) {
    return {
      title: `Resume ${displayName}?`,
      whatChanges: `${displayName} resumes scheduled routines and queued work immediately.`,
      confirmLabel: `Resume ${displayName}`,
      tone: "brand",
    };
  }
  return {
    title: `Pause ${displayName}?`,
    whatChanges: `Halts autonomous runs for ${displayName} without pausing other employees.`,
    confirmLabel: `Pause ${displayName}`,
    tone: "danger",
  };
}

function EmployeeDirectTab({
  isCeo,
  displayName,
  steerMsg,
  steerMode,
  steering,
  onSteerMsgChange,
  onSteerModeChange,
  onSendSteer,
  onOpenDirectCeo,
}: {
  isCeo: boolean;
  displayName: string;
  steerMsg: string;
  steerMode: SteerMode;
  steering: boolean;
  onSteerMsgChange: (value: string) => void;
  onSteerModeChange: (value: SteerMode) => void;
  onSendSteer: () => void;
  onOpenDirectCeo: (prefill?: DirectCeoPrefill) => void;
}) {
  return (
    <section className="sd-card-block">
      {!isCeo ? (
        <>
          <Notice
            tone="neutral"
            title="Delegate through your Executive Lead"
            action={
              <Button
                type="button"
                emphasis="filled"
                size="compact"
                onClick={() =>
                  onOpenDirectCeo({
                    contextLabel: `Regarding ${displayName}`,
                    initialText: `Coordinate with ${displayName} to `,
                  })
                }
              >
                Direct Executive Lead
              </Button>
            }
          >
            Normal board direction flows through your Executive Lead so company plans and priorities
            stay aligned.
          </Notice>
          <DisclosureRow label={`Emergency Board override: steer ${displayName} directly`}>
            <div className="sd-stack-10 sd-pt-10">
              <Textarea
                label={`Direct override instruction for ${displayName}`}
                hiddenLabel
                rows={3}
                placeholder={`Direct override instruction for ${displayName}…`}
                value={steerMsg}
                onChange={(e) => onSteerMsgChange(e.target.value)}
              />
              <div className="sd-section-actions">
                <Select
                  label="Delivery mode"
                  hiddenLabel
                  size="compact"
                  options={OVERRIDE_MODE_OPTIONS}
                  value={steerMode}
                  onValueChange={(next) => {
                    if (isSteerMode(next)) onSteerModeChange(next);
                  }}
                />
                <Button
                  type="button"
                  emphasis="filled"
                  tone="danger"
                  size="compact"
                  disabled={steering || !steerMsg.trim()}
                  onClick={onSendSteer}
                >
                  Send override
                </Button>
              </div>
            </div>
          </DisclosureRow>
        </>
      ) : (
        <div className="sd-stack-12">
          <span className="sd-section-title">Direct {displayName}</span>
          <Textarea
            label={`Directive for ${displayName}`}
            hiddenLabel
            rows={4}
            placeholder={`Send a priority update or instruction to ${displayName}…`}
            value={steerMsg}
            onChange={(e) => onSteerMsgChange(e.target.value)}
          />
          <div className="sd-attention-foot">
            <Select
              label="Delivery mode"
              hiddenLabel
              size="compact"
              options={STEER_MODE_OPTIONS}
              value={steerMode}
              onValueChange={(next) => {
                if (isSteerMode(next)) onSteerModeChange(next);
              }}
            />
            <Button
              type="button"
              emphasis="filled"
              size="compact"
              disabled={steering || !steerMsg.trim()}
              onClick={onSendSteer}
            >
              Send directive
            </Button>
          </div>
        </div>
      )}
    </section>
  );
}

function EmployeePropertyRail({
  agent,
  displayName,
  roleLabel,
  statusTone,
  statusLabel,
  modelProfile,
}: {
  agent: AgentItem;
  displayName: string;
  roleLabel: string;
  statusTone: "neutral" | "brand" | "success" | "warning" | "danger";
  statusLabel: string;
  modelProfile: AgentModelProfile;
}) {
  return (
    <aside className="sd-record-rail" aria-label="Employee runtime properties">
      <dl className="sd-prop-list">
        <span className="sd-coord-cap sd-mb-2">Runtime &amp; harness</span>
        <div className="sd-prop-row">
          <dt>Status</dt>
          <dd>
            <Status tone={statusTone} label={statusLabel} />
          </dd>
        </div>
        <div className="sd-prop-row">
          <dt>Role</dt>
          <dd>{roleLabel}</dd>
        </div>
        <div className="sd-prop-row">
          <dt>Model</dt>
          <dd className="sd-mono">{modelProfile.model ?? "—"}</dd>
        </div>
        <div className="sd-prop-row">
          <dt>Provider</dt>
          <dd className="sd-mono">{modelProfile.provider}</dd>
        </div>
        <div className="sd-prop-row">
          <dt>Billing</dt>
          <dd className="sd-mono">{formatBillingModeLabel(modelProfile.billingMode)}</dd>
        </div>
        <div className="sd-prop-row">
          <dt>Adapter</dt>
          <dd className="sd-mono">{agent.adapter}</dd>
        </div>
        <div className="sd-prop-row">
          <dt>Profile</dt>
          <dd className="sd-mono">{agent.execution_profile_ref}</dd>
        </div>
        <div className="sd-prop-row">
          <dt>Desk path</dt>
          <dd className="sd-mono">{agent.agent_dir}</dd>
        </div>
      </dl>

      <div className={`sd-card-block ${styles.compactCard}`}>
        <span className="sd-coord-cap">Private desk boundary</span>
        <span className="sd-muted-small">
          Unpublished drafts inside {displayName}&apos;s harness stay private until pushed to a
          shared branch or published to /repo.
        </span>
      </div>
    </aside>
  );
}

function computeAgentSpendStats(
  agent: AgentItem | null,
  usageRecords: readonly UsageRecordItem[],
): { minor: number; tokens: number; cached: number; pct: number; cachePct: number } {
  if (!agent) return { minor: 0, tokens: 0, cached: 0, pct: 0, cachePct: 0 };
  const totalTokensAll = usageRecords.reduce((s, u) => s + u.input_tokens + u.output_tokens, 0);
  const mine = usageRecords.filter((u) => normalizeAgentId(u.agent_id) === agent.agent_id);
  const minor = mine.reduce(
    (s, u) => s + (u.billing_mode === "api_usage" ? (u.cost_minor ?? 0) : 0),
    0,
  );
  const input = mine.reduce((s, u) => s + u.input_tokens, 0);
  const output = mine.reduce((s, u) => s + u.output_tokens, 0);
  const cached = mine.reduce((s, u) => s + (u.cached_tokens ?? 0), 0);
  const tokens = input + output;
  return {
    minor,
    tokens,
    cached,
    pct: totalTokensAll > 0 ? Math.round((tokens / totalTokensAll) * 100) : 0,
    cachePct: input > 0 ? Math.round((cached / input) * 100) : 0,
  };
}

function EmployeeKpiStrip({
  workCount,
  shiftCount,
  tokens,
  cachePct,
  spendDisplay,
}: {
  workCount: number;
  shiftCount: number;
  tokens: number;
  cachePct: number;
  spendDisplay: string;
}) {
  return (
    <div className="sd-kpi-strip">
      <div className="sd-kpi-cell">
        <span className="sd-kpi-label">Assigned work</span>
        <span className="sd-kpi-val sd-tabular">{workCount}</span>
      </div>
      <div className="sd-kpi-cell">
        <span className="sd-kpi-label">Recorded cycles</span>
        <span className="sd-kpi-val sd-tabular">{shiftCount}</span>
      </div>
      <div className="sd-kpi-cell">
        <span className="sd-kpi-label">Tokens · Cache</span>
        <span className="sd-kpi-val sd-tabular">
          {formatCompactTokens(tokens)} · {cachePct}%
        </span>
        <div className="sd-seg-compact sd-mt-2">
          <Progress
            label={`Cache hit ${cachePct}%`}
            presentation="segmented"
            segments={10}
            value={cachePct}
            max={100}
          />
        </div>
      </div>
      <div className="sd-kpi-cell">
        <span className="sd-kpi-label">Observed AI spend</span>
        <span className="sd-kpi-val sd-tabular">{spendDisplay}</span>
      </div>
    </div>
  );
}

function EmployeeHeroBand({
  agent,
  agents,
  displayName,
  roleLabel,
  avatarState,
  statusTone,
  statusLabel,
  badgeLabel,
  isSubscription,
  rhythmBuckets,
  onOpenCharterAuthority,
  onDirect,
}: {
  agent: AgentItem;
  agents: AgentItem[];
  displayName: string;
  roleLabel: string;
  avatarState: ReturnType<typeof deriveEmployeeSummary>["avatarState"];
  statusTone: "neutral" | "brand" | "success" | "warning" | "danger";
  statusLabel: string;
  badgeLabel: string;
  isSubscription: boolean;
  rhythmBuckets: number[];
  onOpenCharterAuthority: () => void;
  onDirect: () => void;
}) {
  return (
    <div className="sd-identity-hero">
      <div className={`sd-agent-identity ${styles.heroIdentity}`}>
        <AgentGlyph agentId={agent.agent_id} agents={agents} size={50} state={avatarState} />
        <div className="sd-stack-3">
          <div className="sd-section-actions">
            <h1 className="sd-page-headline">{displayName}</h1>
            <Status tone={statusTone} label={statusLabel} />
            {badgeLabel && (
              <Badge dot={false}>
                {badgeLabel}
                {isSubscription ? " · SUB" : ""}
              </Badge>
            )}
          </div>
          <div className={styles.heroMetaRow}>
            <span className="sd-muted-small">{roleLabel}</span>
            <ShiftRhythmStrip buckets={rhythmBuckets} label={`${displayName} 24h shift rhythm`} />
          </div>
        </div>
      </div>

      <div className="sd-section-actions">
        <Button type="button" emphasis="quiet" size="compact" onClick={onOpenCharterAuthority}>
          Authority matrix
        </Button>
        <Button type="button" emphasis="filled" size="compact" onClick={onDirect}>
          Direct {displayName}
        </Button>
      </div>
    </div>
  );
}

function formatSpendDisplay(modelProfile: AgentModelProfile, minor: number): string {
  if (modelProfile.billingMode === "subscription" && minor === 0) {
    return "Subscription";
  }
  return formatMinorAmount(minor, "USD", 6);
}

function EmployeeDeskTabPanel({
  tab,
  agent,
  displayName,
  isCeo,
  agentPaused,
  agentWork,
  agentTimers,
  agentShifts,
  agentBindings,
  usageRecords,
  allAgentFiles,
  visibleAgentFiles,
  showHidden,
  selectedFile,
  loadingFile,
  rawMarkdown,
  tokenSharePct,
  steerMsg,
  steerMode,
  steering,
  onToggleHidden,
  onToggleRaw,
  onSelectFile,
  onOpenRepoFile,
  onOpenWorkDetail,
  onOpenShiftTrace,
  onRequestGovernance,
  onSteerMsgChange,
  onSteerModeChange,
  onSendSteer,
  onOpenDirectCeo,
}: {
  tab: EmployeeDeskTab;
  agent: AgentItem;
  displayName: string;
  isCeo: boolean;
  agentPaused: boolean;
  agentWork: WorkItem[];
  agentTimers: TimerItem[];
  agentShifts: ShiftItem[];
  agentBindings: PolicyBindingItem[];
  usageRecords: UsageRecordItem[];
  allAgentFiles: RepoFileEntry[];
  visibleAgentFiles: RepoFileEntry[];
  showHidden: boolean;
  selectedFile: RepoFileContent | null;
  loadingFile: boolean;
  rawMarkdown: boolean;
  tokenSharePct: number;
  steerMsg: string;
  steerMode: SteerMode;
  steering: boolean;
  onToggleHidden: () => void;
  onToggleRaw: () => void;
  onSelectFile: (path: string) => void;
  onOpenRepoFile: (path: string) => void;
  onOpenWorkDetail: (workId: string) => void;
  onOpenShiftTrace: (shiftId: string, agentId?: string) => void;
  onRequestGovernance: (action: "pause" | "retire") => void;
  onSteerMsgChange: (value: string) => void;
  onSteerModeChange: (value: SteerMode) => void;
  onSendSteer: () => void;
  onOpenDirectCeo: (prefill?: DirectCeoPrefill) => void;
}) {
  switch (tab) {
    case "overview":
      return (
        <EmployeeOverviewTab
          agent={agent}
          agentWork={agentWork}
          agentTimers={agentTimers}
          onOpenWorkDetail={onOpenWorkDetail}
        />
      );
    case "cycles":
      return (
        <EmployeeCyclesTab
          agentId={agent.agent_id}
          agentShifts={agentShifts}
          usageRecords={usageRecords}
          onOpenShiftTrace={onOpenShiftTrace}
        />
      );
    case "files":
      return (
        <EmployeeFilesTab
          agentId={agent.agent_id}
          allAgentFiles={allAgentFiles}
          visibleAgentFiles={visibleAgentFiles}
          showHidden={showHidden}
          onToggleHidden={onToggleHidden}
          selectedFile={selectedFile}
          loadingFile={loadingFile}
          rawMarkdown={rawMarkdown}
          onToggleRaw={onToggleRaw}
          onSelectFile={onSelectFile}
          onOpenRepoFile={onOpenRepoFile}
        />
      );
    case "authority":
      return (
        <EmployeeAuthorityTab
          agent={agent}
          displayName={displayName}
          isCeo={isCeo}
          agentPaused={agentPaused}
          tokenSharePct={tokenSharePct}
          agentBindings={agentBindings}
          onRequestGovernance={onRequestGovernance}
        />
      );
    case "direct":
      return (
        <EmployeeDirectTab
          isCeo={isCeo}
          displayName={displayName}
          steerMsg={steerMsg}
          steerMode={steerMode}
          steering={steering}
          onSteerMsgChange={onSteerMsgChange}
          onSteerModeChange={onSteerModeChange}
          onSendSteer={onSendSteer}
          onOpenDirectCeo={onOpenDirectCeo}
        />
      );
  }
}

function EmployeeDeskContent({
  agentId,
  initialTab,
}: {
  agentId: string;
  initialTab: EmployeeDeskTab;
}) {
  const {
    baseUrl,
    client,
    data,
    openWorkDetail,
    openShiftTrace,
    openCharterAuthority,
    openDirectCeo,
    openRepoFile,
    refreshAll,
    pushToast,
  } = useCompany();

  const [tab, setTab] = useState<EmployeeDeskTab>(initialTab);
  const [selectedFilePath, setSelectedFilePath] = useState<string | null>(null);
  const [rawMarkdown, setRawMarkdown] = useState(false);
  const [showHidden, setShowHidden] = useState(false);

  const [steerMode, setSteerMode] = useState<SteerMode>("follow_up");
  const [steerMsg, setSteerMsg] = useState("");
  const [steering, setSteering] = useState(false);
  const [confirmGovAction, setConfirmGovAction] = useState<"pause" | "retire" | null>(null);

  const agent = useMemo(
    () => data.agents.find((a) => a.agent_id === agentId) ?? null,
    [data.agents, agentId],
  );
  const isCeo = agent?.agent_id === "ceo";

  const agentShifts = useMemo(
    () => (agent ? data.shifts.filter((s) => normalizeAgentId(s.agent_id) === agent.agent_id) : []),
    [data.shifts, agent],
  );
  const rhythmBuckets = useMemo(() => build24hBuckets(agentShifts), [agentShifts]);

  const agentWork = useMemo(
    () =>
      agent ? data.workItems.filter((w) => normalizeAgentId(w.assignee_id) === agent.agent_id) : [],
    [data.workItems, agent],
  );
  const agentTimers = useMemo(
    () => (agent ? data.timers.filter((t) => normalizeAgentId(t.agent_id) === agent.agent_id) : []),
    [data.timers, agent],
  );
  const agentBindings = useMemo(
    () =>
      agent ? data.policyBindings.filter((b) => b.subject_id === `agent:${agent.agent_id}`) : [],
    [data.policyBindings, agent],
  );
  const allAgentFiles = useMemo(() => {
    if (!agent) return [];
    const prefix = `agents/${agent.agent_id}/`;
    return data.repoFiles.filter((f) => f.kind === "file" && f.path.startsWith(prefix));
  }, [data.repoFiles, agent]);

  const visibleAgentFiles = useMemo(
    () =>
      showHidden
        ? allAgentFiles
        : allAgentFiles.filter((f) => !f.path.endsWith("/.gitkeep") && f.path !== ".gitkeep"),
    [allAgentFiles, showHidden],
  );

  const preferredFilePath = useMemo(() => {
    const preferred =
      visibleAgentFiles.find((f) => f.path.endsWith("/AGENTS.md")) ?? visibleAgentFiles[0];
    return preferred?.path ?? null;
  }, [visibleAgentFiles]);

  const effectiveFilePath = tab === "files" ? (selectedFilePath ?? preferredFilePath) : null;
  const instanceId = data.status?.instance_id ?? "";

  const fileQuery = useQuery<RepoFileContent>({
    queryKey: [
      ...DESK_FILE_QUERY_ROOT,
      baseUrl,
      instanceId,
      agent?.agent_id ?? agentId,
      effectiveFilePath,
    ],
    queryFn: ({ signal }) => {
      if (!client || !effectiveFilePath) {
        return Promise.reject(new Error("File unavailable."));
      }
      return client.readRepoFile(effectiveFilePath, "main", { signal });
    },
    enabled: Boolean(client) && tab === "files" && Boolean(effectiveFilePath),
    staleTime: 0,
  });

  const spendStats = useMemo(
    () => computeAgentSpendStats(agent, data.usageRecords),
    [data.usageRecords, agent],
  );

  const summary = useMemo(
    () =>
      agent
        ? deriveEmployeeSummary({
            agent,
            allAgents: data.agents,
            workItems: data.workItems,
            shifts: data.shifts,
            timers: data.timers,
            activePauses: data.status?.active_pauses ?? [],
          })
        : null,
    [agent, data.agents, data.shifts, data.status?.active_pauses, data.timers, data.workItems],
  );

  const agentPaused = Boolean(
    agent && (data.status?.active_pauses ?? []).includes(`agent:${agent.agent_id}`),
  );

  const handleSteer = async () => {
    if (!client || !agent || !steerMsg.trim()) return;
    setSteering(true);
    try {
      const res = await client.steerAgent(agent.agent_id, steerMode, steerMsg.trim());
      setSteerMsg("");
      pushToast(
        res.paused
          ? `Queued directive for ${agentDisplayName(agent)} (paused — will run on resume).`
          : res.interrupted_shift_id
            ? `Interrupted active run and redirected ${agentDisplayName(agent)}.`
            : `Queued priority follow-up for ${agentDisplayName(agent)}.`,
      );
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not direct employee.");
    } finally {
      setSteering(false);
    }
  };

  const handleConfirmedGovernance = async () => {
    if (!client || !agent || !confirmGovAction) return;
    if (confirmGovAction === "pause") {
      if (agentPaused) {
        await client.resumePause(`agent:${agent.agent_id}`);
        pushToast(`Resumed ${agentDisplayName(agent)}.`);
      } else {
        await client.engagePause(`agent:${agent.agent_id}`, "Board scoped pause");
        pushToast(`Paused ${agentDisplayName(agent)}.`);
      }
    } else {
      await client.callAction("agent.update", {
        agent_id: agent.agent_id,
        mode: "retire",
        reason: "Retired by Board governance action",
      });
      pushToast(`Retired ${agentDisplayName(agent)}.`);
    }
    await refreshAll();
  };

  if (!agent || !summary) {
    return (
      <div className="sd-stage-inner sd-p-28">
        <EmptyResult empty="Employee record not found." />
      </div>
    );
  }

  const displayName = agentDisplayName(agent);
  const roleLabel = agentRoleLabel(agent);
  const runtimeLabel = humanRuntimeLabel(agent.provider, agent.adapter);
  const configuredProfiles = parseExecutionProfiles(
    data.configSnapshot?.config?.execution_profiles,
  );
  const modelProfile = resolveAgentModelProfile(agent, data.usageRecords, configuredProfiles);
  const badgeLabel = modelProfile.model ? modelProfile.fullLabel : runtimeLabel;
  const spendDisplay = formatSpendDisplay(modelProfile, spendStats.minor);
  const govDialogCopy = confirmGovAction
    ? buildGovernanceDialogCopy(confirmGovAction, agentPaused, displayName)
    : null;

  return (
    <div className="sd-record-layout">
      <div className="sd-record-main">
        {/* Hero Band (+Z Surface, Living Avatar + 24h Rhythm Strip) */}
        <EmployeeHeroBand
          agent={agent}
          agents={data.agents}
          displayName={displayName}
          roleLabel={roleLabel}
          avatarState={summary.avatarState}
          statusTone={summary.statusTone}
          statusLabel={summary.statusLabel}
          badgeLabel={badgeLabel}
          isSubscription={modelProfile.billingMode === "subscription"}
          rhythmBuckets={rhythmBuckets}
          onOpenCharterAuthority={() => openCharterAuthority(agent.agent_id)}
          onDirect={() => (isCeo ? openDirectCeo() : setTab("direct"))}
        />

        {/* 4-Cell KPI Strip */}
        <EmployeeKpiStrip
          workCount={agentWork.length}
          shiftCount={agentShifts.length}
          tokens={spendStats.tokens}
          cachePct={spendStats.cachePct}
          spendDisplay={spendDisplay}
        />

        <Tabs
          label="Employee desk sections"
          presentation="pill"
          value={tab}
          onValueChange={(next) => {
            if (isEmployeeDeskTab(next)) setTab(next);
          }}
          items={[
            { id: "overview", label: "Overview" },
            { id: "cycles", label: "Cycles & Traces", count: agentShifts.length },
            { id: "files", label: "Desk Files", count: visibleAgentFiles.length },
            { id: "authority", label: "Authority & Spend", count: agentBindings.length },
            { id: "direct", label: "Direct" },
          ]}
        />

        <EmployeeDeskTabPanel
          tab={tab}
          agent={agent}
          displayName={displayName}
          isCeo={isCeo}
          agentPaused={agentPaused}
          agentWork={agentWork}
          agentTimers={agentTimers}
          agentShifts={agentShifts}
          agentBindings={agentBindings}
          usageRecords={data.usageRecords}
          allAgentFiles={allAgentFiles}
          visibleAgentFiles={visibleAgentFiles}
          showHidden={showHidden}
          selectedFile={fileQuery.data ?? null}
          loadingFile={fileQuery.isFetching}
          rawMarkdown={rawMarkdown}
          tokenSharePct={spendStats.pct}
          steerMsg={steerMsg}
          steerMode={steerMode}
          steering={steering}
          onToggleHidden={() => setShowHidden((v) => !v)}
          onToggleRaw={() => setRawMarkdown((v) => !v)}
          onSelectFile={setSelectedFilePath}
          onOpenRepoFile={openRepoFile}
          onOpenWorkDetail={openWorkDetail}
          onOpenShiftTrace={openShiftTrace}
          onRequestGovernance={setConfirmGovAction}
          onSteerMsgChange={setSteerMsg}
          onSteerModeChange={setSteerMode}
          onSendSteer={() => void handleSteer()}
          onOpenDirectCeo={openDirectCeo}
        />
      </div>

      <EmployeePropertyRail
        agent={agent}
        displayName={displayName}
        roleLabel={roleLabel}
        statusTone={summary.statusTone}
        statusLabel={summary.statusLabel}
        modelProfile={modelProfile}
      />

      {govDialogCopy && (
        <ConsequenceConfirmDialog
          open={Boolean(confirmGovAction)}
          onOpenChange={(open) => {
            if (!open) setConfirmGovAction(null);
          }}
          title={govDialogCopy.title}
          whatChanges={govDialogCopy.whatChanges}
          whatStaysUntouched="Published /repo history, ledger books, and other active employees remain untouched."
          confirmLabel={govDialogCopy.confirmLabel}
          tone={govDialogCopy.tone}
          onConfirm={handleConfirmedGovernance}
        />
      )}
    </div>
  );
}

export function EmployeeDeskPage({
  agentId,
  initialTab = "overview",
}: {
  agentId: string;
  initialTab?: EmployeeDeskTab;
}) {
  return (
    <EmployeeDeskContent
      key={`${agentId}:${initialTab}`}
      agentId={agentId}
      initialTab={initialTab}
    />
  );
}
