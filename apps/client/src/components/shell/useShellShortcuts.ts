import { useEffect, useRef, useState } from "react";
import type { WorkspaceId } from "../../api/types";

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

/**
 * Global desktop navigation shortcuts: ⌘K, ⌘\, [, ⌘[, ⌘], ⌘,, Esc, ?, and G-chords.
 */
export function useShellShortcuts({
  canGoBack,
  goBack,
  goForward,
  setWorkspace,
  onToggleSidebar,
  onTogglePalette,
  onToggleShortcuts,
  modalOpen,
}: ShellShortcutsOptions): { gChordVisible: boolean } {
  const [gChordVisible, setGChordVisible] = useState(false);
  const gChordTimerRef = useRef<number | null>(null);
  const awaitingGChordRef = useRef(false);

  useEffect(() => {
    const clearChord = () => {
      awaitingGChordRef.current = false;
      setGChordVisible(false);
      if (gChordTimerRef.current !== null) {
        window.clearTimeout(gChordTimerRef.current);
        gChordTimerRef.current = null;
      }
    };

    const onKeyDown = (e: KeyboardEvent) => {
      const mod = e.metaKey || e.ctrlKey;
      if (mod && e.key.toLowerCase() === "k") {
        e.preventDefault();
        onTogglePalette();
        return;
      }
      if (mod && e.key === "\\") {
        e.preventDefault();
        onToggleSidebar();
        return;
      }
      if (mod && e.key === "[") {
        e.preventDefault();
        goBack();
        return;
      }
      if (mod && e.key === "]") {
        e.preventDefault();
        goForward();
        return;
      }
      if (mod && e.key === ",") {
        e.preventDefault();
        setWorkspace("system");
        return;
      }

      const target = e.target as HTMLElement | null;
      const isEditing =
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable);
      if (isEditing) return;

      if (!mod && !e.altKey && e.key === "[" && !modalOpen) {
        e.preventDefault();
        onToggleSidebar();
        return;
      }

      if (e.key === "Escape" && !modalOpen && canGoBack) {
        e.preventDefault();
        goBack();
        return;
      }

      if (!mod && e.key === "?") {
        e.preventDefault();
        onToggleShortcuts();
        return;
      }

      if (!mod && !e.altKey) {
        const lower = e.key.toLowerCase();
        if (awaitingGChordRef.current) {
          clearChord();
          if (lower === "c" || lower === "d") {
            e.preventDefault();
            setWorkspace("company");
          } else if (lower === "b" || lower === "i") {
            e.preventDefault();
            setWorkspace("decisions");
          } else if (lower === "m" || lower === "w") {
            e.preventDefault();
            setWorkspace("missions");
          } else if (lower === "a") {
            e.preventDefault();
            setWorkspace("apps");
          } else if (lower === "f") {
            e.preventDefault();
            setWorkspace("finance");
          } else if (lower === "r") {
            e.preventDefault();
            setWorkspace("repo");
          } else if (lower === "s") {
            e.preventDefault();
            setWorkspace("system");
          }
          return;
        }
        if (lower === "g" && !modalOpen) {
          awaitingGChordRef.current = true;
          setGChordVisible(true);
          gChordTimerRef.current = window.setTimeout(clearChord, 900);
        }
      }
    };

    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      clearChord();
    };
  }, [
    canGoBack,
    goBack,
    goForward,
    modalOpen,
    onTogglePalette,
    onToggleShortcuts,
    onToggleSidebar,
    setWorkspace,
  ]);

  return { gChordVisible };
}
