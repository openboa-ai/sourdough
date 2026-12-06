import { useCallback, useEffect, useRef, useState } from "react";

export interface HoldToCommitButtonProps {
  label: string;
  holdingLabel?: string;
  pendingLabel?: string;
  tone?: "brand" | "danger";
  durationMs?: number;
  disabled?: boolean;
  onCommit: () => Promise<void> | void;
  className?: string;
}

type HoldState = "idle" | "holding" | "pending" | "error";

/**
 * Async-aware precision hold interlock (1.2s default).
 * Never displays false completion before the server promise resolves; resets cleanly on error.
 */
export function HoldToCommitButton({
  label,
  holdingLabel,
  pendingLabel = "Executing…",
  tone = "brand",
  durationMs = 1200,
  disabled = false,
  onCommit,
  className = "",
}: HoldToCommitButtonProps) {
  const [state, setState] = useState<HoldState>("idle");
  const [progress, setProgress] = useState(0);
  const [hint, setHint] = useState<string | null>(null);
  const rafRef = useRef<number | null>(null);
  const startRef = useRef<number>(0);
  const holdingRef = useRef(false);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (rafRef.current !== null) cancelAnimationFrame(rafRef.current);
    };
  }, []);

  const cancelHold = useCallback((showEarlyHint: boolean) => {
    if (!holdingRef.current) return;
    holdingRef.current = false;
    if (rafRef.current !== null) {
      cancelAnimationFrame(rafRef.current);
      rafRef.current = null;
    }
    setProgress(0);
    setState("idle");
    if (showEarlyHint) {
      setHint(`Hold ${(durationMs / 1000).toFixed(1)}s to confirm`);
    }
  }, [durationMs]);

  useEffect(() => {
    const onWindowBlur = () => cancelHold(false);
    window.addEventListener("blur", onWindowBlur);
    return () => window.removeEventListener("blur", onWindowBlur);
  }, [cancelHold]);

  const executeCommit = useCallback(async () => {
    holdingRef.current = false;
    if (rafRef.current !== null) {
      cancelAnimationFrame(rafRef.current);
      rafRef.current = null;
    }
    setProgress(1);
    setState("pending");
    setHint(null);
    try {
      await onCommit();
      if (mountedRef.current) {
        setProgress(0);
        setState("idle");
      }
    } catch (err) {
      if (mountedRef.current) {
        setProgress(0);
        setState("error");
        setHint(err instanceof Error ? err.message : "Action failed — release and try again.");
      }
    }
  }, [onCommit]);

  const beginHold = useCallback(() => {
    if (disabled || state === "pending" || holdingRef.current) return;
    holdingRef.current = true;
    setHint(null);
    setState("holding");
    startRef.current = performance.now();

    const tick = (now: number) => {
      if (!holdingRef.current || !mountedRef.current) return;
      const elapsed = now - startRef.current;
      const pct = Math.min(1, elapsed / durationMs);
      setProgress(pct);
      if (pct >= 1) {
        void executeCommit();
        return;
      }
      rafRef.current = requestAnimationFrame(tick);
    };
    rafRef.current = requestAnimationFrame(tick);
  }, [disabled, durationMs, executeCommit, state]);

  const remainingSec = Math.max(0.1, ((1 - progress) * durationMs) / 1000).toFixed(1);
  const displayLabel =
    state === "pending"
      ? pendingLabel
      : state === "holding"
        ? holdingLabel ?? `Hold · ${remainingSec}s`
        : label;

  return (
    <div style={{ display: "inline-flex", flexDirection: "column", alignItems: "flex-end", gap: 4 }}>
      <button
        type="button"
        className={`sd-hold-btn ${className}`.trim()}
        data-tone={tone}
        data-state={state}
        data-armed={progress >= 0.45 || state === "pending" ? "true" : "false"}
        disabled={disabled || state === "pending"}
        aria-label={label}
        aria-busy={state === "pending"}
        onPointerDown={(e) => {
          if (e.button !== 0 && e.pointerType === "mouse") return;
          e.currentTarget.setPointerCapture?.(e.pointerId);
          beginHold();
        }}
        onPointerUp={() => cancelHold(true)}
        onPointerLeave={() => cancelHold(false)}
        onPointerCancel={() => cancelHold(false)}
        onBlur={() => cancelHold(false)}
        onKeyDown={(e) => {
          if ((e.key === " " || e.key === "Enter") && !e.repeat) {
            e.preventDefault();
            beginHold();
          }
        }}
        onKeyUp={(e) => {
          if (e.key === " " || e.key === "Enter") {
            e.preventDefault();
            cancelHold(true);
          }
        }}
      >
        <span
          className="sd-hold-fill"
          style={{ inlineSize: `${Math.round(progress * 100)}%` }}
          aria-hidden="true"
        />
        <span className="sd-hold-label">
          <span>{displayLabel}</span>
          {state === "idle" && (
            <span className="sd-coord-cap" style={{ opacity: 0.72, color: "inherit" }}>
              HOLD {(durationMs / 1000).toFixed(1)}S
            </span>
          )}
        </span>
      </button>
      {hint && (
        <span
          className="sd-muted-small sd-mono"
          role="status"
          style={{
            fontSize: 11,
            color: state === "error" ? "var(--yg-danger)" : "var(--yg-muted)",
          }}
        >
          {hint}
        </span>
      )}
    </div>
  );
}
