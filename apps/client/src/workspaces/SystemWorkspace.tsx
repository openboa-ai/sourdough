import { useEffect, useMemo, useState } from "react";
import {
  Badge,
  Button,
  ButtonGroup,
  Card,
  CodeBlock,
  DataTable,
  DisclosureRow,
  EmptyResult,
  Inline,
  List,
  ListRow,
  Notice,
  SegmentedControl,
  Select,
  Sheet,
  Stack,
  Surface,
  Tabs,
  Text,
  TextField,
  Textarea,
  type DataColumn,
  type DataRow,
} from "@openboa/yogurt";
import { AdminApiError } from "../api/client";
import { openExternalUrl } from "../api/desktopBridge";
import type { BackendHealthEntry, ConnectorItem } from "../api/types";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { SchemaFormFields } from "../external/SchemaFormFields";
import { useCompany } from "../state/companyStore";
import { formatNsDateTime, humanActorName } from "../state/format";

export function SystemWorkspace() {
  const {
    client,
    data,
    openConnectApp,
    openAppView,
    loadMoreAudit,
    refreshAll,
    pushToast,
  } = useCompany();

  const [tab, setTab] = useState("settings");
  const [configObj, setConfigObj] = useState<Record<string, unknown>>({});
  const [configDraft, setConfigDraft] = useState("");
  const [draftBaseHash, setDraftBaseHash] = useState<string | null>(null);
  const [replacePaths, setReplacePaths] = useState<string[]>([]);
  const [isDirty, setIsDirty] = useState(false);
  const [configConflict, setConfigConflict] = useState<string | null>(null);
  const [savingConfig, setSavingConfig] = useState(false);

  // Connector non-destructive PATCH editor state
  const [editingConn, setEditingConn] = useState<ConnectorItem | null>(null);
  const [editEnv, setEditEnv] = useState<"sandbox" | "test" | "live">("sandbox");
  const [editStatus, setEditStatus] = useState<"active" | "disabled">("active");
  const [editHosts, setEditHosts] = useState("");
  const [editConfig, setEditConfig] = useState<Record<string, unknown>>({});
  const [savingConn, setSavingConn] = useState(false);

  const [reconcilingKey, setReconcilingKey] = useState<string | null>(null);
  const [busyInboxId, setBusyInboxId] = useState<string | null>(null);
  const [pendingRemoveConnector, setPendingRemoveConnector] = useState<string | null>(null);
  const [exportPreview, setExportPreview] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);

  // Audit filter & search
  const [auditOutcome, setAuditOutcome] = useState<"all" | "denied" | "allowed" | "error">("all");
  const [auditQuery, setAuditQuery] = useState("");

  const snapshotHash = data.configSnapshot?.base_hash ?? null;
  const serverChangedWhileDirty = Boolean(
    isDirty && snapshotHash && draftBaseHash && snapshotHash !== draftBaseHash,
  );

  useEffect(() => {
    if (!data.configSnapshot) return;
    if (draftBaseHash === null || (!isDirty && data.configSnapshot.base_hash !== draftBaseHash)) {
      setConfigObj(data.configSnapshot.config);
      setConfigDraft(JSON.stringify(data.configSnapshot.config, null, 2));
      setDraftBaseHash(data.configSnapshot.base_hash);
      setReplacePaths([]);
      setIsDirty(false);
    }
  }, [data.configSnapshot, draftBaseHash, isDirty]);

  const handleReloadLatestConfig = () => {
    setConfigConflict(null);
    if (data.configSnapshot) {
      setConfigObj(data.configSnapshot.config);
      setConfigDraft(JSON.stringify(data.configSnapshot.config, null, 2));
      setDraftBaseHash(data.configSnapshot.base_hash);
    }
    setReplacePaths([]);
    setIsDirty(false);
    void refreshAll();
  };

  const handleSaveConfig = async (useLatestHash = false) => {
    if (!client || !data.configSnapshot) return;
    setConfigConflict(null);
    let parsed: Record<string, unknown>;
    try {
      parsed = JSON.parse(configDraft) as Record<string, unknown>;
    } catch {
      pushToast("Settings JSON is invalid.");
      return;
    }
    setSavingConfig(true);
    try {
      const updated = await client.patchConfig({
        patch: parsed,
        base_hash: useLatestHash
          ? data.configSnapshot.base_hash
          : draftBaseHash ?? data.configSnapshot.base_hash,
        replace_paths: replacePaths.length > 0 ? replacePaths : undefined,
      });
      setConfigObj(updated.config);
      setConfigDraft(JSON.stringify(updated.config, null, 2));
      setDraftBaseHash(updated.base_hash);
      setReplacePaths([]);
      setIsDirty(false);
      pushToast("Saved company settings.");
      await refreshAll();
    } catch (err) {
      if (err instanceof AdminApiError && err.status === 409) {
        setConfigConflict(
          "Company settings changed on the server while you were editing. Compare your changes against the latest server configuration below.",
        );
        await refreshAll();
      } else {
        pushToast(err instanceof Error ? err.message : "Could not save settings.");
      }
    } finally {
      setSavingConfig(false);
    }
  };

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

  const handleDownloadExport = () => {
    if (!exportPreview) return;
    const blob = new Blob([exportPreview], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `sourdough-backup-${data.status?.instance_id ?? "company"}.json`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const healthEntries = useMemo(() => {
    const raw = data.configSnapshot?.backend_health ?? {};
    return Object.entries(raw)
      .filter(([, v]) => v && typeof v === "object" && "ok" in (v as Record<string, unknown>))
      .map(([k, v]) => [k, v as BackendHealthEntry] as const);
  }, [data.configSnapshot]);

  const filteredAudit = useMemo(() => {
    const q = auditQuery.trim().toLowerCase();
    return data.auditEntries.filter((e) => {
      if (auditOutcome !== "all" && e.outcome !== auditOutcome) return false;
      if (!q) return true;
      return (
        e.actor_id.toLowerCase().includes(q) ||
        e.action.toLowerCase().includes(q) ||
        e.resource.toLowerCase().includes(q) ||
        e.reason_code.toLowerCase().includes(q)
      );
    });
  }, [data.auditEntries, auditOutcome, auditQuery]);

  const auditColumns: DataColumn[] = [
    { id: "time", label: "Time" },
    { id: "actor", label: "Actor" },
    { id: "action", label: "Action" },
    { id: "resource", label: "Resource" },
    { id: "reason", label: "Reason" },
    { id: "outcome", label: "Outcome" },
  ];

  const auditRows: DataRow[] = filteredAudit.map((e) => ({
    id: e.audit_id,
    cells: {
      time: <span className="sd-tabular">{formatNsDateTime(e.occurred_at_ns)}</span>,
      actor: humanActorName(e.actor_id, data.agents),
      action: e.action,
      resource: e.resource,
      reason: <Text variant="help">{e.reason_code}</Text>,
      outcome: (
        <Badge
          tone={e.outcome === "allowed" ? "success" : e.outcome === "denied" ? "danger" : "warning"}
          dot={false}
        >
          {e.outcome}
        </Badge>
      ),
    },
  }));

  const editingCatalog = editingConn
    ? data.catalog.find((c) => c.adapter_type === editingConn.adapter_type) ?? null
    : null;

  const settingsPanel = (
    <Stack gap={16}>
      {healthEntries.length > 0 && (
        <Surface variant="surface" density="compact">
          <Stack gap={8}>
            <Text variant="cap">Control Plane Backend Health</Text>
            <Inline gap={8} wrap>
              {healthEntries.map(([name, info]) => (
                <Badge key={name} tone={info.ok ? "success" : "danger"} dot={false}>
                  {name.replace(/_/g, " ")}: {info.backend} ({info.ok ? "ok" : info.detail ?? "degraded"})
                </Badge>
              ))}
            </Inline>
          </Stack>
        </Surface>
      )}

      <Card
        title="Company Settings"
        description="Schema-validated runtime settings guarded by optimistic version hashes."
      >
        <Stack gap={16}>
          {(configConflict || serverChangedWhileDirty) && (
            <Notice
              tone="warning"
              title="Settings changed while editing (409 CAS protection)"
              action={
                <Inline gap={6}>
                  <Button size="compact" emphasis="soft" onClick={handleReloadLatestConfig}>
                    Reload latest
                  </Button>
                  <Button
                    size="compact"
                    emphasis="filled"
                    tone="brand"
                    pending={savingConfig}
                    onClick={() => void handleSaveConfig(true)}
                  >
                    Apply my edits to latest
                  </Button>
                </Inline>
              }
            >
              <Stack gap={8}>
                <Text variant="help">
                  {configConflict ??
                    "Newer settings were saved on the server. Review both snapshots before saving."}
                </Text>
                {data.configSnapshot && (
                  <div className="sd-grid-two">
                    <Stack gap={4}>
                      <Text variant="cap">Your Unsaved Draft</Text>
                      <CodeBlock code={configDraft} language="json" />
                    </Stack>
                    <Stack gap={4}>
                      <Text variant="cap">Server Latest ({data.configSnapshot.base_hash.slice(0, 8)})</Text>
                      <CodeBlock
                        code={JSON.stringify(data.configSnapshot.config, null, 2)}
                        language="json"
                      />
                    </Stack>
                  </div>
                )}
              </Stack>
            </Notice>
          )}

          {data.configSnapshot && Object.keys(data.configSnapshot.env_overrides).length > 0 && (
            <Notice tone="brand" title="Environment overrides active">
              Locked by host environment: {Object.keys(data.configSnapshot.env_overrides).join(", ")}.
            </Notice>
          )}

          {data.configSnapshot?.json_schema && (
            <SchemaFormFields
              schema={data.configSnapshot.json_schema}
              values={configObj}
              envOverrides={data.configSnapshot.env_overrides}
              onReplacePath={(p) =>
                setReplacePaths((prev) => (prev.includes(p) ? prev : [...prev, p]))
              }
              onChange={(nextObj) => {
                setConfigObj(nextObj);
                setConfigDraft(JSON.stringify(nextObj, null, 2));
                setIsDirty(true);
              }}
            />
          )}

          <DisclosureRow label="Advanced JSON configuration">
            <Textarea
              label="Raw configuration JSON"
              rows={12}
              value={configDraft}
              onChange={(e) => {
                setConfigDraft(e.target.value);
                setIsDirty(true);
                try {
                  setConfigObj(JSON.parse(e.target.value) as Record<string, unknown>);
                } catch {
                  // Allow in-progress typing.
                }
              }}
            />
          </DisclosureRow>

          <Inline justify="end" gap={8}>
            {isDirty && (
              <Button emphasis="quiet" onClick={handleReloadLatestConfig}>
                Discard changes
              </Button>
            )}
            <Button
              emphasis="filled"
              tone="brand"
              pending={savingConfig}
              disabled={!isDirty}
              onClick={() => void handleSaveConfig(false)}
            >
              Save settings
            </Button>
          </Inline>
        </Stack>
      </Card>
    </Stack>
  );

  const appsPanel = (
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
    </Stack>
  );

  const policiesRecoveryPanel = (
    <Stack gap={16}>
      <Card
        title="Governance Policies & Active Bindings"
        description="Effective grants and hard Permissions Boundaries enforced at the Control Plane gateway."
      >
        {data.policies.length === 0 ? (
          <EmptyResult empty="No dynamic policies configured yet." />
        ) : (
          <List label="Company policies" divided>
            {data.policies.map((p) => (
              <ListRow
                key={p.policy_id}
                title={`${p.name} (v${p.version})`}
                description={
                  (p.statements ?? [])
                    .map((s) => `${s.effect.toUpperCase()} ${s.action_pattern} (${s.resource_pattern})`)
                    .join(" · ") || p.description
                }
                trailing={
                  <Badge tone="neutral" dot={false}>
                    {(p.statements ?? []).length} rule(s)
                  </Badge>
                }
              />
            ))}
          </List>
        )}
      </Card>

      <Card
        title="Wake Queue & Dead-Letter Recovery"
        description="Inspect queued, in-flight, and dead-lettered autonomous triggers; retry or cancel safely."
      >
        {data.inboxItems.length === 0 ? (
          <EmptyResult empty="Wake queue is completely empty." />
        ) : (
          <List label="Inbox items" divided>
            {data.inboxItems.slice(0, 30).map((it) => (
              <ListRow
                key={it.item_id}
                title={`${humanActorName(it.agent_id, data.agents)} · ${it.topic}`}
                description={`Attempts: ${it.attempt_count}${it.last_error ? ` · Error: ${it.last_error}` : ""} · ${formatNsDateTime(it.updated_at_ns)}`}
                trailing={
                  <Badge
                    tone={
                      it.state === "dead_letter"
                        ? "danger"
                        : it.state === "running"
                          ? "brand"
                          : it.state === "done"
                            ? "success"
                            : "neutral"
                    }
                    dot={false}
                  >
                    {it.state.replace(/_/g, " ")}
                  </Badge>
                }
                actions={
                  it.state === "dead_letter" || it.state === "queued" ? (
                    <Inline gap={6}>
                      <Button
                        size="compact"
                        emphasis="soft"
                        pending={busyInboxId === it.item_id}
                        onClick={() => void handleInboxOp(it.item_id, "retry")}
                      >
                        Retry
                      </Button>
                      <Button
                        size="compact"
                        emphasis="quiet"
                        tone="danger"
                        pending={busyInboxId === it.item_id}
                        onClick={() => void handleInboxOp(it.item_id, "cancel")}
                      >
                        Cancel
                      </Button>
                    </Inline>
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
    <Stack gap={16}>
      <Inline justify="between" align="center" gap={12} wrap>
        <SegmentedControl
          label="Outcome filter"
          value={auditOutcome}
          onValueChange={(v) => setAuditOutcome(v as "all" | "denied" | "allowed" | "error")}
          options={[
            { id: "all", label: "All" },
            { id: "denied", label: "Denied" },
            { id: "allowed", label: "Allowed" },
            { id: "error", label: "Error" },
          ]}
        />
        <TextField
          label="Search audit log"
          hiddenLabel
          size="compact"
          placeholder="Filter by actor, action, resource..."
          value={auditQuery}
          onChange={(e) => setAuditQuery(e.target.value)}
        />
      </Inline>

      {auditRows.length === 0 ? (
        <EmptyResult empty="No matching audit entries recorded." />
      ) : (
        <Stack gap={12}>
          <div className="sd-table-scroll">
            <DataTable caption="Security Audit Log" columns={auditColumns} rows={auditRows} />
          </div>
          {data.auditNextCursor && (
            <Inline justify="center">
              <Button size="compact" emphasis="soft" onClick={() => void loadMoreAudit()}>
                Load older audit records
              </Button>
            </Inline>
          )}
        </Stack>
      )}
    </Stack>
  );

  const backupPanel = (
    <Card
      title="Portable Company Export"
      description="Generate and download a secret-free JSON snapshot of company structure, policies, and records."
      headerAction={
        <Inline gap={8}>
          {exportPreview && (
            <Button size="compact" emphasis="soft" onClick={handleDownloadExport}>
              Download .json
            </Button>
          )}
          <Button
            size="compact"
            emphasis="filled"
            tone="brand"
            pending={exporting}
            onClick={() => void handleExport()}
          >
            Generate backup
          </Button>
        </Inline>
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
          { id: "apps", label: "Apps & Outbox", panel: appsPanel },
          { id: "policies", label: "Policies & Recovery", panel: policiesRecoveryPanel },
          { id: "audit", label: "Audit Log", panel: auditPanel },
          { id: "backup", label: "Backup", panel: backupPanel },
        ]}
      />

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
    </div>
  );
}
