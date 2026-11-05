// The Activity screen's model: every action of every agent as one list, from
// the live projector feed and from older pages of /api/v1/activity, with
// repeats collapsed. Pure functions; tested in lib/activity.test.ts.

import { cleanLogMessage, eventSentence } from "./sentences";
import { LEVEL_SEVERITY, displayAgent } from "./rings";
import type { LogRow, ObsEvent, Ring, Severity } from "./types";

export interface ActivityItem {
  /** Stable across sources: agent_log rows share "log:<id>" whether they came live or paged. */
  key: string;
  ts: string | null;
  agent: string;
  ring: Ring;
  severity: Severity;
  sentence: string;
  /** The original text with internal names, for the Details line. */
  details: string;
  logId: number | null;
}

export function itemFromEvent(e: ObsEvent): ActivityItem {
  const fromLog = e.payload?.table === "agent_log" && typeof e.payload?.row_id === "number";
  return {
    key: fromLog ? `log:${e.payload.row_id as number}` : `event:${e.id}`,
    ts: e.ts,
    agent: displayAgent(e.agent),
    ring: e.ring,
    severity: e.severity,
    sentence: eventSentence(e),
    details: e.summary,
    logId: fromLog ? (e.payload.row_id as number) : null,
  };
}

export function itemFromLog(row: LogRow, ring: Ring): ActivityItem {
  return {
    key: `log:${row.id}`,
    ts: row.ts,
    agent: row.agent,
    ring,
    severity: LEVEL_SEVERITY[row.level] ?? "info",
    sentence: cleanLogMessage(row.message),
    details: `${row.logger} ${row.level}: ${row.message}`,
    logId: row.id,
  };
}

/** Newest first, de-duplicated by key. */
export function mergeItems(...lists: ActivityItem[][]): ActivityItem[] {
  const seen = new Map<string, ActivityItem>();
  for (const list of lists) for (const item of list) if (!seen.has(item.key)) seen.set(item.key, item);
  return [...seen.values()].sort((a, b) => (Date.parse(b.ts ?? "") || 0) - (Date.parse(a.ts ?? "") || 0));
}

/** The repeat key: same agent, same words once numbers are masked. */
export function repeatKey(item: ActivityItem): string {
  return `${item.agent}|${item.sentence.replace(/[-+−]?\d[\d,.:]*/g, "#")}`;
}

export interface ActivityGroup {
  key: string;
  /** The newest occurrence, which represents the group. */
  head: ActivityItem;
  /** Every occurrence, newest first (length 1 when not a repeat). */
  items: ActivityItem[];
  /** The oldest occurrence's time. */
  since: string | null;
  /** True when every occurrence reads exactly the same (numbers included). */
  identical: boolean;
}

/**
 * Collapse repeats: items with the same repeat key that occur `minRepeats` or
 * more times in the list become one group placed where the newest occurrence
 * was. Everything else stays a group of one, in order.
 */
export function collapseRepeats(items: ActivityItem[], minRepeats = 3): ActivityGroup[] {
  const byKey = new Map<string, ActivityItem[]>();
  for (const item of items) {
    const key = repeatKey(item);
    const list = byKey.get(key);
    if (list) list.push(item);
    else byKey.set(key, [item]);
  }
  const groups: ActivityGroup[] = [];
  const placed = new Set<string>();
  for (const item of items) {
    const key = repeatKey(item);
    const all = byKey.get(key) ?? [item];
    if (all.length >= minRepeats) {
      if (placed.has(key)) continue;
      placed.add(key);
      const identical = all.every((x) => x.sentence === all[0].sentence);
      groups.push({ key: `group:${key}`, head: all[0], items: all, since: all[all.length - 1].ts, identical });
    } else {
      groups.push({ key: item.key, head: item, items: [item], since: item.ts, identical: true });
    }
  }
  return groups;
}
