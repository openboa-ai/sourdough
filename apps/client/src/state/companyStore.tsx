import type { createToaster } from "@openboa/yogurt";
import { QueryClientProvider } from "@tanstack/react-query";
import { type ReactNode, useCallback, useMemo, useState } from "react";
import type { SourdoughAdminClient } from "../api/client";
import type { SseConnectionState } from "../api/sse";
import type {
  ActiveAppView,
  AppearanceMode,
  AppsTabId,
  CompanyTabId,
  DirectCeoPrefill,
  EmployeeDeskTab,
  FullscreenInspector,
  LegacyWorkspaceId,
  RepoTabMode,
  Route,
  SavedCompanyEntry,
  SystemSectionId,
  WorkspaceId,
} from "../api/types";
import { ConnectionProvider, useConnection } from "./connectionStore";
import { createSourdoughQueryClient } from "./queryKeys";
import {
  approveWorkProposal,
  type CompanyDataState,
  SnapshotProvider,
  useCompanySnapshot,
} from "./snapshotStore";
import { type ToastNotice, UiStateProvider, useUiState } from "./uiStateStore";

export { approveWorkProposal };

interface CompanyContextValue {
  baseUrl: string;
  token: string;
  savedCompanies: SavedCompanyEntry[];
  connected: boolean;
  connecting: boolean;
  connectionError: string | null;
  sseState: SseConnectionState;
  ssePermanentError: string | null;
  lastSyncedAt: number | null;
  digestAcknowledged: boolean;
  syncError: string | null;
  appearance: AppearanceMode;
  routeStack: Route[];
  activeRoute: Route;
  canGoBack: boolean;
  canGoForward: boolean;
  workspace: WorkspaceId;
  activeAppView: ActiveAppView | null;
  fullscreenInspector: FullscreenInspector | null;
  client: SourdoughAdminClient | null;
  data: CompanyDataState;
  loadingData: boolean;
  toaster: ReturnType<typeof createToaster>;
  toasts: ToastNotice[];
  directCeoPrefill: DirectCeoPrefill | null;
  inspectedAgentId: string | null;
  inspectedRepoPath: string | null;
  pushRoute: (route: Route) => void;
  replaceRoute: (route: Route) => void;
  goBack: () => void;
  goForward: () => void;
  setWorkspace: (ws: LegacyWorkspaceId) => void;
  openCompanyTab: (tab: CompanyTabId) => void;
  openAppsTab: (tab: AppsTabId) => void;
  openAppView: (connectorName: string, viewId: string) => void;
  openCompanyWidget: (widgetPath: string) => void;
  openDirectCeo: (prefill?: DirectCeoPrefill) => void;
  openConnectApp: () => void;
  openAppSettings: (connectorName: string) => void;
  openEmployeeDesk: (agentId: string, tab?: EmployeeDeskTab) => void;
  openWorkDetail: (workId: string) => void;
  openWorkNew: (parentId?: string) => void;
  openDiffReview: (workId: string) => void;
  openShiftTrace: (shiftId: string, agentId?: string) => void;
  openCharterAuthority: (agentId?: string) => void;
  closeFullscreenInspector: () => void;
  openRepoFile: (path: string, mode?: RepoTabMode) => void;
  openRepoFilter: (filter: string) => void;
  openSystemSection: (section: SystemSectionId | "apps") => void;
  clearInspectedRepoPath: () => void;
  loadMoreWork: () => Promise<void>;
  loadMoreShifts: () => Promise<void>;
  loadMoreBriefings: () => Promise<void>;
  loadMoreAudit: () => Promise<void>;
  acknowledgeDigest: () => Promise<void>;
  toggleAppearance: () => void;
  connect: (url: string, bearerToken: string) => Promise<boolean>;
  switchCompany: (url: string) => Promise<void>;
  disconnect: () => void;
  refreshAll: () => Promise<void>;
  pushToast: (message: string) => void;
  dismissToast: (id: string) => void;
}

export function CompanyProvider({ children }: { children: ReactNode }) {
  const [queryClient] = useState(() => createSourdoughQueryClient());
  return (
    <QueryClientProvider client={queryClient}>
      <UiStateProvider>
        <SnapshotProvider>
          <ConnectionProvider>{children}</ConnectionProvider>
        </SnapshotProvider>
      </UiStateProvider>
    </QueryClientProvider>
  );
}

export function useCompany(): CompanyContextValue {
  const ui = useUiState();
  const snap = useCompanySnapshot();
  const conn = useConnection();

  const loadMoreWork = useCallback(() => snap.loadMoreWork(conn.client), [snap, conn.client]);
  const loadMoreShifts = useCallback(() => snap.loadMoreShifts(conn.client), [snap, conn.client]);
  const loadMoreBriefings = useCallback(
    () => snap.loadMoreBriefings(conn.client),
    [snap, conn.client],
  );
  const loadMoreAudit = useCallback(() => snap.loadMoreAudit(conn.client), [snap, conn.client]);
  const acknowledgeDigest = useCallback(
    () => snap.acknowledgeDigest(conn.client, ui.pushToast),
    [snap, conn.client, ui.pushToast],
  );

  return useMemo<CompanyContextValue>(
    () => ({
      baseUrl: conn.baseUrl,
      token: conn.token,
      savedCompanies: conn.savedCompanies,
      connected: conn.connected,
      connecting: conn.connecting,
      connectionError: conn.connectionError,
      sseState: conn.sseState,
      ssePermanentError: conn.ssePermanentError,
      lastSyncedAt: snap.lastSyncedAt,
      digestAcknowledged: snap.digestAcknowledged,
      syncError: snap.syncError,
      appearance: ui.appearance,
      routeStack: ui.routeStack,
      activeRoute: ui.activeRoute,
      canGoBack: ui.canGoBack,
      canGoForward: ui.canGoForward,
      workspace: ui.workspace,
      activeAppView: ui.activeAppView,
      fullscreenInspector: ui.fullscreenInspector,
      client: conn.client,
      data: snap.data,
      loadingData: snap.loadingData,
      toaster: ui.toaster,
      toasts: ui.toasts,
      directCeoPrefill: ui.directCeoPrefill,
      inspectedAgentId: ui.inspectedAgentId,
      inspectedRepoPath: ui.inspectedRepoPath,
      pushRoute: ui.pushRoute,
      replaceRoute: ui.replaceRoute,
      goBack: ui.goBack,
      goForward: ui.goForward,
      setWorkspace: ui.setWorkspace,
      openCompanyTab: ui.openCompanyTab,
      openAppsTab: ui.openAppsTab,
      openAppView: ui.openAppView,
      openCompanyWidget: ui.openCompanyWidget,
      openDirectCeo: ui.openDirectCeo,
      openConnectApp: ui.openConnectApp,
      openAppSettings: ui.openAppSettings,
      openEmployeeDesk: ui.openEmployeeDesk,
      openWorkDetail: ui.openWorkDetail,
      openWorkNew: ui.openWorkNew,
      openDiffReview: ui.openDiffReview,
      openShiftTrace: ui.openShiftTrace,
      openCharterAuthority: ui.openCharterAuthority,
      closeFullscreenInspector: ui.closeFullscreenInspector,
      openRepoFile: ui.openRepoFile,
      openRepoFilter: ui.openRepoFilter,
      openSystemSection: ui.openSystemSection,
      clearInspectedRepoPath: ui.clearInspectedRepoPath,
      loadMoreWork,
      loadMoreShifts,
      loadMoreBriefings,
      loadMoreAudit,
      acknowledgeDigest,
      toggleAppearance: ui.toggleAppearance,
      connect: conn.connect,
      switchCompany: conn.switchCompany,
      disconnect: conn.disconnect,
      refreshAll: conn.refreshAll,
      pushToast: ui.pushToast,
      dismissToast: ui.dismissToast,
    }),
    [
      conn,
      snap,
      ui,
      loadMoreWork,
      loadMoreShifts,
      loadMoreBriefings,
      loadMoreAudit,
      acknowledgeDigest,
    ],
  );
}
