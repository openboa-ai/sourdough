import { useEffect } from "react";
import { Button, Icon, Text } from "@openboa/yogurt";
import { useCompany } from "../state/companyStore";
import { CharterAuthorityFullscreen } from "./inspectors/CharterAuthorityFullscreen";
import { DiffReviewFullscreen } from "./inspectors/DiffReviewFullscreen";
import { ShiftTraceFullscreen } from "./inspectors/ShiftTraceFullscreen";

export function FullscreenInspectors() {
  const { fullscreenInspector, closeFullscreenInspector } = useCompany();

  useEffect(() => {
    if (!fullscreenInspector) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") closeFullscreenInspector();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [fullscreenInspector, closeFullscreenInspector]);

  if (!fullscreenInspector) return null;

  const crumbLabel =
    fullscreenInspector.kind === "diff"
      ? "Proposal Diff Review"
      : fullscreenInspector.kind === "trace"
        ? "Execution Trace"
        : "Charter & Authority Boundaries";

  return (
    <div className="sd-stage-inner">
      <div className="sd-fullscreen-bar">
        <Button size="compact" emphasis="quiet" onClick={closeFullscreenInspector}>
          <Icon name="back" /> Back
        </Button>
        <span className="sd-verdict-sep" aria-hidden="true">
          /
        </span>
        <Text variant="help">Company</Text>
        <span className="sd-verdict-sep" aria-hidden="true">
          /
        </span>
        <Text className="sd-label">{crumbLabel}</Text>
      </div>

      {fullscreenInspector.kind === "diff" && (
        <DiffReviewFullscreen workId={fullscreenInspector.workId} />
      )}
      {fullscreenInspector.kind === "trace" && (
        <ShiftTraceFullscreen shiftId={fullscreenInspector.shiftId} />
      )}
      {fullscreenInspector.kind === "authority" && (
        <CharterAuthorityFullscreen initialAgentId={fullscreenInspector.agentId} />
      )}
    </div>
  );
}
