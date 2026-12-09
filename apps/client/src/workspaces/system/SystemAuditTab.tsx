import { Button, EmptyResult, SearchField, SegmentedControl, Status } from "@openboa/yogurt";
import { Fragment, useMemo, useState } from "react";
import { useCompany } from "../../state/companyStore";
import { formatNsDateTime, humanActorName } from "../../state/format";

export function SystemAuditTab() {
  const { data, loadMoreAudit, openShiftTrace } = useCompany();
  const [auditOutcome, setAuditOutcome] = useState<"all" | "denied" | "allowed" | "error">("all");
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
          onValueChange={(next) => setAuditOutcome(next as "all" | "denied" | "allowed" | "error")}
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
                          <Status
                            tone={
                              e.outcome === "allowed"
                                ? "success"
                                : e.outcome === "denied"
                                  ? "danger"
                                  : "warning"
                            }
                            label={e.outcome}
                          />
                        </td>
                      </tr>
                      {isOpen && (
                        <tr>
                          <td colSpan={5} style={{ padding: "8px 13px 12px" }}>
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
                              {typeof e.metadata?.shift_id === "string" && (
                                <>
                                  <dt>Work cycle</dt>
                                  <dd>
                                    <Button
                                      type="button"
                                      emphasis="quiet"
                                      size="compact"
                                      className="sd-mono"
                                      onClick={() => openShiftTrace(String(e.metadata!.shift_id))}
                                    >
                                      {String(e.metadata.shift_id)} →
                                    </Button>
                                  </dd>
                                </>
                              )}
                              {e.metadata && Object.keys(e.metadata).length > 0 && (
                                <>
                                  <dt>Metadata</dt>
                                  <dd
                                    className="sd-mono"
                                    style={{ whiteSpace: "pre-wrap", fontSize: 12 }}
                                  >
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
