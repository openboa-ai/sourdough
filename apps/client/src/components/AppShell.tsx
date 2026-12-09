import {
  Button,
  Icon,
  type IconName,
  Notice,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarItem,
  SidebarLayout,
  Stack,
} from "@openboa/yogurt";
import { useQuery } from "@tanstack/react-query";
import { type ReactNode, useCallback, useMemo, useState } from "react";
import type {
  ActiveAlertItem,
  AppearanceMode,
  CompanyTabId,
  JsonObject,
  Route,
  SystemSectionId,
  WorkspaceId,
} from "../api/types";
import { useCustomWindowEvent } from "../state/browserSync";
import { useCompany } from "../state/companyStore";
import {
  agentDisplayName,
  countActiveWork,
  countBoardDecisions,
  formatRelativeMs,
  getBoardOpenElicitations,
  isBoardEscalatedWork,
  isDesktopWebView,
} from "../state/format";
import { approvalsQueryKey } from "../state/queryKeys";
import { isFullscreenRoute, routeFrameKey } from "../state/uiStateStore";
import { ConsequenceConfirmDialog } from "./ConsequenceConfirmDialog";
import { type AppViewNavEntry, ShellCommandPalette } from "./shell/ShellCommandPalette";
import { ShellTopbar } from "./shell/ShellTopbar";
import { useShellShortcuts } from "./shell/useShellShortcuts";

const SIDEBAR_STORAGE_KEY = "sourdough.sidebar.collapsed";

const VIEW_LABELS: Record<WorkspaceId, string> = {
  company: "Company",
  decisions: "Decisions",
  missions: "Missions",
  apps: "Apps",
  finance: "Finance",
  repo: "Repo",
  system: "System",
};

interface PrimaryNavItem {
  id: WorkspaceId;
  label: string;
  icon: IconName;
  count?: number;
}

function readInitialSidebarCollapsed(): boolean {
  if (typeof window === "undefined") return true;
  const param = new URLSearchParams(window.location.search).get("sidebar");
  if (param === "expanded" || param === "full") return false;
  if (param === "rail" || param === "collapsed") return true;
  try {
    const saved = window.localStorage.getItem(SIDEBAR_STORAGE_KEY);
    if (saved === "false") return false;
    if (saved === "true") return true;
  } catch {
    // ignore storage access errors
  }
  return true;
}

function readExecutiveAgentId(config: JsonObject | undefined): string {
  const company = config?.company;
  if (
    typeof company === "object" &&
    company !== null &&
    !Array.isArray(company) &&
    "executive_agent_id" in company &&
    typeof company.executive_agent_id === "string"
  ) {
    const trimmed = company.executive_agent_id.trim();
    if (trimmed) return trimmed;
  }
  return "ceo";
}

function labelForRoute(
  route: Route,
  ctx: {
    agents: ReturnType<typeof useCompany>["data"]["agents"];
    workItems: ReturnType<typeof useCompany>["data"]["workItems"];
    repoWidgets: ReturnType<typeof useCompany>["data"]["repoWidgets"];
    executiveAgentId: string;
    appTitle: (connectorName: string, viewId: string) => string;
  },
): string {
  switch (route.kind) {
    case "company":
      return "Company";
    case "decisions":
      return "Decisions";
    case "missions":
      return "Missions";
    case "work_detail": {
      const w = ctx.workItems.find((item) => item.work_id === route.workId);
      return w?.title ?? "Mission Detail";
    }
    case "work_new":
      return "New Initiative";
    case "employee": {
      const a = ctx.agents.find((ag) => ag.agent_id === route.agentId);
      return a ? agentDisplayName(a) : route.agentId;
    }
    case "direct_ceo": {
      const exec = ctx.agents.find((ag) => ag.agent_id === ctx.executiveAgentId);
      return exec ? `Direct ${agentDisplayName(exec)}` : "Direct Executive Lead";
    }
    case "diff_review": {
      const w = ctx.workItems.find((item) => item.work_id === route.workId);
      return w ? `Diff · ${w.title}` : "Proposal Diff Review";
    }
    case "shift_trace": {
      const a = route.agentId ? ctx.agents.find((ag) => ag.agent_id === route.agentId) : null;
      return a ? `Cycle Trace · ${agentDisplayName(a)}` : "Cycle Execution Trace";
    }
    case "charter":
      return "Charter & Authority";
    case "apps":
      return "Apps";
    case "app_view":
      return ctx.appTitle(route.connectorName, route.viewId);
    case "company_widget": {
      const w = ctx.repoWidgets.find(
        (item) => item.path === route.widgetPath || item.id === route.widgetPath,
      );
      return w?.title ?? route.widgetPath;
    }
    case "app_connect":
      return "Connect App";
    case "app_settings":
      return `Configure ${route.connectorName}`;
    case "finance":
      return "Finance";
    case "repo":
      return "Repo";
    case "system":
      return "System";
  }
}

function alertTitle(alert: ActiveAlertItem): string {
  if (alert.kind === "llm_auth_relogin_required") {
    return "LLM provider credential requires rotation";
  }
  if (alert.kind === "connector_plugin_error") {
    return "Connector plugin load warning";
  }
  return `Operational alert · ${alert.kind.replace(/_/g, " ")}`;
}

function AppShellBanners({
  activeAlerts,
  isPaused,
  isReconnecting,
  isOffline,
  isLoopbackTarget,
  baseUrl,
  lastSyncedAt,
  syncError,
  ssePermanentError,
  onOpenSystemSection,
  onOpenCompanyTab,
  onOpenPauseDialog,
  onRefreshAll,
}: {
  activeAlerts: readonly ActiveAlertItem[];
  isPaused: boolean;
  isReconnecting: boolean;
  isOffline: boolean;
  isLoopbackTarget: boolean;
  baseUrl: string;
  lastSyncedAt: number | null;
  syncError: string | null;
  ssePermanentError: string | null;
  onOpenSystemSection: (section: SystemSectionId) => void;
  onOpenCompanyTab: (tab: CompanyTabId) => void;
  onOpenPauseDialog: () => void;
  onRefreshAll: () => void;
}) {
  const hasBanner =
    isPaused ||
    isReconnecting ||
    isOffline ||
    Boolean(syncError) ||
    Boolean(ssePermanentError) ||
    activeAlerts.length > 0;
  if (!hasBanner) return null;

  return (
    <div className="sd-banner-slot">
      <Stack gap={8}>
        {activeAlerts.slice(0, 2).map((alert) => {
          const isAuthAlert = alert.kind === "llm_auth_relogin_required";
          return (
            <Notice
              key={`${alert.kind}-${alert.resource_ref}-${alert.summary}`}
              tone={alert.severity === "danger" ? "danger" : "warning"}
              title={alertTitle(alert)}
              action={
                <Button
                  size="compact"
                  emphasis="quiet"
                  onClick={() =>
                    isAuthAlert
                      ? onOpenSystemSection("settings")
                      : onOpenCompanyTab("effectiveness")
                  }
                >
                  {isAuthAlert ? "Rotate credential" : "Inspect"}
                </Button>
              }
            >
              {alert.summary}
            </Notice>
          );
        })}
        {activeAlerts.length > 2 && (
          <Notice
            tone="warning"
            title={`${activeAlerts.length - 2} additional operational signal(s)`}
            action={
              <Button
                size="compact"
                emphasis="quiet"
                onClick={() => onOpenCompanyTab("effectiveness")}
              >
                View all signals
              </Button>
            }
          >
            Inspect the full operational signals inbox under Company &gt; Effectiveness.
          </Notice>
        )}
        {isPaused && (
          <Notice
            tone="danger"
            title="Company operations are paused"
            action={
              <Button
                size="compact"
                emphasis="filled"
                tone="brand"
                disabled={isOffline}
                onClick={onOpenPauseDialog}
              >
                Resume company
              </Button>
            }
          >
            All autonomous employees and scheduled routines are safely halted until you resume.
            Board read-only visibility stays active.
          </Notice>
        )}
        {!isPaused && (isReconnecting || isOffline) && (
          <Notice
            tone="warning"
            title={
              isLoopbackTarget
                ? "Reconnecting to local company server"
                : "Reconnecting to remote company server"
            }
          >
            {isLoopbackTarget
              ? `Local daemon at ${baseUrl} appears stopped or restarting. Showing verified data from ${formatRelativeMs(lastSyncedAt)}; mutating controls are paused until live connection resumes.`
              : `Network connection to ${baseUrl} interrupted. Showing verified data from ${formatRelativeMs(lastSyncedAt)}; mutating controls are paused until live connection resumes.`}
          </Notice>
        )}
        {syncError && (
          <Notice
            tone="warning"
            title="Showing last verified snapshot"
            action={
              <Button size="compact" emphasis="quiet" onClick={onRefreshAll}>
                Retry sync
              </Button>
            }
          >
            {syncError}
          </Notice>
        )}
        {ssePermanentError && (
          <Notice
            tone="warning"
            title="Live event stream unavailable"
            action={
              <Button size="compact" emphasis="quiet" onClick={onRefreshAll}>
                Refresh now
              </Button>
            }
          >
            {ssePermanentError}
          </Notice>
        )}
      </Stack>
    </div>
  );
}

function navItemBadge(item: PrimaryNavItem, sidebarCollapsed: boolean): ReactNode {
  if (item.id === "decisions" && item.count !== undefined) {
    return (
      <span className="sd-nav-signal-badge" title={`${item.count} pending sign-off`}>
        <span className="sd-signal-pip" aria-hidden="true" />
        {!sidebarCollapsed && <span className="sd-tabular">{item.count}</span>}
      </span>
    );
  }
  if (!sidebarCollapsed && item.count !== undefined) {
    return (
      <span className="sd-nav-count sd-tabular" title={`${item.count} pending`}>
        {item.count}
      </span>
    );
  }
  return undefined;
}

function AppShellSidebarNav({
  primaryItems,
  workspace,
  sidebarCollapsed,
  appearance,
  onSelectWorkspace,
  onToggleAppearance,
}: {
  primaryItems: readonly PrimaryNavItem[];
  workspace: WorkspaceId;
  sidebarCollapsed: boolean;
  appearance: AppearanceMode;
  onSelectWorkspace: (ws: WorkspaceId) => void;
  onToggleAppearance: () => void;
}) {
  const themeIcon = appearance === "light" ? "moon" : "sun";
  return (
    <>
      <SidebarContent label="Workspace navigation">
        <SidebarGroup>
          {primaryItems.map((item) => (
            <SidebarItem
              key={item.id}
              label={item.label}
              icon={<Icon name={item.icon} size={16} />}
              active={workspace === item.id}
              badge={navItemBadge(item, sidebarCollapsed)}
              onSelect={() => onSelectWorkspace(item.id)}
            />
          ))}
        </SidebarGroup>
      </SidebarContent>

      <SidebarFooter
        compact={
          <>
            <SidebarItem
              label="System"
              icon={<Icon name="sliders" size={16} />}
              active={workspace === "system"}
              onSelect={() => onSelectWorkspace("system")}
            />
            <SidebarItem
              label={`Switch to ${appearance === "light" ? "dark" : "light"} mode`}
              icon={<Icon name={themeIcon} size={16} />}
              onSelect={onToggleAppearance}
            />
          </>
        }
      >
        <div className="sd-sidebar-footer-stack">
          <SidebarItem
            label="System"
            icon={<Icon name="sliders" size={16} />}
            active={workspace === "system"}
            onSelect={() => onSelectWorkspace("system")}
          />
          <SidebarItem
            label={appearance === "light" ? "Dark mode" : "Light mode"}
            icon={<Icon name={themeIcon} size={16} />}
            onSelect={onToggleAppearance}
          />
        </div>
      </SidebarFooter>
    </>
  );
}

function buildPrimaryNavItems(
  decisionCount: number,
  activeWorkCount: number,
  unknownOutboxCount: number,
): PrimaryNavItem[] {
  return [
    { id: "company", label: "Company", icon: "home" },
    {
      id: "decisions",
      label: "Decisions",
      icon: "inbox",
      ...(decisionCount > 0 ? { count: decisionCount } : {}),
    },
    {
      id: "missions",
      label: "Missions",
      icon: "layers",
      ...(activeWorkCount > 0 ? { count: activeWorkCount } : {}),
    },
    {
      id: "apps",
      label: "Apps",
      icon: "puzzle",
      ...(unknownOutboxCount > 0 ? { count: unknownOutboxCount } : {}),
    },
    { id: "finance", label: "Finance", icon: "chart" },
    { id: "repo", label: "Repo", icon: "git-branch" },
  ];
}

function pauseDialogCopy(isPaused: boolean): {
  title: string;
  whatChanges: string;
  confirmLabel: string;
  tone: "brand" | "danger";
} {
  if (isPaused) {
    return {
      title: "Resume company operations?",
      whatChanges: "Autonomous employees resume scheduled routines and queued work immediately.",
      confirmLabel: "Resume company",
      tone: "brand",
    };
  }
  return {
    title: "Pause all autonomous operations?",
    whatChanges: "Halts active autonomous runs and holds outbound actions immediately.",
    confirmLabel: "Pause company",
    tone: "danger",
  };
}

interface AppShellProps {
  children: ReactNode;
  topbarAction?: ReactNode;
  fillHeight?: boolean;
}

export function AppShell({ children, topbarAction, fillHeight = false }: AppShellProps) {
  const {
    baseUrl,
    savedCompanies,
    sseState,
    ssePermanentError,
    lastSyncedAt,
    syncError,
    appearance,
    routeStack,
    activeRoute,
    canGoBack,
    workspace,
    client,
    data,
    goBack,
    goForward,
    setWorkspace,
    openCompanyTab,
    openAppView,
    openCompanyWidget,
    openDirectCeo,
    openConnectApp,
    openEmployeeDesk,
    openWorkDetail,
    openWorkNew,
    openCharterAuthority,
    openRepoFile,
    openSystemSection,
    toggleAppearance,
    switchCompany,
    disconnect,
    refreshAll,
    pushToast,
  } = useCompany();

  const [sidebarCollapsed, setSidebarCollapsedState] = useState<boolean>(() =>
    readInitialSidebarCollapsed(),
  );
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const [pauseDialogOpen, setPauseDialogOpen] = useState(false);
  const [isDesktop, setIsDesktop] = useState(() => isDesktopWebView());

  const setSidebarCollapsed = useCallback((next: boolean) => {
    setSidebarCollapsedState(next);
    try {
      window.localStorage.setItem(SIDEBAR_STORAGE_KEY, String(next));
    } catch {
      // ignore storage errors
    }
  }, []);

  const toggleSidebar = useCallback(() => {
    setSidebarCollapsedState((prev) => {
      const next = !prev;
      try {
        window.localStorage.setItem(SIDEBAR_STORAGE_KEY, String(next));
      } catch {
        // ignore
      }
      return next;
    });
  }, []);

  useCustomWindowEvent("sourdough:desktop-chrome", () => setIsDesktop(isDesktopWebView()));
  useCustomWindowEvent("sourdough:open-palette", () => setPaletteOpen(true));

  const togglePalette = useCallback(() => setPaletteOpen((p) => !p), []);
  const toggleShortcuts = useCallback(() => setShortcutsOpen((p) => !p), []);

  const { gChordVisible } = useShellShortcuts({
    canGoBack,
    goBack,
    goForward,
    setWorkspace,
    onToggleSidebar: toggleSidebar,
    onTogglePalette: togglePalette,
    onToggleShortcuts: toggleShortcuts,
    modalOpen: paletteOpen || shortcutsOpen || pauseDialogOpen,
  });

  const isPaused = (data.status?.active_pauses ?? []).includes("company:all");
  const isReconnecting = sseState === "connecting" || sseState === "reconnecting";
  const isOffline =
    sseState === "reconnecting" || (sseState === "disconnected" && !ssePermanentError);
  const isLoopbackTarget = useMemo(
    () => /^https?:\/\/(?:127\.0\.0\.1|localhost)(?::\d+)?(?:\/|$)/i.test(baseUrl),
    [baseUrl],
  );

  const pendingApprovalsQuery = useQuery({
    queryKey: approvalsQueryKey("pending"),
    queryFn: ({ signal }) => {
      if (!client) throw new Error("Client unavailable");
      return client.listApprovals({ status: "pending" }, { signal });
    },
    enabled: Boolean(client),
  });

  const pendingApprovalsCount = useMemo(() => {
    const items = pendingApprovalsQuery.data?.items;
    if (!Array.isArray(items)) return 0;
    return items.filter((item) => item.status === "pending").length;
  }, [pendingApprovalsQuery.data]);

  const decisionCount = useMemo(
    () =>
      countBoardDecisions({
        workItems: data.workItems,
        agents: data.agents,
        outbox: data.outbox,
        repoBranches: data.repoBranches,
      }) + pendingApprovalsCount,
    [data.workItems, data.agents, data.outbox, data.repoBranches, pendingApprovalsCount],
  );

  const unknownOutboxCount = useMemo(
    () => data.outbox.filter((o) => o.state === "outcome_unknown").length,
    [data.outbox],
  );

  const topBoardDecisionLabel = useMemo(() => {
    const escalated = data.workItems.find((w) => isBoardEscalatedWork(w, data.agents));
    if (escalated) return escalated.title;
    const elicitWork = data.workItems.find((w) => getBoardOpenElicitations(w).length > 0);
    if (elicitWork) return elicitWork.title;
    const unknown = data.outbox.find((o) => o.state === "outcome_unknown");
    if (unknown) return unknown.action_name;
    const conflict = data.repoBranches.find(
      (b) => b.kind === "consolidation" || b.kind === "conflict",
    );
    return conflict?.name ?? null;
  }, [data.agents, data.outbox, data.repoBranches, data.workItems]);

  const activeWorkCount = useMemo(() => countActiveWork(data.workItems), [data.workItems]);
  const companyDisplayName = data.overview?.company_name || data.status?.instance_id || "Sourdough";

  const appViewEntries = useMemo<AppViewNavEntry[]>(
    () =>
      data.connectors.map((conn) => ({
        connectorName: conn.name,
        viewId: conn.views[0]?.view_id ?? "__summary__",
        title: conn.name,
        ledgerAuthority: conn.ledger_authority,
        targetAccount: conn.target_binding?.account_label || "",
        hasUnknown: data.outbox.some(
          (o) => o.connector_id === conn.connector_id && o.state === "outcome_unknown",
        ),
      })),
    [data.connectors, data.outbox],
  );

  const resolveAppTitle = useCallback(
    (connectorName: string, viewId: string) =>
      appViewEntries.find((e) => e.connectorName === connectorName && e.viewId === viewId)?.title ??
      connectorName,
    [appViewEntries],
  );

  const handleTogglePauseConfirmed = async () => {
    if (!client) return;
    try {
      if (isPaused) {
        await client.resumePause("company:all");
        pushToast("Company resumed — autonomous employees are active.");
      } else {
        await client.engagePause("company:all", "Board Chairman paused operations");
        pushToast("Company paused — all autonomous work halted.");
      }
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not update company state.");
    }
  };

  const executiveAgentId = useMemo(
    () => readExecutiveAgentId(data.configSnapshot?.config),
    [data.configSnapshot],
  );
  const activeAlerts = data.overview?.active_alerts ?? [];

  const isFullscreen = isFullscreenRoute(activeRoute);
  const activeTitle = labelForRoute(activeRoute, {
    agents: data.agents,
    workItems: data.workItems,
    repoWidgets: data.repoWidgets,
    executiveAgentId,
    appTitle: resolveAppTitle,
  });

  const parentBreadcrumbLabel = useMemo(() => {
    const parent = routeStack.length >= 2 ? routeStack[routeStack.length - 2] : undefined;
    if (!parent) return VIEW_LABELS[workspace];
    return labelForRoute(parent, {
      agents: data.agents,
      workItems: data.workItems,
      repoWidgets: data.repoWidgets,
      executiveAgentId,
      appTitle: resolveAppTitle,
    });
  }, [
    data.agents,
    data.workItems,
    data.repoWidgets,
    executiveAgentId,
    resolveAppTitle,
    routeStack,
    workspace,
  ]);

  // 6-Workspace Company Factory IA (strictly <= 6 primary nav items; System lives in SidebarFooter)
  const primaryItems = buildPrimaryNavItems(decisionCount, activeWorkCount, unknownOutboxCount);
  const pauseCopy = pauseDialogCopy(isPaused);

  const stageArea = (
    <div className="sd-stage-column">
      <AppShellBanners
        activeAlerts={activeAlerts}
        isPaused={isPaused}
        isReconnecting={isReconnecting}
        isOffline={isOffline}
        isLoopbackTarget={isLoopbackTarget}
        baseUrl={baseUrl}
        lastSyncedAt={lastSyncedAt}
        syncError={syncError}
        ssePermanentError={ssePermanentError}
        onOpenSystemSection={openSystemSection}
        onOpenCompanyTab={openCompanyTab}
        onOpenPauseDialog={() => setPauseDialogOpen(true)}
        onRefreshAll={() => void refreshAll()}
      />
      <main className="sd-stage" data-fill={fillHeight ? "true" : "false"}>
        <div key={routeFrameKey(activeRoute)} className="sd-route-frame">
          {children}
        </div>
      </main>
    </div>
  );

  const sidebarNavigation = (
    <AppShellSidebarNav
      primaryItems={primaryItems}
      workspace={workspace}
      sidebarCollapsed={sidebarCollapsed}
      appearance={appearance}
      onSelectWorkspace={setWorkspace}
      onToggleAppearance={toggleAppearance}
    />
  );

  return (
    <div className="sd-root" data-desktop={isDesktop ? "true" : "false"}>
      <div className="sd-shell">
        <ShellTopbar
          isDesktop={isDesktop}
          isFullscreen={isFullscreen}
          sidebarCollapsed={sidebarCollapsed}
          onToggleSidebar={toggleSidebar}
          companyDisplayName={companyDisplayName}
          baseUrl={baseUrl}
          savedCompanies={savedCompanies}
          onSwitchCompany={(url) => void switchCompany(url)}
          onOpenCharter={() => openCharterAuthority()}
          onOpenShortcuts={() => setShortcutsOpen(true)}
          onDisconnect={disconnect}
          parentBreadcrumbLabel={parentBreadcrumbLabel}
          activeTitle={activeTitle}
          onGoBack={goBack}
          workspace={workspace}
          decisionCount={decisionCount}
          topBoardDecisionLabel={topBoardDecisionLabel}
          onOpenDecisions={() => setWorkspace("decisions")}
          topbarAction={topbarAction}
          isPaused={isPaused}
          isOffline={isOffline}
          onOpenPauseDialog={() => setPauseDialogOpen(true)}
          onOpenPalette={() => setPaletteOpen(true)}
        />

        {isFullscreen ? (
          stageArea
        ) : (
          <div className="sd-body-layout">
            <SidebarLayout
              label="Sourdough navigation"
              variant="flat"
              collapse="rail"
              width="212px"
              compactAt={0}
              collapsed={sidebarCollapsed}
              onCollapsedChange={setSidebarCollapsed}
              navigation={sidebarNavigation}
            >
              {stageArea}
            </SidebarLayout>
          </div>
        )}
      </div>

      <ShellCommandPalette
        paletteOpen={paletteOpen}
        onPaletteOpenChange={setPaletteOpen}
        shortcutsOpen={shortcutsOpen}
        onShortcutsOpenChange={setShortcutsOpen}
        appearance={appearance}
        isPaused={isPaused}
        sidebarCollapsed={sidebarCollapsed}
        data={data}
        appViewEntries={appViewEntries}
        onToggleSidebar={toggleSidebar}
        onDirectCeo={() => openDirectCeo()}
        onNewInitiative={() => openWorkNew()}
        onOpenCharter={() => openCharterAuthority()}
        onConnectApp={openConnectApp}
        onOpenPauseDialog={() => setPauseDialogOpen(true)}
        onToggleAppearance={toggleAppearance}
        onSelectWorkspace={setWorkspace}
        onOpenEmployee={(id) => openEmployeeDesk(id)}
        onOpenWork={(id) => openWorkDetail(id)}
        onOpenFile={(path) => openRepoFile(path)}
        onOpenAppView={openAppView}
        onOpenCompanyWidget={openCompanyWidget}
      />

      <ConsequenceConfirmDialog
        open={pauseDialogOpen}
        onOpenChange={setPauseDialogOpen}
        title={pauseCopy.title}
        whatChanges={pauseCopy.whatChanges}
        whatStaysUntouched="Published /repo history, financial ledger entries, and Board read-only access remain completely intact."
        confirmLabel={pauseCopy.confirmLabel}
        tone={pauseCopy.tone}
        onConfirm={handleTogglePauseConfirmed}
      />

      {gChordVisible && (
        <div className="sd-chord-hud" role="status" aria-label="Navigation shortcuts">
          <span className="sd-kbd-key">G</span>
          <span className="sd-coord-cap">JUMP</span>
          <span className="sd-muted-small">
            c Company · b Decisions · m Missions · a Apps · f Finance · r Repo · s System
          </span>
        </div>
      )}
    </div>
  );
}
