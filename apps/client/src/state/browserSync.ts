import { useCallback, useEffect, useRef, useSyncExternalStore } from "react";

interface ClockBucket {
  now: number;
  timerId: number | null;
  listeners: Set<() => void>;
}

const clockBuckets = new Map<number, ClockBucket>();
const INITIAL_SERVER_NOW = Date.now();

function getClockBucket(intervalMs: number): ClockBucket {
  const existing = clockBuckets.get(intervalMs);
  if (existing) return existing;
  const bucket: ClockBucket = {
    now: Date.now(),
    timerId: null,
    listeners: new Set(),
  };
  clockBuckets.set(intervalMs, bucket);
  return bucket;
}

function subscribeClock(intervalMs: number, listener: () => void): () => void {
  const bucket = getClockBucket(intervalMs);
  bucket.listeners.add(listener);
  if (bucket.timerId === null && typeof window !== "undefined") {
    bucket.timerId = window.setInterval(() => {
      bucket.now = Date.now();
      for (const cb of bucket.listeners) {
        cb();
      }
    }, intervalMs);
  }
  return () => {
    bucket.listeners.delete(listener);
    if (bucket.listeners.size === 0) {
      if (bucket.timerId !== null && typeof window !== "undefined") {
        window.clearInterval(bucket.timerId);
        bucket.timerId = null;
      }
      clockBuckets.delete(intervalMs);
    }
  };
}

function noopSubscribe(): () => void {
  return () => undefined;
}

function getServerSnapshot(): number {
  return INITIAL_SERVER_NOW;
}

/**
 * React 19 external-store clock subscription shared by interval-driven indicators
 * without view-level useEffect timers.
 */
export function useClockTick(intervalMs: number, enabled = true): number {
  const subscribe = useCallback(
    (listener: () => void) => (enabled ? subscribeClock(intervalMs, listener) : noopSubscribe()),
    [enabled, intervalMs],
  );
  const getSnapshot = useCallback(() => getClockBucket(intervalMs).now, [intervalMs]);
  return useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot);
}

export interface WindowEventOptions {
  enabled?: boolean;
  capture?: boolean;
}

/**
 * Subscribes a typed browser window event listener cleanly inside the state layer.
 */
export function useWindowEvent<K extends keyof WindowEventMap>(
  type: K,
  listener: (event: WindowEventMap[K]) => void,
  options: boolean | WindowEventOptions = true,
): void {
  const enabled = typeof options === "boolean" ? options : (options.enabled ?? true);
  const capture = typeof options === "boolean" ? false : (options.capture ?? false);
  const listenerRef = useRef(listener);
  listenerRef.current = listener;

  useEffect(() => {
    if (!enabled || typeof window === "undefined") return;
    const handler = (event: WindowEventMap[K]) => {
      listenerRef.current(event);
    };
    window.addEventListener(type, handler, capture);
    return () => {
      window.removeEventListener(type, handler, capture);
    };
  }, [type, enabled, capture]);
}

/**
 * Subscribes a custom DOM event listener on window cleanly inside the state layer.
 */
export function useCustomWindowEvent(type: string, listener: () => void, enabled = true): void {
  const listenerRef = useRef(listener);
  listenerRef.current = listener;

  useEffect(() => {
    if (!enabled || typeof window === "undefined") return;
    const handler = () => {
      listenerRef.current();
    };
    window.addEventListener(type, handler);
    return () => {
      window.removeEventListener(type, handler);
    };
  }, [type, enabled]);
}
