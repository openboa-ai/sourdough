import { Button, EmptyResult, Status } from "@openboa/yogurt";
import { useState } from "react";
import { ConsequenceConfirmDialog } from "../../components/ConsequenceConfirmDialog";
import { useCompany } from "../../state/companyStore";
import { humanActorName } from "../../state/format";

export function AppsOutboxTab() {
  const { connected, client, data, sseState, refreshAll, pushToast } = useCompany();

  const [reconcilingKey, setReconcilingKey] = useState<string | null>(null);
  const [pendingOutboxResolution, setPendingOutboxResolution] = useState<{
    outboxId: string;
    actionName: string;
    idempotencyKey: string;
    outcome: "succeeded" | "failed";
  } | null>(null);
  const offline = !connected || !client;

  const unknownCount = data.outbox.filter((o) => o.state === "outcome_unknown").length;
  const pendingCount = data.outbox.filter(
    (o) => o.state === "pending" || o.state === "dispatching",
  ).length;
  const succeededCount = data.outbox.filter((o) => o.state === "succeeded").length;
  const latestCursorId = data.pulseEvents[0]?.event_id ?? "—";
  const inboundConnectors = data.connectors.filter((c) => c.inbound_mode !== "none");

  const handleReconcile = async (connectorId: string, idempotencyKey: string) => {
    if (!client || !connected) return;
    const conn = data.connectors.find(
      (c) => c.connector_id === connectorId || c.name === connectorId,
    );
    if (!conn) {
      pushToast(`Connector '${connectorId}' is not registered — resolve manually.`);
      return;
    }
    setReconcilingKey(idempotencyKey);
    try {
      const res = await client.reconcileConnector(conn.name, idempotencyKey);
      pushToast(`Reconciled ${conn.name}: ${res.outcome.replace(/_/g, " ")}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Reconciliation failed.");
    } finally {
      setReconcilingKey(null);
    }
  };

  const handleResolveOutboxConfirmed = async () => {
    if (!client || !connected || !pendingOutboxResolution) return;
    const { outboxId, outcome } = pendingOutboxResolution;
    setReconcilingKey(outboxId);
    try {
      await client.resolveOutbox(outboxId, outcome, "Resolved in Apps Outbox & Streams");
      pushToast(`Marked outbox record ${outcome}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not resolve outbox record.");
    } finally {
      setReconcilingKey(null);
    }
  };

  return (
    <div className="sd-system-wide" aria-label="Outbox and inbound streams">
      <div className="sd-kpi-strip">
        <div className="sd-kpi-cell">
          <span className="sd-kpi-label">Unknown holds</span>
          <span className="sd-kpi-val sd-tabular">{unknownCount}</span>
          <span className="sd-muted-small">Require reconcile or manual resolve</span>
        </div>
        <div className="sd-kpi-cell">
          <span className="sd-kpi-label">In-flight outbox</span>
          <span className="sd-kpi-val sd-tabular">{pendingCount}</span>
          <span className="sd-muted-small">{succeededCount} succeeded total</span>
        </div>
        <div className="sd-kpi-cell">
          <span className="sd-kpi-label">Control Plane SSE</span>
          <span className="sd-kpi-val">{sseState.toUpperCase()}</span>
          <span className="sd-muted-small sd-mono">cursor {latestCursorId}</span>
        </div>
        <div className="sd-kpi-cell">
          <span className="sd-kpi-label">Inbound channels</span>
          <span className="sd-kpi-val sd-tabular">{inboundConnectors.length}</span>
          <span className="sd-muted-small">Webhooks &amp; durable SSE streams</span>
        </div>
      </div>

      <section>
        <div className="sd-section-head">
          <span className="sd-section-title">External action outbox ({data.outbox.length})</span>
        </div>

        {data.outbox.length === 0 ? (
          <EmptyResult empty="No outbound external actions recorded yet." />
        ) : (
          <div className="sd-table-scroll">
            <table className="sd-data-table">
              <thead>
                <tr>
                  <th scope="col">Action</th>
                  <th scope="col">Actor</th>
                  <th scope="col">State</th>
                  <th scope="col" data-align="right">
                    Resolution
                  </th>
                </tr>
              </thead>
              <tbody>
                {data.outbox.map((o) => (
                  <tr key={o.outbox_id}>
                    <td>
                      <span className="sd-label sd-mono">{o.action_name}</span>
                      <span className="sd-acct-subcode">{o.idempotency_key}</span>
                    </td>
                    <td>{humanActorName(o.actor_id, data.agents)}</td>
                    <td>
                      <Status
                        tone={
                          o.state === "succeeded"
                            ? "success"
                            : o.state === "outcome_unknown"
                              ? "warning"
                              : o.state === "failed"
                                ? "danger"
                                : "neutral"
                        }
                        label={o.state.replace(/_/g, " ")}
                      />
                    </td>
                    <td data-align="right">
                      {o.state === "outcome_unknown" && (
                        <div className="sd-section-actions" style={{ justifyContent: "flex-end" }}>
                          <Button
                            type="button"
                            emphasis="filled"
                            size="compact"
                            disabled={offline || reconcilingKey === o.idempotency_key}
                            onClick={() => void handleReconcile(o.connector_id, o.idempotency_key)}
                          >
                            Reconcile
                          </Button>
                          <Button
                            type="button"
                            emphasis="quiet"
                            size="compact"
                            disabled={offline || reconcilingKey === o.outbox_id}
                            onClick={() =>
                              setPendingOutboxResolution({
                                outboxId: o.outbox_id,
                                actionName: o.action_name,
                                idempotencyKey: o.idempotency_key,
                                outcome: "succeeded",
                              })
                            }
                          >
                            Mark ok
                          </Button>
                          <Button
                            type="button"
                            emphasis="quiet"
                            tone="danger"
                            size="compact"
                            disabled={offline || reconcilingKey === o.outbox_id}
                            onClick={() =>
                              setPendingOutboxResolution({
                                outboxId: o.outbox_id,
                                actionName: o.action_name,
                                idempotencyKey: o.idempotency_key,
                                outcome: "failed",
                              })
                            }
                          >
                            Mark failed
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

      <section>
        <div className="sd-section-head">
          <span className="sd-section-title">
            Inbound streams &amp; webhook receivers ({inboundConnectors.length})
          </span>
        </div>

        {inboundConnectors.length === 0 ? (
          <EmptyResult empty="No connectors currently subscribe to inbound webhooks or SSE streams." />
        ) : (
          <div className="sd-table-scroll">
            <table className="sd-data-table">
              <thead>
                <tr>
                  <th scope="col">Connector</th>
                  <th scope="col">Inbound Mode</th>
                  <th scope="col">Stream / Receiver Status</th>
                </tr>
              </thead>
              <tbody>
                {inboundConnectors.map((conn) => (
                  <tr key={conn.connector_id}>
                    <td className="sd-label">{conn.name}</td>
                    <td className="sd-mono">{conn.inbound_mode}</td>
                    <td>
                      <Status
                        tone={
                          conn.inbound_mode === "stream"
                            ? conn.stream_status === "connected"
                              ? "success"
                              : "warning"
                            : conn.status === "active"
                              ? "success"
                              : "neutral"
                        }
                        label={
                          conn.inbound_mode === "stream"
                            ? (conn.stream_status ?? "starting")
                            : conn.webhook_secret_present === false &&
                                conn.inbound_mode === "webhook"
                              ? "webhook secret missing"
                              : "listening"
                        }
                      />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {pendingOutboxResolution && (
        <ConsequenceConfirmDialog
          open={Boolean(pendingOutboxResolution)}
          onOpenChange={(open) => {
            if (!open) setPendingOutboxResolution(null);
          }}
          title={`Manually mark "${pendingOutboxResolution.actionName}" as ${pendingOutboxResolution.outcome}?`}
          whatChanges={`Force-transitions outbox record '${pendingOutboxResolution.outboxId}' (${pendingOutboxResolution.idempotencyKey}) to '${pendingOutboxResolution.outcome}' without upstream confirmation.`}
          whatStaysUntouched="Upstream remote state is NOT modified; audit logs record this manual Board override."
          confirmLabel={`Mark ${pendingOutboxResolution.outcome}`}
          tone="danger"
          requireHold
          onConfirm={handleResolveOutboxConfirmed}
        />
      )}
    </div>
  );
}
