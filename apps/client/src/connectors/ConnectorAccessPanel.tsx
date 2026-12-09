import { useEffect, useMemo, useState } from "react";
import { Badge, Button, Card, Inline, Notice, Select, Stack, Text } from "@openboa/yogurt";
import type { ConnectorItem } from "../api/types";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import {
  arePatternsBlockedByBoundaries,
  computeEffectiveConnectorAccess,
  resolvePermissionPresetsForConnector,
  resourceMatches,
  type EffectiveEmployeeAccess,
} from "./connectorAccess";
import { useCompany } from "../state/companyStore";
import { agentDisplayName } from "../state/format";

export function ConnectorAccessPanel({ connector }: { connector: ConnectorItem }) {
  const { connected, client, data, refreshAll, pushToast } = useCompany();
  const presets = useMemo(
    () => resolvePermissionPresetsForConnector(connector, data.catalogPresets),
    [connector, data.catalogPresets],
  );
  const [selectedPresetId, setSelectedPresetId] = useState<string>(
    () => presets[0]?.preset_id ?? "full",
  );
  const [busyAgentId, setBusyAgentId] = useState<string | null>(null);
  const [boundaryAdjustRow, setBoundaryAdjustRow] = useState<EffectiveEmployeeAccess | null>(null);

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
  const offline = !connected || !client;

  const handleGrant = async (row: EffectiveEmployeeAccess) => {
    if (!client || !connected || !activePreset) return;
    setBusyAgentId(row.agent.agent_id);
    try {
      const resourceScope = `connector:${connector.name}`;
      const policyName = `conn-grant-${connector.name}-${row.agent.agent_id}`;
      const existing = data.policies.find((p) => p.name === policyName);
      const statements = activePreset.action_patterns.map((action_pattern) => ({
        effect: "allow" as const,
        action_pattern,
        resource_pattern: resourceScope,
        condition: {},
      }));
      const upserted = await client.callAction<{ policy_id: string }>("policy.upsert", {
        name: policyName,
        description: `${activePreset.label} on connector '${connector.name}' for ${row.agent.agent_id}`,
        ...(existing ? { expected_version: existing.version } : {}),
        statements,
      });

      const alreadyBoundSamePolicy = row.connectorGrantBindings.some(
        (b) => b.policy_id === upserted.policy_id && b.resource_scope === resourceScope,
      );
      if (!alreadyBoundSamePolicy) {
        await client.callAction("policy.binding", {
          mode: "bind",
          subject_id: row.subjectId,
          policy_id: upserted.policy_id,
          binding_kind: "grant",
          resource_scope: resourceScope,
          reason: `Board granted ${activePreset.label} on ${connector.name}`,
        });
      }

      // Replace any stale prior connector grant bindings for this employee on this connector.
      for (const stale of row.connectorGrantBindings) {
        if (stale.policy_id !== upserted.policy_id || stale.resource_scope !== resourceScope) {
          await client.callAction("policy.binding", {
            mode: "revoke",
            binding_id: stale.binding_id,
          });
        }
      }

      const subjectBindings = data.policyBindings.filter((b) => b.subject_id === row.subjectId);
      const blockedAfterGrant = arePatternsBlockedByBoundaries(
        subjectBindings,
        activePreset.action_patterns,
        connector.name,
      );
      pushToast(
        blockedAfterGrant
          ? `Granted ${agentDisplayName(row.agent)} "${activePreset.label}" on '${connector.name}'. Employee boundary still blocks execution — review "Adjust boundary…".`
          : `Granted ${agentDisplayName(row.agent)} "${activePreset.label}" on '${connector.name}'.`,
      );
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not grant connector access.");
    } finally {
      setBusyAgentId(null);
    }
  };

  const handleAdjustBoundaryConfirmed = async () => {
    if (!client || !connected || !boundaryAdjustRow) return;
    const row = boundaryAdjustRow;
    setBusyAgentId(row.agent.agent_id);
    try {
      const resourceScope = `connector:${connector.name}`;
      const policyById = new Map(data.policies.map((p) => [p.policy_id, p]));
      const patternsToAllow =
        row.grantedPatterns.length > 0
          ? row.grantedPatterns
          : (activePreset?.action_patterns ?? [`connector.${connector.name}.*`]);
      const multipleRestricting = row.restrictingBoundaryBindings.length > 1;
      const dedicatedPrefix = `agent-boundary-${row.agent.agent_id}`;
      const updatedNames: string[] = [];

      // Clone each restricting shared boundary individually so multi-boundary intersections
      // (B1 ∩ B2) are NEVER widened into unions (B1 ∪ B2) and shared policies stay untouched.
      for (const sharedBinding of row.restrictingBoundaryBindings) {
        const sourcePol = policyById.get(sharedBinding.policy_id);
        const alreadyDedicated =
          sharedBinding.policy_name === dedicatedPrefix ||
          sharedBinding.policy_name.startsWith(`${dedicatedPrefix}-`);
        const targetName = alreadyDedicated
          ? sharedBinding.policy_name
          : multipleRestricting
            ? `${dedicatedPrefix}-${sharedBinding.policy_id.slice(-8)}`
            : dedicatedPrefix;
        const existingTarget = data.policies.find((p) => p.name === targetName);
        const bindingScopeCoversConnector = resourceMatches(
          sharedBinding.resource_scope,
          resourceScope,
        );

        const nextStatements: Array<{
          effect: "allow" | "deny" | "require_approval";
          action_pattern: string;
          resource_pattern: string;
          condition: Record<string, unknown>;
        }> = [];
        const seenKey = new Set<string>();
        const pushUnique = (st: {
          effect: "allow" | "deny" | "require_approval";
          action_pattern: string;
          resource_pattern: string;
          condition?: Record<string, unknown>;
        }) => {
          const cond = st.condition ?? {};
          const key = `${st.effect}|${st.action_pattern}|${st.resource_pattern}|${JSON.stringify(cond)}`;
          if (seenKey.has(key)) return;
          seenKey.add(key);
          nextStatements.push({
            effect: st.effect,
            action_pattern: st.action_pattern,
            resource_pattern: st.resource_pattern,
            condition: cond,
          });
        };

        const rawStatements = sourcePol?.statements ?? sharedBinding.statements ?? [];
        for (const st of rawStatements) {
          // If the old binding had a narrower resource_scope that excluded this connector,
          // preserve that scope on cloned statements before widening binding resource_scope to "*".
          const effectiveRes =
            !bindingScopeCoversConnector && st.resource_pattern === "*"
              ? sharedBinding.resource_scope
              : st.resource_pattern;
          pushUnique({ ...st, resource_pattern: effectiveRes });
        }

        for (const action_pattern of patternsToAllow) {
          pushUnique({
            effect: "allow",
            action_pattern,
            resource_pattern: resourceScope,
            condition: {},
          });
        }

        const upserted = await client.callAction<{ policy_id: string }>("policy.upsert", {
          name: targetName,
          description: `Dedicated authority ceiling for ${row.agent.agent_id} (cloned from '${sharedBinding.policy_name}' with scoped '${connector.name}' allowance)`,
          ...(existingTarget ? { expected_version: existingTarget.version } : {}),
          statements: nextStatements,
        });
        updatedNames.push(targetName);

        const nextBindingScope = bindingScopeCoversConnector ? sharedBinding.resource_scope : "*";
        const alreadyBoundSame = data.policyBindings.some(
          (b) =>
            b.subject_id === row.subjectId &&
            b.binding_kind === "boundary" &&
            b.policy_id === upserted.policy_id &&
            b.resource_scope === nextBindingScope,
        );
        if (!alreadyBoundSame) {
          await client.callAction("policy.binding", {
            mode: "bind",
            subject_id: row.subjectId,
            policy_id: upserted.policy_id,
            binding_kind: "boundary",
            resource_scope: nextBindingScope,
            reason: `Board created dedicated employee boundary for '${connector.name}'`,
          });
        }

        if (
          sharedBinding.policy_id !== upserted.policy_id ||
          sharedBinding.resource_scope !== nextBindingScope
        ) {
          await client.callAction("policy.binding", {
            mode: "revoke",
            binding_id: sharedBinding.binding_id,
          });
        }
      }

      pushToast(
        `Assigned dedicated boundary (${updatedNames.join(", ")}) to ${agentDisplayName(row.agent)} without mutating shared policies.`,
      );
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not adjust employee boundary.");
    } finally {
      setBusyAgentId(null);
    }
  };

  const handleRevoke = async (row: EffectiveEmployeeAccess) => {
    if (!client || !connected || row.connectorGrantBindingIds.length === 0) {
      return;
    }
    setBusyAgentId(row.agent.agent_id);
    try {
      for (const bindingId of row.connectorGrantBindingIds) {
        await client.callAction("policy.binding", {
          mode: "revoke",
          binding_id: bindingId,
        });
      }
      pushToast(`Revoked '${connector.name}' grant from ${agentDisplayName(row.agent)}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not revoke connector access.");
    } finally {
      setBusyAgentId(null);
    }
  };

  const effectBlocked = effectiveRows.some((r) => r.status === "blocked_effect_policy");
  const approvalGated = effectiveRows.some((r) => r.status === "requires_approval");

  return (
    <Card
      title="Effective employee access"
      description="Computed from external_effect_policy ∩ grant ∩ boundary − deny on this connector."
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
        {effectBlocked && (
          <Notice tone="danger" title="Blocked by company external_effect_policy">
            Granted actions on this connector are currently denied by company.external_effect_policy
            (e.g. financial_commit=&quot;deny&quot;). Update external_effect_policy in System
            settings or reclassify action effect_class in connector call_policy.
          </Notice>
        )}
        {!effectBlocked && approvalGated && (
          <Notice tone="warning" title="Approval gate active">
            Some granted actions require Board or supervisor sign-off via approval_requests before
            execution (external_commit or require_approval policy).
          </Notice>
        )}

        {effectiveRows.length === 0 ? (
          <Text variant="help">No active employees in this company yet.</Text>
        ) : (
          <div>
            {effectiveRows.map((row) => {
              const busy = busyAgentId === row.agent.agent_id;
              const canRevoke = row.connectorGrantBindingIds.length > 0;
              const badgeTone =
                row.status === "allowed"
                  ? "success"
                  : row.status === "denied" || row.status === "blocked_effect_policy"
                    ? "danger"
                    : row.status === "blocked_boundary" || row.status === "requires_approval"
                      ? "warning"
                      : "neutral";
              const badgeLabel =
                row.status === "allowed"
                  ? "Allowed"
                  : row.status === "requires_approval"
                    ? "Requires approval"
                    : row.status === "blocked_effect_policy"
                      ? "Blocked (effect policy)"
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
                    {row.status === "blocked_boundary" && (
                      <Button
                        type="button"
                        size="compact"
                        emphasis="quiet"
                        tone="danger"
                        disabled={offline || busy}
                        onClick={() => setBoundaryAdjustRow(row)}
                      >
                        Adjust boundary…
                      </Button>
                    )}
                    {canRevoke && (
                      <Button
                        type="button"
                        size="compact"
                        emphasis="quiet"
                        tone="danger"
                        disabled={offline || busy}
                        onClick={() => void handleRevoke(row)}
                      >
                        Revoke
                      </Button>
                    )}
                    <Button
                      type="button"
                      size="compact"
                      emphasis="soft"
                      disabled={offline || busy || !activePreset}
                      onClick={() => void handleGrant(row)}
                    >
                      {row.grantedPatterns.length > 0 ? "Update grant" : "Grant"}
                    </Button>
                  </Inline>
                </div>
              );
            })}
          </div>
        )}
      </Stack>

      {boundaryAdjustRow && (
        <ConsequenceConfirmDialog
          open={Boolean(boundaryAdjustRow)}
          onOpenChange={(open) => {
            if (!open) setBoundaryAdjustRow(null);
          }}
          title={`Adjust authority boundary for ${agentDisplayName(boundaryAdjustRow.agent)}?`}
          whatChanges={`Creates or updates dedicated boundary 'agent-boundary-${boundaryAdjustRow.agent.agent_id}' allowing ONLY [${boundaryAdjustRow.grantedPatterns.join(", ")}] on 'connector:${connector.name}', binds it to ${boundaryAdjustRow.subjectId}, then unbinds the restricting shared boundary on this employee.`}
          whatStaysUntouched="Shared company boundary policies and all other employees' permissions remain completely untouched."
          confirmLabel="Assign dedicated boundary"
          tone="danger"
          requireHold
          onConfirm={handleAdjustBoundaryConfirmed}
        />
      )}
    </Card>
  );
}
