import { describe, expect, it } from "vitest";

import { ago, durationWords, fmtDay, fmtDayTime, formatPrice, formatR, formatSigned, rTone } from "./format";
import { aiLight, clusterMarkers, computeStaleness, expiry, sensorLevel, snapToCandle } from "./logic";
import type { RouterRow, SwingRow } from "./types";

const T0 = Date.parse("2026-09-30T12:00:00Z");
const iso = (ms: number) => new Date(ms).toISOString();
const sec = (ms: number) => Math.floor(ms / 1000);

describe("computeStaleness", () => {
  const fresh = { nowMs: T0, lastApiOkMs: T0 - 5_000, apiError: false };

  it("claims nothing before the first response", () => {
    expect(computeStaleness({ nowMs: T0, lastApiOkMs: null, apiError: false, heartbeatTs: null }).stale).toBe(false);
  });

  it("is live with a recent heartbeat", () => {
    expect(computeStaleness({ ...fresh, heartbeatTs: iso(T0 - 30_000) })).toMatchObject({ stale: false, reason: null });
  });

  it("goes stale strictly past 90 s of heartbeat silence, in one plain sentence", () => {
    expect(computeStaleness({ ...fresh, heartbeatTs: iso(T0 - 90_000) }).stale).toBe(false);
    const s = computeStaleness({ ...fresh, heartbeatTs: "2026-09-27T10:45:00Z" });
    expect(s).toMatchObject({ stale: true, reason: "heartbeat_old" });
    expect(s.sentence).toBe("No heartbeat for 3 days. What you see is the desk as it was on 27 Sep, 10:45.");
  });

  it("is stale when there has never been a heartbeat", () => {
    expect(computeStaleness({ ...fresh, heartbeatTs: null })).toMatchObject({ stale: true, reason: "no_heartbeat" });
  });

  it("says how old the last good data is when the API fails", () => {
    const s = computeStaleness({ nowMs: T0, lastApiOkMs: T0 - 192_000, apiError: true, heartbeatTs: iso(T0) });
    expect(s.sentence).toBe("The observatory cannot reach its API. The last good data arrived 3 min ago.");
  });

  it("is stale when the API has not answered for longer than the threshold", () => {
    expect(computeStaleness({ nowMs: T0, lastApiOkMs: T0 - 120_000, apiError: false, heartbeatTs: iso(T0) }).reason).toBe(
      "api_unreachable",
    );
  });

  it("never uses an em-dash fragment", () => {
    for (const hb of [null, iso(T0 - 400_000)]) {
      expect(computeStaleness({ ...fresh, heartbeatTs: hb }).sentence).not.toMatch(/—/);
    }
  });
});

describe("aiLight", () => {
  const at = (minutesAgo: number) => iso(T0 - minutesAgo * 60_000);

  it("is unknown without a heartbeat, never green", () => {
    expect(aiLight(false, at(1), T0)).toMatchObject({ level: "unknown", label: "AI status unknown: no heartbeat" });
  });

  it("is red when no successful call has ever been recorded", () => {
    expect(aiLight(true, null, T0).level).toBe("red");
  });

  it("applies the 30 / 120 minute thresholds", () => {
    expect(aiLight(true, at(29.99), T0).level).toBe("green");
    expect(aiLight(true, at(30), T0).level).toBe("amber");
    expect(aiLight(true, at(119.99), T0).level).toBe("amber");
    expect(aiLight(true, at(120), T0).level).toBe("red");
  });

  it("says when the last call was, in words", () => {
    expect(aiLight(true, at(60 * 24 * 35), T0).label).toBe("Last AI answer 35 days ago");
    expect(aiLight(true, at(0.2), T0).label).toBe("Last AI answer just now");
  });
});

describe("expiry (the review bar)", () => {
  const issued = iso(T0 - 10 * 60_000);

  it("reports the remaining time and the share of the horizon used", () => {
    const e = expiry(issued, iso(T0 + 20 * 60_000), T0);
    expect(e).toMatchObject({ expired: false, text: "Review due in 20 min" });
    expect(e.elapsed).toBeCloseTo(1 / 3);
  });

  it("is full and says how long ago it expired", () => {
    expect(expiry(issued, iso(T0 - 3 * 86_400_000), T0)).toMatchObject({ expired: true, elapsed: 1, text: "Expired 3 days ago" });
  });

  it("admits a missing review time", () => {
    expect(expiry(issued, null, T0)).toMatchObject({ elapsed: null, text: "No review time set" });
  });
});

describe("format", () => {
  it("writes times and money for people", () => {
    expect(durationWords(45)).toBe("45 seconds");
    expect(durationWords(192)).toBe("3 min");
    expect(durationWords(5 * 3600)).toBe("5 hours");
    expect(durationWords(35 * 86400)).toBe("35 days");
    expect(ago(iso(T0 - 20_000), T0)).toBe("just now");
    expect(fmtDay("2026-09-25T11:53:08Z")).toBe("25 Sep");
    expect(fmtDayTime("2026-10-30T10:00:00Z")).toBe("30 Oct, 10:00");
    expect(formatPrice(4331.2)).toBe("4,331.20");
    expect(formatSigned(12.4)).toBe("+12.40");
  });

  it("signs R with a true minus and never invents a number", () => {
    expect(formatR(1.25)).toBe("+1.25R");
    expect(formatR(-65.45)).toBe("−65.45R");
    expect(formatR(0.004)).toBe("0.00R");
    expect(formatR(null)).toBe("no result");
    expect(rTone(-1)).toBe("loss");
    expect(rTone(0.001)).toBe("flat");
  });
});

describe("sensorLevel", () => {
  it("uses per-sensor limits and admits ignorance", () => {
    expect(sensorLevel("candles", 3600)).toBe("fresh");
    expect(sensorLevel("candles", 3 * 3600)).toBe("stale");
    expect(sensorLevel("news_articles", null)).toBe("unknown");
  });
});

describe("snapToCandle and clusterMarkers", () => {
  const H = 3600;
  const base = sec(Date.parse("2026-09-21T00:00:00Z"));
  const candleTimes = Array.from({ length: 12 }, (_, i) => base + i * H);
  const bar = (h: number) => new Date((base + h * H) * 1000).toISOString();
  const swing = (id: number, over: Partial<SwingRow>): SwingRow => ({
    id, ts: bar(0), symbol: "GC=F", direction: "LONG", grade: "A", confidence: 80, status: "STOPPED",
    lots: 0.02, thesis: null, doctrine_bias: null, doctrine_risk_multiplier: null, entry: 1, stop: 1,
    tp1: 1, tp2: 1, bar_time: null, close_bar_time: null, outcome_r: null, mae_r: null, mfe_r: null, ...over,
  });

  it("finds the containing candle and drops out-of-range times", () => {
    expect(snapToCandle(candleTimes, base + H + 1800, H)).toBe(base + H);
    expect(snapToCandle(candleTimes, base - 1, H)).toBeNull();
    expect(snapToCandle(candleTimes, base + 12 * H, H)).toBeNull();
  });

  it("stacks a clone batch into one entry marker with a count", () => {
    const rows = Array.from({ length: 25 }, (_, i) => swing(5320 + i, { bar_time: bar(3), close_bar_time: bar(6) }));
    const markers = clusterMarkers(rows, [], candleTimes, "1h");
    expect(markers.map((m) => [m.kind, m.count, m.tone])).toEqual([
      ["entry", 25, null],
      ["exit", 25, "stop"],
    ]);
  });

  const routerRow = (over: Partial<RouterRow>): RouterRow => ({
    id: 9, client_order_id: "NEXUS-1", source: "POD", pod: "S1_FIXFADE", direction: "SHORT", lots: 0.01,
    entry_px: 1, stop_px: 1, tp1_px: 1, tp2_px: 1, state: "CLOSED", opened_at: bar(2),
    closed_at: bar(3), realized_pnl_usd: 4.2, close_reason: "TP2", created_at: bar(2), ...over,
  });

  it("marks router trades as their own book, toned by the recorded close reason", () => {
    expect(clusterMarkers([], [routerRow({})], candleTimes, "1h").map((m) => [m.book, m.kind, m.tone])).toEqual([
      ["router", "entry", null],
      ["router", "exit", "tp"],
    ]);
    // a week-end flatten at a loss is not a stop
    const flat = clusterMarkers([], [routerRow({ close_reason: "EOW_FLAT", realized_pnl_usd: -2 })], candleTimes, "1h");
    expect(flat.find((m) => m.kind === "exit")?.tone).toBe("flat");
  });

  it("draws no exit for an order the kernel refused", () => {
    const refused = routerRow({ state: "FAILED", opened_at: null, realized_pnl_usd: null, close_reason: "KERNEL_KILL" });
    expect(clusterMarkers([], [refused], candleTimes, "1h")).toEqual([]);
  });
});
