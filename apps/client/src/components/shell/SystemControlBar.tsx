import { useCallback, useEffect, useState } from "react";
import {
  Badge,
  Button,
  Heading,
  Inline,
  Popover,
  RecordFacts,
  Stack,
  Text,
  TextField,
} from "@openboa/yogurt";
import { newCommandId } from "../../lib/format";
import {
  useControlPlane,
  useOutbox,
  usePreferences,
  useRouter,
} from "../../state/store";

function PauseGlyph() {
  return (
    <svg
      width="12"
      height="12"
      viewBox="0 0 12 12"
      fill="none"
      aria-hidden="true"
    >
      <rect x="2.25" y="2" width="2.5" height="8" rx="0.75" fill="currentColor" />
      <rect x="7.25" y="2" width="2.5" height="8" rx="0.75" fill="currentColor" />
    </svg>
  );
}

function PlayGlyph() {
  return (
    <svg
      width="12"
      height="12"
      viewBox="0 0 12 12"
      fill="none"
      aria-hidden="true"
    >
      <path d="M3 2.15L9.75 6L3 9.85V2.15Z" fill="currentColor" />
    </svg>
  );
}

function PowerGlyph() {
  return (
    <svg
      width="13"
      height="13"
      viewBox="0 0 16 16"
      fill="none"
      aria-hidden="true"
    >
      <path
        d="M8 2.25V7.75"
        stroke="currentColor"
        strokeWidth="1.8"
        strokeLinecap="round"
      />
      <path
        d="M4.6 4.45C3.47 5.37 2.75 6.77 2.75 8.35C2.75 11.25 5.1 13.6 8 13.6C10.9 13.6 13.25 11.25 13.25 8.35C13.25 6.77 12.53 5.37 11.4 4.45"
        stroke="currentColor"
        strokeWidth="1.8"
        strokeLinecap="round"
      />
    </svg>
  );
}

const DEFAULT_KILL_REASON = "Board emergency kill switch";

export function SystemControlBar() {
  const { navigate } = useRouter();
  const { pushToast } = usePreferences();
  const { meta, linkState } = useControlPlane();
  const { canWrite, outbox, dispatchCommand } = useOutbox();

  const [killOpen, setKillOpen] = useState(false);
  const [killReason, setKillReason] = useState(DEFAULT_KILL_REASON);

  useEffect(() => {
    if (!canWrite && killOpen) {
      setKillOpen(false);
    }
  }, [canWrite, killOpen]);

  const handleKillOpenChange = useCallback((nextOpen: boolean) => {
    setKillOpen(nextOpen);
    if (nextOpen) {
      setKillReason(DEFAULT_KILL_REASON);
    }
  }, []);

  if (!meta) return null;

  const op = meta.operational_status;
  const companyPauses = op?.active_company_pauses ?? [];
  const companyPaused = op
    ? op.company_paused
    : (meta.active_restrictions_count ?? 0) > 0;
  const opState: "running" | "paused" | "restricted" | "offline" =
    linkState === "stale" || linkState === "error"
      ? "offline"
      : op
        ? op.state
        : (meta.active_restrictions_count ?? 0) > 0
          ? "paused"
          : "running";
  const activeRunsCount = op?.active_runs_count ?? 0;

  const allCompanyPausesReleasable =
    companyPauses.length > 0 &&
    companyPauses.every((pause) => pause.operator_releasable);
  const hasNonReleasablePause =
    companyPauses.length > 0 && !allCompanyPausesReleasable;

  const canPauseCommand = Boolean(
    meta.supported_commands?.pause_company?.includes("restriction-command-v1")
  );
  const canResumeCommand = Boolean(
    meta.supported_commands?.resume_company?.includes("restriction-command-v1")
  );
  const canKillCommand = Boolean(
    meta.supported_commands?.emergency_shutdown?.includes("system-control-v1")
  );

  const isInFlight =
    outbox.lifecycle === "submitting" || outbox.lifecycle === "accepted";
  const isTogglePending =
    isInFlight &&
    (outbox.intent?.command_type === "pause_company" ||
      outbox.intent?.command_type === "resume_company");
  const isKillPending =
    isInFlight && outbox.intent?.command_type === "emergency_shutdown";

  const canDirectResume = Boolean(
    companyPaused && allCompanyPausesReleasable && canWrite && canResumeCommand
  );
  const needsControlsReviewToResume = Boolean(
    companyPaused && (hasNonReleasablePause || companyPauses.length === 0)
  );
  const canDirectPause = Boolean(!companyPaused && canWrite && canPauseCommand);
  const toggleDisabled =
    isTogglePending ||
    (companyPaused
      ? !canDirectResume && !needsControlsReviewToResume
      : !canDirectPause);

  const canKill = Boolean(canWrite && canKillCommand && !isInFlight);

  const statusLabel =
    opState === "offline"
      ? "Offline"
      : opState === "paused"
        ? "Paused"
        : opState === "restricted"
          ? "Restricted"
          : "Live";

  const companyTitle =
    meta.company_name?.trim() || `Company ${meta.company_id.slice(0, 12)}`;

  const handleTogglePause = async () => {
    if (companyPaused) {
      if (!allCompanyPausesReleasable) {
        navigate("/controls");
        pushToast(
          "System-gated restriction requires review in Controls before resuming."
        );
        return;
      }
      let clearedCount = 0;
      for (const pause of companyPauses) {
        const lifecycle = await dispatchCommand({
          company_id: meta.company_id,
          command_id: newCommandId("topbar-resume"),
          command_type: "resume_company",
          contract_version: "restriction-command-v1",
          preconditions: {
            charter_revision: meta.charter_revision,
            restriction_id: pause.restriction_id,
            expected_restriction_revision: pause.restriction_revision,
          },
          payload: {
            reason: "Resumed from top bar",
          },
          label: `Resume company (${pause.restriction_id})`,
          sent_ns: Date.now() * 1_000_000,
        });
        if (lifecycle !== "applied") {
          return;
        }
        clearedCount += 1;
      }
      pushToast(
        clearedCount > 1
          ? `Cleared ${clearedCount} pauses — company operations resumed.`
          : "Company operations resumed."
      );
      return;
    }

    const rid = `rest-board-${Date.now()}-${Math.random().toString(36).slice(2, 5)}`;
    const lifecycle = await dispatchCommand({
      company_id: meta.company_id,
      command_id: newCommandId("topbar-pause"),
      command_type: "pause_company",
      contract_version: "restriction-command-v1",
      preconditions: {
        charter_revision: meta.charter_revision,
        restriction_id: rid,
        expected_restriction_revision: 0,
      },
      payload: {
        cause_category: "board_pause",
        scope_ref: "company:all",
        reason: "Paused from top bar",
      },
      label: "Pause company operations",
      sent_ns: Date.now() * 1_000_000,
    });
    if (lifecycle === "applied") {
      pushToast("Company operations paused.");
    }
  };

  const handleConfirmKill = async () => {
    const trimmedReason = killReason.trim();
    if (!trimmedReason || !canKill) return;
    const rid = `kill-switch-${Date.now()}`;
    const lifecycle = await dispatchCommand({
      company_id: meta.company_id,
      command_id: newCommandId("kill-switch"),
      command_type: "emergency_shutdown",
      contract_version: "system-control-v1",
      preconditions: {
        charter_revision: meta.charter_revision,
        restriction_id: rid,
      },
      payload: {
        reason: trimmedReason,
      },
      label: "Emergency Kill Switch (halt & shut down)",
      sent_ns: Date.now() * 1_000_000,
    });
    if (lifecycle === "applied") {
      setKillOpen(false);
    }
  };

  const toggleLabel = companyPaused
    ? allCompanyPausesReleasable
      ? companyPauses.length > 1
        ? `Resume company operations (clear ${companyPauses.length} pauses)`
        : "Resume company operations"
      : "Review gated restrictions in Controls"
    : "Pause company operations";

  return (
    <div
      className="sd-sysctrl"
      role="group"
      aria-label="System runtime controls"
    >
      <div className="sd-sysctrl-pill" data-state={opState}>
        <button
          type="button"
          className="sd-sysctrl-status"
          aria-label={`System status: ${statusLabel}. Open Controls`}
          title={`System status: ${statusLabel} — click to open Controls`}
          onClick={() => navigate("/controls")}
        >
          <span
            className="sd-sysctrl-dot"
            data-state={opState}
            aria-hidden="true"
          />
          <span className="sd-sysctrl-label">{statusLabel}</span>
        </button>

        <span className="sd-sysctrl-divider" aria-hidden="true" />

        <button
          type="button"
          className="sd-sysctrl-toggle"
          aria-label={toggleLabel}
          title={toggleLabel}
          disabled={toggleDisabled}
          onClick={() => {
            void handleTogglePause();
          }}
        >
          {companyPaused ? <PlayGlyph /> : <PauseGlyph />}
        </button>
      </div>

      <Popover
        label="Emergency Kill Switch"
        open={killOpen}
        onOpenChange={handleKillOpenChange}
        side="bottom"
        align="end"
        sideOffset={8}
        className="sd-kill-popover"
        trigger={
          <Button
            emphasis="soft"
            tone="danger"
            size="compact"
            shape="pill"
            className="sd-kill-trigger"
            aria-label="Emergency kill switch"
            title="Emergency kill switch (halt & stop engine)"
            disabled={!canKill && !isKillPending}
          >
            <PowerGlyph />
          </Button>
        }
      >
        <Stack gap={12}>
          <Inline justify="between" align="center" gap={8}>
            <Heading level={4}>Emergency Kill Switch</Heading>
            <Badge tone="danger">Halt &amp; Stop</Badge>
          </Inline>

          <Text variant="meta">
            Persists a company-wide pause, interrupts active runs, and stops the
            local engine daemon. This client stays open so you can verify halt
            status or restart the engine safely in Paused state.
          </Text>

          <RecordFacts
            source="system-control-v1"
            asOf={`seq #${meta.event_seq}`}
            facts={[
              { id: "company", label: "Company", value: companyTitle },
              {
                id: "active-runs",
                label: "Active runs",
                value:
                  activeRunsCount > 0
                    ? `${activeRunsCount} active (will interrupt)`
                    : "None running",
              },
              {
                id: "restart-state",
                label: "Restart state",
                value: "Paused (company:all)",
              },
            ]}
          />

          <TextField
            label="Audit reason"
            size="compact"
            required
            value={killReason}
            onChange={(e) => setKillReason(e.target.value)}
            placeholder={DEFAULT_KILL_REASON}
            aria-label="Emergency shutdown reason"
          />

          <Inline justify="end" gap={8}>
            <Button
              emphasis="quiet"
              size="compact"
              shape="pill"
              disabled={isKillPending}
              onClick={() => setKillOpen(false)}
            >
              Cancel
            </Button>
            <Button
              emphasis="filled"
              tone="danger"
              size="compact"
              shape="pill"
              pending={isKillPending}
              pendingLabel="Stopping engine…"
              disabled={!canKill || !killReason.trim()}
              onClick={() => {
                void handleConfirmKill();
              }}
            >
              Kill &amp; Stop Engine
            </Button>
          </Inline>
        </Stack>
      </Popover>
    </div>
  );
}
