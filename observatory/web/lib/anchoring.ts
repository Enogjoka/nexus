// Part 1 of O3b: a window counted back from now can be empty while older data
// exists. Then the app also asks for the window that ends at the newest row
// (anchor=latest), shows that, and says so in one plain sentence.

import { fmtDay, fmtDayTime, parseMs } from "./format";
import type { Anchored } from "./types";

export interface WindowShape extends Anchored {
  since?: string | null;
}

/**
 * True when `resp` is empty and its newest data is older than the window it
 * covered, i.e. the latest-anchored window would show something.
 */
export function needsLatest(resp: WindowShape | null | undefined, isEmpty: boolean): boolean {
  if (!resp || !isEmpty || resp.anchor === "latest") return false;
  const newest = parseMs(resp.newest_data_at ?? null);
  if (newest === null) return false; // nothing at all: an honest empty state, not an anchor
  const since = parseMs(resp.since ?? null);
  return since === null || newest < since;
}

export type AnchorKind = "trades" | "prices" | "performance";

/** The one sentence shown above an anchored panel. */
export function anchorNotice(kind: AnchorKind, newestDataAt: string | null | undefined, windowLabel = ""): string {
  switch (kind) {
    case "trades":
      return `No new trades since ${fmtDay(newestDataAt)}. Showing the latest available.`;
    case "prices":
      return `No new prices since ${fmtDayTime(newestDataAt)}. Showing the latest available.`;
    case "performance":
      return `No trades closed in the ${windowLabel || "window"} to now. Showing the ${windowLabel || "window"} to ${fmtDay(newestDataAt)}.`;
  }
}

/** Activity: the chosen time range is empty, so the newest actions are shown instead. */
export function rangeNotice(rangeLabel: string, newestTs: string | null | undefined): string {
  // "Loaded so far": filters run on the client over the pages fetched, so the
  // claim is about what was searched, not the whole log.
  return `Nothing in the ${rangeLabel.replace(/^last /i, "last ").toLowerCase()} among the actions loaded so far. Showing the most recent instead, the newest from ${fmtDayTime(newestTs)}.`;
}
