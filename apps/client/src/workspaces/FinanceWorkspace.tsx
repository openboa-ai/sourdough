import { useMemo } from "react";
import {
  Badge,
  Card,
  DataTable,
  EmptyResult,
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
  const { data } = useCompany();

  const operatingCash = useMemo(() => {
    const cashAcct = data.accounts.find((a) => a.code.startsWith("asset:cash"));
    if (!cashAcct) return null;
    return {
      minor: cashAcct.posted_debit_minor - cashAcct.posted_credit_minor,
      currency: cashAcct.currency,
      exponent: cashAcct.minor_exponent,
      name: cashAcct.name,
    };
  }, [data.accounts]);

  const primaryPnl = useMemo(() => {
    const entries = Object.entries(data.incomeStatement?.by_currency ?? {});
    if (entries.length === 0) return null;
    const [currency, vals] = entries[0];
    return { currency, ...vals };
  }, [data.incomeStatement]);

  const apiUsageRecords = data.usageRecords.filter((u) => u.billing_mode === "api_usage");
  const subUsageRecords = data.usageRecords.filter((u) => u.billing_mode === "subscription");
  const totalApiCostMinor =
    data.usageSummary?.total_api_cost_minor ??
    apiUsageRecords.reduce((acc, r) => acc + (r.cost_minor ?? 0), 0);
  const totalTokens =
    (data.usageSummary?.total_input_tokens ?? 0) + (data.usageSummary?.total_output_tokens ?? 0);

  const tbColumns: DataColumn[] = [
    { id: "name", label: "Account" },
    { id: "code", label: "Code" },
    { id: "type", label: "Type" },
    { id: "debit", label: "Debit" },
    { id: "credit", label: "Credit" },
  ];

  const tbRows: DataRow[] = (data.trialBalance?.rows ?? []).map((r) => {
    const dParts = splitMinorAmount(r.posted_debit_minor, r.currency, 6);
    const cParts = splitMinorAmount(r.posted_credit_minor, r.currency, 6);
    return {
      id: r.code,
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

  const txColumns: DataColumn[] = [
    { id: "time", label: "Posted" },
    { id: "description", label: "Description" },
    { id: "actor", label: "Recorded By" },
    { id: "status", label: "Status" },
  ];

  const txRows: DataRow[] = data.transactions.map((t) => ({
    id: t.tx_id,
    cells: {
      time: <span className="sd-tabular">{formatNsDateTime(t.posted_at_ns ?? t.created_at_ns)}</span>,
      description: t.description,
      actor: humanActorName(t.actor_id, data.agents),
      status: (
        <Badge tone={t.status === "posted" ? "success" : "neutral"} dot={false}>
          {t.status}
        </Badge>
      ),
    },
  }));

  return (
    <div className="sd-stage-inner">
      <Stack gap={24}>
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
              <div className="sd-hero-amount">Unavailable</div>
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
              <div className="sd-hero-amount">No entries</div>
            )}
            <Text variant="help">
              {primaryPnl
                ? `Revenue ${formatMinorAmount(primaryPnl.revenue_minor, primaryPnl.currency, 6)} · Expense ${formatMinorAmount(primaryPnl.expense_minor, primaryPnl.currency, 6)}`
                : "Awaiting revenue or expense postings"}
            </Text>
          </div>

          <div className="sd-verdict-cell">
            <Text variant="help">Variable AI Spend</Text>
            <HeroAmount minor={totalApiCostMinor} currency="USD" exponent={6} />
            <Text variant="help" className="sd-tabular">
              {formatTokenCount(totalTokens)} tokens · {apiUsageRecords.length} metered{" "}
              {apiUsageRecords.length === 1 ? "shift" : "shifts"}
            </Text>
          </div>

          <div className="sd-verdict-cell">
            <Text variant="help">Fixed AI Subscriptions</Text>
            <div className="sd-hero-amount">
              {subUsageRecords.length} {subUsageRecords.length === 1 ? "shift" : "shifts"}
            </div>
            <Text variant="help">Billed separately via fixed invoices</Text>
          </div>
        </section>

        <Card
          title="Trial Balance"
          description="Double-entry account balances across all posted ledger transactions."
          headerAction={
            <Status tone={data.trialBalance?.balanced !== false ? "success" : "danger"}>
              {data.trialBalance?.balanced !== false ? "Balanced" : "Out of balance"}
            </Status>
          }
        >
          {tbRows.length === 0 ? (
            <EmptyResult empty="No posted ledger accounts yet." />
          ) : (
            <div className="sd-table-scroll">
              <DataTable caption="Corporate Trial Balance" columns={tbColumns} rows={tbRows} />
            </div>
          )}
        </Card>

        <Card
          title="Journal History"
          description="Immutable double-entry ledger records authored by Finance or Board."
        >
          {txRows.length === 0 ? (
            <EmptyResult empty="No journal entries posted yet." />
          ) : (
            <div className="sd-table-scroll">
              <DataTable caption="General Ledger Journal" columns={txColumns} rows={txRows} />
            </div>
          )}
        </Card>
      </Stack>
    </div>
  );
}
