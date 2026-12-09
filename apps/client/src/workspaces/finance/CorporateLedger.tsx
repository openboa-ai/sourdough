import { Badge, Button, EmptyResult } from "@openboa/yogurt";
import { Fragment, useState } from "react";
import type { AgentItem, LedgerTxItem, TrialBalanceReport } from "../../api/types";
import { formatMinorAmount, formatNsDateTime, humanActorName } from "../../state/format";

export interface CorporateLedgerProps {
  trialBalance: TrialBalanceReport | null;
  visibleTrialRows: TrialBalanceReport["rows"];
  totalsEntries: Array<[string, { debit: number; credit: number }]>;
  transactions: LedgerTxItem[];
  agents: AgentItem[];
  onOpenShiftTrace: (shiftId: string) => void;
}

export function CorporateLedger({
  trialBalance,
  visibleTrialRows,
  totalsEntries,
  transactions,
  agents,
  onOpenShiftTrace,
}: CorporateLedgerProps) {
  const [expandedTxId, setExpandedTxId] = useState<string | null>(null);

  return (
    <>
      <section>
        <div className="sd-section-head">
          <span className="sd-section-title">Trial balance</span>
          {trialBalance && (
            <Badge tone={trialBalance.balanced ? "success" : "danger"}>
              {trialBalance.balanced ? "BALANCED · DR == CR" : "OUT OF BALANCE"}
            </Badge>
          )}
        </div>

        {visibleTrialRows.length === 0 ? (
          <EmptyResult empty="No posted ledger accounts yet." />
        ) : (
          <div className="sd-table-scroll">
            <table className="sd-data-table">
              <thead>
                <tr>
                  <th scope="col">Account</th>
                  <th scope="col">Type</th>
                  <th scope="col" data-align="right">
                    Debit
                  </th>
                  <th scope="col" data-align="right">
                    Credit
                  </th>
                </tr>
              </thead>
              <tbody>
                {visibleTrialRows.map((row) => (
                  <tr key={`${row.code}-${row.currency}`}>
                    <td>
                      <span className="sd-label">{row.name}</span>
                      <span className="sd-acct-subcode">{row.code}</span>
                    </td>
                    <td>
                      <Badge dot={false}>{row.account_type}</Badge>
                    </td>
                    <td className="sd-tabular" data-align="right">
                      {formatMinorAmount(row.posted_debit_minor, row.currency, 6)}
                    </td>
                    <td className="sd-tabular" data-align="right">
                      {formatMinorAmount(row.posted_credit_minor, row.currency, 6)}
                    </td>
                  </tr>
                ))}
              </tbody>
              {totalsEntries.length > 0 && (
                <tfoot>
                  {totalsEntries.map(([cur, tot]) => (
                    <tr key={cur}>
                      <td colSpan={2} className="sd-label">
                        Total ({cur})
                      </td>
                      <td className="sd-tabular sd-label" data-align="right">
                        {formatMinorAmount(tot.debit, cur, 6)}
                      </td>
                      <td className="sd-tabular sd-label" data-align="right">
                        {formatMinorAmount(tot.credit, cur, 6)}
                      </td>
                    </tr>
                  ))}
                </tfoot>
              )}
            </table>
          </div>
        )}
      </section>

      <section>
        <div className="sd-section-head">
          <span className="sd-section-title">Journal history ({transactions.length})</span>
        </div>

        {transactions.length === 0 ? (
          <EmptyResult empty="No posted journal entries yet." />
        ) : (
          <div className="sd-table-scroll">
            <table className="sd-data-table">
              <thead>
                <tr>
                  <th scope="col">Posted</th>
                  <th scope="col">Description</th>
                  <th scope="col">Actor</th>
                  <th scope="col" data-align="right">
                    Provenance
                  </th>
                </tr>
              </thead>
              <tbody>
                {transactions.slice(0, 25).map((tx) => {
                  const isOpen = expandedTxId === tx.tx_id;
                  const shiftId = tx.shift_id;
                  return (
                    <Fragment key={tx.tx_id}>
                      <tr
                        data-clickable="true"
                        onClick={() => setExpandedTxId(isOpen ? null : tx.tx_id)}
                      >
                        <td className="sd-tabular">
                          {formatNsDateTime(tx.posted_at_ns ?? tx.created_at_ns)}
                        </td>
                        <td>
                          <span className="sd-label">{tx.description}</span>
                          <span className="sd-acct-subcode">{tx.source_ref}</span>
                        </td>
                        <td>{humanActorName(tx.actor_id, agents)}</td>
                        <td data-align="right">
                          {shiftId ? (
                            <Button
                              type="button"
                              emphasis="quiet"
                              size="compact"
                              onClick={(e) => {
                                e.stopPropagation();
                                onOpenShiftTrace(shiftId);
                              }}
                            >
                              Trace
                            </Button>
                          ) : (
                            <span className="sd-muted-small">{tx.status}</span>
                          )}
                        </td>
                      </tr>
                      {isOpen && (
                        <tr>
                          <td colSpan={4} className="sd-pad-card-compact">
                            <dl className="sd-impact-dl">
                              <dt>Transaction ID</dt>
                              <dd className="sd-mono">{tx.tx_id}</dd>
                              <dt>Source ref</dt>
                              <dd className="sd-mono">{tx.source_ref || "—"}</dd>
                              {tx.idempotency_key && (
                                <>
                                  <dt>Idempotency key</dt>
                                  <dd className="sd-mono">{tx.idempotency_key}</dd>
                                </>
                              )}
                              {tx.outbox_id && (
                                <>
                                  <dt>Outbox ID</dt>
                                  <dd className="sd-mono">{tx.outbox_id}</dd>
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
        )}
      </section>
    </>
  );
}
