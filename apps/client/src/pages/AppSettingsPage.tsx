import { useMemo, useState } from "react";
import { EmptyResult } from "@openboa/yogurt";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { useCompany } from "../state/companyStore";
import { StatusDot } from "../ui/StatusDot";

export function AppSettingsPage({ connectorName }: { connectorName: string }) {
  const { client, data, goBack, refreshAll, pushToast } = useCompany();

  const connector = useMemo(
    () => data.connectors.find((c) => c.name === connectorName) ?? null,
    [data.connectors, connectorName],
  );

  const [env, setEnv] = useState<"sandbox" | "test" | "live">(
    connector?.environment ?? "sandbox",
  );
  const [secretRef, setSecretRef] = useState("");
  const [configJson, setConfigJson] = useState("{}");
  const [saving, setSaving] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);

  if (!connector) {
    return (
      <div className="sd-stage-narrow">
        <EmptyResult empty={`Connector "${connectorName}" not found.`} />
      </div>
    );
  }

  const handleSave = async () => {
    if (!client) return;
    let parsedConfig: Record<string, unknown> = {};
    try {
      const parsed: unknown = JSON.parse(configJson);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        parsedConfig = parsed as Record<string, unknown>;
      }
    } catch {
      pushToast("Config patch must be valid JSON.");
      return;
    }
    setSaving(true);
    try {
      const mergedConfig =
        Object.keys(parsedConfig).length > 0
          ? { ...(connector.config ?? {}), ...parsedConfig }
          : undefined;
      await client.patchConnector(connector.name, {
        environment: env,
        ...(mergedConfig ? { config: mergedConfig } : {}),
        ...(secretRef.trim() ? { secret_ref: secretRef.trim() } : {}),
      });
      pushToast(`Updated '${connector.name}' settings.`);
      await refreshAll();
      goBack();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not update connector.");
    } finally {
      setSaving(false);
    }
  };

  const handleTest = async () => {
    if (!client) return;
    try {
      const res = await client.testConnector(connector.name);
      pushToast(res.ok ? `${connector.name} health check passed.` : res.detail ?? "Test failed.");
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Health test failed.");
    }
  };

  const handleSync = async () => {
    if (!client) return;
    try {
      await client.syncConnector(connector.name);
      pushToast(`Synced ${connector.name} actions.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Sync failed.");
    }
  };

  const handleDeleteConfirmed = async () => {
    if (!client) return;
    await client.deleteConnector(connector.name);
    pushToast(`Removed connector '${connector.name}'.`);
    await refreshAll();
    goBack();
  };

  return (
    <div className="sd-stage-narrow">
      <div className="sd-identity-hero">
        <div>
          <h1 className="sd-md-h1" style={{ margin: 0 }}>
            {connector.name}
          </h1>
          <span className="sd-muted-small sd-mono">
            {connector.adapter_type} · {connector.auth_kind} · {connector.inbound_mode}
          </span>
        </div>
        <div className="sd-section-actions">
          <StatusDot
            tone={connector.status === "active" ? "success" : "warning"}
            label={connector.status}
          />
          <button type="button" className="sd-mini-btn" onClick={() => void handleTest()}>
            Test
          </button>
          <button type="button" className="sd-mini-btn" onClick={() => void handleSync()}>
            Sync
          </button>
        </div>
      </div>

      <section className="sd-card-block" style={{ gap: 16 }}>
        <div>
          <label className="sd-settings-label" htmlFor="edit-conn-env">
            Environment
          </label>
          <select
            id="edit-conn-env"
            className="sd-native-select"
            value={env}
            onChange={(e) => setEnv(e.target.value as "sandbox" | "test" | "live")}
            style={{ marginBlockStart: 6 }}
          >
            <option value="sandbox">Sandbox</option>
            <option value="test">Test / staging</option>
            <option value="live">Live production</option>
          </select>
        </div>

        <div>
          <label className="sd-settings-label" htmlFor="edit-conn-secret">
            Rotate secret key reference (optional)
          </label>
          <input
            id="edit-conn-secret"
            type="text"
            className="sd-native-input"
            placeholder="Leave empty to keep existing secret reference"
            value={secretRef}
            onChange={(e) => setSecretRef(e.target.value)}
            style={{ marginBlockStart: 6 }}
          />
        </div>

        <div>
          <label className="sd-settings-label" htmlFor="edit-conn-json">
            Configuration patch (JSON)
          </label>
          <textarea
            id="edit-conn-json"
            className="sd-native-textarea sd-mono"
            rows={5}
            value={configJson}
            onChange={(e) => setConfigJson(e.target.value)}
            style={{ marginBlockStart: 6 }}
          />
        </div>

        <div className="sd-attention-foot">
          <button
            type="button"
            className="sd-mini-btn"
            data-tone="danger"
            onClick={() => setConfirmDelete(true)}
          >
            Remove connector
          </button>
          <div className="sd-section-actions">
            <button type="button" className="sd-mini-btn" onClick={goBack}>
              Cancel
            </button>
            <button
              type="button"
              className="sd-mini-btn"
              data-tone="brand"
              disabled={saving}
              onClick={() => void handleSave()}
            >
              {saving ? "Saving…" : "Save changes"}
            </button>
          </div>
        </div>
      </section>

      <ConsequenceConfirmDialog
        open={confirmDelete}
        onOpenChange={setConfirmDelete}
        title={`Remove "${connector.name}" connector?`}
        whatChanges={`Unregisters '${connector.name}', removes its Apps sidebar view, and blocks further outbound calls through this connector.`}
        whatStaysUntouched="Historical ledger entries, audit logs, and /repo commits remain intact."
        confirmLabel="Remove connector"
        tone="danger"
        onConfirm={handleDeleteConfirmed}
      />
    </div>
  );
}
