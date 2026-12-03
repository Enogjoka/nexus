// Task O3b: anchoring, repeat collapsing, status and posture sentences,
// sparkline bucketing, and plain event sentences.
import { describe, expect, it } from "vitest";

import { collapseRepeats, itemFromEvent, itemFromLog, mergeItems, repeatKey, type ActivityItem } from "./activity";
import { anchorNotice, needsLatest, rangeNotice } from "./anchoring";
import { flowEdge, severityBorder, severityWords } from "./rings";
import { cardStatus, routerResultWords, routerStateWords, swingPendingWords, postureSentence, statusSentence, eventSentence, cleanLogMessage, sensorSentence, permissionSentence, podWords } from "./sentences";
import { bucketHourly, sparkTotal } from "./sparkline";
import type { AgentRow, Doctrine, ObsEvent } from "./types";

const NOW = Date.parse("2026-11-02T09:00:00Z");

// --------------------------------------------------------------------------
describe("anchoring", () => {
  const since = "2026-10-26T09:00:00Z";

  it("asks for the latest window when the now-window is empty and older data exists", () => {
    expect(needsLatest({ anchor: "now", since, newest_data_at: "2026-09-25T11:53:08Z" }, true)).toBe(true);
  });

  it("does not when there is data in the window, no data at all, or it is already anchored", () => {
    expect(needsLatest({ anchor: "now", since, newest_data_at: "2026-09-25T11:53:08Z" }, false)).toBe(false);
    expect(needsLatest({ anchor: "now", since, newest_data_at: null }, true)).toBe(false);
    expect(needsLatest({ anchor: "latest", since, newest_data_at: "2026-09-25T11:53:08Z" }, true)).toBe(false);
    expect(needsLatest({ anchor: "now", since, newest_data_at: "2026-10-30T10:00:00Z" }, true)).toBe(false);
    expect(needsLatest(null, true)).toBe(false);
  });

  it("says when the Activity range is empty and older actions are shown", () => {
    expect(rangeNotice("Last 24 hours", "2026-10-30T10:45:27Z")).toBe(
      "Nothing in the last 24 hours among the actions loaded so far. Showing the most recent instead, the newest from 30 Oct, 10:45.",
    );
  });

  it("explains itself in one plain sentence", () => {
    expect(anchorNotice("trades", "2026-09-25T11:53:08Z")).toBe("No new trades since 25 Sep. Showing the latest available.");
    expect(anchorNotice("prices", "2026-10-30T10:00:00Z")).toBe("No new prices since 30 Oct, 10:00. Showing the latest available.");
    expect(anchorNotice("performance", "2026-09-28T01:00:00Z", "7 days")).toBe(
      "No trades closed in the 7 days to now. Showing the 7 days to 28 Sep.",
    );
  });
});

// --------------------------------------------------------------------------
describe("collapseRepeats", () => {
  const item = (n: number, agent: string, sentence: string, minute: number): ActivityItem => ({
    key: `event:${n}`,
    ts: `2026-10-30T${String(6 + Math.floor(minute / 60)).padStart(2, "0")}:${String(minute % 60).padStart(2, "0")}:00Z`,
    agent, ring: 3, severity: "error", sentence, details: sentence, logId: null,
  });

  it("masks numbers so near-identical lines repeat", () => {
    expect(repeatKey(item(1, "Basis", "Spot price unavailable for XAUUSD=X at 4,331.20", 0))).toBe(
      repeatKey(item(2, "Basis", "Spot price unavailable for XAUUSD=X at 4,402.80", 5)),
    );
    expect(repeatKey(item(1, "Basis", "a", 0))).not.toBe(repeatKey(item(2, "News", "a", 0)));
  });

  it("collapses three or more repeats into one group at the newest occurrence", () => {
    const newestFirst = [
      item(9, "Basis", "Spot price unavailable, try 9", 50),
      item(8, "News", "Fetched 12 articles", 45),
      item(7, "Basis", "Spot price unavailable, try 7", 40),
      item(6, "Doctrine", "Stood aside", 30),
      item(5, "Basis", "Spot price unavailable, try 5", 0),
    ];
    const groups = collapseRepeats(newestFirst);
    expect(groups.map((g) => [g.head.agent, g.items.length])).toEqual([
      ["Basis", 3],
      ["News", 1],
      ["Doctrine", 1],
    ]);
    expect(groups[0].head.key).toBe("event:9");
    expect(groups[0].since).toBe("2026-10-30T06:00:00Z");
  });

  it("knows whether a group's occurrences are identical or only similar", () => {
    const same = [item(3, "Doctrine", "Stood aside", 3), item(2, "Doctrine", "Stood aside", 2), item(1, "Doctrine", "Stood aside", 1)];
    expect(collapseRepeats(same)[0].identical).toBe(true);
    const similar = [item(3, "Analyst", "Proposed a short at 4,340.55", 3), item(2, "Analyst", "Proposed a short at 4,321.77", 2), item(1, "Analyst", "Proposed a short at 4,308.10", 1)];
    expect(collapseRepeats(similar)[0].identical).toBe(false);
  });

  it("leaves pairs alone", () => {
    const pair = [item(2, "Basis", "same", 1), item(1, "Basis", "same", 0)];
    expect(collapseRepeats(pair).map((g) => g.items.length)).toEqual([1, 1]);
  });

  it("merges live and paged rows without duplicates, newest first", () => {
    const live = itemFromEvent({
      id: 40, ts: "2026-10-30T10:00:00Z", ring: 3, agent: "Basis", event_type: "log_error", severity: "error",
      correlation_id: null, trade_id: null, summary: "basis: empty frame for XAUUSD=X",
      payload: { table: "agent_log", row_id: 77, logger: "sensors.basis", level: "ERROR", thread: "nexus-basis" },
    });
    const paged = itemFromLog({ id: 77, ts: "2026-10-30T10:00:00Z", agent: "Basis", logger: "sensors.basis", level: "ERROR", message: "basis: empty frame for XAUUSD=X", thread: "nexus-basis" }, 3);
    const older = itemFromLog({ id: 70, ts: "2026-10-30T09:00:00Z", agent: "News", logger: "sensors.news", level: "INFO", message: "fetched 3", thread: null }, 3);
    const merged = mergeItems([live], [older, paged]);
    expect(merged.map((i) => i.key)).toEqual(["log:77", "log:70"]);
    expect(merged[0].sentence).toBe("empty frame for XAUUSD=X");
  });
});

// --------------------------------------------------------------------------
describe("status and posture sentences", () => {
  const row = (over: Partial<AgentRow>): AgentRow => ({
    agent: "Basis", ring: 3, status: "quiet", last_ts: "2026-10-30T09:00:00Z", last_level: "ERROR",
    last_message: "x", counts_1h: {}, counts_24h: {}, n_1h: 0, n_24h: 0, ...over,
  });

  it("turns each status into a sentence", () => {
    expect(statusSentence(row({ status: "failing", counts_1h: { ERROR: 3, CRITICAL: 1, INFO: 2 } }), false, NOW)).toBe(
      "Failing. 4 errors in the last hour.",
    );
    expect(statusSentence(row({ status: "active", n_1h: 1 }), false, NOW)).toBe("Active. 1 action in the last hour.");
    expect(statusSentence(row({ status: "quiet" }), false, NOW)).toBe("Quiet. Last action 3 days ago.");
    expect(statusSentence(row({ status: "never seen", last_ts: null }), false, NOW)).toBe(
      "Nothing logged in the last 7 days. The log keeps 7 days.",
    );
    expect(statusSentence(row({ status: "never seen" }), true, NOW)).toBe("No log yet. The action log is not deployed on this database.");
  });

  it("never calls an agent unseen while its card shows an action from another source", () => {
    const unseen = row({ status: "never seen", last_ts: null });
    expect(cardStatus(unseen, false, NOW, "audit")).toEqual({
      status: "unlogged",
      sentence: "Nothing in the action log in the last 7 days. The audit tables recorded the action shown.",
    });
    expect(cardStatus(undefined, false, NOW, "heartbeat").status).toBe("unlogged");
    expect(cardStatus(unseen, false, NOW, "none").status).toBe("never seen");
    expect(cardStatus(unseen, true, NOW, "audit").status).toBe("no log");
    expect(cardStatus(row({ status: "quiet" }), false, NOW, "log").status).toBe("quiet");
  });

  const doctrine = (over: Partial<Doctrine>): Doctrine => ({
    id: 1, ts: "2026-11-02T08:50:00Z", bias: "BOTH", conviction: 6, risk_multiplier: 0.5, enabled_pods: [],
    swing_signals_allowed: true, source: "FABLE", no_trade_reason: null, review_horizon_min: 30,
    expires_at: "2026-11-02T09:20:00Z", seconds_to_expiry: 1200, expired: false, api_failed: false, ...over,
  });

  it("says what the desk may do right now", () => {
    // 25 Sep is the last good answer, so the claim is "not answered since", not an outage start.
    expect(postureSentence(doctrine({ api_failed: true, bias: "FLAT", source: "PARSE_FALLBACK" }), NOW, "2026-09-25T11:51:24Z")).toEqual({
      headline: "Standing aside.",
      detail: "The AI has not answered since 25 Sep.",
    });
    expect(postureSentence(doctrine({ expires_at: "2026-11-02T08:00:00Z" }), NOW).detail).toBe(
      "The last doctrine expired 1 hour ago without a review.",
    );
    expect(postureSentence(doctrine({ bias: "FLAT", swing_signals_allowed: false, no_trade_reason: "event risk into CPI" }), NOW)).toEqual({
      headline: "Standing aside, by choice.",
      detail: "Event risk into CPI.",
    });
    expect(postureSentence(doctrine({}), NOW).headline).toBe("Trading both ways.");
    expect(postureSentence(doctrine({ swing_signals_allowed: false, enabled_pods: ["S1_FIXFADE"] }), NOW).headline).toBe("Pods only.");
    expect(postureSentence(null, NOW).headline).toBe("No doctrine yet.");
  });

  it("never leaks internal names into a posture sentence", () => {
    const { headline, detail } = postureSentence(doctrine({ api_failed: true, source: "PARSE_FALLBACK" }), NOW, null);
    expect(`${headline} ${detail}`).not.toMatch(/PARSE_FALLBACK|FABLE|api_failed/);
  });

  it("describes sensor freshness", () => {
    expect(sensorSentence("newest candle", 2727, "2026-10-30T10:45:27Z", NOW)).toBe(
      "Newest candle was 45 min old at the last heartbeat, 2 days ago.",
    );
  });
});

// --------------------------------------------------------------------------
describe("sparkline bucketing", () => {
  const end = Date.parse("2026-11-02T09:00:00Z");

  it("puts rows into 24 hourly buckets, oldest first, and counts errors", () => {
    const rows = [
      { ts: "2026-11-02T08:59:59Z", level: "ERROR" },  // last bucket
      { ts: "2026-11-02T08:00:00Z", level: "INFO" },   // last bucket (start inclusive)
      { ts: "2026-11-01T09:00:00Z", level: "INFO" },   // first bucket (window start)
      { ts: "2026-11-01T08:59:59Z", level: "INFO" },   // before the window
      { ts: "2026-11-02T09:00:00Z", level: "INFO" },   // at the end: excluded
      { ts: "not a time", level: "INFO" },
    ];
    const buckets = bucketHourly(rows, end);
    expect(buckets).toHaveLength(24);
    expect(buckets[23]).toEqual({ count: 2, errors: 1 });
    expect(buckets[0]).toEqual({ count: 1, errors: 0 });
    expect(sparkTotal(buckets)).toBe(3);
  });
});

// --------------------------------------------------------------------------
describe("event sentences", () => {
  const ev = (over: Partial<ObsEvent>): ObsEvent => ({
    id: 1, ts: "2026-10-30T10:00:00Z", ring: 2, agent: "doctrine", event_type: "doctrine_fallback",
    severity: "error", correlation_id: null, trade_id: null, summary: "Doctrine FLAT ... from PARSE_FALLBACK", payload: {}, ...over,
  });

  it("speaks plainly and keeps internal names out", () => {
    expect(eventSentence(ev({ payload: { api_failed: true, source: "PARSE_FALLBACK" } }))).toBe("Stood aside: the AI did not answer.");
    expect(eventSentence(ev({ agent: "validator", event_type: "validator_wait", summary: "RULE0 ENTRY_DRIFT: WAIT — ENTRY_DRIFT" }))).toBe(
      "Held a trade: the entry was too far from the live price.",
    );
    expect(eventSentence(ev({
      agent: "analysis", event_type: "validator_wait", summary: "DOCTRINE GATE: WAIT — swing_signals_allowed False",
      payload: { details: { reason: "swing_signals_allowed False" } },
    }))).toBe("Held back by the doctrine: swing trading is not allowed.");
    expect(eventSentence(ev({ agent: "supervisor", event_type: "heartbeat", payload: { alive: 10, dead: 0 } }))).toBe(
      "All 10 agents running.",
    );
    expect(eventSentence(ev({ agent: "supervisor", event_type: "heartbeat", payload: { alive: 9, dead: 1 } }))).toBe(
      "9 agents running, 1 stopped.",
    );
    expect(eventSentence(ev({ agent: "stage", event_type: "stage_boot", payload: { env_stage: "PAPER", effective_stage: "PAPER" } }))).toBe(
      "The desk started in Paper.",
    );
    expect(eventSentence(ev({ agent: "Basis", event_type: "log_error", summary: "basis: empty frame for XAUUSD=X" }))).toBe(
      "empty frame for XAUUSD=X",
    );
    expect(cleanLogMessage("call_claude: API call failed")).toBe("API call failed");
  });
});

// --------------------------------------------------------------------------
describe("critique fixes: plain words everywhere", () => {
  const ev = (over: Partial<ObsEvent>): ObsEvent => ({
    id: 1, ts: "2026-08-07T12:01:00Z", ring: 0, agent: "kernel", event_type: "kernel_deny",
    severity: "error", correlation_id: null, trade_id: null, summary: "Kernel DENY (KILL_SWITCH): kill file present at /private/var/x/KILL", payload: {}, ...over,
  });

  it("turns kernel breakers into plain clauses and never prints the raw reason", () => {
    const deny = eventSentence(ev({ payload: { action: "DENY", breaker: "KILL_SWITCH", reason: "kill file present at /private/var/x/KILL" } }));
    expect(deny).toBe("Refused an order: the kill switch was on.");
    expect(deny).not.toMatch(/private|KILL_SWITCH/);
    expect(eventSentence(ev({ event_type: "kernel_allow", payload: { action: "ALLOW", breaker: "NONE", context: { direction: "LONG", lots: 0.05 } } }))).toBe(
      "Allowed a long of 0.05 lots.",
    );
    expect(eventSentence(ev({ event_type: "kernel_pass", payload: { action: "PASS", breaker: "COST_GATE" } }))).toBe(
      "Passed a check: the expected edge covered the trading costs.",
    );
    expect(eventSentence(ev({ event_type: "kernel_deny", payload: { action: "DENY", breaker: "SOMETHING_NEW" } }))).toBe(
      "Refused an order: a risk rule applied.",
    );
  });

  it("names pods in words", () => {
    expect(podWords(["S1_FIXFADE"])).toBe("London-fix fade");
    expect(podWords(["S1_FIXFADE", "S2_VWAPSNAP", "S3_BASIS"])).toBe("London-fix fade, VWAP snap-back and Basis");
    expect(podWords(["S9_UNKNOWN"])).toBe("an unnamed pod");
  });

  it("says fills and closes by their bar times, without signal ids", () => {
    const filled = eventSentence(ev({ agent: "paper_engine", ring: 1, event_type: "signal_filled", payload: { row_id: 5314, bar_time: "2026-09-21T03:00:00Z" } }));
    expect(filled).toBe("Filled a trade on the 21 Sep, 03:00 bar.");
    const closed = eventSentence(ev({ agent: "paper_engine", ring: 1, event_type: "signal_closed", payload: { row_id: 5314, to: "STOPPED", outcome_r: -1, close_bar_time: "2026-09-21T07:00:00Z" } }));
    expect(closed).toBe("A trade stopped out on the 21 Sep, 07:00 bar, \u22121.00R.");
    expect(`${filled} ${closed}`).not.toMatch(/5314/);
  });

  it("says what the desk may do", () => {
    const base: Doctrine = {
      id: 1, ts: "2026-11-02T08:50:00Z", bias: "BOTH", conviction: 6, risk_multiplier: 0.5, enabled_pods: [],
      swing_signals_allowed: true, source: "FABLE", no_trade_reason: null, review_horizon_min: 30,
      expires_at: "2026-11-02T09:20:00Z", seconds_to_expiry: 1200, expired: false, api_failed: false,
    };
    expect(permissionSentence(base, NOW)).toBe("The analyst may open long or short swing trades, and no pod is enabled.");
    expect(permissionSentence({ ...base, swing_signals_allowed: false, enabled_pods: ["S1_FIXFADE"] }, NOW)).toBe(
      "The analyst may not open swing trades, and London-fix fade may trade.",
    );
    expect(permissionSentence({ ...base, api_failed: true, bias: "FLAT" }, NOW)).toBe("It may not open any trade until a new doctrine is issued.");
    expect(permissionSentence({ ...base, expires_at: "2026-11-02T08:00:00Z" }, NOW)).toBe("It may not open any trade until a new doctrine is issued.");
    expect(permissionSentence(null, NOW)).toBe("Nothing may trade until a doctrine is issued.");
  });

  it("lower-cases operator commands", () => {
    expect(eventSentence(ev({ agent: "commands", event_type: "command", payload: { command: "CONFIRM", outcome: "REFUSED" } }))).toBe(
      "Operator sent confirm: refused.",
    );
  });
});

// --------------------------------------------------------------------------
describe("the flow and severity cues", () => {
  it("moves along the inbound connector, else the outbound one, else nowhere", () => {
    expect(flowEdge("Analyst")).toEqual(["Price feed", "Analyst"]);
    expect(flowEdge("Price feed")).toEqual(["Price feed", "Doctrine"]);
    expect(flowEdge("validator")).toEqual(["Price feed", "Analyst"]); // runs inside the analyst's cycle
    expect(flowEdge("router")).toBeNull(); // Task A: retired paths belong to the Supervisor, which has no card
    expect(flowEdge("kernel")).toBeNull();
    expect(flowEdge("Telegram")).toBeNull();
  });

  it("marks errors and warnings by more than hue", () => {
    expect(severityBorder("error")).toBe("4px solid var(--loss)");
    expect(severityBorder("warn")).toBe("3px dashed var(--caution)");
    expect(severityWords("warn")).toBe("Warning.");
    expect(severityWords("info")).toBeNull();
  });
});

// --------------------------------------------------------------------------
describe("review fixes: states said as they are", () => {
  const base: Doctrine = {
    id: 1, ts: "2026-11-02T08:50:00Z", bias: "BOTH", conviction: 6, risk_multiplier: 0, enabled_pods: [],
    swing_signals_allowed: true, source: "FABLE", no_trade_reason: null, review_horizon_min: 30,
    expires_at: "2026-11-02T09:20:00Z", seconds_to_expiry: 1200, expired: false, api_failed: false,
  };

  it("stands aside at zero risk, as the analysis gate and the permission line do", () => {
    expect(postureSentence(base, NOW)).toEqual({ headline: "Standing aside.", detail: "The doctrine allows zero risk, so nothing may open." });
    expect(permissionSentence(base, NOW)).toBe("It may not open any trade until a new doctrine is issued.");
    expect(postureSentence({ ...base, risk_multiplier: 0.5 }, NOW).headline).toBe("Trading both ways.");
  });

  it("never calls a refused, unsent or waiting trade open", () => {
    expect(routerResultWords("FAILED", null)).toBe("Never filled");
    expect(routerResultWords("RESERVED", null)).toBe("Not sent");
    expect(routerResultWords("TRAILING", null)).toBe("Open");
    expect(routerResultWords("CLOSED", -3.5)).toBe("-3.50 dollars");
    expect(routerResultWords("CLOSED", null)).toBe("No result recorded");
    expect(routerStateWords("BE")).toBe("Stop at break-even");
    expect(swingPendingWords("PENDING")).toBe("Waiting");
    expect(swingPendingWords("STOPPED")).toBe("No result recorded");
  });
});

