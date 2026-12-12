import {
  Badge,
  Button,
  ButtonGroup,
  EmptyResult,
  Heading,
  Inline,
  List,
  ListRow,
  Notice,
  SearchField,
  Stack,
  Surface,
  Tabs,
  Text,
  TextField,
} from "@openboa/yogurt";
import { QuantizedLedger } from "@openboa/yogurt/agent-kit";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import type { AuditItem, ExternalActionItem, ProposalItem, ProposalPage } from "../api/types";
import { formatMicrosUsd, formatUtcShort } from "../state/format";
import { useSovereignNode } from "../state/nodeStore";

function proposalTone(status: string): "success" | "warning" | "danger" | "neutral" {
  if (status === "approved") return "success";
  if (status === "pending" || status === "steered") return "warning";
  if (status === "rejected" || status === "expired") return "danger";
  return "neutral";
}

function actionTone(status: string): "success" | "warning" | "danger" | "neutral" {
  if (status === "confirmed") return "success";
  if (status === "unknown" || status === "dispatched") return "warning";
  if (status === "failed") return "danger";
  return "neutral";
}

function proposalLedgerStatus(status: string): "verified" | "pending" | "breach" | "neutral" {
  if (status === "approved") return "verified";
  if (status === "pending" || status === "steered") return "pending";
  if (status === "rejected" || status === "expired") return "breach";
  return "neutral";
}

function ProposalsTab({
  proposals,
  hasMore,
  loadingMore,
  statusFilter,
  onStatusFilterChange,
  onLoadMore,
}: {
  readonly proposals: readonly ProposalItem[];
  readonly hasMore: boolean;
  readonly loadingMore: boolean;
  readonly statusFilter: "all" | "pending";
  readonly onStatusFilterChange: (next: "all" | "pending") => void;
  readonly onLoadMore: () => void;
}) {
  return (
    <Stack gap={16}>
      <Inline justify="between" align="center" wrap gap={8}>
        <ButtonGroup label="Filter proposals">
          <Button
            emphasis={statusFilter === "all" ? "filled" : "quiet"}
            size="compact"
            onClick={() => onStatusFilterChange("all")}
          >
            All precedents
          </Button>
          <Button
            emphasis={statusFilter === "pending" ? "filled" : "quiet"}
            size="compact"
            onClick={() => onStatusFilterChange("pending")}
          >
            Pending only
          </Button>
        </ButtonGroup>
        {hasMore ? (
          <Text variant="meta">
            {`Showing ${String(proposals.length)} newest records — older pages available`}
          </Text>
        ) : null}
      </Inline>

      {proposals.length === 0 ? (
        <Surface variant="raised" className="sd-panel">
          <EmptyResult
            title={statusFilter === "pending" ? "No pending approvals" : "No precedent history yet"}
            description="Human decisions at the four irreducible stops are recorded here permanently as institutional taste."
          />
        </Surface>
      ) : (
        <>
          <Surface variant="raised" className="sd-panel">
            <QuantizedLedger
              label="Institutional precedent ledger"
              rows={proposals.slice(0, 8).map((p, idx) => ({
                id: p.proposal_id,
                index: String(idx + 1).padStart(2, "0"),
                title: p.summary,
                valueLabel: p.status,
                ratio: p.status === "approved" ? 1 : p.status === "pending" ? 0.5 : 0.2,
                status: proposalLedgerStatus(p.status),
                detail: `${p.stop_kind} · ${p.action_kind}`,
                trace: [
                  `proposal_id: ${p.proposal_id}`,
                  `task_id: ${p.task_id}`,
                  `note: ${p.resolution_note ?? "(none)"}`,
                  `at: ${formatUtcShort(p.resolved_at ?? p.created_at)}`,
                ],
              }))}
            />
          </Surface>

          <Surface variant="raised" className="sd-panel">
            <Stack gap={12}>
              <List label="Proposal precedent history" divided>
                {proposals.map((p) => (
                  <ListRow
                    key={p.proposal_id}
                    title={p.summary}
                    description={`${p.stop_kind} · ${p.action_kind} · ${p.resolution_note ?? "No note"} · ${formatUtcShort(p.resolved_at ?? p.created_at)}`}
                    inlineMeta={
                      <Inline gap={6}>
                        <Badge tone={proposalTone(p.status)}>{p.status}</Badge>
                        {p.fulfillment_status ? (
                          <Badge tone="neutral">{p.fulfillment_status}</Badge>
                        ) : null}
                      </Inline>
                    }
                  />
                ))}
              </List>
              {hasMore ? (
                <Inline justify="between" align="center" wrap gap={8}>
                  <Text variant="meta">
                    Partial coverage: older proposals have not been loaded.
                  </Text>
                  <Button
                    emphasis="quiet"
                    size="compact"
                    pending={loadingMore}
                    onClick={onLoadMore}
                  >
                    Load older precedents
                  </Button>
                </Inline>
              ) : null}
            </Stack>
          </Surface>
        </>
      )}
    </Stack>
  );
}

function ExternalActionsTab({
  actions,
  disconnected,
  onReconcile,
}: {
  readonly actions: readonly ExternalActionItem[];
  readonly disconnected: boolean;
  readonly onReconcile: (input: {
    readonly actionId: string;
    readonly outcome: "confirmed" | "failed";
    readonly upstreamRef: string;
    readonly note: string;
  }) => Promise<void>;
}) {
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [upstreamRef, setUpstreamRef] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);

  const submit = async (outcome: "confirmed" | "failed") => {
    if (!selectedId) return;
    setBusy(true);
    try {
      await onReconcile({ actionId: selectedId, outcome, upstreamRef, note });
      setSelectedId(null);
      setUpstreamRef("");
      setNote("");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Stack gap={12}>
      {selectedId ? (
        <Surface variant="raised" className="sd-panel">
          <Stack gap={12}>
            <Heading level={4}>Reconcile Uncertain External Action</Heading>
            <Text variant="meta">
              Usable while paused: verify the upstream side effect directly, then record its exact
              outcome so the company can safely resume.
            </Text>
            <Inline gap={8} wrap>
              <TextField
                label="Upstream reference"
                placeholder="receipt_123 or provider ID"
                value={upstreamRef}
                onChange={(e) => setUpstreamRef(e.target.value)}
              />
              <TextField
                label="Evidence note"
                placeholder="Verified in provider dashboard"
                value={note}
                onChange={(e) => setNote(e.target.value)}
              />
            </Inline>
            <ButtonGroup label="Reconcile decision">
              <Button
                emphasis="filled"
                tone="brand"
                disabled={disconnected || busy}
                onClick={() => void submit("confirmed")}
              >
                Confirm Succeeded
              </Button>
              <Button
                emphasis="soft"
                tone="danger"
                disabled={disconnected || busy}
                onClick={() => void submit("failed")}
              >
                Confirm Failed
              </Button>
              <Button emphasis="quiet" onClick={() => setSelectedId(null)}>
                Cancel
              </Button>
            </ButtonGroup>
          </Stack>
        </Surface>
      ) : null}

      <Surface variant="raised" className="sd-panel">
        {actions.length === 0 ? (
          <EmptyResult
            title="No external actions recorded"
            description="Every outbound side effect is journaled before dispatch to prevent silent double-execution."
          />
        ) : (
          <List label="External action receipts" divided>
            {actions.map((ea) => (
              <ListRow
                key={ea.external_action_id}
                title={`${ea.action_risk} · ${ea.external_action_id.slice(0, 16)}`}
                description={`${ea.amount_micros !== null ? `${formatMicrosUsd(ea.amount_micros)} · ` : ""}${ea.upstream_ref ? `ref: ${ea.upstream_ref} · ` : ""}${formatUtcShort(ea.created_at)}`}
                inlineMeta={<Badge tone={actionTone(ea.status)}>{ea.status}</Badge>}
                actions={
                  ea.status === "unknown" ? (
                    <Button
                      emphasis="filled"
                      tone="brand"
                      size="compact"
                      disabled={disconnected}
                      onClick={() => setSelectedId(ea.external_action_id)}
                    >
                      Reconcile
                    </Button>
                  ) : null
                }
              />
            ))}
          </List>
        )}
      </Surface>
    </Stack>
  );
}

function AuditLogTab({ events }: { readonly events: readonly AuditItem[] }) {
  const [filter, setFilter] = useState("");
  const needle = filter.trim().toLowerCase();
  const visible =
    needle.length === 0
      ? events
      : events.filter(
          (ev) =>
            ev.event_name.toLowerCase().includes(needle) ||
            ev.actor_id.toLowerCase().includes(needle) ||
            ev.outcome.toLowerCase().includes(needle) ||
            ev.trace_id.toLowerCase().includes(needle),
        );

  return (
    <Stack gap={12}>
      <Surface variant="raised" className="sd-panel">
        <SearchField
          label="Filter audit events"
          value={filter}
          onValueChange={setFilter}
          placeholder="Filter by event, actor, outcome, or trace ID..."
        />
      </Surface>

      <Surface variant="raised" className="sd-panel">
        {visible.length === 0 ? (
          <EmptyResult
            title="No matching audit entries"
            description="All sensitive state transitions, approvals, and policy blocks are written to the append-only ledger."
          />
        ) : (
          <List label="Append-only audit ledger" divided>
            {visible.map((ev) => (
              <ListRow
                key={ev.audit_id}
                title={ev.event_name}
                description={`${ev.actor_type}:${ev.actor_id} · trace ${ev.trace_id.slice(0, 12)} · ${formatUtcShort(ev.created_at)}`}
                inlineMeta={
                  <Badge
                    tone={
                      ev.outcome === "denied"
                        ? "danger"
                        : ev.outcome === "succeeded"
                          ? "success"
                          : "neutral"
                    }
                  >
                    {ev.outcome}
                  </Badge>
                }
              />
            ))}
          </List>
        )}
      </Surface>
    </Stack>
  );
}

export function AuditWorkspace() {
  const { client, activeCompany, connectionStatus, refreshAll } = useSovereignNode();
  const [tab, setTab] = useState("proposals");
  const [proposalFilter, setProposalFilter] = useState<"all" | "pending">("all");
  const [feedback, setFeedback] = useState<string | null>(null);

  const companyId = activeCompany?.company_id ?? null;
  const isDisconnected = connectionStatus === "disconnected";

  const proposalsQuery = useInfiniteQuery<
    ProposalPage,
    Error,
    { pages: ProposalPage[] },
    readonly unknown[],
    string | null
  >({
    queryKey: ["company", companyId, "proposals", proposalFilter],
    enabled: companyId !== null,
    initialPageParam: null,
    queryFn: ({ pageParam, signal }) =>
      companyId
        ? client.listProposalsPage(companyId, {
            ...(proposalFilter === "pending" ? { status: "pending" } : {}),
            cursor: pageParam,
            limit: 50,
            signal,
          })
        : Promise.resolve({ items: [], next_cursor: null, has_more: false }),
    getNextPageParam: (lastPage) => (lastPage.has_more ? lastPage.next_cursor : undefined),
  });

  const actionsQuery = useQuery({
    queryKey: ["company", companyId, "external-actions"],
    enabled: companyId !== null,
    queryFn: async ({ signal }) =>
      companyId ? (await client.listExternalActions(companyId, { signal })).items : [],
  });

  const auditQuery = useQuery({
    queryKey: ["company", companyId, "audit"],
    enabled: companyId !== null,
    queryFn: async ({ signal }) =>
      companyId ? (await client.listAudit(companyId, { signal })).items : [],
  });

  if (!activeCompany) {
    return (
      <EmptyResult
        title="No active company"
        description="Select a company to inspect precedent and audit history."
      />
    );
  }

  const proposals = (proposalsQuery.data?.pages ?? []).flatMap((pg) => pg.items);
  const proposalsHasMore = proposalsQuery.hasNextPage;
  const actions = actionsQuery.data ?? [];
  const auditEvents = auditQuery.data ?? [];
  const unknownCount = actions.filter((a) => a.status === "unknown").length;

  return (
    <Stack gap={16} className="sd-surface-stack">
      {feedback ? (
        <Notice title="Reconciliation Update" tone="neutral">
          {feedback}
        </Notice>
      ) : null}

      <Tabs
        label="Audit & precedent views"
        value={tab}
        onValueChange={setTab}
        items={[
          {
            id: "proposals",
            label: "Precedents",
            count: proposals.length,
            panel: (
              <ProposalsTab
                proposals={proposals}
                hasMore={proposalsHasMore}
                loadingMore={proposalsQuery.isFetchingNextPage}
                statusFilter={proposalFilter}
                onStatusFilterChange={setProposalFilter}
                onLoadMore={() => void proposalsQuery.fetchNextPage()}
              />
            ),
          },
          {
            id: "external",
            label: "External Actions",
            count: unknownCount > 0 ? unknownCount : actions.length,
            panel: (
              <ExternalActionsTab
                actions={actions}
                disconnected={isDisconnected}
                onReconcile={async ({ actionId, outcome, upstreamRef, note }) => {
                  setFeedback(null);
                  try {
                    await client.reconcileExternalAction(activeCompany.company_id, actionId, {
                      manual_outcome: outcome,
                      upstream_ref: upstreamRef.trim().length > 0 ? upstreamRef.trim() : null,
                      evidence_note: note.trim().length > 0 ? note.trim() : null,
                    });
                    setFeedback(
                      `External action ${actionId.slice(0, 12)} reconciled as ${outcome}.`,
                    );
                    await refreshAll();
                  } catch (err: unknown) {
                    setFeedback(err instanceof Error ? err.message : "Reconciliation failed.");
                  }
                }}
              />
            ),
          },
          {
            id: "ledger",
            label: "Audit Ledger",
            count: auditEvents.length,
            panel: <AuditLogTab events={auditEvents} />,
          },
        ]}
      />
    </Stack>
  );
}
