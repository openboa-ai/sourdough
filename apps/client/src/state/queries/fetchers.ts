import type { QueryClient } from "@tanstack/react-query";
import { AdminApiError, isAbortError, type SourdoughAdminClient } from "../../api/client";
import type {
  AgentItem,
  AppViewSummary,
  AuditEntryItem,
  CompanyWidgetBlockSpec,
  CompanyWidgetManifest,
  IncomeStatementReport,
  LedgerAccountItem,
  LedgerTxItem,
  LoadedRepoWidget,
  OutboxItem,
  PolicyBindingItem,
  PolicyItem,
  TimerItem,
  TrialBalanceReport,
  UsageRecordItem,
  UsageSummary,
  ViewLayout,
  WorkItem,
} from "../../api/types";
import {
  ALL_SNAPSHOT_SLICES,
  SLICE_LABELS,
  type SnapshotSliceId,
  sliceQueryKey,
} from "../queryKeys";
import type { SliceErrorEntry, SnapshotSliceDataMap } from "./types";

type RawAppViewBlock = NonNullable<AppViewSummary["blocks"]>[number];

function isObjectRecord(value: unknown): value is { [key: string]: unknown } {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isViewLayout(value: unknown): value is ViewLayout {
  return (
    value === "metrics" ||
    value === "table" ||
    value === "series" ||
    value === "json" ||
    value === "markdown" ||
    value === "progress"
  );
}

function parseBlockSource(
  rawSource: unknown,
  fallbackId: string,
): CompanyWidgetBlockSpec["source"] {
  if (!isObjectRecord(rawSource)) {
    return { kind: "core_metric", metric: fallbackId };
  }
  const params = isObjectRecord(rawSource.params) ? rawSource.params : undefined;
  if (
    rawSource.kind === "connector_view" &&
    typeof rawSource.connector === "string" &&
    typeof rawSource.view_id === "string"
  ) {
    return {
      kind: "connector_view",
      connector: rawSource.connector,
      view_id: rawSource.view_id,
      ...(params ? { params } : {}),
    };
  }
  if (rawSource.kind === "repo_file" && typeof rawSource.path === "string") {
    const format =
      rawSource.format === "json" || rawSource.format === "markdown" ? rawSource.format : undefined;
    return {
      kind: "repo_file",
      path: rawSource.path,
      ...(format ? { format } : {}),
    };
  }
  const metric = typeof rawSource.metric === "string" ? rawSource.metric : fallbackId;
  return {
    kind: "core_metric",
    metric,
    ...(params ? { params } : {}),
  };
}

function parseAppViewBlock(raw: RawAppViewBlock): CompanyWidgetBlockSpec | null {
  if (typeof raw.id !== "string" || typeof raw.title !== "string" || !isViewLayout(raw.layout)) {
    return null;
  }
  const span = typeof raw.span === "number" ? raw.span : undefined;
  return {
    id: raw.id,
    title: raw.title,
    layout: raw.layout,
    ...(span !== undefined ? { span } : {}),
    source: parseBlockSource(raw.source, raw.id),
  };
}

function buildWidgetManifest(
  view: AppViewSummary,
  blocks: CompanyWidgetBlockSpec[],
  description: string | undefined,
): CompanyWidgetManifest | null {
  if (blocks.length === 0) return null;
  const manifest: CompanyWidgetManifest = {
    id: view.id,
    title: view.title,
    blocks,
  };
  if (description !== undefined) manifest.description = description;
  if (view.refresh_seconds != null) manifest.refresh_seconds = view.refresh_seconds;
  return manifest;
}

export function mapAppViewSummary(view: AppViewSummary): LoadedRepoWidget {
  const blocks: CompanyWidgetBlockSpec[] = [];
  for (const rawBlock of view.blocks ?? []) {
    const parsed = parseAppViewBlock(rawBlock);
    if (parsed) blocks.push(parsed);
  }
  const description = view.description || undefined;
  const widget: LoadedRepoWidget = {
    id: view.id,
    path: view.path,
    title: view.title,
    manifest: buildWidgetManifest(view, blocks, description),
  };
  if (description !== undefined) widget.description = description;
  if (view.parse_error != null) widget.parseError = view.parse_error;
  return widget;
}

type SliceFetcher<K extends SnapshotSliceId> = (
  api: SourdoughAdminClient,
  signal: AbortSignal,
) => Promise<SnapshotSliceDataMap[K]>;

const SLICE_FETCHERS: { [K in SnapshotSliceId]: SliceFetcher<K> } = {
  status: (api, signal) => api.status({ signal }),
  overview: (api, signal) => api.getOverview({ signal }),
  digest: (api, signal) => api.getDigest(undefined, { signal }),
  agents: async (api, signal) => {
    const res = await api.callAction<{ agents?: AgentItem[] }>(
      "agent.list",
      { limit: 100 },
      { signal },
    );
    return res.agents ?? [];
  },
  briefings: async (api, signal) => {
    const res = await api.listBriefings({ limit: 25, signal });
    return {
      briefings: res.briefings ?? [],
      nextCursor: res.next_cursor ?? null,
    };
  },
  work: async (api, signal) => {
    const res = await api.callAction<{ items?: WorkItem[]; next_cursor?: string | null }>(
      "work.list",
      { concise: false, limit: 60 },
      { signal },
    );
    return {
      items: res.items ?? [],
      nextCursor: res.next_cursor ?? null,
    };
  },
  shifts: async (api, signal) => {
    const res = await api.listShifts(undefined, 40, { signal });
    return {
      shifts: res.shifts ?? [],
      nextCursor: res.next_cursor ?? null,
    };
  },
  inbox: async (api, signal) => {
    const res = await api.listInbox({ limit: 100, signal });
    return res.items ?? [];
  },
  policies: async (api, signal) => {
    const res = await api.callAction<{ policies?: PolicyItem[] }>(
      "policy.list",
      { include_statements: true, limit: 100 },
      { signal },
    );
    return res.policies ?? [];
  },
  policyBindings: async (api, signal) => {
    const res = await api.callAction<{ bindings?: PolicyBindingItem[] }>(
      "policy.list",
      { mode: "bindings" },
      { signal },
    );
    return res.bindings ?? [];
  },
  timers: async (api, signal) => {
    const res = await api.callAction<{ timers?: TimerItem[] }>(
      "timer.list",
      { limit: 100 },
      { signal },
    );
    return res.timers ?? [];
  },
  accounts: async (api, signal) => {
    const res = await api.callAction<{ accounts?: LedgerAccountItem[] }>(
      "ledger.accounts",
      { mode: "list" },
      { signal },
    );
    return res.accounts ?? [];
  },
  transactions: async (api, signal) => {
    const res = await api.callAction<{
      transactions?: LedgerTxItem[];
      next_cursor?: string | null;
    }>("ledger.transactions", { limit: 60 }, { signal });
    return {
      transactions: res.transactions ?? [],
      nextCursor: res.next_cursor ?? null,
    };
  },
  trialBalance: (api, signal) =>
    api.callAction<TrialBalanceReport>("ledger.report", { kind: "trial_balance" }, { signal }),
  incomeStatement: (api, signal) =>
    api.callAction<IncomeStatementReport>(
      "ledger.report",
      { kind: "income_statement" },
      { signal },
    ),
  usageSummary: (api, signal) =>
    api.callAction<UsageSummary>("usage.report", { mode: "summary" }, { signal }),
  usageRecords: async (api, signal) => {
    const res = await api.callAction<{ records?: UsageRecordItem[] }>(
      "usage.report",
      { mode: "raw", limit: 200 },
      { signal },
    );
    return res.records ?? [];
  },
  connectors: async (api, signal) => {
    const res = await api.listConnectors({ signal });
    return res.connectors ?? [];
  },
  catalog: async (api, signal) => {
    const res = await api.listConnectorCatalog({ signal });
    return {
      adapters: res.adapters ?? [],
      presets: res.presets ?? [],
    };
  },
  outbox: async (api, signal) => {
    const res = await api.callAction<{ outbox?: OutboxItem[] }>(
      "outbox.list",
      { limit: 100 },
      { signal },
    );
    return res.outbox ?? [];
  },
  audit: async (api, signal) => {
    const res = await api.callAction<{
      entries?: AuditEntryItem[];
      next_cursor?: string | null;
    }>("audit.list", { limit: 60 }, { signal });
    return {
      entries: res.entries ?? [],
      nextCursor: res.next_cursor ?? null,
    };
  },
  config: (api, signal) => api.getConfig({ signal }),
  repoFiles: async (api, signal) => {
    const res = await api.listRepoFiles("main", "", { signal });
    return res.files ?? [];
  },
  repoCommits: async (api, signal) => {
    const res = await api.listRepoLog(30, "", "main", { signal });
    return res.commits ?? [];
  },
  repoBranches: async (api, signal) => {
    const res = await api.listRepoBranches("", { signal });
    return res.branches ?? [];
  },
  appViews: async (api, signal) => {
    const res = await api.listAppViews({ signal });
    return (res.views ?? []).map(mapAppViewSummary);
  },
};

export function fetchSliceData<K extends SnapshotSliceId>(
  slice: K,
  api: SourdoughAdminClient,
  signal: AbortSignal,
): Promise<SnapshotSliceDataMap[K]> {
  return SLICE_FETCHERS[slice](api, signal);
}

/**
 * Single atomic server-side Board approval.
 * Verifies CAS version and merges any linked work/* branch before marking status="done".
 */
export async function approveWorkProposal(
  client: SourdoughAdminClient,
  item: WorkItem,
): Promise<{ publishedBranch: string | null; unblockedWorkIds: string[] }> {
  const res = await client.approveWork(item.work_id, item.version, `Board merge: ${item.title}`);
  return {
    publishedBranch: res.merged_branch ?? null,
    unblockedWorkIds: res.unblocked_work_ids ?? [],
  };
}

export function isCancelledQueryError(err: unknown): boolean {
  if (isAbortError(err)) return true;
  if (err instanceof Error && err.name === "CancelledError") return true;
  return Boolean(err && typeof err === "object" && "revert" in err && "silent" in err);
}

export function shouldRethrowSliceError(err: unknown, rethrowAll?: boolean): boolean {
  if (isCancelledQueryError(err)) return false;
  if (err instanceof AdminApiError && err.status === 401) return true;
  return Boolean(rethrowAll);
}

export function formatSliceSyncError(entries: readonly SliceErrorEntry[]): string | null {
  const failed = entries.filter(
    (entry) => entry.error != null && !isCancelledQueryError(entry.error),
  );
  if (failed.length === 0) return null;

  const statusFail = failed.find((entry) => entry.slice === "status");
  if (statusFail && failed.length === 1) {
    const msg =
      statusFail.error instanceof Error ? statusFail.error.message : "Failed to refresh snapshot";
    return `Sync error (${SLICE_LABELS.status}): ${msg}. Showing last verified data.`;
  }

  const labels = failed.map((entry) => SLICE_LABELS[entry.slice]);
  const sample = labels.slice(0, 3).join(", ");
  const extra = labels.length > 3 ? ` (+${labels.length - 3} more)` : "";
  return `Partial sync warning: failed to refresh ${sample}${extra}. Showing last verified data.`;
}

export function countQueryCacheErrors(queryClient: QueryClient): number {
  let count = 0;
  for (const slice of ALL_SNAPSHOT_SLICES) {
    const err = queryClient.getQueryState(sliceQueryKey(slice))?.error;
    if (err != null && !isCancelledQueryError(err)) {
      count += 1;
    }
  }
  return count;
}
