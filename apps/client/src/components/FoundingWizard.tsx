import {
  Button,
  IconButton,
  Notice,
  ProjectMark,
  Switch,
  Textarea,
  TextField,
} from "@openboa/yogurt";
import { AgentAvatar } from "@openboa/yogurt/agent-kit";
import { type FormEvent, useState } from "react";
import type { JsonObject } from "../api/types";
import { useCompany } from "../state/companyStore";
import { encodeUtf8Base64, isDesktopWebView } from "../state/format";

function isJsonObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function readProfileModel(profiles: JsonObject | null, key: string): string | undefined {
  if (!profiles) return undefined;
  const entry = profiles[key];
  return isJsonObject(entry) && typeof entry.model === "string" ? entry.model : undefined;
}

const FOUNDING_TEAM_SPEC = {
  schema_version: 1,
  description: "Day-0 Founding Pair (Executive + Finance Separation of Duties).",
  ledger_accounts: [
    {
      code: "asset:cash:operating",
      name: "Operating Cash",
      account_type: "asset",
      currency: "USD",
      minor_exponent: 6,
    },
    {
      code: "liability:accounts_payable",
      name: "Accounts Payable",
      account_type: "liability",
      currency: "USD",
      minor_exponent: 6,
    },
    {
      code: "equity:capital",
      name: "Paid-in Capital",
      account_type: "equity",
      currency: "USD",
      minor_exponent: 6,
    },
    {
      code: "revenue:operations",
      name: "Operating Revenue",
      account_type: "revenue",
      currency: "USD",
      minor_exponent: 6,
    },
    {
      code: "expense:ai:api_usage",
      name: "AI API Usage Expense",
      account_type: "expense",
      currency: "USD",
      minor_exponent: 6,
    },
    {
      code: "expense:ai:subscription",
      name: "AI Subscription Expense",
      account_type: "expense",
      currency: "USD",
      minor_exponent: 6,
    },
    {
      code: "expense:external:fees",
      name: "External Service Fees",
      account_type: "expense",
      currency: "USD",
      minor_exponent: 6,
    },
  ],
  policies: [
    {
      name: "founding-ceo-policy",
      description:
        "Executive least-privilege default grant (connector.list only; Board grants external connector actions, ADR-21).",
      statements: [
        { effect: "allow", action_pattern: "work.*" },
        { effect: "allow", action_pattern: "artifact.read" },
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
      name: "founding-ceo-boundary",
      description:
        "Executive authority ceiling (strictly excludes ledger.post mutations; permits hiring specialists with connector.* boundaries and Board-granted connector actions, ADR-21, REQ-CONN-05).",
      statements: [
        { effect: "allow", action_pattern: "work.*" },
        { effect: "allow", action_pattern: "artifact.read" },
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
        { effect: "allow", action_pattern: "connector.*" },
        { effect: "deny", action_pattern: "ledger.post" },
      ],
    },
    {
      name: "founding-finance-boundary",
      description:
        "Finance/Accounting SoD ceiling (zero agent/policy mutations, zero mutating external ops, ADR-21).",
      statements: [
        { effect: "allow", action_pattern: "ledger.*" },
        { effect: "allow", action_pattern: "usage.report" },
        { effect: "allow", action_pattern: "outbox.list" },
        { effect: "allow", action_pattern: "audit.list" },
        { effect: "allow", action_pattern: "work.*" },
        { effect: "allow", action_pattern: "artifact.read" },
        { effect: "allow", action_pattern: "timer.*" },
        { effect: "allow", action_pattern: "subscription.*" },
        { effect: "allow", action_pattern: "company.*" },
        { effect: "allow", action_pattern: "connector.list" },
        { effect: "deny", action_pattern: "agent.*" },
        { effect: "deny", action_pattern: "policy.*" },
      ],
    },
    {
      name: "specialist-contributor-policy",
      description:
        "Reusable least-privilege default grant for specialist individual contributors (zero hiring/policy/ledger mutations, ADR-40).",
      statements: [
        { effect: "allow", action_pattern: "work.*" },
        { effect: "allow", action_pattern: "artifact.read" },
        { effect: "allow", action_pattern: "timer.*" },
        { effect: "allow", action_pattern: "subscription.*" },
        { effect: "allow", action_pattern: "company.*" },
        { effect: "allow", action_pattern: "connector.list" },
        { effect: "deny", action_pattern: "agent.*" },
        { effect: "deny", action_pattern: "policy.*" },
        { effect: "deny", action_pattern: "ledger.post" },
      ],
    },
    {
      name: "specialist-contributor-boundary",
      description:
        "Reusable authority ceiling for specialist contributors permitting Board-granted connector actions (REQ-CONN-05).",
      statements: [
        { effect: "allow", action_pattern: "work.*" },
        { effect: "allow", action_pattern: "artifact.read" },
        { effect: "allow", action_pattern: "timer.*" },
        { effect: "allow", action_pattern: "subscription.*" },
        { effect: "allow", action_pattern: "company.*" },
        { effect: "allow", action_pattern: "connector.*" },
        { effect: "deny", action_pattern: "agent.*" },
        { effect: "deny", action_pattern: "policy.*" },
        { effect: "deny", action_pattern: "ledger.post" },
      ],
    },
    {
      name: "independent-reviewer-policy",
      description:
        "Reusable least-privilege default grant for independent reviewers and QA auditors (read telemetry + atomic publish review, ADR-40).",
      statements: [
        { effect: "allow", action_pattern: "work.*" },
        { effect: "allow", action_pattern: "artifact.read" },
        { effect: "allow", action_pattern: "timer.*" },
        { effect: "allow", action_pattern: "subscription.*" },
        { effect: "allow", action_pattern: "company.*" },
        { effect: "allow", action_pattern: "usage.report" },
        { effect: "allow", action_pattern: "audit.list" },
        { effect: "allow", action_pattern: "outbox.list" },
        { effect: "allow", action_pattern: "connector.list" },
        { effect: "deny", action_pattern: "agent.*" },
        { effect: "deny", action_pattern: "policy.*" },
        { effect: "deny", action_pattern: "ledger.post" },
      ],
    },
    {
      name: "independent-reviewer-boundary",
      description:
        "Reusable authority ceiling for independent reviewers permitting Board-granted connector inspection (REQ-CONN-05).",
      statements: [
        { effect: "allow", action_pattern: "work.*" },
        { effect: "allow", action_pattern: "artifact.read" },
        { effect: "allow", action_pattern: "timer.*" },
        { effect: "allow", action_pattern: "subscription.*" },
        { effect: "allow", action_pattern: "company.*" },
        { effect: "allow", action_pattern: "usage.report" },
        { effect: "allow", action_pattern: "audit.list" },
        { effect: "allow", action_pattern: "outbox.list" },
        { effect: "allow", action_pattern: "connector.*" },
        { effect: "deny", action_pattern: "agent.*" },
        { effect: "deny", action_pattern: "policy.*" },
        { effect: "deny", action_pattern: "ledger.post" },
      ],
    },
  ],
  agents: [
    {
      agent_id: "ceo",
      role: "Executive Lead",
      execution_profile_ref: "ceo",
      mission:
        "Deliver /repo/CHARTER.md: decompose objectives into shallow work_items (initiatives & works), hire and delegate specialists within boundary, triage exceptions, post status_update briefings, record outcomes, and spawn follow-ups.",
      grant_policies: ["founding-ceo-policy"],
      boundary_policies: ["founding-ceo-boundary"],
      subscriptions: [
        {
          label: "sync-conflicts",
          topic_pattern: "agent.sync_conflict",
          resource_filter: "agent:ceo",
        },
        { label: "outbox-unknown", topic_pattern: "connector.*.outcome_unknown" },
        { label: "consolidation-flags", topic_pattern: "agent.consolidation_flagged" },
        { label: "health-alerts", topic_pattern: "company.health_alert" },
      ],
      timers: [],
    },
    {
      agent_id: "finance",
      role: "Finance & Accounting",
      execution_profile_ref: "default",
      mission:
        "Maintain balanced double-entry Corporate Ledger, run silent recurring reconciliations across usage.report, outbox.list, audit.list, and bound read-only external statements, post settled revenues/fees/invoices, and open triage work_items strictly on anomalies or unreconciled outcome_unknown holds.",
      grant_policies: ["founding-finance-boundary"],
      boundary_policies: ["founding-finance-boundary"],
      subscriptions: [
        { label: "financial-settled", topic_pattern: "connector.*.financial.settled" },
        { label: "outbox-unknown", topic_pattern: "connector.*.outcome_unknown" },
      ],
      timers: [],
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

export function FoundingWizard() {
  const { client, data, baseUrl, appearance, toggleAppearance, disconnect, refreshAll, pushToast } =
    useCompany();
  const rawProfiles = data.configSnapshot?.config?.execution_profiles;
  const profiles = isJsonObject(rawProfiles) ? rawProfiles : null;
  const hasCeoProfile = Boolean(profiles?.ceo);
  const ceoProfileRef = hasCeoProfile ? "ceo" : "default";
  const defaultModel = readProfileModel(profiles, "default") ?? "gpt-6.1-terra";
  const ceoModel =
    (hasCeoProfile ? readProfileModel(profiles, "ceo") : readProfileModel(profiles, "default")) ??
    "gpt-6.2-sol";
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
    const resolvedTeam = {
      ...FOUNDING_TEAM_SPEC,
      agents: FOUNDING_TEAM_SPEC.agents.map((agent) =>
        agent.agent_id === "ceo" ? { ...agent, execution_profile_ref: ceoProfileRef } : agent,
      ),
    };
    try {
      await client.bootstrap({
        team: resolvedTeam,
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
            <Button size="compact" emphasis="quiet" onClick={disconnect}>
              Switch server
            </Button>
            <IconButton
              icon={appearance === "dark" ? "sun" : "moon"}
              label={appearance === "dark" ? "Switch to light mode" : "Switch to dark mode"}
              emphasis="soft"
              onClick={toggleAppearance}
            />
          </div>
        </header>

        <div className="sd-stack-3">
          <span className="sd-label">Initialize Your Autonomous Company</span>
          <p className="sd-muted-small sd-m-0">
            Creates your company Charter, shared conventions, double-entry accounts, Work OS
            policies, and founding leadership pair safely.
          </p>
        </div>

        <form onSubmit={(e) => void handleBootstrap(e)} className="sd-stack-14">
          {error && (
            <Notice tone="danger" title="Founding bootstrap error">
              {error}
            </Notice>
          )}

          <Textarea
            id="sd-founding-charter"
            label="Company Charter"
            help="Becomes the authoritative mission document read by every autonomous employee."
            rows={7}
            value={charter}
            onChange={(e) => setCharter(e.target.value)}
          />

          <div className="sd-studio-field">
            <span className="sd-coord-cap">Founding Pair · Separation of Duties</span>
            <div className="sd-founding-pair">
              <div className="sd-founding-member">
                <AgentAvatar agent="Kai" state="ready" size={34} />
                <div className="sd-founding-member-copy">
                  <span className="sd-label">Executive Lead · {ceoModel}</span>
                  <span className="sd-muted-small">
                    Strategy, hiring &amp; delegation. Zero ledger writes.
                  </span>
                </div>
              </div>
              <div className="sd-founding-member">
                <AgentAvatar agent="Sol" state="ready" size={34} />
                <div className="sd-founding-member-copy">
                  <span className="sd-label">Finance &amp; Accounting · {defaultModel}</span>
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
            <TextField
              id="sd-founding-kickoff"
              label="Kickoff message"
              value={kickoffMessage}
              onChange={(e) => setKickoffMessage(e.target.value)}
            />
          )}

          <div className="sd-studio-actions">
            <Button
              type="submit"
              emphasis="filled"
              tone="brand"
              pending={submitting}
              disabled={submitting}
            >
              {submitting ? "Founding company…" : "Found company"}
            </Button>
          </div>
        </form>
      </section>
    </div>
  );
}
