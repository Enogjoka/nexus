// Formatting for people: dates in UTC as "25 Sep" or "30 Oct, 10:00",
// relative times in words, prices with thousands separators. No function here
// reads a clock; callers pass `nowMs`.

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const pad = (n: number) => String(n).padStart(2, "0");

export function parseMs(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const ms = Date.parse(iso);
  return Number.isFinite(ms) ? ms : null;
}

/** "25 Sep" (UTC). */
export function fmtDay(iso: string | null | undefined): string {
  const ms = parseMs(iso);
  if (ms === null) return "unknown";
  const d = new Date(ms);
  return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]}`;
}

/** "30 Oct, 10:00" (UTC). */
export function fmtDayTime(iso: string | null | undefined): string {
  const ms = parseMs(iso);
  if (ms === null) return "unknown";
  const d = new Date(ms);
  return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]}, ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
}

/** "10:00" (UTC). */
export function fmtTime(iso: string | null | undefined): string {
  const ms = parseMs(iso);
  if (ms === null) return "--:--";
  const d = new Date(ms);
  return `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
}

/** Full UTC timestamp for tooltips and details. */
export function fmtExact(iso: string | null | undefined): string {
  const ms = parseMs(iso);
  if (ms === null) return "unknown";
  const d = new Date(ms);
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())} UTC`;
}

/** A duration in words: "45 seconds", "12 min", "3 hours", "35 days". */
export function durationWords(totalSeconds: number): string {
  const s = Math.max(0, Math.floor(totalSeconds));
  if (s < 60) return `${s} second${s === 1 ? "" : "s"}`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} min`;
  const h = Math.floor(m / 60);
  if (h < 36) return `${h} hour${h === 1 ? "" : "s"}`;
  const d = Math.floor(h / 24);
  return `${d} day${d === 1 ? "" : "s"}`;
}

/** "just now", "12 min ago", "3 hours ago", "35 days ago"; null when unknown. */
export function ago(iso: string | null | undefined, nowMs: number): string | null {
  const ms = parseMs(iso);
  if (ms === null || !nowMs) return null;
  const s = (nowMs - ms) / 1000;
  if (s < 45) return "just now";
  return `${durationWords(s)} ago`;
}

/** "4,331.20". */
export function formatPrice(p: number | null | undefined, digits = 2): string {
  if (p === null || p === undefined || !Number.isFinite(p)) return "unknown";
  return p.toLocaleString("en-GB", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

const MINUS = "−";

/** "+12.40", "−3.10", with a true minus. */
export function formatSigned(x: number | null | undefined, digits = 2): string {
  if (x === null || x === undefined || !Number.isFinite(x)) return "unknown";
  const rounded = Number(x.toFixed(digits));
  if (rounded === 0) return (0).toFixed(digits);
  return `${rounded > 0 ? "+" : MINUS}${Math.abs(rounded).toLocaleString("en-GB", { minimumFractionDigits: digits, maximumFractionDigits: digits })}`;
}

/** "+1.25R", "−1.00R", "0.00R"; a dash-free "no value" when missing. */
export function formatR(r: number | null | undefined): string {
  if (r === null || r === undefined || !Number.isFinite(r)) return "no result";
  return `${formatSigned(r)}R`;
}

export function rTone(r: number | null | undefined): "profit" | "loss" | "flat" | "none" {
  if (r === null || r === undefined || !Number.isFinite(r)) return "none";
  const rounded = Math.round(r * 100) / 100;
  return rounded > 0 ? "profit" : rounded < 0 ? "loss" : "flat";
}

export function formatPct(x: number | null | undefined, digits = 0): string {
  return x === null || x === undefined || !Number.isFinite(x) ? "unknown" : `${(x * 100).toFixed(digits)}%`;
}
