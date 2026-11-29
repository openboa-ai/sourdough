import { Badge, Button, Inline, Surface, Text } from "@openboa/yogurt";
import { formatPlural } from "../lib/format";
import { useControlPlane, useRouter } from "../state/store";

export function SinceLastVisitBanner() {
  const { sinceLastVisit, dismissSinceLastVisit } = useControlPlane();
  const { navigate } = useRouter();

  if (!sinceLastVisit || sinceLastVisit.totalEvents <= 0) return null;

  return (
    <Surface variant="surface" density="compact" className="sd-since-last-visit">
      <Inline justify="between" align="center" gap={8} wrap>
        <Inline gap={8} align="center" wrap>
          <Badge tone="brand" variant="soft" dot={false}>
            Since Last Visit
          </Badge>
          <Text variant="meta" className="sd-tabular">
            {formatPlural(sinceLastVisit.totalEvents, "event")} (seq #{sinceLastVisit.fromSeq} → #
            {sinceLastVisit.toSeq})
          </Text>
          {sinceLastVisit.newApprovals > 0 ? (
            <Button
              emphasis="soft"
              tone="brand"
              size="compact"
              shape="pill"
              onClick={() => navigate("/approvals")}
            >
              {formatPlural(sinceLastVisit.newApprovals, "approval")}
            </Button>
          ) : null}
          {sinceLastVisit.newFills > 0 ? (
            <Button
              emphasis="quiet"
              size="compact"
              shape="pill"
              onClick={() => navigate("/trading/paper")}
            >
              {formatPlural(sinceLastVisit.newFills, "fill")}
            </Button>
          ) : null}
          {sinceLastVisit.newRestrictions > 0 ? (
            <Button
              emphasis="soft"
              tone="danger"
              size="compact"
              shape="pill"
              onClick={() => navigate("/controls")}
            >
              {formatPlural(sinceLastVisit.newRestrictions, "restriction")}
            </Button>
          ) : null}
          {sinceLastVisit.ceoReplies > 0 ? (
            <Button
              emphasis="quiet"
              size="compact"
              shape="pill"
              onClick={() => navigate("/messages")}
            >
              {formatPlural(sinceLastVisit.ceoReplies, "CEO reply", "CEO replies")}
            </Button>
          ) : null}
        </Inline>
        <Button
          emphasis="quiet"
          size="compact"
          shape="pill"
          onClick={dismissSinceLastVisit}
        >
          Dismiss
        </Button>
      </Inline>
    </Surface>
  );
}
