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
import { createYogurtAgent } from "@openboa/yogurt/agent";
import type { Appearance, Material } from "@openboa/yogurt";
import { writeLocalPreferencesApi } from "../api/client";
import type { LocalPreferences } from "../api/types";

export interface ToastItem {
  id: string;
  message: string;
}

export interface PreferencesContextValue {
  appearance: Appearance;
  setAppearance: (next: Appearance) => void;
  material: Material;
  setMaterial: (next: Material) => void;
  notificationsEnabled: boolean;
  setNotificationsEnabled: (enabled: boolean) => void;
  sinceLastVisitDismissedSeq: number;
  setSinceLastVisitDismissedSeq: (seq: number) => void;
  hydrateFromHost: (prefs: LocalPreferences) => void;
  toasts: ToastItem[];
  pushToast: (message: string) => void;
  dismissToast: (id: string) => void;
  hostLocked: boolean;
  setHostLocked: (locked: boolean) => void;
  hostLockedRef: React.RefObject<boolean>;
}

const PreferencesContext = createContext<PreferencesContextValue | null>(null);

export function PreferencesProvider({ children }: { children: ReactNode }) {
  const [appearance, setAppearanceState] = useState<Appearance>(() => {
    try {
      const saved = window.localStorage.getItem("sd-yogurt-appearance");
      if (saved === "light" || saved === "dark" || saved === "auto") return saved;
    } catch {
      // Ignore storage failures in restricted contexts.
    }
    return "light";
  });

  const [material, setMaterialState] = useState<Material>(() => {
    try {
      const saved = window.localStorage.getItem("sd-yogurt-material");
      if (saved === "neutral" || saved === "paper" || saved === "mist") return saved;
    } catch {
      // Ignore storage failures in restricted contexts.
    }
    return "neutral";
  });

  const [notificationsEnabled, setNotificationsEnabledState] = useState<boolean>(() => {
    try {
      const saved = window.localStorage.getItem("sd-notifications-enabled");
      if (saved === "true") return true;
      if (saved === "false") return false;
    } catch {
      // Ignore storage failures.
    }
    return (
      typeof document !== "undefined" &&
      document.documentElement.dataset.desktopHost === "macos"
    );
  });

  const [sinceLastVisitDismissedSeq, setSinceLastVisitDismissedSeqState] = useState<number>(
    () => {
      try {
        const raw = window.localStorage.getItem("sd-since-last-visit-dismissed-seq");
        if (raw) {
          const parsed = Number.parseInt(raw, 10);
          if (Number.isSafeInteger(parsed) && parsed >= 0) return parsed;
        }
      } catch {
        // Ignore storage failures.
      }
      return 0;
    }
  );

  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const [hostLocked, setHostLocked] = useState(false);
  const hostLockedRef = useRef<boolean>(hostLocked);
  hostLockedRef.current = hostLocked;

  // Mount Yogurt agent bridge disabled by default (allow: () => false).
  useEffect(() => {
    try {
      createYogurtAgent({ allow: () => false });
    } catch {
      // Safe no-op in non-browser test hosts.
    }
  }, []);

  const setAppearance = useCallback((next: Appearance) => {
    setAppearanceState(next);
    try {
      window.localStorage.setItem("sd-yogurt-appearance", next);
    } catch {
      // Ignore storage failures.
    }
    void writeLocalPreferencesApi({ appearance: next });
  }, []);

  const setMaterial = useCallback((next: Material) => {
    setMaterialState(next);
    try {
      window.localStorage.setItem("sd-yogurt-material", next);
    } catch {
      // Ignore storage failures.
    }
    void writeLocalPreferencesApi({ material: next });
  }, []);

  const setNotificationsEnabled = useCallback((enabled: boolean) => {
    setNotificationsEnabledState(enabled);
    try {
      window.localStorage.setItem("sd-notifications-enabled", String(enabled));
    } catch {
      // Ignore storage failures.
    }
    void writeLocalPreferencesApi({ notificationsEnabled: enabled });
  }, []);

  const setSinceLastVisitDismissedSeq = useCallback((seq: number) => {
    const safe = Number.isFinite(seq) && seq >= 0 ? Math.floor(seq) : 0;
    setSinceLastVisitDismissedSeqState(safe);
    try {
      window.localStorage.setItem("sd-since-last-visit-dismissed-seq", String(safe));
    } catch {
      // Ignore storage failures.
    }
    void writeLocalPreferencesApi({ sinceLastVisitDismissedSeq: safe });
  }, []);

  const hydrateFromHost = useCallback((prefs: LocalPreferences) => {
    if (
      prefs.appearance === "light" ||
      prefs.appearance === "dark" ||
      prefs.appearance === "auto"
    ) {
      setAppearanceState(prefs.appearance);
      try {
        window.localStorage.setItem("sd-yogurt-appearance", prefs.appearance);
      } catch {
        // Ignore storage failures.
      }
    }
    if (
      prefs.material === "neutral" ||
      prefs.material === "paper" ||
      prefs.material === "mist"
    ) {
      setMaterialState(prefs.material);
      try {
        window.localStorage.setItem("sd-yogurt-material", prefs.material);
      } catch {
        // Ignore storage failures.
      }
    }
    if (typeof prefs.notificationsEnabled === "boolean") {
      setNotificationsEnabledState(prefs.notificationsEnabled);
      try {
        window.localStorage.setItem(
          "sd-notifications-enabled",
          String(prefs.notificationsEnabled)
        );
      } catch {
        // Ignore storage failures.
      }
    }
    if (
      typeof prefs.sinceLastVisitDismissedSeq === "number" &&
      Number.isSafeInteger(prefs.sinceLastVisitDismissedSeq) &&
      prefs.sinceLastVisitDismissedSeq >= 0
    ) {
      setSinceLastVisitDismissedSeqState(prefs.sinceLastVisitDismissedSeq);
      try {
        window.localStorage.setItem(
          "sd-since-last-visit-dismissed-seq",
          String(prefs.sinceLastVisitDismissedSeq)
        );
      } catch {
        // Ignore storage failures.
      }
    }
  }, []);

  const dismissToast = useCallback((id: string) => {
    setToasts((prev) => prev.filter((item) => item.id !== id));
  }, []);

  const pushToast = useCallback((message: string) => {
    const id = `toast-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
    setToasts((prev) => [...prev.slice(-3), { id, message }]);
    window.setTimeout(() => {
      setToasts((prev) => prev.filter((item) => item.id !== id));
    }, 4500);
  }, []);

  const value = useMemo<PreferencesContextValue>(
    () => ({
      appearance,
      setAppearance,
      material,
      setMaterial,
      notificationsEnabled,
      setNotificationsEnabled,
      sinceLastVisitDismissedSeq,
      setSinceLastVisitDismissedSeq,
      hydrateFromHost,
      toasts,
      pushToast,
      dismissToast,
      hostLocked,
      setHostLocked,
      hostLockedRef,
    }),
    [
      appearance,
      setAppearance,
      material,
      setMaterial,
      notificationsEnabled,
      setNotificationsEnabled,
      sinceLastVisitDismissedSeq,
      setSinceLastVisitDismissedSeq,
      hydrateFromHost,
      toasts,
      pushToast,
      dismissToast,
      hostLocked,
    ]
  );

  return (
    <PreferencesContext.Provider value={value}>{children}</PreferencesContext.Provider>
  );
}

export function usePreferences(): PreferencesContextValue {
  const ctx = useContext(PreferencesContext);
  if (!ctx) {
    throw new Error("usePreferences must be used inside PreferencesProvider");
  }
  return ctx;
}
