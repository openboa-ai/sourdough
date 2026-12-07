import { useEffect, useMemo, useState } from "react";
import { Badge, Button, Card, Inline, Notice, Select, Stack, Text } from "@openboa/yogurt";
import type { ConnectorItem } from "../api/types";
import {
  computeEffectiveConnectorAccess,
  resolvePermissionPresetsForConnector,
  type EffectiveEmployeeAccess,
} from "./connectorAccess";
import { useCompany } from "../state/companyStore";
import { agentDisplayName } from "../state/format";

export function ConnectorAccessPanel({ connector }: { connector: ConnectorItem }) {
  const { client, data, refreshAll, pushToast } = useCompany();
  const presets = useMemo(
    () => resolvePermissionPresetsForConnector(connector, data.catalogPresets),
    [connector, data.catalogPresets],
  );
  const [selectedPresetId, setSelectedPresetId] = useState<string>(
    () => presets[0]?.preset_id ?? "full",
  );
  const [busyAgentId, setBusyAgentId] = useState<string | null>(null);

  useEffect(() => {
    if (!presets.some((p) => p.preset_id === selectedPresetId)) {
      setSelectedPresetId(presets[0]?.preset_id ?? "full");
    }
  }, [presets, selectedPresetId]);

  const effectiveRows = useMemo(
    () =>
      computeEffectiveConnectorAccess({
        connector,
        agents: data.agents,
        policies: data.policies,
        bindings: data.policyBindings,
        configSnapshot: data.configSnapshot,
      }),
    [connector, data.agents, data.policies, data.policyBindings, data.configSnapshot],
  );

  const activePreset =
    presets.find((p) => p.preset_id === selectedPresetId) ?? presets[0] ?? null;

  const handleGrant = async (row: EffectiveEmployeeAccess) => {
    if (!client || !activePreset) return;
    setBusyAgentId(row.agent.agent_id);
    try {
      const resourceScope = `connector:${connector.name}`;
      const policyName = `connector-access-${connector.name}-${activePreset.preset_id}`;
      const existing = data.policies.find((p) => p.name === policyName);
      const statements = activePreset.action_patterns.map((action_pattern) => ({
        effect: "allow" as const,
        action_pattern,
        resource_pattern: resourceScope,
        condition: {},
      }));
      const upserted = await client.callAction<{ policy_id: string }>("policy.upsert", {
        name: policyName,
        description: `${activePreset.label} on connector '${connector.name}'`,
        ...(existing ? { expected_version: existing.version } : {}),
        statements,
      });

      // Extend any active boundary policy on this employee that lacks a connector allowance
      // (scoped strictly to connector:<name> so Revoke can cleanly remove it).
      for (const boundary of row.restrictingBoundaryPolicies) {
        const currentStmts = (boundary.statements ?? []).map((st) => ({
          effect: st.effect,
          action_pattern: st.action_pattern,
          resource_pattern: st.resource_pattern,
          condition: st.condition ?? {},
        }));
        const alreadyCovered = currentStmts.some(
          (st) =>
            st.effect === "allow" &&
            (st.action_pattern === `connector.${connector.name}.*` ||
              st.action_pattern === "connector.*") &&
            (st.resource_pattern === "*" || st.resource_pattern === resourceScope),
        );
        if (!alreadyCovered) {
          await client.callAction("policy.upsert", {
            name: boundary.name,
            description: boundary.description,
            expected_version: boundary.version,
            statements: [
              ...currentStmts,
              {
                effect: "allow",
                action_pattern: `connector.${connector.name}.*`,
                resource_pattern: resourceScope,
                condition: {},
              },
            ],
          });
        }
      }

      await client.callAction("policy.binding", {
        mode: "bind",
        subject_id: row.subjectId,
        policy_id: upserted.policy_id,
        binding_kind: "grant",
        resource_scope: resourceScope,
        reason: `Board granted ${activePreset.label} on ${connector.name}`,
      });
      pushToast(
        `Granted ${agentDisplayName(row.agent)} "${activePreset.label}" on '${connector.name}'.`,
      );
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not grant connector access.");
    } finally {
      setBusyAgentId(null);
    }
  };

  const handleRevoke = async (row: EffectiveEmployeeAccess) => {
    if (
      !client ||
      (row.connectorGrantBindingIds.length === 0 && row.extendedConnectorPolicies.length === 0)
    ) {
      return;
    }
    setBusyAgentId(row.agent.agent_id);
    try {
      const resourceScope = `connector:${connector.name}`;
      for (const bindingId of row.connectorGrantBindingIds) {
        await client.callAction("policy.binding", {
          mode: "revoke",
          binding_id: bindingId,
        });
      }
      // Cleanly remove any Board-appended scoped connector allowance on shared boundary/grant policies.
      for (const pol of row.extendedConnectorPolicies) {
        const remaining = (pol.statements ?? [])
          .filter(
            (st) =>
              !(
                st.effect === "allow" &&
                st.action_pattern === `connector.${connector.name}.*` &&
                st.resource_pattern === resourceScope
              ),
          )
          .map((st) => ({
            effect: st.effect,
            action_pattern: st.action_pattern,
            resource_pattern: st.resource_pattern,
            condition: st.condition ?? {},
          }));
        if (remaining.length > 0 && remaining.length < (pol.statements ?? []).length) {
          await client.callAction("policy.upsert", {
            name: pol.name,
            description: pol.description,
            expected_version: pol.version,
            statements: remaining,
          });
        }
      }
      pushToast(`Revoked '${connector.name}' access from ${agentDisplayName(row.agent)}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not revoke connector access.");
    } finally {
      setBusyAgentId(null);
    }
  };

  const liveBlocked = effectiveRows.some((r) => r.status === "blocked_live_guardrail");

  return (
    <Card
      title="Effective employee access"
      description="Computed from grant ∩ boundary − deny on this connector."
      headerAction={
        presets.length > 1 ? (
          <Select
            id={`conn-preset-${connector.name}`}
            label="Grant preset"
            options={presets.map((p) => ({ id: p.preset_id, label: p.label }))}
            value={activePreset?.preset_id ?? "full"}
            onValueChange={setSelectedPresetId}
          />
        ) : undefined
      }
    >
      <Stack gap={10}>
        {liveBlocked && (
          <Notice tone="warning" title="Live connector guardrail active">
            This connector runs in environment=&quot;live&quot; while company governance keeps
            allow_live_connectors disabled. Autonomous employees stay blocked until Board enables
            live connector execution in System settings.
          </Notice>
        )}

        {effectiveRows.length === 0 ? (
          <Text variant="help">No active employees in this company yet.</Text>
        ) : (
          <div>
            {effectiveRows.map((row) => {
              const busy = busyAgentId === row.agent.agent_id;
              const canRevoke =
                row.connectorGrantBindingIds.length > 0 ||
                row.extendedConnectorPolicies.length > 0;
              const badgeTone =
                row.status === "allowed"
                  ? "success"
                  : row.status === "denied" || row.status === "blocked_live_guardrail"
                    ? "danger"
                    : row.status === "blocked_boundary"
                      ? "warning"
                      : "neutral";
              const badgeLabel =
                row.status === "allowed"
                  ? "Allowed"
                  : row.status === "blocked_live_guardrail"
                    ? "Blocked (live guardrail)"
                    : row.status === "blocked_boundary"
                      ? "Blocked (boundary)"
                      : row.status === "denied"
                        ? "Denied"
                        : "No access";
              return (
                <div key={row.agent.agent_id} className="sd-access-row">
                  <Inline gap={8} align="center" wrap>
                    <span className="sd-label">{agentDisplayName(row.agent)}</span>
                    <Badge tone={badgeTone} dot={false}>
                      {badgeLabel}
                    </Badge>
                    {row.grantedPatterns.length > 0 && (
                      <Text variant="meta">{row.grantedPatterns.join(", ")}</Text>
                    )}
                  </Inline>
                  <Inline gap={6}>
                    {canRevoke && (
                      <Button
                        type="button"
                        size="compact"
                        emphasis="quiet"
                        tone="danger"
                        disabled={busy}
                        onClick={() => void handleRevoke(row)}
                      >
                        Revoke
                      </Button>
                    )}
                    <Button
                      type="button"
                      size="compact"
                      emphasis="soft"
                      disabled={busy || !activePreset}
                      onClick={() => void handleGrant(row)}
                    >
                      {row.status === "allowed" ? "Update grant" : "Grant"}
                    </Button>
                  </Inline>
                </div>
              );
            })}
          </div>
        )}
      </Stack>
    </Card>
  );
}
