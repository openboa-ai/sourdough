import { EmptyResult, Progress } from "@openboa/yogurt";
import type { AgentItem, ShiftItem, WorkItem } from "../../api/types";
import {
  type AgentModelProfile,
  agentDisplayName,
  agentRoleLabel,
  formatCompactTokens,
  formatMinorAmount,
} from "../../state/format";
import { deriveAvatarStateForAgent } from "../../state/graph";
import { AgentGlyph } from "../../ui/AgentGlyph";

export interface EmployeeSpendRow {
  agentId: string;
  requests: number;
  tokens: number;
  peakContext: number;
  cacheHitPct: number;
  apiMinor: number;
  model: AgentModelProfile;
}

export interface ModelBreakdownRow {
  key: string;
  provider: string;
  model: string;
  billingMode: "api_usage" | "subscription" | "mixed";
  tokens: number;
  turns: number;
  apiMinor: number;
  cacheHitPct: number;
  agents: string[];
}

export interface AiUnitEconomicsProps {
  spendByEmployee: EmployeeSpendRow[];
  modelBreakdown: ModelBreakdownRow[];
  totalTokens: number;
  totalEmpApiMinor: number;
  totalModelApiMinor: number;
  agents: AgentItem[];
  workItems: WorkItem[];
  shifts: ShiftItem[];
  activePauses: string[];
  onOpenEmployeeDesk: (
    agentId: string,
    tab?: "overview" | "cycles" | "files" | "authority" | "direct",
  ) => void;
}

export function AiUnitEconomics({
  spendByEmployee,
  modelBreakdown,
  totalTokens,
  totalEmpApiMinor,
  totalModelApiMinor,
  agents,
  workItems,
  shifts,
  activePauses,
  onOpenEmployeeDesk,
}: AiUnitEconomicsProps) {
  return (
    <>
      <section>
        <div className="sd-section-head">
          <span className="sd-section-title">Observed AI spend by employee</span>
          <span className="sd-coord-cap">
            {modelBreakdown.length > 0
              ? `${modelBreakdown.length} DISTINCT MODEL${modelBreakdown.length === 1 ? "" : "S"} · ${formatCompactTokens(totalTokens).toUpperCase()} TOK`
              : `${formatCompactTokens(totalTokens).toUpperCase()} TOK`}
          </span>
        </div>

        {spendByEmployee.length === 0 ? (
          <EmptyResult empty="No observed LLM usage telemetry recorded yet." />
        ) : (
          <div className="sd-table-scroll">
            <table className="sd-data-table">
              <thead>
                <tr>
                  <th scope="col">Employee</th>
                  <th scope="col">Model</th>
                  <th scope="col" data-align="right">
                    Turns
                  </th>
                  <th scope="col" data-align="right">
                    Tokens
                  </th>
                  <th scope="col">Cache Hit</th>
                  <th scope="col" data-align="right">
                    Observed Spend
                  </th>
                  <th scope="col">Spend Share</th>
                </tr>
              </thead>
              <tbody>
                {spendByEmployee.map((row) => {
                  const agent = agents.find((a) => a.agent_id === row.agentId);
                  const isSubOnly = row.model.billingMode === "subscription" && row.apiMinor === 0;
                  const sharePct =
                    !isSubOnly && totalEmpApiMinor > 0
                      ? Math.round((row.apiMinor / totalEmpApiMinor) * 100)
                      : 0;
                  return (
                    <tr
                      key={row.agentId}
                      data-clickable={agent ? "true" : undefined}
                      onClick={() => agent && onOpenEmployeeDesk(agent.agent_id, "authority")}
                    >
                      <td>
                        <div className="sd-agent-identity">
                          {agent && (
                            <AgentGlyph
                              agentId={agent.agent_id}
                              agents={agents}
                              state={deriveAvatarStateForAgent(
                                agent.agent_id,
                                workItems,
                                shifts,
                                activePauses,
                                agents,
                              )}
                              size={24}
                              showOrbit={false}
                            />
                          )}
                          <div className="sd-agent-title-block">
                            <span className="sd-label">
                              {agent ? agentDisplayName(agent) : row.agentId}
                            </span>
                            {agent && (
                              <span className="sd-muted-small">{agentRoleLabel(agent)}</span>
                            )}
                          </div>
                        </div>
                      </td>
                      <td>
                        <div className="sd-model-cell">
                          <span className="sd-mono sd-model-name">
                            {row.model.displayLabel}
                            {row.model.extraModelCount > 0 ? ` +${row.model.extraModelCount}` : ""}
                          </span>
                          <span className="sd-muted-small sd-mono">
                            {row.model.provider}
                            {row.model.billingMode === "subscription" ? " · sub" : " · api"}
                          </span>
                        </div>
                      </td>
                      <td className="sd-tabular" data-align="right">
                        {row.requests}
                      </td>
                      <td className="sd-tabular" data-align="right">
                        {row.tokens.toLocaleString()}
                      </td>
                      <td>
                        <div className="sd-seg-inline sd-seg-compact">
                          <div className="sd-seg-inline-bar">
                            <Progress
                              label={`Cache hit ${row.cacheHitPct}%`}
                              presentation="segmented"
                              segments={10}
                              value={row.cacheHitPct}
                              max={100}
                            />
                          </div>
                          <span className="sd-muted-small sd-mono sd-tabular">
                            {row.cacheHitPct}%
                          </span>
                        </div>
                      </td>
                      <td className="sd-tabular" data-align="right">
                        {isSubOnly ? (
                          <span className="sd-runtime-chip">SUBSCRIPTION</span>
                        ) : (
                          formatMinorAmount(row.apiMinor, "USD", 6)
                        )}
                      </td>
                      <td>
                        {isSubOnly ? (
                          <span className="sd-muted-small sd-mono">—</span>
                        ) : (
                          <div className="sd-seg-inline sd-seg-compact">
                            <div className="sd-seg-inline-bar">
                              <Progress
                                label={`Spend share ${sharePct}%`}
                                presentation="segmented"
                                segments={10}
                                value={sharePct}
                                max={100}
                              />
                            </div>
                            <span className="sd-muted-small sd-mono sd-tabular">{sharePct}%</span>
                          </div>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {modelBreakdown.length > 0 && (
        <section>
          <div className="sd-section-head">
            <span className="sd-section-title">Spend &amp; usage by model</span>
            <span className="sd-coord-cap">HETEROGENEOUS FLEET BREAKDOWN</span>
          </div>
          <div className="sd-table-scroll">
            <table className="sd-data-table">
              <thead>
                <tr>
                  <th scope="col">Model</th>
                  <th scope="col">Billing</th>
                  <th scope="col">Employees</th>
                  <th scope="col" data-align="right">
                    Turns
                  </th>
                  <th scope="col" data-align="right">
                    Tokens
                  </th>
                  <th scope="col" data-align="right">
                    Cache Hit
                  </th>
                  <th scope="col" data-align="right">
                    Observed Spend
                  </th>
                  <th scope="col">Spend Share</th>
                </tr>
              </thead>
              <tbody>
                {modelBreakdown.map((m) => {
                  const isSub = m.billingMode === "subscription" && m.apiMinor === 0;
                  const sharePct =
                    !isSub && totalModelApiMinor > 0
                      ? Math.round((m.apiMinor / totalModelApiMinor) * 100)
                      : 0;
                  return (
                    <tr key={m.key}>
                      <td>
                        <div className="sd-model-cell">
                          <span className="sd-mono sd-model-name">{m.model}</span>
                          <span className="sd-muted-small sd-mono">{m.provider}</span>
                        </div>
                      </td>
                      <td>
                        <span className="sd-runtime-chip">
                          {m.billingMode === "subscription"
                            ? "SUBSCRIPTION"
                            : m.billingMode === "mixed"
                              ? "MIXED"
                              : "METERED API"}
                        </span>
                      </td>
                      <td>
                        <div className="sd-model-agents">
                          {m.agents.map((aid) => {
                            const ag = agents.find((a) => a.agent_id === aid);
                            return (
                              <span key={aid} className="sd-model-agent-pill">
                                {ag && (
                                  <AgentGlyph
                                    agentId={ag.agent_id}
                                    agents={agents}
                                    state="ready"
                                    size={18}
                                    showOrbit={false}
                                  />
                                )}
                                <span>{ag ? agentDisplayName(ag) : aid}</span>
                              </span>
                            );
                          })}
                        </div>
                      </td>
                      <td className="sd-tabular" data-align="right">
                        {m.turns}
                      </td>
                      <td className="sd-tabular" data-align="right">
                        {m.tokens.toLocaleString()}
                      </td>
                      <td className="sd-tabular sd-mono" data-align="right">
                        {m.cacheHitPct}%
                      </td>
                      <td className="sd-tabular" data-align="right">
                        {isSub ? (
                          <span className="sd-muted-small sd-mono">Included</span>
                        ) : (
                          formatMinorAmount(m.apiMinor, "USD", 6)
                        )}
                      </td>
                      <td>
                        {isSub ? (
                          <span className="sd-muted-small sd-mono">—</span>
                        ) : (
                          <div className="sd-seg-inline sd-seg-compact">
                            <div className="sd-seg-inline-bar">
                              <Progress
                                label={`Model spend share ${sharePct}%`}
                                presentation="segmented"
                                segments={10}
                                value={sharePct}
                                max={100}
                              />
                            </div>
                            <span className="sd-muted-small sd-mono sd-tabular">{sharePct}%</span>
                          </div>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </section>
      )}
    </>
  );
}
