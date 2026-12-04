import { useEffect, useState, type FormEvent } from "react";
import {
  Badge,
  Button,
  ButtonGroup,
  Checkbox,
  Inline,
  Notice,
  Select,
  Sheet,
  Stack,
  Surface,
  TextField,
} from "@openboa/yogurt";
import { SchemaFormFields } from "../external/SchemaFormFields";
import { useCompany } from "../state/companyStore";

export function ConnectAppSheet() {
  const { client, data, connectAppOpen, closeConnectApp, openAppView, refreshAll, pushToast } =
    useCompany();

  const [connName, setConnName] = useState("");
  const [adapterType, setAdapterType] = useState("");
  const [env, setEnv] = useState<"sandbox" | "test" | "live">("sandbox");
  const [authKind, setAuthKind] = useState<"none" | "bearer" | "oauth2">("none");
  const [secretRef, setSecretRef] = useState("");
  const [inboundMode, setInboundMode] = useState<"none" | "webhook" | "transport">("none");
  const [webhookSecretRef, setWebhookSecretRef] = useState("");
  const [allowedHosts, setAllowedHosts] = useState("");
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
      const parsedHosts = allowedHosts
        .split(/[,\s]+/)
        .map((h) => h.trim())
        .filter(Boolean);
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
        call_policy: parsedHosts.length > 0 ? { allowed_hosts: parsedHosts } : undefined,
        config: configValues,
        auto_sync: true,
      });
      pushToast(`Connected '${targetName}' (${env}).`);
      setConnName("");
      setConfigValues({});
      setSecretRef("");
      setInboundMode("none");
      setWebhookSecretRef("");
      setAllowedHosts("");
      setLiveConfirmed(false);
      setEnv("sandbox");
      closeConnectApp();
      await refreshAll();
      if (selectedAdapter.views.length > 0) {
        openAppView(targetName, selectedAdapter.views[0].view_id);
      }
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not connect external app.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Sheet
      open={connectAppOpen}
      onOpenChange={(open) => {
        if (!open) closeConnectApp();
      }}
      title="Connect external app"
      description="Attach an external service managed securely by Sourdough. Its live views appear directly under Apps."
    >
      <form onSubmit={(e) => void handleRegister(e)}>
        <Stack gap={16}>
          <TextField
            label="App name"
            placeholder="e.g. billing, deploy, or crm"
            value={connName}
            onChange={(e) => setConnName(e.target.value)}
            required
          />

          <Select
            label="Adapter"
            value={selectedAdapter?.adapter_type ?? ""}
            onValueChange={(v) => {
              setAdapterType(v);
              setConfigValues({});
            }}
            options={data.catalog.map((c) => ({ id: c.adapter_type, label: c.adapter_type }))}
          />

          {selectedAdapter && (
            <Surface variant="surface" density="compact">
              <Inline gap={6} wrap>
                {selectedAdapter.capabilities.supports_views && (
                  <Badge tone="brand" dot={false}>
                    {selectedAdapter.views.length} live view(s)
                  </Badge>
                )}
                {selectedAdapter.capabilities.supports_outbound && (
                  <Badge tone="neutral" dot={false}>
                    Outbound actions
                  </Badge>
                )}
                {selectedAdapter.capabilities.supports_webhook_inbound && (
                  <Badge tone="neutral" dot={false}>
                    Signed webhooks
                  </Badge>
                )}
                {selectedAdapter.capabilities.supports_reconcile && (
                  <Badge tone="neutral" dot={false}>
                    Safe reconciliation
                  </Badge>
                )}
              </Inline>
            </Surface>
          )}

          <Select
            label="Environment"
            value={env}
            onValueChange={(v) => {
              setEnv(v as "sandbox" | "test" | "live");
              setLiveConfirmed(false);
            }}
            options={[
              { id: "sandbox", label: "Sandbox (isolated default)" },
              { id: "test", label: "Test / staging" },
              { id: "live", label: "Live production (Board confirmation required)" },
            ]}
          />

          <Select
            label="Authentication"
            value={authKind}
            onValueChange={(v) => setAuthKind(v as "none" | "bearer" | "oauth2")}
            options={[
              { id: "none", label: "No outbound credential" },
              { id: "bearer", label: "Stored secret / bearer token (incl. HMAC JSON)" },
              { id: "oauth2", label: "OAuth 2.0" },
            ]}
          />

          {authKind !== "none" && (
            <TextField
              label="Secret key name"
              placeholder="e.g. billing_api_key"
              value={secretRef}
              onChange={(e) => setSecretRef(e.target.value)}
            />
          )}

          <Select
            label="Inbound events"
            value={inboundMode}
            onValueChange={(v) => setInboundMode(v as "none" | "webhook" | "transport")}
            options={[
              { id: "none", label: "Outbound / read-through only" },
              { id: "webhook", label: "Signed inbound webhook" },
              { id: "transport", label: "Managed event transport" },
            ]}
          />

          {inboundMode === "webhook" && (
            <TextField
              label="Webhook signing secret name"
              placeholder="e.g. billing_webhook_secret"
              value={webhookSecretRef}
              onChange={(e) => setWebhookSecretRef(e.target.value)}
            />
          )}

          <TextField
            label="Allowed outbound hosts (optional)"
            placeholder="e.g. api.example.com, hooks.example.com"
            help="Comma-separated host allowlist enforced by outbound network policy."
            value={allowedHosts}
            onChange={(e) => setAllowedHosts(e.target.value)}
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
              <Stack gap={8}>
                <dl className="sd-impact-dl">
                  <dt>What changes</dt>
                  <dd>Registers a live-environment connection visible to Board supervision.</dd>
                  <dt>Stays untouched</dt>
                  <dd>Autonomous employees remain blocked from live mutations unless explicitly granted by policy.</dd>
                </dl>
                <Checkbox
                  label="I approve registering this live production connection"
                  checked={liveConfirmed}
                  onCheckedChange={(v) => setLiveConfirmed(v === true)}
                />
              </Stack>
            </Notice>
          )}

          <ButtonGroup label="Connect actions" justify="end">
            <Button emphasis="quiet" type="button" onClick={closeConnectApp}>
              Cancel
            </Button>
            <Button
              emphasis="filled"
              tone={env === "live" ? "danger" : "brand"}
              type="submit"
              pending={busy}
              disabled={!connName.trim() || !selectedAdapter || (env === "live" && !liveConfirmed)}
            >
              Connect app
            </Button>
          </ButtonGroup>
        </Stack>
      </form>
    </Sheet>
  );
}
