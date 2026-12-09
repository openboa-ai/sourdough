import { Badge, Button, Progress, Status, TextField } from "@openboa/yogurt";
import { useState } from "react";
import type { BudgetStatusSnapshot } from "../../api/types";
import { useCompany } from "../../state/companyStore";
import {
  formatCompactTokens,
  formatFutureRelativeNs,
  formatMinorAmount,
  humanActorName,
} from "../../state/format";
import styles from "./finance.module.css";

interface GuardrailsDraft {
  companyUsd: string;
  companyTokensM: string;
  agentUsd: string;
  agentTokensM: string;
}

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

function draftFromBudgetStatus(budgetStatus: BudgetStatusSnapshot): GuardrailsDraft {
  return {
    companyUsd: formatMillionsDraft(budgetStatus.company.usd_limit_minor),
    companyTokensM: formatMillionsDraft(budgetStatus.company.tokens_limit),
    agentUsd: formatMillionsDraft(budgetStatus.defaults.agent_daily_usd_minor),
    agentTokensM: formatMillionsDraft(budgetStatus.defaults.agent_daily_tokens),
  };
}

export function BudgetGuardrailsCard({
  budgetStatus,
}: {
  budgetStatus: BudgetStatusSnapshot | null | undefined;
}) {
  const { client, connected, data, refreshAll, pushToast } = useCompany();
  const [draft, setDraft] = useState<GuardrailsDraft | null>(null);
  const [saving, setSaving] = useState(false);

  if (!budgetStatus) return null;

  const editing = draft !== null;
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

  const handleToggleEdit = () => {
    setDraft((current) => (current ? null : draftFromBudgetStatus(budgetStatus)));
  };

  const handleSave = async () => {
    if (!client || !connected || !data.configSnapshot || !draft) return;
    const cUsd = parseNonNegativeLimit(draft.companyUsd);
    const cTok = parseNonNegativeLimit(draft.companyTokensM);
    const aUsd = parseNonNegativeLimit(draft.agentUsd);
    const aTok = parseNonNegativeLimit(draft.agentTokensM);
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
      setDraft(null);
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
          <div className="sd-row-8">
            <span>Daily Budget Guardrails</span>
            <Status
              tone={budgetStatus.enabled ? "success" : "neutral"}
              label={budgetStatus.enabled ? "Active" : "Disabled"}
            />
          </div>
          <div className="sd-row-8">
            <span className="sd-muted-small sd-tabular">
              UTC reset{resetRel ? ` ${resetRel}` : " at 00:00Z"}
            </span>
            <Button
              type="button"
              size="compact"
              emphasis="soft"
              disabled={!connected}
              onClick={handleToggleEdit}
            >
              {editing ? "Close" : "Edit limits"}
            </Button>
          </div>
        </div>
      </header>

      <div className="sd-p-14 sd-stack-12">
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

        {draft && (
          <div className={styles.guardrailsFormRow}>
            <TextField
              label="Company USD/day"
              size="compact"
              value={draft.companyUsd}
              onChange={(e) =>
                setDraft((prev) => (prev ? { ...prev, companyUsd: e.target.value } : prev))
              }
            />
            <TextField
              label="Company M tokens/day"
              size="compact"
              value={draft.companyTokensM}
              onChange={(e) =>
                setDraft((prev) => (prev ? { ...prev, companyTokensM: e.target.value } : prev))
              }
            />
            <TextField
              label="Default employee USD/day"
              size="compact"
              value={draft.agentUsd}
              onChange={(e) =>
                setDraft((prev) => (prev ? { ...prev, agentUsd: e.target.value } : prev))
              }
            />
            <TextField
              label="Default employee M tokens/day"
              size="compact"
              value={draft.agentTokensM}
              onChange={(e) =>
                setDraft((prev) => (prev ? { ...prev, agentTokensM: e.target.value } : prev))
              }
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
