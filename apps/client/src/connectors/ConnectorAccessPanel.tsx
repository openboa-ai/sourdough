import { Badge, Button, Card, Inline, Notice, Select, Stack, Text } from "@openboa/yogurt";
import { useMemo, useState } from "react";
import type { SourdoughAdminClient } from "../api/client";
import type {
  ConnectorItem,
  JsonObject,
  PermissionPresetSpec,
  PolicyBindingItem,
  PolicyItem,
} from "../api/types";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { useCompany } from "../state/companyStore";
import { agentDisplayName } from "../state/format";
import {
  arePatternsBlockedByBoundaries,
  computeEffectiveConnectorAccess,
  type EffectiveEmployeeAccess,
  resolvePermissionPresetsForConnector,
  resourceMatches,
} from "./connectorAccess";

interface PolicyStatementDraft {
  effect: "allow" | "deny" | "require_approval";
  action_pattern: string;
  resource_pattern: string;
  condition: JsonObject;
}

const ACCESS_STATUS_META: Record<
  EffectiveEmployeeAccess["status"],
  { tone: "success" | "danger" | "warning" | "neutral"; label: string }
> = {
  allowed: { tone: "success", label: "Allowed" },
  requires_approval: { tone: "warning", label: "Requires approval" },
  blocked_effect_policy: { tone: "danger", label: "Blocked (effect policy)" },
  blocked_boundary: { tone: "warning", label: "Blocked (boundary)" },
  denied: { tone: "danger", label: "Denied" },
  none: { tone: "neutral", label: "No access" },
};

function buildClonedBoundaryStatements(params: {
  rawStatements: ReadonlyArray<{
    effect: "allow" | "deny" | "require_approval";
    action_pattern: string;
    resource_pattern: string;
    condition?: JsonObject;
  }>;
  sharedBindingScope: string;
  bindingScopeCoversConnector: boolean;
  resourceScope: string;
  patternsToAllow: readonly string[];
}): PolicyStatementDraft[] {
  const {
    rawStatements,
    sharedBindingScope,
    bindingScopeCoversConnector,
    resourceScope,
    patternsToAllow,
  } = params;
  const nextStatements: PolicyStatementDraft[] = [];
  const seenKey = new Set<string>();

  const pushUnique = (st: {
    effect: "allow" | "deny" | "require_approval";
    action_pattern: string;
    resource_pattern: string;
    condition?: JsonObject;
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

  for (const st of rawStatements) {
    // If the old binding had a narrower resource_scope that excluded this connector,
    // preserve that scope on cloned statements before widening binding resource_scope to "*".
    const effectiveRes =
      !bindingScopeCoversConnector && st.resource_pattern === "*"
        ? sharedBindingScope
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

  return nextStatements;
}

function resolveDedicatedBoundaryName(
  sharedBinding: PolicyBindingItem,
  dedicatedPrefix: string,
  multipleRestricting: boolean,
): string {
  const alreadyDedicated =
    sharedBinding.policy_name === dedicatedPrefix ||
    sharedBinding.policy_name.startsWith(`${dedicatedPrefix}-`);
  if (alreadyDedicated) return sharedBinding.policy_name;
  return multipleRestricting
    ? `${dedicatedPrefix}-${sharedBinding.policy_id.slice(-8)}`
    : dedicatedPrefix;
}

async function cloneRestrictingBoundary(params: {
  client: SourdoughAdminClient;
  connectorName: string;
  row: EffectiveEmployeeAccess;
  sharedBinding: PolicyBindingItem;
  multipleRestricting: boolean;
  patternsToAllow: readonly string[];
  policies: readonly PolicyItem[];
  policyBindings: readonly PolicyBindingItem[];
  policyById: ReadonlyMap<string, PolicyItem>;
}): Promise<string> {
  const {
    client,
    connectorName,
    row,
    sharedBinding,
    multipleRestricting,
    patternsToAllow,
    policies,
    policyBindings,
    policyById,
  } = params;
  const resourceScope = `connector:${connectorName}`;
  const dedicatedPrefix = `agent-boundary-${row.agent.agent_id}`;
  const sourcePol = policyById.get(sharedBinding.policy_id);
  const targetName = resolveDedicatedBoundaryName(
    sharedBinding,
    dedicatedPrefix,
    multipleRestricting,
  );
  const existingTarget = policies.find((p) => p.name === targetName);
  const bindingScopeCoversConnector = resourceMatches(sharedBinding.resource_scope, resourceScope);

  const nextStatements = buildClonedBoundaryStatements({
    rawStatements: sourcePol?.statements ?? sharedBinding.statements ?? [],
    sharedBindingScope: sharedBinding.resource_scope,
    bindingScopeCoversConnector,
    resourceScope,
    patternsToAllow,
  });

  const upserted = await client.callAction<{ policy_id: string }>("policy.upsert", {
    name: targetName,
    description: `Dedicated authority ceiling for ${row.agent.agent_id} (cloned from '${sharedBinding.policy_name}' with scoped '${connectorName}' allowance)`,
    ...(existingTarget ? { expected_version: existingTarget.version } : {}),
    statements: nextStatements,
  });

  const nextBindingScope = bindingScopeCoversConnector ? sharedBinding.resource_scope : "*";
  const alreadyBoundSame = policyBindings.some(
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
      reason: `Board created dedicated employee boundary for '${connectorName}'`,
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

  return targetName;
}

async function applyConnectorGrant(params: {
  client: SourdoughAdminClient;
  connectorName: string;
  row: EffectiveEmployeeAccess;
  activePreset: PermissionPresetSpec;
  policies: readonly PolicyItem[];
  policyBindings: readonly PolicyBindingItem[];
}): Promise<string> {
  const { client, connectorName, row, activePreset, policies, policyBindings } = params;
  const resourceScope = `connector:${connectorName}`;
  const policyName = `conn-grant-${connectorName}-${row.agent.agent_id}`;
  const existing = policies.find((p) => p.name === policyName);
  const statements = activePreset.action_patterns.map((action_pattern) => ({
    effect: "allow" as const,
    action_pattern,
    resource_pattern: resourceScope,
    condition: {},
  }));
  const upserted = await client.callAction<{ policy_id: string }>("policy.upsert", {
    name: policyName,
    description: `${activePreset.label} on connector '${connectorName}' for ${row.agent.agent_id}`,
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
      reason: `Board granted ${activePreset.label} on ${connectorName}`,
    });
  }

  // Replace any stale prior connector grant bindings for this employee on this connector.
  const staleBindings = row.connectorGrantBindings.filter(
    (stale) => stale.policy_id !== upserted.policy_id || stale.resource_scope !== resourceScope,
  );
  for (const stale of staleBindings) {
    await client.callAction("policy.binding", {
      mode: "revoke",
      binding_id: stale.binding_id,
    });
  }

  const subjectBindings = policyBindings.filter((b) => b.subject_id === row.subjectId);
  const blockedAfterGrant = arePatternsBlockedByBoundaries(
    subjectBindings,
    activePreset.action_patterns,
    connectorName,
  );
  const displayName = agentDisplayName(row.agent);
  return blockedAfterGrant
    ? `Granted ${displayName} "${activePreset.label}" on '${connectorName}'. Employee boundary still blocks execution — review "Adjust boundary…".`
    : `Granted ${displayName} "${activePreset.label}" on '${connectorName}'.`;
}

function ConnectorAccessRow({
  row,
  offline,
  busy,
  canGrant,
  onAdjustBoundary,
  onRevoke,
  onGrant,
}: {
  row: EffectiveEmployeeAccess;
  offline: boolean;
  busy: boolean;
  canGrant: boolean;
  onAdjustBoundary: (row: EffectiveEmployeeAccess) => void;
  onRevoke: (row: EffectiveEmployeeAccess) => void;
  onGrant: (row: EffectiveEmployeeAccess) => void;
}) {
  const canRevoke = row.connectorGrantBindingIds.length > 0;
  const badge = ACCESS_STATUS_META[row.status];

  return (
    <div className="sd-access-row">
      <Inline gap={8} align="center" wrap>
        <span className="sd-label">{agentDisplayName(row.agent)}</span>
        <Badge tone={badge.tone} dot={false}>
          {badge.label}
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
            onClick={() => onAdjustBoundary(row)}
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
            onClick={() => onRevoke(row)}
          >
            Revoke
          </Button>
        )}
        <Button
          type="button"
          size="compact"
          emphasis="soft"
          disabled={offline || busy || !canGrant}
          onClick={() => onGrant(row)}
        >
          {row.grantedPatterns.length > 0 ? "Update grant" : "Grant"}
        </Button>
      </Inline>
    </div>
  );
}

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

  const effectivePresetId = presets.some((p) => p.preset_id === selectedPresetId)
    ? selectedPresetId
    : (presets[0]?.preset_id ?? "full");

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

  const activePreset = presets.find((p) => p.preset_id === effectivePresetId) ?? presets[0] ?? null;
  const offline = !connected || !client;

  const handleGrant = async (row: EffectiveEmployeeAccess) => {
    if (!client || !connected || !activePreset) return;
    setBusyAgentId(row.agent.agent_id);
    try {
      const toastMsg = await applyConnectorGrant({
        client,
        connectorName: connector.name,
        row,
        activePreset,
        policies: data.policies,
        policyBindings: data.policyBindings,
      });
      pushToast(toastMsg);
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
      const policyById = new Map(data.policies.map((p) => [p.policy_id, p]));
      const patternsToAllow =
        row.grantedPatterns.length > 0
          ? row.grantedPatterns
          : (activePreset?.action_patterns ?? [`connector.${connector.name}.*`]);
      const multipleRestricting = row.restrictingBoundaryBindings.length > 1;
      const updatedNames: string[] = [];

      // Clone each restricting shared boundary individually so multi-boundary intersections
      // (B1 ∩ B2) are NEVER widened into unions (B1 ∪ B2) and shared policies stay untouched.
      for (const sharedBinding of row.restrictingBoundaryBindings) {
        const targetName = await cloneRestrictingBoundary({
          client,
          connectorName: connector.name,
          row,
          sharedBinding,
          multipleRestricting,
          patternsToAllow,
          policies: data.policies,
          policyBindings: data.policyBindings,
          policyById,
        });
        updatedNames.push(targetName);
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
            {effectiveRows.map((row) => (
              <ConnectorAccessRow
                key={row.agent.agent_id}
                row={row}
                offline={offline}
                busy={busyAgentId === row.agent.agent_id}
                canGrant={Boolean(activePreset)}
                onAdjustBoundary={setBoundaryAdjustRow}
                onRevoke={(r) => void handleRevoke(r)}
                onGrant={(r) => void handleGrant(r)}
              />
            ))}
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
