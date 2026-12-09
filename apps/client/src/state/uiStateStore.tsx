import { createToaster } from "@openboa/yogurt";
import {
  createBrowserHistory,
  createMemoryHistory,
  RouterContextProvider,
  type RouterHistory,
} from "@tanstack/react-router";
import {
  createContext,
  type ReactNode,
  useCallback,
  useContext,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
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
  FullscreenInspector,
  LegacyWorkspaceId,
  RepoTabMode,
  Route,
  SystemSectionId,
  WorkspaceId,
} from "../api/types";
import {
  createSourdoughRouter,
  navigateSourdoughRouter,
  readCurrentWindowHref,
  readRouterRouteStack,
  readRouterSearch,
  type SourdoughRouter,
} from "../router/router";
import {
  isFullscreenRoute,
  normalizeWorkspaceRoute,
  resolveInitialRouteStack,
  routeFrameKey,
  routesEqual,
  routeToParentWorkspace,
} from "../router/routes";

export type { DirectCeoPrefill };
export {
  isFullscreenRoute,
  normalizeWorkspaceRoute,
  resolveInitialRouteStack,
  routeFrameKey,
  routeToParentWorkspace,
};

export interface ToastNotice {
  id: string;
  message: string;
}

interface NavSnapshot {
  stack: Route[];
  forward: Route[];
}

function isJsdomEnvironment(): boolean {
  return typeof navigator !== "undefined" && /jsdom/i.test(navigator.userAgent);
}

function captureActiveTrigger(): HTMLElement | null {
  if (typeof document === "undefined") return null;
  return document.activeElement instanceof HTMLElement ? document.activeElement : null;
}

function restoreTriggerFocus(trigger: HTMLElement | null | undefined): void {
  if (!trigger?.isConnected || typeof window === "undefined") return;
  window.requestAnimationFrame(() => {
    trigger.focus();
  });
}

function reconcileExternalHistoryEvent(
  prev: NavSnapshot,
  nextStack: Route[],
  actionType: string,
): NavSnapshot | null {
  const nextTop = nextStack[nextStack.length - 1];
  const currentTop = prev.stack[prev.stack.length - 1];
  if (routesEqual(currentTop, nextTop)) {
    return null;
  }
  if (actionType === "BACK" && prev.stack.length > 1) {
    const parent = prev.stack[prev.stack.length - 2];
    if (currentTop && routesEqual(parent, nextTop)) {
      return {
        stack: prev.stack.slice(0, -1),
        forward: [currentTop, ...prev.forward],
      };
    }
  }
  if (actionType === "FORWARD" && prev.forward.length > 0) {
    const [nextForward, ...restForward] = prev.forward;
    if (nextForward && routesEqual(nextForward, nextTop)) {
      return {
        stack: [...prev.stack, nextForward],
        forward: restForward,
      };
    }
  }
  return { stack: nextStack, forward: [] };
}

class UiNavigationStore {
  readonly router: SourdoughRouter;
  private readonly ownsHistory: boolean;
  private readonly listeners = new Set<() => void>();
  private readonly onMountCallback: () => void;
  private readonly onUnmountCallback: () => void;
  private snapshot: NavSnapshot;
  private triggerStack: Array<HTMLElement | null> = [];
  private liveBrowserHistory: RouterHistory | null = null;
  private unsubscribeHistory: (() => void) | null = null;
  private syncingRouter = false;
  private didNavigate = false;

  constructor(options: {
    externalRouter?: SourdoughRouter;
    onMount: () => void;
    onUnmount: () => void;
  }) {
    this.onMountCallback = options.onMount;
    this.onUnmountCallback = options.onUnmount;
    if (options.externalRouter) {
      this.router = options.externalRouter;
      this.ownsHistory = false;
    } else {
      this.router = createSourdoughRouter(
        createMemoryHistory({ initialEntries: [readCurrentWindowHref()] }),
      );
      this.ownsHistory = true;
    }
    this.snapshot = {
      stack: readRouterRouteStack(this.router),
      forward: [],
    };
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    if (this.listeners.size === 1) {
      this.attachHistory();
      this.onMountCallback();
    }
    return () => {
      this.listeners.delete(listener);
      if (this.listeners.size === 0) {
        this.detachHistory();
        this.onUnmountCallback();
      }
    };
  };

  getSnapshot = (): NavSnapshot => this.snapshot;

  pushRoute(route: Route): void {
    const currentTop = this.snapshot.stack[this.snapshot.stack.length - 1];
    if (routesEqual(currentTop, route)) {
      if (this.snapshot.forward.length > 0) {
        this.snapshot = { stack: this.snapshot.stack, forward: [] };
        this.emit();
      }
      return;
    }
    this.triggerStack.push(captureActiveTrigger());
    this.snapshot = { stack: [...this.snapshot.stack, route], forward: [] };
    this.syncRouterTo(route, { replace: false });
    this.emit();
  }

  replaceRoute(route: Route): void {
    const nextStack =
      this.snapshot.stack.length <= 1 ? [route] : [...this.snapshot.stack.slice(0, -1), route];
    this.snapshot = { stack: nextStack, forward: [] };
    this.syncRouterTo(route, { replace: true });
    this.emit();
  }

  resetToStack(stack: Route[], options?: { replace?: boolean }): void {
    this.triggerStack = [];
    const safeStack = stack.length > 0 ? stack : [{ kind: "company" } as const];
    this.snapshot = { stack: safeStack, forward: [] };
    const top = safeStack[safeStack.length - 1];
    if (top) {
      this.syncRouterTo(top, { replace: options?.replace ?? false });
    }
    this.emit();
  }

  resetTransient(resetWorkspace: boolean): void {
    this.triggerStack = [];
    const prevTop = this.snapshot.stack[this.snapshot.stack.length - 1];
    const nextRoot: Route = resetWorkspace
      ? { kind: "company" }
      : (this.snapshot.stack[0] ?? { kind: "company" });
    this.snapshot = { stack: [nextRoot], forward: [] };
    if (resetWorkspace || !routesEqual(prevTop, nextRoot)) {
      this.syncRouterTo(nextRoot, { replace: true });
    }
    this.emit();
  }

  goBack(): void {
    if (this.snapshot.stack.length <= 1) return;
    const trigger = this.triggerStack.pop();
    const popped = this.snapshot.stack[this.snapshot.stack.length - 1];
    const nextStack = this.snapshot.stack.slice(0, -1);
    const target = nextStack[nextStack.length - 1];
    if (!popped || !target) return;
    this.snapshot = {
      stack: nextStack,
      forward: [popped, ...this.snapshot.forward],
    };
    this.syncRouterTo(target, { replace: true });
    this.emit();
    restoreTriggerFocus(trigger);
  }

  goForward(): void {
    const [next, ...rest] = this.snapshot.forward;
    if (!next) return;
    this.snapshot = {
      stack: [...this.snapshot.stack, next],
      forward: rest,
    };
    this.syncRouterTo(next, { replace: true });
    this.emit();
  }

  private emit(): void {
    for (const listener of this.listeners) {
      listener();
    }
  }

  private syncRouterTo(route: Route, options: { replace: boolean }): void {
    this.didNavigate = true;
    this.syncingRouter = true;
    try {
      navigateSourdoughRouter(this.router, route, options);
    } finally {
      this.syncingRouter = false;
    }
  }

  private attachHistory(): void {
    if (this.ownsHistory && typeof window !== "undefined") {
      const browserHistory = createBrowserHistory();
      this.liveBrowserHistory = browserHistory;
      this.router.update({ history: browserHistory });
      this.router.updateLatestLocation();
      const nextStack = readRouterRouteStack(this.router);
      const nextTop = nextStack[nextStack.length - 1];
      const currentTop = this.snapshot.stack[this.snapshot.stack.length - 1];
      if (!routesEqual(currentTop, nextTop)) {
        this.snapshot = { stack: nextStack, forward: [] };
      }
    }
    this.unsubscribeHistory = this.router.history.subscribe((event) => {
      if (this.syncingRouter) return;
      this.didNavigate = true;
      const nextStack = readRouterRouteStack(this.router);
      const reconciled = reconcileExternalHistoryEvent(this.snapshot, nextStack, event.action.type);
      if (!reconciled) return;
      this.snapshot = reconciled;
      this.emit();
    });
  }

  private detachHistory(): void {
    this.unsubscribeHistory?.();
    this.unsubscribeHistory = null;
    const browserHistory = this.liveBrowserHistory;
    if (!browserHistory) return;
    this.liveBrowserHistory = null;
    browserHistory.flush();
    const lastHref = browserHistory.location.href;
    if (this.didNavigate && isJsdomEnvironment()) {
      browserHistory.replace("/");
      browserHistory.flush();
    }
    browserHistory.destroy();
    this.router.update({ history: createMemoryHistory({ initialEntries: [lastHref] }) });
    this.router.updateLatestLocation();
  }
}

function resolveInitialAppearance(router: SourdoughRouter): AppearanceMode {
  const themeParam = readRouterSearch(router).theme;
  if (themeParam === "light" || themeParam === "dark") {
    return themeParam;
  }
  return loadAppearance();
}

function deriveFullscreenInspector(activeRoute: Route): FullscreenInspector | null {
  if (activeRoute.kind === "diff_review") {
    return { kind: "diff", workId: activeRoute.workId };
  }
  if (activeRoute.kind === "shift_trace") {
    return {
      kind: "trace",
      shiftId: activeRoute.shiftId,
      ...(activeRoute.agentId !== undefined ? { agentId: activeRoute.agentId } : {}),
    };
  }
  if (activeRoute.kind === "charter") {
    return {
      kind: "authority",
      ...(activeRoute.agentId !== undefined ? { agentId: activeRoute.agentId } : {}),
    };
  }
  return null;
}

interface UiStateContextValue {
  router: SourdoughRouter;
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

export function UiStateProvider({
  children,
  router: externalRouter,
}: {
  children: ReactNode;
  router?: SourdoughRouter;
}) {
  const [toaster] = useState(() => createToaster<unknown>());
  const [toasts, setToasts] = useState<ToastNotice[]>([]);
  const [inspectedRepoPath, setInspectedRepoPath] = useState<string | null>(null);

  const toastTimersRef = useRef<Map<string, number>>(new Map());
  const appearanceRef = useRef<AppearanceMode>("light");

  const [navStore] = useState(
    () =>
      new UiNavigationStore({
        ...(externalRouter !== undefined ? { externalRouter } : {}),
        onMount: () => {
          void syncDesktopAppearance(appearanceRef.current);
        },
        onUnmount: () => {
          toaster.dismiss();
          for (const timerId of toastTimersRef.current.values()) {
            window.clearTimeout(timerId);
          }
          toastTimersRef.current.clear();
        },
      }),
  );

  const [appearance, setAppearance] = useState<AppearanceMode>(() => {
    const initial = resolveInitialAppearance(navStore.router);
    appearanceRef.current = initial;
    return initial;
  });
  appearanceRef.current = appearance;

  const navSnapshot = useSyncExternalStore(
    navStore.subscribe,
    navStore.getSnapshot,
    navStore.getSnapshot,
  );
  const routeStack = navSnapshot.stack;
  const forwardStack = navSnapshot.forward;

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

  const fullscreenInspector = useMemo<FullscreenInspector | null>(
    () => deriveFullscreenInspector(activeRoute),
    [activeRoute],
  );

  const directCeoPrefill = activeRoute.kind === "direct_ceo" ? (activeRoute.prefill ?? null) : null;
  const inspectedAgentId = activeRoute.kind === "employee" ? activeRoute.agentId : null;

  const pushRoute = useCallback(
    (route: Route) => {
      navStore.pushRoute(route);
    },
    [navStore],
  );

  const replaceRoute = useCallback(
    (route: Route) => {
      navStore.replaceRoute(route);
    },
    [navStore],
  );

  const goBack = useCallback(() => {
    navStore.goBack();
  }, [navStore]);

  const goForward = useCallback(() => {
    navStore.goForward();
  }, [navStore]);

  const resetTransientUi = useCallback(
    (resetWorkspace = false) => {
      setInspectedRepoPath(null);
      navStore.resetTransient(resetWorkspace);
    },
    [navStore],
  );

  const setWorkspace = useCallback(
    (ws: LegacyWorkspaceId) => {
      navStore.resetToStack([normalizeWorkspaceRoute(ws)]);
    },
    [navStore],
  );

  const openCompanyTab = useCallback(
    (tab: CompanyTabId) => {
      navStore.resetToStack([{ kind: "company", tab }]);
    },
    [navStore],
  );

  const openAppsTab = useCallback(
    (tab: AppsTabId) => {
      navStore.resetToStack([{ kind: "apps", tab }]);
    },
    [navStore],
  );

  const openAppView = useCallback(
    (connectorName: string, viewId: string) => {
      navStore.resetToStack([
        { kind: "apps", tab: "connectors" },
        { kind: "app_view", connectorName, viewId },
      ]);
    },
    [navStore],
  );

  const openCompanyWidget = useCallback(
    (widgetPath: string) => {
      navStore.resetToStack([
        { kind: "apps", tab: "views" },
        { kind: "company_widget", widgetPath },
      ]);
    },
    [navStore],
  );

  const openDirectCeo = useCallback(
    (prefill?: DirectCeoPrefill) => {
      pushRoute({ kind: "direct_ceo", ...(prefill !== undefined ? { prefill } : {}) });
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
      pushRoute({ kind: "employee", agentId, ...(tab !== undefined ? { tab } : {}) });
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
      pushRoute({ kind: "work_new", ...(parentId !== undefined ? { parentId } : {}) });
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
      pushRoute({ kind: "shift_trace", shiftId, ...(agentId !== undefined ? { agentId } : {}) });
    },
    [pushRoute],
  );

  const openCharterAuthority = useCallback(
    (agentId?: string) => {
      pushRoute({ kind: "charter", ...(agentId !== undefined ? { agentId } : {}) });
    },
    [pushRoute],
  );

  const closeFullscreenInspector = useCallback(() => {
    goBack();
  }, [goBack]);

  const openRepoFile = useCallback(
    (path: string, mode?: RepoTabMode) => {
      setInspectedRepoPath(path);
      navStore.resetToStack([{ kind: "repo", path, mode: mode ?? "files" }]);
    },
    [navStore],
  );

  const openRepoFilter = useCallback(
    (filter: string) => {
      navStore.resetToStack([{ kind: "repo", mode: "files", filter }]);
    },
    [navStore],
  );

  const openSystemSection = useCallback(
    (section: SystemSectionId | "apps") => {
      if (section === "apps") {
        navStore.resetToStack([{ kind: "apps", tab: "connectors" }]);
        return;
      }
      navStore.resetToStack([{ kind: "system", section }]);
    },
    [navStore],
  );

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
    const next: AppearanceMode = appearanceRef.current === "light" ? "dark" : "light";
    appearanceRef.current = next;
    setAppearance(next);
    saveAppearance(next);
    void syncDesktopAppearance(next);
  }, []);

  const value = useMemo<UiStateContextValue>(
    () => ({
      router: navStore.router,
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
      navStore.router,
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

  return (
    <RouterContextProvider router={navStore.router}>
      <UiStateContext.Provider value={value}>{children}</UiStateContext.Provider>
    </RouterContextProvider>
  );
}

export function useUiState(): UiStateContextValue {
  const ctx = useContext(UiStateContext);
  if (!ctx) throw new Error("useUiState must be used inside UiStateProvider.");
  return ctx;
}

export function useSourdoughRouter(): SourdoughRouter {
  return useUiState().router;
}
