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
import {
  ApiError,
  deletePendingOutboxApi,
  lookupCommandReceiptApi,
  readPendingOutboxApi,
  submitCommandApi,
  writePendingOutboxApi,
} from "../api/client";
import type {
  CommandLifecycle,
  CommandReceiptResponse,
  LocalCommandIntent,
} from "../api/types";
import { useControlPlane } from "./ControlPlaneContext";
import { usePreferences } from "./PreferencesContext";
import { useRouter } from "./RouterContext";

export interface CommandOutboxState {
  lifecycle: CommandLifecycle;
  intent: LocalCommandIntent | null;
  receipt: CommandReceiptResponse | null;
  errorMessage: string | null;
  quarantineNotice: string | null;
}

export const IDLE_OUTBOX_STATE: CommandOutboxState = {
  lifecycle: "idle",
  intent: null,
  receipt: null,
  errorMessage: null,
  quarantineNotice: null,
};

export interface OutboxContextValue {
  outbox: CommandOutboxState;
  controlsLocked: boolean;
  canWrite: boolean;
  dispatchCommand: (intent: LocalCommandIntent) => Promise<CommandLifecycle>;
  lookupUnknownCommand: () => Promise<void>;
  retryNotFoundCommand: () => Promise<void>;
  discardPendingCommand: () => Promise<void>;
  dismissFinalOutbox: () => void;
}

const OutboxContext = createContext<OutboxContextValue | null>(null);

export function OutboxProvider({
  children,
  acceptedPollDelayMs = 1500,
}: {
  children: ReactNode;
  acceptedPollDelayMs?: number;
}) {
  const { hostLocked } = usePreferences();
  const { subscribePathChange } = useRouter();
  const {
    meta,
    metaReady,
    linkState,
    enterSystemShutdown,
    loadMeta,
    bumpRefresh,
    clearData,
    subscribeSessionClear,
  } = useControlPlane();

  const [outbox, setOutbox] = useState<CommandOutboxState>(IDLE_OUTBOX_STATE);
  const [recoveredSessionKey, setRecoveredSessionKey] = useState<string | null>(null);
  const [recoveryRetryTick, setRecoveryRetryTick] = useState<number>(0);
  const submittingRef = useRef<boolean>(false);
  const outboxRef = useRef<CommandOutboxState>(outbox);
  outboxRef.current = outbox;
  const lookupEpochRef = useRef<number>(0);
  const lookupAbortRef = useRef<AbortController | null>(null);

  const invalidateLookups = useCallback(() => {
    lookupEpochRef.current += 1;
    if (lookupAbortRef.current) {
      lookupAbortRef.current.abort();
      lookupAbortRef.current = null;
    }
  }, []);

  useEffect(() => {
    return () => {
      invalidateLookups();
    };
  }, [invalidateLookups]);

  const sessionKey =
    metaReady && meta
      ? `${meta.company_id}:${meta.store_key}:${meta.service_incarnation_id}`
      : null;

  // Clear "applied" confirmation banner on pathname changes.
  useEffect(() => {
    return subscribePathChange(() => {
      setOutbox((prev) => (prev.lifecycle === "applied" ? IDLE_OUTBOX_STATE : prev));
    });
  }, [subscribePathChange]);

  // Reset outbox when control plane session clears.
  useEffect(() => {
    return subscribeSessionClear(() => {
      invalidateLookups();
      setRecoveredSessionKey(null);
      setOutbox(IDLE_OUTBOX_STATE);
    });
  }, [invalidateLookups, subscribeSessionClear]);

  // Pending outbox recovery keyed strictly by primitive sessionKey so same-session
  // metadata refreshes never cancel an in-flight readPendingOutboxApi() call, and only
  // marking recovery complete after the pending response has been processed.
  useEffect(() => {
    if (!sessionKey || recoveredSessionKey === sessionKey) return;

    let active = true;
    let retryTimer: number | null = null;
    void (async () => {
      try {
        const pendingInfo = await readPendingOutboxApi();
        if (!active) return;
        if (pendingInfo.quarantined_stale) {
          setOutbox({
            lifecycle: "idle",
            intent: null,
            receipt: null,
            errorMessage: null,
            quarantineNotice:
              pendingInfo.notice ??
              "A stale pending command file from another session was quarantined.",
          });
          setRecoveredSessionKey(sessionKey);
          return;
        }
        if (pendingInfo.pending) {
          const rec = pendingInfo.receipt;
          if (!rec) {
            setOutbox({
              lifecycle: "unknown",
              intent: pendingInfo.pending,
              receipt: null,
              errorMessage:
                "Reconnected with an unconfirmed request. Check its status before retrying.",
              quarantineNotice: null,
            });
          } else if (rec.status === "not_found") {
            setOutbox({
              lifecycle: "not_found_retry_choice",
              intent: pendingInfo.pending,
              receipt: rec,
              errorMessage: "No matching command receipt was found on the daemon.",
              quarantineNotice: null,
            });
          } else if (rec.state === "applied") {
            try {
              await deletePendingOutboxApi();
              if (!active) return;
              setOutbox({
                lifecycle: "applied",
                intent: pendingInfo.pending,
                receipt: rec,
                errorMessage: null,
                quarantineNotice: null,
              });
            } catch {
              if (!active) return;
              setOutbox({
                lifecycle: "unknown",
                intent: pendingInfo.pending,
                receipt: rec,
                errorMessage: "Applied on daemon, but failed to clear local pending file.",
                quarantineNotice: null,
              });
            }
          } else if (rec.state === "denied") {
            await deletePendingOutboxApi().catch(() => undefined);
            if (!active) return;
            setOutbox({
              lifecycle: "denied",
              intent: pendingInfo.pending,
              receipt: rec,
              errorMessage: rec.denial_code ?? "Denied",
              quarantineNotice: null,
            });
          } else {
            setOutbox({
              lifecycle: "accepted",
              intent: pendingInfo.pending,
              receipt: rec,
              errorMessage: null,
              quarantineNotice: null,
            });
          }
        }
        setRecoveredSessionKey(sessionKey);
      } catch {
        // Keep session unrecovered on transient read failure and retry cleanly.
        if (!active) return;
        retryTimer = window.setTimeout(() => {
          setRecoveryRetryTick((n) => n + 1);
        }, 500);
      }
    })();

    return () => {
      active = false;
      if (retryTimer !== null) {
        window.clearTimeout(retryTimer);
      }
    };
  }, [sessionKey, recoveredSessionKey, recoveryRetryTick]);

  const dispatchCommand = useCallback(
    async (intent: LocalCommandIntent): Promise<CommandLifecycle> => {
      if (submittingRef.current) return outboxRef.current.lifecycle;
      invalidateLookups();
      submittingRef.current = true;
      try {
        setOutbox({
          lifecycle: "submitting",
          intent,
          receipt: null,
          errorMessage: null,
          quarantineNotice: null,
        });

        // Persist pending intent BEFORE wire transmission so mid-flight drops recover cleanly.
        try {
          await writePendingOutboxApi(intent);
        } catch (err) {
          setOutbox({
            lifecycle: "denied",
            intent,
            receipt: null,
            errorMessage:
              err instanceof Error
                ? `Failed to record local pending guard: ${err.message}`
                : "Failed to record local pending guard",
            quarantineNotice: null,
          });
          return "denied";
        }

        try {
          const receipt = await submitCommandApi(intent);
          if (receipt.state === "applied") {
            if (intent.command_type === "emergency_shutdown") {
              await deletePendingOutboxApi().catch(() => undefined);
              setOutbox(IDLE_OUTBOX_STATE);
              const res = receipt.result ?? {};
              enterSystemShutdown({
                commandId: receipt.command_id,
                restrictionId:
                  typeof res.restriction_id === "string"
                    ? res.restriction_id
                    : typeof intent.preconditions.restriction_id === "string"
                      ? intent.preconditions.restriction_id
                      : null,
                interruptedCount:
                  typeof res.interrupted_count === "number"
                    ? res.interrupted_count
                    : 0,
                reason:
                  typeof res.reason === "string"
                    ? res.reason
                    : typeof intent.payload.reason === "string"
                      ? intent.payload.reason
                      : "Board emergency kill switch",
                recordedAtNs: receipt.recorded_at_ns ?? null,
              });
              return "applied";
            }
            try {
              await deletePendingOutboxApi();
            } catch {
              setOutbox({
                lifecycle: "unknown",
                intent,
                receipt,
                errorMessage: "Command applied, but clearing local pending file failed.",
                quarantineNotice: null,
              });
              return "unknown";
            }
            setOutbox({
              lifecycle: "applied",
              intent,
              receipt,
              errorMessage: null,
              quarantineNotice: null,
            });
            await loadMeta();
            bumpRefresh();
            return "applied";
          }
          if (receipt.state === "denied") {
            await deletePendingOutboxApi().catch(() => undefined);
            setOutbox({
              lifecycle: "denied",
              intent,
              receipt,
              errorMessage:
                receipt.denial_code === "conflicting_revision"
                  ? "State changed before your action was applied (conflicting_revision). Review the updated values and decide again."
                  : `Denied: ${receipt.denial_code ?? receipt.disposition ?? "rejected"}`,
              quarantineNotice: null,
            });
            await loadMeta();
            bumpRefresh();
            return "denied";
          }
          setOutbox({
            lifecycle: "accepted",
            intent,
            receipt,
            errorMessage: null,
            quarantineNotice: null,
          });
          return "accepted";
        } catch (err) {
          if (err instanceof ApiError && err.status >= 400 && err.status < 500) {
            await deletePendingOutboxApi().catch(() => undefined);
            if (err.status === 401) {
              clearData(err.message, "unauthorized");
              return "denied";
            }
            setOutbox({
              lifecycle: "denied",
              intent,
              receipt: null,
              errorMessage: err.message,
              quarantineNotice: null,
            });
            return "denied";
          }
          // Transport timeout / 5xx -> request outcome is unknown; retain board-pending file!
          setOutbox({
            lifecycle: "unknown",
            intent,
            receipt: null,
            errorMessage:
              err instanceof Error
                ? `Connection interrupted after send (${err.message}). Check original request before retrying.`
                : "Outcome unknown. Check original request before retrying.",
            quarantineNotice: null,
          });
          return "unknown";
        }
      } finally {
        submittingRef.current = false;
      }
    },
    [bumpRefresh, clearData, enterSystemShutdown, invalidateLookups, loadMeta]
  );

  const lookupUnknownCommand = useCallback(async () => {
    const intent = outboxRef.current.intent;
    if (!intent) return;
    invalidateLookups();
    const epoch = lookupEpochRef.current;
    const targetCommandId = intent.command_id;
    const controller = new AbortController();
    lookupAbortRef.current = controller;

    const isStillCurrent = () =>
      !controller.signal.aborted &&
      lookupEpochRef.current === epoch &&
      outboxRef.current.intent?.command_id === targetCommandId;

    try {
      const receipt = await lookupCommandReceiptApi(
        intent.command_id,
        intent.command_type,
        controller.signal
      );
      if (!isStillCurrent()) return;
      if (receipt.status === "not_found" || (!receipt.state && receipt.status !== "found")) {
        setOutbox({
          lifecycle: "not_found_retry_choice",
          intent,
          receipt,
          errorMessage:
            "Original request was not recorded on the daemon. Choose whether to retry the exact original request or discard it.",
          quarantineNotice: null,
        });
        return;
      }
      if (receipt.state === "applied") {
        if (!isStillCurrent()) return;
        try {
          await deletePendingOutboxApi();
        } catch {
          if (!isStillCurrent()) return;
          setOutbox({
            lifecycle: "unknown",
            intent,
            receipt,
            errorMessage: "Applied on daemon, but failed to remove pending file.",
            quarantineNotice: null,
          });
          return;
        }
        if (!isStillCurrent()) return;
        setOutbox({
          lifecycle: "applied",
          intent,
          receipt,
          errorMessage: null,
          quarantineNotice: null,
        });
        await loadMeta();
        bumpRefresh();
      } else if (receipt.state === "denied") {
        if (!isStillCurrent()) return;
        await deletePendingOutboxApi().catch(() => undefined);
        if (!isStillCurrent()) return;
        setOutbox({
          lifecycle: "denied",
          intent,
          receipt,
          errorMessage: receipt.denial_code ?? "Denied",
          quarantineNotice: null,
        });
        await loadMeta();
        bumpRefresh();
      } else {
        setOutbox({
          lifecycle: "accepted",
          intent,
          receipt,
          errorMessage: null,
          quarantineNotice: null,
        });
      }
    } catch (err) {
      if (!isStillCurrent()) return;
      if (err instanceof ApiError && err.status === 403) {
        await deletePendingOutboxApi().catch(() => undefined);
        if (!isStillCurrent()) return;
        setOutbox({
          lifecycle: "idle",
          intent: null,
          receipt: null,
          errorMessage: null,
          quarantineNotice: "Stale unowned pending receipt returned 403 and was cleared.",
        });
        return;
      }
      setOutbox((prev) => ({
        ...prev,
        lifecycle: "unknown",
        errorMessage:
          err instanceof Error ? err.message : "Could not reach daemon to verify receipt.",
      }));
    } finally {
      if (lookupAbortRef.current === controller) {
        lookupAbortRef.current = null;
      }
    }
  }, [bumpRefresh, invalidateLookups, loadMeta]);

  const retryNotFoundCommand = useCallback(async () => {
    const intent = outboxRef.current.intent;
    if (!intent) return;
    await dispatchCommand(intent);
  }, [dispatchCommand]);

  const discardPendingCommand = useCallback(async () => {
    invalidateLookups();
    await deletePendingOutboxApi().catch(() => undefined);
    setOutbox(IDLE_OUTBOX_STATE);
  }, [invalidateLookups]);

  const dismissFinalOutbox = useCallback(() => {
    invalidateLookups();
    setOutbox((prev) =>
      prev.lifecycle === "applied" || prev.lifecycle === "denied" || prev.lifecycle === "idle"
        ? IDLE_OUTBOX_STATE
        : prev
    );
  }, [invalidateLookups]);

  // Automatically poll receipt status while a command is in "accepted" so controls
  // never deadlock if the daemon finishes asynchronously after an initial accepted ack.
  useEffect(() => {
    if (outbox.lifecycle !== "accepted" || !outbox.intent || linkState !== "live") {
      return;
    }
    let active = true;
    let attempt = 0;
    let timer: number | null = null;
    const activeCommandId = outbox.intent.command_id;

    const scheduleNext = () => {
      if (!active) return;
      const delay = attempt < 4 ? acceptedPollDelayMs : Math.min(acceptedPollDelayMs * 2, 5000);
      timer = window.setTimeout(() => {
        if (!active) return;
        attempt += 1;
        void lookupUnknownCommand().finally(() => {
          if (
            active &&
            outboxRef.current.lifecycle === "accepted" &&
            outboxRef.current.intent?.command_id === activeCommandId &&
            attempt < 60
          ) {
            scheduleNext();
          }
        });
      }, delay);
    };

    scheduleNext();
    return () => {
      active = false;
      if (timer !== null) {
        window.clearTimeout(timer);
      }
    };
  }, [outbox.lifecycle, outbox.intent?.command_id, linkState, acceptedPollDelayMs, lookupUnknownCommand]);

  const recoveryComplete = sessionKey !== null && recoveredSessionKey === sessionKey;

  const controlsLocked =
    linkState !== "live" ||
    hostLocked ||
    !recoveryComplete ||
    outbox.lifecycle === "submitting" ||
    outbox.lifecycle === "unknown" ||
    outbox.lifecycle === "accepted" ||
    outbox.lifecycle === "not_found_retry_choice";

  const canWrite =
    !controlsLocked &&
    meta !== null &&
    !meta.board_access.bootstrap_locked &&
    meta.board_access.role === "board_control";

  const value = useMemo<OutboxContextValue>(
    () => ({
      outbox,
      controlsLocked,
      canWrite,
      dispatchCommand,
      lookupUnknownCommand,
      retryNotFoundCommand,
      discardPendingCommand,
      dismissFinalOutbox,
    }),
    [
      outbox,
      controlsLocked,
      canWrite,
      dispatchCommand,
      lookupUnknownCommand,
      retryNotFoundCommand,
      discardPendingCommand,
      dismissFinalOutbox,
    ]
  );

  return <OutboxContext.Provider value={value}>{children}</OutboxContext.Provider>;
}

export function useOutbox(): OutboxContextValue {
  const ctx = useContext(OutboxContext);
  if (!ctx) {
    throw new Error("useOutbox must be used inside OutboxProvider");
  }
  return ctx;
}
