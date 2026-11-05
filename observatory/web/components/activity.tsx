"use client";

import { ChevronRight, SlidersHorizontal } from "lucide-react";
import { useEffect, useMemo, useState } from "react";

import { collapseRepeats, itemFromEvent, itemFromLog, mergeItems, type ActivityGroup, type ActivityItem } from "@/lib/activity";
import { rangeNotice } from "@/lib/anchoring";
import { apiGet } from "@/lib/api";
import { useNow } from "@/lib/clock";
import { useData } from "@/lib/data";
import { ago, fmtDayTime, fmtExact, fmtTime, parseMs } from "@/lib/format";
import { LANES, RINGS, severityAtLeast, severityBorder, severityWords } from "@/lib/rings";
import type { ActivityResponse, LogRow, Ring, Severity } from "@/lib/types";

import { useDeskFacts } from "./DeskStrip";
import Sheet from "./Sheet";
import { Details, Empty, Notice } from "./ui";

const RANGES: { key: string; label: string; hours: number | null }[] = [
  { key: "1h", label: "Last hour", hours: 1 },
  { key: "6h", label: "Last 6 hours", hours: 6 },
  { key: "24h", label: "Last 24 hours", hours: 24 },
  { key: "7d", label: "Last 7 days", hours: 24 * 7 },
  { key: "all", label: "Everything loaded", hours: null },
];

const LEVELS: { key: Severity | "all"; label: string; api: string | null }[] = [
  { key: "all", label: "Every level", api: null },
  { key: "info", label: "Information and above", api: "INFO" },
  { key: "warn", label: "Warnings and above", api: "WARNING" },
  { key: "error", label: "Errors only", api: "ERROR" },
];

const PAGE = 200;
const RETRY_MS = 15_000;

interface Filters {
  q: string;
  agents: string[];
  ring: Ring | "all";
  level: Severity | "all";
  range: string;
}

// 16px and 44px tall on phones: iOS zooms into smaller inputs, and fingers need the room.
const selectClass = "min-h-11 rounded-md border border-ash bg-vault px-2.5 py-2 text-16 text-parchment md:min-h-0 md:text-14";

function FilterControls({
  filters,
  setFilters,
  agentNames,
}: {
  filters: Filters;
  setFilters: (f: Filters) => void;
  agentNames: string[];
}) {
  const toggleAgent = (name: string) =>
    setFilters({
      ...filters,
      agents: filters.agents.includes(name) ? filters.agents.filter((a) => a !== name) : [...filters.agents, name],
    });
  return (
    <div className="flex flex-col gap-3 md:flex-row md:flex-wrap md:items-center">
      <label className="sr-only" htmlFor="activity-search">
        Search actions
      </label>
      <input
        id="activity-search"
        type="search"
        value={filters.q}
        onChange={(e) => setFilters({ ...filters, q: e.target.value })}
        placeholder="Search actions"
        className="min-h-11 w-full rounded-md border border-ash bg-vault px-3 py-2 text-16 text-parchment placeholder:text-ash md:min-h-0 md:w-64 md:text-14"
      />
      <details className="relative">
        <summary className={`${selectClass} inline-flex items-center gap-1.5`}>
          {filters.agents.length === 0 ? "Every agent" : `${filters.agents.length} agent${filters.agents.length === 1 ? "" : "s"}`}
          <ChevronRight className="size-3.5 rotate-90" aria-hidden />
        </summary>
        <fieldset className="z-30 mt-2 max-h-72 w-64 overflow-y-auto rounded-md border border-hairline bg-ledger p-3 md:absolute">
          <legend className="sr-only">Agents</legend>
          {agentNames.map((name) => (
            <label key={name} className="flex items-center gap-2 py-3 text-14 text-parchment md:py-1">
              <input type="checkbox" checked={filters.agents.includes(name)} onChange={() => toggleAgent(name)} className="size-4 accent-gold" />
              {name}
            </label>
          ))}
          {filters.agents.length > 0 && (
            <button type="button" className="mt-2 min-h-11 text-14 text-ash underline md:min-h-0" onClick={() => setFilters({ ...filters, agents: [] })}>
              Clear
            </button>
          )}
        </fieldset>
      </details>
      <select aria-label="Ring" className={selectClass} value={String(filters.ring)} onChange={(e) => setFilters({ ...filters, ring: e.target.value === "all" ? "all" : (Number(e.target.value) as Ring) })}>
        <option value="all">Every ring</option>
        {LANES.map(({ ring, title }) => (
          <option key={ring} value={ring}>
            {title} ({RINGS[ring].name})
          </option>
        ))}
      </select>
      <select aria-label="Level" className={selectClass} value={filters.level} onChange={(e) => setFilters({ ...filters, level: e.target.value as Severity | "all" })}>
        {LEVELS.map((l) => (
          <option key={l.key} value={l.key}>
            {l.label}
          </option>
        ))}
      </select>
      <select aria-label="Time range" className={selectClass} value={filters.range} onChange={(e) => setFilters({ ...filters, range: e.target.value })}>
        {RANGES.map((r) => (
          <option key={r.key} value={r.key}>
            {r.label}
          </option>
        ))}
      </select>
    </div>
  );
}

function dayOf(ts: string | null): string {
  return fmtDayTime(ts).split(",")[0];
}

function GroupRow({ group, nowMs }: { group: ActivityGroup; nowMs: number }) {
  const [open, setOpen] = useState(false);
  const { head } = group;
  const repeated = group.items.length > 1;
  const sameDay = head.ts && nowMs ? dayOf(head.ts) === dayOf(new Date(nowMs).toISOString()) : false;
  const since = group.since
    ? `since ${fmtTime(group.since)}${head.ts && dayOf(group.since) !== dayOf(head.ts) ? ` on ${dayOf(group.since)}` : ""}`
    : "";
  const warn = severityWords(head.severity);
  return (
    <li className="flex min-w-0 gap-3 border-b border-hairline py-3">
      <span className="shrink-0 self-stretch" style={{ borderLeft: severityBorder(head.severity) }} aria-hidden />
      <div className="grid min-w-0 flex-1 gap-x-4 md:grid-cols-[96px_160px_1fr_auto]">
        {/* Phones: time and agent share the first line, the action takes the second. */}
        <div className="flex min-w-0 items-baseline gap-2 md:contents">
          <span className="shrink-0 text-12 text-ash md:pt-0.5" title={fmtExact(head.ts)}>
            {sameDay ? fmtTime(head.ts) : fmtDayTime(head.ts)}
          </span>
          <span className="min-w-0 text-14 font-semibold" style={{ color: RINGS[head.ring]?.cssVar ?? "var(--ash)" }}>
            {head.agent}
          </span>
        </div>
        <div className="min-w-0">
          <p className="text-14 text-parchment [overflow-wrap:anywhere]">
            {warn && <span className="sr-only">{warn} </span>}
            {!repeated ? (
              head.sentence
            ) : group.identical ? (
              <>
                {head.sentence} <span className="text-ash">{`${group.items.length} times ${since}.`}</span>
              </>
            ) : (
              // The numbers differ between occurrences, so only the newest one's are shown, and called that.
              <>
                <span className="text-ash">{`${group.items.length} similar actions ${since}. Latest: `}</span>
                {head.sentence}
              </>
            )}
          </p>
          {repeated ? (
            <>
              <button
                type="button"
                onClick={() => setOpen(!open)}
                aria-expanded={open}
                className="mt-1 inline-flex min-h-11 items-center gap-1 text-12 text-ash hover:text-parchment md:min-h-0"
              >
                <ChevronRight className={`size-3.5 ${open ? "rotate-90" : ""}`} aria-hidden />
                {open ? "Hide occurrences" : "Show every occurrence"}
              </button>
              {open && (
                <ol className="mt-2 space-y-1 border-l border-hairline pl-3">
                  {group.items.map((item) => (
                    <li key={item.key} className="text-12 text-ash [overflow-wrap:anywhere]">
                      <span title={fmtExact(item.ts)}>{fmtDayTime(item.ts)}</span>, {item.sentence}
                    </li>
                  ))}
                </ol>
              )}
            </>
          ) : (
            <Details>{head.details}</Details>
          )}
        </div>
        <span className="hidden text-12 text-ash md:block">{ago(head.ts, nowMs)}</span>
      </div>
    </li>
  );
}

export default function ActivityScreen() {
  const { events, agents, socket, token, onAuthFail, serverOffsetMs } = useData();
  const now = useNow();
  const nowServer = now + serverOffsetMs;
  const [filters, setFilters] = useState<Filters>({ q: "", agents: [], ring: "all", level: "all", range: "24h" });
  const [query, setQuery] = useState("");
  const [pages, setPages] = useState<LogRow[]>([]);
  const [next, setNext] = useState<number | null>(null);
  const [logMissing, setLogMissing] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [olderError, setOlderError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [phoneFilters, setPhoneFilters] = useState(false);
  const { stale } = useDeskFacts();

  // Debounce the search box before it reaches the API.
  useEffect(() => {
    const t = setTimeout(() => setQuery(filters.q.trim()), 300);
    return () => clearTimeout(t);
  }, [filters.q]);

  const rangeHours = RANGES.find((r) => r.key === filters.range)?.hours ?? null;
  const apiLevel = LEVELS.find((l) => l.key === filters.level)?.api ?? null;
  const singleAgent = filters.agents.length === 1 ? filters.agents[0] : null;

  const pageParams = useMemo(() => {
    const params = new URLSearchParams({ limit: String(PAGE) });
    if (singleAgent) params.set("agent", singleAgent);
    if (apiLevel) params.set("level", apiLevel);
    if (query) params.set("q", query);
    return params;
  }, [singleAgent, apiLevel, query]);

  // Whole minutes, so the window (and the first-page request) moves once a minute, not every second.
  const minute = Math.floor(nowServer / 60_000);
  const sinceIso = useMemo(
    () => (rangeHours === null || !minute ? null : new Date(minute * 60_000 - rangeHours * 3600_000).toISOString()),
    [rangeHours, minute],
  );

  // First page whenever the server-side filters (agent, level, search) change.
  // The time range is applied here, on the client, so paging is never reset by
  // the clock moving on.
  useEffect(() => {
    let alive = true;
    let retry: ReturnType<typeof setTimeout> | undefined;
    const params = new URLSearchParams(pageParams);
    void (async () => {
      try {
        const resp = await apiGet<ActivityResponse>(`/api/v1/activity?${params}`, token);
        if (!alive) return;
        setLogMissing(resp.missing);
        setPages(resp.rows ?? []);
        setNext(resp.next_before_id);
        setError(null);
      } catch (err) {
        if ((err as Error).name === "AuthError") onAuthFail();
        if (!alive) return;
        setError((err as Error).message || "request failed");
        retry = setTimeout(() => setAttempt((n) => n + 1), RETRY_MS);
      } finally {
        if (alive) setLoading(false);
      }
    })();
    return () => {
      alive = false;
      clearTimeout(retry);
    };
  }, [pageParams, token, onAuthFail, attempt]);

  const loadOlder = async () => {
    if (next === null) return;
    const params = new URLSearchParams(pageParams);
    params.set("before_id", String(next));
    try {
      const resp = await apiGet<ActivityResponse>(`/api/v1/activity?${params}`, token);
      setPages((prev) => [...prev, ...(resp.rows ?? [])]);
      setNext(resp.next_before_id);
      setOlderError(null);
    } catch (err) {
      if ((err as Error).name === "AuthError") onAuthFail();
      setOlderError((err as Error).message || "request failed");
    }
  };

  const ringOf = useMemo(() => new Map((agents.data?.agents ?? []).map((a) => [a.agent, a.ring])), [agents.data]);
  const agentNames = useMemo(() => {
    const names = new Set<string>((agents.data?.agents ?? []).map((a) => a.agent));
    for (const e of events) names.add(itemFromEvent(e).agent);
    return [...names].sort();
  }, [agents.data, events]);

  // Every filter except the time range; then the range on top. When the range
  // is empty but older matching actions exist, show those and say so.
  const matching = useMemo(() => {
    const live = events.map(itemFromEvent);
    const paged = pages.map((row) => itemFromLog(row, (ringOf.get(row.agent) ?? 3) as Ring));
    const q = query.toLowerCase();
    return mergeItems(live, paged).filter(
      (item: ActivityItem) =>
        (filters.agents.length === 0 || filters.agents.includes(item.agent)) &&
        (filters.ring === "all" || item.ring === filters.ring) &&
        severityAtLeast(item.severity, filters.level === "all" ? "all" : filters.level) &&
        (!q || item.sentence.toLowerCase().includes(q) || item.details.toLowerCase().includes(q)),
    );
  }, [events, pages, ringOf, query, filters.agents, filters.ring, filters.level]);
  const inRange = useMemo(() => {
    const sinceMs = parseMs(sinceIso);
    return sinceMs === null ? matching : matching.filter((item) => (parseMs(item.ts) ?? 0) >= sinceMs);
  }, [matching, sinceIso]);
  const showingOlder = inRange.length === 0 && matching.length > 0;
  const items = showingOlder ? matching : inRange;

  const groups = useMemo(() => collapseRepeats(items), [items]);
  const rangeLabel = RANGES.find((r) => r.key === filters.range)?.label ?? "range";
  const activeFilters =
    filters.agents.length + (filters.ring === "all" ? 0 : 1) + (filters.level === "all" ? 0 : 1) + (query ? 1 : 0);

  // Green "Live" only when the socket is open AND the desk is speaking; an open
  // socket to a silent desk is a connection, not liveness.
  const newestTs = useMemo(() => {
    let best: string | null = null;
    for (const ts of [events[events.length - 1]?.ts ?? null, pages[0]?.ts ?? null]) {
      if (ts && (best === null || (parseMs(ts) ?? 0) > (parseMs(best) ?? 0))) best = ts;
    }
    return best;
  }, [events, pages]);
  const live =
    socket !== "open"
      ? { color: "var(--caution)", text: "Reconnecting to the live feed" }
      : stale?.stale
        ? { color: "var(--ash)", text: newestTs ? `Connected. Nothing new since ${fmtDayTime(newestTs)}.` : "Connected. Nothing received yet." }
        : { color: "var(--profit)", text: "Live" };

  return (
    <div>
      <div className="mb-4 flex flex-wrap items-baseline justify-between gap-3">
        <h1 className="text-28 font-semibold text-parchment">Activity</h1>
        <span className="flex items-center gap-2 text-14 text-ash">
          <span className="inline-block size-2 shrink-0 rounded-full" style={{ background: live.color }} aria-hidden />
          {live.text}
        </span>
      </div>

      <div className="mb-4 hidden md:block">
        <FilterControls filters={filters} setFilters={setFilters} agentNames={agentNames} />
      </div>
      <div className="mb-4 flex gap-2 md:hidden">
        <button type="button" onClick={() => setPhoneFilters(true)} className={`${selectClass} inline-flex items-center gap-2`}>
          <SlidersHorizontal className="size-4" aria-hidden />
          Filters{activeFilters ? `, ${activeFilters} on` : ""}
        </button>
        <span className="self-center text-14 text-ash">{RANGES.find((r) => r.key === filters.range)?.label}</span>
      </div>
      {phoneFilters && (
        <Sheet title="Filters" onClose={() => setPhoneFilters(false)}>
          <FilterControls filters={filters} setFilters={setFilters} agentNames={agentNames} />
        </Sheet>
      )}

      {logMissing && (
        <Notice>
          The action log is not deployed on this database, so older history cannot be paged. This list shows the live
          feed and the most recent records from the audit tables.
        </Notice>
      )}

      {showingOlder && <Notice>{rangeNotice(rangeLabel, items[0]?.ts)}</Notice>}

      {loading && events.length === 0 ? (
        <p className="text-14 text-ash">Loading the activity.</p>
      ) : groups.length === 0 ? (
        <Empty>
          {error
            ? `The activity could not be loaded (${error}). Retrying every ${RETRY_MS / 1000} seconds.`
            : matching.length === 0 && (filters.agents.length || filters.ring !== "all" || filters.level !== "all" || query)
              ? "Nothing matches these filters in anything loaded so far."
              : socket !== "open" && events.length === 0
                ? "The live feed is not connected yet and the log returned nothing. Reconnecting."
                : "No agent has acted yet on this database."}
        </Empty>
      ) : (
        <ul aria-label="Agent actions, newest first">
          {groups.map((group) => (
            <GroupRow key={group.key} group={group} nowMs={nowServer} />
          ))}
        </ul>
      )}

      {error && groups.length > 0 && (
        <p className="mt-3 text-14 text-ash">The log could not be reached ({error}), so this shows the live feed only. Retrying.</p>
      )}
      {next !== null && !logMissing && (
        <button type="button" onClick={() => void loadOlder()} className="mt-4 min-h-11 w-full rounded-md border border-ash py-2.5 text-14 text-parchment hover:border-parchment md:w-auto md:px-6">
          Load older
        </button>
      )}
      {olderError && <p className="mt-2 text-14 text-ash">Older actions could not be loaded ({olderError}). Try again.</p>}
    </div>
  );
}
