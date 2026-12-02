import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ThinkingIndicator } from "@openboa/yogurt/motion-thinking-indicator";
import {
  AgentAvatar,
  Badge,
  Button,
  Card,
  DataTable,
  Inline,
  PageHeader,
  Result,
  Skeleton,
  Stack,
  Status,
  Tabs,
  Text,
  type DataColumn,
  type DataRow,
} from "@openboa/yogurt";
import { normalizeAvatarState, normalizeAvatarVariant } from "../../../api/avatar";
import type { AgentDetailProjection, ApprovalQuestionItem } from "../../../api/types";
import { useProjection } from "../../../api/useProjection";
import {
  ContextualApprovalList,
  usePendingApprovals,
} from "../../../components/ContextualApprovalCard";
import { SpaBreadcrumb } from "../../../components/SpaBreadcrumb";
import { formatLiveStatusLabel, formatNsWithClock } from "../../../lib/format";
import {
  useControlPlane,
  useEscapeBack,
  useRouter,
} from "../../../state/store";
import { AgentDeskAuthoritySection } from "./AgentDeskAuthoritySection";
import { AgentDeskExplorerTab } from "./AgentDeskExplorerTab";
import { AgentReportsTab } from "./AgentReportsTab";
import { AgentTalksTab } from "./AgentTalksTab";
import { AgentWorkTab } from "./AgentWorkTab";
import { detailStatusTone } from "./helpers";

const LIVE_TELEMETRY_REFRESH_MS = 1500;

export function AgentDetailView({ agentId }: { agentId: string }) {
  const { navigate, askCeo } = useRouter();
  const { meta } = useControlPlane();

  const projectionPath = `agents/${encodeURIComponent(agentId)}`;
  const { data, loading, error, refetch } =
    useProjection<AgentDetailProjection>(projectionPath);

  const [activeTab, setActiveTab] = useState("work");
  const prevAgentIdRef = useRef(agentId);

  const activeData = data && data.profile.agent_id === agentId ? data : null;
  const isSwitchingAgent = prevAgentIdRef.current !== agentId;
  if (prevAgentIdRef.current !== agentId) {
    prevAgentIdRef.current = agentId;
  }

  useEscapeBack("/agents", activeData ? activeData.profile.agent_id : agentId);

  const isShiftActive = Boolean(
    activeData &&
      !activeData.profile.archived &&
      (activeData.profile.live_status === "working" ||
        activeData.profile.active_run !== null ||
        (activeData.inbox ?? activeData.tabs.inbox_items ?? []).some(
          (item) => item.state === "running" || item.state === "batched"
        ))
  );

  useEffect(() => {
    if (!isShiftActive) return;
    const timerId = window.setInterval(() => {
      refetch();
    }, LIVE_TELEMETRY_REFRESH_MS);
    return () => {
      window.clearInterval(timerId);
    };
  }, [isShiftActive, refetch]);

  const approvalPredicate = useCallback(
    (q: ApprovalQuestionItem) => {
      const imp = q.impact as Record<string, unknown>;
      const explicitTarget =
        typeof imp.agent_id === "string" || typeof imp.target_agent_id === "string";
      if (explicitTarget) {
        return imp.agent_id === agentId || imp.target_agent_id === agentId;
      }
      return q.created_by_agent_id === agentId;
    },
    [agentId]
  );
  const agentApprovals = usePendingApprovals(approvalPredicate);

  const agentNameById = useMemo(() => {
    const map = new Map<string, string>();
    if (!activeData) return map;
    for (const talk of activeData.tabs.interactions_and_talks) {
      if (talk.sender_id && talk.sender_name) {
        map.set(talk.sender_id, talk.sender_name);
      }
    }
    if (meta?.founder_id && !map.has(meta.founder_id)) {
      map.set(meta.founder_id, "Founder · CEO");
    }
    map.set(activeData.profile.agent_id, activeData.profile.display_name);
    return map;
  }, [activeData, meta?.founder_id]);

  const displayNameFor = useCallback(
    (id: string): string => agentNameById.get(id) ?? id,
    [agentNameById]
  );

  if ((loading || isSwitchingAgent) && !activeData) {
    return <Skeleton label="Loading agent desk and permissions" lines={6} />;
  }

  if (!activeData) {
    const isNotFound = error === null || /\b404\b|not found/i.test(error);
    return (
      <Result
        title={isNotFound ? "Agent not found" : "Agent details unavailable"}
        action={
          <Inline gap={8} wrap>
            {!isNotFound ? (
              <Button emphasis="soft" shape="pill" onClick={refetch}>
                Retry
              </Button>
            ) : null}
            <Button emphasis="soft" shape="pill" onClick={() => navigate("/agents")}>
              Back to Agents
            </Button>
          </Inline>
        }
      >
        {isNotFound
          ? `No agent record with ID ${agentId} exists in this company.`
          : error ?? "Control plane temporarily unavailable while loading agent details."}
      </Result>
    );
  }

  const profile = activeData.profile;
  const activeRun = profile.active_run;
  const waitingOn = profile.waiting_on ?? null;
  const unifiedStatusLabel = formatLiveStatusLabel(
    profile.live_status,
    waitingOn,
    profile.archived
  );
  const activeTopic = activeRun?.topic ?? activeRun?.duty_kind ?? "shift";
  const activeToolDetail = activeRun?.last_tool_action
    ? ` · ${activeRun.last_tool_action}${
        (activeRun.tool_calls_count ?? 0) > 0
          ? ` (${activeRun.tool_calls_count} calls)`
          : ""
      }`
    : activeRun?.current_phase
      ? ` · ${activeRun.current_phase}`
      : "";
  const taskBannerLabel = activeRun
    ? `${profile.display_name} is executing ${activeTopic}${activeToolDetail} · Fence #${activeRun.fencing_token}`
    : null;

  const inboxItems = activeData.inbox ?? activeData.tabs.inbox_items ?? [];
  const timers = activeData.timers ?? activeData.tabs.timers ?? [];
  const subscriptions = activeData.subscriptions ?? activeData.tabs.subscriptions ?? [];
  const approvalHistory = activeData.tabs.approvals ?? [];

  const approvalCols: DataColumn[] = [
    { id: "id", label: "Approval ID", kind: "identity" },
    { id: "kind", label: "Kind", kind: "role" },
    { id: "status", label: "Status", kind: "role" },
    { id: "updated", label: "Updated", kind: "numeric", align: "end" },
  ];
  const approvalRows: DataRow[] = approvalHistory.map((a) => ({
    id: a.approval_id,
    cells: {
      id: <Text className="sd-mono">{a.approval_id}</Text>,
      kind: (
        <Badge tone="neutral" variant="soft" dot={false}>
          {a.approval_kind}
        </Badge>
      ),
      status: (
        <Badge
          tone={
            a.status === "approved"
              ? "success"
              : a.status === "declined"
                ? "danger"
                : "warning"
          }
          variant="soft"
          dot={false}
        >
          {a.status}
        </Badge>
      ),
      updated: (
        <Text className="sd-tabular">
          {formatNsWithClock(a.updated_at_ns, "Unavailable")}
        </Text>
      ),
    },
  }));

  return (
    <Stack gap={12}>
      <Inline justify="between" align="center" gap={8} wrap>
        <SpaBreadcrumb
          focusReturnId={profile.agent_id}
          items={[
            { id: "agents", label: "Agents", href: "/agents" },
            {
              id: profile.agent_id,
              label: profile.display_name,
              href: `/agents/${encodeURIComponent(profile.agent_id)}`,
            },
          ]}
        />
        <Button
          emphasis="quiet"
          size="compact"
          shape="pill"
          onClick={() => navigate("/agents", { focusReturnId: profile.agent_id })}
        >
          Back to Agents
        </Button>
      </Inline>

      <PageHeader
        leading={
          <AgentAvatar
            agent={normalizeAvatarVariant(profile.avatar_variant)}
            state={normalizeAvatarState(profile.avatar_state)}
            size={40}
            label={profile.display_name}
          />
        }
        title={profile.display_name}
        detail={`${profile.role_label} · ${activeData.runtime_binding?.model || profile.execution_profile}`}
        action={
          <Inline gap={8} align="center" wrap>
            <Status
              tone={detailStatusTone(
                profile.archived,
                activeRun?.status ?? profile.live_status
              )}
            >
              {unifiedStatusLabel}
            </Status>
            <Button
              emphasis="soft"
              size="compact"
              shape="pill"
              onClick={() =>
                askCeo({
                  kind: "agent",
                  id: profile.agent_id,
                  label: `${profile.display_name} (${profile.role_label})`,
                })
              }
            >
              Ask CEO about {profile.display_name}
            </Button>
          </Inline>
        }
      />

      {!profile.archived && activeRun && taskBannerLabel ? (
        <Inline gap={8} align="center" wrap>
          <ThinkingIndicator
            active={activeRun.status === "running"}
            label={taskBannerLabel}
          />
          <Text variant="help">{taskBannerLabel}</Text>
        </Inline>
      ) : null}

      <ContextualApprovalList questions={agentApprovals} />

      <AgentDeskAuthoritySection data={activeData} onRefetch={refetch} />

      <Tabs
        label="Agent individual activity"
        presentation="pill"
        value={activeTab}
        onValueChange={setActiveTab}
        items={[
          {
            id: "work",
            label: `Inbox & Timers (${inboxItems.length + timers.length + subscriptions.length})`,
            panel: (
              <AgentWorkTab
                agentId={profile.agent_id}
                inboxItems={inboxItems}
                timers={timers}
                subscriptions={subscriptions}
              />
            ),
          },
          {
            id: "desk",
            label: "Desk & Git",
            panel: (
              <AgentDeskExplorerTab
                key={profile.agent_id}
                agentId={profile.agent_id}
                agentDisplayName={profile.display_name}
                eventSeq={activeData.event_seq}
                shiftRunning={activeRun?.status === "running"}
                archived={profile.archived}
                active={activeTab === "desk"}
                onAfterRollback={refetch}
              />
            ),
          },
          {
            id: "talks",
            label: `Messages (${activeData.tabs.interactions_and_talks.length})`,
            panel: (
              <AgentTalksTab
                agentId={profile.agent_id}
                eventSeq={activeData.event_seq}
                talks={activeData.tabs.interactions_and_talks}
                displayNameFor={displayNameFor}
              />
            ),
          },
          {
            id: "reports",
            label: `Published Artifacts (${activeData.tabs.published_reports.length})`,
            panel: (
              <AgentReportsTab
                agentDisplayName={profile.display_name}
                publishedReports={activeData.tabs.published_reports}
                displayNameFor={displayNameFor}
              />
            ),
          },
          {
            id: "approvals",
            label: `Approvals (${approvalHistory.length})`,
            panel: (
              <Card
                title={`Permission & Board Approvals (${approvalHistory.length})`}
                description="Governance approvals requested or decided by this Agent"
                variant="raised"
              >
                {approvalRows.length === 0 ? (
                  <Text variant="help">No governance approvals recorded for this Agent.</Text>
                ) : (
                  <DataTable
                    caption="Agent approvals"
                    columns={approvalCols}
                    rows={approvalRows}
                  />
                )}
              </Card>
            ),
          },
        ]}
      />
    </Stack>
  );
}
