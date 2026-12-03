import type { Ring, Severity } from "./types";

// One colour per ring, used everywhere: flow lanes, card edges, feed names.
export const RINGS: Record<Ring, { name: string; title: string; color: string; cssVar: string }> = {
  0: { name: "Ring 0", title: "Kernel", color: "#C77DDB", cssVar: "var(--ring0)" },
  1: { name: "Ring 1", title: "Execution", color: "#5AA9E6", cssVar: "var(--ring1)" },
  2: { name: "Ring 2", title: "Intelligence", color: "#8F9BFF", cssVar: "var(--ring2)" },
  3: { name: "Ring 3", title: "Sensors", color: "#59C2B0", cssVar: "var(--ring3)" },
};

/** Left to right on the Agents screen: where a decision starts, to where it is guarded. */
export const LANES: { ring: Ring; title: string }[] = [
  { ring: 3, title: "Sensors" },
  { ring: 2, title: "Intelligence" },
  { ring: 1, title: "Execution" },
  { ring: 0, title: "Kernel" },
];

export const SEVERITY_ORDER: Severity[] = ["debug", "info", "warn", "error", "critical"];

export function severityAtLeast(severity: Severity, floor: Severity | "all"): boolean {
  if (floor === "all") return true;
  return SEVERITY_ORDER.indexOf(severity) >= SEVERITY_ORDER.indexOf(floor);
}

export const LEVEL_SEVERITY: Record<string, Severity> = {
  DEBUG: "debug",
  INFO: "info",
  WARNING: "warn",
  ERROR: "error",
  CRITICAL: "critical",
};

/** Edge colour for a severity: loss for errors, caution for warnings, hairline otherwise. */
export function severityEdge(severity: Severity): string {
  if (severity === "error" || severity === "critical") return "var(--loss)";
  if (severity === "warn") return "var(--caution)";
  return "var(--hairline)";
}

/** The same edge as a left border, with a cue beyond hue: errors are thicker, warnings dashed. */
export function severityBorder(severity: Severity): string {
  if (severity === "error" || severity === "critical") return `4px solid ${severityEdge(severity)}`;
  if (severity === "warn") return `3px dashed ${severityEdge(severity)}`;
  return `3px solid ${severityEdge(severity)}`;
}

/** What a screen reader hears before a row the edge marks. */
export function severityWords(severity: Severity): string | null {
  if (severity === "critical") return "Critical.";
  if (severity === "error") return "Error.";
  if (severity === "warn") return "Warning.";
  return null;
}

// --------------------------------------------------------------------------
// agents
// --------------------------------------------------------------------------

// The projector names audit-table events with short ids; agent_log rows use
// the backend's display names. Both resolve to one display name here.
// Task A: only the 11 live agents have cards. The validator runs inside the
// analyst's cycle; the stage, kernel, router and paper-engine audit tables are
// written by the process the supervisor boots (their agents are retired), so
// their events belong to the Supervisor, which has no card.
export const EVENT_AGENT_NAME: Record<string, string> = {
  validator: "Analyst",
  analysis: "Analyst",
  doctrine: "Doctrine",
  paper_engine: "Supervisor",
  router: "Supervisor",
  kernel: "Supervisor",
  stage: "Supervisor",
  commands: "Telegram",
  supervisor: "Supervisor",
};

export function displayAgent(agent: string): string {
  return EVENT_AGENT_NAME[agent] ?? agent;
}

// Heartbeat sensor keys (table names) -> the agent that writes that table.
export const SENSOR_AGENT: Record<string, string> = {
  candles: "Price feed",
  state_vectors: "State vector",
  macro_observations: "Macro (FRED)",
  cot_reports: "Positioning (COT)",
  econ_events: "Calendar",
  news_articles: "News",
};

export const AGENT_SENSOR: Record<string, string> = Object.fromEntries(
  Object.entries(SENSOR_AGENT).map(([sensor, agent]) => [agent, sensor]),
);

/** What each sensor's freshness measures, in words. */
export const SENSOR_NOUN: Record<string, string> = {
  candles: "newest candle",
  state_vectors: "newest state vector",
  macro_observations: "newest macro reading",
  cot_reports: "newest COT report",
  econ_events: "calendar",
  news_articles: "newest article",
};

// The real decision flow among the live agents, as [from, to]. Task P1 retired
// the execution path (pods, router, position engine, paper engine), so the flow
// ends at the analyst.
export const FLOW: [string, string][] = [
  ["Price feed", "Doctrine"],
  ["State vector", "Doctrine"],
  ["Price feed", "Analyst"],
  ["Doctrine", "Analyst"],
];

/**
 * The connector a live event travels along: into the agent that acted, or out
 * of it when nothing flows in (the price feed, the state vector). Agents on no connector light their own card instead.
 */
export function flowEdge(agent: string): [string, string] | null {
  const name = displayAgent(agent);
  return FLOW.find(([, to]) => to === name) ?? FLOW.find(([from]) => from === name) ?? null;
}
