import { useEffect, useMemo, useState } from "react";
import { DisclosureRow, EmptyResult, Icon, Notice, Progress } from "@openboa/yogurt";
import type { EmployeeDeskTab, RepoFileContent } from "../api/types";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { useCompany } from "../state/companyStore";
import {
  agentDisplayName,
  agentRoleLabel,
  deriveEmployeeSummary,
  formatCompactTokens,
  formatMinorAmount,
  formatNsDateTime,
  humanCron,
  humanRuntimeLabel,
  humanShiftStatus,
  humanWorkStatus,
  normalizeAgentId,
  resolveAgentModelProfile,
} from "../state/format";
import { MarkdownRenderer } from "../ui/MarkdownRenderer";
import { ShareBar } from "../ui/MiniBar";
import { AgentGlyph } from "../ui/AgentGlyph";
import { SegmentedTabs } from "../ui/SegmentedTabs";
import { StatusDot } from "../ui/StatusDot";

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
  const agentWork = useMemo(
    () =>
      agent
        ? data.workItems.filter((w) => normalizeAgentId(w.assignee_id) === agent.agent_id)
        : [],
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
      (s, u) => s + (u.billing_mode === "api_usage" ? u.cost_minor ?? 0 : 0),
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
  const modelProfile = resolveAgentModelProfile(agent, data.usageRecords);
  const badgeLabel = modelProfile.model ? modelProfile.fullLabel : runtimeLabel;

  return (
    <div className="sd-record-layout">
      {/* Main Left 68% */}
      <div className="sd-record-main">
        {/* Identity Hero Band */}
        <div className="sd-identity-hero">
          <div className="sd-agent-identity" style={{ gap: 14 }}>
            <AgentGlyph
              agentId={agent.agent_id}
              agents={data.agents}
              size={48}
              state={summary.avatarState}
            />
            <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
              <div className="sd-section-actions">
                <h1 className="sd-page-headline" style={{ margin: 0 }}>
                  {displayName}
                </h1>
                <StatusDot
                  tone={summary.statusTone}
                  label={summary.statusLabel}
                  pulse={summary.statusTone === "brand" || summary.statusTone === "warning"}
                />
                {badgeLabel && (
                  <span className="sd-runtime-chip">
                    {badgeLabel}
                    {modelProfile.billingMode === "subscription" ? " · SUB" : ""}
                  </span>
                )}
              </div>
              <span className="sd-muted-small">{roleLabel}</span>
            </div>
          </div>

          <div className="sd-section-actions">
            <button
              type="button"
              className="sd-mini-btn"
              onClick={() => openCharterAuthority(agent.agent_id)}
            >
              Authority matrix
            </button>
            <button
              type="button"
              className="sd-mini-btn"
              data-tone="brand"
              onClick={() =>
                isCeo
                  ? openDirectCeo()
                  : setTab("direct")
              }
            >
              Direct {displayName}
            </button>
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

        <SegmentedTabs
          label="Employee desk sections"
          value={tab}
          onChange={setTab}
          options={[
            { value: "overview", label: "Overview" },
            { value: "cycles", label: "Cycles & Traces", count: agentShifts.length },
            { value: "files", label: "Desk Files", count: visibleAgentFiles.length },
            { value: "authority", label: "Authority & Spend", count: agentBindings.length },
            { value: "direct", label: "Direct" },
          ]}
        />

        {tab === "overview" && (
          <>
            <section className="sd-card-block">
              <span className="sd-section-title">Standing mission</span>
              <p className="sd-md-para">
                {agent.mission || "No standing mission recorded."}
              </p>
            </section>

            <section className="sd-card-block">
              <span className="sd-section-title">Assigned work ({agentWork.length})</span>
              {agentWork.length === 0 ? (
                <span className="sd-muted-small">No assigned work items.</span>
              ) : (
                <div className="sd-feed-list">
                  {agentWork.map((w) => {
                    const wst = humanWorkStatus(w.status);
                    return (
                      <button
                        key={w.work_id}
                        type="button"
                        className="sd-feed-row"
                        onClick={() => openWorkDetail(w.work_id)}
                      >
                        <div className="sd-feed-row-main">
                          <StatusDot tone={wst.tone} />
                          <span className="sd-label">{w.title}</span>
                        </div>
                        <StatusDot tone={wst.tone} label={wst.label} />
                      </button>
                    );
                  })}
                </div>
              )}
            </section>

            {agentTimers.length > 0 && (
              <section className="sd-card-block">
                <span className="sd-section-title">Scheduled routines ({agentTimers.length})</span>
                <div className="sd-feed-list">
                  {agentTimers.map((t) => (
                    <div key={t.timer_id} className="sd-feed-row" style={{ cursor: "default" }}>
                      <div className="sd-feed-row-main">
                        <span className="sd-label">{t.label || t.kind}</span>
                        <span className="sd-muted-small">{humanCron(t.cron_expr)}</span>
                      </div>
                      <span className="sd-muted-small sd-tabular">
                        {formatNsDateTime(t.due_at_ns)}
                      </span>
                    </div>
                  ))}
                </div>
              </section>
            )}
          </>
        )}

        {tab === "cycles" && (
          agentShifts.length === 0 ? (
            <EmptyResult empty="No recorded autonomous cycles yet." />
          ) : (
            <div className="sd-table-scroll">
              <table className="sd-data-table">
                <thead>
                  <tr>
                    <th scope="col">Started</th>
                    <th scope="col">Outcome</th>
                    <th scope="col" data-align="right">Tokens</th>
                    <th scope="col" data-align="right">Status</th>
                  </tr>
                </thead>
                <tbody>
                  {agentShifts.map((sh) => {
                    const st = humanShiftStatus(sh.status);
                    const shiftUsage = data.usageRecords.filter((u) => u.shift_id === sh.shift_id);
                    const totalTok = shiftUsage.reduce(
                      (acc, u) => acc + u.input_tokens + u.output_tokens,
                      0,
                    );
                    return (
                      <tr
                        key={sh.shift_id}
                        data-clickable="true"
                        onClick={() => openShiftTrace(sh.shift_id, agent.agent_id)}
                      >
                        <td className="sd-tabular">{formatNsDateTime(sh.started_at_ns)}</td>
                        <td>
                          {sh.error_code
                            ? `Error: ${sh.error_code}`
                            : sh.receipt?.outcome_summary ||
                              (sh.repo_after_sha
                                ? `Commit ${sh.repo_after_sha.slice(0, 8)}`
                                : "Autonomous cycle")}
                        </td>
                        <td className="sd-tabular" data-align="right">
                          {totalTok > 0 ? formatCompactTokens(totalTok) : "—"}
                        </td>
                        <td data-align="right">
                          <StatusDot tone={st.tone} label={st.label} />
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )
        )}

        {tab === "files" && (
          <div className="sd-card-block" style={{ padding: 0, overflow: "hidden" }}>
            <div style={{ display: "grid", gridTemplateColumns: "220px minmax(0, 1fr)" }}>
              <div
                style={{
                  borderInlineEnd: "1px solid var(--yg-border-subtle)",
                  background: "var(--yg-surface)",
                  padding: 8,
                  display: "flex",
                  flexDirection: "column",
                  gap: 2,
                }}
              >
                {visibleAgentFiles.map((f) => {
                  const short = f.path.replace(`agents/${agent.agent_id}/`, "");
                  return (
                    <button
                      key={f.path}
                      type="button"
                      className="sd-tree-row"
                      data-active={selectedFile?.path === f.path ? "true" : "false"}
                      onClick={() => void handleOpenFile(f.path)}
                    >
                      <Icon name="folder" />
                      <span className="sd-tree-name">{short}</span>
                    </button>
                  );
                })}
                {allAgentFiles.length > visibleAgentFiles.length && (
                  <button
                    type="button"
                    className="sd-link-btn"
                    style={{ marginBlockStart: 8, paddingInline: 8 }}
                    onClick={() => setShowHidden((v) => !v)}
                  >
                    {showHidden
                      ? "Hide .gitkeep"
                      : `Show hidden (${allAgentFiles.length - visibleAgentFiles.length})`}
                  </button>
                )}
              </div>

              <div style={{ padding: 18, minWidth: 0 }}>
                {loadingFile ? (
                  <span className="sd-muted-small">Loading file…</span>
                ) : selectedFile ? (
                  <>
                    <div className="sd-section-head">
                      <span className="sd-mono sd-muted-small">{selectedFile.path}</span>
                      <div className="sd-section-actions">
                        <button
                          type="button"
                          className="sd-mini-btn"
                          onClick={() => setRawMarkdown((v) => !v)}
                        >
                          {rawMarkdown ? "Rendered" : "Raw"}
                        </button>
                        <button
                          type="button"
                          className="sd-link-btn"
                          onClick={() => openRepoFile(selectedFile.path)}
                        >
                          Open in Repository
                        </button>
                      </div>
                    </div>
                    {rawMarkdown ? (
                      <pre className="sd-code-pre">{selectedFile.content}</pre>
                    ) : (
                      <MarkdownRenderer content={selectedFile.content} />
                    )}
                  </>
                ) : (
                  <EmptyResult empty="Select a desk file to inspect." />
                )}
              </div>
            </div>
          </div>
        )}

        {tab === "authority" && (
          <>
            <section className="sd-card-block">
              <span className="sd-section-title">Observed token share</span>
              <ShareBar
                pct={spendStats.pct}
                tone="brand"
                label={`${spendStats.pct}% of company`}
              />
            </section>

            <section className="sd-card-block">
              <span className="sd-section-title">
                Effective grants &amp; permission boundaries ({agentBindings.length})
              </span>
              {agentBindings.length === 0 ? (
                <span className="sd-muted-small">
                  No explicit policy bindings attached to this employee.
                </span>
              ) : (
                <div>
                  {agentBindings.map((b) => (
                    <div key={b.binding_id} style={{ paddingBlock: 8 }}>
                      <div className="sd-attention-top">
                        <span className="sd-label">{b.policy_name || b.policy_id}</span>
                        <span className="sd-muted-small">
                          {b.binding_kind === "boundary" ? "Permissions Boundary" : "Grant"}
                        </span>
                      </div>
                      {b.statements.map((st) => (
                        <div key={st.statement_id} className="sd-policy-rule-row">
                          <span className="sd-effect-pill" data-effect={st.effect}>
                            {st.effect}
                          </span>
                          <span className="sd-mono">{st.action_pattern}</span>
                          <span className="sd-muted-small">on</span>
                          <span className="sd-mono">{st.resource_pattern}</span>
                        </div>
                      ))}
                    </div>
                  ))}
                </div>
              )}
            </section>

            {agent.status !== "retired" && (
              <section className="sd-card-block">
                <span className="sd-section-title">Lifecycle governance</span>
                <div className="sd-section-actions">
                  <button
                    type="button"
                    className="sd-mini-btn"
                    onClick={() => setConfirmGovAction("pause")}
                  >
                    {agentPaused ? `Resume ${displayName}` : `Pause ${displayName}`}
                  </button>
                  {!isCeo && (
                    <button
                      type="button"
                      className="sd-mini-btn"
                      data-tone="danger"
                      onClick={() => setConfirmGovAction("retire")}
                    >
                      Retire {displayName}
                    </button>
                  )}
                </div>
              </section>
            )}
          </>
        )}

        {tab === "direct" && (
          <section className="sd-card-block">
            {!isCeo ? (
              <>
                <Notice
                  tone="neutral"
                  title="Delegate through your Executive Lead"
                  action={
                    <button
                      type="button"
                      className="sd-mini-btn"
                      data-tone="brand"
                      onClick={() =>
                        openDirectCeo({
                          contextLabel: `Regarding ${displayName}`,
                          initialText: `Coordinate with ${displayName} to `,
                        })
                      }
                    >
                      Direct Executive Lead
                    </button>
                  }
                >
                  Normal board direction flows through your Executive Lead so company plans and
                  priorities stay aligned.
                </Notice>
                <DisclosureRow label={`Emergency Board override: steer ${displayName} directly`}>
                  <div style={{ display: "flex", flexDirection: "column", gap: 10, paddingTop: 10 }}>
                    <textarea
                      className="sd-native-textarea"
                      rows={3}
                      placeholder={`Direct override instruction for ${displayName}…`}
                      value={steerMsg}
                      onChange={(e) => setSteerMsg(e.target.value)}
                    />
                    <div className="sd-section-actions">
                      <select
                        aria-label="Delivery mode"
                        className="sd-filter-select"
                        value={steerMode}
                        onChange={(e) =>
                          setSteerMode(e.target.value as "follow_up" | "interrupt_redirect")
                        }
                      >
                        <option value="follow_up">Queue for next cycle</option>
                        <option value="interrupt_redirect">Interrupt active work</option>
                      </select>
                      <button
                        type="button"
                        className="sd-mini-btn"
                        data-tone="danger"
                        disabled={steering || !steerMsg.trim()}
                        onClick={() => void handleSteer()}
                      >
                        Send override
                      </button>
                    </div>
                  </div>
                </DisclosureRow>
              </>
            ) : (
              <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
                <span className="sd-section-title">Direct {displayName}</span>
                <textarea
                  className="sd-native-textarea"
                  rows={4}
                  placeholder={`Send a priority update or instruction to ${displayName}…`}
                  value={steerMsg}
                  onChange={(e) => setSteerMsg(e.target.value)}
                />
                <div className="sd-attention-foot">
                  <select
                    aria-label="Delivery mode"
                    className="sd-filter-select"
                    value={steerMode}
                    onChange={(e) =>
                      setSteerMode(e.target.value as "follow_up" | "interrupt_redirect")
                    }
                  >
                    <option value="follow_up">Queue for next cycle</option>
                    <option value="interrupt_redirect">Interrupt &amp; redirect</option>
                  </select>
                  <button
                    type="button"
                    className="sd-mini-btn"
                    data-tone="brand"
                    disabled={steering || !steerMsg.trim()}
                    onClick={() => void handleSteer()}
                  >
                    Send directive
                  </button>
                </div>
              </div>
            )}
          </section>
        )}
      </div>

      {/* Persistent Right Property Rail (308px, --yg-surface) */}
      <aside className="sd-record-rail" aria-label="Employee runtime properties">
        <div>
          <span className="sd-section-title">Runtime &amp; harness</span>
          <dl className="sd-prop-list" style={{ marginBlockStart: 12 }}>
            <div className="sd-prop-row">
              <dt>Status</dt>
              <dd>
                <StatusDot tone={summary.statusTone} label={summary.statusLabel} />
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
        </div>

        <div className="sd-card-block" style={{ padding: 12 }}>
          <span className="sd-label" style={{ fontSize: 12.5 }}>
            Private desk boundary
          </span>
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
