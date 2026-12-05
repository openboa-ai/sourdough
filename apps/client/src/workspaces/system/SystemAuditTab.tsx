import { useMemo, useState } from "react";
import {
  Badge,
  Button,
  DataTable,
  EmptyResult,
  Inline,
  SegmentedControl,
  Stack,
  Text,
  TextField,
  type DataColumn,
  type DataRow,
} from "@openboa/yogurt";
import { useCompany } from "../../state/companyStore";
import { formatNsDateTime, humanActorName } from "../../state/format";

export function SystemAuditTab() {
  const { data, loadMoreAudit } = useCompany();
  const [auditOutcome, setAuditOutcome] = useState<"all" | "denied" | "allowed" | "error">("all");
  const [auditQuery, setAuditQuery] = useState("");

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

  const auditColumns: DataColumn[] = [
    { id: "time", label: "Time" },
    { id: "actor", label: "Actor" },
    { id: "action", label: "Action" },
    { id: "resource", label: "Resource" },
    { id: "reason", label: "Reason" },
    { id: "outcome", label: "Outcome" },
  ];

  const auditRows: DataRow[] = filteredAudit.map((e) => ({
    id: e.audit_id,
    cells: {
      time: <span className="sd-tabular">{formatNsDateTime(e.occurred_at_ns)}</span>,
      actor: humanActorName(e.actor_id, data.agents),
      action: e.action,
      resource: e.resource,
      reason: <Text variant="help">{e.reason_code}</Text>,
      outcome: (
        <Badge
          tone={
            e.outcome === "allowed" ? "success" : e.outcome === "denied" ? "danger" : "warning"
          }
          dot={false}
        >
          {e.outcome}
        </Badge>
      ),
    },
  }));

  return (
    <Stack gap={16}>
      <Inline justify="between" align="center" gap={12} wrap>
        <SegmentedControl
          label="Outcome filter"
          value={auditOutcome}
          onValueChange={(v) => setAuditOutcome(v as "all" | "denied" | "allowed" | "error")}
          options={[
            { id: "all", label: "All" },
            { id: "denied", label: "Denied" },
            { id: "allowed", label: "Allowed" },
            { id: "error", label: "Error" },
          ]}
        />
        <TextField
          label="Search audit log"
          hiddenLabel
          size="compact"
          placeholder="Filter by actor, action, resource..."
          value={auditQuery}
          onChange={(e) => setAuditQuery(e.target.value)}
        />
      </Inline>

      {auditRows.length === 0 ? (
        <EmptyResult empty="No matching audit entries recorded." />
      ) : (
        <Stack gap={12}>
          <div className="sd-table-scroll">
            <DataTable caption="Security Audit Log" columns={auditColumns} rows={auditRows} />
          </div>
          {data.auditNextCursor && (
            <Inline justify="center">
              <Button size="compact" emphasis="soft" onClick={() => void loadMoreAudit()}>
                Load older audit records
              </Button>
            </Inline>
          )}
        </Stack>
      )}
    </Stack>
  );
}
