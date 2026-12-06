import { Fragment, useMemo, useState } from "react";
import { EmptyResult, Progress } from "@openboa/yogurt";
import { useCompany } from "../state/companyStore";
import {
  agentDisplayName,
  agentRoleLabel,
  findOperatingCashAccount,
  formatCompactTokens,
  formatMinorAmount,
  formatNsDateTime,
  humanActorName,
  normalizeAgentId,
  resolveAgentModelProfile,
  splitMinorAmount,
} from "../state/format";
import { ComparisonBar } from "../ui/MiniBar";
import { AgentGlyph } from "../ui/AgentGlyph";
import { deriveAvatarStateForAgent } from "../state/graph";
import { RollingNumber } from "../ui/RollingNumber";
import { StatusDot } from "../ui/StatusDot";

function HeroAmount({
  minor,
  currency = "USD",
  exponent = 6,
}: {
  minor: number;
  currency?: string;
  exponent?: number;
}) {
  const parts = splitMinorAmount(minor, currency, exponent);
  return (
    <div className="sd-hero-amount">
      <span className="sd-amount-currency">{parts.currency}</span>
      <RollingNumber value={`${parts.whole}${parts.decimals}`} splitDecimals />
    </div>
  );
}

function UsageSparkline({ points }: { points: readonly number[] }) {
  if (points.length === 0) return null;
  const max = Math.max(1, ...points);
  if (points.length === 1) {
    return (
      <svg className="sd-sparkline-svg" viewBox="0 0 160 28" aria-hidden="true">
        <line
          x1="0"
          y1="22"
          x2="160"
          y2="22"
          stroke="var(--yg-border-subtle)"
          strokeWidth="1"
          strokeDasharray="3 3"
        />
        <circle cx="80" cy="14" r="3" fill="var(--yg-brand-ink)" />
      </svg>
    );
  }
  const coords = points.map((v, i) => {
    const x = (i / (points.length - 1)) * 156 + 2;
    const y = 24 - (v / max) * 20;
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });
  const last = coords[coords.length - 1].split(",");
  return (
    <svg className="sd-sparkline-svg" viewBox="0 0 160 28" aria-hidden="true">
      <polyline
        fill="none"
        stroke="var(--yg-brand-ink)"
        strokeWidth="1.5"
        strokeLinejoin="round"
        strokeLinecap="round"
        points={coords.join(" ")}
      />
      <circle cx={last[0]} cy={last[1]} r="2.5" fill="var(--yg-brand-ink)" />
    </svg>
  );
}

export function FinanceWorkspace() {
  const { data, openEmployeeDesk, openShiftTrace } = useCompany();

  const currencies = useMemo(() => {
    const set = new Set<string>();
    for (const a of data.accounts) set.add(a.currency);
    for (const c of Object.keys(data.incomeStatement?.by_currency ?? {})) set.add(c);
    return Array.from(set).sort();
  }, [data.accounts, data.incomeStatement]);

  const [selectedCurrency, setSelectedCurrency] = useState<string>("ALL");
  const [expandedTxId, setExpandedTxId] = useState<string | null>(null);
  const sparklinePoints = useMemo(
    () =>
      [...data.usageRecords]
        .sort((a, b) => (a.recorded_at_ns ?? 0) - (b.recorded_at_ns ?? 0))
        .slice(-16)
        .map((r) => r.input_tokens + r.output_tokens),
    [data.usageRecords],
  );
  const activeCurrency =
    currencies.length > 1 && selectedCurrency !== "ALL"
      ? selectedCurrency
      : currencies[0] ?? "USD";

  const operatingCash = useMemo(() => {
    const cashAcct = findOperatingCashAccount(data.accounts, activeCurrency);
    if (!cashAcct) return null;
    return {
      minor: cashAcct.posted_debit_minor - cashAcct.posted_credit_minor,
      currency: cashAcct.currency,
      exponent: cashAcct.minor_exponent,
      code: cashAcct.code,
    };
  }, [data.accounts, activeCurrency]);

  const primaryPnl = useMemo(() => {
    const map = data.incomeStatement?.by_currency ?? {};
    const vals = map[activeCurrency] ?? Object.values(map)[0];
    if (!vals) return null;
    if (vals.revenue_minor === 0 && vals.expense_minor === 0 && vals.net_income_minor === 0) {
      return null;
    }
    return { currency: map[activeCurrency] ? activeCurrency : Object.keys(map)[0], ...vals };
  }, [data.incomeStatement, activeCurrency]);

  const apiUsageRecords = data.usageRecords.filter((u) => u.billing_mode === "api_usage");
  const subUsageRecords = data.usageRecords.filter((u) => u.billing_mode === "subscription");
  const totalApiCostMinor =
    data.usageSummary?.total_api_cost_minor ??
    apiUsageRecords.reduce((acc, r) => acc + (r.cost_minor ?? 0), 0);
  const totalInput =
    data.usageSummary?.total_input_tokens ??
    data.usageRecords.reduce((acc, r) => acc + r.input_tokens, 0);
  const totalOutput =
    data.usageSummary?.total_output_tokens ??
    data.usageRecords.reduce((acc, r) => acc + r.output_tokens, 0);
  const totalTokens = totalInput + totalOutput;
  const totalRequests =
    data.usageSummary?.total_request_count ??
    data.usageRecords.reduce((acc, r) => acc + (r.request_count ?? 1), 0);
  const totalCachedTokens =
    data.usageSummary?.total_cached_tokens ??
    data.usageRecords.reduce((acc, r) => acc + (r.cached_tokens ?? 0), 0);
  const cacheHitPct = Math.round(
    (data.usageSummary?.cache_hit_ratio ??
      (totalInput > 0 ? totalCachedTokens / totalInput : 0)) * 100,
  );
  const maxPeakContext =
    data.usageSummary?.max_peak_context_tokens ??
    data.usageRecords.reduce((mx, r) => Math.max(mx, r.peak_context_tokens ?? 0), 0);
  const subTotalTokens = subUsageRecords.reduce(
    (acc, r) => acc + r.input_tokens + r.output_tokens,
    0,
  );

  const burn24hMinor = useMemo(() => {
    const cutoffNs = (Date.now() - 24 * 60 * 60 * 1000) * 1_000_000;
    return apiUsageRecords
      .filter((r) => (r.recorded_at_ns ?? 0) >= cutoffNs)
      .reduce((sum, r) => sum + (r.cost_minor ?? 0), 0);
  }, [apiUsageRecords]);

  const modelBreakdown = useMemo(() => {
    const map = new Map<
      string,
      {
        key: string;
        provider: string;
        model: string;
        billingMode: "api_usage" | "subscription" | "mixed";
        tokens: number;
        input: number;
        cached: number;
        turns: number;
        apiMinor: number;
        agentIds: Set<string>;
      }
    >();
    for (const r of data.usageRecords) {
      const key = `${r.provider}/${r.model}`;
      const cur = map.get(key) ?? {
        key,
        provider: r.provider,
        model: r.model,
        billingMode: r.billing_mode,
        tokens: 0,
        input: 0,
        cached: 0,
        turns: 0,
        apiMinor: 0,
        agentIds: new Set<string>(),
      };
      if (cur.billingMode !== r.billing_mode) cur.billingMode = "mixed";
      cur.tokens += r.input_tokens + r.output_tokens;
      cur.input += r.input_tokens;
      cur.cached += r.cached_tokens ?? 0;
      cur.turns += r.request_count ?? 1;
      if (r.billing_mode === "api_usage") cur.apiMinor += r.cost_minor ?? 0;
      const aid = normalizeAgentId(r.agent_id);
      if (aid) cur.agentIds.add(aid);
      map.set(key, cur);
    }
    return Array.from(map.values())
      .map((m) => ({
        ...m,
        cacheHitPct: m.input > 0 ? Math.round((m.cached / m.input) * 100) : 0,
        agents: Array.from(m.agentIds),
      }))
      .sort((a, b) => b.apiMinor - a.apiMinor || b.tokens - a.tokens);
  }, [data.usageRecords]);

  const spendByEmployee = useMemo(() => {
    const serverRows = data.usageSummary?.by_agent;
    const baseRows =
      serverRows && serverRows.length > 0
        ? serverRows.map((r) => ({
            agentId: normalizeAgentId(r.agent_id) ?? r.agent_id,
            requests: r.request_count,
            tokens: r.input_tokens + r.output_tokens,
            peakContext: r.max_peak_context_tokens,
            cacheHitPct: Math.round(r.cache_hit_ratio * 100),
            apiMinor: r.api_cost_minor,
          }))
        : (() => {
            const byAgent = new Map<
              string,
              {
                requests: number;
                input: number;
                output: number;
                cached: number;
                peakContext: number;
                apiMinor: number;
              }
            >();
            for (const r of data.usageRecords) {
              const aid = normalizeAgentId(r.agent_id) ?? "unassigned";
              const cur = byAgent.get(aid) ?? {
                requests: 0,
                input: 0,
                output: 0,
                cached: 0,
                peakContext: 0,
                apiMinor: 0,
              };
              cur.requests += r.request_count ?? 1;
              cur.input += r.input_tokens;
              cur.output += r.output_tokens;
              cur.cached += r.cached_tokens ?? 0;
              cur.peakContext = Math.max(cur.peakContext, r.peak_context_tokens ?? 0);
              if (r.billing_mode === "api_usage") cur.apiMinor += r.cost_minor ?? 0;
              byAgent.set(aid, cur);
            }
            return Array.from(byAgent.entries()).map(([agentId, v]) => ({
              agentId,
              requests: v.requests,
              tokens: v.input + v.output,
              peakContext: v.peakContext,
              cacheHitPct: v.input > 0 ? Math.round((v.cached / v.input) * 100) : 0,
              apiMinor: v.apiMinor,
            }));
          })();

    return baseRows
      .map((row) => {
        const agent = data.agents.find((a) => a.agent_id === row.agentId) ?? null;
        const model = resolveAgentModelProfile(agent, data.usageRecords);
        return { ...row, model };
      })
      .sort((a, b) => b.apiMinor - a.apiMinor || b.tokens - a.tokens);
  }, [data.agents, data.usageRecords, data.usageSummary]);

  const totalEmpApiMinor = spendByEmployee.reduce((s, r) => s + r.apiMinor, 0);
  const totalModelApiMinor = modelBreakdown.reduce((s, m) => s + m.apiMinor, 0);

  const visibleTrialRows = useMemo(() => {
    const rows = data.trialBalance?.rows ?? [];
    if (selectedCurrency === "ALL" || currencies.length <= 1) return rows;
    return rows.filter((r) => r.currency === selectedCurrency);
  }, [currencies.length, data.trialBalance, selectedCurrency]);

  const totalsEntries = useMemo(() => {
    const raw = data.trialBalance?.totals_by_currency ?? {};
    return Object.entries(raw).filter(
      ([cur]) => selectedCurrency === "ALL" || currencies.length <= 1 || cur === selectedCurrency,
    );
  }, [currencies.length, data.trialBalance, selectedCurrency]);

  return (
    <div className="sd-stage-inner">
      <div className="sd-page-header">
        <div className="sd-page-header-copy">
          <h1 className="sd-page-headline">Finance</h1>
          <span className="sd-coord-cap">
            {String(modelBreakdown.length).padStart(2, "0")} MODELS ACTIVE ·{" "}
            {subUsageRecords.length > 0
              ? `${apiUsageRecords.length} METERED API · ${subUsageRecords.length} SUBSCRIPTION`
              : `${totalRequests} TURNS RECORDED`}
          </span>
        </div>

        {currencies.length > 1 && (
          <div className="sd-pill-switch">
            {["ALL", ...currencies].map((cur) => (
              <button
                key={cur}
                type="button"
                className="sd-pill-switch-btn"
                data-active={selectedCurrency === cur ? "true" : "false"}
                onClick={() => setSelectedCurrency(cur)}
              >
                {cur === "ALL" ? "All currencies" : cur}
              </button>
            ))}
          </div>
        )}
      </div>

      {/* Dynamic 4-Cell Editorial Hero Verdict Row */}
      <section className="sd-finance-hero" aria-label="Financial summary">
        <div className="sd-finance-hero-cell">
          <span className="sd-kpi-label">Operating Cash</span>
          {operatingCash ? (
            <>
              <HeroAmount
                minor={operatingCash.minor}
                currency={operatingCash.currency}
                exponent={operatingCash.exponent}
              />
              <span className="sd-muted-small sd-mono">{operatingCash.code}</span>
            </>
          ) : (
            <>
              <span className="sd-kpi-val">No cash account</span>
              <span className="sd-muted-small">Create an asset:cash ledger account</span>
            </>
          )}
        </div>

        <div className="sd-finance-hero-cell">
          <span className="sd-kpi-label">Net Income (Posted)</span>
          {primaryPnl ? (
            <>
              <HeroAmount minor={primaryPnl.net_income_minor} currency={primaryPnl.currency} />
              <ComparisonBar
                positiveMinor={primaryPnl.revenue_minor}
                negativeMinor={primaryPnl.expense_minor}
                positiveLabel={`Rev ${formatMinorAmount(primaryPnl.revenue_minor, primaryPnl.currency, 6)}`}
                negativeLabel={`Exp ${formatMinorAmount(primaryPnl.expense_minor, primaryPnl.currency, 6)}`}
              />
            </>
          ) : (
            <>
              <span className="sd-kpi-val">No entries yet</span>
              <span className="sd-muted-small">Awaiting revenue or expense postings</span>
            </>
          )}
        </div>

        <div className="sd-finance-hero-cell">
          <span className="sd-kpi-label">Observed AI Spend (API)</span>
          <HeroAmount minor={totalApiCostMinor} currency="USD" />
          <UsageSparkline points={sparklinePoints} />
          <span className="sd-muted-small sd-tabular">
            {formatCompactTokens(totalTokens)} tok · {totalRequests} turns
            {subUsageRecords.length > 0
              ? ` · +${formatCompactTokens(subTotalTokens)} sub`
              : ` · 24h ${formatMinorAmount(burn24hMinor, "USD", 6)}`}
          </span>
        </div>

        <div className="sd-finance-hero-cell">
          <span className="sd-kpi-label">Cache Efficiency &amp; Peak Context</span>
          <span className="sd-hero-amount sd-tabular">
            <RollingNumber value={`${cacheHitPct}%`} />
          </span>
          <div className="sd-seg-compact" style={{ marginBlock: 2 }}>
            <Progress
              label={`Cache efficiency ${cacheHitPct}%`}
              presentation="segmented"
              segments={12}
              value={cacheHitPct}
              max={100}
            />
          </div>
          <span className="sd-muted-small sd-tabular">
            {formatCompactTokens(totalCachedTokens)} cached · peak{" "}
            {formatCompactTokens(maxPeakContext)} tok
          </span>
        </div>
      </section>

      {/* Observed AI Spend by Employee (Per-Agent Heterogeneous Models + Accurate Spend Share) */}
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
                  <th scope="col" data-align="right">Turns</th>
                  <th scope="col" data-align="right">Tokens</th>
                  <th scope="col">Cache Hit</th>
                  <th scope="col" data-align="right">Observed Spend</th>
                  <th scope="col">Spend Share</th>
                </tr>
              </thead>
              <tbody>
                {spendByEmployee.map((row) => {
                  const agent = data.agents.find((a) => a.agent_id === row.agentId);
                  const isSubOnly = row.model.billingMode === "subscription" && row.apiMinor === 0;
                  const sharePct =
                    !isSubOnly && totalEmpApiMinor > 0
                      ? Math.round((row.apiMinor / totalEmpApiMinor) * 100)
                      : 0;
                  return (
                    <tr
                      key={row.agentId}
                      data-clickable={agent ? "true" : undefined}
                      onClick={() => agent && openEmployeeDesk(agent.agent_id, "authority")}
                    >
                      <td>
                        <div className="sd-agent-identity">
                          {agent && (
                            <AgentGlyph
                              agentId={agent.agent_id}
                              agents={data.agents}
                              state={deriveAvatarStateForAgent(
                                agent.agent_id,
                                data.workItems,
                                data.shifts,
                                data.status?.active_pauses ?? [],
                                data.agents,
                              )}
                              size={26}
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
                            <span className="sd-muted-small sd-mono sd-tabular">
                              {sharePct}%
                            </span>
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

      {/* Spend & Usage by Model (Heterogeneous Provider / Pricing Visibility) */}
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
                  <th scope="col" data-align="right">Turns</th>
                  <th scope="col" data-align="right">Tokens</th>
                  <th scope="col" data-align="right">Cache Hit</th>
                  <th scope="col" data-align="right">Observed Spend</th>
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
                            const ag = data.agents.find((a) => a.agent_id === aid);
                            return (
                              <span key={aid} className="sd-model-agent-pill">
                                {ag && (
                                  <AgentGlyph
                                    agentId={ag.agent_id}
                                    agents={data.agents}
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
                            <span className="sd-muted-small sd-mono sd-tabular">
                              {sharePct}%
                            </span>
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

      {/* Corporate Trial Balance (Code stacked under name + Totals footer row!) */}
      <section>
        <div className="sd-section-head">
          <span className="sd-section-title">Trial balance</span>
          {data.trialBalance && (
            <span className="sd-seal" data-balanced={data.trialBalance.balanced ? "true" : "false"}>
              <StatusDot tone={data.trialBalance.balanced ? "success" : "danger"} />
              <span>
                {data.trialBalance.balanced ? "BALANCED · DR == CR" : "OUT OF BALANCE"}
              </span>
            </span>
          )}
        </div>

        {visibleTrialRows.length === 0 ? (
          <EmptyResult empty="No posted ledger accounts yet." />
        ) : (
          <div className="sd-table-scroll">
            <table className="sd-data-table">
              <thead>
                <tr>
                  <th scope="col">Account</th>
                  <th scope="col">Type</th>
                  <th scope="col" data-align="right">Debit</th>
                  <th scope="col" data-align="right">Credit</th>
                </tr>
              </thead>
              <tbody>
                {visibleTrialRows.map((row) => (
                  <tr key={`${row.code}-${row.currency}`}>
                    <td>
                      <span className="sd-label">{row.name}</span>
                      <span className="sd-acct-subcode">{row.code}</span>
                    </td>
                    <td>
                      <span className="sd-type-tag" data-type={row.account_type}>
                        {row.account_type}
                      </span>
                    </td>
                    <td className="sd-tabular" data-align="right">
                      {formatMinorAmount(row.posted_debit_minor, row.currency, 6)}
                    </td>
                    <td className="sd-tabular" data-align="right">
                      {formatMinorAmount(row.posted_credit_minor, row.currency, 6)}
                    </td>
                  </tr>
                ))}
              </tbody>
              {totalsEntries.length > 0 && (
                <tfoot>
                  {totalsEntries.map(([cur, tot]) => (
                    <tr key={cur}>
                      <td colSpan={2}>Total ({cur})</td>
                      <td className="sd-tabular" data-align="right">
                        {formatMinorAmount(tot.debit, cur, 6)}
                      </td>
                      <td className="sd-tabular" data-align="right">
                        {formatMinorAmount(tot.credit, cur, 6)}
                      </td>
                    </tr>
                  ))}
                </tfoot>
              )}
            </table>
          </div>
        )}
      </section>

      {/* General Ledger Journal History */}
      <section>
        <div className="sd-section-head">
          <span className="sd-section-title">Journal history ({data.transactions.length})</span>
        </div>

        {data.transactions.length === 0 ? (
          <EmptyResult empty="No posted journal entries yet." />
        ) : (
          <div className="sd-table-scroll">
            <table className="sd-data-table">
              <thead>
                <tr>
                  <th scope="col">Posted</th>
                  <th scope="col">Description</th>
                  <th scope="col">Actor</th>
                  <th scope="col" data-align="right">Provenance</th>
                </tr>
              </thead>
              <tbody>
                {data.transactions.slice(0, 25).map((tx) => {
                  const isOpen = expandedTxId === tx.tx_id;
                  return (
                    <Fragment key={tx.tx_id}>
                      <tr
                        data-clickable="true"
                        onClick={() => setExpandedTxId(isOpen ? null : tx.tx_id)}
                      >
                        <td className="sd-tabular">
                          {formatNsDateTime(tx.posted_at_ns ?? tx.created_at_ns)}
                        </td>
                        <td>
                          <span className="sd-label">{tx.description}</span>
                          <span className="sd-acct-subcode">{tx.source_ref}</span>
                        </td>
                        <td>{humanActorName(tx.actor_id, data.agents)}</td>
                        <td data-align="right" onClick={(e) => e.stopPropagation()}>
                          {tx.shift_id ? (
                            <button
                              type="button"
                              className="sd-mini-btn"
                              onClick={() => openShiftTrace(tx.shift_id!)}
                            >
                              Trace
                            </button>
                          ) : (
                            <span className="sd-muted-small">{tx.status}</span>
                          )}
                        </td>
                      </tr>
                      {isOpen && (
                        <tr>
                          <td colSpan={4} style={{ background: "var(--yg-surface)", padding: 14 }}>
                            <dl className="sd-impact-dl">
                              <dt>Transaction ID</dt>
                              <dd className="sd-mono">{tx.tx_id}</dd>
                              <dt>Source ref</dt>
                              <dd className="sd-mono">{tx.source_ref || "—"}</dd>
                              {tx.idempotency_key && (
                                <>
                                  <dt>Idempotency key</dt>
                                  <dd className="sd-mono">{tx.idempotency_key}</dd>
                                </>
                              )}
                              {tx.outbox_id && (
                                <>
                                  <dt>Outbox ID</dt>
                                  <dd className="sd-mono">{tx.outbox_id}</dd>
                                </>
                              )}
                            </dl>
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
      </section>
    </div>
  );
}
