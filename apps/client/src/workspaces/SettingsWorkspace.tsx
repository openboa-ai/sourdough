import {
  Badge,
  Button,
  Divider,
  EmptyResult,
  Grid,
  Heading,
  Inline,
  List,
  ListRow,
  MetricCard,
  Notice,
  Stack,
  Surface,
  Tabs,
  Text,
} from "@openboa/yogurt";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";
import type { CursorPage } from "../api/client";
import type {
  CompanySummary,
  ConnectorItem,
  DeviceItem,
  MemberItem,
  PolicyEnvelope,
  SecretItem,
} from "../api/types";
import { formatMicrosUsd, formatUtcShort } from "../state/format";
import { useSovereignNode } from "../state/nodeStore";

const INITIAL_CURSOR: string | null = null;
const EMPTY_PAGE = { items: [], next_cursor: null, has_more: false } as const;

interface QueryStatusLike {
  readonly isPending: boolean;
  readonly isError: boolean;
  readonly error: Error | null;
  readonly refetch: () => unknown;
}

function useSettingsCursorList<T>(
  cid: string | null,
  key: readonly unknown[],
  load: (
    companyId: string,
    opts: { cursor: string | null; limit: number; signal: AbortSignal },
  ) => Promise<CursorPage<T>>,
) {
  const q = useInfiniteQuery({
    queryKey: ["company", cid, ...key],
    enabled: cid !== null,
    initialPageParam: INITIAL_CURSOR,
    queryFn: ({ pageParam, signal }) =>
      cid ? load(cid, { cursor: pageParam, limit: 50, signal }) : Promise.resolve(EMPTY_PAGE),
    getNextPageParam: (pg) => (pg.has_more ? pg.next_cursor : undefined),
  });
  return {
    items: (q.data?.pages ?? []).flatMap((pg) => pg.items),
    isPending: q.isPending,
    isError: q.isError,
    error: q.error,
    hasMore: q.hasNextPage,
    loadingMore: q.isFetchingNextPage,
    refetch: () => void q.refetch(),
    loadMore: () => void q.fetchNextPage(),
  };
}

type SettingsCursorList<T> = ReturnType<typeof useSettingsCursorList<T>>;

function SettingsQueryGate(p: {
  readonly query: QueryStatusLike;
  readonly hasData: boolean;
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
      {p.query.error?.message ?? `Failed to load ${p.label} from Sovereign Node.`}
    </Notice>
  ) : null;
  return p.hasData ? (
    <Stack gap={12}>
      {err}
      {p.children}
    </Stack>
  ) : (
    (err ??
      (p.query.isPending ? (
        <Surface variant="raised" className="sd-panel">
          <Text variant="meta">{`Loading ${p.label}…`}</Text>
        </Surface>
      ) : (
        p.children
      )))
  );
}

function SettingsPaginationFooter<T>(p: {
  readonly query: SettingsCursorList<T>;
  readonly label: string;
}) {
  return p.query.hasMore ? (
    <Inline justify="between" align="center" wrap gap={8}>
      <Text variant="meta">{`Partial coverage: more ${p.label} available.`}</Text>
      <Button
        emphasis="quiet"
        size="compact"
        pending={p.query.loadingMore}
        onClick={p.query.loadMore}
      >
        {`Load more ${p.label}`}
      </Button>
    </Inline>
  ) : null;
}

function PolicyPanel({ envelope }: { readonly envelope: PolicyEnvelope | undefined }) {
  if (!envelope) {
    return (
      <Surface variant="raised" className="sd-panel">
        <Text variant="meta">Loading company policy...</Text>
      </Surface>
    );
  }
  const p = envelope.policy;
  return (
    <Surface variant="raised" className="sd-panel">
      <Stack gap={16}>
        <Inline justify="between" align="center" wrap gap={8}>
          <Heading level={3}>Five-Axis Autonomy Policy</Heading>
          <Badge tone="neutral">v{String(envelope.version)}</Badge>
        </Inline>

        <Grid gap={12} className="sd-vital-grid">
          <MetricCard
            label="Daily Operating Budget"
            value={formatMicrosUsd(p.daily_budget_micros ?? 0)}
            detail={
              p.monthly_budget_micros != null
                ? `Monthly cap ${formatMicrosUsd(p.monthly_budget_micros)}`
                : "No monthly cap"
            }
          />
          <MetricCard
            label="Max Task Cost"
            value={formatMicrosUsd(p.max_task_cost_micros ?? 0)}
            detail="Per-task hard stop"
          />
          <MetricCard
            label="Autonomous Financial Limit"
            value={formatMicrosUsd(p.financial_auto_limit_micros ?? 0)}
            detail={`Daily cap ${formatMicrosUsd(p.daily_financial_limit_micros ?? 0)}`}
          />
          <MetricCard
            label="Concurrency"
            value={String(p.max_concurrent_sessions ?? 4)}
            detail={p.default_sandbox_image ?? "sourdough-sandbox:local"}
          />
        </Grid>

        <Divider />

        <Stack gap={6}>
          <Text variant="label">Outbound Allowlist</Text>
          <Text variant="meta" mono>
            Connectors: {(p.allowed_connectors ?? []).join(", ") || "(none allowed by default)"}
          </Text>
          <Text variant="meta" mono>
            Hosts: {(p.allowed_hosts ?? []).join(", ") || "(none allowed by default)"}
          </Text>
        </Stack>
      </Stack>
    </Surface>
  );
}

function ConnectorsPanel({ query }: { readonly query: SettingsCursorList<ConnectorItem> }) {
  const connectors = query.items;
  return (
    <SettingsQueryGate query={query} hasData={connectors.length > 0} label="connectors">
      <Surface variant="raised" className="sd-panel">
        {connectors.length === 0 ? (
          <EmptyResult
            title="No external connectors configured"
            description="Add typed MCP, HTTP, Git HTTPS, or Channel connectors via CLI or API."
          />
        ) : (
          <Stack gap={12}>
            <List label="Company connectors" divided>
              {connectors.map((c) => (
                <ListRow
                  key={c.connector_id}
                  title={c.slug}
                  description={`${c.kind} · v${String(c.version)}`}
                  inlineMeta={
                    <Badge tone={c.status === "active" ? "success" : "warning"}>{c.status}</Badge>
                  }
                />
              ))}
            </List>
            <SettingsPaginationFooter query={query} label="connectors" />
          </Stack>
        )}
      </Surface>
    </SettingsQueryGate>
  );
}

function MembersAndDevicesPanel({
  membersQ,
  devicesQ,
}: {
  readonly membersQ: SettingsCursorList<MemberItem>;
  readonly devicesQ: SettingsCursorList<DeviceItem>;
}) {
  return (
    <Stack gap={16}>
      <SettingsQueryGate query={membersQ} hasData={membersQ.items.length > 0} label="members">
        <Surface variant="raised" className="sd-panel">
          <Stack gap={12}>
            <Heading level={3}>Human Members</Heading>
            <List label="Company members" divided>
              {membersQ.items.map((m) => (
                <ListRow
                  key={m.member_id}
                  title={m.display_name}
                  description={`Last visited: ${formatUtcShort(m.last_visited_at)}`}
                  inlineMeta={
                    <Inline gap={6}>
                      <Badge tone="neutral">{m.role}</Badge>
                      <Badge tone={m.status === "active" ? "success" : "warning"}>{m.status}</Badge>
                    </Inline>
                  }
                />
              ))}
            </List>
            <SettingsPaginationFooter query={membersQ} label="members" />
          </Stack>
        </Surface>
      </SettingsQueryGate>

      <SettingsQueryGate query={devicesQ} hasData={devicesQ.items.length > 0} label="devices">
        <Surface variant="raised" className="sd-panel">
          <Stack gap={12}>
            <Heading level={3}>Paired Cryptographic Devices</Heading>
            <List label="Paired devices" divided>
              {devicesQ.items.map((d) => (
                <ListRow
                  key={d.device_id}
                  title={d.name}
                  description={`${d.kind} · fp ${d.key_fingerprint_sha256.slice(0, 16)}`}
                  inlineMeta={
                    <Inline gap={6}>
                      {d.step_up_capable ? <Badge tone="success">Step-Up Ready</Badge> : null}
                      {d.revoked_at ? (
                        <Badge tone="danger">revoked</Badge>
                      ) : (
                        <Badge tone="success">active</Badge>
                      )}
                    </Inline>
                  }
                />
              ))}
            </List>
            <SettingsPaginationFooter query={devicesQ} label="devices" />
          </Stack>
        </Surface>
      </SettingsQueryGate>
    </Stack>
  );
}

function SecretsPanel({ query }: { readonly query: SettingsCursorList<SecretItem> }) {
  const secrets = query.items;
  return (
    <SettingsQueryGate query={query} hasData={secrets.length > 0} label="secrets">
      <Surface variant="raised" className="sd-panel">
        <Stack gap={12}>
          <Notice title="Write-Only Secret Boundary" tone="neutral">
            Secret values are encrypted at rest with the node key, injected exclusively at the
            gateway, and never readable through API responses or agent sandboxes.
          </Notice>
          {secrets.length === 0 ? (
            <EmptyResult
              title="No secrets stored"
              description="Bind connector credentials with `sourdough secrets set` or the owner step-up API."
            />
          ) : (
            <Stack gap={12}>
              <List label="Write-only secrets" divided>
                {secrets.map((s) => (
                  <ListRow
                    key={s.secret_id}
                    title={s.name}
                    description={`v${String(s.version)}${s.connector_id ? ` · connector ${s.connector_id}` : ""}`}
                    inlineMeta={
                      <Badge tone={s.status === "awaiting_rebind" ? "warning" : "success"}>
                        {s.status}
                      </Badge>
                    }
                  />
                ))}
              </List>
              <SettingsPaginationFooter query={query} label="secrets" />
            </Stack>
          )}
        </Stack>
      </Surface>
    </SettingsQueryGate>
  );
}

function PortabilityPanel({ company }: { readonly company: CompanySummary }) {
  return (
    <Surface variant="raised" className="sd-panel">
      <Stack gap={12}>
        <Heading level={3}>Sovereign Node & Portability</Heading>
        <Text as="p" variant="reading">
          This company lives in one isolated SQLite WAL database and one bare Git repository. You
          can move it seamlessly between your laptop and any self-hosted server at any time.
        </Text>
        <Stack gap={4} className="sd-mono-block">
          <Text as="p" variant="meta" mono>
            company_id: {company.company_id}
          </Text>
          <Text as="p" variant="meta" mono>
            node_id: {company.node_id}
          </Text>
          <Text as="p" variant="meta" mono>
            node_public_key_ed25519: {company.node_public_key_ed25519}
          </Text>
          <Text as="p" variant="meta" mono>
            relay_url: {company.relay_url ?? "(local direct only)"}
          </Text>
        </Stack>
        <Notice title="Relocate Without Lock-In" tone="neutral">
          Run{" "}
          <Text as="code" variant="meta" mono>
            sourdough company export --mode snapshot --out backup.tar.gz
          </Text>{" "}
          or{" "}
          <Text as="code" variant="meta" mono>
            sourdough company move --to https://your-host
          </Text>
          .
        </Notice>
      </Stack>
    </Surface>
  );
}

export function SettingsWorkspace() {
  const { client, activeCompany } = useSovereignNode();
  const [tab, setTab] = useState("policy");
  const companyId = activeCompany?.company_id ?? null;

  const policyQuery = useQuery({
    queryKey: ["company", companyId, "policy"],
    enabled: companyId !== null,
    queryFn: ({ signal }) => {
      if (companyId === null) throw new Error("No active company");
      return client.getPolicy(companyId, signal);
    },
  });

  const connectorsQ = useSettingsCursorList<ConnectorItem>(companyId, ["connectors"], (cid, o) =>
    client.listConnectors(cid, o),
  );
  const membersQ = useSettingsCursorList<MemberItem>(companyId, ["members"], (cid, o) =>
    client.listMembers(cid, o),
  );
  const devicesQ = useSettingsCursorList<DeviceItem>(companyId, ["devices"], (cid, o) =>
    client.listDevices(cid, o),
  );
  const secretsQ = useSettingsCursorList<SecretItem>(companyId, ["secrets"], (cid, o) =>
    client.listSecrets(cid, o),
  );

  if (!activeCompany) {
    return (
      <EmptyResult
        title="No active company"
        description="Select a company to manage policy, connectors, devices, and portability."
      />
    );
  }

  return (
    <Stack gap={16} className="sd-surface-stack">
      <Tabs
        label="Company settings"
        value={tab}
        onValueChange={setTab}
        items={[
          {
            id: "policy",
            label: "Policy & Budget",
            panel: (
              <SettingsQueryGate
                query={policyQuery}
                hasData={policyQuery.data !== undefined}
                label="company policy"
              >
                <PolicyPanel envelope={policyQuery.data} />
              </SettingsQueryGate>
            ),
          },
          {
            id: "connectors",
            label: "Connectors",
            count: connectorsQ.items.length,
            panel: <ConnectorsPanel query={connectorsQ} />,
          },
          {
            id: "access",
            label: "Members & Devices",
            count: devicesQ.items.length,
            panel: <MembersAndDevicesPanel membersQ={membersQ} devicesQ={devicesQ} />,
          },
          {
            id: "secrets",
            label: "Secrets",
            count: secretsQ.items.length,
            panel: <SecretsPanel query={secretsQ} />,
          },
          {
            id: "portability",
            label: "Portability",
            panel: <PortabilityPanel company={activeCompany} />,
          },
        ]}
      />
    </Stack>
  );
}
