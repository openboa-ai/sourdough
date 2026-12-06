import { useEffect, useState, type FormEvent } from "react";
import { Checkbox, Notice } from "@openboa/yogurt";
import { SchemaFormFields } from "../external/SchemaFormFields";
import { useCompany } from "../state/companyStore";
import { StringListInput } from "../ui/StringListInput";

export function AppConnectPage() {
  const { client, data, goBack, openAppView, refreshAll, pushToast } = useCompany();

  const [connName, setConnName] = useState("");
  const [adapterType, setAdapterType] = useState("");
  const [env, setEnv] = useState<"sandbox" | "test" | "live">("sandbox");
  const [authKind, setAuthKind] = useState<"none" | "bearer" | "oauth2">("none");
  const [secretRef, setSecretRef] = useState("");
  const [inboundMode, setInboundMode] = useState<"none" | "webhook" | "transport">("none");
  const [webhookSecretRef, setWebhookSecretRef] = useState("");
  const [allowedHosts, setAllowedHosts] = useState<string[]>([]);
  const [configValues, setConfigValues] = useState<Record<string, unknown>>({});
  const [liveConfirmed, setLiveConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!adapterType && data.catalog.length > 0) {
      setAdapterType(data.catalog[0].adapter_type);
    }
  }, [adapterType, data.catalog]);

  const selectedAdapter =
    data.catalog.find((c) => c.adapter_type === adapterType) ?? data.catalog[0] ?? null;

  const handleRegister = async (e: FormEvent) => {
    e.preventDefault();
    if (!client || !connName.trim() || !selectedAdapter) return;
    if (env === "live" && !liveConfirmed) {
      pushToast("Confirm live-environment safety before connecting.");
      return;
    }
    setBusy(true);
    try {
      const targetName = connName.trim();
      await client.registerConnector({
        name: targetName,
        adapter_type: selectedAdapter.adapter_type,
        environment: env,
        auth_kind: authKind,
        secret_ref: secretRef.trim() || undefined,
        inbound_mode: inboundMode,
        webhook_secret_ref:
          inboundMode === "webhook" && webhookSecretRef.trim()
            ? webhookSecretRef.trim()
            : undefined,
        call_policy: allowedHosts.length > 0 ? { allowed_hosts: allowedHosts } : undefined,
        config: configValues,
        auto_sync: true,
      });
      pushToast(`Connected '${targetName}' (${env}).`);
      await refreshAll();
      if (selectedAdapter.views.length > 0) {
        openAppView(targetName, selectedAdapter.views[0].view_id);
      } else {
        goBack();
      }
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not connect external app.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="sd-stage-inner">
      <div>
        <h1 className="sd-md-h1">Connect external app</h1>
        <p className="sd-muted-small">
          Select an installed adapter and attach a service governed by Sourdough&apos;s secret-less
          connector host. Declared views appear directly under Apps.
        </p>
      </div>

      {data.catalog.length > 0 && (
        <section>
          <div className="sd-section-head">
            <span className="sd-section-title">Installed adapters ({data.catalog.length})</span>
          </div>
          <div className="sd-catalog-grid">
            {data.catalog.map((adapter) => {
              const selected = adapter.adapter_type === selectedAdapter?.adapter_type;
              return (
                <button
                  key={adapter.adapter_type}
                  type="button"
                  className="sd-catalog-card"
                  data-selected={selected ? "true" : "false"}
                  onClick={() => {
                    setAdapterType(adapter.adapter_type);
                    setConfigValues({});
                  }}
                >
                  <span className="sd-label sd-mono">{adapter.adapter_type}</span>
                  <div className="sd-file-chip-row">
                    {adapter.capabilities.supports_views && (
                      <span className="sd-type-tag" data-type="asset">
                        {adapter.views.length} live view{adapter.views.length === 1 ? "" : "s"}
                      </span>
                    )}
                    {adapter.capabilities.supports_outbound && (
                      <span className="sd-type-tag">Outbound</span>
                    )}
                    {adapter.capabilities.supports_webhook_inbound && (
                      <span className="sd-type-tag">Webhooks</span>
                    )}
                    {adapter.capabilities.supports_reconcile && (
                      <span className="sd-type-tag">Reconcile</span>
                    )}
                  </div>
                </button>
              );
            })}
          </div>
        </section>
      )}

      <form
        className="sd-card-block"
        style={{ maxInlineSize: 740, gap: 16 }}
        onSubmit={(e) => void handleRegister(e)}
      >
        <div>
          <label className="sd-settings-label" htmlFor="app-conn-name">
            App name
          </label>
          <input
            id="app-conn-name"
            type="text"
            className="sd-native-input"
            placeholder="e.g. billing, deploy, or crm"
            value={connName}
            onChange={(e) => setConnName(e.target.value)}
            required
            style={{ marginBlockStart: 6 }}
          />
        </div>

        <div className="sd-radio-cards">
          <div>
            <label className="sd-settings-label" htmlFor="app-conn-env">
              Environment
            </label>
            <select
              id="app-conn-env"
              className="sd-native-select"
              value={env}
              onChange={(e) => {
                setEnv(e.target.value as "sandbox" | "test" | "live");
                setLiveConfirmed(false);
              }}
              style={{ marginBlockStart: 6 }}
            >
              <option value="sandbox">Sandbox (isolated default)</option>
              <option value="test">Test / staging</option>
              <option value="live">Live production (Board confirmation required)</option>
            </select>
          </div>
          <div>
            <label className="sd-settings-label" htmlFor="app-conn-auth">
              Authentication
            </label>
            <select
              id="app-conn-auth"
              className="sd-native-select"
              value={authKind}
              onChange={(e) => setAuthKind(e.target.value as "none" | "bearer" | "oauth2")}
              style={{ marginBlockStart: 6 }}
            >
              <option value="none">No outbound credential</option>
              <option value="bearer">Stored secret / bearer token (incl. HMAC JSON)</option>
              <option value="oauth2">OAuth 2.0</option>
            </select>
          </div>
        </div>

        {authKind !== "none" && (
          <div>
            <label className="sd-settings-label" htmlFor="app-conn-secret">
              Secret key name
            </label>
            <input
              id="app-conn-secret"
              type="text"
              className="sd-native-input"
              placeholder="e.g. billing_api_key"
              value={secretRef}
              onChange={(e) => setSecretRef(e.target.value)}
              style={{ marginBlockStart: 6 }}
            />
          </div>
        )}

        <div className="sd-radio-cards">
          <div>
            <label className="sd-settings-label" htmlFor="app-conn-inbound">
              Inbound events
            </label>
            <select
              id="app-conn-inbound"
              className="sd-native-select"
              value={inboundMode}
              onChange={(e) => setInboundMode(e.target.value as "none" | "webhook" | "transport")}
              style={{ marginBlockStart: 6 }}
            >
              <option value="none">Outbound / read-through only</option>
              <option value="webhook">Signed inbound webhook</option>
              <option value="transport">Managed event transport</option>
            </select>
          </div>
          {inboundMode === "webhook" && (
            <div>
              <label className="sd-settings-label" htmlFor="app-conn-wh-secret">
                Webhook signing secret name
              </label>
              <input
                id="app-conn-wh-secret"
                type="text"
                className="sd-native-input"
                placeholder="e.g. billing_webhook_secret"
                value={webhookSecretRef}
                onChange={(e) => setWebhookSecretRef(e.target.value)}
                style={{ marginBlockStart: 6 }}
              />
            </div>
          )}
        </div>

        <div>
          <span className="sd-settings-label">Allowed outbound hosts (optional)</span>
          <div style={{ marginBlockStart: 6 }}>
            <StringListInput
              label="Allowed outbound hosts"
              values={allowedHosts}
              placeholder="e.g. api.example.com"
              onChange={setAllowedHosts}
            />
          </div>
        </div>

        {selectedAdapter && (
          <SchemaFormFields
            schema={selectedAdapter.config_schema}
            values={configValues}
            onChange={setConfigValues}
          />
        )}

        {env === "live" && (
          <Notice tone="danger" title="Live environment safeguard">
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              <span>
                Live connectors stay denied to autonomous employees by default until explicit Board
                policy allows them.
              </span>
              <Checkbox
                label="I confirm this live production connector configuration."
                checked={liveConfirmed}
                onCheckedChange={(v) => setLiveConfirmed(v === true)}
              />
            </div>
          </Notice>
        )}

        <div className="sd-attention-foot">
          <button type="button" className="sd-mini-btn" onClick={goBack}>
            Cancel
          </button>
          <button
            type="submit"
            className="sd-mini-btn"
            data-tone="brand"
            disabled={busy || !connName.trim() || !selectedAdapter || (env === "live" && !liveConfirmed)}
          >
            {busy ? "Connecting…" : "Connect app"}
          </button>
        </div>
      </form>
    </div>
  );
}
