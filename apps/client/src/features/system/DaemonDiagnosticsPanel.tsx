import {
  Badge,
  Card,
  Notice,
  RecordFacts,
  Stack,
  Text,
  type Fact,
} from "@openboa/yogurt";
import type { ResidentHealth } from "../../api/types";
import { formatNsWithClock } from "../../lib/format";

export interface DaemonDiagnosticsPanelProps {
  health: ResidentHealth | null | undefined;
  eventSeq: number;
}

export function DaemonDiagnosticsPanel({
  health,
  eventSeq,
}: DaemonDiagnosticsPanelProps) {
  if (!health) {
    return (
      <Card
        title="Always-On Resident Health"
        description="Resident autonomous work scheduler telemetry"
        variant="raised"
      >
        <Text variant="help">
          Resident scheduler health is unavailable (control plane running without an attached
          resident scheduler loop).
        </Text>
      </Card>
    );
  }

  const sleepTone =
    health.last_error
      ? "danger"
      : health.sleep_state === "awake"
        ? "success"
        : "neutral";
  const sleepLabel =
    health.sleep_state === "awake"
      ? "Awake"
      : health.sleep_state === "sleeping"
        ? "Sleeping"
        : health.sleep_state;

  const facts: Fact[] = [
    {
      id: "sleep",
      label: "Scheduler State",
      value: (
        <Badge tone={sleepTone} variant="soft" dot={false}>
          {sleepLabel}
        </Badge>
      ),
    },
    {
      id: "running",
      label: "Loop Running",
      value: health.running ? "Active" : "Stopped",
    },
    {
      id: "ticks",
      label: "Ticks Completed",
      value: String(health.ticks_completed),
    },
    {
      id: "runs",
      label: "Runs Executed",
      value: String(health.runs_executed),
    },
    {
      id: "timers-fired",
      label: "Timers Fired",
      value: String(health.timers_fired ?? 0),
    },
    {
      id: "events-routed",
      label: "Events Routed",
      value: String(health.events_routed ?? health.triggers_enqueued ?? 0),
    },
    {
      id: "wakes",
      label: "Wake Count",
      value: String(health.wake_count),
    },
    {
      id: "wake-reason",
      label: "Last Wake Reason",
      value: health.last_wake_reason ?? "None recorded",
    },
    {
      id: "recovered",
      label: "Recovered Runs",
      value: String(health.recovered_runs_count),
    },
    {
      id: "last-tick",
      label: "Last Tick",
      value: formatNsWithClock(health.last_tick_at_ns, "No tick yet"),
    },
    {
      id: "last-good-tick",
      label: "Last Healthy Tick",
      value: formatNsWithClock(health.last_good_tick_at_ns, "No tick yet"),
    },
    {
      id: "dream-gate",
      label: "Last Dream Gate",
      value: health.last_dream_skip_reason ? (
        <Badge tone="neutral" variant="soft" dot={false}>
          {health.last_dream_skip_reason}
        </Badge>
      ) : (
        <Badge tone="success" variant="soft" dot={false}>
          Eligible / Ready
        </Badge>
      ),
    },
    {
      id: "memory-finalizer-errors",
      label: "Memory Finalizer Errors",
      value:
        (health.memory_finalizer_error_count ?? 0) > 0 ? (
          <Badge tone="danger" variant="soft" dot={false}>
            {String(health.memory_finalizer_error_count)}
          </Badge>
        ) : (
          "0"
        ),
    },
  ];

  const finalizerErrorCount = health.memory_finalizer_error_count ?? 0;

  return (
    <Card
      title="Always-On Resident Health"
      description="Autonomous event-driven scheduler sleep/wake diagnostics"
      variant="raised"
      headerAction={
        <Badge tone={sleepTone} variant="soft" dot={false}>
          {sleepLabel}
        </Badge>
      }
    >
      <Stack gap={12}>
        {health.last_error ? (
          <Notice title="Last Scheduler Error" tone="danger">
            {health.last_error}
          </Notice>
        ) : null}
        {finalizerErrorCount > 0 ? (
          <Notice title="Post-Shift Memory Finalizer Errors Detected" tone="danger">
            {finalizerErrorCount}{" "}
            {finalizerErrorCount === 1 ? "shift finalization error" : "shift finalization errors"}{" "}
            recorded while updating episodic logs or the sidecar memory index.
          </Notice>
        ) : null}
        <div className="sd-facts-wrap">
          <RecordFacts
            source="GET /v1/meta (resident_health)"
            asOf={`seq #${eventSeq}`}
            facts={facts}
          />
        </div>
      </Stack>
    </Card>
  );
}
