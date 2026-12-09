import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  Button,
  Icon,
  Notice,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarItem,
  SidebarLayout,
  Stack,
  type IconName,
} from "@openboa/yogurt";
import type { Route, WorkspaceId } from "../api/types";
import { useCompany } from "../state/companyStore";
import { approvalsQueryKey } from "../state/queryKeys";
import {
  agentDisplayName,
  countActiveWork,
  countBoardDecisions,
  formatRelativeMs,
  getBoardOpenElicitations,
  isBoardEscalatedWork,
  isDesktopWebView,
} from "../state/format";
import { isFullscreenRoute, routeFrameKey } from "../state/uiStateStore";
import { ConsequenceConfirmDialog } from "./ConsequenceConfirmDialog";
import { ShellCommandPalette, type AppViewNavEntry } from "./shell/ShellCommandPalette";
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

  useEffect(() => {
    const onDesktopChrome = () => setIsDesktop(isDesktopWebView());
    const onOpenPalette = () => setPaletteOpen(true);
    window.addEventListener("sourdough:desktop-chrome", onDesktopChrome);
    window.addEventListener("sourdough:open-palette", onOpenPalette);
    return () => {
      window.removeEventListener("sourdough:desktop-chrome", onDesktopChrome);
      window.removeEventListener("sourdough:open-palette", onOpenPalette);
    };
  }, []);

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
    queryFn: ({ signal }) => client!.listApprovals({ status: "pending" }, { signal }),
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
  const companyDisplayName =
    data.overview?.company_name || data.status?.instance_id || "Sourdough";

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

  const resolveAppTitle = (connectorName: string, viewId: string) =>
    appViewEntries.find((e) => e.connectorName === connectorName && e.viewId === viewId)?.title ??
    connectorName;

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

  const executiveAgentId = useMemo(() => {
    const comp = data.configSnapshot?.config?.company as
      | { executive_agent_id?: string }
      | undefined;
    return comp?.executive_agent_id?.trim() || "ceo";
  }, [data.configSnapshot]);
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
    if (routeStack.length < 2) return VIEW_LABELS[workspace];
    const parent = routeStack[routeStack.length - 2];
    return labelForRoute(parent, {
      agents: data.agents,
      workItems: data.workItems,
      repoWidgets: data.repoWidgets,
      executiveAgentId,
      appTitle: resolveAppTitle,
    });
  }, [data.agents, data.workItems, data.repoWidgets, executiveAgentId, routeStack, workspace]);

  // 6-Workspace Company Factory IA (strictly <= 6 primary nav items; System lives in SidebarFooter)
  const primaryItems: Array<{
    id: WorkspaceId;
    label: string;
    icon: IconName;
    count?: number;
  }> = [
    { id: "company", label: "Company", icon: "home" },
    { id: "decisions", label: "Decisions", icon: "inbox", count: decisionCount || undefined },
    { id: "missions", label: "Missions", icon: "layers", count: activeWorkCount || undefined },
    { id: "apps", label: "Apps", icon: "puzzle", count: unknownOutboxCount || undefined },
    { id: "finance", label: "Finance", icon: "chart" },
    { id: "repo", label: "Repo", icon: "git-branch" },
  ];

  const banners = (isPaused ||
    isReconnecting ||
    isOffline ||
    Boolean(syncError) ||
    Boolean(ssePermanentError) ||
    activeAlerts.length > 0) && (
    <div className="sd-banner-slot">
      <Stack gap={8}>
        {activeAlerts.slice(0, 2).map((alert, idx) => (
          <Notice
            key={`${alert.kind}-${alert.resource_ref}-${idx}`}
            tone={alert.severity === "danger" ? "danger" : "warning"}
            title={
              alert.kind === "llm_auth_relogin_required"
                ? "LLM provider credential requires rotation"
                : alert.kind === "connector_plugin_error"
                  ? "Connector plugin load warning"
                  : `Operational alert · ${alert.kind.replace(/_/g, " ")}`
            }
            action={
              <Button
                size="compact"
                emphasis="quiet"
                onClick={() => {
                  if (alert.kind === "llm_auth_relogin_required") {
                    openSystemSection("settings");
                  } else {
                    openCompanyTab("effectiveness");
                  }
                }}
              >
                {alert.kind === "llm_auth_relogin_required" ? "Rotate credential" : "Inspect"}
              </Button>
            }
          >
            {alert.summary}
          </Notice>
        ))}
        {activeAlerts.length > 2 && (
          <Notice
            tone="warning"
            title={`${activeAlerts.length - 2} additional operational signal(s)`}
            action={
              <Button
                size="compact"
                emphasis="quiet"
                onClick={() => openCompanyTab("effectiveness")}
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
                onClick={() => setPauseDialogOpen(true)}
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
              <Button size="compact" emphasis="quiet" onClick={() => void refreshAll()}>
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
              <Button size="compact" emphasis="quiet" onClick={() => void refreshAll()}>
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

  const stageArea = (
    <div className="sd-stage-column">
      {banners}
      <main className="sd-stage" data-fill={fillHeight ? "true" : "false"}>
        <div key={routeFrameKey(activeRoute)} className="sd-route-frame">
          {children}
        </div>
      </main>
    </div>
  );

  const sidebarNavigation = (
    <>
      <SidebarContent label="Workspace navigation">
        <SidebarGroup>
          {primaryItems.map((item) => {
            const badge =
              item.id === "decisions" && item.count !== undefined ? (
                <span
                  className="sd-nav-signal-badge"
                  aria-label={`${item.count} pending sign-off`}
                >
                  <span className="sd-signal-pip" aria-hidden="true" />
                  {!sidebarCollapsed && <span className="sd-tabular">{item.count}</span>}
                </span>
              ) : !sidebarCollapsed && item.count !== undefined ? (
                <span className="sd-nav-count sd-tabular" aria-label={`${item.count} pending`}>
                  {item.count}
                </span>
              ) : undefined;

            return (
              <SidebarItem
                key={item.id}
                label={item.label}
                icon={<Icon name={item.icon} size={16} />}
                active={workspace === item.id}
                badge={badge}
                onSelect={() => setWorkspace(item.id)}
              />
            );
          })}
        </SidebarGroup>
      </SidebarContent>

      <SidebarFooter
        compact={
          <>
            <SidebarItem
              label="System"
              icon={<Icon name="sliders" size={16} />}
              active={workspace === "system"}
              onSelect={() => setWorkspace("system")}
            />
            <SidebarItem
              label={`Switch to ${appearance === "light" ? "dark" : "light"} mode`}
              icon={<Icon name={appearance === "light" ? "moon" : "sun"} size={16} />}
              onSelect={toggleAppearance}
            />
          </>
        }
      >
        <div className="sd-sidebar-footer-stack">
          <SidebarItem
            label="System"
            icon={<Icon name="sliders" size={16} />}
            active={workspace === "system"}
            onSelect={() => setWorkspace("system")}
          />
          <SidebarItem
            label={appearance === "light" ? "Dark mode" : "Light mode"}
            icon={<Icon name={appearance === "light" ? "moon" : "sun"} size={16} />}
            onSelect={toggleAppearance}
          />
        </div>
      </SidebarFooter>
    </>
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
        title={isPaused ? "Resume company operations?" : "Pause all autonomous operations?"}
        whatChanges={
          isPaused
            ? "Autonomous employees resume scheduled routines and queued work immediately."
            : "Halts active autonomous runs and holds outbound actions immediately."
        }
        whatStaysUntouched="Published /repo history, financial ledger entries, and Board read-only access remain completely intact."
        confirmLabel={isPaused ? "Resume company" : "Pause company"}
        tone={isPaused ? "brand" : "danger"}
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
