import {
  Badge,
  Button,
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
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";
import type { CursorPage } from "../api/client";
import type {
  AgentItem,
  WorkspaceFileData,
  WorkspaceSearchHit,
  WorkspaceTreeEntry,
} from "../api/types";
import { useSovereignNode } from "../state/nodeStore";

interface QueryLike<T = unknown> {
  readonly data: T | undefined;
  readonly isError: boolean;
  readonly error: Error | null;
  readonly refetch: () => unknown;
}

function QueryGate(p: {
  readonly query: QueryLike;
  readonly label: string;
  readonly children: ReactNode;
}) {
  const err = p.query.isError ? (
    <Notice
      title={`Unable to load ${p.label}`}
      tone="danger"
      action={
        <Button emphasis="quiet" size="compact" onClick={() => void p.query.refetch()}>
          Retry
        </Button>
      }
    >
      {p.query.error?.message ?? `Failed to load ${p.label}.`}
    </Notice>
  ) : null;
  return p.query.data !== undefined ? (
    <Stack gap={12}>
      {err}
      {p.children}
    </Stack>
  ) : (
    (err ?? (
      <Surface variant="raised" className="sd-panel">
        <Text variant="meta">{`Loading ${p.label}…`}</Text>
      </Surface>
    ))
  );
}

function CharterTab(p: {
  readonly liveHead: string | null;
  readonly serverContent: string;
  readonly isDisconnected: boolean;
  readonly onSave: (content: string, baseHead: string) => Promise<boolean>;
}) {
  const [draft, setDraft] = useState<readonly [string, string] | null>(null);
  const [saving, setSaving] = useState(false);
  const locked = p.liveHead === null || p.isDisconnected || saving;
  const isStale = draft !== null && p.liveHead !== null && draft[1] !== p.liveHead;
  const save = async () => {
    if (saving || draft === null || !draft[1]) return;
    const submitted = draft;
    setSaving(true);
    try {
      if (await p.onSave(submitted[0], submitted[1])) {
        setDraft((cur) => (cur === submitted ? null : cur));
      }
    } finally {
      setSaving(false);
    }
  };
  return (
    <Surface variant="raised" className="sd-panel">
      <Stack gap={12}>
        <Inline justify="between" align="center" wrap gap={8}>
          <Heading level={3}>COMPANY.md Charter</Heading>
          <Text variant="meta" mono>
            head: {p.liveHead?.slice(0, 10) ?? "—"}
          </Text>
        </Inline>
        <Textarea
          label="Charter markdown"
          hiddenLabel
          rows={14}
          value={draft ? draft[0] : p.serverContent}
          disabled={locked}
          onChange={(e) => {
            if (!p.liveHead) return;
            const head = p.liveHead;
            setDraft((prev) => [e.target.value, prev ? prev[1] : head]);
          }}
        />
        {isStale ? (
          <Notice title="Charter Changed on Main" tone="warning">
            COMPANY.md changed on main since editing started. Reload the latest revision to save.
          </Notice>
        ) : null}
        <Inline justify="end" gap={8}>
          {draft !== null ? (
            <Button
              emphasis="quiet"
              size="compact"
              disabled={saving}
              onClick={() => setDraft(null)}
            >
              Reload Latest
            </Button>
          ) : null}
          <Button
            emphasis="filled"
            tone="brand"
            disabled={locked || draft === null || !draft[1]}
            pending={saving}
            onClick={() => void save()}
          >
            Commit Charter
          </Button>
        </Inline>
      </Stack>
    </Surface>
  );
}

function AgentRow(p: {
  readonly agent: AgentItem;
  readonly isPaused: boolean;
  readonly isDisconnected: boolean;
  readonly onMutate: (agentId: string, action: "pause" | "resume") => void;
}) {
  const a = p.agent;
  const active = a.status === "active";
  const action = active ? "pause" : a.status === "paused" ? "resume" : null;
  return (
    <ListRow
      leading={
        <LivingCultureAvatar
          seed={a.agent_id}
          state={active ? "working" : "waiting"}
          size={28}
          label=""
        />
      }
      title={`${a.name} (${a.slug})`}
      description={`${a.role_summary || "General agent"} · ${a.model_preference}`}
      inlineMeta={<Badge tone={active ? "success" : "warning"}>{a.status}</Badge>}
      actions={
        action ? (
          <Button
            emphasis="soft"
            size="compact"
            disabled={p.isDisconnected || (!active && p.isPaused)}
            onClick={() => p.onMutate(a.agent_id, action)}
          >
            {active ? "Pause" : "Resume"}
          </Button>
        ) : null
      }
    />
  );
}

function AgentsTab(p: {
  readonly isPaused: boolean;
  readonly isDisconnected: boolean;
  readonly query: QueryLike<{ readonly pages: readonly CursorPage<AgentItem>[] }> & {
    readonly hasNextPage: boolean;
    readonly isFetchingNextPage: boolean;
    readonly fetchNextPage: () => unknown;
  };
  readonly onCreate: (input: {
    readonly slug: string;
    readonly name: string;
    readonly role_summary: string;
    readonly model_preference: string;
  }) => Promise<boolean>;
  readonly onMutate: (agentId: string, action: "pause" | "resume") => void;
}) {
  const agents = (p.query.data?.pages ?? []).flatMap((pg) => pg.items);
  const [slug, setSlug] = useState("");
  const [name, setName] = useState("");
  const [role, setRole] = useState("");
  const [model, setModel] = useState("gpt-6-luna");
  const submit = async () => {
    if (!slug.trim() || !name.trim()) return;
    const ok = await p.onCreate({
      slug: slug.trim(),
      name: name.trim(),
      role_summary: role.trim(),
      model_preference: model.trim() || "gpt-6-luna",
    });
    if (ok) {
      setSlug("");
      setName("");
      setRole("");
    }
  };
  return (
    <Stack gap={16}>
      <Surface variant="raised" className="sd-panel">
        <Stack gap={12}>
          <Heading level={3}>Hire Persistent Agent</Heading>
          <div className="sd-form-grid-3">
            <TextField
              label="Slug"
              placeholder="ops-lead"
              value={slug}
              onChange={(e) => setSlug(e.target.value)}
            />
            <TextField
              label="Name"
              placeholder="Ops Lead"
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
            <TextField label="Model" value={model} onChange={(e) => setModel(e.target.value)} />
          </div>
          <TextField
            label="Role summary"
            placeholder="Owns daily reporting, verification, and release checks."
            value={role}
            onChange={(e) => setRole(e.target.value)}
          />
          <Inline justify="end">
            <Button
              emphasis="filled"
              tone="brand"
              disabled={p.isPaused || p.isDisconnected}
              onClick={() => void submit()}
            >
              Create Agent
            </Button>
          </Inline>
        </Stack>
      </Surface>
      <QueryGate query={p.query} label="agents">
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
                  <AgentRow
                    key={a.agent_id}
                    agent={a}
                    isPaused={p.isPaused}
                    isDisconnected={p.isDisconnected}
                    onMutate={p.onMutate}
                  />
                ))}
              </List>
              {p.query.hasNextPage ? (
                <Inline justify="between" align="center" wrap gap={8}>
                  <Text variant="meta">Partial coverage: more agents available.</Text>
                  <Button
                    emphasis="quiet"
                    size="compact"
                    pending={p.query.isFetchingNextPage}
                    onClick={() => void p.query.fetchNextPage()}
                  >
                    Load more agents
                  </Button>
                </Inline>
              ) : null}
            </Stack>
          )}
        </Surface>
      </QueryGate>
    </Stack>
  );
}

function WorkspaceTab(p: {
  readonly searchTerm: string;
  readonly onSearchChange: (v: string) => void;
  readonly selectedPath: string;
  readonly onSelectPath: (path: string) => void;
  readonly searchQuery: QueryLike<{
    readonly results: readonly WorkspaceSearchHit[];
    readonly coverage_complete: boolean;
    readonly has_more: boolean;
  }>;
  readonly treeQuery: QueryLike<{ readonly entries: readonly WorkspaceTreeEntry[] }>;
  readonly fileQuery: QueryLike<WorkspaceFileData>;
}) {
  const searchPartial = Boolean(
    p.searchQuery.data && (!p.searchQuery.data.coverage_complete || p.searchQuery.data.has_more),
  );
  return (
    <Stack gap={16}>
      <Surface variant="raised" className="sd-panel">
        <Stack gap={12}>
          <SearchField
            label="Search workspace, memory, and skills"
            value={p.searchTerm}
            onValueChange={p.onSearchChange}
            placeholder="Search live Git tree..."
          />
          {p.searchTerm.trim().length >= 2 ? (
            <QueryGate query={p.searchQuery} label="workspace search">
              {searchPartial ? (
                <Notice title="Partial Search Coverage" tone="warning">
                  Search results were truncated or reached scan limits; narrow your query to inspect
                  omitted matches.
                </Notice>
              ) : null}
              <List label="Search results" divided>
                {(p.searchQuery.data?.results ?? []).map((hit) => (
                  <ListRow
                    key={`${hit.path}:${String(hit.line_number)}`}
                    title={`${hit.path}:${String(hit.line_number)}`}
                    description={hit.snippet}
                    inlineMeta={hit.expired ? <Badge tone="warning">EXPIRED</Badge> : null}
                    onActivate={() => p.onSelectPath(hit.path)}
                  />
                ))}
              </List>
            </QueryGate>
          ) : null}
        </Stack>
      </Surface>
      <div className="sd-split-pane">
        <QueryGate query={p.treeQuery} label="workspace tree">
          <Surface variant="raised" className="sd-panel">
            <List label="Workspace files" divided>
              {(p.treeQuery.data?.entries ?? []).map((entry) => (
                <ListRow
                  key={entry.path}
                  title={entry.path}
                  description={`${String(entry.size_bytes)} B`}
                  current={entry.path === p.selectedPath}
                  onActivate={() => p.onSelectPath(entry.path)}
                />
              ))}
            </List>
          </Surface>
        </QueryGate>
        <QueryGate query={p.fileQuery} label={p.selectedPath}>
          <Surface variant="raised" className="sd-panel">
            <Stack gap={8}>
              <Heading level={4}>{p.selectedPath}</Heading>
              <pre className="sd-code-view">
                {p.fileQuery.data?.content ?? "Select a file to inspect."}
              </pre>
            </Stack>
          </Surface>
        </QueryGate>
      </div>
    </Stack>
  );
}

const NO_CURSOR: string | null = null;
function useCompanyQuery<T>(
  cid: string | null,
  key: readonly unknown[],
  extraEnabled: boolean,
  load: (companyId: string, signal: AbortSignal) => Promise<T>,
) {
  return useQuery({
    queryKey: ["company", cid, ...key],
    enabled: cid !== null && extraEnabled,
    queryFn: ({ signal }) => (cid ? load(cid, signal) : Promise.reject(new Error("No company"))),
  });
}

export function CompanyWorkspace() {
  const { client, activeCompany, connectionStatus, refreshAll } = useSovereignNode();
  const [tab, setTab] = useState("charter");
  const [selectedPath, setSelectedPath] = useState("COMPANY.md");
  const [searchTerm, setSearchTerm] = useState("");
  const [statusNote, setStatusNote] = useState<string | null>(null);
  const cid = activeCompany?.company_id ?? null;
  const isDisconnected = connectionStatus === "disconnected";
  const charterQuery = useCompanyQuery(cid, ["file", "COMPANY.md"], true, (id, s) =>
    client.getWorkspaceFile(id, "COMPANY.md", s),
  );
  const activeFileQuery = useCompanyQuery(
    cid,
    ["file", selectedPath],
    tab === "workspace",
    (id, s) => client.getWorkspaceFile(id, selectedPath, s),
  );
  const agentsQuery = useInfiniteQuery({
    queryKey: ["company", cid, "agents"],
    enabled: cid !== null,
    initialPageParam: NO_CURSOR,
    queryFn: ({ pageParam, signal }) =>
      cid
        ? client.listAgents(cid, { cursor: pageParam, limit: 50, signal })
        : Promise.reject(new Error("No company")),
    getNextPageParam: (pg) => (pg.has_more ? pg.next_cursor : undefined),
  });
  const treeQuery = useCompanyQuery(cid, ["tree"], true, (id, s) => client.getWorkspaceTree(id, s));
  const searchQuery = useCompanyQuery(
    cid,
    ["search", searchTerm],
    searchTerm.trim().length >= 2,
    (id, s) => client.searchWorkspace(id, searchTerm.trim(), s),
  );
  if (!activeCompany || !cid) {
    return <EmptyResult title="Select a company" description="No active company is selected." />;
  }
  const runMutation = async (work: () => Promise<unknown>, okMsg: string, errMsg: string) => {
    setStatusNote(null);
    try {
      await work();
      setStatusNote(okMsg);
      await refreshAll();
      return true;
    } catch (err: unknown) {
      setStatusNote(err instanceof Error ? err.message : errMsg);
      return false;
    }
  };
  const saveCharter = (content: string, baseHead: string) =>
    runMutation(
      () =>
        client.putWorkspaceFile(cid, {
          path: "COMPANY.md",
          content,
          expected_head_sha: baseHead,
          message: "Refine COMPANY.md charter",
        }),
      "Charter committed atomically to main.",
      "Charter commit failed.",
    );
  const items = [
    {
      id: "charter",
      label: "Charter",
      panel: (
        <QueryGate query={charterQuery} label="charter">
          <CharterTab
            key={cid}
            liveHead={charterQuery.data?.head_commit_sha ?? null}
            serverContent={charterQuery.data?.content ?? ""}
            isDisconnected={isDisconnected}
            onSave={saveCharter}
          />
        </QueryGate>
      ),
    },
    {
      id: "agents",
      label: "Agents",
      count: (agentsQuery.data?.pages ?? []).reduce((n, pg) => n + pg.items.length, 0),
      panel: (
        <AgentsTab
          isPaused={activeCompany.paused}
          isDisconnected={isDisconnected}
          query={agentsQuery}
          onCreate={(input) =>
            runMutation(
              () => client.createAgent(cid, input),
              "Agent created with default P3 self-evolution trigger.",
              "Agent creation failed.",
            )
          }
          onMutate={(id, action) =>
            void runMutation(
              () => client.mutateAgentLifecycle(cid, id, action),
              `Agent ${action}d.`,
              `Failed to ${action} agent.`,
            )
          }
        />
      ),
    },
    {
      id: "workspace",
      label: "Workspace & Skills",
      count: treeQuery.data?.entries.length ?? 0,
      panel: (
        <WorkspaceTab
          searchTerm={searchTerm}
          onSearchChange={setSearchTerm}
          selectedPath={selectedPath}
          onSelectPath={setSelectedPath}
          searchQuery={searchQuery}
          treeQuery={treeQuery}
          fileQuery={activeFileQuery}
        />
      ),
    },
  ];
  return (
    <Stack gap={16} className="sd-surface-stack">
      {statusNote ? (
        <Notice title="Company Update" tone="neutral">
          {statusNote}
        </Notice>
      ) : null}
      <Tabs label="Company sections" value={tab} onValueChange={setTab} items={items} />
    </Stack>
  );
}
