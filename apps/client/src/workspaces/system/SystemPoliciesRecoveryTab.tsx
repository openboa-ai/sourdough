import { useState } from "react";
import { Badge, Button, EmptyResult, Status } from "@openboa/yogurt";
import { useCompany } from "../../state/companyStore";
import { formatNsDateTime, humanActorName } from "../../state/format";

export function SystemPoliciesRecoveryTab() {
  const { client, data, refreshAll, pushToast } = useCompany();
  const [busyInboxId, setBusyInboxId] = useState<string | null>(null);

  const handleInboxOp = async (itemId: string, op: "retry" | "cancel") => {
    if (!client) return;
    setBusyInboxId(itemId);
    try {
      if (op === "retry") {
        await client.retryInbox(itemId);
        pushToast("Re-queued inbox item.");
      } else {
        await client.cancelInbox(itemId);
        pushToast("Cancelled inbox item.");
      }
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not update inbox item.");
    } finally {
      setBusyInboxId(null);
    }
  };

  const activeAlerts = data.overview?.active_alerts ?? [];

  return (
    <div className="sd-system-wide">
      {activeAlerts.length > 0 && (
        <section>
          <div className="sd-section-head">
            <span className="sd-section-title">
              Active operational alerts ({activeAlerts.length})
            </span>
          </div>
          <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
            {activeAlerts.map((al, idx) => (
              <div
                key={`${al.kind}-${al.resource_ref}-${idx}`}
                className="sd-policy-rule-row"
                style={{ justifyContent: "space-between", padding: "10px 14px" }}
              >
                <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
                  <Badge tone={al.severity === "danger" ? "danger" : "warning"}>
                    {al.kind.replace(/_/g, " ")}
                  </Badge>
                  <span className="sd-mono">{al.resource_ref}</span>
                  <span>{al.summary}</span>
                </div>
              </div>
            ))}
          </div>
        </section>
      )}

      <section>
        <div className="sd-section-head">
          <span className="sd-section-title">
            Governance policies &amp; rules ({data.policies.length})
          </span>
        </div>

        {data.policies.length === 0 ? (
          <EmptyResult empty="No dynamic policies configured yet." />
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
            {data.policies.map((p) => (
              <div key={p.policy_id} className="sd-settings-section">
                <header className="sd-settings-section-head">
                  <div className="sd-attention-top">
                    <span>
                      {p.name} <span className="sd-muted-small">v{p.version}</span>
                    </span>
                    <span className="sd-muted-small sd-tabular">
                      {(p.statements ?? []).length} rule(s)
                    </span>
                  </div>
                </header>
                {(p.statements ?? []).length === 0 ? (
                  <div style={{ padding: "12px 16px" }}>
                    <span className="sd-muted-small">{p.description || "No statements."}</span>
                  </div>
                ) : (
                  (p.statements ?? []).map((st) => (
                    <div key={st.statement_id} className="sd-policy-rule-row">
                      <Badge tone={st.effect === "allow" ? "success" : "danger"}>
                        {st.effect}
                      </Badge>
                      <span className="sd-mono">{st.action_pattern}</span>
                      <span className="sd-muted-small">on</span>
                      <span className="sd-mono">{st.resource_pattern}</span>
                    </div>
                  ))
                )}
              </div>
            ))}
          </div>
        )}
      </section>

      <section>
        <div className="sd-section-head">
          <span className="sd-section-title">
            Wake queue &amp; dead-letter recovery ({data.inboxItems.length})
          </span>
        </div>

        {data.inboxItems.length === 0 ? (
          <EmptyResult empty="Wake queue is completely empty." />
        ) : (
          <div className="sd-table-scroll">
            <table className="sd-data-table">
              <thead>
                <tr>
                  <th scope="col">Employee &amp; Topic</th>
                  <th scope="col">Attempts</th>
                  <th scope="col">Updated</th>
                  <th scope="col">State</th>
                  <th scope="col" data-align="right">Recovery</th>
                </tr>
              </thead>
              <tbody>
                {data.inboxItems.slice(0, 30).map((it) => (
                  <tr key={it.item_id}>
                    <td>
                      <span className="sd-label">
                        {humanActorName(it.agent_id, data.agents)}
                      </span>
                      <span className="sd-acct-subcode">
                        {it.topic}
                        {it.last_error ? ` · ${it.last_error}` : ""}
                      </span>
                    </td>
                    <td className="sd-tabular">{it.attempt_count}</td>
                    <td className="sd-tabular">{formatNsDateTime(it.updated_at_ns)}</td>
                    <td>
                      <Status
                        tone={
                          it.state === "dead_letter"
                            ? "danger"
                            : it.state === "running"
                              ? "brand"
                              : it.state === "done"
                                ? "success"
                                : "neutral"
                        }
                        label={it.state.replace(/_/g, " ")}
                      />
                    </td>
                    <td data-align="right">
                      {(it.state === "dead_letter" || it.state === "queued") && (
                        <div className="sd-section-actions" style={{ justifyContent: "flex-end" }}>
                          <Button
                            type="button"
                            emphasis="quiet"
                            size="compact"
                            disabled={busyInboxId === it.item_id}
                            onClick={() => void handleInboxOp(it.item_id, "retry")}
                          >
                            Retry
                          </Button>
                          <Button
                            type="button"
                            emphasis="quiet"
                            tone="danger"
                            size="compact"
                            disabled={busyInboxId === it.item_id}
                            onClick={() => void handleInboxOp(it.item_id, "cancel")}
                          >
                            Cancel
                          </Button>
                        </div>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
