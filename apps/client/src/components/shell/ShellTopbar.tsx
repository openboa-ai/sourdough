import { useState, type PointerEvent as ReactPointerEvent, type ReactNode } from "react";
import { Badge, Button, Divider, Icon, Popover, ProjectMark, Stack, Text } from "@openboa/yogurt";
import { startDesktopWindowDrag } from "../../api/desktopBridge";
import type { SavedCompanyEntry, WorkspaceId } from "../../api/types";
import { LivePulseIsland } from "../../ui/LivePulseIsland";
import { NavGlyph } from "./NavGlyph";

interface ShellTopbarProps {
  isDesktop: boolean;
  isFullscreen: boolean;
  sidebarCollapsed: boolean;
  onToggleSidebar: () => void;
  companyDisplayName: string;
  baseUrl: string;
  savedCompanies: readonly SavedCompanyEntry[];
  onSwitchCompany: (url: string) => void;
  onOpenCharter: () => void;
  onOpenShortcuts: () => void;
  onDisconnect: () => void;
  parentBreadcrumbLabel: string;
  activeTitle: string;
  onGoBack: () => void;
  workspace: WorkspaceId;
  decisionCount: number;
  topBoardDecisionLabel: string | null;
  onOpenDecisions: () => void;
  topbarAction?: ReactNode;
  isPaused: boolean;
  isOffline: boolean;
  onOpenPauseDialog: () => void;
  onOpenPalette: () => void;
}

export function ShellTopbar({
  isDesktop,
  isFullscreen,
  sidebarCollapsed,
  onToggleSidebar,
  companyDisplayName,
  baseUrl,
  savedCompanies,
  onSwitchCompany,
  onOpenCharter,
  onOpenShortcuts,
  onDisconnect,
  parentBreadcrumbLabel,
  activeTitle,
  onGoBack,
  workspace,
  decisionCount,
  topBoardDecisionLabel,
  onOpenDecisions,
  topbarAction,
  isPaused,
  isOffline,
  onOpenPauseDialog,
  onOpenPalette,
}: ShellTopbarProps) {
  const [companySwitcherOpen, setCompanySwitcherOpen] = useState(false);

  const handlePointerDown = (e: ReactPointerEvent<HTMLElement>) => {
    if (!isDesktop || e.button !== 0) return;
    const target = e.target as HTMLElement | null;
    if (
      target?.closest(
        "button, a, input, select, textarea, [role='button'], [role='tab'], [role='menuitem'], [data-no-drag='true']",
      )
    ) {
      return;
    }
    void startDesktopWindowDrag();
  };

  return (
    <header className="sd-topbar" onPointerDown={handlePointerDown}>
      <div className="sd-topbar-left">
        {isFullscreen ? (
          <nav className="sd-breadcrumb-nav" aria-label="Breadcrumb">
            <button
              type="button"
              className="sd-back-btn"
              onClick={onGoBack}
              aria-label="Go back"
            >
              <Icon name="back" />
              <span>Back</span>
            </button>
            <ol className="sd-breadcrumb-list">
              <li>
                <button type="button" className="sd-breadcrumb-parent" onClick={onGoBack}>
                  {parentBreadcrumbLabel}
                </button>
              </li>
              <li aria-hidden="true" className="sd-breadcrumb-sep">
                /
              </li>
              <li aria-current="page" className="sd-breadcrumb-current">
                {activeTitle}
              </li>
            </ol>
          </nav>
        ) : (
          <>
            <button
              type="button"
              className="sd-rail-toggle"
              aria-label={sidebarCollapsed ? "Expand sidebar" : "Collapse sidebar"}
              aria-expanded={!sidebarCollapsed}
              title={sidebarCollapsed ? "Expand sidebar (⌘\\)" : "Collapse sidebar (⌘\\)"}
              onClick={onToggleSidebar}
            >
              <NavGlyph kind="sidebar" />
            </button>

            <Popover
              label="Sourdough workspace"
              side="bottom"
              align="start"
              open={companySwitcherOpen}
              onOpenChange={setCompanySwitcherOpen}
              trigger={
                <button type="button" className="sd-brand-trigger" aria-label="Sourdough">
                  <ProjectMark project="sourdough" size={18} label="" />
                  <span className="sd-brand-name">Sourdough</span>
                </button>
              }
            >
              <div className="sd-popover-body">
                <Stack gap={8}>
                  <Text variant="cap">
                    {companyDisplayName !== "Sourdough" ? companyDisplayName : "Workspace"}
                  </Text>
                  <Stack gap={4}>
                    {savedCompanies.map((entry) => (
                      <Button
                        key={entry.baseUrl}
                        size="compact"
                        emphasis={entry.baseUrl === baseUrl ? "soft" : "quiet"}
                        onClick={() => {
                          setCompanySwitcherOpen(false);
                          onSwitchCompany(entry.baseUrl);
                        }}
                      >
                        <span className="sd-switcher-item">
                          <span>{entry.label}</span>
                          {entry.baseUrl === baseUrl && (
                            <Badge tone="brand" dot={false}>
                              Active
                            </Badge>
                          )}
                        </span>
                      </Button>
                    ))}
                  </Stack>
                  <Divider />
                  <Stack gap={4}>
                    <Button
                      size="compact"
                      emphasis="quiet"
                      onClick={() => {
                        setCompanySwitcherOpen(false);
                        onOpenCharter();
                      }}
                    >
                      Charter &amp; authority boundaries
                    </Button>
                    <Button
                      size="compact"
                      emphasis="quiet"
                      onClick={() => {
                        setCompanySwitcherOpen(false);
                        onOpenShortcuts();
                      }}
                    >
                      Keyboard shortcuts (?)
                    </Button>
                    <Button
                      size="compact"
                      emphasis="quiet"
                      onClick={() => {
                        setCompanySwitcherOpen(false);
                        onDisconnect();
                      }}
                    >
                      + Connect another server
                    </Button>
                  </Stack>
                </Stack>
              </div>
            </Popover>
          </>
        )}
      </div>

      <div className="sd-topbar-spacer" aria-hidden="true" />

      <div className="sd-topbar-right">
        {!isFullscreen && decisionCount > 0 && workspace !== "briefings" && (
          <button
            type="button"
            className="sd-board-signoff-pill"
            aria-label={`Board sign-off: ${topBoardDecisionLabel ?? `${decisionCount} pending`}`}
            onClick={onOpenDecisions}
          >
            <span className="sd-signal-pip" aria-hidden="true" />
            <span className="sd-board-signoff-text">
              {decisionCount === 1 && topBoardDecisionLabel
                ? topBoardDecisionLabel
                : `${decisionCount} Board sign-offs`}
            </span>
            <span className="sd-board-signoff-arrow" aria-hidden="true">
              ↗
            </span>
          </button>
        )}
        {topbarAction}
        {!isFullscreen && <LivePulseIsland />}
        <button
          type="button"
          className="sd-top-util"
          data-danger={!isPaused ? "true" : "false"}
          data-active={isPaused ? "true" : "false"}
          disabled={isOffline}
          onClick={onOpenPauseDialog}
        >
          {isPaused ? "Resume" : "Pause"}
        </button>
        <button
          type="button"
          className="sd-kbd-pill"
          aria-label="Open command palette"
          onClick={onOpenPalette}
        >
          <span>⌘K</span>
        </button>
      </div>
    </header>
  );
}
