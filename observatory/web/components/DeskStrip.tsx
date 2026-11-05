"use client";

import { useNow } from "@/lib/clock";
import { useData } from "@/lib/data";
import { formatPrice, formatR, formatSigned, fmtDayTime, parseMs, rTone } from "@/lib/format";
import { aiLight, computeStaleness, type AiLevel } from "@/lib/logic";
import { postureSentence } from "@/lib/sentences";

import { Dot } from "./ui";

export const LIGHT_COLOR: Record<AiLevel, string> = {
  green: "var(--profit)",
  amber: "var(--caution)",
  red: "var(--loss)",
  unknown: "var(--ash)",
};

const TONE_CLASS = { profit: "text-profit", loss: "text-loss", flat: "text-ash", none: "text-ash" } as const;

/** The newest close, and its change against the close 24 hours earlier. */
export function goldQuote(candles: { ts: string; close: number }[]) {
  if (!candles.length) return null;
  const last = candles[candles.length - 1];
  const lastMs = parseMs(last.ts) ?? 0;
  let base: { ts: string; close: number } | null = null;
  for (const c of candles) {
    const ms = parseMs(c.ts);
    if (ms !== null && ms <= lastMs - 24 * 3600_000) base = c;
  }
  return { price: last.close, ts: last.ts, change: base ? last.close - base.close : null };
}

export function stageWords(stage: string | null | undefined): string {
  if (!stage) return "Stage unknown";
  return stage[0] + stage.slice(1).toLowerCase();
}

/** The desk's state, as the strip and the phone line share it. */
export function useDeskFacts() {
  const { state, price, perfDay, serverOffsetMs } = useData();
  const now = useNow();
  const nowServer = now + serverOffsetMs;
  const s = state.data;
  const heartbeat = s?.heartbeat ?? null;
  const stale = now
    ? computeStaleness({
        nowMs: nowServer,
        lastApiOkMs: state.lastOkMs === null ? null : state.lastOkMs + serverOffsetMs,
        apiError: state.error !== null,
        heartbeatTs: heartbeat?.ts ?? null,
      })
    : null;
  const posture = s && now ? postureSentence(s.doctrine, nowServer, heartbeat?.model_ok_at) : null;
  // While the desk is silent its posture is the last one known, not a present fact.
  const silent = stale?.reason === "heartbeat_old" || stale?.reason === "no_heartbeat";
  const headline = posture
    ? silent
      ? `Last known: ${posture.headline[0].toLowerCase()}${posture.headline.slice(1)}`
      : posture.headline
    : null;
  const light = s && now ? aiLight(heartbeat !== null, heartbeat?.model_ok_at, nowServer) : null;
  const stage = heartbeat?.stage ?? s?.stage.last_stage_event?.effective_stage ?? null;
  const day = perfDay.data?.swing.rows;
  const routerDay = perfDay.data?.router.n ?? 0;
  // Closes in the rolling 24 hours, both books: R for the swing book, a count
  // for the router book (it has no R).
  const dayText =
    day === undefined
      ? perfDay.error
        ? "Last 24 hours unavailable"
        : "Last 24 hours loading"
      : day.n === 0 && routerDay === 0
        ? "No trades closed in 24 hours"
        : day.n === 0
          ? `${routerDay} router trade${routerDay === 1 ? "" : "s"} closed in 24 hours`
          : `${formatR(day.r_sum)} closed in 24 hours${routerDay ? `, plus ${routerDay} router` : ""}`;
  return {
    now,
    nowServer,
    heartbeat,
    stale,
    posture,
    headline,
    light,
    stage,
    stageTitle: heartbeat ? `Stage from the heartbeat of ${fmtDayTime(heartbeat.ts)}` : "Stage from the last boot record",
    day,
    dayText,
    quote: goldQuote(price.data?.candles ?? []),
    priceError: price.error !== null && !price.data,
  };
}

export default function DeskStrip() {
  const f = useDeskFacts();
  const quoteOld = f.quote && f.now ? f.nowServer - (parseMs(f.quote.ts) ?? 0) > 2 * 3600_000 : false;

  const staleChip = f.stale?.stale ? (
    <span className="shrink-0 rounded-full border border-loss px-2.5 py-0.5 text-14 font-medium text-loss">Stale</span>
  ) : null;

  return (
    <>
      <header className="sticky top-0 z-20 border-b border-hairline bg-vault pt-[env(safe-area-inset-top)]">
        <div className="mx-auto flex max-w-[1600px] flex-wrap items-center gap-x-8 gap-y-2 px-4 py-3 md:px-6">
          <div className="min-w-0 shrink-0" title={f.quote ? `Newest hourly close, bar of ${fmtDayTime(f.quote.ts)} UTC` : undefined}>
            <div className="flex items-baseline gap-2.5">
              <span className="figure text-28 font-semibold text-gold md:text-44">
                {f.quote ? formatPrice(f.quote.price) : f.priceError ? "Price unavailable" : "No price yet"}
              </span>
              {f.quote?.change !== null && f.quote?.change !== undefined && (
                <span className={`figure text-16 font-medium md:text-20 ${TONE_CLASS[rTone(f.quote.change)]}`}>{formatSigned(f.quote.change)}</span>
              )}
            </div>
            <p className="hidden text-12 text-ash md:block">
              {f.quote
                ? quoteOld
                  ? `Gold futures as of ${fmtDayTime(f.quote.ts)}. Change over the previous 24 hours.`
                  : "Gold futures. Change over the past 24 hours."
                : "No candles received yet."}
            </p>
            <p className="text-12 text-ash md:hidden">{f.quote && quoteOld ? `As of ${fmtDayTime(f.quote.ts)}` : "Gold futures"}</p>
          </div>

          <div className="flex min-w-0 flex-1 basis-60 items-start gap-3">
            {staleChip}
            <p className="min-w-0 text-14 text-parchment md:text-16">
              {f.headline && f.posture ? (
                <>
                  <span className="font-semibold">{f.headline}</span> {f.posture.detail}
                </>
              ) : (
                <span className="text-ash">Reading the desk&apos;s posture.</span>
              )}
            </p>
          </div>

          <div className="hidden items-center gap-2.5 md:flex" title={f.light?.label}>
            {f.light && <Dot color={LIGHT_COLOR[f.light.level]} />}
            <span className="text-14 text-parchment">{f.light ? f.light.label : "AI status loading"}</span>
          </div>
          <div className={`hidden text-14 md:block ${f.day && f.day.n ? TONE_CLASS[rTone(f.day.r_sum)] : "text-ash"}`}>{f.dayText}</div>
          <div className="hidden text-14 text-parchment md:block" title={f.stageTitle}>
            {stageWords(f.stage)}
          </div>
        </div>
        {f.stale?.stale && f.stale.sentence && (
          <p className="mx-auto hidden max-w-[1600px] px-6 pb-2.5 text-14 text-parchment md:block" role="status">
            {f.stale.sentence}
          </p>
        )}
      </header>

      {/* Phones: the strip stays one compact sticky row; the rest scrolls away. */}
      <div className="border-b border-hairline px-4 py-2.5 md:hidden">
        <p className="flex items-center gap-2 text-14 text-parchment">
          {f.light && <Dot color={LIGHT_COLOR[f.light.level]} />}
          <span>
            {f.light ? f.light.label : "AI status loading"}. {stageWords(f.stage)}. {f.dayText}.
          </span>
        </p>
        {f.stale?.stale && f.stale.sentence && (
          <p className="mt-1 text-14 text-parchment" role="status">
            {f.stale.sentence}
          </p>
        )}
      </div>
    </>
  );
}
