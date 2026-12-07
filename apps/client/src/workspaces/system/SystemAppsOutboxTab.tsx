import { useState } from "react";
import { Button, EmptyResult, Status } from "@openboa/yogurt";
import { openExternalUrl } from "../../api/desktopBridge";
import { ConsequenceConfirmDialog } from "../../components/ConsequenceConfirmDialog";
import { useCompany } from "../../state/companyStore";
import { humanActorName } from "../../state/format";

export function SystemAppsOutboxTab() {
  const {
    client,
    data,
    openConnectApp,
    openAppSettings,
    openAppView,
    refreshAll,
    pushToast,
  } = useCompany();

  const [reconcilingKey, setReconcilingKey] = useState<string | null>(null);
  const [pendingRemoveConnector, setPendingRemoveConnector] = useState<string | null>(null);

  const handleStartOauth = async (name: string) => {
    if (!client) return;
    try {
      const redirectUri = `${window.location.origin}/oauth/callback?connector=${encodeURIComponent(name)}`;
      const res = await client.startConnectorOauth(name, redirectUri);
      await openExternalUrl(res.authorize_url);
      pushToast(`Opened OAuth authorization for '${name}'.`);
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not start OAuth flow.");
    }
  };

  const handleConnectorOp = async (name: string, op: "test" | "sync" | "delete") => {
    if (!client) return;
    try {
      if (op === "test") {
        const res = await client.testConnector(name);
        pushToast(`${name}: ${res.ok ? "Connected" : "Issue"} (${res.detail})`);
      } else if (op === "sync") {
        const res = await client.syncConnector(name);
        pushToast(`Synced ${name}: ${res.actions.length} action(s) verified.`);
      } else {
        await client.deleteConnector(name);
        pushToast(`Disconnected '${name}'.`);
      }
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : `Could not ${op} '${name}'.`);
    }
  };

  const handleReconcile = async (connectorId: string, idempotencyKey: string) => {
    if (!client) return;
    const conn = data.connectors.find((c) => c.connector_id === connectorId);
    if (!conn) return;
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

  const handleResolveOutbox = async (outboxId: string, outcome: "succeeded" | "failed") => {
    if (!client) return;
    setReconcilingKey(outboxId);
    try {
      await client.resolveOutbox(outboxId, outcome, "Resolved in System Outbox");
      pushToast(`Marked outbox record ${outcome}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not resolve outbox record.");
    } finally {
      setReconcilingKey(null);
    }
  };

  return (
    <div className="sd-system-wide">
      <section>
        <div className="sd-section-head">
          <span className="sd-section-title">
            Connected external apps ({data.connectors.length})
          </span>
          <Button
            type="button"
            emphasis="filled"
            size="compact"
            onClick={openConnectApp}
          >
            Connect app
          </Button>
        </div>

        {data.connectors.length === 0 ? (
          <EmptyResult empty="No external apps connected yet." />
        ) : (
          <div className="sd-table-scroll">
            <table className="sd-data-table">
              <thead>
                <tr>
                  <th scope="col">App</th>
                  <th scope="col">Environment</th>
                  <th scope="col">Status</th>
                  <th scope="col" data-align="right">Actions</th>
                </tr>
              </thead>
              <tbody>
                {data.connectors.map((c) => {
                  const cat = data.catalog.find((a) => a.adapter_type === c.adapter_type);
                  return (
                    <tr key={c.connector_id}>
                      <td>
                        <span className="sd-label">{c.name}</span>
                        <span className="sd-acct-subcode">
                          {c.adapter_type} · {c.auth_kind} · {c.views.length} view(s)
                        </span>
                      </td>
                      <td>
                        <Status
                          tone={
                            c.environment === "live"
                              ? "danger"
                              : c.environment === "test"
                                ? "warning"
                                : "neutral"
                          }
                          label={c.environment}
                        />
                      </td>
                      <td>
                        <Status
                          tone={c.status === "active" ? "success" : "neutral"}
                          label={c.status}
                        />
                      </td>
                      <td data-align="right">
                        <div className="sd-section-actions" style={{ justifyContent: "flex-end" }}>
                          {c.views.length > 0 && (
                            <Button
                              type="button"
                              emphasis="quiet"
                              size="compact"
                              onClick={() => openAppView(c.name, c.views[0].view_id)}
                            >
                              Open
                            </Button>
                          )}
                          <Button
                            type="button"
                            emphasis="quiet"
                            size="compact"
                            onClick={() => openAppSettings(c.name)}
                          >
                            Configure
                          </Button>
                          {(c.auth_kind === "oauth2" || cat?.oauth_config) && (
                            <Button
                              type="button"
                              emphasis="quiet"
                              size="compact"
                              onClick={() => void handleStartOauth(c.name)}
                            >
                              Authorize
                            </Button>
                          )}
                          <Button
                            type="button"
                            emphasis="quiet"
                            size="compact"
                            onClick={() => void handleConnectorOp(c.name, "test")}
                          >
                            Test
                          </Button>
                          <Button
                            type="button"
                            emphasis="quiet"
                            size="compact"
                            onClick={() => void handleConnectorOp(c.name, "sync")}
                          >
                            Sync
                          </Button>
                          <Button
                            type="button"
                            emphasis="quiet"
                            tone="danger"
                            size="compact"
                            onClick={() => setPendingRemoveConnector(c.name)}
                          >
                            Remove
                          </Button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <section>
        <div className="sd-section-head">
          <span className="sd-section-title">
            External action outbox ({data.outbox.length})
          </span>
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
                  <th scope="col" data-align="right">Resolution</th>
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
                            disabled={reconcilingKey === o.idempotency_key}
                            onClick={() => void handleReconcile(o.connector_id, o.idempotency_key)}
                          >
                            Reconcile
                          </Button>
                          <Button
                            type="button"
                            emphasis="quiet"
                            size="compact"
                            disabled={reconcilingKey === o.outbox_id}
                            onClick={() => void handleResolveOutbox(o.outbox_id, "succeeded")}
                          >
                            Mark ok
                          </Button>
                          <Button
                            type="button"
                            emphasis="quiet"
                            tone="danger"
                            size="compact"
                            disabled={reconcilingKey === o.outbox_id}
                            onClick={() => void handleResolveOutbox(o.outbox_id, "failed")}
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

      {pendingRemoveConnector && (
        <ConsequenceConfirmDialog
          open={Boolean(pendingRemoveConnector)}
          onOpenChange={(open) => {
            if (!open) setPendingRemoveConnector(null);
          }}
          title={`Remove "${pendingRemoveConnector}" connector?`}
          whatChanges={`Unregisters '${pendingRemoveConnector}' and blocks further outbound calls through it.`}
          whatStaysUntouched="Historical ledger entries, audit logs, and /repo commits remain intact."
          confirmLabel="Remove connector"
          tone="danger"
          onConfirm={() => handleConnectorOp(pendingRemoveConnector, "delete")}
        />
      )}
    </div>
  );
}
