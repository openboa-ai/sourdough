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
  connectorGrantBindings: PolicyBindingItem[];
  restrictingBoundaryBindings: PolicyBindingItem[];
  restrictingBoundaryPolicies: PolicyItem[];
}

function fnmatchCase(pattern: string, value: string): boolean {
  if (pattern === value) return true;
  const escaped = pattern
    .replace(/[.+^${}()|[\]\\]/g, "\\$&")
    .replace(/\*/g, ".*")
    .replace(/\?/g, ".");
  return new RegExp(`^${escaped}$`).test(value);
}

/**
 * Mirror of sourdough.company.governance.policy.action_matches.
 */
export function actionMatches(pattern: string, action: string): boolean {
  if (pattern === "*" || pattern === ">") return true;
  if (pattern.endsWith(".>") || pattern.endsWith(".*")) {
    const prefix = pattern.slice(0, -2);
    return action.startsWith(`${prefix}.`);
  }
  return fnmatchCase(pattern, action);
}

/**
 * Mirror of sourdough.company.governance.policy.resource_matches.
 */
export function resourceMatches(pattern: string, resource: string): boolean {
  if (!pattern || pattern === "*") return true;
  return fnmatchCase(pattern, resource);
}

/**
 * Return true iff parentPattern covers every concrete action matched by childPattern.
 */
function actionPatternCoveredBy(childPattern: string, parentPattern: string): boolean {
  if (parentPattern === "*" || parentPattern === ">") return true;
  if (childPattern === "*" || childPattern === ">") return false;
  if (parentPattern.endsWith(".>") || parentPattern.endsWith(".*")) {
    const pPrefix = `${parentPattern.slice(0, -2)}.`;
    if (childPattern.endsWith(".>") || childPattern.endsWith(".*")) {
      return `${childPattern.slice(0, -2)}.`.startsWith(pPrefix);
    }
    return childPattern.startsWith(pPrefix);
  }
  if (
    childPattern.endsWith(".>") ||
    childPattern.endsWith(".*") ||
    childPattern.includes("*") ||
    childPattern.includes("?")
  ) {
    return childPattern === parentPattern;
  }
  return actionMatches(parentPattern, childPattern);
}

function actionAppliesToConnector(
  pattern: string,
  connectorName: string,
  candidateActions: readonly string[],
): boolean {
  if (pattern === "*" || pattern === ">" || pattern === "connector.*" || pattern === "connector.>") {
    return true;
  }
  if (pattern === `connector.${connectorName}.*` || pattern === `connector.${connectorName}.>`) {
    return true;
  }
  if (pattern.startsWith(`connector.${connectorName}.`)) {
    return true;
  }
  return candidateActions.some((act) => actionMatches(pattern, act));
}

function isConnectorDedicatedGrantBinding(binding: PolicyBindingItem, connectorName: string): boolean {
  const resource = `connector:${connectorName}`;
  return (
    binding.resource_scope === resource ||
    binding.policy_name.startsWith(`conn-grant-${connectorName}-`) ||
    binding.policy_name.startsWith(`connector-access-${connectorName}-`)
  );
}

export function isLiveConnectorsAllowed(configSnapshot: ConfigSnapshot | null): boolean {
  const cfg = configSnapshot?.config;
  if (!cfg || typeof cfg !== "object") return false;
  const company = (cfg as Record<string, unknown>).company;
  if (company && typeof company === "object") {
    const flag = (company as Record<string, unknown>).allow_live_connectors;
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
  const candidateActions =
    connector.actions && connector.actions.length > 0
      ? connector.actions
      : [`connector.${connector.name}.call`];
  const liveAllowed = isLiveConnectorsAllowed(configSnapshot);
  const policyById = new Map(policies.map((p) => [p.policy_id, p]));

  return agents
    .filter((a) => a.status !== "retired")
    .map((agent) => {
      const subjectId = `agent:${agent.agent_id}`;
      const subjBindings = bindings.filter((b) => b.subject_id === subjectId);

      const grantBindings = subjBindings.filter((b) => b.binding_kind === "grant");
      const matchedPatterns = new Set<string>();
      const connectorGrantBindings: PolicyBindingItem[] = [];
      for (const b of grantBindings) {
        const matchedStmts = b.statements.filter(
          (s) =>
            s.effect === "allow" &&
            resourceMatches(b.resource_scope, resource) &&
            resourceMatches(s.resource_pattern, resource) &&
            actionAppliesToConnector(s.action_pattern, connector.name, candidateActions),
        );
        if (matchedStmts.length > 0) {
          for (const st of matchedStmts) matchedPatterns.add(st.action_pattern);
          if (isConnectorDedicatedGrantBinding(b, connector.name)) {
            connectorGrantBindings.push(b);
          }
        }
      }

      const grantedList = Array.from(matchedPatterns);
      const targetsToCheck = grantedList.length > 0 ? grantedList : candidateActions;

      const hasExplicitDeny = subjBindings.some((b) =>
        b.statements.some(
          (s) =>
            s.effect === "deny" &&
            resourceMatches(b.resource_scope, resource) &&
            resourceMatches(s.resource_pattern, resource) &&
            targetsToCheck.some((target) =>
              actionPatternCoveredBy(target, s.action_pattern) ||
              actionMatches(s.action_pattern, target),
            ),
        ),
      );

      const boundaryBindings = subjBindings.filter((b) => b.binding_kind === "boundary");
      const restrictingBoundaryBindings: PolicyBindingItem[] = [];
      const restrictingBoundaryPolicies: PolicyItem[] = [];
      for (const b of boundaryBindings) {
        const coversAll = targetsToCheck.every((target) =>
          b.statements.some(
            (s) =>
              s.effect === "allow" &&
              resourceMatches(b.resource_scope, resource) &&
              resourceMatches(s.resource_pattern, resource) &&
              (actionPatternCoveredBy(target, s.action_pattern) ||
                actionMatches(s.action_pattern, target)),
          ),
        );
        if (!coversAll) {
          restrictingBoundaryBindings.push(b);
          const pol = policyById.get(b.policy_id);
          if (pol) restrictingBoundaryPolicies.push(pol);
        }
      }

      let status: EffectiveEmployeeAccess["status"] = "none";
      if (hasExplicitDeny) {
        status = "denied";
      } else if (matchedPatterns.size > 0 && connector.environment === "live" && !liveAllowed) {
        status = "blocked_live_guardrail";
      } else if (matchedPatterns.size > 0 && restrictingBoundaryBindings.length > 0) {
        status = "blocked_boundary";
      } else if (matchedPatterns.size > 0) {
        status = "allowed";
      }

      return {
        agent,
        subjectId,
        status,
        grantedPatterns: grantedList,
        connectorGrantBindingIds: connectorGrantBindings.map((b) => b.binding_id),
        connectorGrantBindings,
        restrictingBoundaryBindings,
        restrictingBoundaryPolicies,
      };
    });
}

export function arePatternsBlockedByBoundaries(
  subjectBindings: readonly PolicyBindingItem[],
  actionPatterns: readonly string[],
  connectorName: string,
): boolean {
  const resource = `connector:${connectorName}`;
  const boundaryBindings = subjectBindings.filter((b) => b.binding_kind === "boundary");
  return boundaryBindings.some(
    (b) =>
      !actionPatterns.every((target) =>
        b.statements.some(
          (s) =>
            s.effect === "allow" &&
            resourceMatches(b.resource_scope, resource) &&
            resourceMatches(s.resource_pattern, resource) &&
            (actionPatternCoveredBy(target, s.action_pattern) ||
              actionMatches(s.action_pattern, target)),
        ),
      ),
  );
}

export function resolvePermissionPresetsForConnector(
  connector: ConnectorItem,
  presets: readonly ConnectorPresetManifest[],
): PermissionPresetSpec[] {
  const byPresetId = connector.preset_id
    ? presets.find((p) => p.preset_id === connector.preset_id)
    : undefined;
  const byName = presets.find((p) => p.preset_id === connector.name);
  const byAdapter = presets.find((p) => p.adapter_type === connector.adapter_type);
  const source = byPresetId ?? byName ?? byAdapter;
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
