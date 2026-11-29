import { useCallback, useEffect, useState } from "react";
import {
  Badge,
  Button,
  Card,
  Inline,
  List,
  Notice,
  RecordFacts,
  Select,
  Stack,
  Surface,
  Text,
  TextField,
} from "@openboa/yogurt";
import { CopyButton } from "@openboa/yogurt/motion-copy-button";
import {
  deleteHostRuntimeSecretApi,
  fetchHostRuntimeProvidersApi,
  logoutHostCliApi,
  newCommandId,
  startHostCliLoginApi,
  updateHostRuntimeProviderApi,
} from "../../api/client";
import type {
  AgentsGraphProjection,
  HostRuntimeProviderItem,
  HostRuntimeProvidersSnapshot,
} from "../../api/types";
import { useProjection } from "../../api/useProjection";
import { useControlPlane, useOutbox, usePreferences } from "../../state/store";

function authTone(
  state: HostRuntimeProviderItem["auth_state"]
): "success" | "warning" | "danger" | "neutral" {
  switch (state) {
    case "signed_in":
    case "configured":
      return "success";
    case "login_pending":
      return "warning";
    case "not_installed":
      return "danger";
    default:
      return "neutral";
  }
}

function authLabel(state: HostRuntimeProviderItem["auth_state"]): string {
  switch (state) {
    case "signed_in":
      return "Signed In";
    case "signed_out":
      return "Sign-In Required";
    case "login_pending":
      return "Login Pending";
    case "not_installed":
      return "Not Installed";
    case "configured":
      return "Key Stored";
    case "unconfigured":
      return "Not Configured";
  }
}

export function RuntimeProvidersSection() {
  const { meta, forceRefresh } = useControlPlane();
  const { outbox, canWrite, dispatchCommand } = useOutbox();
  const { pushToast } = usePreferences();

  const [snapshot, setSnapshot] = useState<HostRuntimeProvidersSnapshot | null>(
    null
  );
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busyProvider, setBusyProvider] = useState<string | null>(null);
  const [keyDrafts, setKeyDrafts] = useState<Record<string, string>>({});
  const [pathDrafts, setPathDrafts] = useState<Record<string, string>>({});
  const [agentChoices, setAgentChoices] = useState<
    Record<string, { provider: string; model: string }>
  >({});

  const agentsProj = useProjection<AgentsGraphProjection>("agents-graph");

  const loadSnapshot = useCallback(async (signal?: AbortSignal) => {
    try {
      const next = await fetchHostRuntimeProvidersApi(signal);
      setSnapshot(next);
      setLoadError(null);
    } catch (err) {
      if (signal?.aborted) return;
      setLoadError(
        err instanceof Error
          ? err.message
          : "Unable to load host runtime providers."
      );
    }
  }, []);

  useEffect(() => {
    const ac = new AbortController();
    void loadSnapshot(ac.signal);
    return () => ac.abort();
  }, [loadSnapshot]);

  // Poll while any local CLI has an active fresh sign-in challenge.
  const hasPendingLogin = Boolean(
    snapshot?.providers.some((p) => p.auth_state === "login_pending")
  );
  useEffect(() => {
    if (!hasPendingLogin) return;
    const timer = window.setInterval(() => {
      void loadSnapshot();
    }, 2500);
    return () => window.clearInterval(timer);
  }, [hasPendingLogin, loadSnapshot]);

  const cliProviders = (snapshot?.providers ?? []).filter(
    (p) => p.kind === "local_cli"
  );
  const apiProviders = (snapshot?.providers ?? []).filter(
    (p) => p.kind === "remote_api"
  );
  const activeAgents = (agentsProj.data?.nodes ?? []).filter(
    (n) => !n.archived
  );
  const canRebindAgent =
    canWrite &&
    Boolean(meta) &&
    Boolean(
      meta?.supported_commands?.["update_agent_runtime_binding"]?.includes(
        "runtime-binding-command-v1"
      )
    );
  const isSubmittingCmd = outbox.lifecycle === "submitting";

  async function handleStartLogin(provider: HostRuntimeProviderItem) {
    setBusyProvider(provider.provider);
    try {
      const next = await startHostCliLoginApi(provider.provider);
      setSnapshot(next);
      pushToast(
        `Started fresh isolated sign-in for ${provider.label}. Complete verification in your browser.`
      );
    } catch (err) {
      pushToast(
        err instanceof Error ? err.message : `Failed to start ${provider.label} login.`
      );
    } finally {
      setBusyProvider(null);
    }
  }

  async function handleLogout(provider: HostRuntimeProviderItem) {
    setBusyProvider(provider.provider);
    try {
      const next = await logoutHostCliApi(provider.provider);
      setSnapshot(next);
      pushToast(`Signed out ${provider.label} inside Sourdough isolated environment.`);
    } catch (err) {
      pushToast(
        err instanceof Error ? err.message : `Failed to sign out ${provider.label}.`
      );
    } finally {
      setBusyProvider(null);
    }
  }

  async function handleModelChange(providerId: string, model: string) {
    setBusyProvider(providerId);
    try {
      const next = await updateHostRuntimeProviderApi(providerId, {
        default_model: model,
      });
      setSnapshot(next);
      pushToast(`Updated default model for ${providerId} to ${model}.`);
    } catch (err) {
      pushToast(
        err instanceof Error ? err.message : "Failed to update default model."
      );
    } finally {
      setBusyProvider(null);
    }
  }

  async function handleSaveExecutable(provider: HostRuntimeProviderItem) {
    const raw = (pathDrafts[provider.provider] ?? provider.executable_override ?? "").trim();
    setBusyProvider(provider.provider);
    try {
      const next = await updateHostRuntimeProviderApi(provider.provider, {
        executable_path: raw,
        clear_executable_override: raw.length === 0,
      });
      setSnapshot(next);
      pushToast(
        raw
          ? `Saved ${provider.label} executable override.`
          : `Reset ${provider.label} executable to auto-detect newest version.`
      );
    } catch (err) {
      pushToast(
        err instanceof Error ? err.message : "Invalid executable path."
      );
    } finally {
      setBusyProvider(null);
    }
  }

  async function handleSaveApiKey(provider: HostRuntimeProviderItem) {
    const rawKey = (keyDrafts[provider.provider] ?? "").trim();
    if (!rawKey) {
      pushToast("Enter an API key before saving.");
      return;
    }
    setBusyProvider(provider.provider);
    try {
      const next = await updateHostRuntimeProviderApi(provider.provider, {
        api_key: rawKey,
      });
      setSnapshot(next);
      setKeyDrafts((prev) => ({ ...prev, [provider.provider]: "" }));
      pushToast(`Saved ${provider.label} key securely to host Keychain.`);
    } catch (err) {
      pushToast(
        err instanceof Error ? err.message : `Failed to store ${provider.label} key.`
      );
    } finally {
      setBusyProvider(null);
    }
  }

  async function handleRemoveApiKey(provider: HostRuntimeProviderItem) {
    setBusyProvider(provider.provider);
    try {
      const next = await deleteHostRuntimeSecretApi(provider.provider);
      setSnapshot(next);
      pushToast(`Removed ${provider.label} key from host Keychain.`);
    } catch (err) {
      pushToast(
        err instanceof Error ? err.message : `Failed to remove ${provider.label} key.`
      );
    } finally {
      setBusyProvider(null);
    }
  }

  async function handleApplyAgentRuntime(
    agentId: string,
    agentName: string,
    providerId: string,
    model: string
  ) {
    if (!meta) return;
    const providerInfo = snapshot?.providers.find((p) => p.provider === providerId);
    if (!providerInfo) return;
    const outcome = await dispatchCommand({
      company_id: meta.company_id,
      command_id: newCommandId("rebind"),
      command_type: "update_agent_runtime_binding",
      contract_version: "runtime-binding-command-v1",
      preconditions: {
        charter_revision: meta.charter_revision,
        agent_id: agentId,
      },
      payload: {
        provider: providerId,
        model,
        revision: "2026-11",
        sandbox_backend: providerInfo.sandbox_backend,
        credential_handle_ref: providerInfo.credential_handle_ref,
      },
      label: `Rebind ${agentName} to ${providerId} / ${model}`,
      sent_ns: Date.now() * 1_000_000,
    });
    if (outcome === "applied") {
      pushToast(`Updated ${agentName} runtime to ${providerId} · ${model}.`);
      agentsProj.refetch();
      await forceRefresh();
    }
  }

  return (
    <Stack gap={12}>
      <Card
        title="Agent Runtimes & Providers"
        description="Isolated Sourdough-only CLI sign-in (Codex CLI & Google Gemini CLI) and host Keychain API providers"
        variant="raised"
        density="compact"
        headerAction={
          <Button
            emphasis="quiet"
            size="compact"
            shape="pill"
            onClick={() => void loadSnapshot()}
          >
            Refresh
          </Button>
        }
      >
        <Stack gap={12}>
          <Notice
            title="Isolated Sourdough runtime environment"
            tone="neutral"
          >
            Local CLI runtimes store credentials strictly inside Sourdough&apos;s own
            application directories and require a fresh sign-in. Personal host{" "}
            <span className="sd-mono">~/.codex</span> and{" "}
            <span className="sd-mono">~/.gemini</span> sessions are never inherited or
            copied. Remote API keys are stored exclusively in host Keychain.
          </Notice>

          {loadError ? (
            <Notice title="Host runtime manager unavailable" tone="warning">
              {loadError}
            </Notice>
          ) : null}

          <div className="sd-split-equal">
            {cliProviders.map((provider) => {
              const busy = busyProvider === provider.provider;
              const pathValue =
                pathDrafts[provider.provider] ??
                provider.executable_override ??
                "";
              const modelOptions = Array.from(
                new Set([provider.default_model, ...provider.suggested_models])
              ).map((m) => ({ id: m, label: m }));

              return (
                <Surface
                  key={provider.provider}
                  variant="surface"
                  density="compact"
                >
                  <Stack gap={8}>
                    <Inline justify="between" align="center" gap={8} wrap>
                      <Inline gap={8} align="center">
                        <Text variant="body">{provider.label}</Text>
                        <Badge tone={authTone(provider.auth_state)} dot={false}>
                          {authLabel(provider.auth_state)}
                        </Badge>
                      </Inline>
                      <Inline gap={6}>
                        <Button
                          tone="brand"
                          size="compact"
                          shape="pill"
                          disabled={!canWrite || !provider.installed || busy}
                          onClick={() => void handleStartLogin(provider)}
                        >
                          {provider.auth_state === "signed_in"
                            ? "Re-Sign In"
                            : "Sign In (Fresh)"}
                        </Button>
                        {provider.auth_state === "signed_in" ||
                        provider.auth_state === "login_pending" ? (
                          <Button
                            emphasis="soft"
                            size="compact"
                            shape="pill"
                            disabled={!canWrite || busy}
                            onClick={() => void handleLogout(provider)}
                          >
                            Sign Out
                          </Button>
                        ) : null}
                      </Inline>
                    </Inline>

                    <Text variant="help">{provider.auth_detail}</Text>

                    {provider.login_challenge ? (
                      <Notice
                        title="Complete fresh sign-in in browser"
                        tone="warning"
                      >
                        <Stack gap={6}>
                          {provider.login_challenge.verification_url ? (
                            <Inline gap={8} align="center" wrap>
                              <Text variant="meta">URL:</Text>
                              <Text variant="body" className="sd-mono">
                                {provider.login_challenge.verification_url}
                              </Text>
                              <CopyButton
                                value={provider.login_challenge.verification_url}
                                presentation="quiet"
                              />
                            </Inline>
                          ) : null}
                          {provider.login_challenge.user_code ? (
                            <Inline gap={8} align="center" wrap>
                              <Text variant="meta">One-Time Code:</Text>
                              <Text variant="body" className="sd-mono">
                                {provider.login_challenge.user_code}
                              </Text>
                              <CopyButton
                                value={provider.login_challenge.user_code}
                                presentation="quiet"
                              />
                            </Inline>
                          ) : null}
                          {!provider.login_challenge.verification_url &&
                          provider.login_challenge.status_text ? (
                            <Text variant="meta">
                              {provider.login_challenge.status_text}
                            </Text>
                          ) : null}
                        </Stack>
                      </Notice>
                    ) : null}

                    <div className="sd-facts-wrap">
                      <RecordFacts
                        source="Host Runtime"
                        asOf={provider.detected_version ?? "Not detected"}
                        facts={[
                          {
                            id: "home",
                            label: "Isolated Home",
                            value: provider.isolated_home ?? "—",
                          },
                          {
                            id: "bin",
                            label: "CLI Binary",
                            value: provider.executable_path ?? "Not installed",
                          },
                        ]}
                      />
                    </div>

                    <Select
                      label={`${provider.label} default model`}
                      size="compact"
                      disabled={!canWrite || busy}
                      value={provider.default_model}
                      onValueChange={(nextModel) =>
                        void handleModelChange(provider.provider, nextModel)
                      }
                      options={modelOptions}
                    />

                    <Inline gap={8} align="end" wrap>
                      <div style={{ flex: "1 1 200px" }}>
                        <TextField
                          label="CLI executable override (optional)"
                          value={pathValue}
                          disabled={!canWrite || busy}
                          placeholder="Auto-detect newest installed binary"
                          onChange={(e) =>
                            setPathDrafts((prev) => ({
                              ...prev,
                              [provider.provider]: e.target.value,
                            }))
                          }
                        />
                      </div>
                      <Button
                        emphasis="soft"
                        size="compact"
                        shape="pill"
                        disabled={!canWrite || busy}
                        onClick={() => void handleSaveExecutable(provider)}
                      >
                        Save Path
                      </Button>
                    </Inline>
                  </Stack>
                </Surface>
              );
            })}
          </div>

          <Stack gap={8}>
            <Text variant="meta">Direct API Providers (Host Keychain)</Text>
            <List label="Remote API providers" divided>
              {apiProviders.map((provider) => {
                const busy = busyProvider === provider.provider;
                const modelOptions = Array.from(
                  new Set([provider.default_model, ...provider.suggested_models])
                ).map((m) => ({ id: m, label: m }));
                return (
                  <li
                    key={provider.provider}
                    className="yg-list-item sd-list-row-padded"
                  >
                    <Surface variant="surface" density="compact">
                      <Stack gap={8}>
                        <Inline justify="between" align="center" gap={8} wrap>
                          <Inline gap={8} align="center">
                            <Text variant="body">{provider.label}</Text>
                            <Badge
                              tone={authTone(provider.auth_state)}
                              dot={false}
                            >
                              {provider.key_hint
                                ? `Key ${provider.key_hint}`
                                : authLabel(provider.auth_state)}
                            </Badge>
                            {provider.credential_handle_ref ? (
                              <Text variant="meta" className="sd-mono">
                                {provider.credential_handle_ref}
                              </Text>
                            ) : null}
                          </Inline>
                          {provider.ready ? (
                            <Button
                              emphasis="quiet"
                              size="compact"
                              shape="pill"
                              disabled={!canWrite || busy}
                              onClick={() => void handleRemoveApiKey(provider)}
                            >
                              Remove Key
                            </Button>
                          ) : null}
                        </Inline>

                        <Inline gap={8} align="end" wrap>
                          <div
                            data-agent-secret=""
                            style={{ flex: "1 1 240px" }}
                          >
                            <TextField
                              label={`${provider.label} Key`}
                              type="password"
                              autoComplete="off"
                              disabled={!canWrite || busy}
                              value={keyDrafts[provider.provider] ?? ""}
                              placeholder={
                                provider.ready
                                  ? "Enter new key to rotate Keychain secret"
                                  : "Paste API key to store in host Keychain"
                              }
                              onChange={(e) =>
                                setKeyDrafts((prev) => ({
                                  ...prev,
                                  [provider.provider]: e.target.value,
                                }))
                              }
                            />
                          </div>
                          <Button
                            size="compact"
                            shape="pill"
                            disabled={
                              !canWrite ||
                              busy ||
                              !(keyDrafts[provider.provider] ?? "").trim()
                            }
                            onClick={() => void handleSaveApiKey(provider)}
                          >
                            Save Key
                          </Button>
                          <div style={{ flex: "0 1 220px" }}>
                            <Select
                              label={`${provider.label} default model`}
                              size="compact"
                              disabled={!canWrite || busy}
                              value={provider.default_model}
                              onValueChange={(nextModel) =>
                                void handleModelChange(
                                  provider.provider,
                                  nextModel
                                )
                              }
                              options={modelOptions}
                            />
                          </div>
                        </Inline>
                      </Stack>
                    </Surface>
                  </li>
                );
              })}
            </List>
          </Stack>
        </Stack>
      </Card>

      {activeAgents.length > 0 && snapshot ? (
        <Card
          title="Agent Runtime Bindings"
          description="Assign each active company employee to a configured provider and model"
          variant="raised"
          density="compact"
        >
          <List label="Company agent runtime bindings" divided>
            {activeAgents.map((agent) => {
              const currentProvider =
                agent.runtime_binding?.provider ?? "codex_cli";
              const currentModel =
                agent.runtime_binding?.model ?? "gpt-6-luna";
              const chosen = agentChoices[agent.agent_id] ?? {
                provider: currentProvider,
                model: currentModel,
              };
              const chosenMeta = snapshot.providers.find(
                (p) => p.provider === chosen.provider
              );
              const providerOptions = snapshot.providers.map((p) => ({
                id: p.provider,
                label: `${p.label}${p.ready ? "" : " (Setup required)"}`,
              }));
              const modelList = Array.from(
                new Set([
                  chosen.model,
                  ...(chosenMeta
                    ? [chosenMeta.default_model, ...chosenMeta.suggested_models]
                    : []),
                ])
              ).map((m) => ({ id: m, label: m }));
              const unchanged =
                chosen.provider === currentProvider &&
                chosen.model === currentModel;

              return (
                <li
                  key={agent.agent_id}
                  className="yg-list-item sd-list-row-padded"
                >
                  <Surface variant="surface" density="compact">
                    <Inline justify="between" align="end" gap={12} wrap>
                      <Stack gap={4}>
                        <Inline gap={8} align="center">
                          <Text variant="body">{agent.display_name}</Text>
                          <Badge tone="neutral" dot={false}>
                            {agent.role_label}
                          </Badge>
                          <Text variant="meta" className="sd-mono">
                            {currentProvider} · {currentModel}
                          </Text>
                        </Inline>
                      </Stack>

                      <Inline gap={8} align="end" wrap>
                        <Select
                          label={`Provider for ${agent.display_name}`}
                          size="compact"
                          disabled={!canRebindAgent || isSubmittingCmd}
                          value={chosen.provider}
                          onValueChange={(nextProvider) => {
                            const nextMeta = snapshot.providers.find(
                              (p) => p.provider === nextProvider
                            );
                            setAgentChoices((prev) => ({
                              ...prev,
                              [agent.agent_id]: {
                                provider: nextProvider,
                                model: nextMeta?.default_model ?? chosen.model,
                              },
                            }));
                          }}
                          options={providerOptions}
                        />
                        <Select
                          label={`Model for ${agent.display_name}`}
                          size="compact"
                          disabled={!canRebindAgent || isSubmittingCmd}
                          value={chosen.model}
                          onValueChange={(nextModel) =>
                            setAgentChoices((prev) => ({
                              ...prev,
                              [agent.agent_id]: {
                                provider: chosen.provider,
                                model: nextModel,
                              },
                            }))
                          }
                          options={modelList}
                        />
                        <Button
                          tone="brand"
                          size="compact"
                          shape="pill"
                          disabled={
                            !canRebindAgent || isSubmittingCmd || unchanged
                          }
                          onClick={() =>
                            void handleApplyAgentRuntime(
                              agent.agent_id,
                              agent.display_name,
                              chosen.provider,
                              chosen.model
                            )
                          }
                        >
                          Apply
                        </Button>
                      </Inline>
                    </Inline>
                  </Surface>
                </li>
              );
            })}
          </List>
        </Card>
      ) : null}
    </Stack>
  );
}
