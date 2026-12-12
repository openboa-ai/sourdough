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
import { useInfiniteQuery } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";
import type { CursorPage } from "../api/client";
import type { AuditItem, ExternalActionItem, ProposalItem } from "../api/types";
import { formatMicrosUsd, formatUtcShort } from "../state/format";
import { useSovereignNode } from "../state/nodeStore";

type CursorListState<T> = ReturnType<typeof useAuditCursorList<T>>;

type Tone = "success" | "warning" | "danger" | "neutral";
const toneOf = (s: string): Tone => {
  if (s === "approved" || s === "confirmed" || s === "succeeded") return "success";
  if (s === "pending" || s === "steered" || s === "unknown" || s === "dispatched") return "warning";
  return s === "rejected" || s === "expired" || s === "failed" || s === "denied"
    ? "danger"
    : "neutral";
};
const ledgerOf = (s: string): "verified" | "pending" | "breach" | "neutral" => {
  if (s === "approved") return "verified";
  if (s === "pending" || s === "steered") return "pending";
  return s === "rejected" || s === "expired" ? "breach" : "neutral";
};

function AuditQueryGate<T>(p: {
  readonly query: CursorListState<T>;
  readonly label: string;
  readonly children: ReactNode;
}) {
  const err = p.query.isError ? (
    <Notice
      title={`Unable to load ${p.label}`}
      tone="danger"
      action={
        <Button emphasis="quiet" size="compact" onClick={p.query.refetch}>
          Retry
        </Button>
      }
    >
      {p.query.error?.message ?? `Failed to load ${p.label}.`}
    </Notice>
  ) : null;
  return p.query.items.length > 0 ? (
    err ? (
      <Stack gap={12}>
        {err}
        {p.children}
      </Stack>
    ) : (
      p.children
    )
  ) : (
    (err ??
      (p.query.isPending ? (
        <Surface variant="raised" className="sd-panel">
          <Text variant="meta">{`Loading ${p.label}…`}</Text>
        </Surface>
      ) : (
        p.children
      )))
  );
}

function PaginationFooter<T>(p: { readonly query: CursorListState<T>; readonly label: string }) {
  return p.query.hasMore ? (
    <Inline justify="between" align="center" wrap gap={8}>
      <Text variant="meta">{`Older ${p.label} not loaded.`}</Text>
      <Button
        emphasis="quiet"
        size="compact"
        pending={p.query.loadingMore}
        onClick={p.query.loadMore}
      >
        {`Load older ${p.label}`}
      </Button>
    </Inline>
  ) : null;
}

function ProposalsTab(p: {
  readonly query: CursorListState<ProposalItem>;
  readonly statusFilter: "all" | "pending";
  readonly onStatusFilterChange: (next: "all" | "pending") => void;
}) {
  const proposals = p.query.items;
  return (
    <Stack gap={16}>
      <ButtonGroup label="Filter proposals">
        {(["all", "pending"] as const).map((mode) => (
          <Button
            key={mode}
            emphasis={p.statusFilter === mode ? "filled" : "quiet"}
            size="compact"
            onClick={() => p.onStatusFilterChange(mode)}
          >
            {mode === "all" ? "All precedents" : "Pending only"}
          </Button>
        ))}
      </ButtonGroup>
      {proposals.length === 0 ? (
        <Surface variant="raised" className="sd-panel">
          <EmptyResult
            title={
              p.statusFilter === "pending" ? "No pending approvals" : "No precedent history yet"
            }
            description="Human decisions at the four irreducible stops are recorded here permanently as institutional taste."
          />
        </Surface>
      ) : (
        <>
          <Surface variant="raised" className="sd-panel">
            <QuantizedLedger
              label="Institutional precedent ledger"
              rows={proposals.slice(0, 8).map((item, idx) => ({
                id: item.proposal_id,
                index: String(idx + 1).padStart(2, "0"),
                title: item.summary,
                valueLabel: item.status,
                ratio: item.status === "approved" ? 1 : item.status === "pending" ? 0.5 : 0.2,
                status: ledgerOf(item.status),
                detail: `${item.stop_kind} · ${item.action_kind}`,
                trace: [
                  `proposal: ${item.proposal_id} · task: ${item.task_id}`,
                  `note: ${item.resolution_note ?? "(none)"} · ${formatUtcShort(item.resolved_at ?? item.created_at)}`,
                ],
              }))}
            />
          </Surface>
          <Surface variant="raised" className="sd-panel">
            <Stack gap={12}>
              <List label="Proposal precedent history" divided>
                {proposals.map((item) => (
                  <ListRow
                    key={item.proposal_id}
                    title={item.summary}
                    description={`${item.stop_kind} · ${item.action_kind} · ${item.resolution_note ?? "No note"} · ${formatUtcShort(item.resolved_at ?? item.created_at)}`}
                    inlineMeta={
                      <Inline gap={6}>
                        <Badge tone={toneOf(item.status)}>{item.status}</Badge>
                        {item.fulfillment_status ? (
                          <Badge tone="neutral">{item.fulfillment_status}</Badge>
                        ) : null}
                      </Inline>
                    }
                  />
                ))}
              </List>
              <PaginationFooter query={p.query} label="precedents" />
            </Stack>
          </Surface>
        </>
      )}
    </Stack>
  );
}

function ExternalActionsTab(p: {
  readonly query: CursorListState<ExternalActionItem>;
  readonly disconnected: boolean;
  readonly onReconcile: (input: {
    readonly actionId: string;
    readonly outcome: "confirmed" | "failed";
    readonly upstreamRef: string;
    readonly note: string;
  }) => Promise<boolean>;
}) {
  const actions = p.query.items;
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [upstreamRef, setUpstreamRef] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const selectAction = (id: string | null) => {
    setSelectedId(id);
    setUpstreamRef("");
    setNote("");
  };
  const submit = async (outcome: "confirmed" | "failed") => {
    if (!selectedId) return;
    setBusy(true);
    try {
      if (await p.onReconcile({ actionId: selectedId, outcome, upstreamRef, note })) {
        selectAction(null);
      }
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
              outcome.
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
              {(
                [
                  ["confirmed", "filled", "brand", "Confirm Succeeded"],
                  ["failed", "soft", "danger", "Confirm Failed"],
                ] as const
              ).map(([outcome, emphasis, tone, label]) => (
                <Button
                  key={outcome}
                  emphasis={emphasis}
                  tone={tone}
                  disabled={p.disconnected || busy}
                  onClick={() => void submit(outcome)}
                >
                  {label}
                </Button>
              ))}
              <Button emphasis="quiet" onClick={() => selectAction(null)}>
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
            description="Every outbound side effect is journaled before dispatch."
          />
        ) : (
          <Stack gap={12}>
            <List label="External action receipts" divided>
              {actions.map((ea) => (
                <ListRow
                  key={ea.external_action_id}
                  title={`${ea.action_risk} · ${ea.external_action_id.slice(0, 16)}`}
                  description={`${ea.amount_micros !== null ? `${formatMicrosUsd(ea.amount_micros)} · ` : ""}${ea.upstream_ref ? `ref: ${ea.upstream_ref} · ` : ""}${formatUtcShort(ea.created_at)}`}
                  inlineMeta={<Badge tone={toneOf(ea.status)}>{ea.status}</Badge>}
                  actions={
                    ea.status === "unknown" ? (
                      <Button
                        emphasis="filled"
                        tone="brand"
                        size="compact"
                        disabled={p.disconnected}
                        onClick={() => selectAction(ea.external_action_id)}
                      >
                        Reconcile
                      </Button>
                    ) : null
                  }
                />
              ))}
            </List>
            <PaginationFooter query={p.query} label="external actions" />
          </Stack>
        )}
      </Surface>
    </Stack>
  );
}

function AuditLogTab({ query }: { readonly query: CursorListState<AuditItem> }) {
  const [filter, setFilter] = useState("");
  const needle = filter.trim().toLowerCase();
  const visible = needle
    ? query.items.filter((ev) =>
        [ev.event_name, ev.actor_id, ev.outcome, ev.trace_id].some((s) =>
          s.toLowerCase().includes(needle),
        ),
      )
    : query.items;
  const partialEmpty = query.hasMore && needle.length > 0;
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
        <Stack gap={12}>
          {visible.length === 0 ? (
            <EmptyResult
              title={partialEmpty ? "No matches in loaded pages" : "No matching audit entries"}
              description={
                partialEmpty
                  ? "Load older audit entries below to continue searching."
                  : "All sensitive state transitions, approvals, and policy blocks are recorded here."
              }
            />
          ) : (
            <List label="Append-only audit ledger" divided>
              {visible.map((ev) => (
                <ListRow
                  key={ev.audit_id}
                  title={ev.event_name}
                  description={`${ev.actor_type}:${ev.actor_id} · trace ${ev.trace_id.slice(0, 12)} · ${formatUtcShort(ev.created_at)}`}
                  inlineMeta={<Badge tone={toneOf(ev.outcome)}>{ev.outcome}</Badge>}
                />
              ))}
            </List>
          )}
          <PaginationFooter query={query} label="audit entries" />
        </Stack>
      </Surface>
    </Stack>
  );
}

const INITIAL_CURSOR: string | null = null;
const EMPTY_CURSOR_PAGE = { items: [], next_cursor: null, has_more: false } as const;

function useAuditCursorList<T>(
  cid: string | null,
  key: readonly unknown[],
  load: (
    companyId: string,
    opts: { cursor: string | null; limit: number; signal: AbortSignal },
  ) => Promise<CursorPage<T>>,
) {
  const q = useInfiniteQuery({
    queryKey: key,
    enabled: cid !== null,
    initialPageParam: INITIAL_CURSOR,
    queryFn: ({ pageParam, signal }) =>
      cid
        ? load(cid, { cursor: pageParam, limit: 50, signal })
        : Promise.resolve(EMPTY_CURSOR_PAGE),
    getNextPageParam: (pg) => (pg.has_more ? pg.next_cursor : undefined),
  });
  return {
    items: (q.data?.pages ?? []).flatMap((pg) => pg.items),
    isPending: q.isPending,
    isError: q.isError,
    error: q.error,
    hasMore: q.hasNextPage,
    loadingMore: q.isFetchingNextPage,
    refetch: () => void q.refetch(),
    loadMore: () => void q.fetchNextPage(),
  };
}

export function AuditWorkspace() {
  const { client, activeCompany, connectionStatus, refreshAll } = useSovereignNode();
  const [tab, setTab] = useState("proposals");
  const [proposalFilter, setProposalFilter] = useState<"all" | "pending">("all");
  const [feedback, setFeedback] = useState<string | null>(null);
  const companyId = activeCompany?.company_id ?? null;
  const isDisconnected = connectionStatus === "disconnected";
  const proposalsQ = useAuditCursorList<ProposalItem>(
    companyId,
    ["company", companyId, "proposals", proposalFilter],
    (cid, o) =>
      client.listProposalsPage(cid, {
        ...(proposalFilter === "pending" ? { status: "pending" } : {}),
        ...o,
      }),
  );
  const actionsQ = useAuditCursorList<ExternalActionItem>(
    companyId,
    ["company", companyId, "external-actions"],
    (cid, o) => client.listExternalActions(cid, o),
  );
  const auditQ = useAuditCursorList<AuditItem>(companyId, ["company", companyId, "audit"], (c, o) =>
    client.listAudit(c, o),
  );
  if (!activeCompany || !companyId) {
    return (
      <EmptyResult title="No active company" description="Select a company to inspect history." />
    );
  }
  const unknownCount = actionsQ.items.filter((a) => a.status === "unknown").length;
  const reconcile = async (i: {
    readonly actionId: string;
    readonly outcome: "confirmed" | "failed";
    readonly upstreamRef: string;
    readonly note: string;
  }): Promise<boolean> => {
    setFeedback(null);
    try {
      await client.reconcileExternalAction(companyId, i.actionId, {
        manual_outcome: i.outcome,
        upstream_ref: i.upstreamRef.trim() || null,
        evidence_note: i.note.trim() || null,
      });
      setFeedback(`Action ${i.actionId.slice(0, 12)} reconciled as ${i.outcome}.`);
      await refreshAll();
      return true;
    } catch (err: unknown) {
      setFeedback(err instanceof Error ? err.message : "Reconciliation failed.");
      return false;
    }
  };
  const tabs = [
    {
      id: "proposals",
      label: "Precedents",
      count: proposalsQ.items.length,
      panel: (
        <AuditQueryGate query={proposalsQ} label="precedents">
          <ProposalsTab
            query={proposalsQ}
            statusFilter={proposalFilter}
            onStatusFilterChange={setProposalFilter}
          />
        </AuditQueryGate>
      ),
    },
    {
      id: "external",
      label: "External Actions",
      count: unknownCount || actionsQ.items.length,
      panel: (
        <AuditQueryGate query={actionsQ} label="external actions">
          <ExternalActionsTab
            query={actionsQ}
            disconnected={isDisconnected}
            onReconcile={reconcile}
          />
        </AuditQueryGate>
      ),
    },
    {
      id: "ledger",
      label: "Audit Ledger",
      count: auditQ.items.length,
      panel: (
        <AuditQueryGate query={auditQ} label="audit ledger">
          <AuditLogTab query={auditQ} />
        </AuditQueryGate>
      ),
    },
  ];
  return (
    <Stack gap={16} className="sd-surface-stack">
      {feedback ? (
        <Notice title="Reconciliation Update" tone="neutral">
          {feedback}
        </Notice>
      ) : null}
      <Tabs label="Audit & precedent views" value={tab} onValueChange={setTab} items={tabs} />
    </Stack>
  );
}
