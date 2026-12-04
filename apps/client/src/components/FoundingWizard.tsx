import { useState, type FormEvent } from "react";
import { AgentAvatar } from "@openboa/yogurt/agent-avatar";
import { Badge } from "@openboa/yogurt/badge";
import { Button } from "@openboa/yogurt/button";
import { IconButton } from "@openboa/yogurt/icon-button";
import { Card } from "@openboa/yogurt/card";
import { Heading } from "@openboa/yogurt/heading";
import { Inline } from "@openboa/yogurt/inline";
import { List } from "@openboa/yogurt/list";
import { ListRow } from "@openboa/yogurt/list-row";
import { Notice } from "@openboa/yogurt/notice";
import { ProjectMark } from "@openboa/yogurt/project-mark";
import { Stack } from "@openboa/yogurt/stack";
import { Switch } from "@openboa/yogurt/switch";
import { Text } from "@openboa/yogurt/text";
import { TextField } from "@openboa/yogurt/text-field";
import { Textarea } from "@openboa/yogurt/textarea";
import { useCompany } from "../state/companyStore";
import { encodeUtf8Base64, isDesktopWebView } from "../state/format";

const FOUNDING_TEAM_SPEC = {
  schema_version: 1,
  description: "Day-0 Founding Pair (Executive + Finance Separation of Duties).",
  ledger_accounts: [
    { code: "asset:cash:operating", name: "Operating Cash", account_type: "asset", currency: "USD", minor_exponent: 6 },
    { code: "liability:accounts_payable", name: "Accounts Payable", account_type: "liability", currency: "USD", minor_exponent: 6 },
    { code: "equity:capital", name: "Paid-in Capital", account_type: "equity", currency: "USD", minor_exponent: 6 },
    { code: "revenue:operations", name: "Operating Revenue", account_type: "revenue", currency: "USD", minor_exponent: 6 },
    { code: "expense:ai:api_usage", name: "AI API Usage Expense", account_type: "expense", currency: "USD", minor_exponent: 6 },
    { code: "expense:ai:subscription", name: "AI Subscription Expense", account_type: "expense", currency: "USD", minor_exponent: 6 },
    { code: "expense:external:fees", name: "External Service Fees", account_type: "expense", currency: "USD", minor_exponent: 6 },
  ],
  channels: [
    { name: "general", kind: "public", topic: "Company-wide coordination and Board updates." },
    { name: "finance", kind: "public", topic: "Financial reconciliation, close reports, and audit alerts." },
  ],
  policies: [
    {
      name: "founding-ceo-boundary",
      description: "Executive authority ceiling (strictly excludes ledger.post mutations).",
      statements: [
        { effect: "allow", action_pattern: "collab.*" },
        { effect: "allow", action_pattern: "work.*" },
        { effect: "allow", action_pattern: "timer.*" },
        { effect: "allow", action_pattern: "subscription.*" },
        { effect: "allow", action_pattern: "agent.*" },
        { effect: "allow", action_pattern: "policy.*" },
        { effect: "allow", action_pattern: "company.*" },
        { effect: "allow", action_pattern: "ledger.accounts" },
        { effect: "allow", action_pattern: "ledger.transactions" },
        { effect: "allow", action_pattern: "ledger.report" },
        { effect: "allow", action_pattern: "usage.report" },
        { effect: "allow", action_pattern: "outbox.list" },
        { effect: "allow", action_pattern: "audit.list" },
        { effect: "allow", action_pattern: "connector.list" },
        { effect: "deny", action_pattern: "ledger.post" },
      ],
    },
    {
      name: "founding-finance-boundary",
      description: "Finance/Accounting SoD ceiling (zero agent/policy mutations).",
      statements: [
        { effect: "allow", action_pattern: "ledger.*" },
        { effect: "allow", action_pattern: "usage.report" },
        { effect: "allow", action_pattern: "outbox.list" },
        { effect: "allow", action_pattern: "audit.list" },
        { effect: "allow", action_pattern: "collab.*" },
        { effect: "allow", action_pattern: "work.*" },
        { effect: "allow", action_pattern: "timer.*" },
        { effect: "allow", action_pattern: "subscription.*" },
        { effect: "allow", action_pattern: "company.*" },
        { effect: "allow", action_pattern: "connector.list" },
        { effect: "deny", action_pattern: "agent.*" },
        { effect: "deny", action_pattern: "policy.*" },
      ],
    },
  ],
  agents: [
    {
      agent_id: "ceo",
      display_name: "Executive Lead",
      execution_profile_ref: "default",
      mission:
        "Deliver /repo/CHARTER.md: decompose objectives into work_items, hire and delegate specialists within boundary, review outcomes, and report truthfully to Board.",
      grant_policies: ["founding-ceo-boundary"],
      boundary_policies: ["founding-ceo-boundary"],
      subscriptions: [
        { label: "sync-conflicts", topic_pattern: "agent.sync_conflict" },
        { label: "outbox-unknown", topic_pattern: "connector.*.outcome_unknown" },
        { label: "consolidation-flags", topic_pattern: "agent.consolidation_flagged" },
      ],
      timers: [
        { label: "daily-operating-review", kind: "recurring", cron_expr: "0 9 * * *", timezone: "UTC" },
        {
          label: "weekly-consolidation",
          kind: "recurring",
          cron_expr: "0 3 * * 0",
          timezone: "UTC",
          payload: { topic: "memory.consolidation_due" },
        },
      ],
    },
    {
      agent_id: "finance",
      display_name: "Finance & Accounting",
      execution_profile_ref: "default",
      mission:
        "Maintain balanced double-entry Corporate Ledger, reconcile usage.report, outbox.list, audit.list, and bound read-only external statements, post settled revenues/fees/invoices, and alert anomalies or unreconciled outcome_unknown holds.",
      grant_policies: ["founding-finance-boundary"],
      boundary_policies: ["founding-finance-boundary"],
      subscriptions: [
        { label: "financial-settled", topic_pattern: "connector.*.financial.settled" },
        { label: "outbox-unknown", topic_pattern: "connector.*.outcome_unknown" },
      ],
      timers: [
        { label: "daily-reconciliation", kind: "recurring", cron_expr: "0 22 * * *", timezone: "UTC" },
        {
          label: "weekly-consolidation",
          kind: "recurring",
          cron_expr: "30 3 * * 0",
          timezone: "UTC",
          payload: { topic: "memory.consolidation_due" },
        },
      ],
    },
  ],
};

const DEFAULT_SHARED_AGENTS_MD = `# Company Shared Operating Conventions

- Follow \`CHARTER.md\` as the institutional objective.
- Collaborate via \`#general\`, \`#finance\`, and dependency-aware work items.
- Never claim completion without verifiable DB, Git, or outbox receipts.
- Shared repository changes (\`CHARTER.md\`, \`AGENTS.md\`, \`company/**\`) must be proposed via \`work/<agent_id>/<slug>\` and \`company.publish\`.
`;

const DEFAULT_CHARTER = `# Company Charter

## Mission
Operate an autonomous, auditable organization that delivers measurable outcomes with clear separation of duties.

## Operating Principles
1. Every consequential decision and deliverable is recorded in /repo and Work items.
2. Executive leads strategy and staffing; Finance maintains the double-entry General Ledger independently.
3. Escalate policy boundary changes, live external connectors, and unresolved outbox states to the Board.
`;

export function FoundingWizard() {
  const { client, baseUrl, appearance, toggleAppearance, disconnect, refreshAll, pushToast } =
    useCompany();
  const [charter, setCharter] = useState(DEFAULT_CHARTER);
  const [startKickoff, setStartKickoff] = useState(true);
  const [kickoffMessage, setKickoffMessage] = useState(
    "Company founded. @ceo please review /repo/CHARTER.md and propose our initial operating plan.",
  );
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleBootstrap = async (e: FormEvent) => {
    e.preventDefault();
    if (!client) return;
    setSubmitting(true);
    setError(null);
    try {
      await client.bootstrap({
        team: FOUNDING_TEAM_SPEC,
        repo_files_b64: {
          "CHARTER.md": encodeUtf8Base64(charter),
          "AGENTS.md": encodeUtf8Base64(DEFAULT_SHARED_AGENTS_MD),
        },
        start: startKickoff,
        kickoff_message: kickoffMessage,
      });
      pushToast("Company founded with Executive + Finance separation of duties.");
      await refreshAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Bootstrap failed.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="sd-center-page" data-desktop={isDesktopWebView() ? "true" : "false"}>
      <div className="sd-founding-card">
        <Stack gap={16}>
          <Inline justify="between" align="center" wrap>
            <Inline gap={12} align="center">
              <ProjectMark project="sourdough" label="Sourdough" size={32} />
              <Stack gap={2}>
                <Heading level={2}>Day-0 Founding Wizard</Heading>
                <Text variant="meta">Attached to {baseUrl} · 0 employees initialized</Text>
              </Stack>
            </Inline>
            <Inline gap={8} align="center">
              <Button size="compact" emphasis="quiet" onClick={disconnect}>
                Switch server
              </Button>
              <IconButton
                icon={appearance === "dark" ? "sun" : "moon"}
                label={appearance === "dark" ? "Switch to light mode" : "Switch to dark mode"}
                emphasis="soft"
                onClick={toggleAppearance}
              />
            </Inline>
          </Inline>

          <Card
            title="Initialize Your Autonomous Company"
            description="Creates your company Charter, shared conventions, double-entry accounts, team channels, and founding leadership pair safely."
          >
            <form onSubmit={(e) => void handleBootstrap(e)}>
              <Stack gap={16}>
                {error && (
                  <Notice tone="danger" title="Founding bootstrap error">
                    {error}
                  </Notice>
                )}

                <Textarea
                  label="Company Charter"
                  help="Becomes the authoritative mission document read by every autonomous employee."
                  rows={8}
                  value={charter}
                  onChange={(e) => setCharter(e.target.value)}
                />

                <Stack gap={8}>
                  <Text variant="cap">Founding Pair Separation of Duties</Text>
                  <List label="Founding employees" divided>
                    <ListRow
                      title="Executive Lead"
                      description="Leads strategy, hiring, and delegation within policy boundaries. Cannot post ledger entries directly."
                      leading={<AgentAvatar agent="Kai" state="ready" size={32} animated={false} />}
                      trailing={<Badge tone="brand" dot={false}>Executive Boundary</Badge>}
                    />
                    <ListRow
                      title="Finance & Accounting"
                      description="Owns General Ledger entries, P&L, and external reconciliation. Cannot hire employees or edit policies."
                      leading={<AgentAvatar agent="Sol" state="ready" size={32} animated={false} />}
                      trailing={<Badge tone="neutral" dot={false}>Finance Boundary</Badge>}
                    />
                  </List>
                </Stack>

                <Switch
                  label="Send founding kickoff directive to Executive Lead immediately"
                  help="Wakes your Executive Lead right away to begin autonomous planning once founding completes."
                  checked={startKickoff}
                  onCheckedChange={setStartKickoff}
                />

                {startKickoff && (
                  <TextField
                    label="Kickoff message"
                    value={kickoffMessage}
                    onChange={(e) => setKickoffMessage(e.target.value)}
                  />
                )}

                <Inline justify="end" gap={8}>
                  <Button
                    type="submit"
                    tone="brand"
                    emphasis="filled"
                    pending={submitting}
                    pendingLabel="Founding company"
                  >
                    Found company
                  </Button>
                </Inline>
              </Stack>
            </form>
          </Card>
        </Stack>
      </div>
    </div>
  );
}
