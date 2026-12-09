import { useCallback, useRef, useState } from "react";
import type { WorkspaceId } from "../../api/types";
import { useWindowEvent } from "../../state/browserSync";

interface ShellShortcutsOptions {
  canGoBack: boolean;
  goBack: () => void;
  goForward: () => void;
  setWorkspace: (ws: WorkspaceId) => void;
  onToggleSidebar: () => void;
  onTogglePalette: () => void;
  onToggleShortcuts: () => void;
  modalOpen: boolean;
}

const EDITABLE_TAGS = new Set(["INPUT", "TEXTAREA", "SELECT"]);

const G_CHORD_WORKSPACES: Readonly<Record<string, WorkspaceId>> = {
  c: "company",
  d: "company",
  b: "decisions",
  i: "decisions",
  m: "missions",
  w: "missions",
  a: "apps",
  f: "finance",
  r: "repo",
  s: "system",
};

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return EDITABLE_TAGS.has(target.tagName) || target.isContentEditable;
}

function handleModKey(e: KeyboardEvent, opts: ShellShortcutsOptions): boolean {
  const lower = e.key.toLowerCase();
  if (lower === "k") {
    opts.onTogglePalette();
    return true;
  }
  if (e.key === "\\") {
    opts.onToggleSidebar();
    return true;
  }
  if (e.key === "[") {
    opts.goBack();
    return true;
  }
  if (e.key === "]") {
    opts.goForward();
    return true;
  }
  if (e.key === ",") {
    opts.setWorkspace("system");
    return true;
  }
  return false;
}

function handlePlainKey(e: KeyboardEvent, opts: ShellShortcutsOptions): boolean {
  if (!e.altKey && e.key === "[" && !opts.modalOpen) {
    opts.onToggleSidebar();
    return true;
  }
  if (e.key === "Escape" && !opts.modalOpen && opts.canGoBack) {
    opts.goBack();
    return true;
  }
  if (e.key === "?") {
    opts.onToggleShortcuts();
    return true;
  }
  return false;
}

function handleGChordKey(
  e: KeyboardEvent,
  opts: ShellShortcutsOptions,
  awaitingGChord: boolean,
  startChord: () => void,
  clearChord: () => void,
): void {
  if (e.altKey) return;
  const lower = e.key.toLowerCase();
  if (awaitingGChord) {
    clearChord();
    const targetWorkspace = G_CHORD_WORKSPACES[lower];
    if (targetWorkspace) {
      e.preventDefault();
      opts.setWorkspace(targetWorkspace);
    }
    return;
  }
  if (lower === "g" && !opts.modalOpen) {
    startChord();
  }
}

/**
 * Global desktop navigation shortcuts: ⌘K, ⌘\, [, ⌘[, ⌘], ⌘,, Esc, ?, and G-chords.
 */
export function useShellShortcuts(opts: ShellShortcutsOptions): { gChordVisible: boolean } {
  const [gChordVisible, setGChordVisible] = useState(false);
  const gChordTimerRef = useRef<number | null>(null);
  const awaitingGChordRef = useRef(false);

  const clearChord = useCallback(() => {
    awaitingGChordRef.current = false;
    setGChordVisible(false);
    if (gChordTimerRef.current !== null) {
      window.clearTimeout(gChordTimerRef.current);
      gChordTimerRef.current = null;
    }
  }, []);

  const startChord = useCallback(() => {
    clearChord();
    awaitingGChordRef.current = true;
    setGChordVisible(true);
    gChordTimerRef.current = window.setTimeout(clearChord, 900);
  }, [clearChord]);

  const handleKeyDown = useCallback(
    (e: KeyboardEvent) => {
      if (e.defaultPrevented) return;
      if (e.metaKey || e.ctrlKey) {
        if (handleModKey(e, opts)) e.preventDefault();
        return;
      }
      if (isEditableTarget(e.target)) return;
      if (handlePlainKey(e, opts)) {
        e.preventDefault();
        return;
      }
      handleGChordKey(e, opts, awaitingGChordRef.current, startChord, clearChord);
    },
    [clearChord, opts, startChord],
  );

  useWindowEvent("keydown", handleKeyDown);

  return { gChordVisible };
}
