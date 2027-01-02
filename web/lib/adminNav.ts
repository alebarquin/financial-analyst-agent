/**
 * Tab routing of the admin panel (/admin): which tab renders an anchor and
 * which tab a deep link opens. Pure helpers (unit-tested); the panel wires
 * them to the URL on mount and on `hashchange`.
 */

export type AdminTab = "overview" | "analyst" | "incidents" | "remediation" | "history";

export const ADMIN_TABS: AdminTab[] = ["overview", "analyst", "incidents", "remediation", "history"];

/** Anchor ids (URL hash or in-page link) -> the tab that renders them. */
const ANCHOR_TABS: Record<string, AdminTab> = {
  overview: "overview",
  spend: "overview",
  runs: "overview",
  slo: "overview",
  analyst: "analyst",
  models: "analyst",
  "cost-controls": "analyst",
  graph: "analyst",
  draft: "analyst",
  incidents: "incidents",
  triage: "incidents",
  faults: "incidents",
  remediation: "remediation",
  "remediation-config": "remediation",
  history: "history",
  versions: "history",
  audit: "history",
  sessions: "history",
};

export function tabForAnchor(anchor: string | null | undefined): AdminTab | null {
  if (!anchor) return null;
  return ANCHOR_TABS[anchor] ?? null;
}

export interface AdminTarget {
  tab: AdminTab;
  /** Element id to scroll to once the tab is shown (null: stay at the top). */
  anchor: string | null;
}

/**
 * Where a deep link lands. The hash wins; then `?tab=` (the legacy
 * `?tab=triage&run=` means the triage trace on the graph), `?run=` (a trace
 * on the graph) and `?remediation=` (that remediation run, expanded).
 */
export function adminTargetFromUrl(search: string, hash: string): AdminTarget | null {
  const params = new URLSearchParams(search);
  const anchor = hash.replace(/^#/, "");
  const fromHash = tabForAnchor(anchor);
  if (fromHash) return { tab: fromHash, anchor };
  const run = params.get("run");
  const tab = params.get("tab");
  if (tab === "triage") return run ? { tab: "analyst", anchor: "graph" } : { tab: "incidents", anchor: "triage" };
  const fromTab = tabForAnchor(tab);
  if (fromTab) return { tab: fromTab, anchor: null };
  if (run) return { tab: "analyst", anchor: "graph" };
  if (params.get("remediation")) return { tab: "remediation", anchor: "remediation" };
  return null;
}
