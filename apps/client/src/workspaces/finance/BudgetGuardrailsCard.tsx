import { Badge, Button, Progress, Status, TextField } from "@openboa/yogurt";
import { useEffect, useState } from "react";
import type { BudgetStatusSnapshot } from "../../api/types";
import { useCompany } from "../../state/companyStore";
import {
  formatCompactTokens,
  formatFutureRelativeNs,
  formatMinorAmount,
  humanActorName,
} from "../../state/format";

function formatMillionsDraft(raw: number): string {
  if (!Number.isFinite(raw) || raw <= 0) return "0";
  return String(Number((raw / 1_000_000).toFixed(6)));
}

function parseNonNegativeLimit(raw: string): number | null {
  const trimmed = raw.trim();
  if (!/^\d+(?:\.\d+)?$/.test(trimmed)) return null;
  const parsed = Number(trimmed);
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : null;
}

export function BudgetGuardrailsCard({
  budgetStatus,
}: {
  budgetStatus: BudgetStatusSnapshot | null | undefined;
}) {
  const { client, connected, data, refreshAll, pushToast } = useCompany();
  const [editing, setEditing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [companyUsd, setCompanyUsd] = useState("200");
  const [companyTokensM, setCompanyTokensM] = useState("100");
  const [agentUsd, setAgentUsd] = useState("50");
  const [agentTokensM, setAgentTokensM] = useState("30");

  useEffect(() => {
    if (!budgetStatus || editing) return;
    setCompanyUsd(formatMillionsDraft(budgetStatus.company.usd_limit_minor));
    setCompanyTokensM(formatMillionsDraft(budgetStatus.company.tokens_limit));
    setAgentUsd(formatMillionsDraft(budgetStatus.defaults.agent_daily_usd_minor));
    setAgentTokensM(formatMillionsDraft(budgetStatus.defaults.agent_daily_tokens));
  }, [budgetStatus, editing]);

  if (!budgetStatus) return null;

  const usdPct =
    budgetStatus.company.usd_limit_minor > 0
      ? Math.min(
          100,
          Math.round(
            (budgetStatus.company.usd_used_minor / budgetStatus.company.usd_limit_minor) * 100,
          ),
        )
      : 0;
  const tokPct =
    budgetStatus.company.tokens_limit > 0
      ? Math.min(
          100,
          Math.round((budgetStatus.company.tokens_used / budgetStatus.company.tokens_limit) * 100),
        )
      : 0;
  const resetRel = formatFutureRelativeNs(budgetStatus.resets_at_ns);
  const overrides = (budgetStatus.by_agent ?? []).filter(
    (r) => r.has_override || r.paused_until_ns,
  );

  const handleSave = async () => {
    if (!client || !connected || !data.configSnapshot) return;
    const cUsd = parseNonNegativeLimit(companyUsd);
    const cTok = parseNonNegativeLimit(companyTokensM);
    const aUsd = parseNonNegativeLimit(agentUsd);
    const aTok = parseNonNegativeLimit(agentTokensM);
    if (cUsd === null || cTok === null || aUsd === null || aTok === null) {
      pushToast("Enter plain non-negative numbers (no $, commas, or text) for all budget limits.");
      return;
    }
    setSaving(true);
    try {
      await client.patchConfig({
        base_hash: data.configSnapshot.base_hash,
        patch: {
          budgets: {
            company_daily_usd_minor: Math.round(cUsd * 1_000_000),
            company_daily_tokens: Math.round(cTok * 1_000_000),
            agent_daily_usd_minor: Math.round(aUsd * 1_000_000),
            agent_daily_tokens: Math.round(aTok * 1_000_000),
          },
        },
      });
      setEditing(false);
      pushToast("Updated daily budget guardrails.");
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not save budget guardrails.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <section className="sd-settings-section" aria-label="Daily budget guardrails">
      <header className="sd-settings-section-head">
        <div className="sd-attention-top">
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <span>Daily Budget Guardrails</span>
            <Status
              tone={budgetStatus.enabled ? "success" : "neutral"}
              label={budgetStatus.enabled ? "Active" : "Disabled"}
            />
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <span className="sd-muted-small sd-tabular">
              UTC reset{resetRel ? ` ${resetRel}` : " at 00:00Z"}
            </span>
            <Button
              type="button"
              size="compact"
              emphasis="soft"
              disabled={!connected}
              onClick={() => setEditing((v) => !v)}
            >
              {editing ? "Close" : "Edit limits"}
            </Button>
          </div>
        </div>
      </header>

      <div style={{ padding: 14, display: "flex", flexDirection: "column", gap: 12 }}>
        <div className="sd-diag-grid">
          <div className="sd-diag-tile">
            <span className="sd-coord-cap">Company Daily USD</span>
            <span className="sd-telemetry-val sd-tabular">
              {formatMinorAmount(budgetStatus.company.usd_used_minor, "USD", 6)} /{" "}
              {formatMinorAmount(budgetStatus.company.usd_limit_minor, "USD", 6)}
            </span>
            <Progress label="Company daily USD budget" value={usdPct} max={100} />
          </div>
          <div className="sd-diag-tile">
            <span className="sd-coord-cap">Company Daily Tokens</span>
            <span className="sd-telemetry-val sd-tabular">
              {formatCompactTokens(budgetStatus.company.tokens_used)} /{" "}
              {formatCompactTokens(budgetStatus.company.tokens_limit)}
            </span>
            <Progress label="Company daily token budget" value={tokPct} max={100} />
          </div>
        </div>

        {editing && (
          <div style={{ display: "flex", gap: 10, flexWrap: "wrap", alignItems: "flex-end" }}>
            <TextField
              label="Company USD/day"
              size="compact"
              value={companyUsd}
              onChange={(e) => setCompanyUsd(e.target.value)}
            />
            <TextField
              label="Company M tokens/day"
              size="compact"
              value={companyTokensM}
              onChange={(e) => setCompanyTokensM(e.target.value)}
            />
            <TextField
              label="Default employee USD/day"
              size="compact"
              value={agentUsd}
              onChange={(e) => setAgentUsd(e.target.value)}
            />
            <TextField
              label="Default employee M tokens/day"
              size="compact"
              value={agentTokensM}
              onChange={(e) => setAgentTokensM(e.target.value)}
            />
            <Button
              type="button"
              size="compact"
              emphasis="filled"
              tone="brand"
              disabled={saving || !connected}
              onClick={() => void handleSave()}
            >
              {saving ? "Saving…" : "Save guardrails"}
            </Button>
          </div>
        )}

        {overrides.length > 0 && (
          <div className="sd-table-scroll">
            <table className="sd-data-table">
              <thead>
                <tr>
                  <th scope="col">Employee</th>
                  <th scope="col">Daily USD</th>
                  <th scope="col">Daily Tokens</th>
                  <th scope="col">Override / Status</th>
                </tr>
              </thead>
              <tbody>
                {overrides.map((row) => (
                  <tr key={row.agent_id}>
                    <td className="sd-label">{humanActorName(row.agent_id, data.agents)}</td>
                    <td className="sd-tabular">
                      {formatMinorAmount(row.usd_used_minor, "USD", 6)} /{" "}
                      {formatMinorAmount(row.usd_limit_minor, "USD", 6)}
                    </td>
                    <td className="sd-tabular">
                      {formatCompactTokens(row.tokens_used)} /{" "}
                      {formatCompactTokens(row.tokens_limit)}
                    </td>
                    <td>
                      {row.paused_until_ns ? (
                        <Badge tone="warning">Auto-resumes UTC 00:00</Badge>
                      ) : (
                        <span className="sd-muted-small">
                          Raised by {row.override_by || "Board"}
                          {row.override_reason ? ` · ${row.override_reason}` : ""}
                        </span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </section>
  );
}
