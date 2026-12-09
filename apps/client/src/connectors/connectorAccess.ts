import type {
  AgentItem,
  ConfigSnapshot,
  ConnectorItem,
  ConnectorPresetManifest,
  JsonObject,
  PermissionPresetSpec,
  PolicyBindingItem,
  PolicyItem,
} from "../api/types";

export type ExternalEffectDisposition = "allow" | "require_approval" | "deny";
export type ConnectorEffectClass =
  | "read"
  | "internal_write"
  | "external_commit"
  | "financial_commit";

export interface ExternalEffectPolicy {
  read: ExternalEffectDisposition;
  internal_write: ExternalEffectDisposition;
  external_commit: ExternalEffectDisposition;
  financial_commit: ExternalEffectDisposition;
}

export const DEFAULT_EXTERNAL_EFFECT_POLICY: ExternalEffectPolicy = {
  read: "allow",
  internal_write: "allow",
  external_commit: "require_approval",
  financial_commit: "deny",
};

const GRANT_LIKE_EFFECTS = new Set(["allow", "require_approval"]);

export interface EffectiveEmployeeAccess {
  agent: AgentItem;
  subjectId: string;
  status:
    | "allowed"
    | "requires_approval"
    | "blocked_effect_policy"
    | "blocked_boundary"
    | "denied"
    | "none";
  grantedPatterns: string[];
  connectorGrantBindingIds: string[];
  connectorGrantBindings: PolicyBindingItem[];
  restrictingBoundaryBindings: PolicyBindingItem[];
  restrictingBoundaryPolicies: PolicyItem[];
}

function isJsonObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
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

function patternCoversOrMatches(target: string, statementPattern: string): boolean {
  return (
    actionPatternCoveredBy(target, statementPattern) || actionMatches(statementPattern, target)
  );
}

function actionAppliesToConnector(
  pattern: string,
  connectorName: string,
  candidateActions: readonly string[],
): boolean {
  if (
    pattern === "*" ||
    pattern === ">" ||
    pattern === "connector.*" ||
    pattern === "connector.>"
  ) {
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

function isConnectorDedicatedGrantBinding(
  binding: PolicyBindingItem,
  connectorName: string,
): boolean {
  const resource = `connector:${connectorName}`;
  return (
    binding.resource_scope === resource ||
    binding.policy_name.startsWith(`conn-grant-${connectorName}-`) ||
    binding.policy_name.startsWith(`connector-access-${connectorName}-`)
  );
}

function normalizeDisposition(
  raw: unknown,
  fallback: ExternalEffectDisposition,
): ExternalEffectDisposition {
  if (raw === "allow" || raw === "require_approval" || raw === "deny") {
    return raw;
  }
  return fallback;
}

function parseEffectClass(value: unknown): ConnectorEffectClass | null {
  if (
    value === "read" ||
    value === "internal_write" ||
    value === "external_commit" ||
    value === "financial_commit"
  ) {
    return value;
  }
  return null;
}

export function getExternalEffectPolicy(
  configSnapshot: ConfigSnapshot | null,
): ExternalEffectPolicy {
  const cfg: unknown = configSnapshot?.config;
  if (!isJsonObject(cfg)) return { ...DEFAULT_EXTERNAL_EFFECT_POLICY };
  const company = cfg.company;
  const rawPolicy = isJsonObject(company)
    ? company.external_effect_policy
    : cfg.external_effect_policy;
  if (!isJsonObject(rawPolicy)) {
    return { ...DEFAULT_EXTERNAL_EFFECT_POLICY };
  }
  return {
    read: normalizeDisposition(rawPolicy.read, DEFAULT_EXTERNAL_EFFECT_POLICY.read),
    internal_write: normalizeDisposition(
      rawPolicy.internal_write,
      DEFAULT_EXTERNAL_EFFECT_POLICY.internal_write,
    ),
    external_commit: normalizeDisposition(
      rawPolicy.external_commit,
      DEFAULT_EXTERNAL_EFFECT_POLICY.external_commit,
    ),
    financial_commit: normalizeDisposition(
      rawPolicy.financial_commit,
      DEFAULT_EXTERNAL_EFFECT_POLICY.financial_commit,
    ),
  };
}

function resolveCallPolicyEffectClass(
  callPolicy: unknown,
  shortName: string,
): ConnectorEffectClass | null {
  if (!isJsonObject(callPolicy)) return null;
  const actionPolicies = callPolicy.action_policies;
  if (!isJsonObject(actionPolicies)) return null;
  const override = actionPolicies[shortName];
  if (!isJsonObject(override)) return null;
  const explicit = parseEffectClass(override.effect_class);
  if (explicit) return explicit;
  if (override.outbox_required === true) return "external_commit";
  if (override.read_only === true) return "read";
  return null;
}

function resolveActionEffectClass(
  connector: ConnectorItem,
  fullAction: string,
): ConnectorEffectClass {
  const shortName = fullAction.startsWith(`connector.${connector.name}.`)
    ? fullAction.slice(`connector.${connector.name}.`.length)
    : fullAction;
  const resolvedMap = connector.action_effect_classes;
  if (isJsonObject(resolvedMap)) {
    const serverEff = parseEffectClass(resolvedMap[fullAction] ?? resolvedMap[shortName]);
    if (serverEff) return serverEff;
  }
  return resolveCallPolicyEffectClass(connector.call_policy, shortName) ?? "external_commit";
}

function evaluateEffectDispositionsForGrantedActions(
  connector: ConnectorItem,
  candidateActions: readonly string[],
  grantedPatterns: readonly string[],
  effectPolicy: ExternalEffectPolicy,
): { allDenied: boolean; anyRequiresApproval: boolean } {
  const matchedActions = candidateActions.filter((act) =>
    grantedPatterns.some((pat) => actionMatches(pat, act)),
  );
  const actionsToCheck = matchedActions.length > 0 ? matchedActions : candidateActions;
  const dispositions = actionsToCheck.map(
    (act) => effectPolicy[resolveActionEffectClass(connector, act)],
  );
  const allDenied = dispositions.length > 0 && dispositions.every((d) => d === "deny");
  const anyAllowed = dispositions.some((d) => d === "allow");
  const anyRequiresApproval = !anyAllowed && dispositions.some((d) => d === "require_approval");
  return { allDenied, anyRequiresApproval };
}

function collectConnectorGrants(
  grantBindings: readonly PolicyBindingItem[],
  connectorName: string,
  resource: string,
  candidateActions: readonly string[],
): {
  grantedList: string[];
  connectorGrantBindings: PolicyBindingItem[];
  hasRequireApproval: boolean;
} {
  const matchedPatterns = new Set<string>();
  const connectorGrantBindings: PolicyBindingItem[] = [];
  let hasRequireApproval = false;

  for (const b of grantBindings) {
    if (!resourceMatches(b.resource_scope, resource)) continue;
    const matchedStmts = b.statements.filter(
      (s) =>
        GRANT_LIKE_EFFECTS.has(s.effect) &&
        resourceMatches(s.resource_pattern, resource) &&
        actionAppliesToConnector(s.action_pattern, connectorName, candidateActions),
    );
    if (matchedStmts.length === 0) continue;
    for (const st of matchedStmts) {
      matchedPatterns.add(st.action_pattern);
      if (st.effect === "require_approval") {
        hasRequireApproval = true;
      }
    }
    if (isConnectorDedicatedGrantBinding(b, connectorName)) {
      connectorGrantBindings.push(b);
    }
  }

  return {
    grantedList: Array.from(matchedPatterns),
    connectorGrantBindings,
    hasRequireApproval,
  };
}

function hasExplicitConnectorDeny(
  subjBindings: readonly PolicyBindingItem[],
  resource: string,
  targets: readonly string[],
): boolean {
  return subjBindings.some(
    (b) =>
      resourceMatches(b.resource_scope, resource) &&
      b.statements.some(
        (s) =>
          s.effect === "deny" &&
          resourceMatches(s.resource_pattern, resource) &&
          targets.some((target) => patternCoversOrMatches(target, s.action_pattern)),
      ),
  );
}

function boundaryCoversTargets(
  binding: PolicyBindingItem,
  resource: string,
  targets: readonly string[],
): boolean {
  if (!resourceMatches(binding.resource_scope, resource)) return false;
  return targets.every((target) =>
    binding.statements.some(
      (s) =>
        GRANT_LIKE_EFFECTS.has(s.effect) &&
        resourceMatches(s.resource_pattern, resource) &&
        patternCoversOrMatches(target, s.action_pattern),
    ),
  );
}

function boundaryRequiresApproval(
  binding: PolicyBindingItem,
  resource: string,
  targets: readonly string[],
): boolean {
  if (!resourceMatches(binding.resource_scope, resource)) return false;
  return binding.statements.some(
    (s) =>
      s.effect === "require_approval" &&
      resourceMatches(s.resource_pattern, resource) &&
      targets.some((target) => patternCoversOrMatches(target, s.action_pattern)),
  );
}

function evaluateBoundaryRestrictions(
  boundaryBindings: readonly PolicyBindingItem[],
  resource: string,
  targets: readonly string[],
  policyById: ReadonlyMap<string, PolicyItem>,
): {
  restrictingBoundaryBindings: PolicyBindingItem[];
  restrictingBoundaryPolicies: PolicyItem[];
  hasRequireApproval: boolean;
} {
  const restrictingBoundaryBindings: PolicyBindingItem[] = [];
  const restrictingBoundaryPolicies: PolicyItem[] = [];
  let hasRequireApproval = false;

  for (const b of boundaryBindings) {
    if (boundaryRequiresApproval(b, resource, targets)) {
      hasRequireApproval = true;
    }
    if (!boundaryCoversTargets(b, resource, targets)) {
      restrictingBoundaryBindings.push(b);
      const pol = policyById.get(b.policy_id);
      if (pol) restrictingBoundaryPolicies.push(pol);
    }
  }

  return {
    restrictingBoundaryBindings,
    restrictingBoundaryPolicies,
    hasRequireApproval,
  };
}

function resolveAccessStatus(params: {
  hasExplicitDeny: boolean;
  hasGrants: boolean;
  allEffectsDenied: boolean;
  hasBoundaryRestrictions: boolean;
  requiresApproval: boolean;
}): EffectiveEmployeeAccess["status"] {
  if (params.hasExplicitDeny) return "denied";
  if (!params.hasGrants) return "none";
  if (params.allEffectsDenied) return "blocked_effect_policy";
  if (params.hasBoundaryRestrictions) return "blocked_boundary";
  if (params.requiresApproval) return "requires_approval";
  return "allowed";
}

function computeAgentConnectorAccess(params: {
  agent: AgentItem;
  connector: ConnectorItem;
  resource: string;
  candidateActions: readonly string[];
  effectPolicy: ExternalEffectPolicy;
  policyById: ReadonlyMap<string, PolicyItem>;
  bindings: readonly PolicyBindingItem[];
}): EffectiveEmployeeAccess {
  const { agent, connector, resource, candidateActions, effectPolicy, policyById, bindings } =
    params;
  const subjectId = `agent:${agent.agent_id}`;
  const subjBindings = bindings.filter((b) => b.subject_id === subjectId);

  const grants = collectConnectorGrants(
    subjBindings.filter((b) => b.binding_kind === "grant"),
    connector.name,
    resource,
    candidateActions,
  );
  const targetsToCheck = grants.grantedList.length > 0 ? grants.grantedList : candidateActions;
  const hasExplicitDeny = hasExplicitConnectorDeny(subjBindings, resource, targetsToCheck);
  const boundaryEval = evaluateBoundaryRestrictions(
    subjBindings.filter((b) => b.binding_kind === "boundary"),
    resource,
    targetsToCheck,
    policyById,
  );
  const effectEval =
    grants.grantedList.length > 0
      ? evaluateEffectDispositionsForGrantedActions(
          connector,
          candidateActions,
          grants.grantedList,
          effectPolicy,
        )
      : { allDenied: false, anyRequiresApproval: false };

  const status = resolveAccessStatus({
    hasExplicitDeny,
    hasGrants: grants.grantedList.length > 0,
    allEffectsDenied: effectEval.allDenied,
    hasBoundaryRestrictions: boundaryEval.restrictingBoundaryBindings.length > 0,
    requiresApproval:
      grants.hasRequireApproval ||
      boundaryEval.hasRequireApproval ||
      effectEval.anyRequiresApproval,
  });

  return {
    agent,
    subjectId,
    status,
    grantedPatterns: grants.grantedList,
    connectorGrantBindingIds: grants.connectorGrantBindings.map((b) => b.binding_id),
    connectorGrantBindings: grants.connectorGrantBindings,
    restrictingBoundaryBindings: boundaryEval.restrictingBoundaryBindings,
    restrictingBoundaryPolicies: boundaryEval.restrictingBoundaryPolicies,
  };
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
  const effectPolicy = getExternalEffectPolicy(configSnapshot);
  const policyById = new Map(policies.map((p) => [p.policy_id, p]));

  return agents
    .filter((a) => a.status !== "retired")
    .map((agent) =>
      computeAgentConnectorAccess({
        agent,
        connector,
        resource,
        candidateActions,
        effectPolicy,
        policyById,
        bindings,
      }),
    );
}

export function arePatternsBlockedByBoundaries(
  subjectBindings: readonly PolicyBindingItem[],
  actionPatterns: readonly string[],
  connectorName: string,
): boolean {
  const resource = `connector:${connectorName}`;
  const boundaryBindings = subjectBindings.filter((b) => b.binding_kind === "boundary");
  return boundaryBindings.some((b) => !boundaryCoversTargets(b, resource, actionPatterns));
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
