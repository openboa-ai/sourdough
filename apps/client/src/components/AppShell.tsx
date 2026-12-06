import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  Badge,
  Button,
  Command,
  Dialog,
  Divider,
  Icon,
  Inline,
  Notice,
  Popover,
  ProjectMark,
  SidebarContent,
  SidebarGroup,
  SidebarItem,
  SidebarLayout,
  SidebarTrigger,
  Stack,
  Text,
  ToastStack,
  type IconName,
} from "@openboa/yogurt";
import { IconButton } from "@openboa/yogurt/icon-button";
import type { Route, WorkspaceId } from "../api/types";
import { useCompany } from "../state/companyStore";
import {
  activeAgentsOnly,
  agentDisplayName,
  countActiveWork,
  countBoardDecisions,
  formatRelativeMs,
  isDesktopWebView,
} from "../state/format";
import { isFullscreenRoute } from "../state/uiStateStore";
import { LivePulseIsland } from "../ui/LivePulseIsland";
import { ConsequenceConfirmDialog } from "./ConsequenceConfirmDialog";

const VIEW_LABELS: Record<WorkspaceId, string> = {
  company: "Company",
  briefings: "Briefings",
  work: "Work",
  app: "App",
  finance: "Finance",
  repository: "Repository",
  system: "System",
};

function labelForRoute(
  route: Route,
  ctx: {
    agents: ReturnType<typeof useCompany>["data"]["agents"];
    workItems: ReturnType<typeof useCompany>["data"]["workItems"];
    appTitle: (connectorName: string, viewId: string) => string;
  },
): string {
  switch (route.kind) {
    case "company":
      return "Company";
    case "briefings":
      return "Briefings";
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
      const ceo = ctx.agents.find((ag) => ag.agent_id === "ceo");
      return ceo ? `Direct ${agentDisplayName(ceo)}` : "Direct Executive Lead";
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
    case "app_connect":
      return "Connect App";
    case "app_settings":
      return `Configure ${route.connectorName}`;
    case "finance":
      return "Finance";
    case "repository":
      return "Repository";
    case "system":
      return "System";
  }
}

interface AppShellProps {
  children: ReactNode;
  topbarAction?: ReactNode;
  topbarMeta?: ReactNode;
  fillHeight?: boolean;
}

export function AppShell({
  children,
  topbarAction,
  topbarMeta,
  fillHeight = false,
}: AppShellProps) {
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
    toasts,
    goBack,
    goForward,
    setWorkspace,
    openAppView,
    openDirectCeo,
    openConnectApp,
    openEmployeeDesk,
    openWorkDetail,
    openWorkNew,
    openCharterAuthority,
    openRepoFile,
    toggleAppearance,
    switchCompany,
    disconnect,
    refreshAll,
    pushToast,
    dismissToast,
  } = useCompany();

  const [paletteOpen, setPaletteOpen] = useState(false);
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const [statusPopoverOpen, setStatusPopoverOpen] = useState(false);
  const [companySwitcherOpen, setCompanySwitcherOpen] = useState(false);
  const [pauseDialogOpen, setPauseDialogOpen] = useState(false);
  const [gChordVisible, setGChordVisible] = useState(false);
  const gChordTimerRef = useRef<number | null>(null);
  const awaitingGChordRef = useRef(false);

  const isDesktop = useMemo(() => isDesktopWebView(), []);
  const isPaused = (data.status?.active_pauses ?? []).includes("company:all");
  const isReconnecting = sseState === "connecting" || sseState === "reconnecting";
  const isOffline =
    sseState === "reconnecting" || (sseState === "disconnected" && !ssePermanentError);
  const isLoopbackTarget = useMemo(
    () => /^https?:\/\/(?:127\.0\.0\.1|localhost)(?::\d+)?(?:\/|$)/i.test(baseUrl),
    [baseUrl],
  );
  const activeAgents = useMemo(() => activeAgentsOnly(data.agents), [data.agents]);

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

  const activeWorkCount = useMemo(() => countActiveWork(data.workItems), [data.workItems]);

  const companyDisplayName =
    data.overview?.company_name || data.status?.instance_id || "Sourdough";

  const appViewEntries = useMemo(() => {
    const entries: Array<{
      connectorName: string;
      viewId: string;
      title: string;
      environment: "sandbox" | "test" | "live";
      hasUnknown: boolean;
    }> = [];
    for (const conn of data.connectors) {
      const hasUnknown = data.outbox.some(
        (o) => o.connector_id === conn.connector_id && o.state === "outcome_unknown",
      );
      if (conn.views.length > 0) {
        const firstView = conn.views[0];
        entries.push({
          connectorName: conn.name,
          viewId: firstView.view_id,
          title: conn.name,
          environment: conn.environment,
          hasUnknown,
        });
      } else {
        entries.push({
          connectorName: conn.name,
          viewId: "__summary__",
          title: conn.name,
          environment: conn.environment,
          hasUnknown,
        });
      }
    }
    return entries;
  }, [data.connectors, data.outbox]);

  const resolveAppTitle = (connectorName: string, viewId: string) =>
    appViewEntries.find((e) => e.connectorName === connectorName && e.viewId === viewId)?.title ??
    connectorName;

  // Global macOS-grade keyboard shortcuts: Cmd+K, Cmd+[, Cmd+], Cmd+,, Esc, ?, G-chords
  useEffect(() => {
    const clearChord = () => {
      awaitingGChordRef.current = false;
      setGChordVisible(false);
      if (gChordTimerRef.current !== null) {
        window.clearTimeout(gChordTimerRef.current);
        gChordTimerRef.current = null;
      }
    };

    const onKeyDown = (e: KeyboardEvent) => {
      const mod = e.metaKey || e.ctrlKey;
      if (mod && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPaletteOpen((prev) => !prev);
        return;
      }
      if (mod && e.key === "[") {
        e.preventDefault();
        goBack();
        return;
      }
      if (mod && e.key === "]") {
        e.preventDefault();
        goForward();
        return;
      }
      if (mod && e.key === ",") {
        e.preventDefault();
        setWorkspace("system");
        return;
      }

      const target = e.target as HTMLElement | null;
      const isEditing =
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable);
      if (isEditing) return;

      if (e.key === "Escape" && !paletteOpen && !shortcutsOpen && !pauseDialogOpen && canGoBack) {
        e.preventDefault();
        goBack();
        return;
      }

      if (!mod && e.key === "?") {
        e.preventDefault();
        setShortcutsOpen((prev) => !prev);
        return;
      }

      if (!mod && !e.altKey) {
        const lower = e.key.toLowerCase();
        if (awaitingGChordRef.current) {
          clearChord();
          if (lower === "c") {
            e.preventDefault();
            setWorkspace("company");
          } else if (lower === "b") {
            e.preventDefault();
            setWorkspace("briefings");
          } else if (lower === "w") {
            e.preventDefault();
            setWorkspace("work");
          } else if (lower === "f") {
            e.preventDefault();
            setWorkspace("finance");
          } else if (lower === "r") {
            e.preventDefault();
            setWorkspace("repository");
          } else if (lower === "s") {
            e.preventDefault();
            setWorkspace("system");
          }
          return;
        }
        if (lower === "g" && !paletteOpen && !shortcutsOpen && !pauseDialogOpen) {
          awaitingGChordRef.current = true;
          setGChordVisible(true);
          gChordTimerRef.current = window.setTimeout(clearChord, 900);
        }
      }
    };

    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      clearChord();
    };
  }, [canGoBack, goBack, goForward, paletteOpen, pauseDialogOpen, setWorkspace, shortcutsOpen]);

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

  // Command Palette indexing Employees, Work (routes to Work Detail!), Files, Apps & Governance
  const commandItems = useMemo(() => {
    const base = [
      { id: "direct-ceo", label: "Direct CEO", hint: "Send an executive directive", icon: "send" as IconName },
      { id: "new-initiative", label: "New Initiative", hint: "Delegate a tracked company goal", icon: "plus" as IconName },
      { id: "charter", label: "Charter & Authority Matrix", hint: "Governing charter & employee boundaries", icon: "sliders" as IconName },
      { id: "connect-app", label: "Connect external app", hint: "Attach an external connector", icon: "puzzle" as IconName },
      { id: "pause-toggle", label: isPaused ? "Resume company operations" : "Pause company operations", hint: "Global safety control", icon: "sliders" as IconName },
      { id: "nav:company", label: "Company", hint: "Organization & executive command", icon: "home" as IconName },
      { id: "nav:briefings", label: "Briefings", hint: "Executive inbox, decisions & outcomes", icon: "chat" as IconName },
      { id: "nav:work", label: "Work", hint: "Initiatives, board, tree & routines", icon: "workflow" as IconName },
      { id: "nav:finance", label: "Finance", hint: "Cash, ledger & observed AI spend", icon: "chart" as IconName },
      { id: "nav:repository", label: "Repository", hint: "Company files, branches & commits", icon: "folder" as IconName },
      { id: "nav:system", label: "System", hint: "Settings, apps, policies & audit log", icon: "sliders" as IconName },
      { id: "theme", label: `Switch to ${appearance === "light" ? "dark" : "light"} mode`, hint: "Appearance", icon: (appearance === "light" ? "moon" : "sun") as IconName },
    ];
    const empItems = data.agents.map((ag) => ({
      id: `agent:${ag.agent_id}`,
      label: agentDisplayName(ag),
      hint: ag.status === "retired" ? "Retired employee" : ag.role?.trim() || "Employee desk",
      icon: "person" as IconName,
    }));
    const workCmds = data.workItems.slice(0, 14).map((w) => ({
      id: `work:${w.work_id}`,
      label: w.title,
      hint: `Work · ${w.status.replace(/_/g, " ")}`,
      icon: "workflow" as IconName,
    }));
    const fileCmds = data.repoFiles
      .filter((f) => f.kind === "file" && !f.path.endsWith("/.gitkeep") && f.path !== ".gitkeep")
      .slice(0, 14)
      .map((f) => ({
        id: `file:${f.path}`,
        label: f.path,
        hint: "Repository file",
        icon: "folder" as IconName,
      }));
    const appItems = appViewEntries.map((entry) => ({
      id: `app:${entry.connectorName}:${entry.viewId}`,
      label: entry.title,
      hint: `${entry.environment} app`,
      icon: "puzzle" as IconName,
    }));
    return [...base, ...empItems, ...workCmds, ...fileCmds, ...appItems];
  }, [appearance, isPaused, data.agents, data.workItems, data.repoFiles, appViewEntries]);

  const handleCommandSelect = (id: string) => {
    setPaletteOpen(false);
    if (id === "direct-ceo") {
      openDirectCeo();
    } else if (id === "new-initiative") {
      openWorkNew();
    } else if (id === "charter") {
      openCharterAuthority();
    } else if (id === "connect-app") {
      openConnectApp();
    } else if (id === "pause-toggle") {
      setPauseDialogOpen(true);
    } else if (id === "theme") {
      toggleAppearance();
    } else if (id.startsWith("nav:")) {
      setWorkspace(id.slice(4) as WorkspaceId);
    } else if (id.startsWith("agent:")) {
      openEmployeeDesk(id.slice(6));
    } else if (id.startsWith("work:")) {
      // Fixed: always route work items to Full-Screen Work Detail (never empty Diff)
      openWorkDetail(id.slice(5));
    } else if (id.startsWith("file:")) {
      openRepoFile(id.slice(5));
    } else if (id.startsWith("app:")) {
      const [, connectorName, viewId] = id.split(":");
      if (connectorName && viewId) openAppView(connectorName, viewId);
    }
  };

  const liveDotState = isPaused
    ? "danger"
    : sseState === "live"
      ? "live"
      : isReconnecting
        ? "warning"
        : "muted";
  const liveLabel = isPaused
    ? "Paused"
    : sseState === "live"
      ? "Live"
      : isReconnecting
        ? "Reconnecting"
        : "Offline";

  const isFullscreen = isFullscreenRoute(activeRoute);

  const defaultRouteMeta = useMemo(() => {
    if (topbarMeta !== undefined) return topbarMeta;
    if (isFullscreen) return null;
    switch (activeRoute.kind) {
      case "company": {
        return `${activeAgents.length} employee${activeAgents.length === 1 ? "" : "s"}`;
      }
      case "briefings":
        return decisionCount > 0 ? `${decisionCount} awaiting decision` : "All clear";
      case "work": {
        const initCount = data.workItems.filter((w) => w.kind === "initiative").length;
        return `${initCount} initiative${initCount === 1 ? "" : "s"} · ${activeWorkCount} open`;
      }
      case "finance": {
        const balanced = data.trialBalance ? (data.trialBalance.balanced ? "Balanced" : "Unbalanced") : "Ledger";
        return `${balanced} · ${data.accounts.length} account${data.accounts.length === 1 ? "" : "s"}`;
      }
      case "repository": {
        const visibleFiles = data.repoFiles.filter(
          (f) => f.kind === "file" && !f.path.endsWith("/.gitkeep") && f.path !== ".gitkeep",
        ).length;
        return `main · ${visibleFiles} file${visibleFiles === 1 ? "" : "s"}`;
      }
      case "system":
        return data.status?.instance_id ?? "Configuration";
      default:
        return null;
    }
  }, [
    activeAgents.length,
    activeRoute.kind,
    activeWorkCount,
    data.accounts.length,
    data.overview?.next_scheduled_wake_ns,
    data.repoFiles,
    data.status?.instance_id,
    data.trialBalance,
    data.workItems,
    decisionCount,
    isFullscreen,
    topbarMeta,
  ]);

  const activeTitle = labelForRoute(activeRoute, {
    agents: data.agents,
    workItems: data.workItems,
    appTitle: resolveAppTitle,
  });

  const parentBreadcrumbLabel = useMemo(() => {
    if (routeStack.length < 2) return VIEW_LABELS[workspace];
    const parent = routeStack[routeStack.length - 2];
    return labelForRoute(parent, {
      agents: data.agents,
      workItems: data.workItems,
      appTitle: resolveAppTitle,
    });
  }, [data.agents, data.workItems, routeStack, workspace]);

  const primaryNav: Array<{ id: WorkspaceId; label: string; icon: IconName; count?: number }> = [
    { id: "company", label: "Company", icon: "home" },
    { id: "briefings", label: "Briefings", icon: "chat", count: decisionCount || undefined },
    { id: "work", label: "Work", icon: "workflow", count: activeWorkCount || undefined },
  ];

  const recordNav: Array<{ id: WorkspaceId; label: string; icon: IconName }> = [
    { id: "finance", label: "Finance", icon: "chart" },
    { id: "repository", label: "Repository", icon: "folder" },
    { id: "system", label: "System", icon: "sliders" },
  ];

  const companySwitcherPopover = (
    <Popover
      label="Switch company"
      side="bottom"
      align="start"
      open={companySwitcherOpen}
      onOpenChange={setCompanySwitcherOpen}
      trigger={
        <Button size="compact" emphasis="quiet">
          <span className="sd-brand-row">
            <ProjectMark project="sourdough" size={20} label="" />
            <Text className="sd-brand-name">{companyDisplayName}</Text>
            <span className="sd-chevron-hint" aria-hidden="true">
              ▾
            </span>
          </span>
        </Button>
      }
    >
      <div className="sd-popover-body">
        <Stack gap={12}>
          <Text variant="cap">Connected Companies</Text>
          <Stack gap={4}>
            {savedCompanies.map((entry) => (
              <Button
                key={entry.baseUrl}
                size="compact"
                emphasis={entry.baseUrl === baseUrl ? "soft" : "quiet"}
                onClick={() => {
                  setCompanySwitcherOpen(false);
                  void switchCompany(entry.baseUrl);
                }}
              >
                <span className="sd-switcher-item">
                  <span>{entry.label}</span>
                  {entry.baseUrl === baseUrl && (
                    <Badge tone="brand" dot={false}>
                      Active
                    </Badge>
                  )}
                </span>
              </Button>
            ))}
          </Stack>
          <Divider />
          <Button
            size="compact"
            emphasis="quiet"
            onClick={() => {
              setCompanySwitcherOpen(false);
              disconnect();
            }}
          >
            + Connect another server
          </Button>
        </Stack>
      </div>
    </Popover>
  );

  const navigation = (
    <>
      <div className="sd-rail-head">
        {!isDesktop && companySwitcherPopover}
        <button
          type="button"
          className="sd-kbd-pill"
          aria-label="Open command palette"
          onClick={() => setPaletteOpen(true)}
        >
          <Icon name="search" />
          <span>⌘K</span>
        </button>
      </div>

      {isDesktop && <div className="sd-rail-company-band">{companySwitcherPopover}</div>}

      <div className="sd-rail-body">
        <SidebarContent label="Workspace navigation">
          <SidebarGroup label="Company">
            {primaryNav.map((item) => (
              <SidebarItem
                key={item.id}
                label={item.label}
                icon={<Icon name={item.icon} />}
                active={workspace === item.id}
                badge={
                  item.count ? (
                    <span className="sd-nav-count sd-tabular" aria-label={`${item.count} pending`}>
                      {item.count}
                    </span>
                  ) : undefined
                }
                onSelect={() => setWorkspace(item.id)}
              />
            ))}
          </SidebarGroup>

          <SidebarGroup label="Apps">
            {appViewEntries.map((entry) => {
              const isCurrent =
                activeRoute.kind === "app_view" &&
                activeAppView?.connectorName === entry.connectorName;
              return (
                <SidebarItem
                  key={`${entry.connectorName}:${entry.viewId}`}
                  label={entry.title}
                  icon={<Icon name="puzzle" />}
                  active={isCurrent}
                  badge={
                    entry.hasUnknown ? (
                      <span
                        className="sd-env-dot"
                        data-env="test"
                        aria-label="Needs status reconciliation"
                        title="Unresolved external action needs reconciliation"
                      />
                    ) : entry.environment !== "sandbox" ? (
                      <span
                        className="sd-env-dot"
                        data-env={entry.environment}
                        aria-label={entry.environment}
                        title={`Environment: ${entry.environment}`}
                      />
                    ) : undefined
                  }
                  onSelect={() => openAppView(entry.connectorName, entry.viewId)}
                />
              );
            })}
            <SidebarItem
              label="Connect app"
              icon={<Icon name="plus" />}
              active={activeRoute.kind === "app_connect"}
              onSelect={openConnectApp}
            />
          </SidebarGroup>

          <SidebarGroup label="Records">
            {recordNav.map((item) => (
              <SidebarItem
                key={item.id}
                label={item.label}
                icon={<Icon name={item.icon} />}
                active={workspace === item.id}
                onSelect={() => setWorkspace(item.id)}
              />
            ))}
          </SidebarGroup>
        </SidebarContent>
      </div>

      <div className="sd-rail-foot">
        <Popover
          label="Connection and system menu"
          side="top"
          align="start"
          open={statusPopoverOpen}
          onOpenChange={setStatusPopoverOpen}
          trigger={
            <Button size="compact" emphasis="quiet">
              <span className="sd-live-trigger">
                <span className="sd-live-dot" data-state={liveDotState} aria-hidden="true" />
                <span>{liveLabel}</span>
                <span className="sd-chevron-hint" aria-hidden="true">
                  ▾
                </span>
              </span>
            </Button>
          }
        >
          <div className="sd-popover-body">
            <Stack gap={12}>
              <Stack gap={2}>
                <Text className="sd-label">{companyDisplayName}</Text>
                <Text variant="help" className="sd-tabular">
                  {baseUrl} · Synced {formatRelativeMs(lastSyncedAt)}
                </Text>
              </Stack>
              <Divider />
              <Stack gap={4}>
                <Button
                  size="compact"
                  emphasis="quiet"
                  onClick={() => {
                    setStatusPopoverOpen(false);
                    openCharterAuthority();
                  }}
                >
                  Charter &amp; authority boundaries
                </Button>
                <Button
                  size="compact"
                  emphasis="quiet"
                  onClick={() => {
                    setStatusPopoverOpen(false);
                    setWorkspace("system");
                  }}
                >
                  System settings &amp; audit (⌘,)
                </Button>
                <Button
                  size="compact"
                  emphasis="quiet"
                  onClick={() => {
                    setStatusPopoverOpen(false);
                    void refreshAll();
                  }}
                >
                  Sync now
                </Button>
                <Button
                  size="compact"
                  emphasis="quiet"
                  onClick={() => {
                    setStatusPopoverOpen(false);
                    setShortcutsOpen(true);
                  }}
                >
                  Keyboard shortcuts (?)
                </Button>
                <Button
                  size="compact"
                  emphasis="quiet"
                  tone="danger"
                  onClick={() => {
                    setStatusPopoverOpen(false);
                    disconnect();
                  }}
                >
                  Switch server
                </Button>
              </Stack>
            </Stack>
          </div>
        </Popover>

        <Inline gap={4} align="center" wrap={false}>
          <Button
            size="compact"
            emphasis={isPaused ? "filled" : "quiet"}
            tone={isPaused ? "brand" : "danger"}
            disabled={isOffline}
            onClick={() => setPauseDialogOpen(true)}
          >
            {isPaused ? "Resume" : "Pause"}
          </Button>
          <IconButton
            icon={appearance === "light" ? "moon" : "sun"}
            size="compact"
            emphasis="quiet"
            label={`Switch to ${appearance === "light" ? "dark" : "light"} mode`}
            onClick={toggleAppearance}
          />
        </Inline>
      </div>
    </>
  );

  return (
    <div className="sd-root" data-desktop={isDesktop ? "true" : "false"}>
      <SidebarLayout
        label="Sourdough navigation"
        width="15.5rem"
        compactAt={860}
        variant="flat"
        collapse="hide"
        navigation={navigation}
      >
        <div className="sd-main-column">
          <header className="sd-topbar">
            <div className="sd-topbar-left">
              <span className="sd-sidebar-trigger-slot">
                <SidebarTrigger label="Toggle sidebar" />
              </span>

              {isFullscreen ? (
                <nav className="sd-breadcrumb-nav" aria-label="Breadcrumb">
                  <button
                    type="button"
                    className="sd-back-btn"
                    onClick={goBack}
                    aria-label="Go back"
                  >
                    <Icon name="back" />
                    <span>Back</span>
                  </button>
                  <ol className="sd-breadcrumb-list">
                    <li>
                      <button
                        type="button"
                        className="sd-breadcrumb-parent"
                        onClick={goBack}
                      >
                        {parentBreadcrumbLabel}
                      </button>
                    </li>
                    <li aria-hidden="true" className="sd-breadcrumb-sep">
                      /
                    </li>
                    <li aria-current="page" className="sd-breadcrumb-current">
                      {activeTitle}
                    </li>
                  </ol>
                </nav>
              ) : (
                <div className="sd-topbar-heading-group">
                  <span className="sd-topbar-title">{activeTitle}</span>
                  {defaultRouteMeta && (
                    <span className="sd-topbar-meta sd-tabular">{defaultRouteMeta}</span>
                  )}
                </div>
              )}
            </div>

            {!isFullscreen && <LivePulseIsland />}

            <div className="sd-topbar-right">{topbarAction}</div>
          </header>

          {(isPaused ||
            isReconnecting ||
            isOffline ||
            Boolean(syncError) ||
            Boolean(ssePermanentError)) && (
            <div className="sd-banner-slot">
              <Stack gap={8}>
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
                    All autonomous employees and scheduled routines are safely halted until you
                    resume. Board read-only visibility stays active.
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
                      <Button
                        size="compact"
                        emphasis="quiet"
                        onClick={() => void refreshAll()}
                      >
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
                      <Button
                        size="compact"
                        emphasis="quiet"
                        onClick={() => void refreshAll()}
                      >
                        Refresh now
                      </Button>
                    }
                  >
                    {ssePermanentError}
                  </Notice>
                )}
              </Stack>
            </div>
          )}

          <main className="sd-stage" data-fill={fillHeight ? "true" : "false"}>
            <div key={JSON.stringify(activeRoute)} className="sd-route-frame">
              {children}
            </div>
          </main>
        </div>
      </SidebarLayout>

      <Dialog
        open={paletteOpen}
        onOpenChange={setPaletteOpen}
        title="Command palette"
        description="Jump to any employee, work item, repository file, app view, or governance action."
      >
        <Command
          presentation="inline"
          label="Command palette"
          items={commandItems}
          onSelect={handleCommandSelect}
        />
      </Dialog>

      <Dialog
        open={shortcutsOpen}
        onOpenChange={setShortcutsOpen}
        title="Keyboard shortcuts"
        description="Navigate Sourdough cleanly without lifting your hands."
      >
        <dl className="sd-impact-dl">
          <dt>⌘K / Ctrl+K</dt>
          <dd>Open Command Palette</dd>
          <dt>⌘[ / ⌘]</dt>
          <dd>Navigate back or forward in page history</dd>
          <dt>Esc</dt>
          <dd>Return to parent view from any full-screen page</dd>
          <dt>⌘,</dt>
          <dd>Open System Settings</dd>
          <dt>g then c / b / w / f / r / s</dt>
          <dd>Jump directly to Company, Briefings, Work, Finance, Repository, or System</dd>
          <dt>j / k / a / r</dt>
          <dd>Navigate Briefings inbox, open approval confirmation, or request changes</dd>
          <dt>?</dt>
          <dd>Toggle this shortcut reference</dd>
        </dl>
      </Dialog>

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
          <span className="sd-kbd-legend-item">
            <span className="sd-kbd-key">C</span> Company
          </span>
          <span className="sd-kbd-legend-item">
            <span className="sd-kbd-key">B</span> Briefings
          </span>
          <span className="sd-kbd-legend-item">
            <span className="sd-kbd-key">W</span> Work
          </span>
          <span className="sd-kbd-legend-item">
            <span className="sd-kbd-key">F</span> Finance
          </span>
          <span className="sd-kbd-legend-item">
            <span className="sd-kbd-key">R</span> Repo
          </span>
          <span className="sd-kbd-legend-item">
            <span className="sd-kbd-key">S</span> System
          </span>
        </div>
      )}

      {toasts.length > 0 && (
        <div className="sd-toast-host">
          <ToastStack
            items={toasts.map((t) => ({ id: t.id, message: t.message }))}
            onDismiss={dismissToast}
          />
        </div>
      )}
    </div>
  );
}
