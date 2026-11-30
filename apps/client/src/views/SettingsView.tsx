import { useCallback, useEffect, useState } from "react";
import {
  Badge,
  Button,
  Card,
  Inline,
  List,
  PageHeader,
  RecordFacts,
  SegmentedControl,
  Stack,
  Surface,
  Switch,
  Text,
  TextField,
  type Appearance,
  type Material,
} from "@openboa/yogurt";
import {
  REGISTERED_DOMAIN_MODULES,
  resolveActiveDomainModules,
} from "../domains/registry";
import {
  useControlPlane,
  usePreferences,
  useRouter,
} from "../state/store";

interface HostCliRuntime {
  provider: string;
  adapter: string;
  installed: boolean;
  isolated_home: string;
  logged_in: boolean;
  default_model: string;
  available_models: string[];
}

interface HostApiProvider {
  provider: string;
  adapter: string;
  configured: boolean;
  storage: string;
  vault_key_ref: string;
}

interface HostProvidersResponse {
  cli_runtimes: HostCliRuntime[];
  api_providers: HostApiProvider[];
}

export function SettingsView() {
  const { meta, lastEventSeq } = useControlPlane();
  const {
    appearance,
    setAppearance,
    material,
    setMaterial,
    notificationsEnabled,
    setNotificationsEnabled,
    setHostLocked,
    pushToast,
  } = usePreferences();
  const { navigate } = useRouter();

  const [providers, setProviders] = useState<HostProvidersResponse | null>(null);
  const [apiKeyDrafts, setApiKeyDrafts] = useState<Record<string, string>>({});
  const [busyProvider, setBusyProvider] = useState<string | null>(null);

  const loadProviders = useCallback(async () => {
    try {
      const res = await fetch("/api/host-runtime/providers", {
        method: "GET",
        credentials: "same-origin",
        cache: "no-store",
      });
      if (!res.ok) return;
      const data = (await res.json()) as HostProvidersResponse;
      if (data && Array.isArray(data.cli_runtimes)) {
        setProviders(data);
      }
    } catch {
      // Optional host runtime probe; keep UI responsive if offline.
    }
  }, []);

  useEffect(() => {
    void loadProviders();
  }, [loadProviders]);

  const handleSaveApiKey = async (provider: string) => {
    const key = (apiKeyDrafts[provider] ?? "").trim();
    if (!key) return;
    setBusyProvider(provider);
    try {
      const res = await fetch("/api/host-runtime/providers/api-key", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ provider, api_key: key }),
      });
      if (res.ok) {
        setApiKeyDrafts((prev) => ({ ...prev, [provider]: "" }));
        pushToast(`Saved ${provider} API key to Host CompanyVault.`);
        await loadProviders();
      } else {
        pushToast(`Failed to save ${provider} API key.`);
      }
    } finally {
      setBusyProvider(null);
    }
  };

  const handleDeleteApiKey = async (provider: string) => {
    setBusyProvider(provider);
    try {
      const res = await fetch("/api/host-runtime/providers/api-key", {
        method: "DELETE",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ provider }),
      });
      if (res.ok) {
        pushToast(`Removed ${provider} API key from Host CompanyVault.`);
        await loadProviders();
      }
    } finally {
      setBusyProvider(null);
    }
  };

  const activeModules = resolveActiveDomainModules(meta?.active_domains);
  const activeIds = new Set(activeModules.map((m) => m.id));

  return (
    <Stack gap={12}>
      <PageHeader
        title="Settings"
        detail="Host-persisted preferences, Runtime Providers & CompanyVault, installed Domain packs, and privacy lock"
      />

      <div className="sd-split-equal">
        <Card
          title="Appearance, Surface & Alerts"
          description="Persisted by the local host bridge across desktop restarts"
          variant="raised"
          density="compact"
        >
          <Stack gap={12}>
            <Stack gap={6}>
              <Text variant="meta">Appearance</Text>
              <SegmentedControl
                label="Board Client appearance"
                value={appearance}
                onValueChange={(next) => {
                  setAppearance(next as Appearance);
                  pushToast(`Switched appearance to ${next}.`);
                }}
                options={[
                  { id: "light", label: "Light" },
                  { id: "dark", label: "Dark" },
                  { id: "auto", label: "Auto" },
                ]}
              />
            </Stack>

            <Stack gap={6}>
              <Text variant="meta">Surface Material</Text>
              <SegmentedControl
                label="Surface material"
                value={material}
                onValueChange={(next) => {
                  setMaterial(next as Material);
                  pushToast(`Surface material set to ${next}.`);
                }}
                options={[
                  { id: "neutral", label: "Neutral" },
                  { id: "paper", label: "Paper" },
                  { id: "mist", label: "Mist" },
                ]}
              />
            </Stack>

            <Switch
              label="Tier-0 Desktop Alerts (Approvals, Pauses, Daemon Errors)"
              checked={notificationsEnabled}
              onCheckedChange={(checked) => {
                setNotificationsEnabled(checked);
                pushToast(
                  checked
                    ? "Enabled Tier-0 desktop alerts."
                    : "Muted Tier-0 desktop alerts."
                );
              }}
            />
          </Stack>
        </Card>

        <Card
          title="Host Session & Privacy"
          description="Local single-writer UDS daemon binding and privacy shield (⇧⌘L)"
          variant="raised"
          density="compact"
          headerAction={
            <Button
              emphasis="soft"
              size="compact"
              shape="pill"
              onClick={() => setHostLocked(true)}
            >
              Lock Screen
            </Button>
          }
        >
          {meta ? (
            <div className="sd-facts-wrap">
              <RecordFacts
                source="GET /v1/meta"
                asOf={`seq #${lastEventSeq}`}
                facts={[
                  ...(meta.company_name?.trim()
                    ? [{ id: "name", label: "Company Name", value: meta.company_name.trim() }]
                    : []),
                  { id: "co", label: "Company ID", value: meta.company_id },
                  {
                    id: "op",
                    label: "Operational Status",
                    value: meta.operational_status ?? "live",
                  },
                  {
                    id: "principal",
                    label: "Board Principal",
                    value: meta.board_access.principal_id ?? "Unbound",
                  },
                  { id: "pid", label: "Daemon PID", value: String(meta.daemon_pid) },
                  {
                    id: "domains",
                    label: "Active Domains",
                    value: meta.active_domains.join(", ") || "core",
                  },
                ]}
              />
            </div>
          ) : (
            <Text variant="help">Connecting to local control plane...</Text>
          )}
        </Card>
      </div>

      <Card
        title="Runtime Providers & Host CompanyVault"
        description="Isolated 0o700 CLI homes and Zone 2 Company LLM Inference Proxy credentials (never stored in SQLite)"
        variant="raised"
        density="compact"
        headerAction={
          <Button
            emphasis="quiet"
            size="compact"
            shape="pill"
            onClick={() => void loadProviders()}
          >
            Refresh
          </Button>
        }
      >
        {providers ? (
          <Stack gap={12}>
            <List label="Local isolated CLI runtimes" divided>
              {providers.cli_runtimes.map((cli) => (
                <li key={cli.provider} className="yg-list-item sd-list-row-padded">
                  <Surface variant="surface" density="compact">
                    <Inline justify="between" align="center" gap={12} wrap>
                      <Stack gap={4}>
                        <Inline gap={8} align="center">
                          <Text variant="body">{cli.provider}</Text>
                          <Badge
                            tone={cli.installed && cli.logged_in ? "success" : "neutral"}
                            dot={false}
                          >
                            {!cli.installed
                              ? "Not Installed"
                              : cli.logged_in
                                ? "Authenticated"
                                : "Login Needed"}
                          </Badge>
                          <Text variant="meta" className="sd-mono">
                            adapter:{cli.adapter} · default:{cli.default_model}
                          </Text>
                        </Inline>
                        <Text variant="help" className="sd-mono">
                          Isolated home: {cli.isolated_home}
                        </Text>
                      </Stack>
                    </Inline>
                  </Surface>
                </li>
              ))}
            </List>

            <List label="Remote API providers via CompanyVault" divided>
              {providers.api_providers.map((api) => (
                <li key={api.provider} className="yg-list-item sd-list-row-padded">
                  <Surface variant="surface" density="compact">
                    <Inline justify="between" align="center" gap={12} wrap>
                      <Stack gap={4}>
                        <Inline gap={8} align="center">
                          <Text variant="body">{api.provider}</Text>
                          <Badge tone={api.configured ? "success" : "neutral"} dot={false}>
                            {api.configured ? "Keychain Configured" : "Unconfigured"}
                          </Badge>
                          <Text variant="meta" className="sd-mono">
                            {api.vault_key_ref}
                          </Text>
                        </Inline>
                      </Stack>
                      <Inline gap={8} align="center" wrap>
                        <TextField
                          label={`${api.provider} API key`}
                          hiddenLabel
                          type="password"
                          size="compact"
                          placeholder={`Enter ${api.provider} key...`}
                          value={apiKeyDrafts[api.provider] ?? ""}
                          onChange={(e) =>
                            setApiKeyDrafts((prev) => ({
                              ...prev,
                              [api.provider]: e.target.value,
                            }))
                          }
                        />
                        <Button
                          emphasis="soft"
                          size="compact"
                          shape="pill"
                          disabled={
                            busyProvider === api.provider ||
                            !(apiKeyDrafts[api.provider] ?? "").trim()
                          }
                          onClick={() => void handleSaveApiKey(api.provider)}
                        >
                          Save to Vault
                        </Button>
                        {api.configured ? (
                          <Button
                            emphasis="quiet"
                            tone="danger"
                            size="compact"
                            shape="pill"
                            disabled={busyProvider === api.provider}
                            onClick={() => void handleDeleteApiKey(api.provider)}
                          >
                            Remove
                          </Button>
                        ) : null}
                      </Inline>
                    </Inline>
                  </Surface>
                </li>
              ))}
            </List>
          </Stack>
        ) : (
          <Text variant="help">Probing host runtime providers...</Text>
        )}
      </Card>

      <Card
        title="Installed Domain Packs"
        description="Declarative External Domain plugins mounted above the core Company OS"
        variant="raised"
        density="compact"
      >
        <List label="Registered domain packs" divided>
          {REGISTERED_DOMAIN_MODULES.map((mod) => {
            const installed = activeIds.has(mod.id);
            return (
              <li key={mod.id} className="yg-list-item sd-list-row-padded">
                <Surface variant="surface" density="compact">
                  <Inline justify="between" align="center" gap={12} wrap>
                    <Stack gap={4}>
                      <Inline gap={8} align="center">
                        <Text variant="body">{mod.label}</Text>
                        <Badge tone={installed ? "success" : "neutral"} dot={false}>
                          {installed ? "Active" : "Not Installed"}
                        </Badge>
                        <Text variant="meta" className="sd-mono">
                          domain:{mod.domainKey}
                        </Text>
                      </Inline>
                      <Text variant="help">{mod.description}</Text>
                    </Stack>
                    {installed ? (
                      <Button
                        emphasis="quiet"
                        size="compact"
                        shape="pill"
                        onClick={() => navigate(mod.defaultPath)}
                      >
                        Open Module
                      </Button>
                    ) : null}
                  </Inline>
                </Surface>
              </li>
            );
          })}
        </List>
      </Card>
    </Stack>
  );
}
