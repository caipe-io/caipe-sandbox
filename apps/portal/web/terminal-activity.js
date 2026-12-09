export function terminalCount(count, coverage) {
  if (!Number.isInteger(count) || coverage === "unavailable") return "Terminal count unavailable";
  if (coverage === "partial" && count === 0) return "Terminal count unknown";
  return `${coverage === "partial" ? "At least " : ""}${count} active terminal${count === 1 ? "" : "s"}`;
}

export function terminalSummary(activity) {
  if (!activity?.observed_at) return "Terminal count unavailable";
  const observed = new Date(activity.observed_at * 1000).toLocaleTimeString();
  const partial = activity.coverage === "partial" ? " · Some replicas have not reported" : "";
  return `${terminalCount(activity.total, activity.coverage)} · Observed ${observed}${partial}`;
}
