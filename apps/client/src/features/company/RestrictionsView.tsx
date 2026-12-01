import { useMemo, useState } from "react";
import {
  Badge,
  Button,
  Card,
  DataTable,
  EmptyResult,
  FilterBar,
  Heading,
  Inline,
  PageHeader,
  Result,
  Skeleton,
  Stack,
  Surface,
  Tabs,
  Text,
  type DataColumn,
  type DataRow,
} from "@openboa/yogurt";
import type {
  ApprovalQuestionItem,
  RestrictionItem,
  RestrictionsProjection,
} from "../../api/types";
import { useProjection } from "../../api/useProjection";
import {
  ContextualApprovalList,
  usePendingApprovals,
} from "../../components/ContextualApprovalCard";
import { ControlledInlineConfirm } from "../../components/ControlledInlineConfirm";
import { formatPlural, formatRelativeNs, newCommandId } from "../../lib/format";
import { useControlPlane, useOutbox } from "../../state/store";

function isControlApproval(q: ApprovalQuestionItem): boolean {
  return q.kind === "board_approval" || q.kind === "permission";
}

export function RestrictionsView() {
  const { meta } = useControlPlane();
  const { canWrite, outbox, dispatchCommand } = useOutbox();
  const { data, loading, error, refetch } =
    useProjection<RestrictionsProjection>("pauses");

  const [tab, setTab] = useState("active");
  const [historyQuery, setHistoryQuery] = useState("");
  const [clearingCause, setClearingCause] = useState<RestrictionItem | null>(null);
  const [addPauseOpen, setAddPauseOpen] = useState(false);

  const controlApprovals = usePendingApprovals(isControlApproval);

  const filteredHistory = useMemo(() => {
    const q = historyQuery.trim().toLowerCase();
    return (data?.history ?? []).filter((h) => {
      if (!q) return true;
      return `${h.restriction_id} ${h.cause_category} ${h.scope_ref} ${h.reason}`
        .toLowerCase()
        .includes(q);
    });
  }, [data?.history, historyQuery]);

  if (loading && !data) return <Skeleton label="Loading company pauses" lines={5} />;
  if (!data) {
    return (
      <Result
        title="Company Controls unavailable"
        action={
          <Button emphasis="soft" shape="pill" onClick={refetch}>
            Retry
          </Button>
        }
      >
        {error ?? "Could not load company pause controls."}
      </Result>
    );
  }

  const isPausePending =
    (outbox.lifecycle === "submitting" || outbox.lifecycle === "accepted") &&
    (outbox.intent?.command_type === "company.pause" ||
      outbox.intent?.command_type === "company.emergency_shutdown");

  const historyById = new Map(filteredHistory.map((h) => [h.restriction_id, h]));
  const historyCols: DataColumn[] = [
    {
      id: "id",
      label: "Pause ID",
      kind: "identity",
      sortValue: (row) => historyById.get(row.id)?.restriction_id,
    },
    {
      id: "category",
      label: "Cause Category",
      kind: "role",
      sortValue: (row) => historyById.get(row.id)?.cause_category,
    },
    {
      id: "scope",
      label: "Scope",
      kind: "text",
      sortValue: (row) => historyById.get(row.id)?.scope_ref,
    },
    {
      id: "reason",
      label: "Reason",
      kind: "text",
      sortValue: (row) => historyById.get(row.id)?.reason,
    },
    {
      id: "opened",
      label: "Activated",
      kind: "numeric",
      align: "end",
      sortValue: (row) => historyById.get(row.id)?.recorded_at_ns,
    },
    {
      id: "cleared",
      label: "Released",
      kind: "numeric",
      align: "end",
      sortValue: (row) => historyById.get(row.id)?.cleared_at_ns ?? null,
    },
  ];

  const historyRows: DataRow[] = filteredHistory.map((h) => ({
    id: h.restriction_id,
    cells: {
      id: <Text className="sd-mono">{h.restriction_id}</Text>,
      category: (
        <Badge tone="neutral" variant="outline" dot={false}>
          {h.cause_category}
        </Badge>
      ),
      scope: h.scope_ref,
      reason: h.reason,
      opened: <Text className="sd-tabular">{formatRelativeNs(h.recorded_at_ns)}</Text>,
      cleared: (
        <Text className="sd-tabular">
          {h.cleared_at_ns ? formatRelativeNs(h.cleared_at_ns) : "Active"}
        </Text>
      ),
    },
  }));

  return (
    <Stack gap={12}>
      <PageHeader
        title="Controls"
        detail="Whole-company Pause causes tracked independently by (pause_id, revision)"
        action={
          <Inline gap={8} align="center">
            <Button
              emphasis="soft"
              tone="danger"
              size="compact"
              shape="pill"
              disabled={!canWrite && !isPausePending}
              onClick={() => setAddPauseOpen((v) => !v)}
            >
              Pause Whole Company
            </Button>
          </Inline>
        }
      />

      <ContextualApprovalList questions={controlApprovals} />

      {meta ? (
        <ControlledInlineConfirm
          open={addPauseOpen}
          pending={isPausePending}
          onCancel={() => setAddPauseOpen(false)}
          decision={{
            id: `pause-company-${data.active_causes.length}`,
            revision: String(data.event_seq),
            title: "Activate Whole-Company Pause (company:all)",
            consequence:
              "Unconditionally halts TriggerRouter, CompanyDispatcher, and ALL Agent Gateway calls. Active shifts return to queued cleanly.",
            confirmLabel: "Activate Pause",
            destructive: true,
            available: canWrite || isPausePending,
            requireReason: true,
            defaultReason: "Board operational hold pending review",
            whatChanges: [
              { label: "Operational status", value: "company:all → Paused (board_pause)" },
              { label: "Independent causes", value: "Stacks cleanly alongside existing pauses" },
            ],
            whatStaysUntouched: [
              { label: "Queued work & triggers", value: "Parked safely without data loss" },
              { label: "Audit & Ledger", value: "Append-only company records preserved" },
            ],
            technicalDetails: [
              { label: "command_type", value: "company.pause" },
              { label: "scope_ref", value: "company:all" },
            ],
          }}
          onConfirm={async ({ reason }) => {
            const lifecycle = await dispatchCommand({
              company_id: meta.company_id,
              command_id: newCommandId("pause"),
              command_type: "company.pause",
              contract_version: "1",
              preconditions: {},
              payload: {
                cause_category: "board_pause",
                scope_ref: "company:all",
                reason,
              },
              label: "Activate company:all Pause",
              sent_ns: Date.now() * 1_000_000,
            });
            if (lifecycle === "applied" || lifecycle === "accepted" || lifecycle === "unknown") {
              setAddPauseOpen(false);
            }
          }}
        />
      ) : null}

      <Tabs
        label="Pause views"
        presentation="pill"
        value={tab}
        onValueChange={setTab}
        items={[
          {
            id: "active",
            label: `Active (${data.active_causes.length})`,
            panel:
              tab === "active" ? (
                <Surface variant="raised">
                  <Stack gap={12}>
                    <Stack gap={4}>
                      <Heading level={3}>
                        Active Pause Causes ({data.active_causes.length})
                      </Heading>
                      <Text variant="help">
                        Each pause cause is released independently via (pause_id, expected_revision) CAS.
                      </Text>
                    </Stack>
                    {data.active_causes.length === 0 ? (
                      <Text variant="help">No active Pause causes — Company is Live.</Text>
                    ) : (
                      <Stack gap={12}>
                        {data.active_causes.map((cause) => {
                          const isThisClearPending =
                            (outbox.lifecycle === "submitting" || outbox.lifecycle === "accepted") &&
                            outbox.intent?.command_type === "company.resume" &&
                            outbox.intent?.preconditions?.pause_id === cause.restriction_id;

                          return (
                            <Card
                              key={cause.restriction_id}
                              variant="outlined"
                              density="compact"
                              title={`${cause.cause_category} · ${cause.restriction_id}`}
                              description={`Scope: ${cause.scope_ref} · Rev ${cause.restriction_revision} · ${formatRelativeNs(cause.recorded_at_ns)}`}
                              headerAction={
                                <Button
                                  emphasis="soft"
                                  tone="brand"
                                  size="compact"
                                  shape="pill"
                                  disabled={!canWrite && !isThisClearPending}
                                  onClick={() =>
                                    setClearingCause(
                                      clearingCause?.restriction_id === cause.restriction_id
                                        ? null
                                        : cause
                                    )
                                  }
                                >
                                  Release Pause
                                </Button>
                              }
                            >
                              <Stack gap={12}>
                                <Text variant="body">{cause.reason}</Text>
                                {clearingCause?.restriction_id === cause.restriction_id && meta ? (
                                  <ControlledInlineConfirm
                                    open
                                    surface="inline"
                                    pending={isThisClearPending}
                                    onCancel={() => setClearingCause(null)}
                                    decision={{
                                      id: cause.restriction_id,
                                      revision: String(cause.restriction_revision),
                                      title: `Release Pause ${cause.restriction_id}`,
                                      consequence:
                                        "Releases strictly this pause cause. Competing pauses remain active until released individually.",
                                      confirmLabel: `Release ${cause.restriction_id}`,
                                      destructive: false,
                                      available: canWrite || isThisClearPending,
                                      requireReason: false,
                                      defaultReason: `Board released ${cause.restriction_id}`,
                                      whatChanges: [
                                        {
                                          label: "Target pause",
                                          value: `${cause.restriction_id} → released`,
                                        },
                                      ],
                                      whatStaysUntouched: [
                                        {
                                          label: "Competing pauses",
                                          value: `${formatPlural(Math.max(data.active_causes.length - 1, 0), "other pause")} untouched`,
                                        },
                                      ],
                                      technicalDetails: [
                                        { label: "command_type", value: "company.resume" },
                                        { label: "pause_id", value: cause.restriction_id },
                                        {
                                          label: "expected_revision",
                                          value: String(cause.restriction_revision),
                                        },
                                      ],
                                    }}
                                    onConfirm={async () => {
                                      const lifecycle = await dispatchCommand({
                                        company_id: meta.company_id,
                                        command_id: newCommandId("resume"),
                                        command_type: "company.resume",
                                        contract_version: "1",
                                        preconditions: {
                                          pause_id: cause.restriction_id,
                                          expected_revision: cause.restriction_revision,
                                        },
                                        payload: {
                                          pause_id: cause.restriction_id,
                                          expected_revision: cause.restriction_revision,
                                        },
                                        label: `Release pause ${cause.restriction_id}`,
                                        sent_ns: Date.now() * 1_000_000,
                                      });
                                      if (
                                        lifecycle === "applied" ||
                                        lifecycle === "accepted" ||
                                        lifecycle === "unknown"
                                      ) {
                                        setClearingCause(null);
                                      }
                                    }}
                                  />
                                ) : null}
                              </Stack>
                            </Card>
                          );
                        })}
                      </Stack>
                    )}
                  </Stack>
                </Surface>
              ) : null,
          },
          {
            id: "history",
            label: `History (${data.history.length})`,
            panel:
              tab === "history" ? (
                <Card
                  title="Pause History"
                  variant="raised"
                  className="sd-ledger-card"
                >
                  <Stack gap={12}>
                    <FilterBar
                      label="Filter pause history"
                      hiddenLabel
                      placeholder="Filter by pause ID, cause category, scope, or reason..."
                      size="compact"
                      query={historyQuery}
                      onQueryChange={setHistoryQuery}
                    />
                    {data.history.length === 0 ? (
                      <Text variant="help">No pause history recorded yet.</Text>
                    ) : historyRows.length === 0 ? (
                      <EmptyResult
                        query={historyQuery}
                        onClear={() => setHistoryQuery("")}
                      />
                    ) : (
                      <DataTable
                        caption="Pause history"
                        columns={historyCols}
                        rows={historyRows}
                      />
                    )}
                  </Stack>
                </Card>
              ) : null,
          },
        ]}
      />
    </Stack>
  );
}
