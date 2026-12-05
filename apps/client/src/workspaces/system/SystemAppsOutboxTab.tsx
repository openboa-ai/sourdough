import { useState } from "react";
import {
  Badge,
  Button,
  ButtonGroup,
  Card,
  EmptyResult,
  Inline,
  List,
  ListRow,
  Select,
  Sheet,
  Stack,
  TextField,
} from "@openboa/yogurt";
import { openExternalUrl } from "../../api/desktopBridge";
import type { ConnectorItem } from "../../api/types";
import { ConsequenceConfirmDialog } from "../../components/ConsequenceConfirmDialog";
import { SchemaFormFields } from "../../external/SchemaFormFields";
import { useCompany } from "../../state/companyStore";
import { humanActorName } from "../../state/format";

export function SystemAppsOutboxTab() {
  const { client, data, openConnectApp, openAppView, refreshAll, pushToast } = useCompany();

  const [editingConn, setEditingConn] = useState<ConnectorItem | null>(null);
  const [editEnv, setEditEnv] = useState<"sandbox" | "test" | "live">("sandbox");
  const [editStatus, setEditStatus] = useState<"active" | "disabled">("active");
  const [editHosts, setEditHosts] = useState("");
  const [editConfig, setEditConfig] = useState<Record<string, unknown>>({});
  const [savingConn, setSavingConn] = useState(false);

  const [reconcilingKey, setReconcilingKey] = useState<string | null>(null);
  const [pendingRemoveConnector, setPendingRemoveConnector] = useState<string | null>(null);

  const openEditConnector = (conn: ConnectorItem) => {
    setEditingConn(conn);
    setEditEnv(conn.environment);
    setEditStatus(conn.status === "disabled" ? "disabled" : "active");
    const hosts = Array.isArray(conn.call_policy?.allowed_hosts)
      ? (conn.call_policy?.allowed_hosts as string[]).join(", ")
      : "";
    setEditHosts(hosts);
    setEditConfig(conn.config ?? {});
  };

  const handleSaveConnectorPatch = async () => {
    if (!client || !editingConn) return;
    setSavingConn(true);
    try {
      const hosts = editHosts
        .split(/[,\s]+/)
        .map((h) => h.trim())
        .filter(Boolean);
      await client.patchConnector(editingConn.name, {
        environment: editEnv,
        status: editStatus,
        config: editConfig,
        call_policy: { ...(editingConn.call_policy ?? {}), allowed_hosts: hosts },
      });
      pushToast(`Updated '${editingConn.name}' without disconnecting.`);
      setEditingConn(null);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not update connector.");
    } finally {
      setSavingConn(false);
    }
  };

  const handleStartOauth = async (name: string) => {
    if (!client) return;
    try {
      const res = await client.startConnectorOauth(name);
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

  const editingCatalog = editingConn
    ? data.catalog.find((c) => c.adapter_type === editingConn.adapter_type) ?? null
    : null;

  return (
    <Stack gap={16}>
      <Card
        title="Connected External Apps"
        description="Managed securely by Sourdough with scoped credentials, non-destructive editing, and environment isolation."
        headerAction={
          <Button size="compact" emphasis="filled" tone="brand" onClick={openConnectApp}>
            Connect app
          </Button>
        }
      >
        {data.connectors.length === 0 ? (
          <EmptyResult empty="No external apps connected yet." />
        ) : (
          <List label="Connected apps" divided>
            {data.connectors.map((c) => {
              const cat = data.catalog.find((a) => a.adapter_type === c.adapter_type);
              return (
                <ListRow
                  key={c.connector_id}
                  title={c.name}
                  description={`${c.adapter_type} · ${c.auth_kind} · ${c.views.length} live view(s)`}
                  trailing={
                    <Badge
                      tone={
                        c.environment === "live"
                          ? "danger"
                          : c.environment === "test"
                            ? "warning"
                            : "neutral"
                      }
                      dot={false}
                    >
                      {c.environment}
                    </Badge>
                  }
                  actions={
                    <Inline gap={6}>
                      {c.views.length > 0 && (
                        <Button
                          size="compact"
                          emphasis="soft"
                          onClick={() => openAppView(c.name, c.views[0].view_id)}
                        >
                          Open
                        </Button>
                      )}
                      <Button
                        size="compact"
                        emphasis="quiet"
                        onClick={() => openEditConnector(c)}
                      >
                        Edit
                      </Button>
                      {cat?.oauth_config && (
                        <Button
                          size="compact"
                          emphasis="quiet"
                          onClick={() => void handleStartOauth(c.name)}
                        >
                          Authorize
                        </Button>
                      )}
                      <Button
                        size="compact"
                        emphasis="quiet"
                        onClick={() => void handleConnectorOp(c.name, "test")}
                      >
                        Test
                      </Button>
                      <Button
                        size="compact"
                        emphasis="quiet"
                        onClick={() => void handleConnectorOp(c.name, "sync")}
                      >
                        Sync
                      </Button>
                      <Button
                        size="compact"
                        emphasis="quiet"
                        tone="danger"
                        onClick={() => setPendingRemoveConnector(c.name)}
                      >
                        Remove
                      </Button>
                    </Inline>
                  }
                />
              );
            })}
          </List>
        )}
      </Card>

      <Card
        title="External Action Outbox"
        description="Idempotent outbound delivery log with safe reconciliation and Board terminal resolution."
      >
        {data.outbox.length === 0 ? (
          <EmptyResult empty="No outbound external actions recorded yet." />
        ) : (
          <List label="Outbox records" divided>
            {data.outbox.map((o) => (
              <ListRow
                key={o.outbox_id}
                title={o.action_name}
                description={`${humanActorName(o.actor_id, data.agents)}${o.external_ref_id ? ` · ref ${o.external_ref_id}` : ""}${o.error_code ? ` · ${o.error_code}` : ""}`}
                trailing={
                  <Badge
                    tone={
                      o.state === "succeeded"
                        ? "success"
                        : o.state === "outcome_unknown"
                          ? "warning"
                          : o.state === "failed"
                            ? "danger"
                            : "neutral"
                    }
                    dot={false}
                  >
                    {o.state.replace(/_/g, " ")}
                  </Badge>
                }
                actions={
                  o.state === "outcome_unknown" ? (
                    <Inline gap={6}>
                      <Button
                        size="compact"
                        emphasis="quiet"
                        disabled={reconcilingKey === o.outbox_id}
                        onClick={() => void handleResolveOutbox(o.outbox_id, "failed")}
                      >
                        Resolve failed
                      </Button>
                      <Button
                        size="compact"
                        emphasis="soft"
                        disabled={reconcilingKey === o.outbox_id}
                        onClick={() => void handleResolveOutbox(o.outbox_id, "succeeded")}
                      >
                        Resolve succeeded
                      </Button>
                      <Button
                        size="compact"
                        emphasis="filled"
                        tone="brand"
                        pending={reconcilingKey === o.idempotency_key}
                        onClick={() => void handleReconcile(o.connector_id, o.idempotency_key)}
                      >
                        Reconcile
                      </Button>
                    </Inline>
                  ) : undefined
                }
              />
            ))}
          </List>
        )}
      </Card>

      <Sheet
        open={editingConn !== null}
        onOpenChange={(open) => {
          if (!open) setEditingConn(null);
        }}
        title={editingConn ? `Edit "${editingConn.name}"` : "Edit app"}
        description="Update environment, outbound host allowlist, or adapter settings non-destructively."
      >
        {editingConn && (
          <Stack gap={16}>
            <Select
              label="Environment"
              value={editEnv}
              onValueChange={(v) => setEditEnv(v as "sandbox" | "test" | "live")}
              options={[
                { id: "sandbox", label: "Sandbox" },
                { id: "test", label: "Test / staging" },
                { id: "live", label: "Live production" },
              ]}
            />
            <Select
              label="Status"
              value={editStatus}
              onValueChange={(v) => setEditStatus(v as "active" | "disabled")}
              options={[
                { id: "active", label: "Active" },
                { id: "disabled", label: "Disabled" },
              ]}
            />
            <TextField
              label="Allowed outbound hosts"
              placeholder="api.example.com, hooks.example.com"
              value={editHosts}
              onChange={(e) => setEditHosts(e.target.value)}
            />
            {editingCatalog && (
              <SchemaFormFields
                schema={editingCatalog.config_schema}
                values={editConfig}
                onChange={setEditConfig}
              />
            )}
            <ButtonGroup label="Edit connector actions" justify="end">
              <Button emphasis="quiet" onClick={() => setEditingConn(null)}>
                Cancel
              </Button>
              <Button
                emphasis="filled"
                tone="brand"
                pending={savingConn}
                onClick={() => void handleSaveConnectorPatch()}
              >
                Save app settings
              </Button>
            </ButtonGroup>
          </Stack>
        )}
      </Sheet>

      <ConsequenceConfirmDialog
        open={pendingRemoveConnector !== null}
        onOpenChange={(open) => {
          if (!open) setPendingRemoveConnector(null);
        }}
        title={
          pendingRemoveConnector
            ? `Disconnect "${pendingRemoveConnector}"?`
            : "Disconnect external app?"
        }
        whatChanges={
          pendingRemoveConnector
            ? `Removes "${pendingRemoveConnector}" from sidebar Apps and revokes employee access to its external actions.`
            : "Removes this external app and revokes employee access to its external actions."
        }
        whatStaysUntouched="Historical outbox receipts, financial ledger entries, and stored secret vault keys remain intact."
        confirmLabel="Remove app"
        tone="danger"
        onConfirm={async () => {
          if (!pendingRemoveConnector) return;
          const target = pendingRemoveConnector;
          setPendingRemoveConnector(null);
          await handleConnectorOp(target, "delete");
        }}
      />
    </Stack>
  );
}
