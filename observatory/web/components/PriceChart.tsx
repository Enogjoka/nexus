"use client";

import {
  CandlestickSeries,
  ColorType,
  CrosshairMode,
  LineStyle,
  TickMarkType,
  createChart,
  createSeriesMarkers,
  type IChartApi,
  type IPriceLine,
  type ISeriesApi,
  type ISeriesMarkersPluginApi,
  type SeriesMarker,
  type Time,
  type UTCTimestamp,
} from "lightweight-charts";
import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";

import { chartOpening, openingSentence, type Opening } from "@/lib/chartFrame";
import { fmtDay, fmtDayTime, fmtTime, formatPrice, parseMs } from "@/lib/format";
import { clusterMarkers, openRouter, openSwing, type MarkerCluster, type Timeframe } from "@/lib/logic";
import type { Candle, RouterRow, SwingRow } from "@/lib/types";

// The design tokens, for a canvas that cannot read CSS variables.
const T = {
  vault: "#1b2230",
  hairline: "#34405a",
  parchment: "#e9e4d8",
  ash: "#9aa3b5",
  gold: "#d9b45a",
  profit: "#5fbf8f",
  loss: "#e0645a",
  ring1: "#5aa9e6",
};

const TONE_COLOR = { stop: T.loss, be: T.ash, tp: T.profit, flat: T.ash } as const;
// A letter as well as a colour, so outcomes do not differ by hue alone.
// "C" is any other close, such as the router's week-end flatten.
const TONE_LETTER = { stop: "S", be: "B", tp: "T", flat: "C" } as const;

const TF_SECONDS: Record<Timeframe, number> = { "1h": 3600, "4h": 4 * 3600, "1d": 86400 };
const TF_WORDS: Record<Timeframe, string> = { "1h": "hourly", "4h": "four-hourly", "1d": "daily" };
// Phones open on this many bars, so clustered markers stay readable.
const PHONE_BARS = 96;
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

// Day ticks carry the month ("14 Sep"), so an old window says when it is.
function tickMark(time: Time, type: TickMarkType): string | null {
  if (typeof time !== "number") return null;
  const d = new Date(time * 1000);
  if (type === TickMarkType.Year) return String(d.getUTCFullYear());
  if (type === TickMarkType.Month) return MONTHS[d.getUTCMonth()];
  if (type === TickMarkType.DayOfMonth) return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]}`;
  return fmtTime(d.toISOString());
}

const narrowQuery = "(max-width: 767px)";
function subscribeNarrow(onChange: () => void) {
  const mq = window.matchMedia(narrowQuery);
  mq.addEventListener("change", onChange);
  return () => mq.removeEventListener("change", onChange);
}
function useNarrow(): boolean {
  return useSyncExternalStore(subscribeNarrow, () => window.matchMedia(narrowQuery).matches, () => false);
}

/**
 * Show the opening window. False when the chart has no width yet (it sizes
 * itself after layout, and a window set before then is lost): the size
 * listener tries again.
 */
function openChart(chart: IChartApi, o: Opening): boolean {
  if (chart.timeScale().width() <= 0) return false;
  if (o.focused || o.narrowed) chart.timeScale().setVisibleRange({ from: o.from as UTCTimestamp, to: o.to as UTCTimestamp });
  else chart.timeScale().fitContent();
  return true;
}

function toMarker(c: MarkerCluster): SeriesMarker<Time> {
  const long = c.direction === "LONG";
  const text = c.count > 1 ? `×${c.count}` : "";
  if (c.kind === "entry") {
    return {
      time: c.time as UTCTimestamp,
      position: long ? "belowBar" : "aboveBar",
      shape: c.book === "router" ? "square" : long ? "arrowUp" : "arrowDown",
      color: T.ring1,
      text,
      size: c.count > 1 ? 1.5 : 1,
    };
  }
  return {
    time: c.time as UTCTimestamp,
    position: long ? "aboveBar" : "belowBar",
    shape: "circle",
    color: TONE_COLOR[c.tone ?? "flat"],
    text: `${TONE_LETTER[c.tone ?? "flat"]}${text}`,
  };
}

function describe(c: MarkerCluster): string {
  const book = c.book === "router" ? "router" : "swing";
  const noun = c.count === 1 ? "trade" : "trades";
  if (c.kind === "entry") return `${c.count} ${book} ${noun} entered ${c.direction === "LONG" ? "long" : "short"} on this bar.`;
  const how = c.tone === "tp" ? "took profit" : c.tone === "be" ? "closed at break-even" : c.tone === "stop" ? "were stopped out" : "closed for another reason";
  return `${c.count} ${book} ${noun} ${c.count === 1 ? how.replace("were ", "was ") : how} on this bar.`;
}

export default function PriceChart({
  tf,
  candles,
  swing,
  router,
  focus,
  loading = false,
}: {
  tf: Timeframe;
  candles: Candle[];
  swing: SwingRow[];
  router: RouterRow[];
  /** Open the view on this period (seconds), e.g. the trades listed below, when they are older than the prices. */
  focus?: { from: number; to: number } | null;
  /** True until the first answer for this timeframe, so "no data" is never claimed early. */
  loading?: boolean;
}) {
  const box = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const seriesRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const markersRef = useRef<ISeriesMarkersPluginApi<Time> | null>(null);
  const linesRef = useRef<IPriceLine[]>([]);
  const appliedKey = useRef<string | null>(null);
  const [hover, setHover] = useState<string | null>(null);
  const narrow = useNarrow();

  const bars = useMemo(() => {
    const out: { time: UTCTimestamp; open: number; high: number; low: number; close: number }[] = [];
    for (const c of candles) {
      const ms = parseMs(c.ts);
      if (ms === null) continue;
      const time = Math.floor(ms / 1000) as UTCTimestamp;
      if (out.length && time <= out[out.length - 1].time) continue; // strictly ascending
      out.push({ time, open: c.open, high: c.high, low: c.low, close: c.close });
    }
    return out;
  }, [candles]);

  const clusters = useMemo(
    () => clusterMarkers(swing, router, bars.map((b) => b.time), tf),
    [swing, router, bars, tf],
  );

  // Where the view opens (lib/chartFrame): the focus period once the prices
  // reach it, else everything; on phones, the last PHONE_BARS bars of that.
  // The window is latched by its key, so the caption names the window the
  // chart was actually opened on, not one recomputed from newer data.
  const live = useMemo(
    () => chartOpening(bars.map((b) => b.time as number), focus, tf, TF_SECONDS[tf], narrow, PHONE_BARS),
    [bars, focus, tf, narrow],
  );
  const [opened, setOpened] = useState<Opening | null>(null);
  if (live && live.key !== opened?.key) setOpened(live);
  const opening = live ? (opened?.key === live.key ? opened : live) : null;
  const openingRef = useRef(opening);
  useEffect(() => {
    openingRef.current = opening;
  });

  useEffect(() => {
    if (!box.current) return;
    const chart = createChart(box.current, {
      autoSize: true,
      layout: {
        background: { type: ColorType.Solid, color: T.vault },
        textColor: T.ash,
        fontFamily: '"Barlow", system-ui, sans-serif',
        fontSize: 12,
        // The licence's attribution is the text link under the chart; the
        // logo would be an off-palette tab stop that calls out to tradingview.com.
        attributionLogo: false,
      },
      grid: { vertLines: { color: T.hairline }, horzLines: { color: T.hairline } },
      rightPriceScale: { borderColor: T.hairline },
      timeScale: { borderColor: T.hairline, timeVisible: true, secondsVisible: false, tickMarkFormatter: tickMark },
      crosshair: {
        mode: CrosshairMode.Normal,
        vertLine: { color: T.ash, labelBackgroundColor: T.hairline },
        horzLine: { color: T.ash, labelBackgroundColor: T.hairline },
      },
      // Vertical swipes and the mouse wheel scroll the page, not the chart;
      // drag (or pinch) to move and zoom it.
      handleScroll: { mouseWheel: false, pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: false },
      handleScale: { mouseWheel: false, pinch: true, axisPressedMouseMove: { time: true, price: false }, axisDoubleClickReset: true },
    });
    const series = chart.addSeries(CandlestickSeries, {
      upColor: T.parchment,
      downColor: T.ash,
      borderUpColor: T.parchment,
      borderDownColor: T.ash,
      wickUpColor: T.parchment,
      wickDownColor: T.ash,
      // The library's last-value line follows the last bar in view, which on an
      // old window is an old close. The real latest close is drawn explicitly.
      priceLineVisible: false,
      lastValueVisible: false,
    });
    chartRef.current = chart;
    seriesRef.current = series;
    markersRef.current = createSeriesMarkers(series, []);
    return () => {
      chart.remove();
      chartRef.current = null;
      seriesRef.current = null;
      markersRef.current = null;
      linesRef.current = [];
    };
  }, []);

  // A window chosen before the chart had a width is applied once it has one.
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    const onSize = () => {
      const o = openingRef.current;
      if (o && appliedKey.current !== o.key && openChart(chart, o)) appliedKey.current = o.key;
    };
    chart.timeScale().subscribeSizeChange(onSize);
    return () => chart.timeScale().unsubscribeSizeChange(onSize);
  }, []);

  useEffect(() => {
    const series = seriesRef.current;
    const chart = chartRef.current;
    if (!series || !chart) return;
    series.setData(bars);
    markersRef.current?.setMarkers(clusters.map(toMarker));

    for (const line of linesRef.current) series.removePriceLine(line);
    linesRef.current = [];
    const addLine = (price: number | null, color: string, title: string) => {
      if (price === null || !Number.isFinite(price)) return;
      linesRef.current.push(
        series.createPriceLine({ price, color, lineWidth: 1, lineStyle: LineStyle.Dashed, axisLabelVisible: true, title }),
      );
    };
    for (const r of openSwing(swing)) {
      addLine(r.stop, T.loss, "Stop");
      addLine(r.tp1, T.profit, "Target 1");
      addLine(r.tp2, T.profit, "Target 2");
    }
    for (const r of openRouter(router)) {
      addLine(r.stop_px, T.loss, "Stop");
      addLine(r.tp1_px, T.profit, "Target 1");
      addLine(r.tp2_px, T.profit, "Target 2");
    }
    if (bars.length) {
      linesRef.current.push(
        series.createPriceLine({
          price: bars[bars.length - 1].close,
          color: T.gold,
          lineWidth: 1,
          lineStyle: LineStyle.Solid,
          axisLabelVisible: true,
          title: "Latest",
        }),
      );
    }
    // Open on the window once per key (see lib/chartFrame): again when the
    // prices first reach the trades, never when the window merely slides, so
    // the operator's own scrolling is kept.
    if (opening && appliedKey.current !== opening.key && openChart(chart, opening)) appliedKey.current = opening.key;
  }, [bars, clusters, swing, router, opening]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    const onMove = (param: { time?: Time }) => {
      if (param.time === undefined) {
        setHover(null);
        return;
      }
      const at = clusters.filter((c) => c.time === param.time);
      setHover(at.length ? at.map(describe).join(" ") : null);
    };
    chart.subscribeCrosshairMove(onMove);
    return () => chart.unsubscribeCrosshairMove(onMove);
  }, [clusters]);

  const latest = bars.length ? bars[bars.length - 1] : null;
  const iso = (t: number) => new Date(t * 1000).toISOString();
  const latestText = latest ? `Latest price ${formatPrice(latest.close)}, bar of ${fmtDayTime(iso(latest.time))}.` : "";
  // The caption names the opened window; the latest price only when it is that window's last bar.
  const frame = openingSentence(opening, latest && opening && latest.time === opening.last ? latest.close : null, PHONE_BARS);
  // Count what is actually marked: unfilled signals and rows outside the
  // candles have no marker.
  const trades = new Set(clusters.filter((c) => c.kind === "entry").flatMap((c) => c.ids.map((id) => `${c.book}:${id}`))).size;
  const summary = live
    ? `Gold futures, ${TF_WORDS[tf]} candles from ${fmtDay(iso(live.first))} to ${fmtDay(iso(live.last))}. ${latestText} ${
        trades ? `${trades} trade entr${trades === 1 ? "y" : "ies"} marked; every signal is listed in the tables below.` : "No trade entries marked."
      }`
    : "Gold futures price chart, no prices loaded.";

  return (
    <div>
      {frame && <p className="mb-3 text-14 text-ash">{frame}</p>}
      <div className="relative">
        <div ref={box} role="img" aria-label={summary} className="h-[300px] w-full md:h-[520px]" />
        {bars.length === 0 && (
          <p className="absolute inset-0 flex items-center justify-center px-6 text-center text-16 text-ash">
            {loading ? `Loading ${TF_WORDS[tf]} prices.` : "No price data for this timeframe on this database."}
          </p>
        )}
      </div>
      <p className={`mt-2 min-h-5 text-14 ${hover ? "text-parchment" : "text-ash"}`} aria-live="polite">
        {hover ?? "Point at a marker to read what happened on that bar."}
      </p>
      <p className="text-14 text-ash">
        Arrows mark entries (squares for router orders); ×25 means 25 trades entered on one bar. Dots mark exits: S
        stopped out (red), B break-even (grey), T took profit (green), C closed another way (grey). The gold line is
        the latest price.{" "}
        <a href="https://www.tradingview.com/" target="_blank" rel="noreferrer" className="text-12 underline hover:text-parchment">
          Chart by TradingView Lightweight Charts
        </a>
      </p>
    </div>
  );
}
