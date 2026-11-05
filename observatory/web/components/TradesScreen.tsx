"use client";

import { useMemo, useState } from "react";

import PriceChart from "@/components/PriceChart";
import { TradeList } from "@/components/trades";
import { Notice } from "@/components/ui";
import { anchorNotice } from "@/lib/anchoring";
import { useNow } from "@/lib/clock";
import { POLL_MS, SLOW_POLL_MS, candlesIsEmpty, tradesIsEmpty, useAnchoredPoll, useData } from "@/lib/data";
import { parseMs } from "@/lib/format";
import type { Timeframe } from "@/lib/logic";
import type { CandlesResponse, TradesResponse } from "@/lib/types";

// Chart window per timeframe. The trades API serves at most 90 days.
const WINDOW_DAYS: Record<Timeframe, number> = { "1h": 14, "4h": 60, "1d": 90 };
// When the trades shown are older than the price window, the chart reaches
// back to them (so their markers land on it), up to this many days.
const MAX_CANDLE_DAYS: Record<Timeframe, number> = { "1h": 120, "4h": 365, "1d": 365 };
const DAY_MS = 86_400_000;
const TF_LABEL: Record<Timeframe, { short: string; long: string }> = {
  "1h": { short: "H1", long: "hourly" },
  "4h": { short: "H4", long: "four-hourly" },
  "1d": { short: "D1", long: "daily" },
};

export default function TradesScreen() {
  const { token, onAuthFail, serverOffsetMs } = useData();
  const now = useNow();
  const [tf, setTf] = useState<Timeframe>("1h");
  const days = WINDOW_DAYS[tf];

  const trades = useAnchoredPoll<TradesResponse>(`/api/v1/trades?days=${days}`, token, POLL_MS, onAuthFail, tradesIsEmpty);
  // Cover the trades being listed. An unanchored candle window ends now and an
  // anchored one at the newest price (earlier), so reaching back from now to
  // the trades' start covers them either way.
  const tradesSinceMs = parseMs(trades.shown?.since);
  const nowMs = now ? now + serverOffsetMs : null;
  const candleDays =
    tradesSinceMs !== null && nowMs !== null
      ? Math.min(MAX_CANDLE_DAYS[tf], Math.max(days, Math.ceil((nowMs - tradesSinceMs) / DAY_MS) + 1))
      : days;
  const candles = useAnchoredPoll<CandlesResponse>(`/api/v1/candles?tf=${tf}&days=${candleDays}`, token, SLOW_POLL_MS, onAuthFail, candlesIsEmpty);
  // An answer counts only for the timeframe asked for: after a switch, the old
  // timeframe's answer is still held until the new one arrives.
  const current = candles.shown && candles.shown.tf === tf ? candles.shown : null;
  const chartCandles = current ? current.candles : [];
  const pricesError =
    candles.error && (!current || current.candles.length === 0)
      ? current?.newest_data_at
        ? `Older prices exist, but they could not be loaded: ${candles.error}. Retrying every minute.`
        : `Prices could not be loaded: ${candles.error}. Retrying every minute.`
      : null;
  // When the trades are older than the newest prices, open the chart on them.
  const tradesUntilMs = parseMs(trades.shown?.until);
  const focusFrom = trades.anchored && tradesSinceMs !== null && tradesUntilMs !== null ? Math.floor(tradesSinceMs / 1000) : null;
  const focusTo = focusFrom !== null && tradesUntilMs !== null ? Math.floor(tradesUntilMs / 1000) + 12 * 3600 : null;
  const focus = useMemo(
    () => (focusFrom !== null && focusTo !== null ? { from: focusFrom, to: focusTo } : null),
    [focusFrom, focusTo],
  );

  return (
    <div className="space-y-8">
      <section>
        <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
          <h1 className="text-28 font-semibold text-parchment">Gold futures, {TF_LABEL[tf].long}</h1>
          {/* No overflow-hidden here: it would clip the focus ring. The outer buttons carry the rounding. */}
          <div className="flex rounded-md border border-ash" role="group" aria-label="Timeframe">
            {(Object.keys(TF_LABEL) as Timeframe[]).map((key) => (
              <button
                key={key}
                type="button"
                onClick={() => setTf(key)}
                aria-pressed={tf === key}
                className={`min-h-11 min-w-12 px-3 py-2 text-14 font-medium first:rounded-l-md last:rounded-r-md md:min-h-0 ${
                  tf === key ? "bg-ledger text-gold" : "text-ash hover:text-parchment"
                }`}
              >
                {TF_LABEL[key].short}
              </button>
            ))}
          </div>
        </div>
        {candles.anchored && current && <Notice>{anchorNotice("prices", current.newest_data_at)}</Notice>}
        {pricesError ? (
          <p className="py-16 text-center text-16 text-ash">{pricesError}</p>
        ) : (
          <PriceChart
            tf={tf}
            candles={chartCandles}
            swing={trades.shown?.swing.rows ?? []}
            router={trades.shown?.router.rows ?? []}
            focus={focus}
            loading={!current || candles.pending}
          />
        )}
      </section>

      <TradeList
        trades={trades.shown}
        error={trades.error}
        notice={trades.anchored && trades.shown ? anchorNotice("trades", trades.shown.newest_data_at) : null}
      />
    </div>
  );
}
