import {
  Button,
  EmptyResult,
  Notice,
  Progress,
  Stack,
  Status,
  Tabs,
  Textarea,
  TextField,
} from "@openboa/yogurt";
import { AgentAvatar, extractMarkdownToc, MarkdownView } from "@openboa/yogurt/agent-kit";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Fragment, useMemo, useState } from "react";
import { AdminApiError, isAbortError } from "../../api/client";
import type {
  AgentItem,
  EmployeeDeskTab,
  PolicyBindingItem,
  RepoFileContent,
  UsageRecordItem,
} from "../../api/types";
import { useCompany } from "../../state/companyStore";
import {
  activeAgentsOnly,
  agentDisplayName,
  agentRoleLabel,
  avatarPropsForAgent,
  formatCompactTokens,
  formatMinorAmount,
  normalizeAgentId,
} from "../../state/format";
import { REPO_DETAIL_QUERY_ROOT } from "../../state/queryKeys";

function charterFileQueryKey(baseUrl: string, instanceId: string) {
  return [...REPO_DETAIL_QUERY_ROOT, "charter", baseUrl, instanceId, "main", "CHARTER.md"] as const;
}

type CharterTab = "charter" | "matrix";

function isCharterTab(value: string): value is CharterTab {
  return value === "charter" || value === "matrix";
}

function CharterTabView({
  charter,
  editing,
  charterRaw,
  conflictMsg,
  draftContent,
  commitMsg,
  saving,
  onReloadLatest,
  onDraftChange,
  onCommitMsgChange,
  onCancelEdit,
  onSaveCharter,
}: {
  charter: RepoFileContent | null;
  editing: boolean;
  charterRaw: boolean;
  conflictMsg: string | null;
  draftContent: string;
  commitMsg: string;
  saving: boolean;
  onReloadLatest: () => void;
  onDraftChange: (value: string) => void;
  onCommitMsgChange: (value: string) => void;
  onCancelEdit: () => void;
  onSaveCharter: () => void;
}) {
  const toc = useMemo(
    () => (charter && !charterRaw ? extractMarkdownToc(charter.content) : []),
    [charter, charterRaw],
  );

  if (!charter) {
    return <EmptyResult empty="CHARTER.md has not been published yet." />;
  }

  if (editing) {
    return (
      <Stack gap={12}>
        {conflictMsg && (
          <Notice
            tone="warning"
            title="Version conflict (409 CAS)"
            action={
              <Button size="compact" emphasis="quiet" onClick={onReloadLatest}>
                Reload latest
              </Button>
            }
          >
            {conflictMsg}
          </Notice>
        )}
        <Textarea
          label="CHARTER.md Markdown"
          className="sd-mono"
          rows={16}
          value={draftContent}
          onChange={(e) => onDraftChange(e.target.value)}
        />
        <TextField
          label="Commit message"
          placeholder="chore(board): refine company mission & guardrails"
          value={commitMsg}
          onChange={(e) => onCommitMsgChange(e.target.value)}
        />
        <div className="sd-section-actions">
          <Button size="compact" emphasis="quiet" disabled={saving} onClick={onCancelEdit}>
            Cancel
          </Button>
          <Button
            size="compact"
            emphasis="filled"
            tone="brand"
            disabled={saving}
            onClick={onSaveCharter}
          >
            {saving ? "Saving…" : "Save Charter"}
          </Button>
        </div>
      </Stack>
    );
  }

  if (charterRaw) {
    return <pre className="sd-code-pre">{charter.content}</pre>;
  }

  return (
    <div className="sd-repo-doc-grid" data-toc={toc.length > 1 ? "true" : "false"}>
      <MarkdownView content={charter.content} />
      {toc.length > 1 && (
        <nav className="sd-doc-toc" aria-label="Charter outline">
          <span className="sd-doc-toc-title">On this page</span>
          {toc.map((h) => (
            <a key={h.id} href={`#${h.id}`} className="sd-doc-toc-link" data-level={h.level}>
              {h.text}
            </a>
          ))}
        </nav>
      )}
    </div>
  );
}

function AuthorityMatrixRow({
  agent,
  allAgents,
  bindings,
  usageRecords,
  totalTokensAll,
  activePauses,
  isExpanded,
  onToggleExpand,
  onOpenEmployeeDesk,
}: {
  agent: AgentItem;
  allAgents: readonly AgentItem[];
  bindings: readonly PolicyBindingItem[];
  usageRecords: readonly UsageRecordItem[];
  totalTokensAll: number;
  activePauses: readonly string[];
  isExpanded: boolean;
  onToggleExpand: () => void;
  onOpenEmployeeDesk: (agentId: string, tab: EmployeeDeskTab) => void;
}) {
  const mine = usageRecords.filter((u) => normalizeAgentId(u.agent_id) === agent.agent_id);
  const tokens = mine.reduce((s, u) => s + u.input_tokens + u.output_tokens, 0);
  const spendMinor = mine.reduce(
    (s, u) => s + (u.billing_mode === "api_usage" ? (u.cost_minor ?? 0) : 0),
    0,
  );
  const pct = totalTokensAll > 0 ? Math.round((tokens / totalTokensAll) * 100) : 0;
  const paused = activePauses.includes(`agent:${agent.agent_id}`);
  const statusLabel = agent.status === "retired" ? "Retired" : paused ? "Paused" : "Active";
  const statusTone = agent.status === "retired" || paused ? "neutral" : "success";
  const displayName = agentDisplayName(agent);

  return (
    <Fragment>
      <tr data-clickable="true" onClick={onToggleExpand}>
        <td>
          <div className="sd-agent-identity">
            <AgentAvatar {...avatarPropsForAgent(agent.agent_id, allAgents)} size={26} label="" />
            <div className="sd-agent-title-block">
              <span className="sd-label">{displayName}</span>
              <span className="sd-muted-small">{agentRoleLabel(agent)}</span>
            </div>
          </div>
        </td>
        <td>
          <Status tone={statusTone}>{statusLabel}</Status>
        </td>
        <td className="sd-tabular">{bindings.length} policy binding(s)</td>
        <td className="sd-tabular">{formatCompactTokens(tokens)}</td>
        <td>
          <Progress label={`${displayName} token share`} value={pct} max={100} />
        </td>
        <td className="sd-tabular" data-align="right">
          {formatMinorAmount(spendMinor, "USD", 6)}
        </td>
      </tr>
      {isExpanded && (
        <tr>
          <td colSpan={6} className="sd-recessed-surface sd-p-14">
            <div className="sd-section-head">
              <span className="sd-section-title">
                Effective policy statements for {displayName}
              </span>
              <Button
                size="compact"
                emphasis="soft"
                onClick={() => onOpenEmployeeDesk(agent.agent_id, "authority")}
              >
                Open Employee Desk
              </Button>
            </div>
            {bindings.length === 0 ? (
              <span className="sd-muted-small">No explicit policy bindings attached.</span>
            ) : (
              bindings.flatMap((b) =>
                b.statements.map((st) => (
                  <div key={`${b.binding_id}-${st.statement_id}`} className="sd-policy-rule-row">
                    <span className="sd-effect-pill" data-effect={st.effect}>
                      {st.effect}
                    </span>
                    <span className="sd-mono">{st.action_pattern}</span>
                    <span className="sd-muted-small">on</span>
                    <span className="sd-mono">{st.resource_pattern}</span>
                    <span className="sd-muted-small">
                      ({b.binding_kind === "boundary" ? "Boundary" : "Grant"})
                    </span>
                  </div>
                )),
              )
            )}
          </td>
        </tr>
      )}
    </Fragment>
  );
}

function classifyCharterSaveError(err: unknown): { conflict?: string; toast?: string } {
  if (err instanceof AdminApiError && err.status === 409) {
    return {
      conflict:
        "CHARTER.md was updated on the server while you were editing. Reload the latest version before saving.",
    };
  }
  return { toast: err instanceof Error ? err.message : "Could not save CHARTER.md." };
}

export function CharterAuthorityFullscreen({ initialAgentId }: { initialAgentId?: string }) {
  const { baseUrl, client, data, openDirectCeo, openEmployeeDesk, refreshAll, pushToast } =
    useCompany();
  const queryClient = useQueryClient();
  const instanceId = data.status?.instance_id ?? "";
  const charterQueryKey = useMemo(
    () => charterFileQueryKey(baseUrl, instanceId),
    [baseUrl, instanceId],
  );
  const [tab, setTab] = useState<CharterTab>(initialAgentId ? "matrix" : "charter");
  const [charterRaw, setCharterRaw] = useState(false);
  const [editing, setEditing] = useState(false);
  const [draftContent, setDraftContent] = useState("");
  const [draftBaseSha, setDraftBaseSha] = useState<string | null>(null);
  const [commitMsg, setCommitMsg] = useState("");
  const [saving, setSaving] = useState(false);
  const [conflictMsg, setConflictMsg] = useState<string | null>(null);
  const [expandedAgentId, setExpandedAgentId] = useState<string | null>(initialAgentId ?? null);

  const charterQuery = useQuery({
    queryKey: charterQueryKey,
    queryFn: async ({ signal }): Promise<RepoFileContent | null> => {
      if (!client) return null;
      try {
        return await client.readRepoFile("CHARTER.md", "main", { signal });
      } catch (err) {
        if (isAbortError(err)) throw err;
        return null;
      }
    },
    enabled: Boolean(client),
    staleTime: 0,
  });

  const charter = charterQuery.data ?? null;

  const handleReloadLatest = async () => {
    const result = await charterQuery.refetch();
    if (result.data) {
      setDraftContent(result.data.content);
      setDraftBaseSha(result.data.blob_sha);
      setConflictMsg(null);
    }
  };

  const handleSaveCharter = async () => {
    if (!client || !charter) return;
    setSaving(true);
    setConflictMsg(null);
    try {
      const res = await client.writeRepoFile({
        path: "CHARTER.md",
        content: draftContent,
        expected_blob_sha: draftBaseSha ?? charter.blob_sha,
        message: commitMsg.trim() || "chore(board): update CHARTER.md",
      });
      queryClient.setQueryData<RepoFileContent>(charterQueryKey, {
        ...charter,
        content: draftContent,
        size_bytes: res.size_bytes,
        blob_sha: res.blob_sha,
      });
      void queryClient.invalidateQueries({ queryKey: REPO_DETAIL_QUERY_ROOT });
      setEditing(false);
      setDraftBaseSha(null);
      setCommitMsg("");
      pushToast("Saved CHARTER.md and notified Executive Lead.");
      await refreshAll();
    } catch (err) {
      const outcome = classifyCharterSaveError(err);
      if (outcome.conflict) setConflictMsg(outcome.conflict);
      else if (outcome.toast) pushToast(outcome.toast);
    } finally {
      setSaving(false);
    }
  };

  const activeAgents = useMemo(() => activeAgentsOnly(data.agents), [data.agents]);
  const totalTokensAll = useMemo(
    () => data.usageRecords.reduce((sum, u) => sum + u.input_tokens + u.output_tokens, 0),
    [data.usageRecords],
  );
  const activePauses = data.status?.active_pauses ?? [];

  return (
    <div className="sd-stage-inner">
      <div className="sd-section-head">
        <Tabs
          label="Charter and authority views"
          presentation="pill"
          value={tab}
          onValueChange={(next) => {
            if (isCharterTab(next)) setTab(next);
          }}
          items={[
            { id: "charter", label: "Company Charter" },
            { id: "matrix", label: "Authority Matrix", count: activeAgents.length },
          ]}
        />
        <div className="sd-section-actions">
          {tab === "charter" && charter && !editing && (
            <>
              <Button size="compact" emphasis="soft" onClick={() => setCharterRaw((v) => !v)}>
                {charterRaw ? "Rendered" : "Raw"}
              </Button>
              <Button
                size="compact"
                emphasis="soft"
                onClick={() => {
                  setDraftContent(charter.content);
                  setDraftBaseSha(charter.blob_sha);
                  setConflictMsg(null);
                  setEditing(true);
                }}
              >
                Edit Charter
              </Button>
            </>
          )}
          <Button
            size="compact"
            emphasis="filled"
            tone="brand"
            onClick={() =>
              openDirectCeo({
                contextLabel: "Charter Amendment Proposal",
                initialText:
                  "Draft a proposed amendment to /repo/CHARTER.md on a work/* branch for Board review: ",
                createGoal: true,
              })
            }
          >
            Propose Charter amendment
          </Button>
        </div>
      </div>

      {tab === "charter" ? (
        <CharterTabView
          charter={charter}
          editing={editing}
          charterRaw={charterRaw}
          conflictMsg={conflictMsg}
          draftContent={draftContent}
          commitMsg={commitMsg}
          saving={saving}
          onReloadLatest={() => void handleReloadLatest()}
          onDraftChange={setDraftContent}
          onCommitMsgChange={setCommitMsg}
          onCancelEdit={() => {
            setEditing(false);
            setDraftBaseSha(null);
            setConflictMsg(null);
            if (charter) setDraftContent(charter.content);
          }}
          onSaveCharter={() => void handleSaveCharter()}
        />
      ) : (
        <div className="sd-table-scroll">
          <table className="sd-data-table">
            <thead>
              <tr>
                <th scope="col">Employee</th>
                <th scope="col">Status</th>
                <th scope="col">Bindings</th>
                <th scope="col">Observed Tokens</th>
                <th scope="col">Token Share</th>
                <th scope="col" data-align="right">
                  Observed Spend
                </th>
              </tr>
            </thead>
            <tbody>
              {data.agents.map((ag) => {
                const bindings = data.policyBindings.filter(
                  (b) => b.subject_id === `agent:${ag.agent_id}`,
                );
                const isExpanded = expandedAgentId === ag.agent_id;
                return (
                  <AuthorityMatrixRow
                    key={ag.agent_id}
                    agent={ag}
                    allAgents={data.agents}
                    bindings={bindings}
                    usageRecords={data.usageRecords}
                    totalTokensAll={totalTokensAll}
                    activePauses={activePauses}
                    isExpanded={isExpanded}
                    onToggleExpand={() => setExpandedAgentId(isExpanded ? null : ag.agent_id)}
                    onOpenEmployeeDesk={openEmployeeDesk}
                  />
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
