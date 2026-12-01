import { useMemo, useState } from "react";
import {
  Badge,
  Button,
  Card,
  Inline,
  RecordFacts,
  Stack,
  Status,
  Text,
  type Fact,
} from "@openboa/yogurt";
import type { AgentDetailProjection } from "../../../api/types";
import {
  ControlledInlineConfirm,
  type InlineConfirmDecision,
} from "../../../components/ControlledInlineConfirm";
import {
  formatLiveStatusLabel,
  formatMinorCurrency,
  formatNsWithClock,
  newCommandId,
} from "../../../lib/format";
import { useControlPlane, useOutbox } from "../../../state/store";
import { detailStatusTone } from "./helpers";

export interface AgentDeskAuthoritySectionProps {
  data: AgentDetailProjection;
  onRefetch?: () => void;
}

export function AgentDeskAuthoritySection({
  data,
  onRefetch,
}: AgentDeskAuthoritySectionProps) {
  const { meta } = useControlPlane();
  const { dispatchCommand, canWrite, controlsLocked, outbox } = useOutbox();
  const {
    profile,
    desk_workspace: deskWorkspace,
    authority_budget: authorityBudget,
    runtime_binding: topRuntimeBinding,
    responsibilities,
    active_snapshot_id: activeSnapshotId,
  } = data;
  const runtimeBinding = topRuntimeBinding ?? deskWorkspace.runtime_binding ?? null;
  const availableVersionIds = useMemo(
    () => deskWorkspace.memory_summary.available_version_ids ?? [],
    [deskWorkspace.memory_summary.available_version_ids]
  );
  const [selectedVersionId, setSelectedVersionId] = useState<string | null>(null);
  const [confirmRollbackOpen, setConfirmRollbackOpen] = useState(false);
  const activeVersionId =
    selectedVersionId && availableVersionIds.includes(selectedVersionId)
      ? selectedVersionId
      : (availableVersionIds[0] ?? null);

  const deskFacts = useMemo<Fact[]>(() => {
    const facts: Fact[] = [
      {
        id: "exec",
        label: "Execution Profile",
        value: deskWorkspace.execution_profile,
      },
      {
        id: "binding",
        label: "Runtime Binding",
        value: runtimeBinding
          ? `${runtimeBinding.provider} · ${runtimeBinding.model} (${runtimeBinding.sandbox_backend})`
          : "Profile bound (no runtime record)",
      },
      {
        id: "manifest",
        label: "Desk Manifest Revision",
        value: (
          <Text className="sd-mono">
            {deskWorkspace.desk_manifest_revision ?? "Unavailable"}
          </Text>
        ),
      },
      {
        id: "snapshot",
        label: "Active Method Snapshot",
        value: (
          <Text className="sd-mono">
            {activeSnapshotId ? activeSnapshotId.slice(0, 16) : "Base harness"}
          </Text>
        ),
      },
      {
        id: "memory",
        label: "Desk Memory",
        value: (
          <Badge tone="neutral" variant="soft" dot={false}>
            {deskWorkspace.memory_summary.file_count}{" "}
            {deskWorkspace.memory_summary.file_count === 1 ? "memory file" : "memory files"}
            {deskWorkspace.memory_summary.memory_md_lines > 0
              ? ` · ${deskWorkspace.memory_summary.memory_md_lines}L index`
              : ""}
          </Badge>
        ),
      },
      {
        id: "dream-status",
        label: "Dream Consolidation",
        value: `${deskWorkspace.memory_summary.completed_shifts_since_dream ?? 0} / 3 shifts · Last: ${formatNsWithClock(
          deskWorkspace.memory_summary.last_dream_at_ns,
          "Never"
        )}`,
      },
      {
        id: "memory-snapshots",
        label: "Memory Snapshots",
        value:
          availableVersionIds.length > 0
            ? `${availableVersionIds.length} available`
            : "None yet",
      },
      {
        id: "pubs",
        label: "Published Reports",
        value: String(deskWorkspace.published_count),
      },
      {
        id: "runs",
        label: "Inbox Shifts",
        value: String(deskWorkspace.work_run_count),
      },
      {
        id: "offset",
        label: "Event Bus Offset",
        value: (
          <Text className="sd-mono">
            seq #{profile.last_event_seq ?? 0}
          </Text>
        ),
      },
    ];

    if (responsibilities && responsibilities.length > 0) {
      const activeResp = responsibilities.filter((r) => r.status === "active");
      const totalWakes = responsibilities.reduce((sum, r) => sum + r.window_wakes, 0);
      facts.push({
        id: "responsibilities",
        label: "Standing Responsibilities",
        value: `${activeResp.length} active (${totalWakes} window wakes)`,
      });
    }

    if (profile.archived) {
      facts.push({
        id: "archive-reason",
        label: "Archive Reason",
        value: profile.archive_reason ?? "Archived (no reason recorded)",
      });
    }

    return facts;
  }, [
    activeSnapshotId,
    availableVersionIds.length,
    deskWorkspace,
    profile,
    responsibilities,
    runtimeBinding,
  ]);

  const memoryRollbackDecision = useMemo<InlineConfirmDecision | null>(() => {
    if (!activeVersionId) return null;
    const shiftRunning = profile.active_run?.status === "running";
    return {
      id: activeVersionId,
      revision: String(data.event_seq),
      title: `Roll back curated memory for ${profile.display_name}?`,
      consequence:
        "Restores company-scoped curated memory (MEMORY.md and company-scoped topics/tasks/procedures) from the selected Dream snapshot and rebuilds the search index.",
      confirmLabel: "Confirm Memory Rollback",
      destructive: true,
      available:
        canWrite && !controlsLocked && !shiftRunning && Boolean(meta?.company_id),
      unavailableNotice: shiftRunning
        ? "Cannot roll back Desk memory while an employee shift is actively running."
        : undefined,
      whatChanges: [
        { label: "Employee", value: profile.display_name },
        { label: "Target Snapshot", value: activeVersionId },
      ],
      whatStaysUntouched: [
        { label: "Daily Episodic Logs", value: "Append-only daily logs remain intact" },
        { label: "Members-Only Notes", value: "Channel-scoped private notes are preserved" },
      ],
      technicalDetails: [
        { label: "Command", value: "desk.rollback_memory" },
        { label: "Agent ID", value: profile.agent_id },
        { label: "Snapshot ID", value: activeVersionId },
      ],
      requireReason: true,
      reasonPlaceholder: "Reason for rolling back curated memory...",
    };
  }, [
    activeVersionId,
    canWrite,
    controlsLocked,
    data.event_seq,
    meta?.company_id,
    profile.active_run?.status,
    profile.agent_id,
    profile.display_name,
  ]);

  const authorityFacts = useMemo<Fact[]>(() => {
    const hiringValue = !authorityBudget.can_hire
      ? "Individual contributor (no hiring authority)"
      : authorityBudget.hiring_slots !== null &&
          authorityBudget.hiring_slots !== undefined &&
          authorityBudget.hiring_turns !== null &&
          authorityBudget.hiring_turns !== undefined
        ? `Can hire up to ${authorityBudget.hiring_slots} slots (${authorityBudget.hiring_turns} turns)`
        : "Delegated hiring authority (attenuated by active grants)";

    return [
      {
        id: "role",
        label: "Assigned Role",
        value: (
          <Badge tone={profile.is_ceo ? "brand" : "neutral"} dot={false}>
            {profile.role_label}
          </Badge>
        ),
      },
      {
        id: "scope",
        label: "Standing Grant Scope",
        value: authorityBudget.grant_id
          ? `${authorityBudget.grant_scope || "None"} (${authorityBudget.grant_id})`
          : authorityBudget.grant_scope || "None",
      },
      {
        id: "budget",
        label: "Monthly Operating Budget",
        value:
          authorityBudget.monthly_budget_minor > 0
            ? formatMinorCurrency(authorityBudget.monthly_budget_minor)
            : "Company mandate governed",
      },
      {
        id: "turns",
        label: "Allocated Turns",
        value:
          authorityBudget.allocated_turns === null
            ? profile.is_ceo
              ? "Founder / Unbounded"
              : "Mandate-governed"
            : `${authorityBudget.allocated_turns} turns`,
      },
      {
        id: "hire",
        label: "Staffing Authority",
        value: hiringValue,
      },
    ];
  }, [authorityBudget, profile.is_ceo, profile.role_label]);

  const deskFactsView = (
    <div className="sd-facts-wrap">
      <RecordFacts
        source="private_desk + shared_publication"
        asOf={`seq #${data.event_seq}`}
        facts={deskFacts}
      />
    </div>
  );

  const deskStatusLabel = formatLiveStatusLabel(
    profile.live_status,
    profile.waiting_on,
    profile.archived
  );
  const deskStatusTone = detailStatusTone(
    profile.archived,
    profile.active_run?.status ?? profile.live_status
  );

  return (
    <div className="sd-split-equal">
      <Card
        variant="raised"
        density="compact"
        title="Desk & Isolated Harness"
        description={
          profile.archived
            ? profile.archive_reason ?? "Archived (no reason recorded)"
            : deskWorkspace.memory_summary.notice
        }
        headerAction={<Status tone={deskStatusTone}>{deskStatusLabel}</Status>}
      >
        <Stack gap={12}>
          {deskFactsView}
          {availableVersionIds.length > 0 && canWrite ? (
            <Stack gap={8}>
              <Inline justify="between" align="center" gap={8} wrap>
                <Text variant="meta">Curated Memory Snapshot Recovery</Text>
                <Button
                  emphasis="soft"
                  size="compact"
                  shape="pill"
                  disabled={controlsLocked || profile.active_run?.status === "running"}
                  onClick={() => setConfirmRollbackOpen((prev) => !prev)}
                >
                  {confirmRollbackOpen ? "Close Rollback" : "Roll back memory"}
                </Button>
              </Inline>
              {confirmRollbackOpen && memoryRollbackDecision && activeVersionId ? (
                <Stack gap={8}>
                  <Inline gap={6} align="center" wrap>
                    {availableVersionIds.map((vid) => (
                      <Button
                        key={vid}
                        emphasis={vid === activeVersionId ? "filled" : "soft"}
                        size="compact"
                        shape="pill"
                        onClick={() => setSelectedVersionId(vid)}
                      >
                        {vid}
                      </Button>
                    ))}
                  </Inline>
                  <ControlledInlineConfirm
                    key={activeVersionId}
                    open={confirmRollbackOpen}
                    decision={memoryRollbackDecision}
                    pending={outbox.lifecycle === "submitting"}
                    onCancel={() => setConfirmRollbackOpen(false)}
                    onConfirm={async ({ id, reason }) => {
                      if (!meta?.company_id) return;
                      const lifecycle = await dispatchCommand({
                        company_id: meta.company_id,
                        command_id: newCommandId("desk-rb"),
                        command_type: "desk.rollback_memory",
                        contract_version: "1",
                        preconditions: {},
                        payload: {
                          agent_id: profile.agent_id,
                          version_id: id,
                          reason,
                        },
                        label: `Roll back curated memory (${profile.display_name} -> ${id})`,
                        sent_ns: Date.now() * 1_000_000,
                      });
                      if (
                        lifecycle === "applied" ||
                        lifecycle === "accepted" ||
                        lifecycle === "unknown"
                      ) {
                        setConfirmRollbackOpen(false);
                        onRefetch?.();
                      }
                    }}
                  />
                </Stack>
              ) : null}
            </Stack>
          ) : null}
        </Stack>
      </Card>

      <Card
        title="Authority, Permissions & Budget"
        description="Scoped standing grants and hard operating ceilings"
        variant="raised"
        density="compact"
      >
        <Stack gap={12}>
          <div className="sd-facts-wrap">
            <RecordFacts
              source="standing_grant + staffing_authority"
              asOf={`seq #${data.event_seq}`}
              facts={authorityFacts}
            />
          </div>
          <Stack gap={4}>
            <Text variant="meta">Hard Prohibitions</Text>
            {authorityBudget.prohibitions.length === 0 ? (
              <Text variant="help">No additional prohibitions recorded.</Text>
            ) : (
              authorityBudget.prohibitions.map((rule, idx) => (
                <Text key={idx} variant="help">
                  · {rule}
                </Text>
              ))
            )}
          </Stack>
        </Stack>
      </Card>
    </div>
  );
}
