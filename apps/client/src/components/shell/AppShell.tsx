import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import {
  Button,
  Inline,
  Notice,
  RecordFacts,
  Result,
  SidebarLayout,
  Stack,
  Text,
  ToastStack,
} from "@openboa/yogurt";
import {
  resolveActiveDomainModules,
  resolveHomeMode,
} from "../../domains/registry";
import { hasOpenOverlay, isEditableElement } from "../../lib/domFocus";
import {
  useControlPlane,
  usePreferences,
  useRouter,
} from "../../state/store";
import { CommandOutboxPanel } from "../CommandOutboxPanel";
import { SinceLastVisitBanner } from "../SinceLastVisitBanner";
import { AppSidebar } from "./AppSidebar";
import { AppTopbar } from "./AppTopbar";
import {
  describeFocusTarget,
  PrivacyShield,
  type SavedFocusTarget,
} from "./PrivacyShield";

export function AppShell({ children }: { children: ReactNode }) {
  const { navigate } = useRouter();
  const { hostLocked, setHostLocked, toasts, dismissToast } = usePreferences();
  const {
    meta,
    linkState,
    lastError,
    shutdownInfo,
    exitSystemShutdown,
    forceRefresh,
  } = useControlPlane();

  const [commandOpen, setCommandOpen] = useState(false);
  const [restartingEngine, setRestartingEngine] = useState(false);
  const [restartError, setRestartError] = useState<string | null>(null);
  const gArmedUntilRef = useRef(0);
  const preCommandFocusRef = useRef<SavedFocusTarget | null>(null);
  const restoreFocusRef = useRef<SavedFocusTarget | null>(null);

  const activeModules = resolveActiveDomainModules(meta?.active_domains);
  const homeMode = resolveHomeMode(activeModules);
  const tradingActive = activeModules.some((m) => m.id === "trading");
  const activeRestrictions = meta?.active_restrictions_count ?? 0;
  const isAnyPaused = activeRestrictions > 0;
  const isShieldActive = hostLocked && linkState !== "unauthorized";

  const handleOpenCommand = useCallback(() => {
    preCommandFocusRef.current = describeFocusTarget(document.activeElement);
    setCommandOpen(true);
  }, []);

  const handleCommandOpenChange = useCallback((open: boolean) => {
    setCommandOpen(open);
    if (!open) {
      preCommandFocusRef.current = null;
    }
  }, []);

  const handleRequestLock = useCallback(() => {
    const savedPreCommand = preCommandFocusRef.current;
    preCommandFocusRef.current = null;
    restoreFocusRef.current =
      savedPreCommand ?? describeFocusTarget(document.activeElement);
    setHostLocked(true);
  }, [setHostLocked]);

  // Expose host-lock and restart-failure callbacks for native macOS bridge.
  useEffect(() => {
    const win = window as unknown as {
      __sdLockScreen?: () => void;
      __sdRestartFailed?: (msg?: string) => void;
    };
    const onRestartFailed = (msg?: string) => {
      setRestartingEngine(false);
      setRestartError(msg || "Unable to restart local Sourdough daemon.");
    };
    win.__sdLockScreen = handleRequestLock;
    win.__sdRestartFailed = onRestartFailed;
    return () => {
      if (win.__sdLockScreen === handleRequestLock) {
        delete win.__sdLockScreen;
      }
      if (win.__sdRestartFailed === onRestartFailed) {
        delete win.__sdRestartFailed;
      }
    };
  }, [handleRequestLock]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (
        (event.metaKey || event.ctrlKey) &&
        event.shiftKey &&
        !event.altKey &&
        event.key.toLowerCase() === "l"
      ) {
        event.preventDefault();
        if (!hostLocked) {
          handleRequestLock();
        }
        return;
      }
      if ((event.metaKey || event.ctrlKey) && !event.altKey && event.key.toLowerCase() === "k") {
        if (hostLocked) {
          event.preventDefault();
          return;
        }
        event.preventDefault();
        setCommandOpen((open) => {
          if (!open) {
            preCommandFocusRef.current = describeFocusTarget(document.activeElement);
          } else {
            preCommandFocusRef.current = null;
          }
          return !open;
        });
        return;
      }

      if (
        hostLocked ||
        commandOpen ||
        event.defaultPrevented ||
        event.isComposing ||
        event.repeat ||
        event.metaKey ||
        event.ctrlKey ||
        event.altKey ||
        event.shiftKey
      ) {
        gArmedUntilRef.current = 0;
        return;
      }

      if (isEditableElement(event.target)) {
        gArmedUntilRef.current = 0;
        return;
      }

      if (hasOpenOverlay()) {
        gArmedUntilRef.current = 0;
        return;
      }

      const key = event.key.toLowerCase();
      const now = Date.now();
      if (gArmedUntilRef.current > now) {
        gArmedUntilRef.current = 0;
        const chordTargets: Record<string, string> = {
          ...(tradingActive
            ? {
                l: "/trading/live",
                p: "/trading/paper",
                s: "/trading/strategies",
              }
            : {}),
          a: "/agents",
          m: "/messages",
          v: "/approvals",
          c: "/controls",
          ",": "/settings",
        };
        const dest = chordTargets[key];
        if (dest) {
          event.preventDefault();
          navigate(dest);
        }
        return;
      }

      if (key === "g") {
        gArmedUntilRef.current = now + 900;
      } else {
        gArmedUntilRef.current = 0;
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [commandOpen, handleRequestLock, hostLocked, navigate, tradingActive, homeMode]);

  if (linkState === "halted") {
    const companyTitle =
      meta?.company_name?.trim() ||
      (meta ? `Company ${meta.company_id.slice(0, 12)}` : "Sourdough");
    const win = window as unknown as {
      __sdManagedRestartSupported?: boolean;
      webkit?: {
        messageHandlers?: {
          sdRestart?: { postMessage?: (msg: Record<string, never>) => void };
        };
      };
    };
    const canManagedRestart = Boolean(
      win.__sdManagedRestartSupported &&
        typeof win.webkit?.messageHandlers?.sdRestart?.postMessage === "function"
    );

    const handleRestartOrReconnect = () => {
      setRestartError(null);
      if (canManagedRestart) {
        setRestartingEngine(true);
        try {
          win.webkit?.messageHandlers?.sdRestart?.postMessage?.({});
        } catch {
          setRestartingEngine(false);
          setRestartError("Native desktop restart bridge is unavailable.");
        }
        return;
      }
      exitSystemShutdown();
      void forceRefresh();
    };

    return (
      <div className="sd-halted-screen" role="status" aria-live="polite">
        <div className="sd-halted-card">
          <Stack gap={16}>
            <Result title="Engine Halted &amp; Stopped">
              Emergency kill switch applied. All active runs were interrupted,
              company operations are durably locked in Paused state, and the
              local daemon has stopped cleanly. The Board Client remains open.
            </Result>
            <RecordFacts
              source="emergency_shutdown"
              asOf={
                shutdownInfo?.recordedAtNs
                  ? new Date(Math.floor(shutdownInfo.recordedAtNs / 1_000_000)).toLocaleTimeString()
                  : "Stopped"
              }
              facts={[
                { id: "company", label: "Company", value: companyTitle },
                {
                  id: "engine-status",
                  label: "Engine status",
                  value: "Stopped cleanly (zero active runs)",
                },
                {
                  id: "restriction",
                  label: "Restriction ID",
                  value: shutdownInfo?.restrictionId || "company:all (emergency_shutdown)",
                },
                ...(shutdownInfo?.commandId
                  ? [{ id: "command", label: "Command ID", value: shutdownInfo.commandId }]
                  : []),
                {
                  id: "interrupted",
                  label: "Interrupted runs",
                  value: String(shutdownInfo?.interruptedCount ?? 0),
                },
                {
                  id: "reason",
                  label: "Reason",
                  value: shutdownInfo?.reason || "Board emergency kill switch",
                },
                {
                  id: "next-restart",
                  label: "Next start",
                  value: "Boots safely in Paused state",
                },
              ]}
            />
            {restartError ? (
              <Notice title="Restart failed" tone="danger">
                {restartError}
              </Notice>
            ) : null}
            <Inline justify="between" align="center" gap={12} wrap>
              <Text variant="meta">
                {canManagedRestart
                  ? "Restarting brings the daemon back online in Paused state so you can inspect everything before resuming."
                  : "Restart run-company locally, then reconnect to inspect state or resume operations."}
              </Text>
              <Button
                emphasis={canManagedRestart ? "filled" : "soft"}
                tone={canManagedRestart ? "brand" : "neutral"}
                size="compact"
                shape="pill"
                pending={restartingEngine}
                pendingLabel="Starting engine…"
                onClick={handleRestartOrReconnect}
              >
                {canManagedRestart ? "Restart Engine (Paused)" : "Reconnect"}
              </Button>
            </Inline>
          </Stack>
        </div>
      </div>
    );
  }

  return (
    <>
      <PrivacyShield active={isShieldActive} restoreFocusRef={restoreFocusRef} />

      {!isShieldActive ? (
        <SidebarLayout
          label="Sourdough Board Client"
          navigation={<AppSidebar />}
          width="13rem"
          compactAt={860}
          variant="flat"
          collapse="hide"
        >
          <AppTopbar
            commandOpen={commandOpen}
            onOpenCommand={handleOpenCommand}
            onCommandOpenChange={handleCommandOpenChange}
            onRequestLock={handleRequestLock}
          />

          <div className="sd-main-wrap">
            <main className="sd-main">
              {linkState === "stale" ? (
                <Notice
                  title="Live connection interrupted — showing last known snapshot"
                  tone="warning"
                  urgent
                  action={
                    <Button
                      emphasis="soft"
                      size="compact"
                      shape="pill"
                      onClick={() => {
                        void forceRefresh();
                      }}
                    >
                      Reconnect
                    </Button>
                  }
                >
                  {lastError ?? "Mutating controls are locked fail-closed until the local daemon reconnects."}
                </Notice>
              ) : null}

              {linkState === "live" && isAnyPaused ? (
                <Notice
                  title="Operational restrictions are currently active"
                  tone="warning"
                  action={
                    <Button
                      emphasis="quiet"
                      size="compact"
                      shape="pill"
                      onClick={() => navigate("/controls")}
                    >
                      Inspect Controls
                    </Button>
                  }
                >
                  Affected operations remain gated while unrestricted company work continues undisturbed.
                </Notice>
              ) : null}

              {linkState !== "unauthorized" ? <SinceLastVisitBanner /> : null}

              {linkState !== "unauthorized" ? <CommandOutboxPanel /> : null}

              {linkState === "unauthorized" ? (
                <div data-agent-hidden="">
                  <Result
                    title="Session access revoked or unauthorized"
                    action={
                      <Button
                        emphasis="soft"
                        shape="pill"
                        onClick={() => {
                          void forceRefresh();
                        }}
                      >
                        Retry Session
                      </Button>
                    }
                  >
                    {lastError ?? "Reload from the authenticated local client-web bridge URL."}
                  </Result>
                </div>
              ) : (
                children
              )}
            </main>
          </div>
        </SidebarLayout>
      ) : null}

      {toasts.length > 0 ? (
        <div className="sd-toast-corner" data-agent-hidden="">
          <ToastStack
            label="Board client notifications"
            items={toasts}
            onDismiss={dismissToast}
            presentation="stacked"
          />
        </div>
      ) : null}
    </>
  );
}
