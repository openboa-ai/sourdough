import { createToaster } from "@openboa/yogurt";
import {
  createContext,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { loadAppearance, saveAppearance } from "../api/connection";
import { syncDesktopAppearance } from "../api/desktopBridge";
import type {
  ActiveAppView,
  AppearanceMode,
  AppsTabId,
  CompanyTabId,
  DirectCeoPrefill,
  EmployeeDeskTab,
  FleetLayoutMode,
  FullscreenInspector,
  LegacyWorkspaceId,
  RepoTabMode,
  Route,
  SystemSectionId,
  WorkspaceId,
  WorkViewMode,
} from "../api/types";

export type { DirectCeoPrefill };

export interface ToastNotice {
  id: string;
  message: string;
}

export function routeToParentWorkspace(route: Route, stack: readonly Route[]): WorkspaceId {
  switch (route.kind) {
    case "company":
    case "employee":
    case "direct_ceo":
    case "charter":
      return "company";
    case "decisions":
      return "decisions";
    case "missions":
    case "work_detail":
    case "work_new":
      return "missions";
    case "apps":
    case "app_view":
    case "company_widget":
    case "app_connect":
    case "app_settings":
      return "apps";
    case "finance":
      return "finance";
    case "repo":
      return "repo";
    case "system":
      return "system";
    case "diff_review":
    case "shift_trace": {
      for (let i = stack.length - 2; i >= 0; i -= 1) {
        const ancestor = stack[i];
        if (ancestor.kind !== "diff_review" && ancestor.kind !== "shift_trace") {
          return routeToParentWorkspace(ancestor, stack.slice(0, i + 1));
        }
      }
      return "company";
    }
  }
}

export function isFullscreenRoute(route: Route): boolean {
  return (
    route.kind === "work_detail" ||
    route.kind === "work_new" ||
    route.kind === "employee" ||
    route.kind === "direct_ceo" ||
    route.kind === "diff_review" ||
    route.kind === "shift_trace" ||
    route.kind === "charter" ||
    route.kind === "app_connect" ||
    route.kind === "app_settings"
  );
}

/**
 * Stable React key for route-frame transitions: changes across distinct pages/entities,
 * but stays stable across intra-workspace tab/view/filter switches so focus and state stay intact.
 */
export function routeFrameKey(route: Route): string {
  switch (route.kind) {
    case "work_detail":
    case "diff_review":
      return `${route.kind}:${route.workId}`;
    case "work_new":
      return `work_new:${route.parentId ?? ""}`;
    case "employee":
      return `employee:${route.agentId}`;
    case "shift_trace":
      return `shift_trace:${route.shiftId}`;
    case "charter":
      return `charter:${route.agentId ?? ""}`;
    case "app_view":
      return `app_view:${route.connectorName}:${route.viewId}`;
    case "company_widget":
      return `company_widget:${route.widgetPath}`;
    case "app_settings":
      return `app_settings:${route.connectorName}`;
    default:
      return route.kind;
  }
}

function parseWorkView(raw: string | null): WorkViewMode | undefined {
  if (raw === "list" || raw === "board" || raw === "dag" || raw === "routines") return raw;
  if (raw === "flow") return "dag";
  if (raw === "tree") return "list";
  return undefined;
}

function parseCompanyTab(raw: string | null): CompanyTabId | undefined {
  if (raw === "desks" || raw === "effectiveness" || raw === "readiness") return raw;
  return undefined;
}

function parseAppsTab(raw: string | null): AppsTabId | undefined {
  if (raw === "views" || raw === "connectors" || raw === "outbox") return raw;
  return undefined;
}

function parseRepoMode(raw: string | null): RepoTabMode | undefined {
  if (raw === "files" || raw === "branches" || raw === "history") return raw;
  return undefined;
}

function parseSystemSection(raw: string | null): SystemSectionId | undefined {
  if (raw === "settings" || raw === "policies" || raw === "audit" || raw === "backup") return raw;
  return undefined;
}

export function normalizeWorkspaceRoute(ws: LegacyWorkspaceId): Route {
  switch (ws) {
    case "briefings":
    case "decisions":
      return { kind: "decisions" };
    case "work":
    case "missions":
      return { kind: "missions" };
    case "flow":
      return { kind: "missions", view: "dag" };
    case "app":
    case "apps":
      return { kind: "apps" };
    case "repository":
    case "repo":
      return { kind: "repo" };
    case "finance":
      return { kind: "finance" };
    case "system":
      return { kind: "system" };
    case "company":
      return { kind: "company" };
  }
}

export function resolveInitialRouteStack(search: string): Route[] {
  const params = new URLSearchParams(search);
  const ws = params.get("ws");
  const modeParam = params.get("mode") as FleetLayoutMode | null;
  const rawSection = params.get("section");

  let root: Route;
  if (ws === "flow") {
    // Legacy ?ws=flow redirects deterministically to Missions DAG view.
    root = { kind: "missions", view: "dag" };
  } else if (ws === "work" || ws === "missions") {
    root = { kind: "missions", view: parseWorkView(params.get("view")) };
  } else if (ws === "briefings" || ws === "decisions") {
    root = {
      kind: "decisions",
      mode: params.get("mode") === "updates" ? "updates" : undefined,
    };
  } else if (ws === "app" || ws === "apps") {
    root = { kind: "apps", tab: parseAppsTab(params.get("tab")) };
  } else if (ws === "system" && rawSection === "apps") {
    // Legacy ?ws=system&section=apps redirects deterministically to promoted Apps workspace.
    root = {
      kind: "apps",
      tab: params.get("tab") === "outbox" ? "outbox" : "connectors",
    };
  } else if (ws === "system") {
    root = {
      kind: "system",
      section: parseSystemSection(rawSection),
    };
  } else if (ws === "finance") {
    root = { kind: "finance" };
  } else if (ws === "repo" || ws === "repository") {
    root = {
      kind: "repo",
      path: params.get("path") ?? undefined,
      mode: parseRepoMode(params.get("mode")),
      filter: params.get("filter") ?? undefined,
    };
  } else {
    root = {
      kind: "company",
      tab: parseCompanyTab(params.get("tab")),
      mode: modeParam === "floor" || modeParam === "grid" ? modeParam : undefined,
    };
  }

  const diffWorkId = params.get("diff");
  if (diffWorkId) return [root, { kind: "diff_review", workId: diffWorkId }];
  const workId = params.get("work");
  if (workId) return [{ kind: "missions" }, { kind: "work_detail", workId }];
  const empId = params.get("employee");
  if (empId) {
    return [
      { kind: "company" },
      {
        kind: "employee",
        agentId: empId,
        tab: (params.get("tab") as EmployeeDeskTab | null) ?? undefined,
      },
    ];
  }
  if (params.get("route") === "direct_ceo") return [root, { kind: "direct_ceo" }];
  if (params.get("route") === "work_new") return [{ kind: "missions" }, { kind: "work_new" }];
  if (params.get("route") === "app_connect") return [{ kind: "apps" }, { kind: "app_connect" }];
  if (params.get("route") === "charter") return [root, { kind: "charter" }];
  const widgetPath = params.get("widget");
  if (widgetPath) {
    return [
      { kind: "apps", tab: "views" },
      { kind: "company_widget", widgetPath },
    ];
  }
  const appConnector = params.get("app");
  if (appConnector) {
    return [
      { kind: "apps", tab: "connectors" },
      {
        kind: "app_view",
        connectorName: appConnector,
        viewId: params.get("view") ?? "__summary__",
      },
    ];
  }
  return [root];
}

function initialRouteStack(): Route[] {
  if (typeof window === "undefined") return [{ kind: "company" }];
  return resolveInitialRouteStack(window.location.search);
}

function initialAppearance(): AppearanceMode {
  if (typeof window !== "undefined") {
    const param = new URLSearchParams(window.location.search).get("theme");
    if (param === "light" || param === "dark") return param;
  }
  return loadAppearance();
}

interface UiStateContextValue {
  appearance: AppearanceMode;
  routeStack: Route[];
  activeRoute: Route;
  canGoBack: boolean;
  canGoForward: boolean;
  workspace: WorkspaceId;
  activeAppView: ActiveAppView | null;
  fullscreenInspector: FullscreenInspector | null;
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
  toggleAppearance: () => void;
  pushToast: (message: string) => void;
  dismissToast: (id: string) => void;
  resetTransientUi: (resetWorkspace?: boolean) => void;
}

const UiStateContext = createContext<UiStateContextValue | null>(null);

export function UiStateProvider({ children }: { children: ReactNode }) {
  const [appearance, setAppearance] = useState<AppearanceMode>(() => initialAppearance());
  const [navHistory, setNavHistory] = useState<{ stack: Route[]; forward: Route[] }>(() => ({
    stack: initialRouteStack(),
    forward: [],
  }));
  const routeStack = navHistory.stack;
  const forwardStack = navHistory.forward;
  const [toaster] = useState(() => createToaster<unknown>());
  const [toasts, setToasts] = useState<ToastNotice[]>([]);
  const [inspectedRepoPath, setInspectedRepoPath] = useState<string | null>(null);

  const toastTimersRef = useRef<Map<string, number>>(new Map());
  const triggerStackRef = useRef<Array<HTMLElement | null>>([]);
  const navStackRef = useRef(routeStack);
  navStackRef.current = routeStack;

  useEffect(() => {
    void syncDesktopAppearance(appearance);
  }, [appearance]);

  useEffect(() => {
    const timers = toastTimersRef.current;
    return () => {
      toaster.dismiss();
      for (const timerId of timers.values()) {
        window.clearTimeout(timerId);
      }
      timers.clear();
    };
  }, [toaster]);

  const activeRoute = routeStack[routeStack.length - 1] ?? { kind: "company" };
  const workspace = useMemo(
    () => routeToParentWorkspace(activeRoute, routeStack),
    [activeRoute, routeStack],
  );

  const activeAppView = useMemo<ActiveAppView | null>(
    () =>
      activeRoute.kind === "app_view"
        ? { connectorName: activeRoute.connectorName, viewId: activeRoute.viewId }
        : null,
    [activeRoute],
  );

  const fullscreenInspector = useMemo<FullscreenInspector | null>(() => {
    if (activeRoute.kind === "diff_review") {
      return { kind: "diff", workId: activeRoute.workId };
    }
    if (activeRoute.kind === "shift_trace") {
      return { kind: "trace", shiftId: activeRoute.shiftId, agentId: activeRoute.agentId };
    }
    if (activeRoute.kind === "charter") {
      return { kind: "authority", agentId: activeRoute.agentId };
    }
    return null;
  }, [activeRoute]);

  const directCeoPrefill = activeRoute.kind === "direct_ceo" ? (activeRoute.prefill ?? null) : null;
  const inspectedAgentId = activeRoute.kind === "employee" ? activeRoute.agentId : null;

  const pushRoute = useCallback((route: Route) => {
    const currentTop = navStackRef.current[navStackRef.current.length - 1];
    const isSameTop = currentTop != null && JSON.stringify(currentTop) === JSON.stringify(route);
    if (!isSameTop) {
      const activeEl =
        typeof document !== "undefined" && document.activeElement instanceof HTMLElement
          ? document.activeElement
          : null;
      triggerStackRef.current.push(activeEl);
    }
    setNavHistory((prev) => {
      const top = prev.stack[prev.stack.length - 1];
      if (top && JSON.stringify(top) === JSON.stringify(route)) {
        return prev.forward.length === 0 ? prev : { stack: prev.stack, forward: [] };
      }
      return { stack: [...prev.stack, route], forward: [] };
    });
  }, []);

  const replaceRoute = useCallback((route: Route) => {
    setNavHistory((prev) => ({
      stack: prev.stack.length <= 1 ? [route] : [...prev.stack.slice(0, -1), route],
      forward: [],
    }));
  }, []);

  const goBack = useCallback(() => {
    if (navStackRef.current.length <= 1) return;
    const trigger = triggerStackRef.current.pop();
    setNavHistory((prev) => {
      if (prev.stack.length <= 1) return prev;
      const popped = prev.stack[prev.stack.length - 1];
      return {
        stack: prev.stack.slice(0, -1),
        forward: [popped, ...prev.forward],
      };
    });
    if (trigger?.isConnected) {
      window.requestAnimationFrame(() => {
        trigger.focus();
      });
    }
  }, []);

  const goForward = useCallback(() => {
    setNavHistory((prev) => {
      if (prev.forward.length === 0) return prev;
      const [next, ...rest] = prev.forward;
      return {
        stack: [...prev.stack, next],
        forward: rest,
      };
    });
  }, []);

  const resetTransientUi = useCallback((resetWorkspace = false) => {
    triggerStackRef.current = [];
    setInspectedRepoPath(null);
    setNavHistory((prev) => ({
      stack: resetWorkspace ? [{ kind: "company" }] : [prev.stack[0] ?? { kind: "company" }],
      forward: [],
    }));
  }, []);

  const setWorkspace = useCallback((ws: LegacyWorkspaceId) => {
    triggerStackRef.current = [];
    setNavHistory({
      stack: [normalizeWorkspaceRoute(ws)],
      forward: [],
    });
  }, []);

  const openCompanyTab = useCallback((tab: CompanyTabId) => {
    triggerStackRef.current = [];
    setNavHistory({
      stack: [{ kind: "company", tab }],
      forward: [],
    });
  }, []);

  const openAppsTab = useCallback((tab: AppsTabId) => {
    triggerStackRef.current = [];
    setNavHistory({
      stack: [{ kind: "apps", tab }],
      forward: [],
    });
  }, []);

  const openAppView = useCallback((connectorName: string, viewId: string) => {
    triggerStackRef.current = [];
    setNavHistory({
      stack: [
        { kind: "apps", tab: "connectors" },
        { kind: "app_view", connectorName, viewId },
      ],
      forward: [],
    });
  }, []);

  const openCompanyWidget = useCallback((widgetPath: string) => {
    triggerStackRef.current = [];
    setNavHistory({
      stack: [
        { kind: "apps", tab: "views" },
        { kind: "company_widget", widgetPath },
      ],
      forward: [],
    });
  }, []);

  const openDirectCeo = useCallback(
    (prefill?: DirectCeoPrefill) => {
      pushRoute({ kind: "direct_ceo", prefill });
    },
    [pushRoute],
  );

  const openConnectApp = useCallback(() => {
    pushRoute({ kind: "app_connect" });
  }, [pushRoute]);

  const openAppSettings = useCallback(
    (connectorName: string) => {
      pushRoute({ kind: "app_settings", connectorName });
    },
    [pushRoute],
  );

  const openEmployeeDesk = useCallback(
    (agentId: string, tab?: EmployeeDeskTab) => {
      pushRoute({ kind: "employee", agentId, tab });
    },
    [pushRoute],
  );

  const openWorkDetail = useCallback(
    (workId: string) => {
      pushRoute({ kind: "work_detail", workId });
    },
    [pushRoute],
  );

  const openWorkNew = useCallback(
    (parentId?: string) => {
      pushRoute({ kind: "work_new", parentId });
    },
    [pushRoute],
  );

  const openDiffReview = useCallback(
    (workId: string) => {
      pushRoute({ kind: "diff_review", workId });
    },
    [pushRoute],
  );

  const openShiftTrace = useCallback(
    (shiftId: string, agentId?: string) => {
      pushRoute({ kind: "shift_trace", shiftId, agentId });
    },
    [pushRoute],
  );

  const openCharterAuthority = useCallback(
    (agentId?: string) => {
      pushRoute({ kind: "charter", agentId });
    },
    [pushRoute],
  );

  const closeFullscreenInspector = useCallback(() => {
    goBack();
  }, [goBack]);

  const openRepoFile = useCallback((path: string, mode?: RepoTabMode) => {
    triggerStackRef.current = [];
    setInspectedRepoPath(path);
    setNavHistory({
      stack: [{ kind: "repo", path, mode: mode ?? "files" }],
      forward: [],
    });
  }, []);

  const openRepoFilter = useCallback((filter: string) => {
    triggerStackRef.current = [];
    setNavHistory({
      stack: [{ kind: "repo", mode: "files", filter }],
      forward: [],
    });
  }, []);

  const openSystemSection = useCallback((section: SystemSectionId | "apps") => {
    triggerStackRef.current = [];
    if (section === "apps") {
      setNavHistory({
        stack: [{ kind: "apps", tab: "connectors" }],
        forward: [],
      });
      return;
    }
    setNavHistory({
      stack: [{ kind: "system", section }],
      forward: [],
    });
  }, []);

  const clearInspectedRepoPath = useCallback(() => {
    setInspectedRepoPath(null);
  }, []);

  const dismissToast = useCallback(
    (id: string) => {
      const existing = toastTimersRef.current.get(id);
      if (existing !== undefined) {
        window.clearTimeout(existing);
        toastTimersRef.current.delete(id);
      }
      toaster.dismiss(id);
      setToasts((prev) => prev.filter((item) => item.id !== id));
    },
    [toaster],
  );

  const pushToast = useCallback(
    (message: string) => {
      const id = toaster(message, { duration: 4500 });
      setToasts((prev) => [...prev.slice(-3), { id, message }]);
      const timerId = window.setTimeout(() => {
        toastTimersRef.current.delete(id);
        setToasts((prev) => prev.filter((item) => item.id !== id));
      }, 4500);
      toastTimersRef.current.set(id, timerId);
    },
    [toaster],
  );

  const toggleAppearance = useCallback(() => {
    setAppearance((prev) => {
      const next: AppearanceMode = prev === "light" ? "dark" : "light";
      saveAppearance(next);
      return next;
    });
  }, []);

  const value = useMemo<UiStateContextValue>(
    () => ({
      appearance,
      routeStack,
      activeRoute,
      canGoBack: routeStack.length > 1,
      canGoForward: forwardStack.length > 0,
      workspace,
      activeAppView,
      fullscreenInspector,
      toaster,
      toasts,
      directCeoPrefill,
      inspectedAgentId,
      inspectedRepoPath,
      pushRoute,
      replaceRoute,
      goBack,
      goForward,
      setWorkspace,
      openCompanyTab,
      openAppsTab,
      openAppView,
      openCompanyWidget,
      openDirectCeo,
      openConnectApp,
      openAppSettings,
      openEmployeeDesk,
      openWorkDetail,
      openWorkNew,
      openDiffReview,
      openShiftTrace,
      openCharterAuthority,
      closeFullscreenInspector,
      openRepoFile,
      openRepoFilter,
      openSystemSection,
      clearInspectedRepoPath,
      toggleAppearance,
      pushToast,
      dismissToast,
      resetTransientUi,
    }),
    [
      appearance,
      routeStack,
      activeRoute,
      forwardStack.length,
      workspace,
      activeAppView,
      fullscreenInspector,
      toaster,
      toasts,
      directCeoPrefill,
      inspectedAgentId,
      inspectedRepoPath,
      pushRoute,
      replaceRoute,
      goBack,
      goForward,
      setWorkspace,
      openCompanyTab,
      openAppsTab,
      openAppView,
      openCompanyWidget,
      openDirectCeo,
      openConnectApp,
      openAppSettings,
      openEmployeeDesk,
      openWorkDetail,
      openWorkNew,
      openDiffReview,
      openShiftTrace,
      openCharterAuthority,
      closeFullscreenInspector,
      openRepoFile,
      openRepoFilter,
      openSystemSection,
      clearInspectedRepoPath,
      toggleAppearance,
      pushToast,
      dismissToast,
      resetTransientUi,
    ],
  );

  return <UiStateContext.Provider value={value}>{children}</UiStateContext.Provider>;
}

export function useUiState(): UiStateContextValue {
  const ctx = useContext(UiStateContext);
  if (!ctx) throw new Error("useUiState must be used inside UiStateProvider.");
  return ctx;
}
