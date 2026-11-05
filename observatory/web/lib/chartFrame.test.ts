// The Trades chart opens on the window its caption names, so the markers of
// the trades listed below it are on screen.
import { describe, expect, it } from "vitest";

import { chartOpening, openingSentence } from "./chartFrame";

const H = 3600;
const sec = (isoTime: string) => Date.parse(isoTime) / 1000;
const hourly = (fromIso: string, toIso: string) => {
  const out: number[] = [];
  for (let t = sec(fromIso); t <= sec(toIso); t += H) out.push(t);
  return out;
};

// As on the production copy: the trades listed run from 11 to 25 Sep (the
// window ends 12 hours after the newest signal); prices run on to 30 Oct.
const focus = { from: sec("2026-09-11T11:53:08Z"), to: sec("2026-09-25T23:53:08Z") };
const entries = ["2026-09-20T09:00:00Z", "2026-09-22T05:00:00Z", "2026-09-25T11:00:00Z"].map(sec);

describe("where the price chart opens", () => {
  it("opens again on the caption's window once the prices reach the trades", () => {
    // The short candle window answers first and does not reach the trades.
    const short = chartOpening(hourly("2026-10-21T10:00:00Z", "2026-10-30T10:00:00Z"), focus, "1h", H, false, 96)!;
    expect(short.focused).toBe(false);
    expect(openingSentence(short, 3998.4, 96)).toBeNull();

    // Then the long window covering them: the key changes, so the chart opens again.
    const long = chartOpening(hourly("2026-09-10T10:00:00Z", "2026-10-30T10:00:00Z"), focus, "1h", H, false, 96)!;
    expect(long.key).not.toBe(short.key);
    expect([long.from, long.to]).toEqual([focus.from, focus.to]);

    // The caption names exactly that window...
    expect(openingSentence(long, 3998.4, 96)).toBe(
      "Showing 11 Sep to 25 Sep, the period of the trades below. Prices continue to 30 Oct, 10:00; drag the " +
        "chart to see them. Latest price 3,998.40, bar of 30 Oct, 10:00.",
    );
    // ...and the trades' markers are inside it.
    for (const t of entries) {
      expect(t).toBeGreaterThanOrEqual(long.from);
      expect(t).toBeLessThanOrEqual(long.to);
    }
  });

  it("opens again when the prices first cover the start of the period", () => {
    const part = chartOpening(hourly("2026-09-18T10:00:00Z", "2026-10-30T10:00:00Z"), focus, "1h", H, false, 96)!;
    const full = chartOpening(hourly("2026-09-10T10:00:00Z", "2026-10-30T10:00:00Z"), focus, "1h", H, false, 96)!;
    expect(part.focused && full.focused).toBe(true);
    expect(full.key).not.toBe(part.key);
  });

  it("keeps the operator's view when the window only slides by a bar", () => {
    const now = chartOpening(hourly("2026-09-10T10:00:00Z", "2026-10-30T10:00:00Z"), focus, "1h", H, false, 96)!;
    const hourLater = chartOpening(hourly("2026-09-10T11:00:00Z", "2026-10-30T11:00:00Z"), focus, "1h", H, false, 96)!;
    expect(hourLater.key).toBe(now.key);
    const live = chartOpening(hourly("2026-10-21T10:00:00Z", "2026-10-30T10:00:00Z"), null, "1h", H, false, 96)!;
    const liveLater = chartOpening(hourly("2026-10-21T11:00:00Z", "2026-10-30T11:00:00Z"), null, "1h", H, false, 96)!;
    expect(liveLater.key).toBe(live.key);
  });

  it("on a phone opens on the end of the period, and says so", () => {
    const phone = chartOpening(hourly("2026-09-10T10:00:00Z", "2026-10-30T10:00:00Z"), focus, "1h", H, true, 96)!;
    expect(phone.to).toBe(focus.to);
    expect(phone.to - phone.from).toBe(96 * H);
    expect(openingSentence(phone, null, 96)).toBe(
      "Showing 21 Sep to 25 Sep, the end of the period of the trades below. Prices continue to 30 Oct, 10:00; " +
        "drag the chart to see them.",
    );
    expect(entries[2]).toBeGreaterThanOrEqual(phone.from);
  });
});
