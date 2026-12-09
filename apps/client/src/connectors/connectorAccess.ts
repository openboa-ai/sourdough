import type {
  AgentItem,
  ConfigSnapshot,
  ConnectorItem,
  ConnectorPresetManifest,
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

export function getExternalEffectPolicy(
  configSnapshot: ConfigSnapshot | null,
): ExternalEffectPolicy {
  const cfg = configSnapshot?.config;
  if (!cfg || typeof cfg !== "object") return { ...DEFAULT_EXTERNAL_EFFECT_POLICY };
  const company = (cfg as Record<string, unknown>).company;
  const rawPolicy =
    company && typeof company === "object"
      ? (company as Record<string, unknown>).external_effect_policy
      : (cfg as Record<string, unknown>).external_effect_policy;
  if (!rawPolicy || typeof rawPolicy !== "object") {
    return { ...DEFAULT_EXTERNAL_EFFECT_POLICY };
  }
  const map = rawPolicy as Record<string, unknown>;
  return {
    read: normalizeDisposition(map.read, DEFAULT_EXTERNAL_EFFECT_POLICY.read),
    internal_write: normalizeDisposition(
      map.internal_write,
      DEFAULT_EXTERNAL_EFFECT_POLICY.internal_write,
    ),
    external_commit: normalizeDisposition(
      map.external_commit,
      DEFAULT_EXTERNAL_EFFECT_POLICY.external_commit,
    ),
    financial_commit: normalizeDisposition(
      map.financial_commit,
      DEFAULT_EXTERNAL_EFFECT_POLICY.financial_commit,
    ),
  };
}

function resolveActionEffectClass(
  connector: ConnectorItem,
  fullAction: string,
): ConnectorEffectClass {
  const shortName = fullAction.startsWith(`connector.${connector.name}.`)
    ? fullAction.slice(`connector.${connector.name}.`.length)
    : fullAction;
  const resolvedMap = connector.action_effect_classes;
  if (resolvedMap && typeof resolvedMap === "object") {
    const serverEff = resolvedMap[fullAction] ?? resolvedMap[shortName];
    if (
      serverEff === "read" ||
      serverEff === "internal_write" ||
      serverEff === "external_commit" ||
      serverEff === "financial_commit"
    ) {
      return serverEff;
    }
  }
  const actionPolicies = (connector.call_policy as Record<string, unknown> | undefined)
    ?.action_policies;
  if (actionPolicies && typeof actionPolicies === "object") {
    const override = (actionPolicies as Record<string, unknown>)[shortName];
    if (override && typeof override === "object") {
      const ov = override as Record<string, unknown>;
      const eff = ov.effect_class;
      if (
        eff === "read" ||
        eff === "internal_write" ||
        eff === "external_commit" ||
        eff === "financial_commit"
      ) {
        return eff;
      }
      if (ov.outbox_required === true) return "external_commit";
      if (ov.read_only === true) return "read";
    }
  }
  return "external_commit";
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
    .map((agent) => {
      const subjectId = `agent:${agent.agent_id}`;
      const subjBindings = bindings.filter((b) => b.subject_id === subjectId);

      const grantBindings = subjBindings.filter((b) => b.binding_kind === "grant");
      const matchedPatterns = new Set<string>();
      const connectorGrantBindings: PolicyBindingItem[] = [];
      let hasRequireApprovalStatement = false;
      for (const b of grantBindings) {
        const matchedStmts = b.statements.filter(
          (s) =>
            GRANT_LIKE_EFFECTS.has(s.effect) &&
            resourceMatches(b.resource_scope, resource) &&
            resourceMatches(s.resource_pattern, resource) &&
            actionAppliesToConnector(s.action_pattern, connector.name, candidateActions),
        );
        if (matchedStmts.length > 0) {
          for (const st of matchedStmts) {
            matchedPatterns.add(st.action_pattern);
            if (st.effect === "require_approval") {
              hasRequireApprovalStatement = true;
            }
          }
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
            targetsToCheck.some(
              (target) =>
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
              GRANT_LIKE_EFFECTS.has(s.effect) &&
              resourceMatches(b.resource_scope, resource) &&
              resourceMatches(s.resource_pattern, resource) &&
              (actionPatternCoveredBy(target, s.action_pattern) ||
                actionMatches(s.action_pattern, target)),
          ),
        );
        if (
          b.statements.some(
            (s) =>
              s.effect === "require_approval" &&
              resourceMatches(b.resource_scope, resource) &&
              resourceMatches(s.resource_pattern, resource) &&
              targetsToCheck.some(
                (target) =>
                  actionPatternCoveredBy(target, s.action_pattern) ||
                  actionMatches(s.action_pattern, target),
              ),
          )
        ) {
          hasRequireApprovalStatement = true;
        }
        if (!coversAll) {
          restrictingBoundaryBindings.push(b);
          const pol = policyById.get(b.policy_id);
          if (pol) restrictingBoundaryPolicies.push(pol);
        }
      }

      const effectEval =
        matchedPatterns.size > 0
          ? evaluateEffectDispositionsForGrantedActions(
              connector,
              candidateActions,
              grantedList,
              effectPolicy,
            )
          : { allDenied: false, anyRequiresApproval: false };

      let status: EffectiveEmployeeAccess["status"] = "none";
      if (hasExplicitDeny) {
        status = "denied";
      } else if (matchedPatterns.size > 0 && effectEval.allDenied) {
        status = "blocked_effect_policy";
      } else if (matchedPatterns.size > 0 && restrictingBoundaryBindings.length > 0) {
        status = "blocked_boundary";
      } else if (
        matchedPatterns.size > 0 &&
        (hasRequireApprovalStatement || effectEval.anyRequiresApproval)
      ) {
        status = "requires_approval";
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
            GRANT_LIKE_EFFECTS.has(s.effect) &&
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
