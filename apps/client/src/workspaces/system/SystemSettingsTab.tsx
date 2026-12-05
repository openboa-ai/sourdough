import { useEffect, useMemo, useState } from "react";
import {
  Badge,
  Button,
  Card,
  CodeBlock,
  DisclosureRow,
  Inline,
  Notice,
  Stack,
  Surface,
  Text,
  Textarea,
} from "@openboa/yogurt";
import { AdminApiError } from "../../api/client";
import type { BackendHealthEntry } from "../../api/types";
import { SchemaFormFields } from "../../external/SchemaFormFields";
import { useCompany } from "../../state/companyStore";

export function SystemSettingsTab() {
  const { client, data, refreshAll, pushToast } = useCompany();

  const [configObj, setConfigObj] = useState<Record<string, unknown>>({});
  const [configDraft, setConfigDraft] = useState("");
  const [draftBaseHash, setDraftBaseHash] = useState<string | null>(null);
  const [replacePaths, setReplacePaths] = useState<string[]>([]);
  const [isDirty, setIsDirty] = useState(false);
  const [configConflict, setConfigConflict] = useState<string | null>(null);
  const [savingConfig, setSavingConfig] = useState(false);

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

  const healthEntries = useMemo(() => {
    const raw = data.configSnapshot?.backend_health ?? {};
    return Object.entries(raw)
      .filter(([, v]) => v && typeof v === "object" && "ok" in (v as Record<string, unknown>))
      .map(([k, v]) => [k, v as BackendHealthEntry] as const);
  }, [data.configSnapshot]);

  return (
    <Stack gap={16}>
      {healthEntries.length > 0 && (
        <Surface variant="surface" density="compact">
          <Stack gap={8}>
            <Text variant="cap">Control Plane Backend Health</Text>
            <Inline gap={8} wrap>
              {healthEntries.map(([name, info]) => (
                <Badge key={name} tone={info.ok ? "success" : "danger"} dot={false}>
                  {name.replace(/_/g, " ")}: {info.backend} (
                  {info.ok ? "ok" : info.detail ?? "degraded"})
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
                      <Text variant="cap">
                        Server Latest ({data.configSnapshot.base_hash.slice(0, 8)})
                      </Text>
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
}
