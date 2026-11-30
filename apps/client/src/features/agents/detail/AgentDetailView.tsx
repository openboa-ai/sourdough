import { useCallback, useMemo, useRef, useState } from "react";
import { ThinkingIndicator } from "@openboa/yogurt/motion-thinking-indicator";
import {
  AgentAvatar,
  Button,
  Inline,
  PageHeader,
  Result,
  Skeleton,
  Stack,
  Status,
  Tabs,
  Text,
} from "@openboa/yogurt";
import { normalizeAvatarVariant } from "../../../api/avatar";
import type { AgentDetailProjection, ApprovalQuestionItem } from "../../../api/types";
import { useProjection } from "../../../api/useProjection";
import {
  ContextualApprovalList,
  usePendingApprovals,
} from "../../../components/ContextualApprovalCard";
import { SpaBreadcrumb } from "../../../components/SpaBreadcrumb";
import { formatLiveStatusLabel } from "../../../lib/format";
import {
  useControlPlane,
  useEscapeBack,
  useRouter,
} from "../../../state/store";
import { AgentDeskAuthoritySection } from "./AgentDeskAuthoritySection";
import { AgentHandoffsTab } from "./AgentHandoffsTab";
import { AgentReportsTab } from "./AgentReportsTab";
import { AgentTalksTab } from "./AgentTalksTab";
import { AgentWorkTab } from "./AgentWorkTab";
import { detailStatusTone } from "./helpers";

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
    for (const pr of activeData.tabs.peer_requests) {
      if (pr.requester_agent_id && pr.requester_name) {
        map.set(pr.requester_agent_id, pr.requester_name);
      }
      if (pr.recipient_agent_id && pr.recipient_name) {
        map.set(pr.recipient_agent_id, pr.recipient_name);
      }
    }
    for (const h of activeData.tabs.handoffs) {
      if (h.sender_id && h.sender_name) {
        map.set(h.sender_id, h.sender_name);
      }
      if (h.recipient_id && h.recipient_name) {
        map.set(h.recipient_id, h.recipient_name);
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
  const taskBannerLabel = activeRun
    ? `${profile.display_name} is executing ${activeRun.duty_kind} · Fence #${activeRun.fencing_token}`
    : null;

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
            state={profile.avatar_state}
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
                activeRun?.status ?? profile.live_status,
                profile.onboarding_state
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

      <AgentDeskAuthoritySection data={activeData} />

      <Tabs
        label="Agent individual activity"
        presentation="pill"
        value={activeTab}
        onValueChange={setActiveTab}
        items={[
          {
            id: "work",
            label: `Queue & Triggers (${(activeData.agent_queue?.length ?? activeData.tabs.work_items.length) + (activeData.armed_triggers?.length ?? activeData.tabs.conditions.length)})`,
            panel: (
              <AgentWorkTab
                agentId={profile.agent_id}
                workItems={activeData.tabs.work_items}
                workActivity={activeData.tabs.work_activity}
                conditions={activeData.tabs.conditions}
                armedTriggers={activeData.armed_triggers}
                agentQueue={activeData.agent_queue}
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
            id: "peers",
            label: `Requests & Handoffs (${activeData.tabs.peer_requests.length + activeData.tabs.handoffs.length})`,
            panel: (
              <AgentHandoffsTab
                peerRequests={activeData.tabs.peer_requests}
                handoffs={activeData.tabs.handoffs}
              />
            ),
          },
        ]}
      />
    </Stack>
  );
}
