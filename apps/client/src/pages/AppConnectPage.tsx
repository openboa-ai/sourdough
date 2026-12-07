import { useEffect, useState, type FormEvent } from "react";
import {
  Badge,
  Button,
  Checkbox,
  Notice,
  Select,
  TextField,
  TokenInput,
} from "@openboa/yogurt";
import { SchemaFormFields } from "../external/SchemaFormFields";
import { useCompany } from "../state/companyStore";

const ENV_OPTIONS = [
  { id: "sandbox", label: "Sandbox (isolated default)" },
  { id: "test", label: "Test / staging" },
  { id: "live", label: "Live production (Board confirmation required)" },
];

const AUTH_OPTIONS = [
  { id: "none", label: "No outbound credential" },
  { id: "bearer", label: "Stored secret / bearer token (incl. HMAC JSON)" },
  { id: "oauth2", label: "OAuth 2.0" },
];

const INBOUND_OPTIONS = [
  { id: "none", label: "Outbound / read-through only" },
  { id: "webhook", label: "Signed inbound webhook" },
  { id: "transport", label: "Managed event transport" },
];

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
                <Button
                  key={adapter.adapter_type}
                  type="button"
                  emphasis="quiet"
                  className="sd-catalog-card"
                  data-selected={selected ? "true" : "false"}
                  aria-pressed={selected}
                  onClick={() => {
                    setAdapterType(adapter.adapter_type);
                    setConfigValues({});
                  }}
                >
                  <span className="sd-label sd-mono">{adapter.adapter_type}</span>
                  <div className="sd-file-chip-row">
                    {adapter.capabilities.supports_views && (
                      <Badge tone="brand" dot={false}>
                        {adapter.views.length} live view{adapter.views.length === 1 ? "" : "s"}
                      </Badge>
                    )}
                    {adapter.capabilities.supports_outbound && <Badge dot={false}>Outbound</Badge>}
                    {adapter.capabilities.supports_webhook_inbound && <Badge dot={false}>Webhooks</Badge>}
                    {adapter.capabilities.supports_reconcile && <Badge dot={false}>Reconcile</Badge>}
                  </div>
                </Button>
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
        <TextField
          id="app-conn-name"
          label="App name"
          placeholder="e.g. billing, deploy, or crm"
          value={connName}
          onChange={(e) => setConnName(e.target.value)}
          required
        />

        <div className="sd-radio-cards">
          <Select
            id="app-conn-env"
            label="Environment"
            options={ENV_OPTIONS}
            value={env}
            onValueChange={(next) => {
              setEnv(next as "sandbox" | "test" | "live");
              setLiveConfirmed(false);
            }}
          />
          <Select
            id="app-conn-auth"
            label="Authentication"
            options={AUTH_OPTIONS}
            value={authKind}
            onValueChange={(next) => setAuthKind(next as "none" | "bearer" | "oauth2")}
          />
        </div>

        {authKind !== "none" && (
          <TextField
            id="app-conn-secret"
            label="Secret key name"
            placeholder="e.g. billing_api_key"
            value={secretRef}
            onChange={(e) => setSecretRef(e.target.value)}
          />
        )}

        <div className="sd-radio-cards">
          <Select
            id="app-conn-inbound"
            label="Inbound events"
            options={INBOUND_OPTIONS}
            value={inboundMode}
            onValueChange={(next) => setInboundMode(next as "none" | "webhook" | "transport")}
          />
          {inboundMode === "webhook" && (
            <TextField
              id="app-conn-wh-secret"
              label="Webhook signing secret name"
              placeholder="e.g. billing_webhook_secret"
              value={webhookSecretRef}
              onChange={(e) => setWebhookSecretRef(e.target.value)}
            />
          )}
        </div>

        <TokenInput
          label="Allowed outbound hosts (optional)"
          values={allowedHosts}
          placeholder="e.g. api.example.com"
          onValuesChange={setAllowedHosts}
        />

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
          <Button type="button" emphasis="quiet" size="compact" onClick={goBack}>
            Cancel
          </Button>
          <Button
            type="submit"
            emphasis="filled"
            size="compact"
            disabled={busy || !connName.trim() || !selectedAdapter || (env === "live" && !liveConfirmed)}
          >
            {busy ? "Connecting…" : "Connect app"}
          </Button>
        </div>
      </form>
    </div>
  );
}
