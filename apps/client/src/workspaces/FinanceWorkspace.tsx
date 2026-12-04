import { useMemo, useState } from "react";
import {
  Badge,
  Button,
  DataTable,
  EmptyResult,
  Heading,
  Inline,
  Notice,
  SegmentedControl,
  Stack,
  Status,
  Text,
  type DataColumn,
  type DataRow,
} from "@openboa/yogurt";
import { useCompany } from "../state/companyStore";
import {
  formatMinorAmount,
  formatNsDateTime,
  formatTokenCount,
  humanActorName,
  splitMinorAmount,
} from "../state/format";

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
      <span>{parts.whole}</span>
      <span className="sd-amount-dec">{parts.decimals}</span>
    </div>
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
  const activeCurrency =
    currencies.length > 1 && selectedCurrency !== "ALL" ? selectedCurrency : currencies[0] ?? "USD";

  const operatingCash = useMemo(() => {
    const cashAcct =
      data.accounts.find(
        (a) => a.code.startsWith("asset:cash") && a.currency === activeCurrency,
      ) ?? data.accounts.find((a) => a.code.startsWith("asset:cash"));
    if (!cashAcct) return null;
    return {
      minor: cashAcct.posted_debit_minor - cashAcct.posted_credit_minor,
      currency: cashAcct.currency,
      exponent: cashAcct.minor_exponent,
      name: cashAcct.name,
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
  const totalTokens =
    (data.usageSummary?.total_input_tokens ?? 0) + (data.usageSummary?.total_output_tokens ?? 0);
  const totalRequests =
    data.usageSummary?.total_request_count ??
    data.usageRecords.reduce((acc, r) => acc + (r.request_count ?? 1), 0);
  const totalCachedTokens =
    data.usageSummary?.total_cached_tokens ??
    data.usageRecords.reduce((acc, r) => acc + (r.cached_tokens ?? 0), 0);
  const cacheHitPct = Math.round(
    (data.usageSummary?.cache_hit_ratio ??
      ((data.usageSummary?.total_input_tokens ?? 0) > 0
        ? totalCachedTokens / (data.usageSummary?.total_input_tokens ?? 1)
        : 0)) * 100,
  );
  const maxPeakContext =
    data.usageSummary?.max_peak_context_tokens ??
    data.usageRecords.reduce((mx, r) => Math.max(mx, r.peak_context_tokens ?? 0), 0);
  const subTotalTokens = subUsageRecords.reduce(
    (acc, r) => acc + r.input_tokens + r.output_tokens,
    0,
  );

  // Observed 24h burn-rate & per-employee AI spend telemetry (REQ-FIN-04 compliant: post-hoc only)
  const burn24hMinor = useMemo(() => {
    const cutoffNs = (Date.now() - 24 * 60 * 60 * 1000) * 1_000_000;
    return apiUsageRecords
      .filter((r) => (r.recorded_at_ns ?? 0) >= cutoffNs)
      .reduce((sum, r) => sum + (r.cost_minor ?? 0), 0);
  }, [apiUsageRecords]);

  const spendByEmployee = useMemo(() => {
    const serverRows = data.usageSummary?.by_agent;
    if (serverRows && serverRows.length > 0) {
      return [...serverRows]
        .map((r) => ({
          agentId: r.agent_id,
          requests: r.request_count,
          input: r.input_tokens,
          output: r.output_tokens,
          cached: r.cached_tokens,
          peakContext: r.max_peak_context_tokens,
          cacheHitPct: Math.round(r.cache_hit_ratio * 100),
          apiMinor: r.api_cost_minor,
        }))
        .sort((a, b) => b.apiMinor - a.apiMinor || b.input + b.output - (a.input + a.output));
    }
    const byAgent = new Map<
      string,
      {
        agentId: string;
        requests: number;
        input: number;
        output: number;
        cached: number;
        peakContext: number;
        cacheHitPct: number;
        apiMinor: number;
      }
    >();
    for (const rec of data.usageRecords) {
      const aid = rec.agent_id || "unknown";
      const cur = byAgent.get(aid) ?? {
        agentId: aid,
        requests: 0,
        input: 0,
        output: 0,
        cached: 0,
        peakContext: 0,
        cacheHitPct: 0,
        apiMinor: 0,
      };
      cur.requests += rec.request_count ?? 1;
      cur.input += rec.input_tokens;
      cur.output += rec.output_tokens;
      cur.cached += rec.cached_tokens ?? 0;
      cur.peakContext = Math.max(cur.peakContext, rec.peak_context_tokens ?? 0);
      cur.cacheHitPct = cur.input > 0 ? Math.round((cur.cached / cur.input) * 100) : 0;
      if (rec.billing_mode === "api_usage") {
        cur.apiMinor += rec.cost_minor ?? 0;
      }
      byAgent.set(aid, cur);
    }
    return Array.from(byAgent.values()).sort(
      (a, b) => b.apiMinor - a.apiMinor || b.input + b.output - (a.input + a.output),
    );
  }, [data.usageSummary, data.usageRecords]);

  const visibleTbRows = useMemo(() => {
    const all = data.trialBalance?.rows ?? [];
    if (currencies.length <= 1 || selectedCurrency === "ALL") return all;
    return all.filter((r) => r.currency === selectedCurrency);
  }, [data.trialBalance, currencies.length, selectedCurrency]);

  const tbColumns: DataColumn[] = [
    { id: "name", label: "Account" },
    { id: "code", label: "Code" },
    { id: "type", label: "Type" },
    { id: "debit", label: "Debit", numeric: true },
    { id: "credit", label: "Credit", numeric: true },
  ];

  const tbRows: DataRow[] = visibleTbRows.map((r) => {
    const dParts = splitMinorAmount(r.posted_debit_minor, r.currency, 6);
    const cParts = splitMinorAmount(r.posted_credit_minor, r.currency, 6);
    return {
      id: `${r.code}:${r.currency}`,
      cells: {
        name: r.name,
        code: <Text variant="help">{r.code}</Text>,
        type: (
          <Badge tone="neutral" dot={false}>
            {r.account_type}
          </Badge>
        ),
        debit: (
          <span className="sd-num-cell">
            {dParts.currency} {dParts.whole}
            <span className="sd-amount-dec">{dParts.decimals}</span>
          </span>
        ),
        credit: (
          <span className="sd-num-cell">
            {cParts.currency} {cParts.whole}
            <span className="sd-amount-dec">{cParts.decimals}</span>
          </span>
        ),
      },
    };
  });

  const spendColumns: DataColumn[] = [
    { id: "employee", label: "Employee" },
    { id: "requests", label: "LLM Turns", numeric: true },
    { id: "tokens", label: "Tokens", numeric: true },
    { id: "cache", label: "Cache Hit", numeric: true },
    { id: "peak", label: "Peak Context", numeric: true },
    { id: "spend", label: "Observed API Spend", numeric: true },
    { id: "share", label: "Token Share", numeric: true },
  ];

  const spendRows: DataRow[] = spendByEmployee.map((row) => {
    const parts = splitMinorAmount(row.apiMinor, "USD", 6);
    const rowTokens = row.input + row.output;
    const pct = totalTokens > 0 ? Math.round((rowTokens / totalTokens) * 100) : 0;
    return {
      id: row.agentId,
      cells: {
        employee: (
          <Button
            size="compact"
            emphasis="quiet"
            onClick={() => openEmployeeDesk(row.agentId)}
          >
            {humanActorName(row.agentId, data.agents)}
          </Button>
        ),
        requests: <span className="sd-num-cell">{row.requests}</span>,
        tokens: <span className="sd-num-cell">{formatTokenCount(rowTokens)}</span>,
        cache: <span className="sd-num-cell">{row.cacheHitPct}%</span>,
        peak: <span className="sd-num-cell">{formatTokenCount(row.peakContext)}</span>,
        spend: (
          <span className="sd-num-cell">
            {parts.currency} {parts.whole}
            <span className="sd-amount-dec">{parts.decimals}</span>
          </span>
        ),
        share: <span className="sd-num-cell">{pct}%</span>,
      },
    };
  });

  const txColumns: DataColumn[] = [
    { id: "time", label: "Posted" },
    { id: "description", label: "Description" },
    { id: "amount", label: "Amount", numeric: true },
    { id: "actor", label: "Recorded By" },
    { id: "provenance", label: "Source" },
    { id: "status", label: "Status" },
  ];

  const txRows: DataRow[] = data.transactions.map((t) => {
    const amtParts = splitMinorAmount(t.amount_minor ?? 0, t.currency ?? "USD", 6);
    return {
      id: t.tx_id,
      cells: {
        time: (
          <span className="sd-tabular">{formatNsDateTime(t.posted_at_ns ?? t.created_at_ns)}</span>
        ),
        description: t.description,
        amount: (
          <span className="sd-num-cell">
            {amtParts.currency} {amtParts.whole}
            <span className="sd-amount-dec">{amtParts.decimals}</span>
          </span>
        ),
        actor: humanActorName(t.actor_id, data.agents),
        provenance: t.shift_id ? (
          <Button size="compact" emphasis="quiet" onClick={() => openShiftTrace(t.shift_id!)}>
            Trace
          </Button>
        ) : (
          <Text variant="help">{t.source_ref}</Text>
        ),
        status: (
          <Badge tone={t.status === "posted" ? "success" : "neutral"} dot={false}>
            {t.status}
          </Badge>
        ),
      },
    };
  });

  return (
    <div className="sd-stage-inner">
      <Stack gap={24}>
        {currencies.length > 1 && (
          <Inline justify="end">
            <SegmentedControl
              label="Currency filter"
              value={selectedCurrency}
              onValueChange={setSelectedCurrency}
              options={[
                { id: "ALL", label: "All currencies" },
                ...currencies.map((c) => ({ id: c, label: c })),
              ]}
            />
          </Inline>
        )}

        {/* Editorial Hero Verdict Row */}
        <section className="sd-verdict-grid" aria-label="Financial summary">
          <div className="sd-verdict-cell">
            <Text variant="help">Operating Cash</Text>
            {operatingCash ? (
              <HeroAmount
                minor={operatingCash.minor}
                currency={operatingCash.currency}
                exponent={operatingCash.exponent}
              />
            ) : (
              <div className="sd-hero-amount">No account</div>
            )}
            <Text variant="help">
              {operatingCash ? operatingCash.name : "No cash account recorded"}
            </Text>
          </div>

          <div className="sd-verdict-cell">
            <Text variant="help">Net Income (Posted)</Text>
            {primaryPnl ? (
              <HeroAmount minor={primaryPnl.net_income_minor} currency={primaryPnl.currency} />
            ) : (
              <div className="sd-hero-amount">No entries yet</div>
            )}
            <Text variant="help">
              {primaryPnl
                ? `Revenue ${formatMinorAmount(primaryPnl.revenue_minor, primaryPnl.currency, 6)} · Expense ${formatMinorAmount(primaryPnl.expense_minor, primaryPnl.currency, 6)}`
                : "Awaiting revenue or expense postings"}
            </Text>
          </div>

          <div className="sd-verdict-cell">
            <Text variant="help">Variable AI Spend (Metered)</Text>
            <HeroAmount minor={totalApiCostMinor} currency="USD" exponent={6} />
            <Text variant="help" className="sd-tabular">
              {formatTokenCount(totalTokens)} tok · {totalRequests} turns · {cacheHitPct}% cache
              hit · 24h {formatMinorAmount(burn24hMinor, "USD", 6)}
            </Text>
          </div>

          <div className="sd-verdict-cell">
            <Text variant="help">Subscription Usage &amp; Peak Context</Text>
            <div className="sd-hero-amount sd-tabular">{formatTokenCount(subTotalTokens)} tok</div>
            <Text variant="help" className="sd-tabular">
              {subUsageRecords.length} subscription cycle(s) · peak context{" "}
              {formatTokenCount(maxPeakContext)} tok
            </Text>
          </div>
        </section>

        {totalApiCostMinor > 0 && (
          <Notice tone="neutral" title="Metered AI spend vs. double-entry ledger">
            Variable AI spend ({formatMinorAmount(totalApiCostMinor, "USD", 6)}) is observed
            post-hoc from LLM proxy usage telemetry. Post an accrual or invoice entry in the
            General Ledger to reflect it in Trial Balance expenses.
          </Notice>
        )}

        {/* Un-nested Editorial Section: AI Spend by Employee (Zero card-inside-card) */}
        <section className="sd-editorial-section" aria-label="AI spend by employee">
          <Inline justify="between" align="center" gap={12}>
            <Stack gap={2}>
              <Heading level={3}>Observed AI Spend by Employee</Heading>
              <Text variant="help">
                Post-hoc token and API spend attribution per autonomous employee.
              </Text>
            </Stack>
            <Badge tone="neutral" dot={false}>
              Observed telemetry
            </Badge>
          </Inline>
          {spendRows.length === 0 ? (
            <EmptyResult empty="No metered LLM usage recorded yet." />
          ) : (
            <div className="sd-table-scroll">
              <DataTable caption="AI Spend by Employee" columns={spendColumns} rows={spendRows} />
            </div>
          )}
        </section>

        {/* Un-nested Editorial Section: Trial Balance */}
        <section className="sd-editorial-section" aria-label="Trial balance">
          <Inline justify="between" align="center" gap={12}>
            <Stack gap={2}>
              <Heading level={3}>Trial Balance</Heading>
              <Text variant="help">
                Double-entry account balances across all posted ledger transactions.
              </Text>
            </Stack>
            <Status tone={data.trialBalance?.balanced !== false ? "success" : "danger"}>
              {data.trialBalance?.balanced !== false ? "Balanced" : "Out of balance"}
            </Status>
          </Inline>
          {tbRows.length === 0 ? (
            <EmptyResult empty="No posted ledger accounts yet." />
          ) : (
            <div className="sd-table-scroll">
              <DataTable caption="Corporate Trial Balance" columns={tbColumns} rows={tbRows} />
            </div>
          )}
        </section>

        {/* Un-nested Editorial Section: Journal History */}
        <section className="sd-editorial-section" aria-label="Journal history">
          <Stack gap={2}>
            <Heading level={3}>Journal History</Heading>
            <Text variant="help">
              Immutable double-entry ledger records with provenance links to executing cycles.
            </Text>
          </Stack>
          {txRows.length === 0 ? (
            <EmptyResult empty="No journal entries posted yet." />
          ) : (
            <div className="sd-table-scroll">
              <DataTable caption="General Ledger Journal" columns={txColumns} rows={txRows} />
            </div>
          )}
        </section>
      </Stack>
    </div>
  );
}
