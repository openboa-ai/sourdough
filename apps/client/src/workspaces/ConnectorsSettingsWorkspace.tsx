import { useEffect, useMemo, useState, type FormEvent } from "react";
import type { DataColumn, DataRow } from "@openboa/yogurt";
import { Badge } from "@openboa/yogurt/badge";
import { Button } from "@openboa/yogurt/button";
import { Card } from "@openboa/yogurt/card";
import { CodeBlock } from "@openboa/yogurt/code-block";
import { DataTable } from "@openboa/yogurt/data-table";
import { EmptyResult } from "@openboa/yogurt/empty-result";
import { Inline } from "@openboa/yogurt/inline";
import { List } from "@openboa/yogurt/list";
import { ListRow } from "@openboa/yogurt/list-row";
import { Notice } from "@openboa/yogurt/notice";
import { Select } from "@openboa/yogurt/select";
import { Stack } from "@openboa/yogurt/stack";
import { Switch } from "@openboa/yogurt/switch";
import { Tabs } from "@openboa/yogurt/tabs";
import { Text } from "@openboa/yogurt/text";
import { TextField } from "@openboa/yogurt/text-field";
import { PageHeader } from "@openboa/yogurt/top";
import { AdminApiError } from "../api/client";
import type { ConnectorViewResponse } from "../api/types";
import { SchemaFormFields } from "../external/SchemaFormFields";
import { ViewBlockRenderer } from "../external/ViewBlockRenderer";
import { useCompany } from "../state/companyStore";
import { formatNsDateTime } from "../state/format";

export function ConnectorsSettingsWorkspace() {
  const { client, data, refreshAll, pushToast } = useCompany();
  const [tab, setTab] = useState("connectors");

  // Connector registration form state (driven by GET /v1/admin/connectors/catalog)
  const [connName, setConnName] = useState("");
  const [adapterType, setAdapterType] = useState<string>(
    data.catalog[0]?.adapter_type ?? "http_webhook",
  );
  const [env, setEnv] = useState<"sandbox" | "test" | "live">("sandbox");
  const [liveConfirmed, setLiveConfirmed] = useState(false);
  const [authKind, setAuthKind] = useState<"none" | "bearer" | "oauth2" | "hmac">("none");
  const [secretRef, setSecretRef] = useState("");
  const [configValues, setConfigValues] = useState<Record<string, unknown>>({});
  const [regBusy, setRegBusy] = useState(false);

  // External Views cache map
  const [viewsByKey, setViewsByKey] = useState<Record<string, ConnectorViewResponse>>({});
  const [refreshingView, setRefreshingView] = useState<string | null>(null);

  // SettingsView CAS state
  const currentCfg = data.configSnapshot?.config ?? {};
  const companyCfg = (currentCfg.company ?? {}) as Record<string, unknown>;
  const sandboxCfg = (currentCfg.sandbox ?? {}) as Record<string, unknown>;
  const repoCfg = (currentCfg.repo ?? {}) as Record<string, unknown>;

  const [companyName, setCompanyName] = useState(String(companyCfg.name ?? "sourdough-main"));
  const [maxParallel, setMaxParallel] = useState(String(companyCfg.max_parallel_agents ?? 4));
  const [sandboxImage, setSandboxImage] = useState(String(sandboxCfg.image ?? "sourdough-agent:dev"));
  const [publishMode, setPublishMode] = useState(String(repoCfg.publish_mode ?? "review"));
  const [savingSettings, setSavingSettings] = useState(false);
  const [conflictBanner, setConflictBanner] = useState<string | null>(null);

  // Export state
  const [exportPreview, setExportPreview] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);

  useEffect(() => {
    setCompanyName(String(companyCfg.name ?? "sourdough-main"));
    setMaxParallel(String(companyCfg.max_parallel_agents ?? 4));
    setSandboxImage(String(sandboxCfg.image ?? "sourdough-agent:dev"));
    setPublishMode(String(repoCfg.publish_mode ?? "review"));
  }, [data.configSnapshot?.base_hash, companyCfg.name, companyCfg.max_parallel_agents, sandboxCfg.image, repoCfg.publish_mode]);

  const selectedAdapter = useMemo(
    () => data.catalog.find((a) => a.adapter_type === adapterType) ?? data.catalog[0] ?? null,
    [data.catalog, adapterType],
  );

  const handleRegister = async (e: FormEvent) => {
    e.preventDefault();
    if (!client || !connName.trim()) return;
    if (env === "live" && !liveConfirmed) {
      pushToast("Explicit Board live-environment confirmation is required.");
      return;
    }
    setRegBusy(true);
    try {
      await client.registerConnector({
        name: connName.trim(),
        adapter_type: selectedAdapter?.adapter_type ?? adapterType,
        environment: env,
        auth_kind: authKind,
        secret_ref: secretRef.trim() || undefined,
        config: configValues,
        auto_sync: true,
      });
      pushToast(`Registered connector '${connName.trim()}' (${env}).`);
      setConnName("");
      setConfigValues({});
      setLiveConfirmed(false);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Connector registration failed.");
    } finally {
      setRegBusy(false);
    }
  };

  const handleConnectorOp = async (name: string, op: "test" | "sync" | "delete") => {
    if (!client) return;
    try {
      if (op === "test") {
        const res = await client.testConnector(name);
        pushToast(`${name}: ${res.ok ? "OK" : "Failed"} (${res.detail})`);
      } else if (op === "sync") {
        const res = await client.syncConnector(name);
        pushToast(`Synced ${name}: ${res.actions.length} action(s) verified.`);
      } else {
        await client.deleteConnector(name);
        pushToast(`Deleted connector '${name}'.`);
      }
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : `Connector ${op} failed.`);
    }
  };

  const handleFetchView = async (connectorName: string, viewId: string, refresh: boolean) => {
    if (!client) return;
    const key = `${connectorName}:${viewId}`;
    setRefreshingView(key);
    try {
      const res = await client.fetchConnectorView(connectorName, viewId, refresh);
      setViewsByKey((prev) => ({ ...prev, [key]: res }));
    } catch (err) {
      pushToast(err instanceof Error ? err.message : `Failed to load view ${viewId}.`);
    } finally {
      setRefreshingView(null);
    }
  };

  const handleReconcile = async (connectorId: string, idempotencyKey: string) => {
    if (!client) return;
    const conn = data.connectors.find((c) => c.connector_id === connectorId);
    if (!conn) return;
    try {
      const res = await client.reconcileConnector(conn.name, idempotencyKey);
      pushToast(`Reconciled ${conn.name}: ${res.outcome} (${res.state}).`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Reconcile failed.");
    }
  };

  const handleSaveSettings = async (e: FormEvent) => {
    e.preventDefault();
    if (!client || !data.configSnapshot) return;
    setSavingSettings(true);
    setConflictBanner(null);
    try {
      await client.patchConfig({
        base_hash: data.configSnapshot.base_hash,
        patch: {
          company: {
            name: companyName.trim(),
            max_parallel_agents: Math.max(1, Number(maxParallel) || 1),
          },
          sandbox: {
            image: sandboxImage.trim(),
          },
          repo: {
            publish_mode: publishMode,
          },
        },
      });
      pushToast("Control Plane configuration updated atomically.");
      await refreshAll();
    } catch (err) {
      if (err instanceof AdminApiError && err.status === 409) {
        setConflictBanner(
          "Configuration changed concurrently (HTTP 409 Conflict). Reload the latest base_hash before saving again.",
        );
      } else {
        pushToast(err instanceof Error ? err.message : "Settings save failed.");
      }
    } finally {
      setSavingSettings(false);
    }
  };

  const handleExport = async () => {
    if (!client) return;
    setExporting(true);
    try {
      const bundle = await client.exportBundle();
      setExportPreview(JSON.stringify(bundle, null, 2));
      pushToast("Generated secret-free portable export bundle.");
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Export failed.");
    } finally {
      setExporting(false);
    }
  };

  const connectorsPanel = (
    <div className="sd-grid-two">
      <Card
        title="Registered Connectors"
        description="External capabilities mediated strictly by Plane 1 with SSRF pinning and policy guards."
      >
        {data.connectors.length === 0 ? (
          <EmptyResult empty="No external connectors registered yet." />
        ) : (
          <List label="Registered connectors" divided>
            {data.connectors.map((c) => (
              <ListRow
                key={c.connector_id}
                title={c.name}
                description={`${c.adapter_type} · auth: ${c.auth_kind} · ${c.views.length} view(s)`}
                trailing={
                  <Badge
                    tone={c.environment === "live" ? "danger" : c.environment === "test" ? "warning" : "neutral"}
                  >
                    {c.environment}
                  </Badge>
                }
                actions={
                  <Inline gap={6}>
                    <Button size="compact" emphasis="quiet" onClick={() => void handleConnectorOp(c.name, "test")}>
                      Test
                    </Button>
                    <Button size="compact" emphasis="soft" onClick={() => void handleConnectorOp(c.name, "sync")}>
                      Sync
                    </Button>
                    <Button
                      size="compact"
                      tone="danger"
                      emphasis="quiet"
                      onClick={() => void handleConnectorOp(c.name, "delete")}
                    >
                      Delete
                    </Button>
                  </Inline>
                }
              />
            ))}
          </List>
        )}
      </Card>

      <Card
        title="Register Connector"
        description="Schema-driven registration from GET /v1/admin/connectors/catalog."
      >
        <form onSubmit={(e) => void handleRegister(e)}>
          <Stack gap={12}>
            <TextField
              label="Connector Name *"
              placeholder="e.g. billing or deploy"
              value={connName}
              onChange={(e) => setConnName(e.target.value)}
            />
            <Select
              label="Adapter Type"
              value={selectedAdapter?.adapter_type ?? adapterType}
              onValueChange={(v) => {
                setAdapterType(v);
                setConfigValues({});
              }}
              options={(data.catalog.length > 0
                ? data.catalog
                : [{ adapter_type: "http_webhook" }, { adapter_type: "mcp" }]
              ).map((a) => ({ id: a.adapter_type, label: a.adapter_type }))}
            />
            <Select
              label="Environment"
              value={env}
              onValueChange={(v) => {
                setEnv(v as "sandbox" | "test" | "live");
                setLiveConfirmed(false);
              }}
              options={[
                { id: "sandbox", label: "sandbox (isolated default)" },
                { id: "test", label: "test / staging" },
                { id: "live", label: "live (Board-governed)" },
              ]}
            />
            {env === "live" && (
              <div className="sd-decision-well">
                <Notice tone="danger" title="Live environment governance gate">
                  Live connectors remain denied to employees unless explicitly granted by Board policy.
                </Notice>
                <Switch
                  label="Board confirms registering a live external connector"
                  checked={liveConfirmed}
                  onCheckedChange={setLiveConfirmed}
                />
              </div>
            )}
            <Select
              label="Outbound Auth Kind"
              value={authKind}
              onValueChange={(v) => setAuthKind(v as "none" | "bearer" | "oauth2" | "hmac")}
              options={[
                { id: "none", label: "none" },
                { id: "bearer", label: "bearer" },
                { id: "oauth2", label: "oauth2" },
                { id: "hmac", label: "hmac / multi-header" },
              ]}
            />
            {authKind !== "none" && (
              <TextField
                label="Secret Reference"
                placeholder="file:my_connector_secret"
                help="Use SecretRef syntax (file:<key> | env:<key> | keychain:<key>); never enter raw secrets here."
                value={secretRef}
                onChange={(e) => setSecretRef(e.target.value)}
              />
            )}
            {selectedAdapter && (
              <SchemaFormFields
                schema={selectedAdapter.config_schema}
                values={configValues}
                onChange={setConfigValues}
              />
            )}
            <Inline justify="end">
              <Button
                type="submit"
                tone="brand"
                pending={regBusy}
                pendingLabel="Registering"
                disabled={!connName.trim() || (env === "live" && !liveConfirmed)}
              >
                Register connector
              </Button>
            </Inline>
          </Stack>
        </form>
      </Card>
    </div>
  );

  const declaredViews = data.connectors.flatMap((c) =>
    c.views.map((v) => ({ connector: c, spec: v })),
  );

  const viewsPanel = (
    <Stack gap={16}>
      {declaredViews.length === 0 ? (
        <Card title="Generic External Views">
          <EmptyResult empty="No registered connectors declare read-through views yet." />
        </Card>
      ) : (
        declaredViews.map(({ connector, spec }) => {
          const key = `${connector.name}:${spec.view_id}`;
          const loaded = viewsByKey[key];
          if (!loaded) {
            return (
              <Card
                key={key}
                title={`${spec.title} (${connector.name})`}
                description={`Layout: ${spec.layout} · Read-through connector view`}
                headerAction={
                  <Button
                    size="compact"
                    tone="brand"
                    pending={refreshingView === key}
                    pendingLabel="Loading"
                    onClick={() => void handleFetchView(connector.name, spec.view_id, false)}
                  >
                    Load view
                  </Button>
                }
              >
                <Text variant="help">Click Load view to query the cached read-through snapshot from :8080.</Text>
              </Card>
            );
          }
          return (
            <ViewBlockRenderer
              key={key}
              title={spec.title}
              view={loaded}
              refreshing={refreshingView === key}
              onRefresh={() => void handleFetchView(connector.name, spec.view_id, true)}
            />
          );
        })
      )}
    </Stack>
  );

  const outboxColumns: DataColumn[] = [
    { id: "id", label: "Outbox ID", kind: "identity" },
    { id: "action", label: "Action" },
    { id: "key", label: "Idempotency Key" },
    { id: "state", label: "State" },
    { id: "ref", label: "External Ref" },
    { id: "ops", label: "Recovery", kind: "actions", align: "end" },
  ];

  const outboxRows: DataRow[] = data.outbox.map((o) => ({
    id: o.outbox_id,
    cells: {
      id: <span className="sd-mono">{o.outbox_id}</span>,
      action: o.action_name,
      key: <span className="sd-mono">{o.idempotency_key}</span>,
      state: (
        <Badge
          tone={
            o.state === "succeeded"
              ? "success"
              : o.state === "outcome_unknown"
                ? "danger"
                : o.state === "failed"
                  ? "warning"
                  : "neutral"
          }
        >
          {o.state}
        </Badge>
      ),
      ref: o.external_ref_id ?? "—",
      ops:
        o.state === "outcome_unknown" ? (
          <Button
            size="compact"
            tone="brand"
            onClick={() => void handleReconcile(o.connector_id, o.idempotency_key)}
          >
            Reconcile
          </Button>
        ) : (
          <Text variant="meta">—</Text>
        ),
    },
  }));

  const outboxPanel = (
    <Card
      title="Connector Outbox"
      description="Transactional outbox receipts. Reconcile outcome_unknown rows instead of blind-retrying."
    >
      {outboxRows.length === 0 ? (
        <EmptyResult empty="No outbound connector calls recorded." />
      ) : (
        <div className="sd-table-scroll">
          <DataTable caption="Connector outbox records" columns={outboxColumns} rows={outboxRows} />
        </div>
      )}
    </Card>
  );

  const envOverrideEntries = Object.entries(data.configSnapshot?.env_overrides ?? {});

  const settingsPanel = (
    <Card
      title="Control Plane Settings (CAS)"
      description={`Optimistic lock base_hash: ${data.configSnapshot?.base_hash?.slice(0, 12) ?? "—"}`}
      headerAction={
        <Button size="compact" emphasis="soft" onClick={() => void refreshAll()}>
          Reload hash
        </Button>
      }
    >
      <form onSubmit={(e) => void handleSaveSettings(e)}>
        <Stack gap={16}>
          {conflictBanner && (
            <Notice
              tone="danger"
              title="CAS Version Conflict (HTTP 409)"
              action={
                <Button
                  size="compact"
                  tone="brand"
                  onClick={() => {
                    setConflictBanner(null);
                    void refreshAll();
                  }}
                >
                  Reload latest config
                </Button>
              }
            >
              {conflictBanner}
            </Notice>
          )}

          {envOverrideEntries.length > 0 && (
            <Notice tone="neutral" title="Environment overrides active">
              Locked by environment variables: {envOverrideEntries.map(([k]) => k).join(", ")}
            </Notice>
          )}

          <TextField
            label="Company Name"
            value={companyName}
            onChange={(e) => setCompanyName(e.target.value)}
          />
          <TextField
            label="Max Parallel Agents"
            type="number"
            value={maxParallel}
            onChange={(e) => setMaxParallel(e.target.value)}
          />
          <TextField
            label="Sandbox Image"
            value={sandboxImage}
            disabled={"sandbox.image" in (data.configSnapshot?.env_overrides ?? {})}
            help={"sandbox.image" in (data.configSnapshot?.env_overrides ?? {}) ? "Overridden by SOURDOUGH_SANDBOX_IMAGE" : undefined}
            onChange={(e) => setSandboxImage(e.target.value)}
          />
          <Select
            label="Repo Publish Mode"
            value={publishMode}
            onValueChange={setPublishMode}
            options={[
              { id: "review", label: "review (Board / peer merge in Sourdough)" },
              { id: "pr", label: "pr (upstream pull request)" },
            ]}
          />

          <Inline justify="end">
            <Button
              type="submit"
              tone="brand"
              pending={savingSettings}
              pendingLabel="Saving"
              disabled={!data.configSnapshot}
            >
              Save settings (CAS)
            </Button>
          </Inline>
        </Stack>
      </form>
    </Card>
  );

  const auditColumns: DataColumn[] = [
    { id: "time", label: "Time" },
    { id: "actor", label: "Actor" },
    { id: "action", label: "Action" },
    { id: "resource", label: "Resource" },
    { id: "outcome", label: "Outcome" },
    { id: "reason", label: "Reason" },
  ];

  const auditRows: DataRow[] = data.auditEntries.map((a) => ({
    id: a.audit_id,
    cells: {
      time: formatNsDateTime(a.occurred_at_ns),
      actor: a.actor_id,
      action: <span className="sd-mono">{a.action}</span>,
      resource: a.resource,
      outcome: (
        <Badge tone={a.outcome === "allowed" ? "success" : a.outcome === "denied" ? "danger" : "warning"}>
          {a.outcome}
        </Badge>
      ),
      reason: a.reason_code,
    },
  }));

  const auditPanel = (
    <Stack gap={16}>
      <Card
        title="Portable Secret-Free Export"
        description="Exports company structure, charter, accounts, and policies with zero credentials or secrets."
        headerAction={
          <Button
            size="compact"
            tone="brand"
            pending={exporting}
            pendingLabel="Exporting"
            onClick={() => void handleExport()}
          >
            Generate export bundle
          </Button>
        }
      >
        {exportPreview ? (
          <CodeBlock code={exportPreview} language="json" />
        ) : (
          <Text variant="help">Click Generate export bundle to run POST /v1/admin/export.</Text>
        )}
      </Card>

      <Card title="Append-Only Security Audit Log" description="Immutable security and governance audit trail.">
        {auditRows.length === 0 ? (
          <EmptyResult empty="No audit log entries recorded yet." />
        ) : (
          <div className="sd-table-scroll">
            <DataTable caption="Security audit log" columns={auditColumns} rows={auditRows} />
          </div>
        )}
      </Card>
    </Stack>
  );

  return (
    <Stack gap={24}>
      <PageHeader
        eyebrow="Integrations & Governance"
        title="Connectors & Settings"
        detail="Discover and register domain-neutral connectors, inspect generic read-through views, reconcile outbox state, and manage CAS configuration."
      />

      <Tabs
        label="Connectors and settings sections"
        presentation="underline"
        value={tab}
        onValueChange={setTab}
        items={[
          { id: "connectors", label: "Connectors", icon: "puzzle", panel: connectorsPanel },
          { id: "views", label: "External Views", icon: "chart", panel: viewsPanel },
          { id: "outbox", label: "Outbox", icon: "workflow", panel: outboxPanel },
          { id: "settings", label: "Settings", icon: "sliders", panel: settingsPanel },
          { id: "audit", label: "Audit & Export", icon: "info", panel: auditPanel },
        ]}
      />
    </Stack>
  );
}
