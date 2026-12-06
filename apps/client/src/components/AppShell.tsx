import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from "react";
import {
  Badge,
  Button,
  Command,
  Dialog,
  Divider,
  Icon,
  Notice,
  Popover,
  ProjectMark,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarItem,
  SidebarLayout,
  Stack,
  Text,
  ToastStack,
  type IconName,
} from "@openboa/yogurt";
import { startDesktopWindowDrag } from "../api/desktopBridge";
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
import { LivePulseIsland } from "../ui/LivePulseIsland";
import { ConsequenceConfirmDialog } from "./ConsequenceConfirmDialog";

const SIDEBAR_STORAGE_KEY = "sourdough.sidebar.collapsed";

const VIEW_LABELS: Record<WorkspaceId, string> = {
  company: "Desk",
  flow: "Flow",
  briefings: "Briefings",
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

/** Crisp 16px 1.6px-stroke monochrome geometric navigation glyphs. */
function NavGlyph({
  kind,
}: {
  kind:
    | "sidebar"
    | "desk"
    | "flow"
    | "briefings"
    | "work"
    | "finance"
    | "repo"
    | "app"
    | "plus"
    | "system"
    | "moon"
    | "sun";
}) {
  const common = {
    width: 16,
    height: 16,
    viewBox: "0 0 16 16",
    fill: "none",
    stroke: "currentColor",
    strokeWidth: 1.5,
    strokeLinecap: "round" as const,
    strokeLinejoin: "round" as const,
    "aria-hidden": true as const,
  };

  switch (kind) {
    case "sidebar":
      return (
        <svg {...common}>
          <rect x="2" y="2.5" width="12" height="11" rx="2" />
          <line x1="6" y1="2.5" x2="6" y2="13.5" />
        </svg>
      );
    case "desk":
      return (
        <svg {...common}>
          <rect x="2.2" y="2.2" width="4.6" height="4.6" rx="1.1" />
          <rect x="9.2" y="2.2" width="4.6" height="4.6" rx="1.1" />
          <rect x="2.2" y="9.2" width="4.6" height="4.6" rx="1.1" />
          <rect x="9.2" y="9.2" width="4.6" height="4.6" rx="1.1" />
        </svg>
      );
    case "flow":
      return (
        <svg {...common}>
          <circle cx="8" cy="3.2" r="1.7" />
          <circle cx="3.4" cy="12.2" r="1.7" />
          <circle cx="12.6" cy="12.2" r="1.7" />
          <path d="M7.1 4.7 L4.3 10.6 M8.9 4.7 L11.7 10.6 M5.2 12.2 L10.8 12.2" />
        </svg>
      );
    case "briefings":
      return (
        <svg {...common}>
          <path d="M2.5 8.5 L4.1 3.5 C4.3 2.9 4.8 2.5 5.4 2.5 H10.6 C11.2 2.5 11.7 2.9 11.9 3.5 L13.5 8.5" />
          <path d="M2.5 8.5 H5.6 L6.5 10.2 H9.5 L10.4 8.5 H13.5 V12 C13.5 12.8 12.8 13.5 12 13.5 H4 C3.2 13.5 2.5 12.8 2.5 12 Z" />
        </svg>
      );
    case "work":
      return (
        <svg {...common}>
          <path d="M8 2.2 L13.6 5.4 L8 8.6 L2.4 5.4 Z" />
          <path d="M2.4 8.4 L8 11.6 L13.6 8.4" />
          <path d="M2.4 11.2 L8 14.2 L13.6 11.2" />
        </svg>
      );
    case "finance":
      return (
        <svg {...common}>
          <line x1="2.5" y1="13" x2="13.5" y2="13" />
          <line x1="4.5" y1="10" x2="4.5" y2="7.5" />
          <line x1="8" y1="10" x2="8" y2="3.5" />
          <line x1="11.5" y1="10" x2="11.5" y2="5.8" />
        </svg>
      );
    case "repo":
      return (
        <svg {...common}>
          <circle cx="4.5" cy="3.5" r="1.5" />
          <circle cx="11.5" cy="5.5" r="1.5" />
          <circle cx="4.5" cy="12.5" r="1.5" />
          <path d="M4.5 5 V11 M11.5 7 C11.5 9.6 4.5 9.2 4.5 11" />
        </svg>
      );
    case "app":
      return (
        <svg {...common}>
          <path d="M8 2.2 L13.5 8 L8 13.8 L2.5 8 Z" />
          <circle cx="8" cy="8" r="1.4" fill="currentColor" stroke="none" />
        </svg>
      );
    case "plus":
      return (
        <svg {...common}>
          <line x1="8" y1="3.5" x2="8" y2="12.5" />
          <line x1="3.5" y1="8" x2="12.5" y2="8" />
        </svg>
      );
    case "system":
      return (
        <svg {...common}>
          <line x1="2.5" y1="5" x2="13.5" y2="5" />
          <circle cx="6" cy="5" r="1.6" fill="var(--yg-canvas)" />
          <line x1="2.5" y1="11" x2="13.5" y2="11" />
          <circle cx="10.2" cy="11" r="1.6" fill="var(--yg-canvas)" />
        </svg>
      );
    case "moon":
      return (
        <svg {...common}>
          <path d="M12.6 9.8 A5.2 5.2 0 0 1 6.2 3.4 A5.2 5.2 0 1 0 12.6 9.8 Z" />
        </svg>
      );
    case "sun":
      return (
        <svg {...common}>
          <circle cx="8" cy="8" r="2.6" />
          <path d="M8 2 V3.3 M8 12.7 V14 M2 8 H3.3 M12.7 8 H14 M3.8 3.8 L4.7 4.7 M11.3 11.3 L12.2 12.2 M12.2 3.8 L11.3 4.7 M4.7 11.3 L3.8 12.2" />
        </svg>
      );
  }
}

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
      return "Desk";
    case "flow":
      return "Flow";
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

export function AppShell({
  children,
  topbarAction,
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

  const [sidebarCollapsed, setSidebarCollapsedState] = useState<boolean>(() =>
    readInitialSidebarCollapsed(),
  );
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const [companySwitcherOpen, setCompanySwitcherOpen] = useState(false);
  const [pauseDialogOpen, setPauseDialogOpen] = useState(false);
  const [gChordVisible, setGChordVisible] = useState(false);
  const [isDesktop, setIsDesktop] = useState(() => isDesktopWebView());
  const gChordTimerRef = useRef<number | null>(null);
  const awaitingGChordRef = useRef(false);

  const setSidebarCollapsed = (next: boolean) => {
    setSidebarCollapsedState(next);
    try {
      window.localStorage.setItem(SIDEBAR_STORAGE_KEY, String(next));
    } catch {
      // ignore storage errors
    }
  };

  const toggleSidebar = () => setSidebarCollapsed(!sidebarCollapsed);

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
    if (conflict) return conflict.name;
    return null;
  }, [data.agents, data.outbox, data.repoBranches, data.workItems]);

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
        entries.push({
          connectorName: conn.name,
          viewId: conn.views[0].view_id,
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

  // Global keyboard shortcuts: Cmd+K, Cmd+\, [, Cmd+[, Cmd+], Cmd+,, Esc, ?, G-chords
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
      if (mod && e.key === "\\") {
        e.preventDefault();
        setSidebarCollapsedState((prev) => {
          const next = !prev;
          try {
            window.localStorage.setItem(SIDEBAR_STORAGE_KEY, String(next));
          } catch {
            // ignore
          }
          return next;
        });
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

      if (!mod && !e.altKey && e.key === "[" && !paletteOpen && !shortcutsOpen && !pauseDialogOpen) {
        e.preventDefault();
        setSidebarCollapsedState((prev) => {
          const next = !prev;
          try {
            window.localStorage.setItem(SIDEBAR_STORAGE_KEY, String(next));
          } catch {
            // ignore
          }
          return next;
        });
        return;
      }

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
          if (lower === "c" || lower === "d") {
            e.preventDefault();
            setWorkspace("company");
          } else if (lower === "o") {
            e.preventDefault();
            setWorkspace("flow");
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

  const handleTopbarPointerDown = (e: ReactPointerEvent<HTMLElement>) => {
    if (!isDesktop || e.button !== 0) return;
    const target = e.target as HTMLElement | null;
    if (
      target?.closest(
        "button, a, input, select, textarea, [role='button'], [role='tab'], [role='menuitem'], [data-no-drag='true']",
      )
    ) {
      return;
    }
    void startDesktopWindowDrag();
  };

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

  const commandItems = useMemo(() => {
    const base = [
      { id: "toggle-sidebar", label: sidebarCollapsed ? "Expand sidebar" : "Collapse sidebar to rail", hint: "⌘\\ or [", icon: "menu" as IconName },
      { id: "direct-ceo", label: "Direct CEO", hint: "Send an executive directive", icon: "send" as IconName },
      { id: "new-initiative", label: "New Initiative", hint: "Delegate a tracked company goal", icon: "plus" as IconName },
      { id: "charter", label: "Charter & Authority Matrix", hint: "Governing charter & employee boundaries", icon: "sliders" as IconName },
      { id: "connect-app", label: "Connect external app", hint: "Attach an external connector", icon: "puzzle" as IconName },
      { id: "pause-toggle", label: isPaused ? "Resume company operations" : "Pause company operations", hint: "Global safety control", icon: "sliders" as IconName },
      { id: "nav:company", label: "Desk", hint: "Briefing & executive command home", icon: "home" as IconName },
      { id: "nav:flow", label: "Flow", hint: "Live Agent Mesh & causal work trajectory", icon: "workflow" as IconName },
      { id: "nav:briefings", label: "Briefings", hint: "Executive inbox, decisions & outcomes", icon: "chat" as IconName },
      { id: "nav:work", label: "Work", hint: "Initiatives, board, tree & routines", icon: "workflow" as IconName },
      { id: "nav:finance", label: "Finance", hint: "Cash, ledger & observed AI spend", icon: "chart" as IconName },
      { id: "nav:repository", label: "Repo", hint: "Company files, branches & commits", icon: "folder" as IconName },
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
  }, [appearance, isPaused, sidebarCollapsed, data.agents, data.workItems, data.repoFiles, appViewEntries]);

  const handleCommandSelect = (id: string) => {
    setPaletteOpen(false);
    if (id === "toggle-sidebar") {
      toggleSidebar();
    } else if (id === "direct-ceo") {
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
      openWorkDetail(id.slice(5));
    } else if (id.startsWith("file:")) {
      openRepoFile(id.slice(5));
    } else if (id.startsWith("app:")) {
      const [, connectorName, viewId] = id.split(":");
      if (connectorName && viewId) openAppView(connectorName, viewId);
    }
  };

  const isFullscreen = isFullscreenRoute(activeRoute);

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

  const primaryItems: Array<{
    id: WorkspaceId;
    label: string;
    glyph: "desk" | "flow" | "briefings" | "work" | "finance" | "repo";
    count?: number;
  }> = [
    { id: "company", label: "Desk", glyph: "desk" },
    { id: "flow", label: "Flow", glyph: "flow" },
    { id: "briefings", label: "Briefings", glyph: "briefings", count: decisionCount || undefined },
    { id: "work", label: "Work", glyph: "work", count: activeWorkCount || undefined },
    { id: "finance", label: "Finance", glyph: "finance" },
    { id: "repository", label: "Repo", glyph: "repo" },
  ];

  const banners = (isPaused ||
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
          {primaryItems.map((item) => (
            <SidebarItem
              key={item.id}
              label={item.label}
              icon={<NavGlyph kind={item.glyph} />}
              active={workspace === item.id}
              badge={
                item.id === "briefings" && item.count !== undefined ? (
                  <span className="sd-nav-signal-badge" aria-label={`${item.count} pending sign-off`}>
                    <span className="sd-signal-pip" aria-hidden="true" />
                    {!sidebarCollapsed && <span className="sd-tabular">{item.count}</span>}
                  </span>
                ) : item.count !== undefined ? (
                  <span className="sd-nav-count sd-tabular" aria-label={`${item.count} pending`}>
                    {item.count}
                  </span>
                ) : undefined
              }
              onSelect={() => setWorkspace(item.id)}
            />
          ))}
        </SidebarGroup>

        {(appViewEntries.length > 0 || !sidebarCollapsed) && (
          <SidebarGroup label="Apps">
            {appViewEntries.map((entry) => {
              const isCurrent =
                activeRoute.kind === "app_view" &&
                activeAppView?.connectorName === entry.connectorName;
              return (
                <SidebarItem
                  key={`${entry.connectorName}:${entry.viewId}`}
                  label={entry.title}
                  icon={<NavGlyph kind="app" />}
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
            {!sidebarCollapsed && (
              <SidebarItem
                label="Connect app"
                icon={<NavGlyph kind="plus" />}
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
              icon={<NavGlyph kind="system" />}
              active={workspace === "system"}
              onSelect={() => setWorkspace("system")}
            />
            <SidebarItem
              label={`Switch to ${appearance === "light" ? "dark" : "light"} mode`}
              icon={<NavGlyph kind={appearance === "light" ? "moon" : "sun"} />}
              onSelect={toggleAppearance}
            />
          </>
        }
      >
        <div className="sd-sidebar-footer-stack">
          <SidebarItem
            label="System"
            icon={<NavGlyph kind="system" />}
            active={workspace === "system"}
            onSelect={() => setWorkspace("system")}
          />
          <SidebarItem
            label={appearance === "light" ? "Dark mode" : "Light mode"}
            icon={<NavGlyph kind={appearance === "light" ? "moon" : "sun"} />}
            onSelect={toggleAppearance}
          />
        </div>
      </SidebarFooter>
    </>
  );

  return (
    <div className="sd-root" data-desktop={isDesktop ? "true" : "false"}>
      <div className="sd-shell">
        <header className="sd-topbar" onPointerDown={handleTopbarPointerDown}>
          <div className="sd-topbar-left">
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
              <>
                <button
                  type="button"
                  className="sd-rail-toggle"
                  aria-label={sidebarCollapsed ? "Expand sidebar" : "Collapse sidebar"}
                  aria-expanded={!sidebarCollapsed}
                  title={sidebarCollapsed ? "Expand sidebar (⌘\\)" : "Collapse sidebar (⌘\\)"}
                  onClick={toggleSidebar}
                >
                  <NavGlyph kind="sidebar" />
                </button>

                <Popover
                  label="Sourdough workspace"
                  side="bottom"
                  align="start"
                  open={companySwitcherOpen}
                  onOpenChange={setCompanySwitcherOpen}
                  trigger={
                    <button type="button" className="sd-brand-trigger" aria-label="Sourdough">
                      <ProjectMark project="sourdough" size={18} label="" />
                      <span className="sd-brand-name">Sourdough</span>
                    </button>
                  }
                >
                  <div className="sd-popover-body">
                    <Stack gap={12}>
                      <Text variant="cap">
                        {companyDisplayName !== "Sourdough" ? companyDisplayName : "Workspace"}
                      </Text>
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
                      <Stack gap={4}>
                        <Button
                          size="compact"
                          emphasis="quiet"
                          onClick={() => {
                            setCompanySwitcherOpen(false);
                            openCharterAuthority();
                          }}
                        >
                          Charter &amp; authority boundaries
                        </Button>
                        <Button
                          size="compact"
                          emphasis="quiet"
                          onClick={() => {
                            setCompanySwitcherOpen(false);
                            setShortcutsOpen(true);
                          }}
                        >
                          Keyboard shortcuts (?)
                        </Button>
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
                    </Stack>
                  </div>
                </Popover>
              </>
            )}
          </div>

          <div className="sd-topbar-spacer" aria-hidden="true" />

          <div className="sd-topbar-right">
            {!isFullscreen && decisionCount > 0 && workspace !== "briefings" && (
              <button
                type="button"
                className="sd-board-signoff-pill"
                aria-label={`Board sign-off: ${topBoardDecisionLabel ?? `${decisionCount} pending`}`}
                onClick={() => setWorkspace("briefings")}
              >
                <span className="sd-signal-pip" aria-hidden="true" />
                <span className="sd-board-signoff-text">
                  {decisionCount === 1 && topBoardDecisionLabel
                    ? topBoardDecisionLabel
                    : `${decisionCount} Board sign-offs`}
                </span>
                <span className="sd-board-signoff-arrow" aria-hidden="true">↗</span>
              </button>
            )}
            {topbarAction}
            {!isFullscreen && <LivePulseIsland />}
            <button
              type="button"
              className="sd-top-util"
              data-danger={!isPaused ? "true" : "false"}
              data-active={isPaused ? "true" : "false"}
              disabled={isOffline}
              onClick={() => setPauseDialogOpen(true)}
            >
              {isPaused ? "Resume" : "Pause"}
            </button>
            <button
              type="button"
              className="sd-kbd-pill"
              aria-label="Open command palette"
              onClick={() => setPaletteOpen(true)}
            >
              <span>⌘K</span>
            </button>
          </div>
        </header>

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
          <dt>⌘\ or [</dt>
          <dd>Toggle sidebar between 1-line icon rail and expanded navigation</dd>
          <dt>⌘K / Ctrl+K</dt>
          <dd>Open Command Palette</dd>
          <dt>⌘[ / ⌘]</dt>
          <dd>Navigate back or forward in page history</dd>
          <dt>Esc</dt>
          <dd>Return to parent view from any full-screen page</dd>
          <dt>⌘,</dt>
          <dd>Open System Settings</dd>
          <dt>g then d / o / b / w / f / r / s</dt>
          <dd>Jump directly to Desk, Flow, Briefings, Work, Finance, Repo, or System</dd>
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
          <span className="sd-muted-small">
            d Desk · o Flow · b Briefings · w Work · f Finance · r Repo · s System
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
