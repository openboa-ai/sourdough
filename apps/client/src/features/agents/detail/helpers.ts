export function detailStatusTone(
  archived: boolean,
  activeRunStatus: string | undefined
): "neutral" | "brand" | "warning" | "danger" | "success" {
  if (archived) return "neutral";
  if (activeRunStatus === "running" || activeRunStatus === "working") return "brand";
  if (activeRunStatus === "waiting") return "warning";
  if (activeRunStatus === "blocked") return "danger";
  return "success";
}

export function workEventKindForRun(status: string): "task" | "routine" | "review" {
  if (status === "completed" || status === "done") return "task";
  if (
    status === "running" ||
    status === "batched" ||
    status === "queued" ||
    status === "waiting"
  ) {
    return "routine";
  }
  return "review";
}

export function workEventStateForRun(
  status: string
): "running" | "ready" | "waiting" | "failed" | "done" {
  if (status === "running" || status === "batched") return "running";
  if (status === "completed" || status === "done") return "done";
  if (status === "waiting" || status === "queued") return "waiting";
  if (status === "failed" || status === "cancelled" || status === "fenced") return "failed";
  return "done";
}

export function resolveHandoffState(
  state: string | undefined,
  accepted: boolean
): string {
  return state || (accepted ? "accepted" : "offered");
}

export function workEventStateForHandoff(
  state: string | undefined,
  accepted: boolean
): "ready" | "waiting" | "failed" | "done" {
  const effective = resolveHandoffState(state, accepted);
  if (effective === "accepted") return "done";
  if (effective === "offered") return "waiting";
  if (effective === "declined" || effective === "expired") return "failed";
  return "done";
}

export function handoffStateTone(
  state: string | undefined,
  accepted: boolean
): "success" | "warning" | "danger" | "neutral" {
  const effective = resolveHandoffState(state, accepted);
  if (effective === "accepted") return "success";
  if (effective === "offered") return "warning";
  if (effective === "declined" || effective === "expired") return "danger";
  return "neutral";
}

export function workItemStateTone(
  state: string
): "brand" | "warning" | "success" | "danger" | "neutral" {
  if (state === "running" || state === "batched") return "brand";
  if (state === "due" || state === "scheduled" || state === "queued" || state === "waiting")
    return "warning";
  if (state === "settled" || state === "done") return "success";
  if (state === "blocked" || state === "cancelled" || state === "failed") return "danger";
  return "neutral";
}

export function workItemSummary(payload: Record<string, unknown>): string | null {
  for (const key of ["summary", "title", "reason", "task"]) {
    const val = payload[key];
    if (typeof val === "string" && val.trim().length > 0) {
      return val.trim();
    }
  }
  return null;
}
