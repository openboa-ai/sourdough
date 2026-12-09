import { SegmentedControl } from "@openboa/yogurt";
import { useMemo, useState } from "react";
import { useCompany } from "../../state/companyStore";
import {
  findOperatingCashAccount,
  normalizeAgentId,
  resolveAgentModelProfile,
} from "../../state/format";
import { AiUnitEconomics, type ModelBreakdownRow } from "./AiUnitEconomics";
import { BudgetGuardrailsCard } from "./BudgetGuardrailsCard";
import { CorporateLedger } from "./CorporateLedger";
import { FinanceHeroRow } from "./FinanceHeroRow";

interface ExecutionProfileSummary {
  provider?: string;
  model?: string;
  billing_mode?: string;
}

function parseSingleProfile(val: unknown): ExecutionProfileSummary | null {
  if (typeof val !== "object" || val === null || Array.isArray(val)) return null;
  const entry: ExecutionProfileSummary = {};
  if ("provider" in val && typeof val.provider === "string") entry.provider = val.provider;
  if ("model" in val && typeof val.model === "string") entry.model = val.model;
  if ("billing_mode" in val && typeof val.billing_mode === "string") {
    entry.billing_mode = val.billing_mode;
  }
  return entry;
}

function parseExecutionProfiles(raw: unknown): Record<string, ExecutionProfileSummary> | null {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) return null;
  const out: Record<string, ExecutionProfileSummary> = {};
  for (const [key, val] of Object.entries(raw)) {
    const parsed = parseSingleProfile(val);
    if (parsed) out[key] = parsed;
  }
  return out;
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
      : (currencies[0] ?? "USD");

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
    const activeVals = map[activeCurrency];
    const firstEntry = Object.entries(map)[0];
    const currency = activeVals ? activeCurrency : firstEntry?.[0];
    const vals = activeVals ?? firstEntry?.[1];
    if (!vals || !currency) return null;
    if (vals.revenue_minor === 0 && vals.expense_minor === 0 && vals.net_income_minor === 0) {
      return null;
    }
    return { currency, ...vals };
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
    (data.usageSummary?.cache_hit_ratio ?? (totalInput > 0 ? totalCachedTokens / totalInput : 0)) *
      100,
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

  const modelBreakdown = useMemo<ModelBreakdownRow[]>(() => {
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
        key: m.key,
        provider: m.provider,
        model: m.model,
        billingMode: m.billingMode,
        tokens: m.tokens,
        turns: m.turns,
        apiMinor: m.apiMinor,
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

    const configuredProfiles = parseExecutionProfiles(
      data.configSnapshot?.config?.execution_profiles,
    );
    return baseRows
      .map((row) => {
        const agent = data.agents.find((a) => a.agent_id === row.agentId) ?? null;
        const model = resolveAgentModelProfile(agent, data.usageRecords, configuredProfiles);
        return { ...row, model };
      })
      .sort((a, b) => b.apiMinor - a.apiMinor || b.tokens - a.tokens);
  }, [data.agents, data.configSnapshot, data.usageRecords, data.usageSummary]);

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
          <SegmentedControl
            label="Filter ledger by currency"
            size="compact"
            value={selectedCurrency}
            onValueChange={setSelectedCurrency}
            options={["ALL", ...currencies].map((cur) => ({
              id: cur,
              label: cur === "ALL" ? "All currencies" : cur,
            }))}
          />
        )}
      </div>

      <FinanceHeroRow
        operatingCash={operatingCash}
        primaryPnl={primaryPnl}
        totalApiCostMinor={totalApiCostMinor}
        sparklinePoints={sparklinePoints}
        totalTokens={totalTokens}
        totalRequests={totalRequests}
        subUsageCount={subUsageRecords.length}
        subTotalTokens={subTotalTokens}
        burn24hMinor={burn24hMinor}
        cacheHitPct={cacheHitPct}
        totalCachedTokens={totalCachedTokens}
        maxPeakContext={maxPeakContext}
      />

      <BudgetGuardrailsCard budgetStatus={data.overview?.budget_status} />

      <AiUnitEconomics
        spendByEmployee={spendByEmployee}
        modelBreakdown={modelBreakdown}
        totalTokens={totalTokens}
        totalEmpApiMinor={totalEmpApiMinor}
        totalModelApiMinor={totalModelApiMinor}
        agents={data.agents}
        workItems={data.workItems}
        shifts={data.shifts}
        activePauses={data.status?.active_pauses ?? []}
        onOpenEmployeeDesk={openEmployeeDesk}
      />

      <CorporateLedger
        trialBalance={data.trialBalance}
        visibleTrialRows={visibleTrialRows}
        totalsEntries={totalsEntries}
        transactions={data.transactions}
        agents={data.agents}
        onOpenShiftTrace={openShiftTrace}
      />
    </div>
  );
}
