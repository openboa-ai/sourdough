import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import {
  Button,
  Notice,
  Result,
  SidebarLayout,
  ToastStack,
} from "@openboa/yogurt";
import {
  resolveActiveDomainModules,
  resolveHomeMode,
} from "../../domains/registry";
import { hasOpenOverlay, isEditableElement } from "../../lib/domFocus";
import { newCommandId } from "../../lib/format";
import {
  useControlPlane,
  useOutbox,
  usePreferences,
  useRouter,
} from "../../state/store";
import { CommandOutboxPanel } from "../CommandOutboxPanel";
import { ControlledInlineConfirm } from "../ControlledInlineConfirm";
import { SinceLastVisitBanner } from "../SinceLastVisitBanner";
import { AppSidebar } from "./AppSidebar";
import { AppTopbar, type TopbarControlAction } from "./AppTopbar";
import {
  describeFocusTarget,
  PrivacyShield,
  type SavedFocusTarget,
} from "./PrivacyShield";

export function AppShell({ children }: { children: ReactNode }) {
  const { navigate } = useRouter();
  const { hostLocked, setHostLocked, toasts, dismissToast } = usePreferences();
  const { meta, linkState, lastError, forceRefresh } = useControlPlane();
  const { canWrite, outbox, dispatchCommand } = useOutbox();

  const [commandOpen, setCommandOpen] = useState(false);
  const [controlAction, setControlAction] = useState<TopbarControlAction>(null);
  const gArmedUntilRef = useRef(0);
  const preCommandFocusRef = useRef<SavedFocusTarget | null>(null);
  const restoreFocusRef = useRef<SavedFocusTarget | null>(null);

  const activeModules = resolveActiveDomainModules(meta?.active_domains);
  const homeMode = resolveHomeMode(activeModules);
  const tradingActive = activeModules.some((m) => m.id === "trading");
  const activePauses = meta?.active_pauses ?? [];
  const activeRestrictions = meta?.active_restrictions_count ?? activePauses.length;
  const isAnyPaused =
    meta?.operational_status === "paused" || activeRestrictions > 0;
  const isShieldActive = hostLocked && linkState !== "unauthorized";
  const primaryPause =
    activePauses.find((p) => p.scope_ref === "company:all" && p.active) ??
    activePauses[0] ??
    null;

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

  useEffect(() => {
    const win = window as unknown as { __sdLockScreen?: () => void };
    win.__sdLockScreen = handleRequestLock;
    return () => {
      if (win.__sdLockScreen === handleRequestLock) {
        delete win.__sdLockScreen;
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
      if (
        (event.metaKey || event.ctrlKey) &&
        !event.altKey &&
        event.key.toLowerCase() === "k"
      ) {
        if (hostLocked) {
          event.preventDefault();
          return;
        }
        event.preventDefault();
        setCommandOpen((open) => {
          if (!open) {
            preCommandFocusRef.current = describeFocusTarget(
              document.activeElement
            );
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

      if (isEditableElement(event.target) || hasOpenOverlay()) {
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

  const isTopbarPending =
    (outbox.lifecycle === "submitting" || outbox.lifecycle === "accepted") &&
    (outbox.intent?.command_type === "company.pause" ||
      outbox.intent?.command_type === "company.resume" ||
      outbox.intent?.command_type === "company.emergency_shutdown");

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
            activeControlAction={controlAction}
            onSelectControlAction={setControlAction}
          />

          <div className="sd-main-wrap">
            <main className="sd-main">
              {meta && controlAction ? (
                <ControlledInlineConfirm
                  open
                  surface="inline"
                  pending={isTopbarPending}
                  onCancel={() => setControlAction(null)}
                  decision={
                    controlAction === "resume"
                      ? {
                          id: `topbar-resume-${primaryPause?.restriction_id ?? "all"}`,
                          revision: String(primaryPause?.restriction_revision ?? 1),
                          title: "Resume Whole-Company Operations",
                          consequence:
                            "Releases the active company:all Pause cause via exact revision CAS. Recurring timers recover via coalesce_single (at most 1 catch-up wake).",
                          confirmLabel: "Resume Company",
                          destructive: false,
                          available:
                            (canWrite || isTopbarPending) && Boolean(primaryPause),
                          requireReason: false,
                          defaultReason: "Board verified status and resumed company",
                          whatChanges: [
                            {
                              label: "Pause cause",
                              value: primaryPause
                                ? `${primaryPause.restriction_id} (rev ${primaryPause.restriction_revision}) → released`
                                : "No active pause found",
                            },
                          ],
                          whatStaysUntouched: [
                            {
                              label: "Other active pauses",
                              value: "Competing independent pauses remain enforced",
                            },
                          ],
                          technicalDetails: [
                            { label: "command_type", value: "company.resume" },
                            {
                              label: "pause_id",
                              value: primaryPause?.restriction_id ?? "none",
                            },
                          ],
                        }
                      : controlAction === "emergency_shutdown"
                        ? {
                            id: `topbar-shutdown-${meta.company_id}`,
                            revision: String(meta.event_seq),
                            title: "Emergency Shutdown (company:all)",
                            consequence:
                              "Immediately halts all Agent runs, cancels active running shifts, blocks all Agent Gateway calls, and triggers resident daemon shutdown.",
                            confirmLabel: "Confirm Emergency Shutdown",
                            destructive: true,
                            available: canWrite || isTopbarPending,
                            requireReason: true,
                            defaultReason: "Board emergency shutdown",
                            whatChanges: [
                              {
                                label: "Operational status",
                                value: "company:all → Paused (emergency_shutdown)",
                              },
                              {
                                label: "Active shifts",
                                value: "Running shifts cancelled; LLM spend settled in Ledger",
                              },
                            ],
                            whatStaysUntouched: [
                              {
                                label: "Audit & Ledger",
                                value: "All durable company records preserved",
                              },
                            ],
                            technicalDetails: [
                              { label: "command_type", value: "company.emergency_shutdown" },
                              { label: "scope_ref", value: "company:all" },
                            ],
                          }
                        : {
                            id: `topbar-pause-${meta.company_id}`,
                            revision: String(meta.event_seq),
                            title: "Pause Whole Company (company:all)",
                            consequence:
                              "Halts TriggerRouter, CompanyDispatcher, and ALL Agent Gateway calls unconditionally. Interrupted shifts return to queued cleanly.",
                            confirmLabel: "Confirm Pause Company",
                            destructive: true,
                            available: canWrite || isTopbarPending,
                            requireReason: true,
                            defaultReason: "Board operational pause",
                            whatChanges: [
                              {
                                label: "Operational status",
                                value: "company:all → Paused (board_pause)",
                              },
                              {
                                label: "Active shifts",
                                value: "Interrupted shifts return to queued for safe resume",
                              },
                            ],
                            whatStaysUntouched: [
                              {
                                label: "Queued work & triggers",
                                value: "Parked safely without data loss",
                              },
                            ],
                            technicalDetails: [
                              { label: "command_type", value: "company.pause" },
                              { label: "scope_ref", value: "company:all" },
                            ],
                          }
                  }
                  onConfirm={async ({ reason }) => {
                    if (controlAction === "resume") {
                      if (!primaryPause) return;
                      const lifecycle = await dispatchCommand({
                        company_id: meta.company_id,
                        command_id: newCommandId("resume"),
                        command_type: "company.resume",
                        contract_version: "1",
                        preconditions: {
                          pause_id: primaryPause.restriction_id,
                          expected_revision: primaryPause.restriction_revision,
                        },
                        payload: {
                          pause_id: primaryPause.restriction_id,
                          expected_revision: primaryPause.restriction_revision,
                        },
                        label: `Resume company (${primaryPause.restriction_id})`,
                        sent_ns: Date.now() * 1_000_000,
                      });
                      if (lifecycle === "applied" || lifecycle === "accepted") {
                        setControlAction(null);
                      }
                    } else if (controlAction === "emergency_shutdown") {
                      const lifecycle = await dispatchCommand({
                        company_id: meta.company_id,
                        command_id: newCommandId("shutdown"),
                        command_type: "company.emergency_shutdown",
                        contract_version: "1",
                        preconditions: {},
                        payload: {
                          scope_ref: "company:all",
                          cause_category: "emergency_shutdown",
                          reason,
                        },
                        label: "Emergency Shutdown (company:all)",
                        sent_ns: Date.now() * 1_000_000,
                      });
                      if (lifecycle === "applied" || lifecycle === "accepted") {
                        setControlAction(null);
                      }
                    } else {
                      const lifecycle = await dispatchCommand({
                        company_id: meta.company_id,
                        command_id: newCommandId("pause"),
                        command_type: "company.pause",
                        contract_version: "1",
                        preconditions: {},
                        payload: {
                          scope_ref: "company:all",
                          cause_category: "board_pause",
                          reason,
                        },
                        label: "Pause Company (company:all)",
                        sent_ns: Date.now() * 1_000_000,
                      });
                      if (lifecycle === "applied" || lifecycle === "accepted") {
                        setControlAction(null);
                      }
                    }
                  }}
                />
              ) : null}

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
                  {lastError ??
                    "Mutating controls are locked fail-closed until the local daemon reconnects."}
                </Notice>
              ) : null}

              {linkState === "live" && isAnyPaused ? (
                <Notice
                  title="Whole-company Pause active (company:all)"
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
                  All Agent shifts, triggers, and Gateway calls are unconditionally halted until every active pause cause is released.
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
                    {lastError ??
                      "Reload from the authenticated local client-web bridge URL."}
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
