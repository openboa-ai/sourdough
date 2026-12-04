import { useEffect, useMemo, useState } from "react";
import {
  AgentAvatar,
  Badge,
  Button,
  ButtonGroup,
  Card,
  CodeBlock,
  DisclosureRow,
  EmptyResult,
  Heading,
  Icon,
  Inline,
  List,
  ListRow,
  Notice,
  RecordFacts,
  Select,
  Stack,
  Surface,
  Text,
  Textarea,
  Trace,
  type TraceEvent,
} from "@openboa/yogurt";
import { AdminApiError } from "../api/client";
import type { RepoFileContent, ShiftTranscript, WorkItem } from "../api/types";
import { approveWorkProposal, useCompany } from "../state/companyStore";
import {
  activeAgentsOnly,
  agentDisplayName,
  avatarPropsForAgent,
  formatMinorAmount,
  formatNsDateTime,
  formatNsTime,
  formatTokenCount,
  humanActorName,
  humanShiftStatus,
} from "../state/format";
import { ConsequenceConfirmDialog } from "./ConsequenceConfirmDialog";
import { MarkdownView } from "./MarkdownView";

function UnifiedDiffViewer({ diff }: { diff: string }) {
  if (!diff.trim()) {
    return <EmptyResult empty="No line changes in this diff." />;
  }
  const lines = diff.split("\n");
  return (
    <div className="sd-diff-box" role="region" aria-label="Unified Git diff">
      {lines.map((line, idx) => {
        const kind =
          line.startsWith("+") && !line.startsWith("+++")
            ? "add"
            : line.startsWith("-") && !line.startsWith("---")
              ? "del"
              : line.startsWith("@@") || line.startsWith("diff ")
                ? "hunk"
                : "ctx";
        return (
          <div key={idx} className="sd-diff-line" data-kind={kind}>
            <span className="sd-diff-num">{idx + 1}</span>
            <span className="sd-diff-code">{line || " "}</span>
          </div>
        );
      })}
    </div>
  );
}

function summarizeDiff(diff: string): { added: number; removed: number; files: number } {
  let added = 0;
  let removed = 0;
  let files = 0;
  for (const line of diff.split("\n")) {
    if (line.startsWith("diff --git ")) files += 1;
    else if (line.startsWith("+") && !line.startsWith("+++")) added += 1;
    else if (line.startsWith("-") && !line.startsWith("---")) removed += 1;
  }
  return { added, removed, files };
}

function DiffReviewFullscreen({ workId }: { workId: string }) {
  const { client, data, closeFullscreenInspector, openDirectCeo, refreshAll, pushToast } =
    useCompany();
  const [item, setItem] = useState<WorkItem | null>(
    () => data.workItems.find((w) => w.work_id === workId) ?? null,
  );
  const [diffText, setDiffText] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [feedback, setFeedback] = useState("");
  const [busy, setBusy] = useState(false);
  const [conflictHint, setConflictHint] = useState<string | null>(null);

  const branchName = useMemo(() => {
    const links = item?.links ?? [];
    for (const raw of links) {
      const clean = raw.replace(/^branch:/, "");
      if (clean.startsWith("work/")) return clean;
    }
    return null;
  }, [item]);

  useEffect(() => {
    if (!client) return;
    let cancelled = false;
    setLoading(true);
    setConflictHint(null);
    void (async () => {
      try {
        const full = await client.callAction<WorkItem>("work.get", { work_id: workId });
        if (cancelled) return;
        setItem(full);
        const branch = (full.links ?? [])
          .map((l) => l.replace(/^branch:/, ""))
          .find((l) => l.startsWith("work/"));
        if (branch) {
          let resolved = branch;
          if (
            full.assignee_id &&
            data.repoBranches.length > 0 &&
            !data.repoBranches.some((b) => b.name === branch)
          ) {
            const cleanAid = full.assignee_id.replace(/^agent:/, "");
            const scoped = `work/${cleanAid}/${branch.replace(/^work\//, "")}`;
            if (data.repoBranches.some((b) => b.name === scoped)) {
              resolved = scoped;
            }
          }
          try {
            const res = await client.diffRepo("main", resolved);
            if (!cancelled) setDiffText(res.diff);
          } catch (diffErr) {
            if (full.assignee_id && resolved === branch) {
              const cleanAid = full.assignee_id.replace(/^agent:/, "");
              const scoped = `work/${cleanAid}/${branch.replace(/^work\//, "")}`;
              const res = await client.diffRepo("main", scoped);
              if (!cancelled) setDiffText(res.diff);
            } else {
              throw diffErr;
            }
          }
        } else if (!cancelled) {
          setDiffText("");
        }
      } catch (err) {
        if (!cancelled) {
          pushToast(err instanceof Error ? err.message : "Could not load proposal diff.");
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [client, workId, pushToast]);

  const stats = useMemo(() => summarizeDiff(diffText ?? ""), [diffText]);
  const ownerName = humanActorName(item?.assignee_id, data.agents);
  const dependents = (item?.dependents ?? []).map(
    (depId) => data.workItems.find((w) => w.work_id === depId)?.title ?? depId,
  );

  const handleApprove = async () => {
    if (!client || !item) return;
    setBusy(true);
    setConflictHint(null);
    try {
      const res = await approveWorkProposal(client, item);
      pushToast(
        res.publishedBranch
          ? `Merged ${res.publishedBranch} and approved "${item.title}".`
          : `Approved "${item.title}".`,
      );
      await refreshAll();
      closeFullscreenInspector();
    } catch (err) {
      if (err instanceof AdminApiError && err.status === 409) {
        setConflictHint(
          err.hint ??
            `Branch conflicts with main. Send this back to ${ownerName} to rebase onto main before approving.`,
        );
      } else {
        pushToast(err instanceof Error ? err.message : "Approval failed.");
      }
    } finally {
      setBusy(false);
    }
  };

  const handleRequestChanges = async (customReason?: string) => {
    if (!client || !item) return;
    const reason = (customReason ?? feedback).trim();
    if (!reason) {
      pushToast("Enter review feedback so the employee knows what to revise.");
      return;
    }
    setBusy(true);
    try {
      await client.callAction("work.update", {
        work_id: item.work_id,
        expected_version: item.version,
        status: "open",
        review_feedback: reason,
      });
      pushToast(`Sent revision feedback to ${ownerName}.`);
      await refreshAll();
      closeFullscreenInspector();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not request changes.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Stack gap={16}>
      <Inline justify="between" align="center" gap={12} wrap>
        <Stack gap={4}>
          <Inline gap={8} align="center">
            <Badge tone="warning" dot={false}>
              Board Approval Review
            </Badge>
            {branchName && (
              <Badge tone="neutral" dot={false}>
                {branchName}
              </Badge>
            )}
          </Inline>
          <Heading level={2}>{item?.title ?? "Loading proposal..."}</Heading>
          <Text variant="help">
            Proposed by {ownerName}
            {item?.version ? ` · v${item.version}` : ""}
            {stats.files > 0
              ? ` · ${stats.files} file(s), +${stats.added} / -${stats.removed} lines`
              : ""}
          </Text>
        </Stack>

        <ButtonGroup label="Proposal actions">
          <Button
            emphasis="quiet"
            onClick={() =>
              openDirectCeo({
                contextLabel: `Review: ${item?.title ?? workId}`,
                initialText: "Walk me through the risks and alternatives on this proposal.",
              })
            }
          >
            Discuss with CEO
          </Button>
          <Button
            emphasis="filled"
            tone="brand"
            pending={busy}
            disabled={!item || loading}
            onClick={() => void handleApprove()}
          >
            {branchName ? "Merge & Approve" : "Approve"}
          </Button>
        </ButtonGroup>
      </Inline>

      {conflictHint && (
        <Notice
          tone="danger"
          title="Merge conflict with main"
          action={
            <Button
              size="compact"
              emphasis="filled"
              tone="danger"
              pending={busy}
              onClick={() =>
                void handleRequestChanges(
                  `Rebase ${branchName ?? "your branch"} onto latest main to resolve merge conflicts and resubmit for approval.`,
                )
              }
            >
              Send back to {ownerName} to rebase
            </Button>
          }
        >
          {conflictHint}
        </Notice>
      )}

      {item?.description && (
        <Surface variant="surface" density="compact">
          <Stack gap={6}>
            <Text variant="cap">Proposal Summary</Text>
            <MarkdownView content={item.description} />
          </Stack>
        </Surface>
      )}

      {dependents.length > 0 && (
        <Surface variant="outlined" density="compact">
          <Stack gap={4}>
            <Text variant="cap">Downstream Impact ({dependents.length} dependent item(s))</Text>
            <Text variant="help">
              Approving this deliverable will automatically unblock: {dependents.join(", ")}.
            </Text>
          </Stack>
        </Surface>
      )}

      <Stack gap={8}>
        <Text variant="cap">
          {branchName ? `Git Diff (main .. ${branchName})` : "Linked Repository Diff"}
        </Text>
        {loading ? (
          <Text variant="help">Loading diff from repository...</Text>
        ) : diffText ? (
          <UnifiedDiffViewer diff={diffText} />
        ) : (
          <Surface variant="surface" density="compact">
            <Text variant="help">
              This deliverable has no linked feature branch; approving marks the work item complete and unblocks dependents.
            </Text>
          </Surface>
        )}
      </Stack>

      <Surface variant="outlined" density="compact">
        <Stack gap={12}>
          <Text variant="cap">Request Revisions</Text>
          <Textarea
            label="Feedback for employee"
            placeholder={`Explain what ${ownerName} should revise before resubmitting...`}
            rows={3}
            value={feedback}
            onChange={(e) => setFeedback(e.target.value)}
          />
          <Inline justify="end">
            <Button
              size="compact"
              emphasis="soft"
              pending={busy}
              disabled={!feedback.trim()}
              onClick={() => void handleRequestChanges()}
            >
              Send revision feedback
            </Button>
          </Inline>
        </Stack>
      </Surface>
    </Stack>
  );
}

function ShiftTraceFullscreen({ shiftId }: { shiftId: string }) {
  const { client, data, openEmployeeDesk, pushToast } = useCompany();
  const [transcript, setTranscript] = useState<ShiftTranscript | null>(null);
  const [diffText, setDiffText] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    if (!client) return;
    let cancelled = false;
    setLoading(true);
    void (async () => {
      try {
        const tr = await client.getShiftTranscript(shiftId);
        if (cancelled) return;
        setTranscript(tr);
        if (
          tr.shift.repo_before_sha &&
          tr.shift.repo_after_sha &&
          tr.shift.repo_before_sha !== tr.shift.repo_after_sha
        ) {
          const d = await client
            .diffRepo(tr.shift.repo_before_sha, tr.shift.repo_after_sha)
            .catch(() => ({ diff: "", truncated: false }));
          if (!cancelled) setDiffText(d.diff);
        }
      } catch (err) {
        if (!cancelled) {
          pushToast(err instanceof Error ? err.message : "Could not load execution trace.");
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [client, shiftId, pushToast]);

  // Aggregate ALL usage records across the Shift (REQ-UI-07, ADR-36)
  const receipt = transcript?.receipt ?? transcript?.shift.receipt ?? null;
  const usageTotals = useMemo(() => {
    const rows = transcript?.usage ?? [];
    const input = receipt?.input_tokens ?? rows.reduce((sum, u) => sum + u.input_tokens, 0);
    const output = receipt?.output_tokens ?? rows.reduce((sum, u) => sum + u.output_tokens, 0);
    const cached = receipt?.cached_tokens ?? rows.reduce((sum, u) => sum + (u.cached_tokens ?? 0), 0);
    const reasoning =
      receipt?.reasoning_tokens ?? rows.reduce((sum, u) => sum + (u.reasoning_tokens ?? 0), 0);
    const peakContext =
      receipt?.peak_context_tokens ??
      rows.reduce((mx, u) => Math.max(mx, u.peak_context_tokens ?? 0), 0);
    const requests =
      receipt?.llm_requests ?? rows.reduce((sum, u) => sum + (u.request_count ?? 1), 0);
    const apiCost = rows.reduce(
      (sum, u) => sum + (u.billing_mode === "api_usage" ? u.cost_minor ?? 0 : 0),
      0,
    );
    const models = Array.from(new Set(rows.map((u) => `${u.provider}/${u.model}`)));
    return {
      count: rows.length,
      requests,
      input,
      output,
      cached,
      reasoning,
      peakContext,
      apiCost,
      models,
    };
  }, [transcript, receipt]);

  const traceEvents: TraceEvent[] = useMemo(() => {
    if (!transcript) return [];
    const evs: TraceEvent[] = [];
    if (receipt && receipt.actions.length > 0) {
      receipt.actions.forEach((act, idx) => {
        evs.push({
          id: `rcp-act-${idx}`,
          index: `#${idx + 1}`,
          title: `${act.action}${act.mutating ? " (mutating)" : ""} · ${act.outcome}`,
          state: act.outcome === "allowed" ? "complete" : "flagged",
          detail: [act.resource || "*", act.error_code ? `error: ${act.error_code}` : ""]
            .filter(Boolean)
            .join(" · "),
        });
      });
    } else {
      transcript.session_entries.forEach((s, idx) => {
        evs.push({
          id: `sess-${idx}`,
          index: formatNsTime(s.occurred_at_ns),
          title: s.kind.replace(/_/g, " "),
          state: s.kind.includes("fail") || s.kind.includes("error") ? "flagged" : "complete",
          detail: JSON.stringify(s.data, null, 2),
        });
      });
    }
    transcript.audit_entries.forEach((a) => {
      evs.push({
        id: a.audit_id,
        index: formatNsTime(a.occurred_at_ns),
        title: `${a.action} · ${a.outcome}`,
        state: a.outcome === "allowed" ? "complete" : "flagged",
        detail: `${a.resource} (${a.reason_code})`,
      });
    });
    return evs;
  }, [transcript, receipt]);

  if (loading) return <Text variant="help">Loading work cycle trace...</Text>;
  if (!transcript) return <EmptyResult empty="Execution trace unavailable." />;

  const st = humanShiftStatus(transcript.shift.status);
  const actorName = humanActorName(transcript.shift.agent_id, data.agents);

  return (
    <Stack gap={16}>
      <Inline justify="between" align="center" gap={12} wrap>
        <Inline gap={12} align="center">
          <AgentAvatar
            {...avatarPropsForAgent(transcript.shift.agent_id, data.agents)}
            size={34}
            state={transcript.shift.status === "running" ? "working" : "ready"}
          />
          <Stack gap={2}>
            <Heading level={2}>{actorName} · Execution Trace</Heading>
            <Text variant="help" className="sd-tabular">
              Started {formatNsDateTime(transcript.shift.started_at_ns)}
              {transcript.shift.finished_at_ns
                ? ` · Finished ${formatNsDateTime(transcript.shift.finished_at_ns)}`
                : " · In progress"}
              {receipt ? ` · scope ${receipt.session_scope} (${receipt.shift_kind})` : ""}
            </Text>
          </Stack>
        </Inline>
        <Inline gap={8} align="center">
          {receipt?.no_op && (
            <Badge tone="neutral" dot={false}>
              NO_OP
            </Badge>
          )}
          <Badge tone={st.tone} dot={false}>
            {st.label}
          </Badge>
          <Button
            size="compact"
            emphasis="soft"
            onClick={() => openEmployeeDesk(transcript.shift.agent_id)}
          >
            Employee desk
          </Button>
        </Inline>
      </Inline>

      {receipt?.outcome_summary && (
        <Notice tone="neutral" title="Shift Receipt Summary">
          {receipt.outcome_summary}
        </Notice>
      )}

      {transcript.shift.error_code && (
        <Notice tone="danger" title="Cycle ended with error">
          Error code: {transcript.shift.error_code}
        </Notice>
      )}

      <RecordFacts
        source={usageTotals.models.join(", ") || "No metered LLM calls"}
        asOf={`${usageTotals.requests} LLM turn(s) · ${usageTotals.count} record(s)`}
        facts={[
          {
            id: "tokens",
            label: "Total Tokens (In / Out)",
            value: `${formatTokenCount(usageTotals.input)} / ${formatTokenCount(usageTotals.output)}`,
          },
          {
            id: "cached",
            label: "Cached / Peak Context",
            value: `${formatTokenCount(usageTotals.cached)} / ${formatTokenCount(usageTotals.peakContext)}`,
          },
          {
            id: "cost",
            label: "Observed AI Spend",
            value: formatMinorAmount(usageTotals.apiCost, "USD", 6),
          },
          {
            id: "commit",
            label: "Repository Commit / Branches",
            value:
              receipt && receipt.branches_pushed.length > 0
                ? receipt.branches_pushed.join(", ")
                : transcript.shift.repo_after_sha?.slice(0, 8) ?? "No commit",
          },
        ]}
      />

      {diffText && (
        <Stack gap={8}>
          <Text variant="cap">Repository Changes Produced</Text>
          <UnifiedDiffViewer diff={diffText} />
        </Stack>
      )}

      <Stack gap={8}>
        <Text variant="cap">Recorded Execution Steps &amp; Actions ({traceEvents.length})</Text>
        {traceEvents.length === 0 ? (
          <EmptyResult empty="No detailed session steps recorded for this cycle." />
        ) : (
          <Trace label="Execution trace" events={traceEvents} />
        )}
      </Stack>

      <DisclosureRow label="Technical provenance">
        <dl className="sd-impact-dl">
          <dt>Shift ID</dt>
          <dd className="sd-tabular">{transcript.shift.shift_id}</dd>
          <dt>Fencing token</dt>
          <dd className="sd-tabular">{transcript.shift.fencing_token}</dd>
          <dt>Before SHA</dt>
          <dd className="sd-tabular">{transcript.shift.repo_before_sha ?? "—"}</dd>
          <dt>After SHA</dt>
          <dd className="sd-tabular">{transcript.shift.repo_after_sha ?? "—"}</dd>
        </dl>
      </DisclosureRow>
    </Stack>
  );
}

function CharterAuthorityFullscreen({ initialAgentId }: { initialAgentId?: string }) {
  const { client, data, openDirectCeo, refreshAll, pushToast } = useCompany();
  const activeAgents = useMemo(() => activeAgentsOnly(data.agents), [data.agents]);
  const [selectedAgentId, setSelectedAgentId] = useState<string>(
    initialAgentId ?? activeAgents[0]?.agent_id ?? "ceo",
  );
  const [charter, setCharter] = useState<RepoFileContent | null>(null);
  const [charterRaw, setCharterRaw] = useState(false);
  const [confirmAction, setConfirmAction] = useState<"pause" | "retire" | null>(null);
  const [busyInboxId, setBusyInboxId] = useState<string | null>(null);

  useEffect(() => {
    if (!client) return;
    let cancelled = false;
    void client
      .readRepoFile("CHARTER.md", "main")
      .then((res) => {
        if (!cancelled) setCharter(res);
      })
      .catch(() => {
        if (!cancelled) setCharter(null);
      });
    return () => {
      cancelled = true;
    };
  }, [client]);

  const agent = data.agents.find((a) => a.agent_id === selectedAgentId) ?? activeAgents[0] ?? null;
  const agentSubject = agent ? `agent:${agent.agent_id}` : "";
  const agentBindings = useMemo(
    () => data.policyBindings.filter((b) => b.subject_id === agentSubject),
    [data.policyBindings, agentSubject],
  );
  const agentInbox = useMemo(
    () => (agent ? data.inboxItems.filter((i) => i.agent_id === agent.agent_id) : []),
    [data.inboxItems, agent],
  );
  const agentPaused = Boolean(
    agent && (data.status?.active_pauses ?? []).includes(`agent:${agent.agent_id}`),
  );

  // REQ-FIN-04 compliant post-hoc observed AI spend share (zero unenforced budget caps)
  const spendStats = useMemo(() => {
    const totalMinor = data.usageRecords.reduce(
      (s, u) => s + (u.billing_mode === "api_usage" ? u.cost_minor ?? 0 : 0),
      0,
    );
    const mine = agent
      ? data.usageRecords.filter((u) => u.agent_id === agent.agent_id)
      : [];
    const myMinor = mine.reduce(
      (s, u) => s + (u.billing_mode === "api_usage" ? u.cost_minor ?? 0 : 0),
      0,
    );
    const myTokens = mine.reduce((s, u) => s + u.input_tokens + u.output_tokens, 0);
    const pct = totalMinor > 0 ? Math.round((myMinor / totalMinor) * 100) : 0;
    return { myMinor, myTokens, pct };
  }, [data.usageRecords, agent]);

  const handleInboxOp = async (itemId: string, op: "retry" | "cancel") => {
    if (!client) return;
    setBusyInboxId(itemId);
    try {
      if (op === "retry") {
        await client.retryInbox(itemId);
        pushToast("Re-queued inbox item for immediate retry.");
      } else {
        await client.cancelInbox(itemId);
        pushToast("Cancelled inbox item.");
      }
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not update inbox item.");
    } finally {
      setBusyInboxId(null);
    }
  };

  const handleConfirmedGovernance = async () => {
    if (!client || !agent || !confirmAction) return;
    try {
      if (confirmAction === "pause") {
        if (agentPaused) {
          await client.resumePause(`agent:${agent.agent_id}`);
          pushToast(`Resumed ${agent.display_name}.`);
        } else {
          await client.engagePause(`agent:${agent.agent_id}`, "Board scoped pause");
          pushToast(`Paused ${agent.display_name}.`);
        }
      } else {
        await client.callAction("agent.update", {
          agent_id: agent.agent_id,
          mode: "retire",
          reason: "Retired by Board governance action",
        });
        pushToast(`Retired ${agent.display_name}.`);
      }
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Governance action failed.");
    } finally {
      setConfirmAction(null);
    }
  };

  return (
    <Stack gap={24}>
      <Card
        title="Company Charter"
        description="Governing purpose, risk guardrails, and operating boundaries published in /repo/CHARTER.md."
        headerAction={
          <Inline gap={8}>
            <Button size="compact" emphasis="quiet" onClick={() => setCharterRaw((v) => !v)}>
              {charterRaw ? "Rendered" : "Raw"}
            </Button>
            <Button
              size="compact"
              emphasis="filled"
              tone="brand"
              onClick={() =>
                openDirectCeo({
                  contextLabel: "Charter Amendment Proposal",
                  initialText:
                    "Draft a proposed amendment to /repo/CHARTER.md on a work/* branch for Board review:",
                  createGoal: true,
                })
              }
            >
              Propose Charter Amendment (via CEO)
            </Button>
          </Inline>
        }
      >
        {charter ? (
          charterRaw ? (
            <CodeBlock code={charter.content} language="markdown" />
          ) : (
            <MarkdownView content={charter.content} />
          )
        ) : (
          <EmptyResult empty="CHARTER.md has not been published yet." />
        )}
      </Card>

      <Card
        title="Employee Authority & Permissions Boundaries"
        description="Inspect effective grants, hard permission boundaries, observed AI spend share, and inbox recovery."
        headerAction={
          data.agents.length > 0 ? (
            <Select
              label="Employee"
              value={selectedAgentId}
              onValueChange={setSelectedAgentId}
              options={data.agents.map((a) => ({
                id: a.agent_id,
                label: `${agentDisplayName(a)}${a.role ? ` · ${a.role}` : ""}${a.status === "retired" ? " (Retired)" : ""}`,
              }))}
            />
          ) : undefined
        }
      >
        {agent ? (
          <Stack gap={16}>
            <RecordFacts
              source={`${agentDisplayName(agent)}${agent.role ? ` · ${agent.role}` : ""} (${agent.status})`}
              asOf="Observed telemetry (post-hoc)"
              facts={[
                { id: "spend", label: "Observed AI Spend", value: formatMinorAmount(spendStats.myMinor, "USD", 6) },
                { id: "share", label: "Company Spend Share", value: `${spendStats.pct}%` },
                { id: "tokens", label: "Observed Tokens", value: formatTokenCount(spendStats.myTokens) },
                { id: "bindings", label: "Active Policy Bindings", value: String(agentBindings.length) },
              ]}
            />

            <Stack gap={8}>
              <Text variant="cap">Effective Grants &amp; Permissions Boundaries</Text>
              {agentBindings.length === 0 ? (
                <EmptyResult empty="No explicit policy bindings attached to this employee." />
              ) : (
                <List label="Employee policy bindings" divided>
                  {agentBindings.map((b) => (
                    <ListRow
                      key={b.binding_id}
                      title={b.policy_name || b.policy_id}
                      description={
                        b.statements
                          .map((s) => `${s.effect.toUpperCase()} ${s.action_pattern} on ${s.resource_pattern}`)
                          .join(" · ") || `Scope ${b.resource_scope}`
                      }
                      trailing={
                        <Badge tone={b.binding_kind === "boundary" ? "warning" : "brand"} dot={false}>
                          {b.binding_kind === "boundary" ? "Permissions Boundary" : "Grant"}
                        </Badge>
                      }
                    />
                  ))}
                </List>
              )}
            </Stack>

            <Stack gap={8}>
              <Text variant="cap">Pending &amp; Failed Wake Queue ({agentInbox.length})</Text>
              {agentInbox.length === 0 ? (
                <Text variant="help">Inbox queue is clear for {agent.display_name}.</Text>
              ) : (
                <List label="Employee inbox items" divided>
                  {agentInbox.slice(0, 10).map((it) => (
                    <ListRow
                      key={it.item_id}
                      title={`${it.topic} (${it.state.replace(/_/g, " ")})`}
                      description={
                        it.last_error
                          ? `Attempt ${it.attempt_count} · Error: ${it.last_error}`
                          : `Attempt ${it.attempt_count} · Created ${formatNsDateTime(it.created_at_ns)}`
                      }
                      trailing={
                        <Badge
                          tone={
                            it.state === "dead_letter"
                              ? "danger"
                              : it.state === "running"
                                ? "brand"
                                : "neutral"
                          }
                          dot={false}
                        >
                          {it.state.replace(/_/g, " ")}
                        </Badge>
                      }
                      actions={
                        it.state === "dead_letter" || it.state === "queued" ? (
                          <Inline gap={6}>
                            <Button
                              size="compact"
                              emphasis="soft"
                              pending={busyInboxId === it.item_id}
                              onClick={() => void handleInboxOp(it.item_id, "retry")}
                            >
                              Retry
                            </Button>
                            <Button
                              size="compact"
                              emphasis="quiet"
                              tone="danger"
                              pending={busyInboxId === it.item_id}
                              onClick={() => void handleInboxOp(it.item_id, "cancel")}
                            >
                              Cancel
                            </Button>
                          </Inline>
                        ) : undefined
                      }
                    />
                  ))}
                </List>
              )}
            </Stack>

            {agent.status === "active" && (
              <Inline justify="end" gap={8}>
                <Button
                  size="compact"
                  emphasis="soft"
                  tone={agentPaused ? "brand" : "danger"}
                  onClick={() => setConfirmAction("pause")}
                >
                  {agentPaused ? `Resume ${agent.display_name}` : `Pause ${agent.display_name}`}
                </Button>
                {agent.agent_id !== "ceo" && (
                  <Button
                    size="compact"
                    emphasis="quiet"
                    tone="danger"
                    onClick={() => setConfirmAction("retire")}
                  >
                    Retire employee
                  </Button>
                )}
              </Inline>
            )}
          </Stack>
        ) : (
          <EmptyResult empty="No employees registered." />
        )}
      </Card>

      <ConsequenceConfirmDialog
        open={confirmAction !== null && agent !== null}
        onOpenChange={(open) => {
          if (!open) setConfirmAction(null);
        }}
        title={
          confirmAction === "retire"
            ? `Retire ${agent?.display_name ?? "employee"}?`
            : agentPaused
              ? `Resume ${agent?.display_name ?? "employee"}?`
              : `Pause ${agent?.display_name ?? "employee"}?`
        }
        whatChanges={
          confirmAction === "retire"
            ? "Revokes active tokens, halts future autonomous runs, and moves this employee to the retired custody ledger."
            : agentPaused
              ? "Restores autonomous scheduling and queued work for this employee."
              : "Halts this employee's active tokens and future runs without pausing the rest of the company."
        }
        whatStaysUntouched="Published /repo files, historical shifts, audit records, and other employees remain intact."
        confirmLabel={
          confirmAction === "retire"
            ? "Retire employee"
            : agentPaused
              ? "Resume employee"
              : "Pause employee"
        }
        tone={confirmAction === "pause" && agentPaused ? "brand" : "danger"}
        onConfirm={handleConfirmedGovernance}
      />
    </Stack>
  );
}

export function FullscreenInspectors() {
  const { fullscreenInspector, closeFullscreenInspector } = useCompany();

  useEffect(() => {
    if (!fullscreenInspector) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") closeFullscreenInspector();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [fullscreenInspector, closeFullscreenInspector]);

  if (!fullscreenInspector) return null;

  const crumbLabel =
    fullscreenInspector.kind === "diff"
      ? "Proposal Diff Review"
      : fullscreenInspector.kind === "trace"
        ? "Execution Trace"
        : "Charter & Authority Boundaries";

  return (
    <div className="sd-stage-inner">
      <div className="sd-fullscreen-bar">
        <Button size="compact" emphasis="quiet" onClick={closeFullscreenInspector}>
          <Icon name="back" /> Back
        </Button>
        <span className="sd-verdict-sep" aria-hidden="true">
          /
        </span>
        <Text variant="help">Company</Text>
        <span className="sd-verdict-sep" aria-hidden="true">
          /
        </span>
        <Text className="sd-label">{crumbLabel}</Text>
      </div>

      {fullscreenInspector.kind === "diff" && (
        <DiffReviewFullscreen workId={fullscreenInspector.workId} />
      )}
      {fullscreenInspector.kind === "trace" && (
        <ShiftTraceFullscreen shiftId={fullscreenInspector.shiftId} />
      )}
      {fullscreenInspector.kind === "authority" && (
        <CharterAuthorityFullscreen initialAgentId={fullscreenInspector.agentId} />
      )}
    </div>
  );
}
