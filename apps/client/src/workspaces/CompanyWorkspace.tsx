import {
  Badge,
  Button,
  ButtonGroup,
  EmptyResult,
  Heading,
  Inline,
  List,
  ListRow,
  Notice,
  SearchField,
  Stack,
  Surface,
  Tabs,
  Text,
  Textarea,
  TextField,
} from "@openboa/yogurt";
import { FreeCultureTray, LivingCultureAvatar } from "@openboa/yogurt/agent-kit";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useSovereignNode } from "../state/nodeStore";

interface CharterDraftState {
  readonly content: string;
  readonly baseHead: string;
}

function CharterTab({
  liveHead,
  content,
  draft,
  saving,
  isDisconnected,
  onChange,
  onReload,
  onSave,
}: {
  readonly liveHead: string | null;
  readonly content: string;
  readonly draft: CharterDraftState | null;
  readonly saving: boolean;
  readonly isDisconnected: boolean;
  readonly onChange: (nextVal: string) => void;
  readonly onReload: () => void;
  readonly onSave: () => void;
}) {
  const isStale = draft !== null && liveHead !== null && draft.baseHead !== liveHead;
  return (
    <Surface variant="raised" className="sd-panel">
      <Stack gap={12}>
        <Inline justify="between" align="center" wrap gap={8}>
          <Heading level={3}>COMPANY.md Charter</Heading>
          <Text variant="meta" mono>
            head: {liveHead?.slice(0, 10) ?? "—"}
          </Text>
        </Inline>
        <Textarea
          label="Charter markdown"
          hiddenLabel
          rows={14}
          value={content}
          disabled={isDisconnected || saving}
          onChange={(e) => onChange(e.target.value)}
        />
        {isStale ? (
          <Notice title="Charter Changed on Main" tone="warning">
            Another commit updated COMPANY.md since editing started. Saving will fail CAS until you
            reload the latest revision.
          </Notice>
        ) : null}
        <Inline justify="end" gap={8}>
          {draft !== null ? (
            <Button emphasis="quiet" size="compact" disabled={saving} onClick={onReload}>
              Reload Latest
            </Button>
          ) : null}
          <Button
            emphasis="filled"
            tone="brand"
            disabled={isDisconnected || saving || draft === null || !draft.baseHead}
            pending={saving}
            onClick={onSave}
          >
            Commit Charter
          </Button>
        </Inline>
      </Stack>
    </Surface>
  );
}

export function CompanyWorkspace() {
  const { client, activeCompany, connectionStatus, refreshAll } = useSovereignNode();
  const [tab, setTab] = useState("charter");
  const [charterDraft, setCharterDraft] = useState<CharterDraftState | null>(null);
  const [charterSaving, setCharterSaving] = useState(false);
  const [selectedPath, setSelectedPath] = useState("COMPANY.md");
  const [searchTerm, setSearchTerm] = useState("");
  const [agentSlug, setAgentSlug] = useState("");
  const [agentName, setAgentName] = useState("");
  const [agentRole, setAgentRole] = useState("");
  const [agentModel, setAgentModel] = useState("gpt-6-luna");
  const [statusNote, setStatusNote] = useState<string | null>(null);

  const companyId = activeCompany?.company_id ?? null;
  const isDisconnected = connectionStatus === "disconnected";

  const charterQuery = useQuery({
    queryKey: ["company", companyId, "file", "COMPANY.md"],
    enabled: companyId !== null,
    queryFn: ({ signal }) => {
      if (companyId === null) throw new Error("No company");
      return client.getWorkspaceFile(companyId, "COMPANY.md", signal);
    },
  });

  const agentsQuery = useQuery({
    queryKey: ["company", companyId, "agents"],
    enabled: companyId !== null,
    queryFn: async ({ signal }) => {
      if (companyId === null) return [];
      return (await client.listAgents(companyId, { signal })).items;
    },
  });

  const treeQuery = useQuery({
    queryKey: ["company", companyId, "tree"],
    enabled: companyId !== null,
    queryFn: ({ signal }) => {
      if (companyId === null) return Promise.resolve({ headCommitSha: null, entries: [] });
      return client.getWorkspaceTree(companyId, signal);
    },
  });

  const activeFileQuery = useQuery({
    queryKey: ["company", companyId, "file", selectedPath],
    enabled: companyId !== null && tab === "workspace",
    queryFn: ({ signal }) => {
      if (companyId === null) throw new Error("No company");
      return client.getWorkspaceFile(companyId, selectedPath, signal);
    },
  });

  const searchQuery = useQuery({
    queryKey: ["company", companyId, "search", searchTerm],
    enabled: companyId !== null && searchTerm.trim().length >= 2,
    queryFn: async ({ signal }) => {
      if (companyId === null) return { results: [], coverage_complete: true, has_more: false };
      return client.searchWorkspace(companyId, searchTerm.trim(), signal);
    },
  });

  if (!activeCompany) {
    return <EmptyResult title="Select a company" description="No active company is selected." />;
  }

  const liveCharterHead = charterQuery.data?.head_commit_sha ?? null;
  const charterContent = charterDraft?.content ?? charterQuery.data?.content ?? "";
  const agents = agentsQuery.data ?? [];
  const treeEntries = treeQuery.data?.entries ?? [];

  const handleSaveCharter = async () => {
    if (charterSaving || charterDraft === null || !charterDraft.baseHead) return;
    const submitted = charterDraft;
    setCharterSaving(true);
    setStatusNote(null);
    try {
      await client.putWorkspaceFile(activeCompany.company_id, {
        path: "COMPANY.md",
        content: submitted.content,
        expected_head_sha: submitted.baseHead,
        message: "Refine COMPANY.md charter",
      });
      setCharterDraft((cur) => (cur === submitted ? null : cur));
      setStatusNote("Charter committed atomically to main.");
      await refreshAll();
    } catch (err: unknown) {
      setStatusNote(err instanceof Error ? err.message : "Charter commit failed.");
    } finally {
      setCharterSaving(false);
    }
  };

  const handleCreateAgent = async () => {
    if (!agentSlug.trim() || !agentName.trim()) return;
    setStatusNote(null);
    try {
      await client.createAgent(activeCompany.company_id, {
        slug: agentSlug.trim(),
        name: agentName.trim(),
        role_summary: agentRole.trim(),
        model_preference: agentModel.trim() || "gpt-6-luna",
      });
      setAgentSlug("");
      setAgentName("");
      setAgentRole("");
      setStatusNote("Agent created with default P3 self-evolution trigger.");
      await refreshAll();
    } catch (err: unknown) {
      setStatusNote(err instanceof Error ? err.message : "Agent creation failed.");
    }
  };

  return (
    <Stack gap={16} className="sd-surface-stack">
      {statusNote ? (
        <Notice title="Company Update" tone="neutral">
          {statusNote}
        </Notice>
      ) : null}

      <Tabs
        label="Company sections"
        value={tab}
        onValueChange={setTab}
        items={[
          {
            id: "charter",
            label: "Charter",
            panel: (
              <CharterTab
                liveHead={liveCharterHead}
                content={charterContent}
                draft={charterDraft}
                saving={charterSaving}
                isDisconnected={isDisconnected}
                onChange={(nextVal) =>
                  setCharterDraft((prev) => ({
                    content: nextVal,
                    baseHead: prev?.baseHead ?? liveCharterHead ?? "",
                  }))
                }
                onReload={() => setCharterDraft(null)}
                onSave={() => void handleSaveCharter()}
              />
            ),
          },
          {
            id: "agents",
            label: "Agents",
            count: agents.length,
            panel: (
              <Stack gap={16}>
                <Surface variant="raised" className="sd-panel">
                  <Stack gap={12}>
                    <Heading level={3}>Hire Persistent Agent</Heading>
                    <div className="sd-form-grid-3">
                      <TextField
                        label="Slug"
                        placeholder="ops-lead"
                        value={agentSlug}
                        onChange={(e) => setAgentSlug(e.target.value)}
                      />
                      <TextField
                        label="Name"
                        placeholder="Ops Lead"
                        value={agentName}
                        onChange={(e) => setAgentName(e.target.value)}
                      />
                      <TextField
                        label="Model"
                        value={agentModel}
                        onChange={(e) => setAgentModel(e.target.value)}
                      />
                    </div>
                    <TextField
                      label="Role summary"
                      placeholder="Owns daily reporting, verification, and release checks."
                      value={agentRole}
                      onChange={(e) => setAgentRole(e.target.value)}
                    />
                    <Inline justify="end">
                      <Button
                        emphasis="filled"
                        tone="brand"
                        disabled={activeCompany.paused || isDisconnected}
                        onClick={() => void handleCreateAgent()}
                      >
                        Create Agent
                      </Button>
                    </Inline>
                  </Stack>
                </Surface>

                <Surface variant="raised" className="sd-panel">
                  {agents.length === 0 ? (
                    <EmptyResult
                      title="No agents yet"
                      description="Create your first persistent agent above to begin autonomous execution."
                    />
                  ) : (
                    <Stack gap={16}>
                      <FreeCultureTray
                        label="Active living agent cultures"
                        cultures={agents.map((a) => ({
                          id: a.agent_id,
                          seed: a.agent_id,
                          state: a.status === "active" ? "working" : "waiting",
                          roleLabel: a.name,
                          summary: a.slug,
                        }))}
                        avatarSize={44}
                      />
                      <List label="Company agents" divided>
                        {agents.map((a) => (
                          <ListRow
                            key={a.agent_id}
                            leading={
                              <LivingCultureAvatar
                                seed={a.agent_id}
                                state={a.status === "active" ? "working" : "waiting"}
                                size={28}
                                label=""
                              />
                            }
                            title={`${a.name} (${a.slug})`}
                            description={`${a.role_summary || "General agent"} · ${a.model_preference}`}
                            inlineMeta={
                              <Badge tone={a.status === "active" ? "success" : "warning"}>
                                {a.status}
                              </Badge>
                            }
                            actions={
                              <ButtonGroup label={`Controls for ${a.slug}`}>
                                {a.status === "active" ? (
                                  <Button
                                    emphasis="soft"
                                    size="compact"
                                    disabled={isDisconnected}
                                    onClick={() =>
                                      void client
                                        .mutateAgentLifecycle(
                                          activeCompany.company_id,
                                          a.agent_id,
                                          "pause",
                                        )
                                        .then(() => refreshAll())
                                        .catch((err: unknown) =>
                                          setStatusNote(
                                            err instanceof Error
                                              ? err.message
                                              : "Failed to pause agent.",
                                          ),
                                        )
                                    }
                                  >
                                    Pause
                                  </Button>
                                ) : a.status === "paused" ? (
                                  <Button
                                    emphasis="soft"
                                    size="compact"
                                    disabled={activeCompany.paused || isDisconnected}
                                    onClick={() =>
                                      void client
                                        .mutateAgentLifecycle(
                                          activeCompany.company_id,
                                          a.agent_id,
                                          "resume",
                                        )
                                        .then(() => refreshAll())
                                        .catch((err: unknown) =>
                                          setStatusNote(
                                            err instanceof Error
                                              ? err.message
                                              : "Failed to resume agent.",
                                          ),
                                        )
                                    }
                                  >
                                    Resume
                                  </Button>
                                ) : null}
                              </ButtonGroup>
                            }
                          />
                        ))}
                      </List>
                    </Stack>
                  )}
                </Surface>
              </Stack>
            ),
          },
          {
            id: "workspace",
            label: "Workspace & Skills",
            count: treeEntries.length,
            panel: (
              <Stack gap={16}>
                <Surface variant="raised" className="sd-panel">
                  <Stack gap={12}>
                    <SearchField
                      label="Search workspace, memory, and skills"
                      value={searchTerm}
                      onValueChange={setSearchTerm}
                      placeholder="Search live Git tree..."
                    />
                    {searchTerm.trim().length >= 2 ? (
                      <List label="Search results" divided>
                        {(searchQuery.data?.results ?? []).map((hit) => (
                          <ListRow
                            key={`${hit.path}:${String(hit.line_number)}`}
                            title={`${hit.path}:${String(hit.line_number)}`}
                            description={hit.snippet}
                            inlineMeta={hit.expired ? <Badge tone="warning">EXPIRED</Badge> : null}
                            onActivate={() => setSelectedPath(hit.path)}
                          />
                        ))}
                      </List>
                    ) : null}
                  </Stack>
                </Surface>

                <div className="sd-split-pane">
                  <Surface variant="raised" className="sd-panel">
                    <List label="Workspace files" divided>
                      {treeEntries.map((entry) => (
                        <ListRow
                          key={entry.path}
                          title={entry.path}
                          description={`${String(entry.size_bytes)} B`}
                          current={entry.path === selectedPath}
                          onActivate={() => setSelectedPath(entry.path)}
                        />
                      ))}
                    </List>
                  </Surface>

                  <Surface variant="raised" className="sd-panel">
                    <Stack gap={8}>
                      <Heading level={4}>{selectedPath}</Heading>
                      <pre className="sd-code-view">
                        {activeFileQuery.data?.content ?? "Select a file to inspect."}
                      </pre>
                    </Stack>
                  </Surface>
                </div>
              </Stack>
            ),
          },
        ]}
      />
    </Stack>
  );
}
