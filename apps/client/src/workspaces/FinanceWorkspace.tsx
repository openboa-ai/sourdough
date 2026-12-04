import type { DataColumn, DataRow } from "@openboa/yogurt";
import { Badge } from "@openboa/yogurt/badge";
import { Button } from "@openboa/yogurt/button";
import { Card } from "@openboa/yogurt/card";
import { DataTable } from "@openboa/yogurt/data-table";
import { EmptyResult } from "@openboa/yogurt/empty-result";
import { RecordFacts } from "@openboa/yogurt/record-facts";
import { Stack } from "@openboa/yogurt/stack";
import { Text } from "@openboa/yogurt/text";
import { PageHeader } from "@openboa/yogurt/top";
import { useCompany } from "../state/companyStore";
import { formatMinorAmount, formatNsDateTime, formatTokenCount } from "../state/format";

export function FinanceWorkspace() {
  const { data, refreshAll } = useCompany();

  const pnlCurrencies = Object.entries(data.incomeStatement?.by_currency ?? {});
  const apiUsageRows = data.usageRecords.filter((u) => u.billing_mode === "api_usage");
  const subUsageRows = data.usageRecords.filter((u) => u.billing_mode === "subscription");

  const tbColumns: DataColumn[] = [
    { id: "code", label: "Account Code", kind: "identity" },
    { id: "name", label: "Account Name" },
    { id: "type", label: "Type" },
    { id: "debit", label: "Posted Debit", numeric: true, align: "end" },
    { id: "credit", label: "Posted Credit", numeric: true, align: "end" },
  ];

  const tbRows: DataRow[] = (data.trialBalance?.rows ?? []).map((r) => ({
    id: r.code,
    cells: {
      code: <span className="sd-mono">{r.code}</span>,
      name: r.name,
      type: <Badge tone="neutral" dot={false}>{r.account_type}</Badge>,
      debit: formatMinorAmount(r.posted_debit_minor, r.currency, 6),
      credit: formatMinorAmount(r.posted_credit_minor, r.currency, 6),
    },
  }));

  const txColumns: DataColumn[] = [
    { id: "tx_id", label: "Tx ID", kind: "identity" },
    { id: "status", label: "Status" },
    { id: "description", label: "Description" },
    { id: "actor", label: "Actor" },
    { id: "source", label: "Source Ref" },
    { id: "created", label: "Recorded" },
  ];

  const txRows: DataRow[] = data.transactions.map((t) => ({
    id: t.tx_id,
    cells: {
      tx_id: <span className="sd-mono">{t.tx_id}</span>,
      status: (
        <Badge tone={t.status === "posted" ? "success" : t.status === "pending" ? "warning" : "neutral"}>
          {t.status}
        </Badge>
      ),
      description: t.description || "—",
      actor: t.actor_id,
      source: t.source_ref,
      created: formatNsDateTime(t.created_at_ns),
    },
  }));

  const usageColumns: DataColumn[] = [
    { id: "agent", label: "Employee" },
    { id: "model", label: "Provider / Model" },
    { id: "mode", label: "Billing Mode" },
    { id: "tokens", label: "Tokens (In / Out)", numeric: true, align: "end" },
    { id: "cost", label: "Variable Cost", numeric: true, align: "end" },
  ];

  const usageRows: DataRow[] = data.usageRecords.map((u) => ({
    id: u.usage_id,
    cells: {
      agent: u.agent_id ? `@${u.agent_id}` : "—",
      model: `${u.provider} / ${u.model}`,
      mode: (
        <Badge tone={u.billing_mode === "api_usage" ? "brand" : "neutral"} dot={false}>
          {u.billing_mode}
        </Badge>
      ),
      tokens: `${formatTokenCount(u.input_tokens)} / ${formatTokenCount(u.output_tokens)}`,
      cost:
        u.billing_mode === "api_usage" && u.cost_minor !== null
          ? formatMinorAmount(u.cost_minor, u.currency ?? "USD", u.minor_exponent ?? 6)
          : "Fixed subscription",
    },
  }));

  return (
    <Stack gap={24}>
      <div className="sd-page-head">
        <PageHeader
          eyebrow="Corporate General Ledger"
          title="Finance"
          detail="Immutable double-entry Trial Balance, Income Statement (P&L), journal history, and AI usage separated into variable API usage vs. fixed subscriptions."
        />
        <Button size="compact" emphasis="soft" onClick={() => void refreshAll()}>
          Refresh
        </Button>
      </div>

      <div className="sd-kpi-grid">
        <div className="sd-kpi-card">
          <Text variant="meta">Ledger Integrity</Text>
          <span className="sd-kpi-value">
            {data.trialBalance?.balanced !== false ? "Balanced" : "Imbalanced"}
          </span>
          <Text variant="meta">{data.accounts.length} chart accounts</Text>
        </div>
        <div className="sd-kpi-card">
          <Text variant="meta">Variable API Spend</Text>
          <span className="sd-kpi-value">
            {formatMinorAmount(data.usageSummary?.total_api_cost_minor ?? 0, "USD", 6)}
          </span>
          <Text variant="meta">{apiUsageRows.length} metered API shifts</Text>
        </div>
        <div className="sd-kpi-card">
          <Text variant="meta">Subscription Usage</Text>
          <span className="sd-kpi-value">{subUsageRows.length} shifts</span>
          <Text variant="meta">Billed via fixed invoices (never double-counted)</Text>
        </div>
        <div className="sd-kpi-card">
          <Text variant="meta">Total AI Tokens</Text>
          <span className="sd-kpi-value">
            {formatTokenCount(
              (data.usageSummary?.total_input_tokens ?? 0) +
                (data.usageSummary?.total_output_tokens ?? 0),
            )}
          </span>
          <Text variant="meta">{data.usageSummary?.total_records ?? 0} usage records</Text>
        </div>
      </div>

      <Card
        title="Income Statement (P&L)"
        description="Derived strictly from posted revenue and expense double-entry legs."
      >
        {pnlCurrencies.length === 0 ? (
          <EmptyResult empty="No revenue or expense entries posted yet." />
        ) : (
          <Stack gap={12}>
            {pnlCurrencies.map(([currency, totals]) => (
              <RecordFacts
                key={currency}
                title={`Summary (${currency})`}
                source="ledger_entries"
                asOf="Posted"
                facts={[
                  { id: "rev", label: "Revenue", value: formatMinorAmount(totals.revenue_minor, currency, 6) },
                  { id: "exp", label: "Expense", value: formatMinorAmount(totals.expense_minor, currency, 6) },
                  { id: "net", label: "Net Income", value: formatMinorAmount(totals.net_income_minor, currency, 6) },
                ]}
              />
            ))}
          </Stack>
        )}
      </Card>

      <Card
        title="Trial Balance"
        description="Derived account debits and credits across all posted transactions."
        headerAction={
          <Badge tone={data.trialBalance?.balanced !== false ? "success" : "danger"} dot>
            {data.trialBalance?.balanced !== false ? "Balanced" : "Check entries"}
          </Badge>
        }
      >
        {tbRows.length === 0 ? (
          <EmptyResult empty="No ledger accounts found." />
        ) : (
          <div className="sd-table-scroll">
            <DataTable caption="Corporate Trial Balance" columns={tbColumns} rows={tbRows} />
          </div>
        )}
      </Card>

      <Card title="Immutable Journal Transactions" description="Posted, pending, and voided corporate journal transactions.">
        {txRows.length === 0 ? (
          <EmptyResult empty="No journal transactions recorded yet." />
        ) : (
          <div className="sd-table-scroll">
            <DataTable caption="Ledger transactions" columns={txColumns} rows={txRows} />
          </div>
        )}
      </Card>

      <Card title="AI Usage Ledger" description="Separates variable api_usage spend from fixed subscription token records.">
        {usageRows.length === 0 ? (
          <EmptyResult empty="No Shift LLM usage recorded yet." />
        ) : (
          <div className="sd-table-scroll">
            <DataTable caption="AI usage records" columns={usageColumns} rows={usageRows} />
          </div>
        )}
      </Card>
    </Stack>
  );
}
