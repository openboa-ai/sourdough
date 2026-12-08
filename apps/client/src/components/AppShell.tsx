import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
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
import {
  agentDisplayName,
  countActiveWork,
  countBoardDecisions,
  formatRelativeMs,
  getBoardOpenElicitations,
  isBoardEscalatedWork,
  isDesktopWebView,
} from "../state/format";
import { isFullscreenRoute } from "../state/uiStateStore";
import { ConsequenceConfirmDialog } from "./ConsequenceConfirmDialog";
import { ShellCommandPalette, type AppViewNavEntry } from "./shell/ShellCommandPalette";
import { ShellTopbar } from "./shell/ShellTopbar";
import { useShellShortcuts } from "./shell/useShellShortcuts";

const SIDEBAR_STORAGE_KEY = "sourdough.sidebar.collapsed";

const VIEW_LABELS: Record<WorkspaceId, string> = {
  company: "Desks",
  briefings: "Decisions",
  work: "Work",
  app: "Apps",
  finance: "Finance",
  repository: "Repo",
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
      return "Desks";
    case "briefings":
      return "Decisions";
    case "work":
      return "Work";
    case "work_detail": {
      const w = ctx.workItems.find((item) => item.work_id === route.workId);
      return w?.title ?? "Work Detail";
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
    case "repository":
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
    activeAppView,
    client,
    data,
    goBack,
    goForward,
    setWorkspace,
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

  const decisionCount = useMemo(
    () =>
      countBoardDecisions({
        workItems: data.workItems,
        agents: data.agents,
        outbox: data.outbox,
        repoBranches: data.repoBranches,
      }),
    [data.workItems, data.agents, data.outbox, data.repoBranches],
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
        environment: conn.environment,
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

  // 5-Surface Core IA (Flow merged cleanly into Desks->Floor and Work->DAG)
  const primaryItems: Array<{
    id: WorkspaceId;
    label: string;
    icon: IconName;
    count?: number;
  }> = [
    { id: "company", label: "Desks", icon: "home" },
    { id: "briefings", label: "Decisions", icon: "inbox", count: decisionCount || undefined },
    { id: "work", label: "Work", icon: "layers", count: activeWorkCount || undefined },
    { id: "finance", label: "Finance", icon: "chart" },
    { id: "repository", label: "Repo", icon: "git-branch" },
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
                onClick={() =>
                  openSystemSection(
                    alert.kind === "llm_auth_relogin_required" ? "settings" : "policies",
                  )
                }
              >
                {alert.kind === "llm_auth_relogin_required" ? "Rotate credential" : "Inspect"}
              </Button>
            }
          >
            {alert.summary}
          </Notice>
        ))}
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
        <div key={JSON.stringify(activeRoute)} className="sd-route-frame">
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
            // In collapsed 44px rail: ONLY Decisions shows the rare #175174 micro-dot (zero dot clutter on Work)
            const badge =
              item.id === "briefings" && item.count !== undefined ? (
                <span className="sd-nav-signal-badge" aria-label={`${item.count} pending sign-off`}>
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

        {(appViewEntries.length > 0 || data.repoWidgets.length > 0 || !sidebarCollapsed) && (
          <SidebarGroup label="Apps">
            {appViewEntries.map((entry) => {
              const isCurrent =
                activeRoute.kind === "app_view" &&
                activeAppView?.connectorName === entry.connectorName;
              return (
                <SidebarItem
                  key={`${entry.connectorName}:${entry.viewId}`}
                  label={entry.title}
                  icon={<Icon name="puzzle" size={16} />}
                  active={isCurrent}
                  badge={
                    entry.hasUnknown ? (
                      <span
                        className="sd-env-dot"
                        data-env="test"
                        aria-label="Needs reconciliation"
                      />
                    ) : undefined
                  }
                  onSelect={() => openAppView(entry.connectorName, entry.viewId)}
                />
              );
            })}
            {data.repoWidgets.map((widget) => {
              const isCurrent =
                activeRoute.kind === "company_widget" && activeRoute.widgetPath === widget.path;
              return (
                <SidebarItem
                  key={widget.path}
                  label={widget.title}
                  icon={<Icon name="chart" size={16} />}
                  active={isCurrent}
                  onSelect={() => openCompanyWidget(widget.path)}
                />
              );
            })}
            {!sidebarCollapsed && (
              <SidebarItem
                label="Connect app"
                icon={<Icon name="plus" size={16} />}
                onSelect={() => openConnectApp()}
              />
            )}
          </SidebarGroup>
        )}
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
          onOpenDecisions={() => setWorkspace("briefings")}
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
            d Desks · b Decisions · w Work · f Finance · r Repo · s System
          </span>
        </div>
      )}
    </div>
  );
}
