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
  fetchEventsNdjson,
  fetchMeta,
  readLocalPreferencesApi,
  writeLocalPreferencesApi,
} from "../api/client";
import type { AuditEventItem, ControlPlaneMeta } from "../api/types";
import { resolveActiveDomainModules, resolveHomeMode } from "../domains/registry";
import { isMessagesPathname, splitRoute } from "../lib/routes";
import { usePreferences } from "./PreferencesContext";
import { useRouter } from "./RouterContext";

export type LinkState =
  | "connecting"
  | "live"
  | "stale"
  | "unauthorized"
  | "error"
  | "halted";

export interface SystemShutdownInfo {
  commandId: string | null;
  restrictionId: string | null;
  interruptedCount: number;
  reason: string;
  recordedAtNs: number | null;
}

export interface SinceLastVisitSummary {
  fromSeq: number;
  toSeq: number;
  totalEvents: number;
  newApprovals: number;
  newFills: number;
  newRestrictions: number;
  ceoReplies: number;
}

interface NativeNotifyPayload {
  title: string;
  body: string;
  category: "approval" | "restriction" | "daemon_error";
  route: string;
}

function postNativeNotification(payload: NativeNotifyPayload): void {
  try {
    const wk = (
      window as unknown as {
        webkit?: {
          messageHandlers?: {
            sdNotify?: { postMessage?: (msg: NativeNotifyPayload) => void };
          };
        };
      }
    ).webkit;
    wk?.messageHandlers?.sdNotify?.postMessage?.(payload);
  } catch {
    // Ignore when running outside native macOS WebKit host.
  }
}

function postNativeShutdown(payload: {
  command_id?: string | null;
  reason: string;
}): boolean {
  try {
    const wk = (
      window as unknown as {
        webkit?: {
          messageHandlers?: {
            sdShutdown?: {
              postMessage?: (msg: {
                command_id?: string | null;
                reason: string;
              }) => void;
            };
          };
        };
      }
    ).webkit;
    if (typeof wk?.messageHandlers?.sdShutdown?.postMessage === "function") {
      wk.messageHandlers.sdShutdown.postMessage(payload);
      return true;
    }
  } catch {
    // Ignore when running outside native macOS WebKit host.
  }
  return false;
}

function isApprovalOpenedEvent(eventType: string): boolean {
  return eventType === "governance.decision_opened";
}

function isRestrictionAppliedEvent(eventType: string): boolean {
  return (
    eventType === "governance.restriction_applied" ||
    eventType === "governance.system_restriction_applied"
  );
}

function isOrderFilledEvent(eventType: string): boolean {
  return eventType.endsWith(".order_filled");
}

function buildEventNotifications(events: AuditEventItem[]): NativeNotifyPayload[] {
  const notifications: NativeNotifyPayload[] = [];
  for (const ev of events) {
    if (isApprovalOpenedEvent(ev.event_type)) {
      notifications.push({
        title: "New Board Approval Required",
        body: `Approval request ${ev.entity_id} is awaiting your decision.`,
        category: "approval",
        route: `/approvals/${encodeURIComponent(ev.entity_id)}`,
      });
    } else if (isRestrictionAppliedEvent(ev.event_type)) {
      notifications.push({
        title: "Operational Restriction Applied",
        body: `Restriction ${ev.entity_id} is now active.`,
        category: "restriction",
        route: "/controls",
      });
    }
  }
  return notifications;
}

const MAX_STARTUP_EVENT_PAGES = 50;

async function fetchEventsRange(
  afterSeq: number,
  upToSeq: number,
  signal?: AbortSignal
): Promise<{ events: AuditEventItem[]; coveredSeq: number }> {
  const collected: AuditEventItem[] = [];
  let cursor = afterSeq;
  for (let page = 0; page < MAX_STARTUP_EVENT_PAGES && cursor < upToSeq; page += 1) {
    const batch = await fetchEventsNdjson(cursor, 0, signal);
    if (signal?.aborted) {
      return { events: collected, coveredSeq: cursor };
    }
    if (batch.length === 0) {
      return { events: collected, coveredSeq: upToSeq };
    }
    let advanced = false;
    for (const ev of batch) {
      if (ev.event_seq <= cursor) continue;
      if (ev.event_seq > upToSeq) {
        return { events: collected, coveredSeq: upToSeq };
      }
      collected.push(ev);
      cursor = ev.event_seq;
      advanced = true;
    }
    if (!advanced) break;
  }
  return { events: collected, coveredSeq: cursor };
}

export interface ControlPlaneContextValue {
  meta: ControlPlaneMeta | null;
  metaReady: boolean;
  linkState: LinkState;
  lastError: string | null;
  shutdownInfo: SystemShutdownInfo | null;
  enterSystemShutdown: (info: SystemShutdownInfo) => void;
  refreshSeq: number;
  lastEventSeq: number;
  recentEventTypes: string[];
  unreadCeoReply: boolean;
  sinceLastVisit: SinceLastVisitSummary | null;
  dismissSinceLastVisit: () => void;
  getLastSeenSeq: (companyId: string, principalId?: string | null) => number;
  markSeenSeq: (
    companyId: string,
    principalId: string | null | undefined,
    seq: number
  ) => void;
  markMessagesVisited: (seq: number) => void;
  reportApiError: (err: unknown) => void;
  forceRefresh: () => Promise<boolean>;
  loadMeta: (
    signal?: AbortSignal,
    opts?: { retryTransientNetwork?: boolean }
  ) => Promise<ControlPlaneMeta | null>;
  bumpRefresh: () => void;
  clearData: (reason: string, state?: LinkState) => void;
  subscribeSessionClear: (listener: () => void) => () => void;
}

const ControlPlaneContext = createContext<ControlPlaneContextValue | null>(null);

function lastSeenStorageKey(companyId: string, principalId?: string | null): string {
  return `sd.lastSeenSeq.${companyId}.${principalId || "unbound"}`;
}

function lastMessagesStorageKey(companyId: string, principalId?: string | null): string {
  return `sd.lastMessagesSeq.${companyId}.${principalId || "unbound"}`;
}

function readStoredSeq(key: string): number {
  try {
    const raw = window.localStorage.getItem(key);
    if (!raw) return 0;
    const parsed = Number.parseInt(raw, 10);
    return Number.isSafeInteger(parsed) && parsed >= 0 ? parsed : 0;
  } catch {
    return 0;
  }
}

function writeStoredSeq(key: string, seq: number): void {
  if (!Number.isFinite(seq) || seq < 0) return;
  try {
    window.localStorage.setItem(key, String(Math.floor(seq)));
  } catch {
    // Ignore storage failures in restricted contexts.
  }
}

export const IDLE_META_REFRESH_MS = 6000;

export function ControlPlaneProvider({
  children,
  onClearCache,
  idleMetaRefreshMs = IDLE_META_REFRESH_MS,
}: {
  children: ReactNode;
  onClearCache?: () => void;
  idleMetaRefreshMs?: number;
}) {
  const {
    routePathname,
    routeSearchParams,
    routeRef,
    navigate,
    clearPendingAskContextDirect,
  } = useRouter();

  const {
    hydrateFromHost,
    notificationsEnabled,
    sinceLastVisitDismissedSeq,
    setSinceLastVisitDismissedSeq,
  } = usePreferences();

  const [meta, setMeta] = useState<ControlPlaneMeta | null>(null);
  const [metaReady, setMetaReady] = useState(false);
  const [linkState, setLinkState] = useState<LinkState>("connecting");
  const [lastError, setLastError] = useState<string | null>(null);
  const [shutdownInfo, setShutdownInfo] = useState<SystemShutdownInfo | null>(null);
  const shutdownInfoRef = useRef<SystemShutdownInfo | null>(null);
  shutdownInfoRef.current = shutdownInfo;
  const nativeShutdownPostedRef = useRef(false);
  const [refreshSeq, setRefreshSeq] = useState(0);
  const [lastEventSeq, setLastEventSeq] = useState(0);
  const [recentEventTypes, setRecentEventTypes] = useState<string[]>([]);
  const [unreadCeoReply, setUnreadCeoReply] = useState(false);
  const [sinceLastVisit, setSinceLastVisit] = useState<SinceLastVisitSummary | null>(null);
  const sinceLastVisitRef = useRef<SinceLastVisitSummary | null>(sinceLastVisit);
  sinceLastVisitRef.current = sinceLastVisit;

  const incarnationRef = useRef<string | null>(null);
  const companyIdRef = useRef<string | null>(null);
  const storeKeyRef = useRef<string | null>(null);
  const principalIdRef = useRef<string | null | undefined>(undefined);
  const lastSeqRef = useRef<number>(0);
  const linkStateRef = useRef<LinkState>(linkState);
  linkStateRef.current = linkState;
  const metaReadyRef = useRef(metaReady);
  metaReadyRef.current = metaReady;
  const notificationsEnabledRef = useRef(notificationsEnabled);
  notificationsEnabledRef.current = notificationsEnabled;
  const dismissedSeqRef = useRef(sinceLastVisitDismissedSeq);
  dismissedSeqRef.current = sinceLastVisitDismissedSeq;
  const lastNotifiedDaemonErrorRef = useRef<string | null>(null);
  const latestDaemonErrorRef = useRef<string | null>(null);
  const prefsHydratedScopeRef = useRef<string | null>(null);
  const pendingNotificationsRef = useRef<NativeNotifyPayload[]>([]);
  const startupMsgCheckedRef = useRef<string | null>(null);
  const prevBootstrapLockedRef = useRef<boolean | undefined>(undefined);
  const clearListenersRef = useRef<Set<() => void>>(new Set());
  const lastMetaLoadedAtRef = useRef<number>(0);
  const metaInFlightCountRef = useRef<number>(0);

  const subscribeSessionClear = useCallback((listener: () => void) => {
    clearListenersRef.current.add(listener);
    return () => {
      clearListenersRef.current.delete(listener);
    };
  }, []);

  const bumpRefresh = useCallback(() => {
    setRefreshSeq((n) => n + 1);
  }, []);

  const enterSystemShutdown = useCallback((info: SystemShutdownInfo) => {
    if (
      shutdownInfoRef.current !== null &&
      !info.commandId &&
      shutdownInfoRef.current.commandId
    ) {
      return;
    }
    shutdownInfoRef.current = info;
    setShutdownInfo(info);
    setLinkState("halted");
    setLastError(null);
    if (!nativeShutdownPostedRef.current) {
      nativeShutdownPostedRef.current = true;
      postNativeShutdown({
        command_id: info.commandId,
        reason: info.reason,
      });
    }
  }, []);

  const getLastSeenSeq = useCallback(
    (companyId: string, principalId?: string | null): number => {
      if (!companyId) return 0;
      return readStoredSeq(lastSeenStorageKey(companyId, principalId));
    },
    []
  );

  const markSeenSeq = useCallback(
    (companyId: string, principalId: string | null | undefined, seq: number): void => {
      if (!companyId || !Number.isFinite(seq) || seq < 0) return;
      const safe = Math.floor(seq);
      writeStoredSeq(lastSeenStorageKey(companyId, principalId), safe);
      void writeLocalPreferencesApi({ lastSeenSeq: safe });
    },
    []
  );

  const dismissSinceLastVisit = useCallback(() => {
    const ackSeq = sinceLastVisitRef.current?.toSeq ?? lastSeqRef.current;
    const companyId = companyIdRef.current;
    if (companyId && ackSeq > 0) {
      markSeenSeq(companyId, principalIdRef.current, ackSeq);
      setSinceLastVisitDismissedSeq(ackSeq);
    }
    setSinceLastVisit(null);
  }, [markSeenSeq, setSinceLastVisitDismissedSeq]);

  const markMessagesVisited = useCallback((seq: number): void => {
    const companyId = companyIdRef.current;
    if (companyId && Number.isFinite(seq) && seq >= 0) {
      const safe = Math.floor(seq);
      writeStoredSeq(lastMessagesStorageKey(companyId, principalIdRef.current), safe);
      void writeLocalPreferencesApi({ lastMessagesSeq: safe });
    }
    setUnreadCeoReply(false);
  }, []);

  useEffect(() => {
    if (!isMessagesPathname(routePathname)) return;
    const channel = routeSearchParams.get("channel");
    if (channel && channel !== "ceo-direct") return;
    markMessagesVisited(lastSeqRef.current || meta?.event_seq || 0);
  }, [
    routePathname,
    routeSearchParams,
    unreadCeoReply,
    meta?.event_seq,
    markMessagesVisited,
  ]);

  const clearData = useCallback(
    (reason: string, state: LinkState = "unauthorized") => {
      setMeta(null);
      setMetaReady(false);
      setLinkState(state);
      setLastError(reason);
      setRecentEventTypes([]);
      setUnreadCeoReply(false);
      setSinceLastVisit(null);
      lastNotifiedDaemonErrorRef.current = null;
      latestDaemonErrorRef.current = null;
      prefsHydratedScopeRef.current = null;
      pendingNotificationsRef.current = [];
      startupMsgCheckedRef.current = null;
      lastMetaLoadedAtRef.current = 0;
      clearPendingAskContextDirect();
      onClearCache?.();
      for (const listener of clearListenersRef.current) {
        listener();
      }
    },
    [clearPendingAskContextDirect, onClearCache]
  );

  const reportApiError = useCallback(
    (err: unknown) => {
      if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
        clearData(err.message, "unauthorized");
      }
    },
    [clearData]
  );

  const maybeNotifyDaemonError = useCallback((daemonErr: string | null) => {
    if (
      daemonErr &&
      daemonErr !== lastNotifiedDaemonErrorRef.current &&
      notificationsEnabledRef.current
    ) {
      lastNotifiedDaemonErrorRef.current = daemonErr;
      postNativeNotification({
        title: "Sourdough Daemon Error",
        body: daemonErr.slice(0, 160),
        category: "daemon_error",
        route: "/daemon",
      });
    } else if (!daemonErr) {
      lastNotifiedDaemonErrorRef.current = null;
    }
  }, []);

  const loadMeta = useCallback(
    async (signal?: AbortSignal, opts?: { retryTransientNetwork?: boolean }) => {
      if (shutdownInfoRef.current !== null) return null;
      metaInFlightCountRef.current += 1;
      try {
        const nextMeta = await fetchMeta(signal, opts);
        if (signal?.aborted || shutdownInfoRef.current !== null) return null;
        const nextPrincipal = nextMeta.board_access.principal_id;
        if (
          (companyIdRef.current !== null &&
            companyIdRef.current !== nextMeta.company_id) ||
          (storeKeyRef.current !== null &&
            storeKeyRef.current !== nextMeta.store_key) ||
          (principalIdRef.current !== undefined &&
            principalIdRef.current !== null &&
            principalIdRef.current !== nextPrincipal)
        ) {
          clearData(
            "Company, store, or Board principal scope changed; cleared session data.",
            "unauthorized"
          );
          return null;
        }
        companyIdRef.current = nextMeta.company_id;
        storeKeyRef.current = nextMeta.store_key;
        principalIdRef.current = nextPrincipal;
        incarnationRef.current = nextMeta.service_incarnation_id;
        lastSeqRef.current = Math.max(lastSeqRef.current, nextMeta.event_seq);
        lastMetaLoadedAtRef.current = Date.now();
        setLastEventSeq(lastSeqRef.current);
        setMeta(nextMeta);
        setLinkState("live");
        setLastError(null);
        setMetaReady(true);

        const nextDaemonErr = nextMeta.resident_health?.last_error?.trim() || null;
        latestDaemonErrorRef.current = nextDaemonErr;

        const scopeKey = `${nextMeta.company_id}:${nextPrincipal ?? "unbound"}`;
        if (prefsHydratedScopeRef.current === scopeKey) {
          maybeNotifyDaemonError(nextDaemonErr);
        }

        if (startupMsgCheckedRef.current !== scopeKey) {
          startupMsgCheckedRef.current = scopeKey;
          void readLocalPreferencesApi(signal).then((hostPrefs) => {
            if (signal?.aborted) return;
            if (hostPrefs) {
              if (typeof hostPrefs.notificationsEnabled === "boolean") {
                notificationsEnabledRef.current = hostPrefs.notificationsEnabled;
              }
              hydrateFromHost(hostPrefs);
            }
            prefsHydratedScopeRef.current = scopeKey;
            const bufferedNotifications = pendingNotificationsRef.current.splice(0);
            if (notificationsEnabledRef.current) {
              for (const payload of bufferedNotifications) {
                postNativeNotification(payload);
              }
            }
            maybeNotifyDaemonError(latestDaemonErrorRef.current);
            const hostLastMsg =
              typeof hostPrefs?.lastMessagesSeq === "number" ? hostPrefs.lastMessagesSeq : 0;
            const localLastMsg = readStoredSeq(
              lastMessagesStorageKey(nextMeta.company_id, nextPrincipal)
            );
            const savedMsgSeq = Math.max(hostLastMsg, localLastMsg);
            if (savedMsgSeq > 0 && savedMsgSeq < nextMeta.event_seq) {
              void fetchEventsRange(savedMsgSeq, nextMeta.event_seq, signal)
                .then(({ events }) => {
                  if (signal?.aborted) return;
                  if (events.some((e) => e.event_type === "ceo.message_replied")) {
                    const sp = splitRoute(routeRef.current);
                    const ch = new URLSearchParams(
                      sp.search.startsWith("?") ? sp.search.slice(1) : sp.search
                    ).get("channel");
                    if (isMessagesPathname(sp.pathname) && (!ch || ch === "ceo-direct")) {
                      markMessagesVisited(nextMeta.event_seq);
                    } else {
                      setUnreadCeoReply(true);
                    }
                  }
                })
                .catch(() => undefined);
            }

            const hostLastSeen =
              typeof hostPrefs?.lastSeenSeq === "number" ? hostPrefs.lastSeenSeq : 0;
            const localLastSeen = readStoredSeq(
              lastSeenStorageKey(nextMeta.company_id, nextPrincipal)
            );
            const savedSeenSeq = Math.max(hostLastSeen, localLastSeen);
            const hostDismissed =
              typeof hostPrefs?.sinceLastVisitDismissedSeq === "number"
                ? hostPrefs.sinceLastVisitDismissedSeq
                : 0;
            const effectiveDismissed = Math.max(hostDismissed, dismissedSeqRef.current);
            if (
              savedSeenSeq > 0 &&
              savedSeenSeq < nextMeta.event_seq &&
              effectiveDismissed < nextMeta.event_seq
            ) {
              void fetchEventsRange(savedSeenSeq, nextMeta.event_seq, signal)
                .then(({ events, coveredSeq }) => {
                  if (signal?.aborted || events.length === 0) return;
                  let newApprovals = 0;
                  let newFills = 0;
                  let newRestrictions = 0;
                  let ceoReplies = 0;
                  for (const ev of events) {
                    if (isApprovalOpenedEvent(ev.event_type)) newApprovals += 1;
                    else if (isOrderFilledEvent(ev.event_type)) newFills += 1;
                    else if (isRestrictionAppliedEvent(ev.event_type)) {
                      newRestrictions += 1;
                    } else if (ev.event_type === "ceo.message_replied") {
                      ceoReplies += 1;
                    }
                  }
                  setSinceLastVisit({
                    fromSeq: savedSeenSeq,
                    toSeq: coveredSeq,
                    totalEvents: events.length,
                    newApprovals,
                    newFills,
                    newRestrictions,
                    ceoReplies,
                  });
                })
                .catch(() => undefined);
            } else if (savedSeenSeq === 0 && nextMeta.event_seq > 0) {
              markSeenSeq(nextMeta.company_id, nextPrincipal, nextMeta.event_seq);
            }
          });
        }

        return nextMeta;
      } catch (err) {
        if (signal?.aborted) return null;
        if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
          clearData(err.message, "unauthorized");
          return null;
        }
        setLinkState((prev) => (prev === "unauthorized" ? "unauthorized" : "stale"));
        setLastError(err instanceof Error ? err.message : "Control plane unreachable");
        return null;
      } finally {
        metaInFlightCountRef.current = Math.max(0, metaInFlightCountRef.current - 1);
      }
    },
    [clearData, hydrateFromHost, markMessagesVisited, markSeenSeq, maybeNotifyDaemonError, routeRef]
  );

  // Redirect away from /bootstrap once bootstrap_locked clears.
  useEffect(() => {
    const prevLocked = prevBootstrapLockedRef.current;
    const isLocked = meta?.board_access.bootstrap_locked;
    prevBootstrapLockedRef.current = isLocked;
    if (
      isLocked === false &&
      (prevLocked === true || prevLocked === undefined) &&
      splitRoute(routeRef.current).pathname === "/bootstrap"
    ) {
      const homeMode = resolveHomeMode(resolveActiveDomainModules(meta?.active_domains));
      navigate(homeMode === "core_only" ? "/agents" : "/", { replace: true });
    }
  }, [meta?.board_access.bootstrap_locked, meta?.active_domains, navigate, routeRef]);

  // Initial metadata bootstrap with transient retry backoff.
  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    const retryTimers: number[] = [];

    const waitRetry = (ms: number) =>
      new Promise<void>((resolve) => {
        const id = window.setTimeout(resolve, ms);
        retryTimers.push(id);
      });

    const shouldStopRetry = () =>
      !active ||
      controller.signal.aborted ||
      linkStateRef.current === "unauthorized" ||
      metaReadyRef.current;

    void (async () => {
      let loaded = await loadMeta(controller.signal, { retryTransientNetwork: true });
      const retryDelays = [300, 800, 1600];
      for (let i = 0; !loaded && i < retryDelays.length; i += 1) {
        if (shouldStopRetry()) break;
        await waitRetry(retryDelays[i]);
        if (shouldStopRetry()) break;
        loaded = await loadMeta(controller.signal, { retryTransientNetwork: true });
      }
    })();

    return () => {
      active = false;
      controller.abort();
      for (const id of retryTimers) {
        window.clearTimeout(id);
      }
    };
  }, [loadMeta]);

  // Coalesced NDJSON /api/v1/events long-poll stream (waits for initial meta load).
  useEffect(() => {
    if (!metaReady || shutdownInfo !== null) return;
    let active = true;
    const controller = new AbortController();
    let coalesceTimer: number | null = null;
    let settleTimer: number | null = null;
    let pendingWaitResolve: (() => void) | null = null;

    const waitMsDelay = (ms: number) =>
      new Promise<void>((resolve) => {
        if (!active) {
          resolve();
          return;
        }
        pendingWaitResolve = resolve;
        settleTimer = window.setTimeout(() => {
          settleTimer = null;
          pendingWaitResolve = null;
          resolve();
        }, ms);
      });

    const cancelPendingWait = () => {
      if (settleTimer !== null) {
        window.clearTimeout(settleTimer);
        settleTimer = null;
      }
      if (pendingWaitResolve) {
        const resolve = pendingWaitResolve;
        pendingWaitResolve = null;
        resolve();
      }
    };

    const shutdown = () => {
      active = false;
      controller.abort();
      cancelPendingWait();
      if (coalesceTimer !== null) {
        window.clearTimeout(coalesceTimer);
        coalesceTimer = null;
      }
    };

    const onVisibilityChange = () => {
      if (
        !active ||
        controller.signal.aborted ||
        document.visibilityState !== "visible" ||
        metaInFlightCountRef.current > 0
      ) {
        return;
      }
      if (Date.now() - lastMetaLoadedAtRef.current >= idleMetaRefreshMs) {
        void loadMeta(controller.signal);
      }
    };

    window.addEventListener("pagehide", shutdown);
    document.addEventListener("visibilitychange", onVisibilityChange);

    async function loop() {
      let waitMs = 0;
      while (active) {
        try {
          const events = await fetchEventsNdjson(
            lastSeqRef.current,
            waitMs,
            controller.signal
          );
          if (!active) break;
          if (events.length > 0) {
            const maxSeq = events[events.length - 1].event_seq;
            lastSeqRef.current = Math.max(lastSeqRef.current, maxSeq);
            setLastEventSeq(lastSeqRef.current);
            setRecentEventTypes(events.map((e) => e.event_type));
            const shutdownEvent = events.find(
              (e) => e.event_type === "governance.emergency_shutdown_initiated"
            );
            if (shutdownEvent) {
              enterSystemShutdown({
                commandId: null,
                restrictionId: null,
                interruptedCount: 0,
                reason: "Emergency kill switch initiated",
                recordedAtNs: shutdownEvent.recorded_at_ns,
              });
              shutdown();
              break;
            }
            const ceoReplies = events.filter(
              (e) => e.event_type === "ceo.message_replied"
            );
            if (ceoReplies.length > 0) {
              const sp = splitRoute(routeRef.current);
              const ch = new URLSearchParams(
                sp.search.startsWith("?") ? sp.search.slice(1) : sp.search
              ).get("channel");
              if (isMessagesPathname(sp.pathname) && (!ch || ch === "ceo-direct")) {
                markMessagesVisited(ceoReplies[ceoReplies.length - 1].event_seq);
              } else {
                setUnreadCeoReply(true);
              }
            }
            const liveNotifications = buildEventNotifications(events);
            if (liveNotifications.length > 0) {
              const currentScopeKey = `${companyIdRef.current ?? ""}:${principalIdRef.current ?? "unbound"}`;
              if (prefsHydratedScopeRef.current !== currentScopeKey) {
                pendingNotificationsRef.current.push(...liveNotifications);
              } else if (notificationsEnabledRef.current) {
                for (const payload of liveNotifications) {
                  postNativeNotification(payload);
                }
              }
            }
            if (coalesceTimer !== null) {
              window.clearTimeout(coalesceTimer);
            }
            coalesceTimer = window.setTimeout(() => {
              if (!active) return;
              void loadMeta(controller.signal);
              setRefreshSeq((n) => n + 1);
            }, 150);
          } else if (linkStateRef.current === "stale") {
            await loadMeta(controller.signal);
          } else if (
            (typeof document === "undefined" ||
              document.visibilityState !== "hidden") &&
            Date.now() - lastMetaLoadedAtRef.current >= idleMetaRefreshMs
          ) {
            await loadMeta(controller.signal);
          }
          if (waitMs === 0) {
            waitMs = 3000;
            await waitMsDelay(400);
            if (!active) break;
          }
        } catch (err) {
          if (!active || controller.signal.aborted || shutdownInfoRef.current !== null) break;
          if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
            clearData(err.message, "unauthorized");
            break;
          }
          setLinkState("stale");
          setLastError(err instanceof Error ? err.message : "Live event stream disconnected");
          await waitMsDelay(1500);
          if (active) {
            await loadMeta(controller.signal);
          }
        }
      }
    }

    void loop();
    return () => {
      window.removeEventListener("pagehide", shutdown);
      document.removeEventListener("visibilitychange", onVisibilityChange);
      shutdown();
    };
  }, [
    clearData,
    enterSystemShutdown,
    idleMetaRefreshMs,
    loadMeta,
    markMessagesVisited,
    metaReady,
    routeRef,
    shutdownInfo,
  ]);

  const forceRefresh = useCallback(async (): Promise<boolean> => {
    const loaded = await loadMeta();
    setRefreshSeq((n) => n + 1);
    return loaded !== null;
  }, [loadMeta]);

  const value = useMemo<ControlPlaneContextValue>(
    () => ({
      meta,
      metaReady,
      linkState,
      lastError,
      shutdownInfo,
      enterSystemShutdown,
      refreshSeq,
      lastEventSeq,
      recentEventTypes,
      unreadCeoReply,
      sinceLastVisit,
      dismissSinceLastVisit,
      getLastSeenSeq,
      markSeenSeq,
      markMessagesVisited,
      reportApiError,
      forceRefresh,
      loadMeta,
      bumpRefresh,
      clearData,
      subscribeSessionClear,
    }),
    [
      meta,
      metaReady,
      linkState,
      lastError,
      shutdownInfo,
      enterSystemShutdown,
      refreshSeq,
      lastEventSeq,
      recentEventTypes,
      unreadCeoReply,
      sinceLastVisit,
      dismissSinceLastVisit,
      getLastSeenSeq,
      markSeenSeq,
      markMessagesVisited,
      reportApiError,
      forceRefresh,
      loadMeta,
      bumpRefresh,
      clearData,
      subscribeSessionClear,
    ]
  );

  return (
    <ControlPlaneContext.Provider value={value}>{children}</ControlPlaneContext.Provider>
  );
}

export function useControlPlane(): ControlPlaneContextValue {
  const ctx = useContext(ControlPlaneContext);
  if (!ctx) {
    throw new Error("useControlPlane must be used inside ControlPlaneProvider");
  }
  return ctx;
}
