import { useCallback, useMemo, useState } from "react";
import { CopyButton } from "@openboa/yogurt/motion-copy-button";
import {
  AgentRow,
  Badge,
  Button,
  Card,
  DataTable,
  EmptyResult,
  FilterBar,
  Heading,
  Inline,
  List,
  Notice,
  PageHeader,
  Result,
  Skeleton,
  Stack,
  Surface,
  Switch,
  Tabs,
  Text,
  type DataColumn,
  type DataRow,
} from "@openboa/yogurt";
import { normalizeAvatarState, normalizeAvatarVariant } from "../../api/avatar";
import type {
  AgentsGraphProjection,
  OrgProjection,
  SharedSkillGovernanceItem,
} from "../../api/types";
import { useProjection } from "../../api/useProjection";
import {
  ControlledInlineConfirm,
  type InlineConfirmDecision,
} from "../../components/ControlledInlineConfirm";
import {
  formatLiveStatusLabel,
  formatMinorCurrency,
  formatNsWithClock,
  newCommandId,
} from "../../lib/format";
import { useControlPlane, useOutbox, useRouter } from "../../state/store";

export function OrgReportsView() {
  const { navigate, askCeo, routeSearchParams } = useRouter();
  const { meta } = useControlPlane();
  const { dispatchCommand, canWrite, controlsLocked, outbox } = useOutbox();
  const { data, loading, error, refetch } = useProjection<OrgProjection>("org");
  const { data: graph, refetch: refetchGraph } =
    useProjection<AgentsGraphProjection>("agents-graph");

  const [tab, setTab] = useState(() => {
    const param = routeSearchParams.get("tab");
    if (param === "roster" || param === "skills" || param === "custody") return param;
    return "reports";
  });
  const [rosterQuery, setRosterQuery] = useState("");
  const [showArchived, setShowArchived] = useState(false);
  const [reportsQuery, setReportsQuery] = useState("");
  const [skillsQuery, setSkillsQuery] = useState("");
  const [rollbackSkill, setRollbackSkill] = useState<SharedSkillGovernanceItem | null>(
    null
  );
  const [expandedPubs, setExpandedPubs] = useState<Set<string>>(() => new Set());

  const graphById = useMemo(
    () => new Map((graph?.nodes ?? []).map((n) => [n.agent_id, n])),
    [graph?.nodes]
  );

  const agentNameById = useMemo(() => {
    const map = new Map<string, string>();
    for (const a of data?.roster ?? []) {
      if (a.agent_id && a.display_name) map.set(a.agent_id, a.display_name);
    }
    for (const n of graph?.nodes ?? []) {
      if (n.agent_id && n.display_name) map.set(n.agent_id, n.display_name);
    }
    for (const p of data?.publications ?? []) {
      if (p.author_id && p.author_name && !map.has(p.author_id)) {
        map.set(p.author_id, p.author_name);
      }
    }
    if (meta?.founder_id && !map.has(meta.founder_id)) {
      map.set(meta.founder_id, "Founder · CEO");
    }
    return map;
  }, [data?.roster, data?.publications, graph?.nodes, meta?.founder_id]);

  const displayNameFor = useCallback(
    (id: string): string => agentNameById.get(id) ?? id,
    [agentNameById]
  );

  const filteredRoster = useMemo(() => {
    const q = rosterQuery.trim().toLowerCase();
    return (data?.roster ?? []).filter((agent) => {
      if (!showArchived && agent.archived) return false;
      if (!q) return true;
      const g = graphById.get(agent.agent_id);
      const liveStatus = g?.live_status ?? agent.live_status ?? "active";
      return `${agent.display_name} ${agent.agent_id} ${agent.role_label} ${agent.grant_scope} ${liveStatus}`
        .toLowerCase()
        .includes(q);
    });
  }, [data?.roster, showArchived, rosterQuery, graphById]);

  const filteredPublications = useMemo(() => {
    const q = reportsQuery.trim().toLowerCase();
    return (data?.publications ?? []).filter((p) => {
      if (!q) return true;
      const audienceNames = p.audience.map(displayNameFor).join(" ");
      return `${p.asset_id} ${p.author_name} ${p.author_role} ${p.project_id} ${p.work_item_id} ${p.audience.join(" ")} ${audienceNames} ${p.content}`
        .toLowerCase()
        .includes(q);
    });
  }, [data?.publications, reportsQuery, displayNameFor]);

  const sharedSkills = useMemo(() => data?.shared_skills ?? [], [data?.shared_skills]);

  const filteredSkills = useMemo(() => {
    const q = skillsQuery.trim().toLowerCase();
    return sharedSkills.filter((sk) => {
      if (!q) return true;
      return `${sk.slug} ${sk.title} ${sk.scope_kind} ${sk.channel_name ?? ""} ${sk.channel_id ?? ""} ${sk.status} ${displayNameFor(sk.author_id)}`
        .toLowerCase()
        .includes(q);
    });
  }, [sharedSkills, skillsQuery, displayNameFor]);

  const skillRollbackDecision = useMemo<InlineConfirmDecision | null>(() => {
    if (!rollbackSkill) return null;
    const scopeLabel =
      rollbackSkill.scope_kind === "project"
        ? `Project (${rollbackSkill.channel_name ?? rollbackSkill.channel_id ?? "scoped"})`
        : "Company-wide";
    return {
      id: rollbackSkill.slug,
      revision: String(rollbackSkill.revision),
      title: `Roll back shared skill "${rollbackSkill.slug}"?`,
      consequence:
        rollbackSkill.revision === 1
          ? "Revision 1 skills are deprecated and removed from active employee Desks upon rollback."
          : `Reverts "${rollbackSkill.slug}" from v${rollbackSkill.revision} to its previous approved revision and re-syncs employee Desks.`,
      confirmLabel: "Confirm Skill Rollback",
      destructive: true,
      available: canWrite && !controlsLocked && Boolean(meta?.company_id),
      whatChanges: [
        { label: "Skill", value: `${rollbackSkill.slug} (v${rollbackSkill.revision})` },
        { label: "Audience Scope", value: scopeLabel },
      ],
      whatStaysUntouched: [
        { label: "Private Desk Memory", value: "Employee MEMORY.md and private notes stay untouched" },
        { label: "Audit Trail", value: "Rollback receipt and prior revisions remain preserved" },
      ],
      technicalDetails: [
        { label: "Command", value: "skill.rollback" },
        { label: "Expected Revision", value: String(rollbackSkill.revision) },
        { label: "Artifact ID", value: rollbackSkill.artifact_id },
      ],
      requireReason: true,
      reasonPlaceholder: "Reason for rolling back this shared skill...",
    };
  }, [rollbackSkill, canWrite, controlsLocked, meta?.company_id]);

  if (loading && !data) return <Skeleton label="Loading organization and reports" lines={5} />;
  if (!data) {
    return (
      <Result
        title="Org & Reports unavailable"
        action={
          <Button
            emphasis="soft"
            shape="pill"
            onClick={() => {
              refetch();
              refetchGraph();
            }}
          >
            Retry
          </Button>
        }
      >
        {error ?? "Could not load organization data."}
      </Result>
    );
  }

  const custodyById = new Map(
    data.delegated_hr_custody.archived_employees.map((a) => [`${a.cutoff}-${a.agent_id}`, a])
  );
  const custodyCols: DataColumn[] = [
    {
      id: "cutoff",
      label: "Cutoff",
      kind: "numeric",
      align: "end",
      sortValue: (row) => custodyById.get(row.id)?.cutoff,
    },
    {
      id: "agent",
      label: "Archived Agent",
      kind: "identity",
      sortValue: (row) => custodyById.get(row.id)?.agent_name,
    },
    {
      id: "manager",
      label: "Custody Manager",
      kind: "text",
      sortValue: (row) => custodyById.get(row.id)?.manager_name,
    },
    {
      id: "employment_revision",
      label: "Employment Rev",
      kind: "text",
      sortValue: (row) => custodyById.get(row.id)?.employment_revision,
    },
    {
      id: "scope",
      label: "Prior Scope",
      kind: "role",
      sortValue: (row) => custodyById.get(row.id)?.previous_scope,
    },
    {
      id: "reason",
      label: "Reason",
      kind: "text",
      sortValue: (row) => custodyById.get(row.id)?.reason,
    },
  ];
  const custodyRows: DataRow[] = data.delegated_hr_custody.archived_employees.map((a) => ({
    id: `${a.cutoff}-${a.agent_id}`,
    cells: {
      cutoff: <Text className="sd-tabular">#{a.cutoff}</Text>,
      agent: (
        <Stack gap={2}>
          <Text variant="body">{a.agent_name}</Text>
          <Text variant="meta" className="sd-mono">
            {a.agent_id}
          </Text>
        </Stack>
      ),
      manager: `${a.manager_name} (${a.manager_id})`,
      employment_revision: (
        <Inline gap={6} align="center">
          <Text className="sd-mono">{a.employment_revision}</Text>
          <CopyButton value={a.employment_revision} presentation="quiet" />
        </Inline>
      ),
      scope: a.previous_scope,
      reason: a.reason,
    },
  }));

  const togglePub = (assetId: string) => {
    setExpandedPubs((prev) => {
      const next = new Set(prev);
      if (next.has(assetId)) next.delete(assetId);
      else next.add(assetId);
      return next;
    });
  };

  return (
    <Stack gap={16}>
      <PageHeader
        title="Reports"
        detail="Published company assets, employee roster, and delegated HR custody audit"
      />

      <Tabs
        label="Organization sections"
        presentation="pill"
        value={tab}
        onValueChange={setTab}
        items={[
          {
            id: "roster",
            label: `Roster (${filteredRoster.length})`,
            panel: tab === "roster" ? (
              <Card title="Company Roster" variant="raised">
                <Stack gap={12}>
                  <Stack gap={8}>
                    <FilterBar
                      label="Filter roster"
                      hiddenLabel
                      placeholder="Filter by agent, role, grant scope, or status..."
                      size="compact"
                      query={rosterQuery}
                      onQueryChange={setRosterQuery}
                    />
                    <Inline justify="end">
                      <Switch
                        label="Show archived"
                        checked={showArchived}
                        onCheckedChange={setShowArchived}
                      />
                    </Inline>
                  </Stack>
                  {filteredRoster.length === 0 ? (
                    <EmptyResult
                      query={rosterQuery}
                      onClear={() => setRosterQuery("")}
                    />
                  ) : (
                    <List label="Company agents" divided>
                      {filteredRoster.map((agent) => {
                        const graphNode = graphById.get(agent.agent_id);
                        const derivedAvatarState = normalizeAvatarState(
                          graphNode?.avatar_state ??
                            agent.avatar_state ??
                            (agent.archived ? "done" : "ready")
                        );
                        const derivedLiveStatus =
                          graphNode?.live_status ??
                          agent.live_status ??
                          (agent.archived ? "archived" : "active");
                        const derivedStatusLabel = formatLiveStatusLabel(
                          derivedLiveStatus,
                          graphNode?.waiting_on ?? agent.waiting_on,
                          agent.archived
                        );

                        return (
                          <li key={agent.agent_id} className="yg-list-item sd-list-row-padded">
                            <div data-focus-id={`org-agent-${agent.agent_id}`}>
                              <Stack gap={6}>
                                <AgentRow
                                  agent={{
                                    id: agent.agent_id,
                                    name: agent.display_name,
                                    role: `${agent.role_label} · ${derivedStatusLabel}`,
                                    state: derivedAvatarState,
                                    art: normalizeAvatarVariant(agent.avatar_variant),
                                    preview: `${agent.grant_scope || "No grant"} · ${agent.memory_summary.file_count} memory ${agent.memory_summary.file_count === 1 ? "file" : "files"}`,
                                  }}
                                  onSelect={() =>
                                    navigate(`/agents/${encodeURIComponent(agent.agent_id)}`, {
                                      focusReturnId: `org-agent-${agent.agent_id}`,
                                    })
                                  }
                                />
                                <Inline gap={8} align="center" wrap>
                                  <Badge
                                    tone={
                                      agent.archived
                                        ? "neutral"
                                        : derivedLiveStatus === "blocked"
                                          ? "danger"
                                          : "brand"
                                    }
                                    dot={false}
                                  >
                                    {derivedStatusLabel}
                                  </Badge>
                                  <Text variant="meta">
                                    Event Offset: #{agent.last_event_seq ?? 0} · Budget:{" "}
                                    {formatMinorCurrency(agent.monthly_budget_minor)}
                                  </Text>
                                </Inline>
                              </Stack>
                            </div>
                          </li>
                        );
                      })}
                    </List>
                  )}
                </Stack>
              </Card>
            ) : null,
          },
          {
            id: "reports",
            label: `Published Reports (${data.publications.length})`,
            panel: tab === "reports" ? (
              <Card title="Selective Company Publications" variant="raised">
                <Stack gap={12}>
                  <FilterBar
                    label="Filter published reports"
                    hiddenLabel
                    placeholder="Filter by asset ID, author, project, work item, or content..."
                    size="compact"
                    query={reportsQuery}
                    onQueryChange={setReportsQuery}
                  />
                  {data.publications.length === 0 ? (
                    <Text variant="help">No published company reports yet.</Text>
                  ) : filteredPublications.length === 0 ? (
                    <EmptyResult query={reportsQuery} onClear={() => setReportsQuery("")} />
                  ) : (
                    <List label="Published company reports" divided>
                      {filteredPublications.map((p) => {
                        const isLong = p.content.length > 220;
                        const isExpanded = expandedPubs.has(p.asset_id);
                        const bodyText =
                          isLong && !isExpanded ? `${p.content.slice(0, 220)}…` : p.content;
                        const audienceList =
                          p.audience.length > 0 ? p.audience : ["internal"];

                        return (
                          <li key={p.asset_id} className="yg-list-item sd-list-row-padded">
                            <Surface variant="surface" density="compact">
                              <Stack gap={8}>
                                <Inline justify="between" align="center" gap={8} wrap>
                                  <Inline gap={6} align="center" wrap>
                                    <Heading level={4}>Report {p.asset_id}</Heading>
                                    <CopyButton value={p.asset_id} presentation="quiet" />
                                    <Text variant="meta">
                                      {p.author_name} ({p.author_role}) · #{p.project_id} · Work item:{" "}
                                      {p.work_item_id}
                                    </Text>
                                  </Inline>
                                  <Inline gap={6} align="center" wrap>
                                    {audienceList.map((aud) => (
                                      <Badge
                                        key={aud}
                                        tone="neutral"
                                        variant="outline"
                                        dot={false}
                                      >
                                        {displayNameFor(aud)}
                                      </Badge>
                                    ))}
                                  </Inline>
                                </Inline>
                                <Text variant="body">{bodyText}</Text>
                                <Inline gap={8} align="center" wrap>
                                  <Button
                                    emphasis="soft"
                                    size="compact"
                                    shape="pill"
                                    onClick={() =>
                                      askCeo({
                                        kind: "shared_publication",
                                        id: p.asset_id,
                                        label: `Report ${p.asset_id} by ${p.author_name}`,
                                      })
                                    }
                                  >
                                    Ask CEO about this report
                                  </Button>
                                  <Button
                                    emphasis="quiet"
                                    size="compact"
                                    shape="pill"
                                    onClick={() =>
                                      navigate(`/agents/${encodeURIComponent(p.author_id)}`)
                                    }
                                  >
                                    View author
                                  </Button>
                                  {isLong ? (
                                    <Button
                                      emphasis="quiet"
                                      size="compact"
                                      shape="pill"
                                      aria-expanded={isExpanded}
                                      onClick={() => togglePub(p.asset_id)}
                                    >
                                      {isExpanded ? "Collapse" : "Show full report"}
                                    </Button>
                                  ) : null}
                                </Inline>
                              </Stack>
                            </Surface>
                          </li>
                        );
                      })}
                    </List>
                  )}
                </Stack>
              </Card>
            ) : null,
          },
          {
            id: "skills",
            label: `Shared Skills (${sharedSkills.length})`,
            panel: tab === "skills" ? (
              <Card
                title="Shared Procedural Skills Governance"
                description="Company-wide and project-scoped skills projected into employee Desks"
                variant="raised"
              >
                <Stack gap={12}>
                  <FilterBar
                    label="Filter shared skills"
                    hiddenLabel
                    placeholder="Filter by slug, title, company/project scope, status, or author..."
                    size="compact"
                    query={skillsQuery}
                    onQueryChange={setSkillsQuery}
                  />
                  {skillRollbackDecision && rollbackSkill ? (
                    <ControlledInlineConfirm
                      key={`${rollbackSkill.slug}:${rollbackSkill.revision}`}
                      open={Boolean(rollbackSkill)}
                      decision={skillRollbackDecision}
                      pending={outbox.lifecycle === "submitting"}
                      onCancel={() => setRollbackSkill(null)}
                      onConfirm={async ({ id, revision, reason }) => {
                        if (!meta?.company_id) return;
                        const lifecycle = await dispatchCommand({
                          company_id: meta.company_id,
                          command_id: newCommandId("skill-rb"),
                          command_type: "skill.rollback",
                          contract_version: "1",
                          preconditions: { expected_revision: Number(revision) },
                          payload: {
                            slug: id,
                            expected_revision: Number(revision),
                            reason,
                          },
                          label: `Roll back shared skill ${id} (v${revision})`,
                          sent_ns: Date.now() * 1_000_000,
                        });
                        if (
                          lifecycle === "applied" ||
                          lifecycle === "accepted" ||
                          lifecycle === "unknown"
                        ) {
                          setRollbackSkill(null);
                          refetch();
                        }
                      }}
                    />
                  ) : null}
                  {sharedSkills.length === 0 ? (
                    <Text variant="help">No shared procedural skills approved yet.</Text>
                  ) : filteredSkills.length === 0 ? (
                    <EmptyResult
                      query={skillsQuery}
                      onClear={() => setSkillsQuery("")}
                    />
                  ) : (
                    <List label="Shared procedural skills" divided>
                      {filteredSkills.map((sk) => {
                        const isProject = sk.scope_kind === "project";
                        const scopeText = isProject
                          ? `Project · ${sk.channel_name ?? sk.channel_id ?? "scoped"}`
                          : "Company-wide";
                        return (
                          <li key={sk.artifact_id} className="yg-list-item sd-list-row-padded">
                            <Surface variant="surface" density="compact">
                              <Stack gap={8}>
                                <Inline justify="between" align="center" gap={8} wrap>
                                  <Inline gap={8} align="center" wrap>
                                    <Heading level={4}>{sk.title}</Heading>
                                    <Text variant="meta" className="sd-mono">
                                      {sk.slug} · v{sk.revision}
                                    </Text>
                                    <Badge
                                      tone={
                                        sk.status === "deprecated"
                                          ? "neutral"
                                          : isProject
                                            ? "brand"
                                            : "success"
                                      }
                                      variant="soft"
                                      dot={false}
                                    >
                                      {sk.status === "deprecated"
                                        ? "Deprecated"
                                        : scopeText}
                                    </Badge>
                                  </Inline>
                                  {sk.status === "active" && canWrite ? (
                                    <Button
                                      emphasis="soft"
                                      size="compact"
                                      shape="pill"
                                      disabled={controlsLocked}
                                      onClick={() => setRollbackSkill(sk)}
                                    >
                                      Roll back
                                    </Button>
                                  ) : null}
                                </Inline>
                                <Text variant="meta">
                                  Scope: {scopeText} · Author: {displayNameFor(sk.author_id)} ·
                                  Updated: {formatNsWithClock(sk.updated_at_ns, "Unknown")}
                                </Text>
                              </Stack>
                            </Surface>
                          </li>
                        );
                      })}
                    </List>
                  )}
                </Stack>
              </Card>
            ) : null,
          },
          {
            id: "custody",
            label: `Delegated HR Custody (${custodyRows.length})`,
            panel: tab === "custody" ? (
              <Stack gap={12}>
                <Notice title={data.delegated_hr_custody.policy_notice} tone="neutral">
                  Hiring and offboarding custody transfers are delegated to Founder ·
                  CEO under standing authority. Board members inspect offboarding custody transfers
                  here read-only.
                </Notice>
                <Card
                  title="Archived Employees & Custody Ledger"
                  variant="raised"
                  className="sd-ledger-card"
                >
                  {custodyRows.length === 0 ? (
                    <Text variant="help">No archived employees recorded.</Text>
                  ) : (
                    <DataTable
                      caption="Delegated HR custody ledger"
                      columns={custodyCols}
                      rows={custodyRows}
                    />
                  )}
                </Card>
              </Stack>
            ) : null,
          },
        ]}
      />
    </Stack>
  );
}
