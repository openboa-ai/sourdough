import { Fragment, useEffect, useMemo, useState } from "react";
import { Button, EmptyResult, Progress, Status, Tabs } from "@openboa/yogurt";
import { AgentAvatar, extractMarkdownToc, MarkdownView } from "@openboa/yogurt/agent-kit";
import type { RepoFileContent } from "../../api/types";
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

export function CharterAuthorityFullscreen({ initialAgentId }: { initialAgentId?: string }) {
  const { client, data, openDirectCeo, openEmployeeDesk } = useCompany();
  const [tab, setTab] = useState<"charter" | "matrix">(initialAgentId ? "matrix" : "charter");
  const [charter, setCharter] = useState<RepoFileContent | null>(null);
  const [charterRaw, setCharterRaw] = useState(false);
  const [expandedAgentId, setExpandedAgentId] = useState<string | null>(initialAgentId ?? null);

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

  const activeAgents = useMemo(() => activeAgentsOnly(data.agents), [data.agents]);
  const toc = useMemo(
    () => (charter && !charterRaw ? extractMarkdownToc(charter.content) : []),
    [charter, charterRaw],
  );

  const totalTokensAll = useMemo(
    () => data.usageRecords.reduce((sum, u) => sum + u.input_tokens + u.output_tokens, 0),
    [data.usageRecords],
  );

  return (
    <div className="sd-stage-inner">
      <div className="sd-section-head">
        <Tabs
          label="Charter and authority views"
          presentation="pill"
          value={tab}
          onValueChange={(next) => setTab(next as "charter" | "matrix")}
          items={[
            { id: "charter", label: "Company Charter" },
            { id: "matrix", label: "Authority Matrix", count: activeAgents.length },
          ]}
        />
        <div className="sd-section-actions">
          {tab === "charter" && charter && (
            <Button size="compact" emphasis="soft" onClick={() => setCharterRaw((v) => !v)}>
              {charterRaw ? "Rendered" : "Raw"}
            </Button>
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
        charter ? (
          charterRaw ? (
            <pre className="sd-code-pre">{charter.content}</pre>
          ) : (
            <div className="sd-repo-doc-grid" data-toc={toc.length > 1 ? "true" : "false"}>
              <MarkdownView content={charter.content} />
              {toc.length > 1 && (
                <nav className="sd-doc-toc" aria-label="Charter outline">
                  <span className="sd-doc-toc-title">On this page</span>
                  {toc.map((h) => (
                    <a
                      key={h.id}
                      href={`#${h.id}`}
                      className="sd-doc-toc-link"
                      data-level={h.level}
                    >
                      {h.text}
                    </a>
                  ))}
                </nav>
              )}
            </div>
          )
        ) : (
          <EmptyResult empty="CHARTER.md has not been published yet." />
        )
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
                <th scope="col" data-align="right">Observed Spend</th>
              </tr>
            </thead>
            <tbody>
              {data.agents.map((ag) => {
                const bindings = data.policyBindings.filter(
                  (b) => b.subject_id === `agent:${ag.agent_id}`,
                );
                const mine = data.usageRecords.filter(
                  (u) => normalizeAgentId(u.agent_id) === ag.agent_id,
                );
                const tokens = mine.reduce((s, u) => s + u.input_tokens + u.output_tokens, 0);
                const spendMinor = mine.reduce(
                  (s, u) => s + (u.billing_mode === "api_usage" ? u.cost_minor ?? 0 : 0),
                  0,
                );
                const pct = totalTokensAll > 0 ? Math.round((tokens / totalTokensAll) * 100) : 0;
                const isExpanded = expandedAgentId === ag.agent_id;
                const paused = (data.status?.active_pauses ?? []).includes(`agent:${ag.agent_id}`);

                return (
                  <Fragment key={ag.agent_id}>
                    <tr
                      data-clickable="true"
                      onClick={() =>
                        setExpandedAgentId(isExpanded ? null : ag.agent_id)
                      }
                    >
                      <td>
                        <div className="sd-agent-identity">
                          <AgentAvatar
                            {...avatarPropsForAgent(ag.agent_id, data.agents)}
                            size={26}
                            label=""
                          />
                          <div className="sd-agent-title-block">
                            <span className="sd-label">{agentDisplayName(ag)}</span>
                            <span className="sd-muted-small">{agentRoleLabel(ag)}</span>
                          </div>
                        </div>
                      </td>
                      <td>
                        <Status tone={ag.status === "retired" || paused ? "neutral" : "success"}>
                          {ag.status === "retired" ? "Retired" : paused ? "Paused" : "Active"}
                        </Status>
                      </td>
                      <td className="sd-tabular">{bindings.length} policy binding(s)</td>
                      <td className="sd-tabular">{formatCompactTokens(tokens)}</td>
                      <td>
                        <Progress label={`${agentDisplayName(ag)} token share`} value={pct} max={100} />
                      </td>
                      <td className="sd-tabular" data-align="right">
                        {formatMinorAmount(spendMinor, "USD", 6)}
                      </td>
                    </tr>
                    {isExpanded && (
                      <tr key={`${ag.agent_id}-details`}>
                        <td colSpan={6} style={{ background: "var(--yg-z-recessed)", padding: 14 }}>
                          <div className="sd-section-head">
                            <span className="sd-section-title">
                              Effective policy statements for {agentDisplayName(ag)}
                            </span>
                            <Button
                              size="compact"
                              emphasis="soft"
                              onClick={() => openEmployeeDesk(ag.agent_id, "authority")}
                            >
                              Open Employee Desk
                            </Button>
                          </div>
                          {bindings.length === 0 ? (
                            <span className="sd-muted-small">
                              No explicit policy bindings attached.
                            </span>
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
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
