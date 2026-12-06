import type { AgentItem, PolicyBindingItem } from "../../api/types";
import { ShareBar } from "../../ui/MiniBar";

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
        <ShareBar pct={tokenSharePct} tone="brand" label={`${tokenSharePct}% of company`} />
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
                    <span className="sd-effect-pill" data-effect={st.effect}>
                      {st.effect}
                    </span>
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
            <button
              type="button"
              className="sd-mini-btn"
              onClick={() => onRequestGovernance("pause")}
            >
              {agentPaused ? `Resume ${displayName}` : `Pause ${displayName}`}
            </button>
            {!isCeo && (
              <button
                type="button"
                className="sd-mini-btn"
                data-tone="danger"
                onClick={() => onRequestGovernance("retire")}
              >
                Retire {displayName}
              </button>
            )}
          </div>
        </section>
      )}
    </>
  );
}
