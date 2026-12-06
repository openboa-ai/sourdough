import type { FleetLayoutMode } from "../api/types";
import { LivingFleetWorkspace } from "./company/LivingFleetWorkspace";

export function CompanyWorkspace({ initialMode }: { initialMode?: FleetLayoutMode }) {
  return <LivingFleetWorkspace initialMode={initialMode} />;
}
