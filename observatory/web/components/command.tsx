"use client";

import { useMemo } from "react";

import { anchorNotice } from "@/lib/anchoring";
import { useNow } from "@/lib/clock";
import { useData } from "@/lib/data";
import { ago, durationWords, fmtDay, fmtDayTime, fmtExact, formatPct, formatPrice, formatR, parseMs, rTone } from "@/lib/format";
import { HEARTBEAT_STALE_S, expiry, openRouter, openSwing, pendingSwing, sensorLevel } from "@/lib/logic";
import { LANES, RINGS, SENSOR_AGENT, displayAgent } from "@/lib/rings";
import { biasWords, eventSentence, permissionSentence, podWords, postureSentence, routerStateWords } from "@/lib/sentences";
import type { ObsEvent, PerfBlock } from "@/lib/types";

import { Details, Empty, Notice, Section, Waiting } from "./ui";

const TONE_CLASS = { profit: "text-profit", loss: "text-loss", flat: "text-parchment", none: "text-ash" } as const;

const SOURCE_WORDS: Record<string, string> = {
  FABLE: "Issued by the AI strategist.",
  PARSE_FALLBACK: "A safety fallback: the AI's answer was missing or unreadable.",
  EXPIRY_FALLBACK: "A safety fallback: the previous doctrine expired unreviewed.",
};

function Fact({ label, value }: { label: string; value: string }) {
  return (
    <div className="min-w-0">
      <dt className="text-12 text-ash">{label}</dt>
      <dd className="mt-0.5 text-16 text-parchment [overflow-wrap:anywhere]">{value}</dd>
    </div>
  );
}

// --------------------------------------------------------------------------
// the hero: what the desk may do right now
// --------------------------------------------------------------------------

export function PosturePanel({ className = "" }: { className?: string }) {
  const { state, serverOffsetMs } = useData();
  const now = useNow();
  const nowServer = now + serverOffsetMs;
  const s = state.data;
  const d = s?.doctrine ?? null;

  if (!s || !now) {
    return (
      <section className={`rounded-xl bg-ledger p-6 ${className}`}>
        {state.error ? (
          <Empty>The desk&apos;s posture could not be loaded: {state.error}. Retrying every 10 seconds.</Empty>
        ) : (
          <Waiting what="the desk's posture" />
        )}
      </section>
    );
  }
  const posture = postureSentence(d, nowServer, s.heartbeat?.model_ok_at);
  const review = d ? expiry(d.ts, d.expires_at, nowServer) : null;
  const heartbeatMs = parseMs(s.heartbeat?.ts ?? null);
  const silent = heartbeatMs === null || nowServer - heartbeatMs > HEARTBEAT_STALE_S * 1000;

  return (
    <section className={`rounded-xl bg-ledger p-5 md:p-7 ${className}`} aria-labelledby="posture-title">
      {silent && (
        <p className="mb-1 text-14 text-ash">
          {s.heartbeat ? `Last known posture, as of ${fmtDayTime(s.heartbeat.ts)}` : "Last known posture"}
        </p>
      )}
      <h2 id="posture-title" className="text-28 font-semibold text-parchment">
        {posture.headline}
      </h2>
      <p className="mt-1 text-20 text-parchment">{permissionSentence(d, nowServer)}</p>
      <p className="mt-1 text-16 text-ash">{posture.detail}</p>

      {d && (
        <>
          <dl className="mt-6 grid grid-cols-2 gap-x-6 gap-y-4 sm:grid-cols-5">
            <Fact label="Bias" value={biasWords(d.bias).replace(/^./, (c) => c.toUpperCase())} />
            <Fact label="Conviction" value={d.conviction === null ? "Unknown" : `${d.conviction} of 10`} />
            <Fact label="Risk" value={d.risk_multiplier === null ? "Unknown" : `${d.risk_multiplier}×`} />
            <Fact label="Pods" value={d.enabled_pods.length ? podWords(d.enabled_pods) : "None"} />
            <Fact label="Swing trades" value={d.swing_signals_allowed ? "Allowed" : "Not allowed"} />
          </dl>

          {review && (
            <div className="mt-6">
              <div className="flex items-baseline justify-between gap-4 text-14">
                <span className={review.expired ? "text-caution" : "text-parchment"}>{review.text}</span>
                <span className="text-ash" title={fmtExact(d.ts)}>
                  Issued {ago(d.ts, nowServer)}
                </span>
              </div>
              <div
                className="mt-2 h-1 overflow-hidden rounded-full bg-hairline"
                role="progressbar"
                aria-label="Share of the review window used"
                aria-valuemin={0}
                aria-valuemax={100}
                aria-valuenow={review.elapsed === null ? undefined : Math.round(review.elapsed * 100)}
              >
                <div
                  className={review.expired ? "h-full bg-caution" : "h-full bg-parchment"}
                  style={{ width: `${Math.round((review.elapsed ?? 0) * 100)}%` }}
                />
              </div>
            </div>
          )}
        </>
      )}

      <p className="mt-5 text-14 text-ash">
        Kill switch unknown. The switch is a file on the trading host, and the observatory cannot read it.
      </p>

      {d && (
        <Details>
          {SOURCE_WORDS[d.source] ?? `Source ${d.source}.`} Internal source {d.source}, doctrine {d.id},
          {d.enabled_pods.length ? ` pods ${d.enabled_pods.join(", ")},` : ""} issued{" "}
          {fmtExact(d.ts)}, review horizon {d.review_horizon_min ?? "unknown"} min.
          {d.no_trade_reason ? ` Reason recorded: ${d.no_trade_reason}.` : ""}
        </Details>
      )}
    </section>
  );
}

// --------------------------------------------------------------------------
// right now: the last action of each ring
// --------------------------------------------------------------------------

/** When a ring has no event in the feed, the most recent real fact about it. */
function ringFallback(
  ring: number,
  ctx: { lastClose: string | null; heartbeat: { ts: string } | null; freshness: Record<string, { age_at_heartbeat_s: number | null }> | null },
): { agent: string; text: string; ts: string | null } | null {
  if (ring === 1 && ctx.lastClose) {
    // perf's newest close spans both books, so it is not attributed to one agent.
    return { agent: "Books", text: `The last trade in either book closed on ${fmtDay(ctx.lastClose)}.`, ts: ctx.lastClose };
  }
  if (ring === 3 && ctx.heartbeat && ctx.freshness) {
    // Summarise the ring, and name what is not fresh rather than hiding it.
    const sensors = Object.entries(ctx.freshness).filter(([key]) => SENSOR_AGENT[key]);
    const fresh = sensors.filter(([key, f]) => sensorLevel(key, f.age_at_heartbeat_s) === "fresh");
    const problems = sensors
      .filter(([key, f]) => sensorLevel(key, f.age_at_heartbeat_s) !== "fresh")
      .map(([key, f]) =>
        f.age_at_heartbeat_s === null ? `${SENSOR_AGENT[key]} not measured` : `${SENSOR_AGENT[key]} ${durationWords(f.age_at_heartbeat_s)} old`,
      );
    if (sensors.length) {
      return {
        agent: "Sensors",
        text: `${fresh.length} of ${sensors.length} fresh at the last heartbeat${problems.length ? `. ${problems.join(", ")}` : ""}.`,
        ts: ctx.heartbeat.ts,
      };
    }
  }
  return null;
}

export function RightNow({ className = "" }: { className?: string }) {
  const { events, state, perfWeek, socket, serverOffsetMs } = useData();
  const now = useNow();
  const nowServer = now + serverOffsetMs;
  const newestByRing = useMemo(() => {
    const map = new Map<number, ObsEvent>();
    for (const e of events) map.set(e.ring, e); // ascending ids: the last one wins
    return map;
  }, [events]);
  const ctx = {
    lastClose: perfWeek.shown?.newest_data_at ?? null,
    heartbeat: state.data?.heartbeat ?? null,
    freshness: state.data?.freshness ?? null,
  };

  return (
    <Section title="Right now" className={className}>
      <ul className="space-y-3">
        {[...LANES].reverse().map(({ ring, title }) => {
          const e = newestByRing.get(ring);
          const fallback = e ? null : ringFallback(ring, ctx);
          const line = e
            ? { agent: displayAgent(e.agent), text: eventSentence(e), ts: e.ts }
            : fallback;
          return (
            <li key={ring} className="flex gap-3">
              <span className="mt-1 w-[3px] shrink-0 self-stretch rounded-full" style={{ background: RINGS[ring].cssVar }} aria-hidden />
              <div className="min-w-0">
                <span className="sr-only">{title}: </span>
                {line ? (
                  <p className="text-14 text-parchment">
                    <span className="font-semibold" style={{ color: RINGS[ring].cssVar }}>
                      {line.agent}
                    </span>{" "}
                    {line.text}{" "}
                    {line.ts && (
                      <span className="text-ash" title={fmtExact(line.ts)}>
                        {now ? ago(line.ts, nowServer) : ""}
                      </span>
                    )}
                  </p>
                ) : (
                  // Say what was searched: the feed is the newest records, not the database.
                  <p className="text-14 text-ash">
                    {events.length
                      ? `Nothing for this ring among the ${events.length} newest feed records.`
                      : socket === "open"
                        ? "Nothing for this ring in the feed."
                        : "The live feed is not connected yet. Reconnecting."}
                  </p>
                )}
              </div>
            </li>
          );
        })}
      </ul>
    </Section>
  );
}

// --------------------------------------------------------------------------
// performance: rows and decisions side by side
// --------------------------------------------------------------------------

function PerfColumn({ title, block, noun }: { title: string; block: PerfBlock; noun: string }) {
  const [low, high] = block.wilson95;
  return (
    <div className="min-w-0">
      <p className="text-14 text-ash">{title}</p>
      <p className={`figure mt-1 text-20 font-semibold md:text-28 ${TONE_CLASS[rTone(block.r_sum)]}`}>{formatR(block.r_sum)}</p>
      <p className="mt-1 text-14 text-parchment">
        {block.n} {noun}
        {block.n === 1 ? "" : "s"}, {formatPct(block.win_rate)} won
      </p>
      {low !== null && high !== null && (
        <p className="text-14 text-ash">
          The true win rate is likely between {formatPct(low)} and {formatPct(high)}.
        </p>
      )}
    </div>
  );
}

export function Performance({ className = "" }: { className?: string }) {
  const { perfWeek } = useData();
  const perf = perfWeek.shown;
  return (
    <Section title="Performance" aside={perf ? (perfWeek.anchored ? `7 days to ${fmtDay(perf.until)}` : "Last 7 days") : undefined} className={className}>
      {!perf ? (
        perfWeek.error ? <Empty>Performance could not be loaded: {perfWeek.error}. Retrying every 10 seconds.</Empty> : <Waiting what="performance" />
      ) : (
        <>
          {perfWeek.anchored && <Notice>{anchorNotice("performance", perf.newest_data_at, "7 days")}</Notice>}
          {perf.swing.rows.n === 0 ? (
            <Empty>No swing trades closed in this window, so there is nothing to measure.</Empty>
          ) : (
            <>
              <div className="grid gap-6 sm:grid-cols-2">
                <PerfColumn title="Every trade counted" block={perf.swing.rows} noun="trade" />
                <PerfColumn title="Independent decisions" block={perf.swing.decisions} noun="decision" />
              </div>
              <p className="mt-4 text-14 text-parchment">
                {perf.swing.decisions.n < 100
                  ? `${perf.swing.decisions.n} independent decision${perf.swing.decisions.n === 1 ? " is" : "s are"} too few to say anything statistically meaningful.`
                  : "Enough independent decisions to start drawing conclusions."}{" "}
                <span className="text-ash">
                  Trades that entered on the same bar in the same direction count as one decision.
                </span>
              </p>
            </>
          )}
          <p className="mt-2 text-14 text-ash">
            {perf.router.n === 0
              ? "The router book has no closed positions in this window."
              : `The router book closed ${perf.router.n} position${perf.router.n === 1 ? "" : "s"} for ${perf.router.pnl_usd.toFixed(2)} dollars.`}
            {perf.swing.expired_unfilled ? ` ${perf.swing.expired_unfilled} signals expired without filling.` : ""}
          </p>
        </>
      )}
    </Section>
  );
}

// --------------------------------------------------------------------------
// open positions, both books
// --------------------------------------------------------------------------

export function OpenPositions({ className = "" }: { className?: string }) {
  const { positions, perfWeek } = useData();
  const t = positions.data;
  const lastClose = perfWeek.shown?.newest_data_at ?? null;

  if (!t) {
    return (
      <Section title="Open positions" className={className}>
        {positions.error ? (
          <Empty>Open positions could not be loaded: {positions.error}. Retrying every 10 seconds.</Empty>
        ) : (
          <Waiting what="open positions" />
        )}
      </Section>
    );
  }
  const swing = openSwing(t.swing.rows);
  const pending = pendingSwing(t.swing.rows);
  const router = openRouter(t.router.rows);

  return (
    <Section title="Open positions" className={className}>
      <h3 className="text-16 font-semibold" style={{ color: "var(--ring1)" }}>Swing book</h3>
      <p className="text-12 text-ash">The analyst&apos;s trades, managed by the paper engine.</p>
      {swing.length === 0 ? (
        <Empty>
          No open swing positions among signals from the last {t.window_days} days.
          {lastClose ? ` The last trade in either book closed on ${fmtDay(lastClose)}.` : ""}
        </Empty>
      ) : (
        <ul className="mt-2 divide-y divide-hairline">
          {swing.map((r) => (
            <li key={r.id} className="flex flex-wrap items-baseline gap-x-4 py-2 text-14">
              <span className={r.direction === "LONG" ? "text-profit" : "text-parchment"}>{r.direction === "LONG" ? "Long" : "Short"}</span>
              <span>Entry {formatPrice(r.entry)}</span>
              <span className="text-ash">Stop {formatPrice(r.stop)}</span>
              <span className="text-ash">Target {formatPrice(r.tp2)}</span>
              <span className="text-ash" title="The bar on which the fill was seen, not a fill time">
                Filled on the {fmtDayTime(r.bar_time)} bar
              </span>
            </li>
          ))}
        </ul>
      )}
      {pending.length > 0 && (
        <p className="text-14 text-ash">
          {pending.length} signal{pending.length === 1 ? " is" : "s are"} waiting for an entry price.
        </p>
      )}

      <h3 className="mt-4 text-16 font-semibold" style={{ color: "var(--ring1)" }}>Router book</h3>
      <p className="text-12 text-ash">Pod orders, through the kernel.</p>
      {router.length === 0 ? (
        <Empty>No open router positions among orders from the last {t.window_days} days.</Empty>
      ) : (
        <ul className="mt-2 divide-y divide-hairline">
          {router.map((r) => (
            <li key={r.id} className="flex flex-wrap items-baseline gap-x-4 py-2 text-14">
              <span>{r.direction === "LONG" ? "Long" : "Short"}</span>
              <span title={r.pod ?? r.source ?? undefined}>{r.pod ? podWords([r.pod]) : "No pod recorded"}</span>
              <span>Entry {formatPrice(r.entry_px)}</span>
              <span className="text-ash" title={r.state ?? undefined}>
                {routerStateWords(r.state)}
              </span>
            </li>
          ))}
        </ul>
      )}
    </Section>
  );
}
