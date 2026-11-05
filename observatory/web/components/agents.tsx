"use client";

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import { apiGet } from "@/lib/api";
import { useNow } from "@/lib/clock";
import { useData } from "@/lib/data";
import { ago, fmtDay, fmtDayTime, fmtExact } from "@/lib/format";
import { sensorLevel } from "@/lib/logic";
import {
  AGENT_SENSOR,
  BROKEN_FLOW,
  FLOW,
  LANES,
  LEVEL_SEVERITY,
  RINGS,
  SENSOR_NOUN,
  displayAgent,
  flowEdge,
  severityBorder,
  severityWords,
} from "@/lib/rings";
import {
  STATUS_LABEL,
  cardStatus,
  cleanLogMessage,
  eventSentence,
  lastActionLine,
  sensorSentence,
  type CardStatus,
} from "@/lib/sentences";
import { bucketHourly, sparkTotal, type SparkBucket } from "@/lib/sparkline";
import type { ActivityResponse, AgentLogResponse, AgentRow, LogRow, ObsEvent, Ring } from "@/lib/types";

import Sheet from "./Sheet";
import { Details, Empty, Notice } from "./ui";

// Card order inside each lane, chosen so the flow mostly runs left to right
// and downward. Agents the API knows that are not listed here are appended.
const LANE_ORDER: Record<Ring, string[]> = {
  3: ["Price feed", "State vector", "Macro (FRED)", "Positioning (COT)", "Calendar", "News", "Basis", "Other"],
  2: ["Doctrine", "Analyst", "Validator", "Regime model", "Memory", "Learning loop"],
  1: ["Pods", "Router", "Position engine", "Paper engine", "Link"],
  0: ["Kernel", "Stage", "Supervisor", "Telegram"],
};

const STATUS_COLOR: Record<CardStatus, string> = {
  active: "var(--profit)",
  quiet: "var(--ash)",
  failing: "var(--loss)",
  "never seen": "var(--ash)",
  "no log": "var(--ash)",
  unlogged: "var(--ash)",
};

const SPARK_PAGES = 4;
const SPARK_PAGE = 500;
const SPARK_REFRESH_MS = 5 * 60_000;
const TRAVEL_MS = 900;
const SHEET_AUDIT = 50;
const GLOW_MS = 2000;

interface CardModel {
  name: string;
  ring: Ring;
  status: CardStatus;
  statusText: string;
  last: string;
  lastTs: string | null;
  lastSource: "log" | "audit" | "heartbeat" | "none";
  stale: boolean;
}

// --------------------------------------------------------------------------
// sparklines: client-side hourly buckets from /activity (the API has no bucket endpoint)
// --------------------------------------------------------------------------

type Spark = { buckets: SparkBucket[]; capped: boolean; error?: boolean; feedShort?: boolean };
type Sparks = Record<string, Spark>;

function useSparklines(names: string[], enabled: boolean, nowServer: number): Sparks {
  const { token, onAuthFail } = useData();
  const [sparks, setSparks] = useState<Sparks>({});
  const key = names.join("|");
  const endRef = useRef(nowServer);
  useEffect(() => {
    endRef.current = nowServer;
  });

  useEffect(() => {
    if (!enabled || !names.length) return;
    let alive = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const load = async () => {
      const end = endRef.current || Date.now();
      const since = new Date(end - 24 * 3600_000).toISOString();
      const next: Sparks = {};
      for (const name of names) {
        const rows: LogRow[] = [];
        let before: number | null = null;
        let capped = false;
        try {
          for (let page = 0; page < SPARK_PAGES; page++) {
            const params = new URLSearchParams({ agent: name, since, limit: String(SPARK_PAGE) });
            if (before !== null) params.set("before_id", String(before));
            const resp: ActivityResponse = await apiGet<ActivityResponse>(`/api/v1/activity?${params}`, token);
            rows.push(...(resp.rows ?? []));
            before = resp.next_before_id;
            if (before === null) break;
            if (page === SPARK_PAGES - 1) capped = true;
          }
        } catch (err) {
          if ((err as Error).name === "AuthError") onAuthFail();
          next[name] = { buckets: [], capped: false, error: true };
          continue;
        }
        next[name] = { buckets: bucketHourly(rows, end), capped };
        if (!alive) return;
      }
      if (alive) setSparks(next);
      if (alive) timer = setTimeout(load, SPARK_REFRESH_MS);
    };
    void load();
    return () => {
      alive = false;
      clearTimeout(timer);
    };
    // names is captured through `key`, its stable signature
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, enabled, token, onAuthFail]);

  return sparks;
}

/**
 * Without the action log, the same 24 hourly bars from the audit records the
 * feed holds. The feed is the newest records only, so when its oldest record
 * is younger than 24 hours the count is a floor, marked "+".
 */
function auditSparks(names: string[], events: ObsEvent[], endMs: number): Sparks {
  const startMs = endMs - 24 * 3600_000;
  const oldest = events.length ? Date.parse(events[0].ts ?? "") : NaN;
  // The whole feed starts inside the window: nothing about the window's start is known.
  const feedShort = Number.isFinite(oldest) && oldest > startMs;
  const out: Sparks = {};
  for (const name of names) {
    const mine = events.filter((e) => e.ts && displayAgent(e.agent) === name);
    const rows = mine.map((e) => ({ ts: e.ts as string, level: e.severity === "error" || e.severity === "critical" ? "ERROR" : null }));
    // The projector backfills only each table's newest rows, so unless this
    // agent's own records reach back past the window, its count is a floor.
    const agentOldest = mine.length ? Date.parse(mine[0].ts ?? "") : NaN;
    const capped = feedShort || (Number.isFinite(agentOldest) && agentOldest > startMs);
    out[name] = { buckets: bucketHourly(rows, endMs), capped, feedShort };
  }
  return out;
}

function Sparkline({ spark, fromAudit, sensor }: { spark?: Spark; fromAudit: boolean; sensor: boolean }) {
  if (fromAudit && sensor) {
    // Sensors write no audit records, so there is nothing to count.
    return <p className="mt-2 border-t border-hairline pt-1.5 text-12 text-ash">No 24-hour log on this database.</p>;
  }
  if (!spark) return <p className="mt-2 text-12 text-ash">{fromAudit ? "Waiting for the audit feed." : "Loading 24-hour activity."}</p>;
  if (spark.error) return <p className="mt-2 text-12 text-ash">24-hour activity could not be loaded.</p>;
  const max = Math.max(1, ...spark.buckets.map((b) => b.count));
  const total = sparkTotal(spark.buckets);
  const noun = fromAudit ? (total === 1 ? "audit record" : "audit records") : "";
  const words =
    total === 0
      ? fromAudit
        ? spark.feedShort
          ? "The feed does not reach back 24 hours"
          : "No audit records in 24 hours"
        : "Nothing in 24 hours"
      : `${total}${spark.capped ? "+" : ""}${noun ? ` ${noun}` : ""} in 24 hours`;
  return (
    <div className="mt-2 flex items-end gap-2">
      <svg viewBox="0 0 96 20" className="h-5 w-24 shrink-0" role="img" aria-label={words}>
        <line x1="0" y1="19.5" x2="96" y2="19.5" stroke="var(--hairline)" strokeWidth="1" />
        {spark.buckets.map((b, i) =>
          b.count ? (
            <rect
              key={i}
              x={i * 4}
              y={20 - Math.max(2, (b.count / max) * 20)}
              width="3"
              height={Math.max(2, (b.count / max) * 20)}
              fill={b.errors ? "var(--loss)" : "var(--ash)"}
            />
          ) : null,
        )}
      </svg>
      <span className="text-12 text-ash" aria-hidden>
        {words}
      </span>
    </div>
  );
}

// --------------------------------------------------------------------------
// the screen
// --------------------------------------------------------------------------

export default function AgentFlow() {
  const { agents, state, events, arrivals, perfWeek, socket, serverOffsetMs } = useData();
  // An empty feed before the socket has ever opened is "not loaded", not "nothing".
  const feedLoaded = events.length > 0 || socket === "open";
  const now = useNow();
  const nowServer = now + serverOffsetMs;
  const [selected, setSelected] = useState<string | null>(null);

  const logMissing = agents.data?.missing != null;
  const rows = useMemo(() => new Map((agents.data?.agents ?? []).map((a) => [a.agent, a])), [agents.data]);
  const newestEvent = useMemo(() => {
    const map = new Map<string, ObsEvent>();
    for (const e of events) map.set(displayAgent(e.agent), e);
    return map;
  }, [events]);

  const lanes = useMemo(() => {
    return LANES.map(({ ring, title }) => {
      const names = [...LANE_ORDER[ring]];
      for (const a of agents.data?.agents ?? []) if (a.ring === ring && !names.includes(a.agent)) names.push(a.agent);
      return { ring, title, names };
    });
  }, [agents.data]);

  const lastClose = perfWeek.shown?.newest_data_at ?? null;
  const card = (name: string, ring: Ring): CardModel => {
    const row: AgentRow | undefined = rows.get(name);
    const event = newestEvent.get(name);
    const sensorKey = AGENT_SENSOR[name];
    const heartbeat = state.data?.heartbeat ?? null;
    const fresh = sensorKey ? state.data?.freshness?.[sensorKey] : undefined;
    // Say what was searched, not "never": the feed is only the newest records.
    let last = events.length
      ? `Nothing among the ${events.length} newest audit records.`
      : feedLoaded
        ? "No audit records in the feed."
        : "The audit feed has not loaded yet.";
    if (name === BROKEN_FLOW[0] && lastClose) {
      // The same fact the Command screen gives for ring 1.
      last = `${last} The last trade in either book closed on ${fmtDay(lastClose)}.`;
    }
    let lastTs: string | null = null;
    let lastSource: CardModel["lastSource"] = "none";
    if (row?.last_message && row.last_ts) {
      last = lastActionLine(cleanLogMessage(row.last_message), row.last_ts, nowServer);
      lastTs = row.last_ts;
      lastSource = "log";
    } else if (event) {
      last = lastActionLine(eventSentence(event), event.ts, nowServer);
      lastTs = event.ts;
      lastSource = "audit";
    } else if (sensorKey && heartbeat) {
      last = sensorSentence(SENSOR_NOUN[sensorKey], fresh?.age_at_heartbeat_s ?? null, heartbeat.ts, nowServer);
      lastTs = heartbeat.ts;
      lastSource = "heartbeat";
    }
    const { status, sentence: statusText } = cardStatus(row, logMissing, nowServer, lastSource);
    // Judged at the heartbeat: whether the whole desk has gone silent since is
    // the strip's stale chip, not this sensor's fault.
    const stale = sensorKey ? sensorLevel(sensorKey, fresh?.age_at_heartbeat_s ?? null) === "stale" : false;
    return { name, ring, status, statusText, last, lastTs, lastSource, stale };
  };

  const allNames = lanes.flatMap((l) => l.names);
  const logSparks = useSparklines(allNames, !logMissing && agents.data !== null, nowServer);
  // Hour-granular, so recomputing on the minute is enough.
  const minute = Math.floor(nowServer / 60_000);
  const sparks = useMemo(
    () => (logMissing ? (feedLoaded ? auditSparks(allNames, events, minute * 60_000) : {}) : logSparks),
    // allNames is derived from lanes
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [logMissing, lanes, events, minute, logSparks, feedLoaded],
  );

  const travelling = arrivals
    .filter((a) => now > 0 && now - a.receivedMs < GLOW_MS)
    .map((a) => ({ id: a.event.id, edge: flowEdge(a.event.agent), ring: a.event.ring, agent: displayAgent(a.event.agent) }));
  const glowing = new Set(travelling.filter((t) => t.edge).map((t) => `${t.edge![0]}->${t.edge![1]}`));
  // Agents on no connector show the same two-second state on their own card.
  const litCards = new Set(travelling.filter((t) => !t.edge).map((t) => t.agent));

  if (!agents.data && !agents.error) {
    return <p className="text-14 text-ash">Waiting for the first answer about the agents.</p>;
  }
  if (!agents.data) {
    // Without the list, every card would state log facts nobody has read.
    return (
      <div className="max-w-3xl">
        <h1 className="text-28 font-semibold text-parchment">Agents</h1>
        <p className="mt-3 text-16 text-parchment">The agent list could not be loaded: {agents.error}.</p>
        <p className="mt-1 text-14 text-ash">Retrying every 15 seconds.</p>
      </div>
    );
  }

  return (
    <div>
      <div className="mb-5 max-w-3xl">
        <h1 className="text-28 font-semibold text-parchment">Agents</h1>
        <p className="mt-1 text-16 text-ash">
          How a decision travels: from the sensors, through the intelligence, to execution and the kernel. When an
          agent acts, a dot runs along its line; an agent with no line lights its card.
        </p>
        {logMissing && (
          <Notice>
            The action log is not deployed on this database yet, so no agent has a log. Each card shows what the audit
            tables or the heartbeat recorded for it instead.
          </Notice>
        )}

      </div>

      <FlowBoard
        lanes={lanes}
        card={card}
        sparks={sparks}
        logMissing={logMissing}
        glowing={glowing}
        litCards={litCards}
        travelling={travelling}
        selected={selected}
        onSelect={setSelected}
      />

      {selected && (
        <AgentSheet
          name={selected}
          model={card(selected, (rows.get(selected)?.ring ?? lanes.find((l) => l.names.includes(selected))?.ring ?? 3) as Ring)}
          logMissing={logMissing}
          events={events}
          sensor={AGENT_SENSOR[selected] !== undefined}
          onClose={() => setSelected(null)}
        />
      )}
    </div>
  );
}

// --------------------------------------------------------------------------
// the board: lanes, cards, and the connectors behind them
// --------------------------------------------------------------------------

interface Edge {
  key: string;
  d: string;
  /** The ring the connector leaves from: its colour. */
  ring: Ring;
  broken?: boolean;
  /** Where a broken connector stops short. */
  end?: { x: number; y: number };
}

type Travelling = { id: number; edge: [string, string] | null; ring: Ring; agent: string };

// Cross-lane connectors attach at a card's title line; same-lane brackets at
// mid-height, so the two kinds never meet at one point.
const TITLE_Y = 26;

function edgePath(s: DOMRect, t: DOMRect, origin: DOMRect): { d: string; mid: { x: number; y: number } } {
  if (t.left > s.right + 4) {
    const x1 = s.right - origin.left;
    const y1 = s.top - origin.top + TITLE_Y;
    const x2 = t.left - origin.left;
    const y2 = t.top - origin.top + TITLE_Y;
    const dx = (x2 - x1) / 2;
    return { d: `M${x1},${y1} C${x1 + dx},${y1} ${x2 - dx},${y2} ${x2},${y2}`, mid: { x: (x1 + x2) / 2, y: (y1 + y2) / 2 } };
  }
  // Same lane: a bracket along the left edge, between the two cards' middles.
  const x1 = s.left - origin.left;
  const y1 = s.top - origin.top + s.height / 2;
  const x2 = t.left - origin.left;
  const y2 = t.top - origin.top + t.height / 2;
  const bend = 26;
  return { d: `M${x1},${y1} C${x1 - bend},${y1} ${x2 - bend},${y2} ${x2},${y2}`, mid: { x: x1 - bend * 0.75, y: (y1 + y2) / 2 } };
}

/**
 * The paper engine's missing link: the first half of the curve it would take
 * to the kernel's mid-height, so it heads for the kernel and stops in the
 * gutter, never touching the card or the router's arrow.
 */
function brokenPath(s: DOMRect, t: DOMRect, origin: DOMRect): { d: string; end: { x: number; y: number } } {
  const x1 = s.right - origin.left;
  const y1 = s.top - origin.top + TITLE_Y;
  const x2 = t.left - origin.left;
  const y2 = t.top - origin.top + t.height / 2;
  const dx = (x2 - x1) / 2;
  // de Casteljau split of M x1,y1 C x1+dx,y1 x2-dx,y2 x2,y2 at its middle
  const q1 = { x: x1 + dx / 2, y: y1 };
  const q2 = { x: (2.5 * x1 + 1.5 * x2) / 4, y: (3 * y1 + y2) / 4 };
  const end = { x: (x1 + x2) / 2, y: (y1 + y2) / 2 };
  return { d: `M${x1},${y1} C${q1.x},${q1.y} ${q2.x},${q2.y} ${end.x},${end.y}`, end };
}

function FlowBoard({
  lanes,
  card,
  sparks,
  logMissing,
  glowing,
  litCards,
  travelling,
  selected,
  onSelect,
}: {
  lanes: { ring: Ring; title: string; names: string[] }[];
  card: (name: string, ring: Ring) => CardModel;
  sparks: Sparks;
  logMissing: boolean;
  glowing: Set<string>;
  litCards: Set<string>;
  travelling: Travelling[];
  selected: string | null;
  onSelect: (name: string) => void;
}) {
  const boardRef = useRef<HTMLDivElement>(null);
  const cardRefs = useRef(new Map<string, HTMLElement>());
  const [edges, setEdges] = useState<Edge[]>([]);
  const [wide, setWide] = useState(false);

  const measure = useCallback(() => {
    const board = boardRef.current;
    if (!board) return;
    const isWide = window.matchMedia("(min-width: 1024px)").matches;
    setWide(isWide);
    if (!isWide) {
      setEdges([]);
      return;
    }
    const origin = board.getBoundingClientRect();
    const rect = (name: string) => cardRefs.current.get(name)?.getBoundingClientRect() ?? null;
    const next: Edge[] = [];
    for (const [from, to] of FLOW) {
      const s = rect(from);
      const t = rect(to);
      if (s && t) next.push({ key: `${from}->${to}`, ring: ringOf(from) ?? 3, d: edgePath(s, t, origin).d });
    }
    const [bf, bt] = BROKEN_FLOW;
    const s = rect(bf);
    const t = rect(bt);
    if (s && t) next.push({ key: `${bf}->${bt}`, ring: 1, broken: true, ...brokenPath(s, t, origin) });
    setEdges(next);
  }, []);

  // Re-measure whenever the board or ANY card changes size: the board's height
  // follows its tallest lane, so a card growing elsewhere would go unnoticed.
  const cardKey = lanes.map((l) => l.names.join(",")).join("|");
  useEffect(() => {
    const board = boardRef.current;
    if (!board) return;
    const observer = new ResizeObserver(() => measure());
    observer.observe(board);
    for (const el of cardRefs.current.values()) observer.observe(el);
    let alive = true;
    void document.fonts?.ready.then(() => {
      if (alive) measure();
    });
    return () => {
      alive = false;
      observer.disconnect();
    };
  }, [measure, cardKey]);

  const edgeByKey = new Map(edges.map((e) => [e.key, e]));

  return (
    <div ref={boardRef} className="relative">
      {wide && (
        <svg className="pointer-events-none absolute inset-0 z-0 h-full w-full overflow-visible" aria-hidden>
          <defs>
            {([0, 1, 2, 3] as Ring[]).map((r) => (
              <marker key={r} id={`arrow-${r}`} viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto">
                <path d="M0,0 L8,4 L0,8 z" fill={RINGS[r].cssVar} />
              </marker>
            ))}
            <marker id="arrow-lit" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="5" markerHeight="5" orient="auto">
              <path d="M0,0 L8,4 L0,8 z" fill="var(--parchment)" />
            </marker>
          </defs>
          {edges.map((e) =>
            e.broken ? (
              <g key={e.key}>
                <path d={e.d} fill="none" stroke="var(--caution)" strokeWidth="2" strokeDasharray="5 5" />
                {e.end && (
                  <g transform={`translate(${e.end.x},${e.end.y})`}>
                    <rect x="-11" y="-11" width="22" height="22" rx="11" fill="var(--vault)" stroke="var(--caution)" strokeWidth="1.5" />
                    <path d="M-4.5,-4.5 L4.5,4.5 M4.5,-4.5 L-4.5,4.5" stroke="var(--caution)" strokeWidth="2" />
                    {/* Above the ╳: the dashed line arrives from below, and the router's arrow passes higher up. */}
                    <text y="-34" textAnchor="middle" fontSize="12" fill="var(--caution)">
                      <tspan x="0">Bypasses</tspan>
                      <tspan x="0" dy="14">the kernel</tspan>
                    </text>
                  </g>
                )}
              </g>
            ) : (
              <path
                key={e.key}
                d={e.d}
                fill="none"
                stroke={glowing.has(e.key) ? "var(--parchment)" : RINGS[e.ring].cssVar}
                strokeWidth={glowing.has(e.key) ? 3 : 2}
                markerEnd={glowing.has(e.key) ? "url(#arrow-lit)" : `url(#arrow-${e.ring})`}
              />
            ),
          )}
          {travelling.map(({ id, edge, ring }) => {
            const path = edge ? edgeByKey.get(`${edge[0]}->${edge[1]}`) : undefined;
            if (!path) return null;
            return <TravelDot key={id} r={5} color={RINGS[ring].cssVar} path={path.d} />;
          })}
        </svg>
      )}

      <div className="relative z-10 grid grid-cols-1 gap-x-16 gap-y-2 lg:grid-cols-4">
        {lanes.map((lane, index) => (
          <div key={lane.ring} className="min-w-0">
            {!wide && index > 0 && <LaneConnector from={lanes[index - 1].ring} to={lane.ring} glowing={glowing} travelling={travelling} />}
            <h2 className="mb-3 flex items-baseline gap-2 text-20 font-semibold" style={{ color: RINGS[lane.ring].cssVar }}>
              {lane.title}
              <span className="text-12 font-normal text-ash">{RINGS[lane.ring].name}</span>
            </h2>
            <ul className="flex flex-col gap-3">
              {lane.names.map((name) => {
                const model = card(name, lane.ring);
                return (
                  <li key={name}>
                    <AgentCard
                      model={model}
                      spark={sparks[name]}
                      logMissing={logMissing}
                      lit={litCards.has(name)}
                      selected={selected === name}
                      onSelect={() => onSelect(name)}
                      refCallback={(el) => {
                        if (el) cardRefs.current.set(name, el);
                        else cardRefs.current.delete(name);
                      }}
                    />
                  </li>
                );
              })}
            </ul>
          </div>
        ))}
      </div>
    </div>
  );
}

/** Between stacked lanes on narrow screens: the flow as one vertical connector, with what crosses it. */
function LaneConnector({
  from,
  to,
  glowing,
  travelling,
}: {
  from: Ring;
  to: Ring;
  glowing: Set<string>;
  travelling: Travelling[];
}) {
  const crossing = FLOW.filter(([f, t]) => ringOf(f) === from && ringOf(t) === to);
  const lit = crossing.some(([f, t]) => glowing.has(`${f}->${t}`));
  const moving = travelling.filter((t) => t.edge && ringOf(t.edge[0]) === from && ringOf(t.edge[1]) === to);
  const caption: Record<string, string> = {
    "3-2": "Sensor data feeds the doctrine and the analyst.",
    "2-1": "Validated signals go to the paper engine. The doctrine enables the pods.",
    "1-0": "Router orders ask the kernel first.",
  };
  return (
    <div className="my-4 flex items-stretch gap-3 pl-3">
      <svg width="16" height="56" className="shrink-0 overflow-visible" aria-hidden>
        <line x1="8" y1="0" x2="8" y2="48" stroke={lit ? "var(--parchment)" : RINGS[from].cssVar} strokeWidth={lit ? 3 : 2} />
        <path d="M3,46 L8,54 L13,46" fill="none" stroke={lit ? "var(--parchment)" : RINGS[from].cssVar} strokeWidth="2" />
        {moving.map(({ id, ring }) => (
          <TravelDot key={id} r={4.5} cx={8} color={RINGS[ring].cssVar} path="M0,0 L0,48" />
        ))}
      </svg>
      <div className="self-center text-14 text-ash">
        <p>{caption[`${from}-${to}`]}</p>
        {from === 1 && to === 0 && (
          <p className="mt-1 text-caution">
            <span aria-hidden>✕ </span>The paper engine bypasses the kernel.
          </p>
        )}
      </div>
    </div>
  );
}

/**
 * The one motion. An <animateMotion> with the default begin=0 runs on the
 * timeline of an SVG mounted long before the event, so it would already be
 * over; it is started explicitly when the dot appears, exactly once.
 */
function TravelDot({ r, cx, color, path }: { r: number; cx?: number; color: string; path: string }) {
  const motion = useRef<SVGAnimateMotionElement>(null);
  useLayoutEffect(() => {
    motion.current?.beginElement();
  }, []);
  return (
    <circle r={r} cx={cx} fill={color} className="travel">
      <animateMotion ref={motion} begin="indefinite" dur={`${TRAVEL_MS}ms`} fill="freeze" path={path} />
    </circle>
  );
}

function ringOf(name: string): Ring | null {
  for (const ring of [0, 1, 2, 3] as Ring[]) if (LANE_ORDER[ring].includes(name)) return ring;
  return null;
}

function AgentCard({
  model,
  spark,
  logMissing,
  lit,
  selected,
  onSelect,
  refCallback,
}: {
  model: CardModel;
  spark?: Spark;
  logMissing: boolean;
  lit: boolean;
  selected: boolean;
  onSelect: () => void;
  refCallback: (el: HTMLElement | null) => void;
}) {
  const ring = RINGS[model.ring];
  return (
    <button
      type="button"
      ref={refCallback}
      onClick={onSelect}
      aria-pressed={selected}
      className={`block w-full rounded-md border bg-ledger py-3 pr-3 pl-4 text-left hover:border-ash ${
        selected ? "border-gold" : "border-hairline"
      }`}
      // A two-second state, not a motion: the ring edge widens when an agent
      // with no connector acts.
      style={{ borderLeft: `${lit ? 6 : 3}px solid ${ring.cssVar}` }}
    >
      <span className="flex items-baseline justify-between gap-3">
        <span className="text-16 font-semibold text-parchment">{model.name}</span>
        <span className="flex shrink-0 items-center gap-1.5 text-12 text-ash">
          <span className="inline-block size-2 rounded-full" style={{ background: STATUS_COLOR[model.status] }} aria-hidden />
          {STATUS_LABEL[model.status]}
        </span>
      </span>
      <span className="mt-1 block text-14 text-parchment [overflow-wrap:anywhere]">{model.last}</span>
      {model.lastSource === "audit" && <span className="block text-12 text-ash">From the audit tables.</span>}
      {model.lastSource === "heartbeat" && (
        <span className={`block text-12 ${model.stale ? "text-caution" : "text-ash"}`}>
          {model.stale ? "Older than this sensor's normal cadence." : "From the heartbeat's freshness check."}
        </span>
      )}
      {model.name === BROKEN_FLOW[0] && (
        <span className="mt-1 block text-14 text-caution">
          <span aria-hidden>✕ </span>
          {BROKEN_FLOW[2]}. It fills trades without asking the kernel.
        </span>
      )}
      <Sparkline spark={spark} fromAudit={logMissing} sensor={AGENT_SENSOR[model.name] !== undefined} />
    </button>
  );
}

// --------------------------------------------------------------------------
// the sheet: one agent's full timeline
// --------------------------------------------------------------------------

function AgentSheet({
  name,
  model,
  logMissing,
  events,
  sensor,
  onClose,
}: {
  name: string;
  model: CardModel;
  logMissing: boolean;
  events: ObsEvent[];
  sensor: boolean;
  onClose: () => void;
}) {
  const { token, onAuthFail, serverOffsetMs } = useData();
  const now = useNow();
  const [rows, setRows] = useState<LogRow[]>([]);
  const [next, setNext] = useState<number | null>(null);
  const [state, setState] = useState<"loading" | "ready" | "error">(logMissing ? "ready" : "loading");

  const load = useCallback(
    async (before: number | null) => {
      const params = new URLSearchParams({ limit: "50" });
      if (before !== null) params.set("before_id", String(before));
      try {
        const page = await apiGet<AgentLogResponse>(`/api/v1/agents/${encodeURIComponent(name)}/log?${params}`, token);
        setRows((prev) => (before === null ? page.rows ?? [] : [...prev, ...(page.rows ?? [])]));
        setNext(page.next_before_id);
        setState("ready");
      } catch (err) {
        if ((err as Error).name === "AuthError") onAuthFail();
        setState("error");
      }
    },
    [name, token, onAuthFail],
  );

  useEffect(() => {
    if (logMissing) return;
    let alive = true;
    void (async () => {
      if (alive) await load(null);
    })();
    return () => {
      alive = false;
    };
  }, [load, logMissing]);

  const allAudit = useMemo(() => events.filter((e) => displayAgent(e.agent) === name), [events, name]);
  const auditEvents = useMemo(() => allAudit.slice(-SHEET_AUDIT).reverse(), [allAudit]);
  const ring = RINGS[model.ring];

  return (
    <Sheet title={name} subtitle={<span>{`${ring.name}, ${ring.title.toLowerCase()}. ${model.statusText}`}</span>} onClose={onClose}>
      <p className="text-14 text-parchment">{model.last}</p>

      {logMissing && sensor ? (
        <Empty>Sensors write no audit records. Their freshness comes from the heartbeat (above).</Empty>
      ) : logMissing && events.length === 0 ? (
        <Empty>The audit feed has not loaded yet.</Empty>
      ) : logMissing && auditEvents.length === 0 ? (
        <Empty>
          Nothing for this agent among the {events.length} newest audit records. Older records cannot be paged without the
          action log.
        </Empty>
      ) : logMissing ? (
        <>
          <p className="mt-4 text-14 text-ash">
            Without the action log, here is what the audit tables recorded for this agent
            {allAudit.length > SHEET_AUDIT
              ? `: the newest ${SHEET_AUDIT} of ${allAudit.length} in the feed.`
              : `, from the ${events.length} newest records.`}
          </p>
          <Timeline items={auditEvents.map((e) => ({ key: `e${e.id}`, ts: e.ts, text: eventSentence(e), severity: e.severity, details: e.summary }))} nowMs={now + serverOffsetMs} />
        </>
      ) : state === "loading" ? (
        <p className="mt-4 text-14 text-ash">Loading this agent&apos;s log.</p>
      ) : state === "error" && rows.length === 0 ? (
        <Empty>The log could not be loaded. It will be retried when you open the sheet again.</Empty>
      ) : rows.length === 0 ? (
        <Empty>This agent has not logged anything in the last 7 days.</Empty>
      ) : (
        <>
          <Timeline
            items={rows.map((r) => ({
              key: `l${r.id}`,
              ts: r.ts,
              text: cleanLogMessage(r.message),
              severity: LEVEL_SEVERITY[r.level] ?? "info",
              details: `${r.logger}, ${r.level.toLowerCase()}, thread ${r.thread ?? "unknown"}: ${r.message}`,
            }))}
            nowMs={now + serverOffsetMs}
          />
          {next !== null && (
            <button type="button" onClick={() => void load(next)} className="mt-4 w-full rounded-md border border-ash py-2.5 text-14 text-parchment hover:border-parchment">
              Load older
            </button>
          )}
        </>
      )}
    </Sheet>
  );
}

function Timeline({
  items,
  nowMs,
}: {
  items: { key: string; ts: string | null; text: string; severity: ObsEvent["severity"]; details: string }[];
  nowMs: number;
}) {
  return (
    <ol className="mt-4 space-y-3">
      {items.map((item) => (
        <li key={item.key} className="flex gap-3">
          <span className="shrink-0 self-stretch" style={{ borderLeft: severityBorder(item.severity) }} aria-hidden />
          <div className="min-w-0">
            <p className="text-12 text-ash" title={fmtExact(item.ts)}>
              {fmtDayTime(item.ts)}, {ago(item.ts, nowMs) ?? "time unknown"}
            </p>
            <p className="text-14 text-parchment">
              {severityWords(item.severity) && <span className="sr-only">{severityWords(item.severity)} </span>}
              {item.text}
            </p>
            <Details>{item.details}</Details>
          </div>
        </li>
      ))}
    </ol>
  );
}
