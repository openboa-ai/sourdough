import { useQuery } from "@tanstack/react-query";
import { type RefObject, useMemo } from "react";
import { AdminApiError, type SourdoughAdminClient } from "../../api/client";
import { type SnapshotSliceId, sliceQueryKey } from "../queryKeys";
import { fetchSliceData } from "./fetchers";
import {
  type CoreDomainData,
  type EcosystemDomainData,
  EMPTY_ACCOUNTS,
  EMPTY_AGENTS,
  EMPTY_AUDIT_ENTRIES,
  EMPTY_BRIEFINGS,
  EMPTY_CATALOG,
  EMPTY_CATALOG_PRESETS,
  EMPTY_CONNECTORS,
  EMPTY_INBOX,
  EMPTY_OUTBOX,
  EMPTY_POLICIES,
  EMPTY_POLICY_BINDINGS,
  EMPTY_REPO_BRANCHES,
  EMPTY_REPO_COMMITS,
  EMPTY_REPO_FILES,
  EMPTY_REPO_WIDGETS,
  EMPTY_SHIFTS,
  EMPTY_TIMERS,
  EMPTY_TRANSACTIONS,
  EMPTY_USAGE_RECORDS,
  EMPTY_WORK_ITEMS,
  type ExecutionDomainData,
  type FinanceDomainData,
  type GovernanceDomainData,
  type SliceErrorEntry,
  type SnapshotSliceDataMap,
} from "./types";

function useSliceQuery<K extends SnapshotSliceId>(
  slice: K,
  activeApiRef: RefObject<SourdoughAdminClient | null>,
) {
  return useQuery<SnapshotSliceDataMap[K]>({
    queryKey: sliceQueryKey(slice),
    queryFn: ({ signal }) => {
      const api = activeApiRef.current;
      if (!api) {
        throw new AdminApiError(0, "aborted", "No active Control Plane connection.");
      }
      return fetchSliceData(slice, api, signal);
    },
    enabled: false,
    retry: false,
    staleTime: Infinity,
  });
}

export function useCoreDomainQueries(activeApiRef: RefObject<SourdoughAdminClient | null>): {
  data: CoreDomainData;
  errors: SliceErrorEntry[];
} {
  const statusQ = useSliceQuery("status", activeApiRef);
  const overviewQ = useSliceQuery("overview", activeApiRef);
  const digestQ = useSliceQuery("digest", activeApiRef);
  const configQ = useSliceQuery("config", activeApiRef);
  const agentsQ = useSliceQuery("agents", activeApiRef);
  const briefingsQ = useSliceQuery("briefings", activeApiRef);

  const data = useMemo<CoreDomainData>(
    () => ({
      status: statusQ.data ?? null,
      overview: overviewQ.data ?? null,
      digest: digestQ.data ?? null,
      configSnapshot: configQ.data ?? null,
      agents: agentsQ.data ?? EMPTY_AGENTS,
      briefings: briefingsQ.data?.briefings ?? EMPTY_BRIEFINGS,
      briefingsNextCursor: briefingsQ.data?.nextCursor ?? null,
    }),
    [statusQ.data, overviewQ.data, digestQ.data, configQ.data, agentsQ.data, briefingsQ.data],
  );

  const errors = useMemo<SliceErrorEntry[]>(
    () => [
      { slice: "status", error: statusQ.error },
      { slice: "overview", error: overviewQ.error },
      { slice: "digest", error: digestQ.error },
      { slice: "config", error: configQ.error },
      { slice: "agents", error: agentsQ.error },
      { slice: "briefings", error: briefingsQ.error },
    ],
    [statusQ.error, overviewQ.error, digestQ.error, configQ.error, agentsQ.error, briefingsQ.error],
  );

  return { data, errors };
}

export function useExecutionDomainQueries(activeApiRef: RefObject<SourdoughAdminClient | null>): {
  data: ExecutionDomainData;
  errors: SliceErrorEntry[];
} {
  const workQ = useSliceQuery("work", activeApiRef);
  const shiftsQ = useSliceQuery("shifts", activeApiRef);
  const inboxQ = useSliceQuery("inbox", activeApiRef);
  const timersQ = useSliceQuery("timers", activeApiRef);

  const data = useMemo<ExecutionDomainData>(
    () => ({
      workItems: workQ.data?.items ?? EMPTY_WORK_ITEMS,
      workNextCursor: workQ.data?.nextCursor ?? null,
      shifts: shiftsQ.data?.shifts ?? EMPTY_SHIFTS,
      shiftsNextCursor: shiftsQ.data?.nextCursor ?? null,
      inboxItems: inboxQ.data ?? EMPTY_INBOX,
      timers: timersQ.data ?? EMPTY_TIMERS,
    }),
    [workQ.data, shiftsQ.data, inboxQ.data, timersQ.data],
  );

  const errors = useMemo<SliceErrorEntry[]>(
    () => [
      { slice: "work", error: workQ.error },
      { slice: "shifts", error: shiftsQ.error },
      { slice: "inbox", error: inboxQ.error },
      { slice: "timers", error: timersQ.error },
    ],
    [workQ.error, shiftsQ.error, inboxQ.error, timersQ.error],
  );

  return { data, errors };
}

export function useGovernanceDomainQueries(activeApiRef: RefObject<SourdoughAdminClient | null>): {
  data: GovernanceDomainData;
  errors: SliceErrorEntry[];
} {
  const policiesQ = useSliceQuery("policies", activeApiRef);
  const policyBindingsQ = useSliceQuery("policyBindings", activeApiRef);
  const auditQ = useSliceQuery("audit", activeApiRef);

  const data = useMemo<GovernanceDomainData>(
    () => ({
      policies: policiesQ.data ?? EMPTY_POLICIES,
      policyBindings: policyBindingsQ.data ?? EMPTY_POLICY_BINDINGS,
      auditEntries: auditQ.data?.entries ?? EMPTY_AUDIT_ENTRIES,
      auditNextCursor: auditQ.data?.nextCursor ?? null,
    }),
    [policiesQ.data, policyBindingsQ.data, auditQ.data],
  );

  const errors = useMemo<SliceErrorEntry[]>(
    () => [
      { slice: "policies", error: policiesQ.error },
      { slice: "policyBindings", error: policyBindingsQ.error },
      { slice: "audit", error: auditQ.error },
    ],
    [policiesQ.error, policyBindingsQ.error, auditQ.error],
  );

  return { data, errors };
}

export function useFinanceDomainQueries(activeApiRef: RefObject<SourdoughAdminClient | null>): {
  data: FinanceDomainData;
  errors: SliceErrorEntry[];
} {
  const accountsQ = useSliceQuery("accounts", activeApiRef);
  const transactionsQ = useSliceQuery("transactions", activeApiRef);
  const trialBalanceQ = useSliceQuery("trialBalance", activeApiRef);
  const incomeStatementQ = useSliceQuery("incomeStatement", activeApiRef);
  const usageSummaryQ = useSliceQuery("usageSummary", activeApiRef);
  const usageRecordsQ = useSliceQuery("usageRecords", activeApiRef);

  const data = useMemo<FinanceDomainData>(
    () => ({
      accounts: accountsQ.data ?? EMPTY_ACCOUNTS,
      transactions: transactionsQ.data?.transactions ?? EMPTY_TRANSACTIONS,
      txNextCursor: transactionsQ.data?.nextCursor ?? null,
      trialBalance: trialBalanceQ.data ?? null,
      incomeStatement: incomeStatementQ.data ?? null,
      usageSummary: usageSummaryQ.data ?? null,
      usageRecords: usageRecordsQ.data ?? EMPTY_USAGE_RECORDS,
    }),
    [
      accountsQ.data,
      transactionsQ.data,
      trialBalanceQ.data,
      incomeStatementQ.data,
      usageSummaryQ.data,
      usageRecordsQ.data,
    ],
  );

  const errors = useMemo<SliceErrorEntry[]>(
    () => [
      { slice: "accounts", error: accountsQ.error },
      { slice: "transactions", error: transactionsQ.error },
      { slice: "trialBalance", error: trialBalanceQ.error },
      { slice: "incomeStatement", error: incomeStatementQ.error },
      { slice: "usageSummary", error: usageSummaryQ.error },
      { slice: "usageRecords", error: usageRecordsQ.error },
    ],
    [
      accountsQ.error,
      transactionsQ.error,
      trialBalanceQ.error,
      incomeStatementQ.error,
      usageSummaryQ.error,
      usageRecordsQ.error,
    ],
  );

  return { data, errors };
}

export function useEcosystemDomainQueries(activeApiRef: RefObject<SourdoughAdminClient | null>): {
  data: EcosystemDomainData;
  errors: SliceErrorEntry[];
} {
  const connectorsQ = useSliceQuery("connectors", activeApiRef);
  const catalogQ = useSliceQuery("catalog", activeApiRef);
  const outboxQ = useSliceQuery("outbox", activeApiRef);
  const repoFilesQ = useSliceQuery("repoFiles", activeApiRef);
  const repoCommitsQ = useSliceQuery("repoCommits", activeApiRef);
  const repoBranchesQ = useSliceQuery("repoBranches", activeApiRef);
  const appViewsQ = useSliceQuery("appViews", activeApiRef);

  const data = useMemo<EcosystemDomainData>(
    () => ({
      connectors: connectorsQ.data ?? EMPTY_CONNECTORS,
      catalog: catalogQ.data?.adapters ?? EMPTY_CATALOG,
      catalogPresets: catalogQ.data?.presets ?? EMPTY_CATALOG_PRESETS,
      outbox: outboxQ.data ?? EMPTY_OUTBOX,
      repoFiles: repoFilesQ.data ?? EMPTY_REPO_FILES,
      repoWidgets: appViewsQ.data ?? EMPTY_REPO_WIDGETS,
      repoCommits: repoCommitsQ.data ?? EMPTY_REPO_COMMITS,
      repoBranches: repoBranchesQ.data ?? EMPTY_REPO_BRANCHES,
    }),
    [
      connectorsQ.data,
      catalogQ.data,
      outboxQ.data,
      repoFilesQ.data,
      appViewsQ.data,
      repoCommitsQ.data,
      repoBranchesQ.data,
    ],
  );

  const errors = useMemo<SliceErrorEntry[]>(
    () => [
      { slice: "connectors", error: connectorsQ.error },
      { slice: "catalog", error: catalogQ.error },
      { slice: "outbox", error: outboxQ.error },
      { slice: "repoFiles", error: repoFilesQ.error },
      { slice: "appViews", error: appViewsQ.error },
      { slice: "repoCommits", error: repoCommitsQ.error },
      { slice: "repoBranches", error: repoBranchesQ.error },
    ],
    [
      connectorsQ.error,
      catalogQ.error,
      outboxQ.error,
      repoFilesQ.error,
      appViewsQ.error,
      repoCommitsQ.error,
      repoBranchesQ.error,
    ],
  );

  return { data, errors };
}
