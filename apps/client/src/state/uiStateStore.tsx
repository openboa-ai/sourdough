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
import { loadAppearance, saveAppearance } from "../api/connection";
import type {
  ActiveAppView,
  AppearanceMode,
  FullscreenInspector,
  WorkspaceId,
} from "../api/types";

export interface ToastNotice {
  id: string;
  message: string;
}

export interface DirectCeoPrefill {
  contextLabel?: string;
  initialText?: string;
  urgent?: boolean;
  createGoal?: boolean;
}

export interface UiStateContextValue {
  appearance: AppearanceMode;
  workspace: WorkspaceId;
  activeAppView: ActiveAppView | null;
  fullscreenInspector: FullscreenInspector | null;
  toasts: ToastNotice[];
  directCeoOpen: boolean;
  directCeoPrefill: DirectCeoPrefill | null;
  connectAppOpen: boolean;
  inspectedAgentId: string | null;
  inspectedRepoPath: string | null;
  setWorkspace: (ws: WorkspaceId) => void;
  openAppView: (connectorName: string, viewId: string) => void;
  openDirectCeo: (prefill?: DirectCeoPrefill) => void;
  closeDirectCeo: () => void;
  openConnectApp: () => void;
  closeConnectApp: () => void;
  openEmployeeDesk: (agentId: string) => void;
  closeEmployeeDesk: () => void;
  openDiffReview: (workId: string) => void;
  openShiftTrace: (shiftId: string, agentId?: string) => void;
  openCharterAuthority: (agentId?: string) => void;
  closeFullscreenInspector: () => void;
  openRepoFile: (path: string) => void;
  clearInspectedRepoPath: () => void;
  toggleAppearance: () => void;
  pushToast: (message: string) => void;
  dismissToast: (id: string) => void;
  resetTransientUi: (resetWorkspace?: boolean) => void;
}

const UiStateContext = createContext<UiStateContextValue | null>(null);

export function UiStateProvider({ children }: { children: ReactNode }) {
  const [appearance, setAppearance] = useState<AppearanceMode>(() => loadAppearance());
  const [workspace, setWorkspaceState] = useState<WorkspaceId>("company");
  const [activeAppView, setActiveAppView] = useState<ActiveAppView | null>(null);
  const [fullscreenInspector, setFullscreenInspector] = useState<FullscreenInspector | null>(null);
  const [toasts, setToasts] = useState<ToastNotice[]>([]);
  const [directCeoOpen, setDirectCeoOpen] = useState(false);
  const [directCeoPrefill, setDirectCeoPrefill] = useState<DirectCeoPrefill | null>(null);
  const [connectAppOpen, setConnectAppOpen] = useState(false);
  const [inspectedAgentId, setInspectedAgentId] = useState<string | null>(null);
  const [inspectedRepoPath, setInspectedRepoPath] = useState<string | null>(null);

  const toastTimersRef = useRef<Map<string, number>>(new Map());

  useEffect(() => {
    const timers = toastTimersRef.current;
    return () => {
      for (const timerId of timers.values()) {
        window.clearTimeout(timerId);
      }
      timers.clear();
    };
  }, []);

  const resetTransientUi = useCallback((resetWorkspace = false) => {
    setActiveAppView(null);
    setFullscreenInspector(null);
    setInspectedAgentId(null);
    setInspectedRepoPath(null);
    if (resetWorkspace) {
      setWorkspaceState("company");
    }
  }, []);

  const setWorkspace = useCallback((ws: WorkspaceId) => {
    setFullscreenInspector(null);
    setWorkspaceState(ws);
    if (ws !== "app") {
      setActiveAppView(null);
    }
  }, []);

  const openAppView = useCallback((connectorName: string, viewId: string) => {
    setFullscreenInspector(null);
    setActiveAppView({ connectorName, viewId });
    setWorkspaceState("app");
  }, []);

  const openDirectCeo = useCallback((prefill?: DirectCeoPrefill) => {
    setDirectCeoPrefill(prefill ?? null);
    setDirectCeoOpen(true);
  }, []);

  const closeDirectCeo = useCallback(() => {
    setDirectCeoOpen(false);
    setDirectCeoPrefill(null);
  }, []);

  const openConnectApp = useCallback(() => setConnectAppOpen(true), []);
  const closeConnectApp = useCallback(() => setConnectAppOpen(false), []);
  const openEmployeeDesk = useCallback((agentId: string) => setInspectedAgentId(agentId), []);
  const closeEmployeeDesk = useCallback(() => setInspectedAgentId(null), []);

  const openDiffReview = useCallback((workId: string) => {
    setInspectedAgentId(null);
    setFullscreenInspector({ kind: "diff", workId });
  }, []);

  const openShiftTrace = useCallback((shiftId: string, agentId?: string) => {
    setInspectedAgentId(null);
    setFullscreenInspector({ kind: "trace", shiftId, agentId });
  }, []);

  const openCharterAuthority = useCallback((agentId?: string) => {
    setInspectedAgentId(null);
    setFullscreenInspector({ kind: "authority", agentId });
  }, []);

  const closeFullscreenInspector = useCallback(() => setFullscreenInspector(null), []);

  const openRepoFile = useCallback((path: string) => {
    setFullscreenInspector(null);
    setInspectedRepoPath(path);
    setWorkspaceState("repository");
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
    setToasts((prev) => prev.filter((item) => item.id !== id));
  }, []);

  const pushToast = useCallback((message: string) => {
    const id = `toast-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
    setToasts((prev) => [...prev.slice(-3), { id, message }]);
    const timerId = window.setTimeout(() => {
      toastTimersRef.current.delete(id);
      setToasts((prev) => prev.filter((item) => item.id !== id));
    }, 4500);
    toastTimersRef.current.set(id, timerId);
  }, []);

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
      workspace,
      activeAppView,
      fullscreenInspector,
      toasts,
      directCeoOpen,
      directCeoPrefill,
      connectAppOpen,
      inspectedAgentId,
      inspectedRepoPath,
      setWorkspace,
      openAppView,
      openDirectCeo,
      closeDirectCeo,
      openConnectApp,
      closeConnectApp,
      openEmployeeDesk,
      closeEmployeeDesk,
      openDiffReview,
      openShiftTrace,
      openCharterAuthority,
      closeFullscreenInspector,
      openRepoFile,
      clearInspectedRepoPath,
      toggleAppearance,
      pushToast,
      dismissToast,
      resetTransientUi,
    }),
    [
      appearance,
      workspace,
      activeAppView,
      fullscreenInspector,
      toasts,
      directCeoOpen,
      directCeoPrefill,
      connectAppOpen,
      inspectedAgentId,
      inspectedRepoPath,
      setWorkspace,
      openAppView,
      openDirectCeo,
      closeDirectCeo,
      openConnectApp,
      closeConnectApp,
      openEmployeeDesk,
      closeEmployeeDesk,
      openDiffReview,
      openShiftTrace,
      openCharterAuthority,
      closeFullscreenInspector,
      openRepoFile,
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
