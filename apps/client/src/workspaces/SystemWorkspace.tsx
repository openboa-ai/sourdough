import { useEffect, useState } from "react";
import {
  Badge,
  Button,
  Card,
  CodeBlock,
  DataTable,
  EmptyResult,
  Inline,
  List,
  ListRow,
  Notice,
  Stack,
  Tabs,
  Text,
  Textarea,
  type DataColumn,
  type DataRow,
} from "@openboa/yogurt";
import { AdminApiError } from "../api/client";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { useCompany } from "../state/companyStore";
import { formatNsDateTime, humanActorName } from "../state/format";

export function SystemWorkspace() {
  const { client, data, openConnectApp, openAppView, refreshAll, pushToast } = useCompany();

  const [tab, setTab] = useState("settings");
  const [configDraft, setConfigDraft] = useState("");
  const [draftBaseHash, setDraftBaseHash] = useState<string | null>(null);
  const [isDirty, setIsDirty] = useState(false);
  const [configConflict, setConfigConflict] = useState<string | null>(null);
  const [savingConfig, setSavingConfig] = useState(false);

  const [reconcilingKey, setReconcilingKey] = useState<string | null>(null);
  const [pendingRemoveConnector, setPendingRemoveConnector] = useState<string | null>(null);
  const [exportPreview, setExportPreview] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);

  const snapshotHash = data.configSnapshot?.base_hash ?? null;
  const serverChangedWhileDirty = Boolean(
    isDirty && snapshotHash && draftBaseHash && snapshotHash !== draftBaseHash,
  );

  useEffect(() => {
    if (!data.configSnapshot) return;
    if (draftBaseHash === null || (!isDirty && data.configSnapshot.base_hash !== draftBaseHash)) {
      setConfigDraft(JSON.stringify(data.configSnapshot.config, null, 2));
      setDraftBaseHash(data.configSnapshot.base_hash);
      setIsDirty(false);
    }
  }, [data.configSnapshot, draftBaseHash, isDirty]);

  const handleReloadLatestConfig = () => {
    setConfigConflict(null);
    if (data.configSnapshot) {
      setConfigDraft(JSON.stringify(data.configSnapshot.config, null, 2));
      setDraftBaseHash(data.configSnapshot.base_hash);
    }
    setIsDirty(false);
    void refreshAll();
  };

  const handleSaveConfig = async () => {
    if (!client || !data.configSnapshot) return;
    setConfigConflict(null);
    let parsed: Record<string, unknown>;
    try {
      parsed = JSON.parse(configDraft) as Record<string, unknown>;
    } catch {
      pushToast("Settings must be valid JSON.");
      return;
    }
    setSavingConfig(true);
    try {
      const updated = await client.patchConfig({
        patch: parsed,
        base_hash: draftBaseHash ?? data.configSnapshot.base_hash,
      });
      setConfigDraft(JSON.stringify(updated.config, null, 2));
      setDraftBaseHash(updated.base_hash);
      setIsDirty(false);
      pushToast("Saved company settings.");
      await refreshAll();
    } catch (err) {
      if (err instanceof AdminApiError && err.status === 409) {
        setConfigConflict(
          "Company settings were updated elsewhere while you were editing. Reload the latest values before saving again.",
        );
      } else {
        pushToast(err instanceof Error ? err.message : "Could not save settings.");
      }
    } finally {
      setSavingConfig(false);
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

  const handleExport = async () => {
    if (!client) return;
    setExporting(true);
    try {
      const bundle = await client.exportBundle();
      setExportPreview(JSON.stringify(bundle, null, 2));
      pushToast("Generated secret-free backup bundle.");
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Backup export failed.");
    } finally {
      setExporting(false);
    }
  };

  const auditColumns: DataColumn[] = [
    { id: "time", label: "Time" },
    { id: "actor", label: "Actor" },
    { id: "action", label: "Action" },
    { id: "resource", label: "Resource" },
    { id: "outcome", label: "Outcome" },
  ];

  const auditRows: DataRow[] = data.auditEntries.slice(0, 60).map((e) => ({
    id: e.audit_id,
    cells: {
      time: <span className="sd-tabular">{formatNsDateTime(e.occurred_at_ns)}</span>,
      actor: humanActorName(e.actor_id, data.agents),
      action: e.action,
      resource: e.resource,
      outcome: (
        <Badge tone={e.outcome === "allowed" ? "success" : "danger"} dot={false}>
          {e.outcome}
        </Badge>
      ),
    },
  }));

  const settingsPanel = (
    <Card
      title="Company Settings"
      description="Changes are guarded against concurrent updates to keep operations consistent."
    >
      <Stack gap={12}>
        {(configConflict || serverChangedWhileDirty) && (
          <Notice
            tone="warning"
            title="Settings changed while editing"
            action={
              <Button size="compact" emphasis="soft" onClick={handleReloadLatestConfig}>
                Reload latest
              </Button>
            }
          >
            {configConflict ??
              "Newer company settings were saved on the server. Your unsaved edits are preserved until you reload."}
          </Notice>
        )}

        {data.configSnapshot && Object.keys(data.configSnapshot.env_overrides).length > 0 && (
          <Notice tone="brand" title="Environment overrides active">
            Locked by host environment: {Object.keys(data.configSnapshot.env_overrides).join(", ")}.
          </Notice>
        )}

        <Textarea
          label="Configuration"
          rows={14}
          value={configDraft}
          onChange={(e) => {
            setConfigDraft(e.target.value);
            setIsDirty(true);
          }}
        />
        <Inline justify="end">
          <Button
            emphasis="filled"
            tone="brand"
            pending={savingConfig}
            onClick={() => void handleSaveConfig()}
          >
            Save settings
          </Button>
        </Inline>
      </Stack>
    </Card>
  );

  const appsPanel = (
    <Stack gap={16}>
      <Card
        title="Connected External Apps"
        description="Managed securely by Sourdough with scoped credentials and environment isolation."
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
            {data.connectors.map((c) => (
              <ListRow
                key={c.connector_id}
                title={c.name}
                description={`${c.adapter_type} · ${c.views.length} live view(s)`}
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
            ))}
          </List>
        )}
      </Card>

      <Card
        title="External Action Outbox"
        description="Idempotent outbound delivery log with safe status reconciliation."
      >
        {data.outbox.length === 0 ? (
          <EmptyResult empty="No outbound external actions recorded yet." />
        ) : (
          <List label="Outbox records" divided>
            {data.outbox.map((o) => (
              <ListRow
                key={o.outbox_id}
                title={o.action_name}
                description={`${humanActorName(o.actor_id, data.agents)}${o.external_ref_id ? ` · ref ${o.external_ref_id}` : ""}`}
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
                    <Button
                      size="compact"
                      emphasis="filled"
                      tone="brand"
                      pending={reconcilingKey === o.idempotency_key}
                      onClick={() => void handleReconcile(o.connector_id, o.idempotency_key)}
                    >
                      Reconcile
                    </Button>
                  ) : undefined
                }
              />
            ))}
          </List>
        )}
      </Card>
    </Stack>
  );

  const auditPanel = (
    <Card
      title="Security & Governance Audit Log"
      description="Append-only record of every company action, review decision, and policy decision."
    >
      {auditRows.length === 0 ? (
        <EmptyResult empty="No audit entries recorded yet." />
      ) : (
        <div className="sd-table-scroll">
          <DataTable caption="Audit log" columns={auditColumns} rows={auditRows} />
        </div>
      )}
    </Card>
  );

  const backupPanel = (
    <Card
      title="Portable Company Export"
      description="Generate a secret-free snapshot of company structure, policies, and records."
      headerAction={
        <Button
          size="compact"
          emphasis="filled"
          tone="brand"
          pending={exporting}
          onClick={() => void handleExport()}
        >
          Generate backup
        </Button>
      }
    >
      {exportPreview ? (
        <CodeBlock code={exportPreview} language="json" />
      ) : (
        <Text variant="help">
          Credentials and private API secrets are automatically excluded from backup bundles.
        </Text>
      )}
    </Card>
  );

  return (
    <div className="sd-stage-inner">
      <Tabs
        label="System settings sections"
        presentation="underline"
        value={tab}
        onValueChange={setTab}
        items={[
          { id: "settings", label: "Settings", panel: settingsPanel },
          { id: "apps", label: "Connected Apps & Outbox", panel: appsPanel },
          { id: "audit", label: "Audit Log", panel: auditPanel },
          { id: "backup", label: "Backup & Export", panel: backupPanel },
        ]}
      />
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
    </div>
  );
}
