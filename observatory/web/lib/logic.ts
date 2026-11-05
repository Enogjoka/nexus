// Pure rules behind every status the app shows. No React, no DOM, no clock of
// its own: every function takes `nowMs`, so each rule is unit-tested
// (lib/logic.test.ts) and the screens only render what these return.

import { durationWords, fmtDayTime, parseMs } from "./format";
import type { RouterRow, SwingRow } from "./types";

// --------------------------------------------------------------------------
// staleness: the red outline chip and its one sentence
// --------------------------------------------------------------------------

export const HEARTBEAT_STALE_S = 90;

export type StaleReason = "api_unreachable" | "no_heartbeat" | "heartbeat_old";

export interface Staleness {
  stale: boolean;
  reason: StaleReason | null;
  /** When the last good data arrived (ms), if known. */
  lastGoodMs: number | null;
  /** One plain sentence for the operator. */
  sentence: string | null;
}

/**
 * Stale when the API is unreachable (the last request failed, or nothing has
 * succeeded for longer than the threshold), when the trading process has never
 * written a heartbeat, or when its newest heartbeat is older than the
 * threshold. Before the first answer arrives nothing is claimed either way.
 */
export function computeStaleness(input: {
  nowMs: number;
  lastApiOkMs: number | null;
  apiError: boolean;
  heartbeatTs: string | null | undefined;
  thresholdS?: number;
}): Staleness {
  const threshold = (input.thresholdS ?? HEARTBEAT_STALE_S) * 1000;
  const { nowMs, lastApiOkMs, apiError } = input;

  if (apiError || (lastApiOkMs !== null && nowMs - lastApiOkMs > threshold)) {
    return {
      stale: true,
      reason: "api_unreachable",
      lastGoodMs: lastApiOkMs,
      sentence:
        lastApiOkMs === null
          ? "The observatory cannot reach its API, and no data has arrived yet."
          : `The observatory cannot reach its API. The last good data arrived ${durationWords((nowMs - lastApiOkMs) / 1000)} ago.`,
    };
  }
  if (lastApiOkMs === null) {
    return { stale: false, reason: null, lastGoodMs: null, sentence: null };
  }
  const heartbeatMs = parseMs(input.heartbeatTs);
  if (heartbeatMs === null) {
    return {
      stale: true,
      reason: "no_heartbeat",
      lastGoodMs: null,
      sentence: "The trading process has never written a heartbeat here, so its health is unknown.",
    };
  }
  if (nowMs - heartbeatMs > threshold) {
    return {
      stale: true,
      reason: "heartbeat_old",
      lastGoodMs: heartbeatMs,
      sentence: `No heartbeat for ${durationWords((nowMs - heartbeatMs) / 1000)}. What you see is the desk as it was on ${fmtDayTime(input.heartbeatTs)}.`,
    };
  }
  return { stale: false, reason: null, lastGoodMs: heartbeatMs, sentence: null };
}

// --------------------------------------------------------------------------
// AI light
// --------------------------------------------------------------------------

export const AI_GREEN_MAX_S = 30 * 60;
export const AI_AMBER_MAX_S = 120 * 60;

export type AiLevel = "green" | "amber" | "red" | "unknown";

export interface AiLight {
  level: AiLevel;
  ageS: number | null;
  label: string;
}

/**
 * From heartbeat.model_ok_at: green under 30 min, amber under 120 min, red
 * beyond or when no successful call has ever been recorded. Without a
 * heartbeat there is no evidence either way: "unknown", never green.
 */
export function aiLight(heartbeatPresent: boolean, modelOkAt: string | null | undefined, nowMs: number): AiLight {
  if (!heartbeatPresent) {
    return { level: "unknown", ageS: null, label: "AI status unknown: no heartbeat" };
  }
  const okMs = parseMs(modelOkAt);
  if (okMs === null) {
    return { level: "red", ageS: null, label: "No AI answer recorded" };
  }
  const ageS = Math.max(0, (nowMs - okMs) / 1000);
  const level: AiLevel = ageS < AI_GREEN_MAX_S ? "green" : ageS < AI_AMBER_MAX_S ? "amber" : "red";
  // model_ok_at is the last SUCCESSFUL call, so "answer", not "call": the desk
  // may well be calling (and failing) every 15 minutes.
  return { level, ageS, label: ageS < 45 ? "Last AI answer just now" : `Last AI answer ${durationWords(ageS)} ago` };
}

// --------------------------------------------------------------------------
// doctrine review: the thin progress bar
// --------------------------------------------------------------------------

export interface Expiry {
  expired: boolean;
  remainingS: number | null;
  /** 0..1 of the review horizon already used; 1 once expired. */
  elapsed: number | null;
  text: string;
}

/** "Review due in 12 min" while live; "Expired 3 days ago" once past. */
export function expiry(
  issuedAt: string | null | undefined,
  expiresAt: string | null | undefined,
  nowMs: number,
): Expiry {
  const endMs = parseMs(expiresAt);
  const startMs = parseMs(issuedAt);
  if (endMs === null) return { expired: false, remainingS: null, elapsed: null, text: "No review time set" };
  const remainingS = Math.floor((endMs - nowMs) / 1000);
  const span = startMs !== null && endMs > startMs ? endMs - startMs : null;
  const elapsed = span === null ? null : Math.min(1, Math.max(0, (nowMs - (startMs as number)) / span));
  if (remainingS < 0) {
    return { expired: true, remainingS, elapsed: 1, text: `Expired ${durationWords(-remainingS)} ago` };
  }
  return { expired: false, remainingS, elapsed, text: `Review due in ${durationWords(remainingS)}` };
}

// --------------------------------------------------------------------------
// sensor freshness (from the heartbeat's sensors map)
// --------------------------------------------------------------------------

// How old each sensor's freshest row may be before it reads as stale.
// Cadences from the trading code: price every 300 s (a candle's ts is the bar
// OPEN, so a healthy H1 candle is up to ~65 min old); state vector hourly;
// FRED is daily and skips weekends; COT is weekly; the calendar polls every
// 4 h; news polls continuously.
export const SENSOR_STALE_S: Record<string, number> = {
  candles: 2 * 3600,
  state_vectors: 2 * 3600,
  macro_observations: 4 * 86400,
  cot_reports: 8 * 86400,
  econ_events: 8 * 3600,
  news_articles: 2 * 3600,
};

export type SensorLevel = "fresh" | "stale" | "unknown";

export function sensorLevel(name: string, ageS: number | null | undefined): SensorLevel {
  if (ageS === null || ageS === undefined || !Number.isFinite(ageS)) return "unknown";
  const limit = SENSOR_STALE_S[name];
  if (limit === undefined) return "unknown";
  return ageS > limit ? "stale" : "fresh";
}

// --------------------------------------------------------------------------
// chart markers with clone clusters
// --------------------------------------------------------------------------

export const TF_SECONDS = { "1h": 3600, "4h": 4 * 3600, "1d": 86400 } as const;
export type Timeframe = keyof typeof TF_SECONDS;

/**
 * The candle a timestamp belongs to: the latest candle time <= t. Null when t
 * is before the first candle or more than one bar after the last one.
 * `times` must be ascending (seconds).
 */
export function snapToCandle(times: number[], t: number, barSeconds: number): number | null {
  if (times.length === 0 || t < times[0]) return null;
  const last = times[times.length - 1];
  if (t >= last) return t < last + barSeconds ? last : null;
  let lo = 0;
  let hi = times.length - 1;
  while (lo < hi) {
    const mid = Math.ceil((lo + hi) / 2);
    if (times[mid] <= t) lo = mid;
    else hi = mid - 1;
  }
  return times[lo];
}

export type MarkerKind = "entry" | "exit";
export type ExitTone = "stop" | "be" | "tp" | "flat";

export interface MarkerCluster {
  time: number;
  kind: MarkerKind;
  book: "swing" | "router";
  direction: string;
  tone: ExitTone | null;
  count: number;
  ids: number[];
}

const EXIT_TONE: Record<string, ExitTone> = { STOPPED: "stop", BE: "be", TP2: "tp" };

// Router closes by the reason the position engine recorded (STOP, TP2,
// EOW_FLAT), not by the sign of the P&L: a week-end flatten at a loss is not
// a stop.
const ROUTER_EXIT_TONE: Record<string, ExitTone> = { STOP: "stop", TP2: "tp" };

function routerExitTone(reason: string | null): ExitTone {
  return (reason && ROUTER_EXIT_TONE[reason]) || "flat";
}

/**
 * Entry and exit markers, grouped: every trade that entered on the same candle
 * in the same direction is ONE marker with a count (a clone cluster, F-03);
 * exits group by candle and outcome. Sorted by time, as the chart requires.
 */
export function clusterMarkers(
  swing: SwingRow[],
  router: RouterRow[],
  candleTimes: number[],
  tf: Timeframe,
): MarkerCluster[] {
  const bar = TF_SECONDS[tf];
  const groups = new Map<string, MarkerCluster>();
  const add = (
    iso: string | null,
    kind: MarkerKind,
    book: "swing" | "router",
    direction: string,
    tone: ExitTone | null,
    id: number,
  ) => {
    const ms = parseMs(iso);
    if (ms === null) return;
    const time = snapToCandle(candleTimes, Math.floor(ms / 1000), bar);
    if (time === null) return;
    const key = `${time}|${kind}|${book}|${direction}|${tone ?? ""}`;
    const existing = groups.get(key);
    if (existing) {
      existing.count += 1;
      existing.ids.push(id);
    } else {
      groups.set(key, { time, kind, book, direction, tone, count: 1, ids: [id] });
    }
  };

  for (const row of swing) {
    if (row.bar_time) add(row.bar_time, "entry", "swing", row.direction, null, row.id);
    const tone = EXIT_TONE[row.status];
    if (tone && row.close_bar_time) add(row.close_bar_time, "exit", "swing", row.direction, tone, row.id);
  }
  for (const row of router) {
    const direction = row.direction ?? "?";
    if (row.opened_at) add(row.opened_at, "entry", "router", direction, null, row.id);
    // A FAILED order also gets closed_at, but it never traded: no exit marker.
    if (row.closed_at && row.state === "CLOSED") add(row.closed_at, "exit", "router", direction, routerExitTone(row.close_reason), row.id);
  }
  return [...groups.values()].sort(
    (a, b) => a.time - b.time || (a.kind === b.kind ? 0 : a.kind === "entry" ? -1 : 1),
  );
}

// --------------------------------------------------------------------------
// books
// --------------------------------------------------------------------------

export const ROUTER_LIVE_STATES = ["OPEN", "PARTIAL", "BE", "TRAILING"];

export function openSwing(rows: SwingRow[]): SwingRow[] {
  return rows.filter((r) => r.status === "OPEN");
}

export function pendingSwing(rows: SwingRow[]): SwingRow[] {
  return rows.filter((r) => r.status === "PENDING");
}

export function openRouter(rows: RouterRow[]): RouterRow[] {
  return rows.filter((r) => r.state !== null && ROUTER_LIVE_STATES.includes(r.state));
}
