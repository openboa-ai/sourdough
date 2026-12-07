import type {
  AgentItem,
  ConfigSnapshot,
  ConnectorItem,
  ConnectorPresetManifest,
  PermissionPresetSpec,
  PolicyBindingItem,
  PolicyItem,
} from "../api/types";

export interface EffectiveEmployeeAccess {
  agent: AgentItem;
  subjectId: string;
  status:
    | "allowed"
    | "blocked_live_guardrail"
    | "blocked_boundary"
    | "denied"
    | "none";
  grantedPatterns: string[];
  connectorGrantBindingIds: string[];
  restrictingBoundaryPolicies: PolicyItem[];
  extendedConnectorPolicies: PolicyItem[];
}

function globMatches(pattern: string, value: string): boolean {
  if (pattern === "*" || pattern === value) return true;
  const escaped = pattern.replace(/[.+^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*");
  return new RegExp(`^${escaped}$`).test(value);
}

function resourceMatches(pattern: string, resource: string): boolean {
  if (!pattern || pattern === "*") return true;
  return globMatches(pattern, resource);
}

function actionCoversConnector(pattern: string, connectorName: string, sampleAction: string): boolean {
  if (pattern === "*" || pattern === "connector.*") return true;
  if (pattern === `connector.${connectorName}.*`) return true;
  return globMatches(pattern, sampleAction) || pattern.startsWith(`connector.${connectorName}.`);
}

export function isLiveConnectorsAllowed(configSnapshot: ConfigSnapshot | null): boolean {
  const cfg = configSnapshot?.config;
  if (!cfg || typeof cfg !== "object") return false;
  const gov = (cfg as Record<string, unknown>).governance;
  if (gov && typeof gov === "object") {
    const flag = (gov as Record<string, unknown>).allow_live_connectors;
    if (typeof flag === "boolean") return flag;
  }
  const direct = (cfg as Record<string, unknown>).allow_live_connectors;
  return direct === true;
}

export function computeEffectiveConnectorAccess(params: {
  connector: ConnectorItem;
  agents: readonly AgentItem[];
  policies: readonly PolicyItem[];
  bindings: readonly PolicyBindingItem[];
  configSnapshot: ConfigSnapshot | null;
}): EffectiveEmployeeAccess[] {
  const { connector, agents, policies, bindings, configSnapshot } = params;
  const resource = `connector:${connector.name}`;
  const sampleAction = connector.actions?.[0] ?? `connector.${connector.name}.call`;
  const liveAllowed = isLiveConnectorsAllowed(configSnapshot);
  const policyById = new Map(policies.map((p) => [p.policy_id, p]));

  return agents
    .filter((a) => a.status !== "retired")
    .map((agent) => {
      const subjectId = `agent:${agent.agent_id}`;
      const subjBindings = bindings.filter((b) => b.subject_id === subjectId);

      const hasExplicitDeny = subjBindings.some((b) =>
        b.statements.some(
          (s) =>
            s.effect === "deny" &&
            resourceMatches(b.resource_scope, resource) &&
            resourceMatches(s.resource_pattern, resource) &&
            actionCoversConnector(s.action_pattern, connector.name, sampleAction),
        ),
      );

      const grantBindings = subjBindings.filter((b) => b.binding_kind === "grant");
      const matchedPatterns = new Set<string>();
      const connectorGrantBindingIds: string[] = [];
      for (const b of grantBindings) {
        const matchedStmts = b.statements.filter(
          (s) =>
            s.effect === "allow" &&
            resourceMatches(b.resource_scope, resource) &&
            resourceMatches(s.resource_pattern, resource) &&
            actionCoversConnector(s.action_pattern, connector.name, sampleAction),
        );
        if (matchedStmts.length > 0) {
          for (const st of matchedStmts) matchedPatterns.add(st.action_pattern);
          if (
            b.resource_scope === resource ||
            b.policy_name.startsWith(`connector-access-${connector.name}-`)
          ) {
            connectorGrantBindingIds.push(b.binding_id);
          }
        }
      }

      const boundaryBindings = subjBindings.filter((b) => b.binding_kind === "boundary");
      const restrictingBoundaryPolicies: PolicyItem[] = [];
      for (const b of boundaryBindings) {
        const covers = b.statements.some(
          (s) =>
            s.effect === "allow" &&
            resourceMatches(b.resource_scope, resource) &&
            resourceMatches(s.resource_pattern, resource) &&
            actionCoversConnector(s.action_pattern, connector.name, sampleAction),
        );
        if (!covers) {
          const pol = policyById.get(b.policy_id);
          if (pol) restrictingBoundaryPolicies.push(pol);
        }
      }

      // Track any shared employee policy that carries a Board-appended scoped connector allowance
      // so Revoke cleanly strips it (important when a policy like founding-ceo-boundary is both grant + boundary).
      const extendedMap = new Map<string, PolicyItem>();
      for (const b of subjBindings) {
        if (b.policy_name.startsWith(`connector-access-${connector.name}-`)) continue;
        const pol = policyById.get(b.policy_id);
        if (!pol) continue;
        const hasScopedConnAllow = (pol.statements ?? []).some(
          (s) =>
            s.effect === "allow" &&
            s.action_pattern === `connector.${connector.name}.*` &&
            s.resource_pattern === resource,
        );
        if (hasScopedConnAllow) {
          extendedMap.set(pol.policy_id, pol);
        }
      }

      let status: EffectiveEmployeeAccess["status"] = "none";
      if (hasExplicitDeny) {
        status = "denied";
      } else if (connector.environment === "live" && !liveAllowed) {
        status = "blocked_live_guardrail";
      } else if (matchedPatterns.size > 0 && restrictingBoundaryPolicies.length > 0) {
        status = "blocked_boundary";
      } else if (matchedPatterns.size > 0) {
        status = "allowed";
      }

      return {
        agent,
        subjectId,
        status,
        grantedPatterns: Array.from(matchedPatterns),
        connectorGrantBindingIds,
        restrictingBoundaryPolicies,
        extendedConnectorPolicies: Array.from(extendedMap.values()),
      };
    });
}

export function resolvePermissionPresetsForConnector(
  connector: ConnectorItem,
  presets: readonly ConnectorPresetManifest[],
): PermissionPresetSpec[] {
  const exact = presets.find((p) => p.preset_id === connector.name);
  const byAdapter = presets.find((p) => p.adapter_type === connector.adapter_type);
  const source = exact ?? byAdapter;
  if (source && Array.isArray(source.permission_presets) && source.permission_presets.length > 0) {
    return source.permission_presets.map((preset) => ({
      ...preset,
      action_patterns: preset.action_patterns.map((pat) =>
        pat
          .replace(/\{name\}/g, connector.name)
          .replace(/^connector\.[^.]+\./, `connector.${connector.name}.`),
      ),
    }));
  }
  return [
    {
      preset_id: "full",
      label: "All connector actions",
      description: `Allow all actions exposed by '${connector.name}'.`,
      action_patterns: [`connector.${connector.name}.*`],
    },
  ];
}
