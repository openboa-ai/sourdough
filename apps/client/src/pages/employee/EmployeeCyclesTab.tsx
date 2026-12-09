import { EmptyResult, Status } from "@openboa/yogurt";
import type { ShiftItem, UsageRecordItem } from "../../api/types";
import { formatCompactTokens, formatNsDateTime, humanShiftStatus } from "../../state/format";

export interface EmployeeCyclesTabProps {
  agentId: string;
  agentShifts: ShiftItem[];
  usageRecords: UsageRecordItem[];
  onOpenShiftTrace: (shiftId: string, agentId?: string) => void;
}

export function EmployeeCyclesTab({
  agentId,
  agentShifts,
  usageRecords,
  onOpenShiftTrace,
}: EmployeeCyclesTabProps) {
  if (agentShifts.length === 0) {
    return <EmptyResult empty="No recorded autonomous cycles yet." />;
  }

  return (
    <div className="sd-table-scroll">
      <table className="sd-data-table">
        <thead>
          <tr>
            <th scope="col">Started</th>
            <th scope="col">Outcome</th>
            <th scope="col" data-align="right">
              Tokens
            </th>
            <th scope="col" data-align="right">
              Status
            </th>
          </tr>
        </thead>
        <tbody>
          {agentShifts.map((sh) => {
            const st = humanShiftStatus(sh.status);
            const shiftUsage = usageRecords.filter((u) => u.shift_id === sh.shift_id);
            const totalTok = shiftUsage.reduce(
              (acc, u) => acc + u.input_tokens + u.output_tokens,
              0,
            );
            return (
              <tr
                key={sh.shift_id}
                data-clickable="true"
                onClick={() => onOpenShiftTrace(sh.shift_id, agentId)}
              >
                <td className="sd-tabular">{formatNsDateTime(sh.started_at_ns)}</td>
                <td>
                  {sh.error_code
                    ? `Error: ${sh.error_code}`
                    : sh.receipt?.outcome_summary ||
                      (sh.repo_after_sha
                        ? `Commit ${sh.repo_after_sha.slice(0, 8)}`
                        : "Autonomous cycle")}
                </td>
                <td className="sd-tabular" data-align="right">
                  {totalTok > 0 ? formatCompactTokens(totalTok) : "—"}
                </td>
                <td data-align="right">
                  <Status tone={st.tone} label={st.label} />
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
