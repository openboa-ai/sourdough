import { useState, type FormEvent } from "react";
import { AgentAvatar } from "@openboa/yogurt/agent-avatar";
import { IconButton } from "@openboa/yogurt/icon-button";
import { Notice } from "@openboa/yogurt/notice";
import { ProjectMark } from "@openboa/yogurt/project-mark";
import { Switch } from "@openboa/yogurt/switch";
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
  policies: [
    {
      name: "founding-ceo-boundary",
      description: "Executive authority ceiling (strictly excludes ledger.post mutations).",
      statements: [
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
      role: "Executive Lead",
      execution_profile_ref: "default",
      mission:
        "Deliver /repo/CHARTER.md: decompose initiatives into work_items, hire and delegate specialists within boundary, evaluate outcomes, and post Board status updates.",
      grant_policies: ["founding-ceo-boundary"],
      boundary_policies: ["founding-ceo-boundary"],
      subscriptions: [
        { label: "sync-conflicts", topic_pattern: "agent.sync_conflict" },
        { label: "outbox-unknown", topic_pattern: "connector.*.outcome_unknown" },
        { label: "consolidation-flags", topic_pattern: "agent.consolidation_flagged" },
        { label: "health-alerts", topic_pattern: "company.health_alert" },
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
      role: "Finance & Accounting",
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
- Coordinate strictly through \`work.*\` initiatives, dependency-aware work items, scoped \`elicitation\` questions, and post-completion \`outcome\` records.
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

/**
 * Day-0 Founding Studio Folio: single +Z plane directly on Z=0 ground,
 * carved -Z charter editor & side-by-side founding leadership pair preview.
 */
export function FoundingWizard() {
  const { client, baseUrl, appearance, toggleAppearance, disconnect, refreshAll, pushToast } =
    useCompany();
  const [charter, setCharter] = useState(DEFAULT_CHARTER);
  const [startKickoff, setStartKickoff] = useState(true);
  const [kickoffMessage, setKickoffMessage] = useState(
    "Review /repo/CHARTER.md, structure the initial company initiative DAG, and post our first executive status update.",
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
      <section className="sd-studio-folio sd-studio-folio-wide" aria-label="Day-0 Founding Wizard">
        <header className="sd-attention-top">
          <div className="sd-agent-identity">
            <ProjectMark project="sourdough" label="Sourdough" size={30} />
            <div className="sd-agent-title-block">
              <h1 className="sd-page-headline">Day-0 Founding Wizard</h1>
              <span className="sd-muted-small">
                Attached to {baseUrl} · 0 employees initialized
              </span>
            </div>
          </div>
          <div className="sd-section-actions">
            <button type="button" className="sd-link-btn" onClick={disconnect}>
              Switch server
            </button>
            <IconButton
              icon={appearance === "dark" ? "sun" : "moon"}
              label={appearance === "dark" ? "Switch to light mode" : "Switch to dark mode"}
              emphasis="soft"
              onClick={toggleAppearance}
            />
          </div>
        </header>

        <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
          <span className="sd-label">Initialize Your Autonomous Company</span>
          <p className="sd-muted-small" style={{ margin: 0 }}>
            Creates your company Charter, shared conventions, double-entry accounts, Work OS
            policies, and founding leadership pair safely.
          </p>
        </div>

        <form
          onSubmit={(e) => void handleBootstrap(e)}
          style={{ display: "flex", flexDirection: "column", gap: 14 }}
        >
          {error && (
            <Notice tone="danger" title="Founding bootstrap error">
              {error}
            </Notice>
          )}

          <div className="sd-studio-field">
            <label className="sd-label" htmlFor="sd-founding-charter">
              Company Charter
            </label>
            <textarea
              id="sd-founding-charter"
              className="sd-native-textarea sd-mono"
              rows={7}
              value={charter}
              onChange={(e) => setCharter(e.target.value)}
            />
            <span className="sd-muted-small">
              Becomes the authoritative mission document read by every autonomous employee.
            </span>
          </div>

          <div className="sd-studio-field">
            <span className="sd-coord-cap">Founding Pair · Separation of Duties</span>
            <div className="sd-founding-pair">
              <div className="sd-founding-member">
                <AgentAvatar agent="Kai" state="ready" size={34} />
                <div className="sd-founding-member-copy">
                  <span className="sd-label">Executive Lead</span>
                  <span className="sd-muted-small">
                    Strategy, hiring &amp; delegation. Zero ledger writes.
                  </span>
                </div>
              </div>
              <div className="sd-founding-member">
                <AgentAvatar agent="Sol" state="ready" size={34} />
                <div className="sd-founding-member-copy">
                  <span className="sd-label">Finance &amp; Accounting</span>
                  <span className="sd-muted-small">
                    Double-entry books &amp; reconciliation. Zero hiring.
                  </span>
                </div>
              </div>
            </div>
          </div>

          <Switch
            label="Send founding kickoff directive to Executive Lead immediately"
            help="Wakes your Executive Lead right away to begin autonomous planning once founding completes."
            checked={startKickoff}
            onCheckedChange={setStartKickoff}
          />

          {startKickoff && (
            <div className="sd-studio-field">
              <label className="sd-label" htmlFor="sd-founding-kickoff">
                Kickoff message
              </label>
              <input
                id="sd-founding-kickoff"
                type="text"
                className="sd-native-input"
                value={kickoffMessage}
                onChange={(e) => setKickoffMessage(e.target.value)}
              />
            </div>
          )}

          <div className="sd-studio-actions">
            <button
              type="submit"
              className="sd-z-btn sd-z-btn-primary"
              disabled={submitting}
            >
              {submitting ? "Founding company…" : "Found company"}
            </button>
          </div>
        </form>
      </section>
    </div>
  );
}
