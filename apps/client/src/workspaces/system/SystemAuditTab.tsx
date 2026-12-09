import { Button, EmptyResult, SearchField, SegmentedControl, Status } from "@openboa/yogurt";
import { Fragment, useMemo, useState } from "react";
import { useCompany } from "../../state/companyStore";
import { formatNsDateTime, humanActorName } from "../../state/format";
import styles from "./system.module.css";

type AuditOutcomeFilter = "all" | "denied" | "allowed" | "error";

function isAuditOutcomeFilter(value: string): value is AuditOutcomeFilter {
  return value === "all" || value === "denied" || value === "allowed" || value === "error";
}

function auditOutcomeTone(outcome: string): "success" | "danger" | "warning" {
  if (outcome === "allowed") return "success";
  if (outcome === "denied") return "danger";
  return "warning";
}

export function SystemAuditTab() {
  const { data, loadMoreAudit, openShiftTrace } = useCompany();
  const [auditOutcome, setAuditOutcome] = useState<AuditOutcomeFilter>("all");
  const [auditQuery, setAuditQuery] = useState("");
  const [expandedId, setExpandedId] = useState<string | null>(null);

  const filteredAudit = useMemo(() => {
    const q = auditQuery.trim().toLowerCase();
    return data.auditEntries.filter((e) => {
      if (auditOutcome !== "all" && e.outcome !== auditOutcome) return false;
      if (!q) return true;
      return (
        e.actor_id.toLowerCase().includes(q) ||
        e.action.toLowerCase().includes(q) ||
        e.resource.toLowerCase().includes(q) ||
        e.reason_code.toLowerCase().includes(q)
      );
    });
  }, [data.auditEntries, auditOutcome, auditQuery]);

  return (
    <div className="sd-system-wide">
      <div className="sd-section-head">
        <SegmentedControl
          label="Outcome filter"
          size="compact"
          value={auditOutcome}
          onValueChange={(next) => {
            if (isAuditOutcomeFilter(next)) setAuditOutcome(next);
          }}
          options={[
            { id: "all", label: "All", count: data.auditEntries.length },
            { id: "denied", label: "Denied" },
            { id: "allowed", label: "Allowed" },
            { id: "error", label: "Error" },
          ]}
        />
        <SearchField
          label="Search audit log"
          hiddenLabel
          size="compact"
          placeholder="Filter actor, action, resource…"
          value={auditQuery}
          onValueChange={setAuditQuery}
        />
      </div>

      {filteredAudit.length === 0 ? (
        <EmptyResult empty="No matching audit entries recorded." />
      ) : (
        <>
          <div className="sd-table-scroll">
            <table className="sd-data-table">
              <thead>
                <tr>
                  <th scope="col">Time</th>
                  <th scope="col">Actor</th>
                  <th scope="col">Action</th>
                  <th scope="col">Resource</th>
                  <th scope="col" data-align="right">
                    Outcome
                  </th>
                </tr>
              </thead>
              <tbody>
                {filteredAudit.map((e) => {
                  const isOpen = expandedId === e.audit_id;
                  const shiftId =
                    typeof e.metadata?.shift_id === "string" ? e.metadata.shift_id : null;
                  const hasMetadata = Boolean(e.metadata && Object.keys(e.metadata).length > 0);
                  return (
                    <Fragment key={e.audit_id}>
                      <tr
                        data-clickable="true"
                        onClick={() => setExpandedId(isOpen ? null : e.audit_id)}
                      >
                        <td className="sd-tabular">{formatNsDateTime(e.occurred_at_ns)}</td>
                        <td>{humanActorName(e.actor_id, data.agents)}</td>
                        <td className="sd-mono">{e.action}</td>
                        <td className="sd-mono sd-muted-small">{e.resource}</td>
                        <td data-align="right">
                          <Status tone={auditOutcomeTone(e.outcome)} label={e.outcome} />
                        </td>
                      </tr>
                      {isOpen && (
                        <tr>
                          <td colSpan={5} className="sd-pad-card-compact">
                            <dl className="sd-impact-dl">
                              <dt>Audit ID</dt>
                              <dd className="sd-mono">{e.audit_id}</dd>
                              <dt>Actor ID</dt>
                              <dd className="sd-mono">{e.actor_id}</dd>
                              <dt>Reason code</dt>
                              <dd className="sd-mono">{e.reason_code}</dd>
                              {e.trace_id && (
                                <>
                                  <dt>Trace ID</dt>
                                  <dd className="sd-mono">{e.trace_id}</dd>
                                </>
                              )}
                              {shiftId && (
                                <>
                                  <dt>Work cycle</dt>
                                  <dd>
                                    <Button
                                      type="button"
                                      emphasis="quiet"
                                      size="compact"
                                      className="sd-mono"
                                      onClick={() => openShiftTrace(shiftId)}
                                    >
                                      {shiftId} →
                                    </Button>
                                  </dd>
                                </>
                              )}
                              {hasMetadata && (
                                <>
                                  <dt>Metadata</dt>
                                  <dd className={`sd-mono ${styles.metadataPre}`}>
                                    {JSON.stringify(e.metadata, null, 2)}
                                  </dd>
                                </>
                              )}
                            </dl>
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
          {data.auditNextCursor && (
            <div>
              <Button
                type="button"
                emphasis="quiet"
                size="compact"
                onClick={() => void loadMoreAudit()}
              >
                Load older audit records
              </Button>
            </div>
          )}
        </>
      )}
    </div>
  );
}
