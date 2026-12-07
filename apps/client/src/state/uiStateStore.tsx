import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { createToaster } from "@openboa/yogurt";
import { syncDesktopAppearance } from "../api/desktopBridge";
import { loadAppearance, saveAppearance } from "../api/connection";
import type {
  ActiveAppView,
  AppearanceMode,
  DirectCeoPrefill,
  EmployeeDeskTab,
  FleetLayoutMode,
  FullscreenInspector,
  RepoTabMode,
  Route,
  SystemSectionId,
  WorkViewMode,
  WorkspaceId,
} from "../api/types";

export type { DirectCeoPrefill };

export interface ToastNotice {
  id: string;
  message: string;
}

function routeToParentWorkspace(route: Route, stack: readonly Route[]): WorkspaceId {
  switch (route.kind) {
    case "company":
    case "employee":
    case "direct_ceo":
    case "charter":
      return "company";
    case "briefings":
      return "briefings";
    case "work":
    case "work_detail":
    case "work_new":
      return "work";
    case "app_view":
    case "company_widget":
    case "app_connect":
      return "app";
    case "app_settings":
      return "system";
    case "finance":
      return "finance";
    case "repository":
      return "repository";
    case "system":
      return "system";
    case "diff_review":
    case "shift_trace": {
      // Preserve parent workspace from stack origin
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

function parseWorkView(raw: string | null): WorkViewMode | undefined {
  if (raw === "list" || raw === "board" || raw === "dag" || raw === "routines") return raw;
  if (raw === "flow") return "dag";
  if (raw === "tree") return "list";
  return undefined;
}

function initialRouteStack(): Route[] {
  if (typeof window === "undefined") return [{ kind: "company" }];
  const params = new URLSearchParams(window.location.search);
  const ws = params.get("ws");
  const modeParam = params.get("mode") as FleetLayoutMode | null;
  const root: Route =
    ws === "flow"
      ? params.get("tab") === "dag"
        ? { kind: "work", view: "dag" }
        : { kind: "company", mode: "floor" }
      : ws === "work"
        ? { kind: "work", view: parseWorkView(params.get("view")) }
        : ws === "system"
          ? {
              kind: "system",
              section: (params.get("section") as SystemSectionId | null) ?? undefined,
            }
          : ws === "briefings" || ws === "decisions"
            ? {
                kind: "briefings",
                mode: params.get("mode") === "updates" ? "updates" : undefined,
              }
            : ws === "finance" || ws === "repository"
              ? { kind: ws }
              : {
                  kind: "company",
                  mode: modeParam === "floor" || modeParam === "grid" ? modeParam : undefined,
                };

  const diffWorkId = params.get("diff");
  if (diffWorkId) return [root, { kind: "diff_review", workId: diffWorkId }];
  const workId = params.get("work");
  if (workId) return [{ kind: "work" }, { kind: "work_detail", workId }];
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
  if (params.get("route") === "work_new") return [{ kind: "work" }, { kind: "work_new" }];
  if (params.get("route") === "app_connect") return [root, { kind: "app_connect" }];
  if (params.get("route") === "charter") return [root, { kind: "charter" }];
  const widgetPath = params.get("widget");
  if (widgetPath) return [{ kind: "company_widget", widgetPath }];
  const appConnector = params.get("app");
  if (appConnector) {
    return [
      { kind: "app_view", connectorName: appConnector, viewId: params.get("view") ?? "__summary__" },
    ];
  }
  return [root];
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
  setWorkspace: (ws: WorkspaceId) => void;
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
  openSystemSection: (section: SystemSectionId) => void;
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

  const directCeoPrefill = activeRoute.kind === "direct_ceo" ? activeRoute.prefill ?? null : null;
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
    if (trigger && trigger.isConnected) {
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

  const setWorkspace = useCallback((ws: WorkspaceId) => {
    triggerStackRef.current = [];
    setNavHistory({
      stack: ws === "app" ? [{ kind: "company" }] : [{ kind: ws }],
      forward: [],
    });
  }, []);

  const openAppView = useCallback((connectorName: string, viewId: string) => {
    triggerStackRef.current = [];
    setNavHistory({
      stack: [{ kind: "app_view", connectorName, viewId }],
      forward: [],
    });
  }, []);

  const openCompanyWidget = useCallback((widgetPath: string) => {
    triggerStackRef.current = [];
    setNavHistory({
      stack: [{ kind: "company_widget", widgetPath }],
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
      stack: [{ kind: "repository", path, mode: mode ?? "files" }],
      forward: [],
    });
  }, []);

  const openSystemSection = useCallback((section: SystemSectionId) => {
    triggerStackRef.current = [];
    setNavHistory({
      stack: [{ kind: "system", section }],
      forward: [],
    });
  }, []);

  const clearInspectedRepoPath = useCallback(() => {
    setInspectedRepoPath(null);
  }, []);

  const dismissToast = useCallback((id: string) => {
    const existing = toastTimersRef.current.get(id);
    if (existing !== undefined) {
      window.clearTimeout(existing);
      toastTimersRef.current.delete(id);
    }
    toaster.dismiss(id);
    setToasts((prev) => prev.filter((item) => item.id !== id));
  }, [toaster]);

  const pushToast = useCallback((message: string) => {
    const id = toaster(message, { duration: 4500 });
    setToasts((prev) => [...prev.slice(-3), { id, message }]);
    const timerId = window.setTimeout(() => {
      toastTimersRef.current.delete(id);
      setToasts((prev) => prev.filter((item) => item.id !== id));
    }, 4500);
    toastTimersRef.current.set(id, timerId);
  }, [toaster]);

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
