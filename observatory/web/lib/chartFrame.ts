// Where the price chart opens, and the sentence that names that window. The
// chart and its caption both take it from here, so the caption never names a
// window the chart is not showing. Pure; tested in lib/chartFrame.test.ts.

import { fmtDay, fmtDayTime, formatPrice } from "./format";

export interface Opening {
  /** The window to show, in seconds. */
  from: number;
  to: number;
  /** The first and last bar loaded. */
  first: number;
  last: number;
  /** The window is the focus period (the trades listed under the chart). */
  focused: boolean;
  /** Cut to the last bars that fit a phone. */
  narrowed: boolean;
  /**
   * Why this window was chosen. It changes only when the chart should open
   * again: another timeframe or width class, another focus period, or prices
   * that newly reach the focus period. A window that slides by a bar each
   * hour keeps its key, so the operator's own scrolling is kept.
   */
  key: string;
}

const iso = (seconds: number) => new Date(seconds * 1000).toISOString();

export function chartOpening(
  barTimes: number[],
  focus: { from: number; to: number } | null | undefined,
  tf: string,
  barSeconds: number,
  narrow: boolean,
  phoneBars: number,
): Opening | null {
  if (!barTimes.length) return null;
  const first = barTimes[0];
  const last = barTimes[barTimes.length - 1];
  const focused = focus != null && focus.to > first && focus.from < last;
  let from = focused ? Math.max(first, focus.from) : first;
  const to = focused ? Math.min(last, focus.to) : last;
  const narrowed = narrow && to - from > phoneBars * barSeconds;
  if (narrowed) from = to - phoneBars * barSeconds;
  const key = focused
    ? `${tf}|${narrow}|focus|${focus.from}|${focus.to}|${first <= focus.from}|${last >= focus.to}`
    : `${tf}|${narrow}|all`;
  return { from, to, first, last, focused, narrowed, key };
}

/** The line above the chart; null when it opens on everything loaded. */
export function openingSentence(o: Opening | null, latestClose: number | null, phoneBars: number): string | null {
  if (!o) return null;
  if (o.focused) {
    const period = o.narrowed ? "the end of the period of the trades below" : "the period of the trades below";
    const later =
      o.last > o.to
        ? ` Prices continue to ${fmtDayTime(iso(o.last))}; drag the chart to see them.${
            latestClose !== null ? ` Latest price ${formatPrice(latestClose)}, bar of ${fmtDayTime(iso(o.last))}.` : ""
          }`
        : "";
    return `Showing ${fmtDay(iso(o.from))} to ${fmtDay(iso(o.to))}, ${period}.${later}`;
  }
  if (o.narrowed) return `Showing the last ${phoneBars} bars, from ${fmtDay(iso(o.from))}. Drag the chart for older prices.`;
  return null;
}
