import { Badge, Button, Progress } from "@openboa/yogurt";
import type { AgentItem, PolicyBindingItem } from "../../api/types";

export interface EmployeeAuthorityTabProps {
  agent: AgentItem;
  displayName: string;
  isCeo: boolean;
  agentPaused: boolean;
  tokenSharePct: number;
  agentBindings: PolicyBindingItem[];
  onRequestGovernance: (action: "pause" | "retire") => void;
}

export function EmployeeAuthorityTab({
  agent,
  displayName,
  isCeo,
  agentPaused,
  tokenSharePct,
  agentBindings,
  onRequestGovernance,
}: EmployeeAuthorityTabProps) {
  return (
    <>
      <section className="sd-card-block">
        <span className="sd-section-title">Observed token share</span>
        <Progress label={`${tokenSharePct}% of company`} value={tokenSharePct} max={100} />
      </section>

      <section className="sd-card-block">
        <span className="sd-section-title">
          Effective grants &amp; permission boundaries ({agentBindings.length})
        </span>
        {agentBindings.length === 0 ? (
          <span className="sd-muted-small">
            No explicit policy bindings attached to this employee.
          </span>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
            {agentBindings.map((b) => (
              <div
                key={b.binding_id}
                style={{ display: "flex", flexDirection: "column", gap: 4 }}
              >
                <div className="sd-attention-top">
                  <span className="sd-label">{b.policy_name || b.policy_id}</span>
                  <span className="sd-muted-small">
                    {b.binding_kind === "boundary" ? "Permissions Boundary" : "Grant"}
                  </span>
                </div>
                {b.statements.map((st) => (
                  <div
                    key={st.statement_id}
                    className="sd-carved-well"
                    style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 12 }}
                  >
                    <Badge tone={st.effect === "allow" ? "success" : "danger"}>{st.effect}</Badge>
                    <span className="sd-mono">{st.action_pattern}</span>
                    <span className="sd-muted-small">on</span>
                    <span className="sd-mono">{st.resource_pattern}</span>
                  </div>
                ))}
              </div>
            ))}
          </div>
        )}
      </section>

      {agent.status !== "retired" && (
        <section className="sd-card-block">
          <span className="sd-section-title">Lifecycle governance</span>
          <div className="sd-section-actions">
            <Button
              type="button"
              emphasis="quiet"
              size="compact"
              onClick={() => onRequestGovernance("pause")}
            >
              {agentPaused ? `Resume ${displayName}` : `Pause ${displayName}`}
            </Button>
            {!isCeo && (
              <Button
                type="button"
                emphasis="quiet"
                tone="danger"
                size="compact"
                onClick={() => onRequestGovernance("retire")}
              >
                Retire {displayName}
              </Button>
            )}
          </div>
        </section>
      )}
    </>
  );
}
