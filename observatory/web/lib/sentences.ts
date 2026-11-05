// Plain sentences for the operator. Internal names (PARSE_FALLBACK, RULE0,
// order ids) never appear here; screens keep them for an expandable
// "Details" line. Every function is pure and unit-tested.

import { ago, durationWords, fmtDay, fmtDayTime, formatPrice, parseMs } from "./format";
import { displayAgent } from "./rings";
import type { AgentRow, Doctrine, ObsEvent } from "./types";

// --------------------------------------------------------------------------
// the desk's posture
// --------------------------------------------------------------------------

const BIAS_WORDS: Record<string, string> = {
  FLAT: "stand aside",
  BOTH: "both ways",
  LONG_ONLY: "longs only",
  SHORT_ONLY: "shorts only",
};

export function biasWords(bias: string | null | undefined): string {
  return (bias && BIAS_WORDS[bias]) || "unknown";
}

// Pod ids (config.POD_NAMES) in words. The raw id stays in Details.
export const POD_WORDS: Record<string, string> = {
  S1_FIXFADE: "London-fix fade",
  S2_VWAPSNAP: "VWAP snap-back",
  S3_BASIS: "Basis",
  S4_NEWSBURST: "News burst",
};

export function podWords(pods: string[]): string {
  const names = pods.map((p) => POD_WORDS[p] ?? "an unnamed pod");
  if (names.length <= 1) return names.join("");
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

function riskText(multiplier: number | null | undefined): string {
  return multiplier === null || multiplier === undefined ? "unknown" : `${multiplier.toFixed(2).replace(/\.?0+$/, "")}×`;
}

function sentenceCase(text: string): string {
  const trimmed = text.trim().replace(/\.$/, "");
  return trimmed ? trimmed[0].toUpperCase() + trimmed.slice(1) : trimmed;
}

/**
 * What the desk may do right now, as one or two sentences: the headline (bold)
 * and an explanation. `lastAiCallAt` is heartbeat.model_ok_at when known.
 */
export function postureSentence(
  doctrine: Doctrine | null | undefined,
  nowMs: number,
  lastAiCallAt?: string | null,
): { headline: string; detail: string } {
  if (!doctrine) return { headline: "No doctrine yet.", detail: "The strategist has not issued a posture on this database." };
  if (doctrine.api_failed) {
    // model_ok_at is the last SUCCESSFUL answer: no answer has come since, which
    // is all the data supports (not when the outage started).
    const lastOk = parseMs(lastAiCallAt);
    const issued = parseMs(doctrine.ts);
    return {
      headline: "Standing aside.",
      detail:
        lastOk !== null && (issued === null || lastOk <= issued)
          ? `The AI has not answered since ${fmtDay(lastAiCallAt)}.`
          : "The AI did not answer at the last review.",
    };
  }
  const expiresMs = parseMs(doctrine.expires_at);
  if (expiresMs !== null && nowMs > expiresMs) {
    return {
      headline: "Standing aside.",
      detail: `The last doctrine expired ${ago(doctrine.expires_at, nowMs) ?? "a while ago"} without a review.`,
    };
  }
  if (doctrine.bias === "FLAT") {
    return {
      headline: "Standing aside, by choice.",
      detail: doctrine.no_trade_reason ? `${sentenceCase(doctrine.no_trade_reason)}.` : "The strategist chose to stay flat.",
    };
  }
  if (!(doctrine.risk_multiplier && doctrine.risk_multiplier > 0)) {
    // The analysis gate blocks every trade at zero (or no) risk, whatever the
    // bias says; permissionSentence says the same.
    return {
      headline: "Standing aside.",
      detail:
        doctrine.risk_multiplier === 0
          ? "The doctrine allows zero risk, so nothing may open."
          : "The doctrine sets no risk, so nothing may open.",
    };
  }
  const pods = doctrine.enabled_pods.length ? podWords(doctrine.enabled_pods) : null;
  if (!doctrine.swing_signals_allowed) {
    return pods
      ? { headline: "Pods only.", detail: `${pods} may trade at ${riskText(doctrine.risk_multiplier)} risk. The analyst may not.` }
      : { headline: "Watching, not trading.", detail: "Neither the analyst nor any pod may open a position." };
  }
  const direction = biasWords(doctrine.bias);
  const headline =
    doctrine.bias === "BOTH" ? "Trading both ways." : doctrine.bias === "LONG_ONLY" ? "Looking for longs only." : "Looking for shorts only.";
  return {
    headline,
    detail: `At ${riskText(doctrine.risk_multiplier)} risk, conviction ${doctrine.conviction ?? "unknown"} of 10${pods ? `; pods ${pods} enabled` : ""}. Bias: ${direction}.`,
  };
}

// --------------------------------------------------------------------------
// an agent's status
// --------------------------------------------------------------------------

export type CardStatus = AgentRow["status"] | "no log" | "unlogged";

export const STATUS_LABEL: Record<CardStatus, string> = {
  active: "Active",
  quiet: "Quiet",
  failing: "Failing",
  "never seen": "Never seen",
  "no log": "No log yet",
  unlogged: "No log entries",
};

const ERRORS = ["ERROR", "CRITICAL"];

/** The status line under an agent's name. */
export function statusSentence(row: AgentRow | null | undefined, logMissing: boolean, nowMs: number): string {
  if (logMissing) return "No log yet. The action log is not deployed on this database.";
  if (!row || row.status === "never seen") return "Nothing logged in the last 7 days. The log keeps 7 days.";
  if (row.status === "failing") {
    const errors = ERRORS.reduce((sum, level) => sum + (row.counts_1h[level] ?? 0), 0);
    return `Failing. ${errors} error${errors === 1 ? "" : "s"} in the last hour.`;
  }
  if (row.status === "active") {
    return `Active. ${row.n_1h} action${row.n_1h === 1 ? "" : "s"} in the last hour.`;
  }
  const since = ago(row.last_ts, nowMs);
  return since ? `Quiet. Last action ${since}.` : "Quiet.";
}

/**
 * A card's status and sentence. When the log has nothing for an agent but the
 * audit tables or the heartbeat do, it is "no log entries", not "never seen":
 * the card shows an action, so it was seen.
 */
export function cardStatus(
  row: AgentRow | null | undefined,
  logMissing: boolean,
  nowMs: number,
  shownFrom: "log" | "audit" | "heartbeat" | "none",
): { status: CardStatus; sentence: string } {
  if (logMissing) return { status: "no log", sentence: statusSentence(row, true, nowMs) };
  const neverLogged = !row || row.status === "never seen";
  if (neverLogged && shownFrom === "audit") {
    return { status: "unlogged", sentence: "Nothing in the action log in the last 7 days. The audit tables recorded the action shown." };
  }
  if (neverLogged && shownFrom === "heartbeat") {
    return { status: "unlogged", sentence: "Nothing in the action log in the last 7 days. The heartbeat measured the freshness shown." };
  }
  return { status: row?.status ?? "never seen", sentence: statusSentence(row, false, nowMs) };
}

// --------------------------------------------------------------------------
// events: one plain sentence each
// --------------------------------------------------------------------------

const RULE_WORDS: Record<string, string> = {
  RULE0: "the entry was too far from the live price",
  RULE1: "it fell inside a news or London-fix blackout",
  RULE2: "momentum was stretched (RSI)",
  RULE3: "it ran against the higher-timeframe trend",
  RULE4: "the regime was too volatile",
  RULE5: "it ran against the macro regime",
  RULE6: "the reward was too small for the risk",
  RULE7: "confidence was too low",
};

// Kernel breakers (risk/kernel.py) in plain words. The raw reason, with its
// numbers, stays in Details.
const BREAKER_WORDS: Record<string, string> = {
  COST_GATE: "the expected edge did not cover the trading costs",
  DAILY_LOSS: "the daily loss limit was reached",
  EQUITY_UNKNOWN: "the account balance could not be read",
  HALTED: "trading was already halted",
  KILL_SWITCH: "the kill switch was on",
  LOT_CAP: "the order was larger than the per-order cap",
  MAX_DRAWDOWN: "the account fell too far below its peak",
  MAX_POSITIONS: "the maximum number of positions was already open",
  POSITIONS_UNKNOWN: "an open position could not be read",
  RECONCILIATION: "the books did not match the broker",
  SPREAD_CEILING: "the spread was too wide",
  SPREAD_UNKNOWN: "the spread was unknown",
  STALE_DATA: "the last price was too old",
  STOP_GEOMETRY: "the stop was on the wrong side of the entry",
  TOTAL_LOTS: "the whole book would have been too large",
};
const BREAKER_PASS: Record<string, string> = {
  COST_GATE: "the expected edge covered the trading costs",
};

const GATE_WORDS: [RegExp, string][] = [
  [/^bias FLAT/, "the doctrine says stand aside"],
  [/^swing_signals_allowed False/, "swing trading is not allowed"],
  [/^risk_multiplier <= 0/, "the doctrine allows zero risk"],
  [/^doctrine unreadable/, "the doctrine could not be read"],
  [/^direction (\w+) against bias (\w+)/, "the idea ran against the doctrine's direction"],
];

const CLOSE_WORDS: Record<string, string> = { STOPPED: "stopped out", BE: "closed at break-even", TP2: "took profit" };

const COMMAND_OUTCOME: Record<string, string> = {
  OK: "done",
  CONFIRM_SENT: "asked for confirmation",
  CONFIRMED: "confirmed",
  REFUSED: "refused",
  EXPIRED: "expired",
  UNKNOWN: "not recognised",
};

function num(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function str(value: unknown): string | null {
  return typeof value === "string" && value ? value : null;
}

function lower(direction: unknown): string {
  return typeof direction === "string" ? direction.toLowerCase() : "position";
}

/** Strip a leading "function_name: " from an agent's own log message. */
export function cleanLogMessage(message: string): string {
  return message.replace(/^[a-z_][a-z0-9_.]*: /, "").trim();
}

/**
 * One plain sentence for an event. The projector's own summary (with its
 * internal names) is what screens show under Details.
 */
export function eventSentence(e: ObsEvent): string {
  const p = e.payload ?? {};
  const type = e.event_type;

  if (type.startsWith("log_")) return cleanLogMessage(e.summary);

  if (type.startsWith("validator_")) {
    // The projector writes "RULE0 ENTRY_DRIFT: ..." and "DOCTRINE GATE: ...".
    const rule = (/^(RULE\d+|DOCTRINE[ _]GATE)/.exec(e.summary)?.[1] ?? "").replace(" ", "_");
    const result = type.slice("validator_".length).toUpperCase();
    if (rule === "DOCTRINE_GATE" || e.agent === "analysis") {
      const reason = str((p.details as Record<string, unknown> | undefined)?.reason) ?? "";
      const words = GATE_WORDS.find(([re]) => re.test(reason))?.[1] ?? "the doctrine does not allow it";
      return `Held back by the doctrine: ${words}.`;
    }
    const words = RULE_WORDS[rule] ?? "a pre-trade check";
    if (result === "WAIT") return `Held a trade: ${words}.`;
    if (result === "WARN") return `Flagged a trade: ${words}.`;
    if (result === "SKIPPED_NO_DATA") return `Skipped a check for lack of data (${words.replace(/^it /, "")}).`;
    return "Passed a pre-trade check.";
  }

  if (type === "doctrine_issued" || type === "doctrine_fallback") {
    if (p.api_failed) return "Stood aside: the AI did not answer.";
    if (p.source === "EXPIRY_FALLBACK") return "Stood aside: the previous doctrine expired unreviewed.";
    if (p.source === "PARSE_FALLBACK") return "Stood aside: the AI's answer could not be read.";
    const swing = p.swing_signals_allowed ? "swing allowed" : "no swing trades";
    return `Set the posture to ${biasWords(str(p.bias))}, conviction ${num(p.conviction) ?? "unknown"} of 10, ${riskText(num(p.risk_multiplier))} risk, ${swing}.`;
  }

  if (type === "signal_persisted") {
    return `Proposed a ${lower(p.direction)} at ${formatPrice(num(p.entry))}, stop ${formatPrice(num(p.stop))}, grade ${str(p.grade) ?? "unknown"}.`;
  }
  if (type === "signal_filled") {
    return p.bar_time ? `Filled a trade on the ${fmtDayTime(str(p.bar_time))} bar.` : "Filled a trade.";
  }
  if (type === "signal_closed") {
    const r = num(p.outcome_r);
    const result = r === null ? "" : `, ${r > 0 ? "+" : r < 0 ? "−" : ""}${Math.abs(r).toFixed(2)}R`;
    const bar = p.close_bar_time ? ` on the ${fmtDayTime(str(p.close_bar_time))} bar` : "";
    return `A trade ${CLOSE_WORDS[str(p.to) ?? ""] ?? "closed"}${bar}${result}.`;
  }
  if (type === "signal_expired") return "A signal expired without filling.";

  if (type.startsWith("kernel_")) {
    const action = str(p.action) ?? type.slice("kernel_".length).toUpperCase();
    const breaker = str(p.breaker) ?? "";
    const context = (p.context ?? {}) as Record<string, unknown>;
    if (action === "ALLOW") {
      const lots = num(context.lots);
      return `Allowed ${typeof context.direction === "string" ? `a ${context.direction.toLowerCase()}` : "an order"}${lots === null ? "" : ` of ${lots} lots`}.`;
    }
    const clause = (action === "PASS" ? BREAKER_PASS[breaker] : BREAKER_WORDS[breaker]) ?? "a risk rule applied";
    const verb: Record<string, string> = {
      DENY: "Refused an order",
      CLAMP: "Reduced an order",
      HALT: "Halted trading",
      FLATTEN: "Closed every position",
      DEMOTE: "Demoted the stage",
      PASS: "Passed a check",
    };
    return `${verb[action] ?? "Acted"}: ${clause}.`;
  }

  if (type.startsWith("position_")) {
    return `Router position ${String(p.state ?? "").toLowerCase() || "recorded"}: ${lower(p.direction)} ${num(p.lots) ?? ""} lots${p.pod ? ` for ${podWords([String(p.pod)])}` : ""}.`;
  }
  if (type.startsWith("fill_")) {
    return `Order ${String(p.status ?? "").toLowerCase() || "recorded"}: ${lower(p.direction)} ${num(p.lots) ?? ""} lots at ${formatPrice(num(p.fill_px))}.`;
  }

  if (type === "stage_boot") {
    const env = str(p.env_stage);
    const effective = str(p.effective_stage);
    return env && effective && env !== effective
      ? `The desk started: configured for ${sentenceCase(env.toLowerCase())}, running as ${sentenceCase(effective.toLowerCase())}.`
      : `The desk started in ${sentenceCase((effective ?? env ?? "unknown").toLowerCase())}.`;
  }
  if (type === "stage_demotion_written") return `Demoted to ${sentenceCase(String(p.effective_stage ?? "a lower stage").toLowerCase())}.`;

  if (type === "command") {
    const command = (str(p.command) ?? "a command").toLowerCase();
    return `Operator sent ${command}: ${COMMAND_OUTCOME[str(p.outcome) ?? ""] ?? "recorded"}.`;
  }

  if (type === "heartbeat") {
    const dead = num(p.dead) ?? 0;
    const alive = num(p.alive);
    if (dead === 0) return alive === null ? "Every agent running." : `All ${alive} agents running.`;
    return `${alive ?? "Some"} agents running, ${dead} stopped.`;
  }

  return cleanLogMessage(e.summary);
}

/** "Stood aside: the AI did not answer, 3 days ago." for card last-action lines. */
export function lastActionLine(sentence: string, ts: string | null | undefined, nowMs: number): string {
  const when = ago(ts, nowMs);
  const base = sentence.replace(/\.$/, "");
  return when ? `${base}, ${when}.` : `${base}.`;
}

/** Freshness of a sensor, from the heartbeat: "Newest candle 45 min old, 3 days ago." */
export function sensorSentence(noun: string, ageAtHeartbeatS: number | null, heartbeatTs: string | null, nowMs: number): string {
  if (ageAtHeartbeatS === null) return `The heartbeat could not measure the ${noun}.`;
  const subject = noun[0].toUpperCase() + noun.slice(1);
  const when = ago(heartbeatTs, nowMs);
  return `${subject} was ${durationWords(ageAtHeartbeatS)} old at the last heartbeat${when ? `, ${when}` : ""}.`;
}

export { displayAgent };

/** What the desk may do right now, as permissions: the hero's own sentence. */
// --------------------------------------------------------------------------
// trade states in words
// --------------------------------------------------------------------------

const ROUTER_STATE_WORDS: Record<string, string> = {
  RESERVED: "Not sent",
  OPEN: "Open",
  PARTIAL: "Partly closed",
  BE: "Stop at break-even",
  TRAILING: "Trailing stop",
  CLOSED: "Closed",
  FAILED: "Refused, never filled",
};

/** A router position's state, in words. The raw state belongs in a title or Details. */
export function routerStateWords(state: string | null | undefined): string {
  return (state && ROUTER_STATE_WORDS[state]) || "State not recorded";
}

/** The Result cell of a router row: dollars only for a real close. */
export function routerResultWords(state: string | null | undefined, pnlUsd: number | null): string {
  if (state === "CLOSED") return pnlUsd === null ? "No result recorded" : `${pnlUsd.toFixed(2)} dollars`;
  if (state === "FAILED") return "Never filled";
  if (state === "RESERVED") return "Not sent";
  if (state === "OPEN" || state === "PARTIAL" || state === "BE" || state === "TRAILING") return "Open";
  return "No result recorded";
}

/** The Result cell of a swing row when it has no R: say which state it is in. */
export function swingPendingWords(status: string): string {
  if (status === "EXPIRED") return "Not filled";
  if (status === "PENDING") return "Waiting";
  if (status === "OPEN") return "Open";
  return "No result recorded";
}

export function permissionSentence(doctrine: Doctrine | null | undefined, nowMs: number): string {
  if (!doctrine) return "Nothing may trade until a doctrine is issued.";
  const expiresMs = parseMs(doctrine.expires_at);
  const expired = expiresMs !== null && nowMs > expiresMs;
  const pods = doctrine.enabled_pods.length ? podWords(doctrine.enabled_pods) : null;
  if (expired || doctrine.api_failed || doctrine.bias === "FLAT" || !(doctrine.risk_multiplier && doctrine.risk_multiplier > 0)) {
    return "It may not open any trade until a new doctrine is issued.";
  }
  const swing = doctrine.swing_signals_allowed
    ? `The analyst may open ${doctrine.bias === "LONG_ONLY" ? "long" : doctrine.bias === "SHORT_ONLY" ? "short" : "long or short"} swing trades`
    : "The analyst may not open swing trades";
  return pods ? `${swing}, and ${pods} may trade.` : `${swing}, and no pod is enabled.`;
}
