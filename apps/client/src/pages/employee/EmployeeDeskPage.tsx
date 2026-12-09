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
import { useEffect, useMemo, useState } from "react";
import type { EmployeeDeskTab, RepoFileContent } from "../../api/types";
import { ConsequenceConfirmDialog } from "../../components/ConsequenceConfirmDialog";
import { useCompany } from "../../state/companyStore";
import {
  agentDisplayName,
  agentRoleLabel,
  deriveEmployeeSummary,
  formatCompactTokens,
  formatMinorAmount,
  humanRuntimeLabel,
  normalizeAgentId,
  resolveAgentModelProfile,
} from "../../state/format";
import { AgentGlyph } from "../../ui/AgentGlyph";
import { ShiftRhythmStrip } from "../../workspaces/company/DeskMiniVisual";
import { EmployeeAuthorityTab } from "./EmployeeAuthorityTab";
import { EmployeeCyclesTab } from "./EmployeeCyclesTab";
import { EmployeeFilesTab } from "./EmployeeFilesTab";
import { EmployeeOverviewTab } from "./EmployeeOverviewTab";

const STEER_MODE_OPTIONS = [
  { id: "follow_up", label: "Queue for next cycle" },
  { id: "interrupt_redirect", label: "Interrupt & redirect" },
];

const OVERRIDE_MODE_OPTIONS = [
  { id: "follow_up", label: "Queue for next cycle" },
  { id: "interrupt_redirect", label: "Interrupt active work" },
];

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
    buckets[idx] = s.status === "running" ? 2 : Math.max(buckets[idx], 1);
  }
  return buckets;
}

export function EmployeeDeskPage({
  agentId,
  initialTab = "overview",
}: {
  agentId: string;
  initialTab?: EmployeeDeskTab;
}) {
  const {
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
  const [selectedFile, setSelectedFile] = useState<RepoFileContent | null>(null);
  const [rawMarkdown, setRawMarkdown] = useState(false);
  const [showHidden, setShowHidden] = useState(false);
  const [loadingFile, setLoadingFile] = useState(false);

  const [steerMode, setSteerMode] = useState<"follow_up" | "interrupt_redirect">("follow_up");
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

  const spendStats = useMemo(() => {
    if (!agent) return { minor: 0, tokens: 0, cached: 0, pct: 0, cachePct: 0 };
    const totalTokensAll = data.usageRecords.reduce(
      (s, u) => s + u.input_tokens + u.output_tokens,
      0,
    );
    const mine = data.usageRecords.filter((u) => normalizeAgentId(u.agent_id) === agent.agent_id);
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
  }, [data.usageRecords, agent]);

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

  useEffect(() => {
    setTab(initialTab);
    setSelectedFile(null);
    setRawMarkdown(false);
    setSteerMsg("");
    setSteerMode("follow_up");
  }, [agentId, initialTab]);

  const handleOpenFile = async (path: string) => {
    if (!client) return;
    setLoadingFile(true);
    try {
      const content = await client.readRepoFile(path, "main");
      setSelectedFile(content);
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not open file.");
    } finally {
      setLoadingFile(false);
    }
  };

  useEffect(() => {
    if (tab === "files" && !selectedFile && visibleAgentFiles.length > 0) {
      const preferred =
        visibleAgentFiles.find((f) => f.path.endsWith("/AGENTS.md")) ?? visibleAgentFiles[0];
      if (preferred) void handleOpenFile(preferred.path);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab, visibleAgentFiles]);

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
      <div className="sd-stage-inner" style={{ padding: 28 }}>
        <EmptyResult empty="Employee record not found." />
      </div>
    );
  }

  const displayName = agentDisplayName(agent);
  const roleLabel = agentRoleLabel(agent);
  const runtimeLabel = humanRuntimeLabel(agent.provider, agent.adapter);
  const configuredProfiles = (data.configSnapshot?.config?.execution_profiles ?? null) as Record<
    string,
    { provider?: string; model?: string; billing_mode?: string }
  > | null;
  const modelProfile = resolveAgentModelProfile(agent, data.usageRecords, configuredProfiles);
  const badgeLabel = modelProfile.model ? modelProfile.fullLabel : runtimeLabel;

  return (
    <div className="sd-record-layout">
      <div className="sd-record-main">
        {/* Hero Band (+Z Surface, Living Avatar + 24h Rhythm Strip) */}
        <div className="sd-identity-hero">
          <div className="sd-agent-identity" style={{ gap: 14 }}>
            <AgentGlyph
              agentId={agent.agent_id}
              agents={data.agents}
              size={50}
              state={summary.avatarState}
            />
            <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
              <div className="sd-section-actions">
                <h1 className="sd-page-headline">{displayName}</h1>
                <Status tone={summary.statusTone} label={summary.statusLabel} />
                {badgeLabel && (
                  <Badge dot={false}>
                    {badgeLabel}
                    {modelProfile.billingMode === "subscription" ? " · SUB" : ""}
                  </Badge>
                )}
              </div>
              <div style={{ display: "inline-flex", alignItems: "center", gap: 10 }}>
                <span className="sd-muted-small">{roleLabel}</span>
                <ShiftRhythmStrip
                  buckets={rhythmBuckets}
                  label={`${displayName} 24h shift rhythm`}
                />
              </div>
            </div>
          </div>

          <div className="sd-section-actions">
            <Button
              type="button"
              emphasis="quiet"
              size="compact"
              onClick={() => openCharterAuthority(agent.agent_id)}
            >
              Authority matrix
            </Button>
            <Button
              type="button"
              emphasis="filled"
              size="compact"
              onClick={() => (isCeo ? openDirectCeo() : setTab("direct"))}
            >
              Direct {displayName}
            </Button>
          </div>
        </div>

        {/* 4-Cell KPI Strip */}
        <div className="sd-kpi-strip">
          <div className="sd-kpi-cell">
            <span className="sd-kpi-label">Assigned work</span>
            <span className="sd-kpi-val sd-tabular">{agentWork.length}</span>
          </div>
          <div className="sd-kpi-cell">
            <span className="sd-kpi-label">Recorded cycles</span>
            <span className="sd-kpi-val sd-tabular">{agentShifts.length}</span>
          </div>
          <div className="sd-kpi-cell">
            <span className="sd-kpi-label">Tokens · Cache</span>
            <span className="sd-kpi-val sd-tabular">
              {formatCompactTokens(spendStats.tokens)} · {spendStats.cachePct}%
            </span>
            <div className="sd-seg-compact" style={{ marginTop: 2 }}>
              <Progress
                label={`Cache hit ${spendStats.cachePct}%`}
                presentation="segmented"
                segments={10}
                value={spendStats.cachePct}
                max={100}
              />
            </div>
          </div>
          <div className="sd-kpi-cell">
            <span className="sd-kpi-label">Observed AI spend</span>
            <span className="sd-kpi-val sd-tabular">
              {modelProfile.billingMode === "subscription" && spendStats.minor === 0
                ? "Subscription"
                : formatMinorAmount(spendStats.minor, "USD", 6)}
            </span>
          </div>
        </div>

        <Tabs
          label="Employee desk sections"
          presentation="pill"
          value={tab}
          onValueChange={(next) => setTab(next as EmployeeDeskTab)}
          items={[
            { id: "overview", label: "Overview" },
            { id: "cycles", label: "Cycles & Traces", count: agentShifts.length },
            { id: "files", label: "Desk Files", count: visibleAgentFiles.length },
            { id: "authority", label: "Authority & Spend", count: agentBindings.length },
            { id: "direct", label: "Direct" },
          ]}
        />

        {tab === "overview" && (
          <EmployeeOverviewTab
            agent={agent}
            agentWork={agentWork}
            agentTimers={agentTimers}
            onOpenWorkDetail={openWorkDetail}
          />
        )}

        {tab === "cycles" && (
          <EmployeeCyclesTab
            agentId={agent.agent_id}
            agentShifts={agentShifts}
            usageRecords={data.usageRecords}
            onOpenShiftTrace={openShiftTrace}
          />
        )}

        {tab === "files" && (
          <EmployeeFilesTab
            agentId={agent.agent_id}
            allAgentFiles={allAgentFiles}
            visibleAgentFiles={visibleAgentFiles}
            showHidden={showHidden}
            onToggleHidden={() => setShowHidden((v) => !v)}
            selectedFile={selectedFile}
            loadingFile={loadingFile}
            rawMarkdown={rawMarkdown}
            onToggleRaw={() => setRawMarkdown((v) => !v)}
            onSelectFile={(p) => void handleOpenFile(p)}
            onOpenRepoFile={openRepoFile}
          />
        )}

        {tab === "authority" && (
          <EmployeeAuthorityTab
            agent={agent}
            displayName={displayName}
            isCeo={isCeo}
            agentPaused={agentPaused}
            tokenSharePct={spendStats.pct}
            agentBindings={agentBindings}
            onRequestGovernance={setConfirmGovAction}
          />
        )}

        {tab === "direct" && (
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
                        openDirectCeo({
                          contextLabel: `Regarding ${displayName}`,
                          initialText: `Coordinate with ${displayName} to `,
                        })
                      }
                    >
                      Direct Executive Lead
                    </Button>
                  }
                >
                  Normal board direction flows through your Executive Lead so company plans and
                  priorities stay aligned.
                </Notice>
                <DisclosureRow label={`Emergency Board override: steer ${displayName} directly`}>
                  <div
                    style={{ display: "flex", flexDirection: "column", gap: 10, paddingTop: 10 }}
                  >
                    <Textarea
                      label={`Direct override instruction for ${displayName}`}
                      hiddenLabel
                      rows={3}
                      placeholder={`Direct override instruction for ${displayName}…`}
                      value={steerMsg}
                      onChange={(e) => setSteerMsg(e.target.value)}
                    />
                    <div className="sd-section-actions">
                      <Select
                        label="Delivery mode"
                        hiddenLabel
                        size="compact"
                        options={OVERRIDE_MODE_OPTIONS}
                        value={steerMode}
                        onValueChange={(next) =>
                          setSteerMode(next as "follow_up" | "interrupt_redirect")
                        }
                      />
                      <Button
                        type="button"
                        emphasis="filled"
                        tone="danger"
                        size="compact"
                        disabled={steering || !steerMsg.trim()}
                        onClick={() => void handleSteer()}
                      >
                        Send override
                      </Button>
                    </div>
                  </div>
                </DisclosureRow>
              </>
            ) : (
              <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
                <span className="sd-section-title">Direct {displayName}</span>
                <Textarea
                  label={`Directive for ${displayName}`}
                  hiddenLabel
                  rows={4}
                  placeholder={`Send a priority update or instruction to ${displayName}…`}
                  value={steerMsg}
                  onChange={(e) => setSteerMsg(e.target.value)}
                />
                <div className="sd-attention-foot">
                  <Select
                    label="Delivery mode"
                    hiddenLabel
                    size="compact"
                    options={STEER_MODE_OPTIONS}
                    value={steerMode}
                    onValueChange={(next) =>
                      setSteerMode(next as "follow_up" | "interrupt_redirect")
                    }
                  />
                  <Button
                    type="button"
                    emphasis="filled"
                    size="compact"
                    disabled={steering || !steerMsg.trim()}
                    onClick={() => void handleSteer()}
                  >
                    Send directive
                  </Button>
                </div>
              </div>
            )}
          </section>
        )}
      </div>

      {/* Persistent Right Property Rail (+Z Plane) */}
      <aside className="sd-record-rail" aria-label="Employee runtime properties">
        <dl className="sd-prop-list">
          <span className="sd-coord-cap" style={{ marginBlockEnd: 2 }}>
            Runtime &amp; harness
          </span>
          <div className="sd-prop-row">
            <dt>Status</dt>
            <dd>
              <Status tone={summary.statusTone} label={summary.statusLabel} />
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
            <dd className="sd-mono">
              {modelProfile.billingMode === "subscription"
                ? "subscription"
                : modelProfile.billingMode === "api_usage"
                  ? "metered api"
                  : modelProfile.billingMode}
            </dd>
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

        <div className="sd-card-block" style={{ padding: 13 }}>
          <span className="sd-coord-cap">Private desk boundary</span>
          <span className="sd-muted-small">
            Unpublished drafts inside {displayName}&apos;s harness stay private until pushed to a
            shared branch or published to /repo.
          </span>
        </div>
      </aside>

      {confirmGovAction && (
        <ConsequenceConfirmDialog
          open={Boolean(confirmGovAction)}
          onOpenChange={(open) => {
            if (!open) setConfirmGovAction(null);
          }}
          title={
            confirmGovAction === "pause"
              ? agentPaused
                ? `Resume ${displayName}?`
                : `Pause ${displayName}?`
              : `Retire ${displayName}?`
          }
          whatChanges={
            confirmGovAction === "pause"
              ? agentPaused
                ? `${displayName} resumes scheduled routines and queued work immediately.`
                : `Halts autonomous runs for ${displayName} without pausing other employees.`
              : `Marks ${displayName} retired and moves them out of the active organization.`
          }
          whatStaysUntouched="Published /repo history, ledger books, and other active employees remain untouched."
          confirmLabel={
            confirmGovAction === "pause"
              ? agentPaused
                ? `Resume ${displayName}`
                : `Pause ${displayName}`
              : `Retire ${displayName}`
          }
          tone={confirmGovAction === "retire" || !agentPaused ? "danger" : "brand"}
          onConfirm={handleConfirmedGovernance}
        />
      )}
    </div>
  );
}
