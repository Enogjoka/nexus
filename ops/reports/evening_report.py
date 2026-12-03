"""
NEXUS evening system report v1 (Task A, P1c).

    /home/nexus/venv/bin/python ops/reports/evening_report.py     # what nexus-evening-report.service runs

Daily at 20:00 Europe/Tirane (weekends too). Every check is GREEN, RED or GREY
(not built yet) with a short reason. One Telegram message to
TELEGRAM_CHAT_IDS through the existing bot, RED lines first; the same content
as JSON in /home/nexus/reports/YYYY-MM-DD.json. Pings HC_PING_REPORT when the
JSON is written and Telegram accepted the message; otherwise HC_PING_REPORT/fail
and exit 1. A RED line is information, not a failure of the job.

Read-only: one read-only database session, files under /proc and the backup
directory, the Observatory's unauthenticated health endpoint and `git log` in
the checkout. It never imports backend.py (that would write a BOOT row) and
never prints a secret: for the desk ping it says only whether the key is set.
"""
import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

# Started by path: repository root on sys.path, .env loaded as preflight does.
if __name__ == "__main__":
    _REPO_ROOT = Path(__file__).resolve().parents[2]
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    from dotenv import load_dotenv

    load_dotenv(_REPO_ROOT / ".env", override=False)

import psycopg2

import config
from ops import healthchecks

logger = logging.getLogger(__name__)

GREEN, RED, GREY = "GREEN", "RED", "GREY"
_ICON = {RED: "🔴", GREEN: "🟢", GREY: "⚪"}
_ORDER = {RED: 0, GREEN: 1, GREY: 2}
_TELEGRAM_LIMIT = 4000
REPO_ROOT = Path(__file__).resolve().parents[2]
DUMP_PREFIX, DUMP_SUFFIX = "nexus_", ".dump"
DOCTRINE_LABELS = (("OK", "FABLE"), ("API_UNAVAILABLE", "API_UNAVAILABLE"),
                   ("TRUNCATED", "TRUNCATED"), ("PARSE_FALLBACK", "PARSE_FALLBACK"))
SENSOR_NAMES = (("Macro (FRED)", "macro_observations"), ("COT", "cot_reports"),
                ("Calendar", "econ_events"), ("News", "news_articles"))


@dataclass
class Check:
    name: str
    status: str
    reason: str
    data: Dict[str, Any] = field(default_factory=dict)


Query = Callable[[str, tuple], List[tuple]]


@dataclass
class Context:
    now: datetime                                   # aware, UTC
    query: Query
    backup_dir: Path = Path(config.BACKUP_DIR)
    sys_root: Path = Path("/")
    repo: Path = REPO_ROOT
    disk_paths: Tuple[str, ...] = ("/", "/home")
    disk_usage: Callable = shutil.disk_usage
    http_get: Optional[Callable[[str, float], Tuple[int, bytes]]] = None
    cpu_count: int = os.cpu_count() or 1
    desk_key_set: bool = bool(config.HC_PING_DESK)

    @property
    def local(self) -> datetime:
        return self.now.astimezone(ZoneInfo(config.REPORT_TIMEZONE))

    @property
    def day_start(self) -> datetime:
        """Local midnight of the report's day, as an aware datetime."""
        local = self.local
        return local.replace(hour=0, minute=0, second=0, microsecond=0)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def fmt_age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 120:
        return f"{seconds} s"
    if seconds < 2 * 3600:
        return f"{seconds // 60} min"
    if seconds < 3 * 86400:
        return f"{seconds / 3600:.0f} h"
    return f"{seconds / 86400:.0f} days"


def fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TB"


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def market_closed(now: datetime) -> bool:
    """Gold's weekend: Friday 17:00 to Sunday 18:00 New York (holidays: core/market_clock.py, P2)."""
    ny = now.astimezone(ZoneInfo(config.REPORT_MARKET_TZ))
    (close_day, close_hour), (open_day, open_hour) = config.REPORT_MARKET_CLOSE, config.REPORT_MARKET_OPEN
    wd = ny.weekday()
    if wd == close_day:
        return ny.hour >= close_hour
    if wd == open_day:
        return ny.hour < open_hour
    return close_day < wd < open_day


def _table_exists(ctx: Context, table: str) -> bool:
    return bool(ctx.query("SELECT to_regclass(%s) IS NOT NULL", (f"public.{table}",))[0][0])


def _newest_heartbeat(ctx: Context) -> Optional[tuple]:
    rows = ctx.query(
        "SELECT ts, alive, registered, dead, sensors FROM ops_heartbeats WHERE ts <= %s ORDER BY ts DESC LIMIT 1",
        (ctx.now,),
    )
    return rows[0] if rows else None


# --------------------------------------------------------------------------
# checks — each returns one Check (or a list) and may raise; run_checks
# turns an exception into a RED line naming the check
# --------------------------------------------------------------------------


def check_agents(ctx: Context) -> Check:
    hb = _newest_heartbeat(ctx)
    if hb is None:
        return Check("Agents", RED, "no supervisor heartbeat recorded")
    ts, alive, registered, dead, _ = hb
    age = (ctx.now - _aware(ts)).total_seconds()
    up = (alive or 0) + (registered or 0)
    data = {"heartbeat_age_s": int(age), "alive": alive, "registered": registered, "dead": dead,
            "expected": config.REPORT_EXPECTED_AGENTS}
    if age > config.REPORT_HEARTBEAT_MAX_AGE_S:
        return Check("Agents", RED, f"newest heartbeat {fmt_age(age)} old (limit "
                     f"{fmt_age(config.REPORT_HEARTBEAT_MAX_AGE_S)}): the backend is down or stuck", data)
    if dead:
        return Check("Agents", RED, f"{dead} agent(s) dead; {up} of {config.REPORT_EXPECTED_AGENTS} running", data)
    if up != config.REPORT_EXPECTED_AGENTS:
        return Check("Agents", RED, f"{up} agents running, expected {config.REPORT_EXPECTED_AGENTS}", data)
    return Check("Agents", GREEN, f"all {up} agents alive or registered (heartbeat {fmt_age(age)} ago)", data)


def check_agent_errors(ctx: Context) -> Check:
    if not _table_exists(ctx, "agent_log"):
        return Check("Agent errors", GREY, "agent_log table not present")
    day_start = ctx.day_start
    week_start = day_start - timedelta(days=7)
    rows = ctx.query(
        "SELECT agent, count(*) FILTER (WHERE ts >= %s), count(*) FILTER (WHERE ts < %s) "
        "FROM agent_log WHERE level IN ('ERROR', 'CRITICAL') AND ts >= %s AND ts <= %s GROUP BY agent",
        (day_start, day_start, week_start, ctx.now),
    )
    per_agent = {agent: {"today": int(today), "avg_7d": round(int(prev) / 7.0, 1)} for agent, today, prev in rows}
    red = [a for a, v in per_agent.items()
           if v["today"] >= config.REPORT_ERRORS_MIN and v["today"] > config.REPORT_ERRORS_FACTOR * v["avg_7d"]]
    total = sum(v["today"] for v in per_agent.values())
    if red:
        parts = ", ".join(f"{a} {per_agent[a]['today']} (7-day avg {per_agent[a]['avg_7d']}/day)" for a in sorted(red))
        return Check("Agent errors", RED, f"above normal today: {parts}", per_agent)
    if total == 0:
        return Check("Agent errors", GREEN, "no ERROR or CRITICAL lines today", per_agent)
    busiest = max(per_agent, key=lambda a: per_agent[a]["today"])
    return Check("Agent errors", GREEN, f"{total} today, none above normal (most: {busiest} "
                 f"{per_agent[busiest]['today']}, 7-day avg {per_agent[busiest]['avg_7d']}/day)", per_agent)


def check_candles(ctx: Context) -> Check:
    rows = ctx.query("SELECT timeframe, max(ts) FROM candles WHERE symbol = %s GROUP BY timeframe",
                     (config.YF_SYMBOL,))
    newest = {tf: _aware(ts) for tf, ts in rows if ts is not None}
    ages = {tf: (ctx.now - newest[tf]).total_seconds() if tf in newest else None
            for tf in config.REPORT_CANDLE_MAX_AGE_H}
    data = {tf: (int(a) if a is not None else None) for tf, a in ages.items()}
    summary = ", ".join(f"{tf} {fmt_age(a) if a is not None else 'none'}" for tf, a in ages.items())
    if market_closed(ctx.now):
        return Check("Candles", GREEN, f"market closed for the weekend; newest: {summary}", data)
    late = [tf for tf, a in ages.items() if a is None or a > config.REPORT_CANDLE_MAX_AGE_H[tf] * 3600]
    if late:
        detail = ", ".join(
            f"{tf} {fmt_age(ages[tf]) + ' old' if ages[tf] is not None else 'missing'} "
            f"(limit {config.REPORT_CANDLE_MAX_AGE_H[tf]:g} h)" for tf in late)
        return Check("Candles", RED, f"stale: {detail}", data)
    return Check("Candles", GREEN, f"fresh: {summary}", data)


def check_sensors(ctx: Context) -> List[Check]:
    hb = _newest_heartbeat(ctx)
    if hb is None or not hb[4]:
        return [Check(name, RED, "no heartbeat with sensor ages recorded") for name, _ in SENSOR_NAMES]
    hb_age = (ctx.now - _aware(hb[0])).total_seconds()
    sensors = hb[4] if isinstance(hb[4], dict) else json.loads(hb[4])
    out = []
    for name, key in SENSOR_NAMES:
        limit_h = config.REPORT_SENSOR_MAX_AGE_H[key]
        age = sensors.get(key)
        if age is None:
            out.append(Check(name, RED, "no successful poll recorded", {"age_s": None}))
            continue
        age = float(age) + hb_age
        status = RED if age > limit_h * 3600 else GREEN
        out.append(Check(name, status, f"last successful poll {fmt_age(age)} ago (limit {limit_h:g} h)",
                         {"age_s": int(age)}))
    return out


def check_doctrine(ctx: Context) -> Check:
    rows = ctx.query("SELECT source, count(*) FROM doctrines WHERE ts >= %s AND ts <= %s GROUP BY source",
                     (ctx.day_start, ctx.now))
    by_source = {source: int(n) for source, n in rows}
    counts = {label: by_source.get(source, 0) for label, source in DOCTRINE_LABELS}
    other = {s: n for s, n in by_source.items() if s not in dict(DOCTRINE_LABELS).values()}
    counts.update(other)
    summary = ", ".join(f"{label} {n}" for label, n in counts.items())
    total = sum(counts.values())
    failures = counts["API_UNAVAILABLE"] + counts["TRUNCATED"] + counts["PARSE_FALLBACK"]
    if total == 0:
        if market_closed(ctx.now):
            return Check("Doctrine", GREEN, "no decisions today (market closed)", counts)
        return Check("Doctrine", RED, "no doctrine decision today", counts)
    if counts["OK"] == 0 and failures:
        return Check("Doctrine", RED, f"no OK decision today: {summary}", counts)
    return Check("Doctrine", GREEN, summary, counts)


def check_spend(ctx: Context) -> Check:
    """
    GREY by design: the doctrine's budget guard keeps its spend in memory only
    (the durable ledger, plan A4, is not built). What IS recorded is the
    process counter in ops_heartbeats.budget_today_usd (learning-loop prose
    only), shown for what it is.
    """
    utc_day = ctx.now.replace(hour=0, minute=0, second=0, microsecond=0)
    month = utc_day.replace(day=1)
    rows = ctx.query(
        "SELECT date_trunc('day', ts AT TIME ZONE 'UTC') AS d, max(budget_today_usd) FROM ops_heartbeats "
        "WHERE ts >= %s AND ts <= %s GROUP BY d",
        (month, ctx.now),
    )
    daily = {d.date() if hasattr(d, "date") else d: float(v or 0) for d, v in rows}
    today = daily.get(utc_day.date(), 0.0)
    mtd = sum(daily.values())
    return Check("Model spend", GREY,
                 f"not recorded durably yet (doctrine spend is in memory only); recorded process spend "
                 f"today ${today:.2f}, month to date ${mtd:.2f}",
                 {"today_usd": round(today, 4), "month_to_date_usd": round(mtd, 4)})


def check_db_size(ctx: Context) -> Check:
    size = int(ctx.query("SELECT pg_database_size(current_database())", ())[0][0])
    return Check("Database size", GREEN, fmt_bytes(size), {"bytes": size})


def _newest_dump(directory: Path) -> Optional[Path]:
    names = sorted((p.name for p in directory.iterdir()
                    if p.is_file() and p.name.startswith(DUMP_PREFIX) and p.name.endswith(DUMP_SUFFIX)),
                   reverse=True)
    return directory / names[0] if names else None


def check_backup(ctx: Context) -> Check:
    if not ctx.backup_dir.is_dir():
        return Check("Backup", RED, f"{ctx.backup_dir} does not exist")
    dump = _newest_dump(ctx.backup_dir)
    if dump is None:
        return Check("Backup", RED, "no dump yet")
    age = ctx.now.timestamp() - dump.stat().st_mtime
    data = {"file": dump.name, "age_s": int(age), "bytes": dump.stat().st_size}
    if age > config.REPORT_BACKUP_MAX_AGE_H * 3600:
        return Check("Backup", RED, f"newest dump {dump.name} is {fmt_age(age)} old "
                     f"(limit {config.REPORT_BACKUP_MAX_AGE_H:g} h)", data)
    return Check("Backup", GREEN, f"{dump.name}, {fmt_age(age)} old, {fmt_bytes(data['bytes'])}", data)


def check_restore(ctx: Context) -> Check:
    path = ctx.backup_dir / config.RESTORE_TEST_RESULT_FILE
    if not path.is_file():
        return Check("Restore test", GREY, "no restore test has run yet")
    line = path.read_text().strip().splitlines()[0] if path.read_text().strip() else ""
    parts = line.split()
    if len(parts) < 2:
        return Check("Restore test", RED, "LAST_RESTORE_TEST is unreadable")
    stamp, result = parts[0], parts[1]
    try:
        age = (ctx.now - _aware(datetime.fromisoformat(stamp))).total_seconds()
    except ValueError:
        return Check("Restore test", RED, "LAST_RESTORE_TEST has no valid date")
    data = {"result": result, "age_s": int(age)}
    if result != "PASS":
        reason = line.split("reason:", 1)[1].strip() if "reason:" in line else "see LAST_RESTORE_TEST"
        return Check("Restore test", RED, f"FAIL {fmt_age(age)} ago: {reason}"[:200], data)
    if age > config.REPORT_RESTORE_MAX_AGE_DAYS * 86400:
        return Check("Restore test", RED, f"last PASS {fmt_age(age)} ago (limit "
                     f"{config.REPORT_RESTORE_MAX_AGE_DAYS} days)", data)
    return Check("Restore test", GREEN, f"PASS {fmt_age(age)} ago", data)


def _meminfo(ctx: Context) -> Dict[str, int]:
    values = {}
    for line in (ctx.sys_root / "proc/meminfo").read_text().splitlines():
        key, _, rest = line.partition(":")
        if rest.split():
            values[key.strip()] = int(rest.split()[0])  # kB
    return values


def check_disk(ctx: Context) -> Check:
    seen, parts, data, worst = set(), [], {}, 0.0
    for path in ctx.disk_paths:
        usage = ctx.disk_usage(path)
        key = (usage.total, usage.used)
        if key in seen:
            continue
        seen.add(key)
        pct = 100.0 * usage.used / usage.total if usage.total else 0.0
        worst = max(worst, pct)
        data[path] = {"used_pct": round(pct, 1), "free_bytes": usage.free}
        parts.append(f"{path} {pct:.0f}% used ({fmt_bytes(usage.free)} free)")
    status = RED if worst >= config.REPORT_DISK_RED_PCT else GREEN
    return Check("Disk", status, ", ".join(parts), data)


def check_memory(ctx: Context) -> List[Check]:
    mem = _meminfo(ctx)
    total, avail = mem.get("MemTotal", 0), mem.get("MemAvailable", 0)
    avail_pct = 100.0 * avail / total if total else 0.0
    memory = Check("Memory", RED if avail_pct < config.REPORT_MEM_AVAILABLE_RED_PCT else GREEN,
                   f"{avail_pct:.0f}% available ({avail // 1024} of {total // 1024} MB)",
                   {"available_pct": round(avail_pct, 1)})
    swap_total, swap_free = mem.get("SwapTotal", 0), mem.get("SwapFree", 0)
    if swap_total == 0:
        swap = Check("Swap", GREEN, "no swap configured", {"used_pct": None})
    else:
        used_pct = 100.0 * (swap_total - swap_free) / swap_total
        swap = Check("Swap", RED if used_pct >= config.REPORT_SWAP_RED_PCT else GREEN,
                     f"{used_pct:.0f}% used of {swap_total // 1024} MB", {"used_pct": round(used_pct, 1)})
    return [memory, swap]


def check_load(ctx: Context) -> Check:
    load1, load5, load15 = (float(x) for x in (ctx.sys_root / "proc/loadavg").read_text().split()[:3])
    limit = config.REPORT_LOAD_RED_PER_CPU * ctx.cpu_count
    status = RED if load5 > limit else GREEN
    return Check("Load", status, f"{load1:.2f} {load5:.2f} {load15:.2f} on {ctx.cpu_count} CPU(s)",
                 {"load5": load5, "cpus": ctx.cpu_count})


def check_uptime(ctx: Context) -> Check:
    seconds = float((ctx.sys_root / "proc/uptime").read_text().split()[0])
    return Check("Uptime", GREEN, fmt_age(seconds), {"seconds": int(seconds)})


def check_reboot(ctx: Context) -> Check:
    flag = ctx.sys_root / "var/run/reboot-required"
    if not flag.exists():
        return Check("Reboot", GREEN, "not required")
    pkgs = ctx.sys_root / "var/run/reboot-required.pkgs"
    names = sorted(set(pkgs.read_text().split())) if pkgs.exists() else []
    detail = f" ({', '.join(names[:5])}{', ...' if len(names) > 5 else ''})" if names else ""
    return Check("Reboot", RED, f"required by package updates{detail}", {"packages": names})


def _http_get(url: str, timeout: float) -> Tuple[int, bytes]:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return response.status, response.read(4096)


def check_observatory(ctx: Context) -> Check:
    getter = ctx.http_get or _http_get
    try:
        status, body = getter(config.OBSERVATORY_HEALTH_URL, config.REPORT_HTTP_TIMEOUT_SECONDS)
    except Exception as exc:
        return Check("Observatory", RED, f"health endpoint unreachable ({type(exc).__name__})")
    try:
        ok = status == 200 and bool(json.loads(body).get("ok"))
    except Exception:
        ok = False
    if not ok:
        return Check("Observatory", RED, f"health endpoint answered HTTP {status} without ok")
    return Check("Observatory", GREEN, "health endpoint ok")


def check_desk_key(ctx: Context) -> Check:
    if ctx.desk_key_set:
        return Check("Desk ping", GREEN, "HC_PING_DESK is set")
    return Check("Desk ping", RED, "HC_PING_DESK is not set: the outside alarm cannot see the desk")


def check_commit(ctx: Context) -> Check:
    result = subprocess.run(["git", "-C", str(ctx.repo), "log", "-1", "--format=%h %s"],
                            capture_output=True, text=True, timeout=10)
    if result.returncode != 0 or not result.stdout.strip():
        return Check("Deployed commit", RED, "git log failed in the checkout")
    return Check("Deployed commit", GREEN, result.stdout.strip()[:100], {"commit": result.stdout.split()[0]})


DB_CHECKS = (("Agents", check_agents), ("Agent errors", check_agent_errors), ("Candles", check_candles),
             ("Sensors", check_sensors), ("Doctrine", check_doctrine), ("Model spend", check_spend),
             ("Database size", check_db_size))
OTHER_CHECKS = (("Backup", check_backup), ("Restore test", check_restore), ("Disk", check_disk),
                ("Memory", check_memory), ("Load", check_load), ("Uptime", check_uptime),
                ("Reboot", check_reboot), ("Observatory", check_observatory), ("Desk ping", check_desk_key),
                ("Deployed commit", check_commit))


def run_checks(ctx: Context) -> List[Check]:
    out: List[Check] = []
    for name, fn in DB_CHECKS + OTHER_CHECKS:
        try:
            result = fn(ctx)
        except Exception as exc:
            logger.warning("evening report: check %s failed (%s)", name, type(exc).__name__)
            result = Check(name, RED, f"check failed ({type(exc).__name__})")
        out.extend(result if isinstance(result, list) else [result])
    return out


# --------------------------------------------------------------------------
# output
# --------------------------------------------------------------------------


def render(checks: List[Check], ctx: Context) -> str:
    ordered = sorted(checks, key=lambda c: _ORDER[c.status])  # stable: RED lines first
    counts = {s: sum(1 for c in checks if c.status == s) for s in (RED, GREEN, GREY)}
    header = (f"NEXUS evening report, {ctx.local.strftime('%a %d %b %Y %H:%M')} Europe/Tirane\n"
              f"{counts[RED]} RED, {counts[GREEN]} GREEN, {counts[GREY]} GREY")
    lines = [f"{_ICON[c.status]} {c.name}: {c.reason}" for c in ordered]
    text = header + "\n\n" + "\n".join(lines)
    if len(text) > _TELEGRAM_LIMIT:
        text = text[: _TELEGRAM_LIMIT - 20].rstrip() + "\n... (truncated)"
    return text


def to_json(checks: List[Check], ctx: Context, telegram_sent: Optional[bool]) -> Dict[str, Any]:
    return {
        "date": ctx.local.date().isoformat(),
        "generated_at": ctx.now.isoformat(),
        "timezone": config.REPORT_TIMEZONE,
        "summary": {s: sum(1 for c in checks if c.status == s) for s in (RED, GREEN, GREY)},
        "checks": [asdict(c) for c in sorted(checks, key=lambda c: _ORDER[c.status])],
        "telegram_sent": telegram_sent,
    }


def write_json(report: Dict[str, Any], directory: Path) -> Path:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / f"{report['date']}.json"
    partial = directory / f".{path.name}.partial"
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(report, handle, indent=2, default=str)
        handle.write("\n")
    os.replace(partial, path)
    return path


def _send_telegram(text: str) -> bool:
    from ops.telegram_bot import send_alert  # imports nothing that writes to the database

    return bool(send_alert(text))


def db_query_factory(dsn: Optional[str]) -> Tuple[Query, Callable[[], None]]:
    """A lazily connecting, read-only query function and its closer."""
    state: Dict[str, Any] = {"conn": None}

    def query(sql: str, params: tuple) -> List[tuple]:
        if state["conn"] is None:
            if not dsn:
                raise RuntimeError("DATABASE_URL is not set")
            conn = psycopg2.connect(dsn, connect_timeout=10)
            conn.set_session(readonly=True, autocommit=True)
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = %s", (config.REPORT_DB_TIMEOUT_MS,))
            state["conn"] = conn
        with state["conn"].cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    def close() -> None:
        if state["conn"] is not None:
            state["conn"].close()

    return query, close


def run_report(ctx: Context, report_dir: Path, ping_url: Optional[str],
               send: Callable[[str], bool] = _send_telegram) -> int:
    if not ping_url:
        logger.info("evening report: HC_PING_REPORT not set; no Healthchecks ping")
    checks = run_checks(ctx)
    text = render(checks, ctx)
    print(text)
    try:
        sent = send(text)
    except Exception as exc:
        logger.error("evening report: Telegram send raised (%s)", type(exc).__name__)
        sent = False
    ok = sent
    try:
        path = write_json(to_json(checks, ctx, sent), report_dir)
        logger.info("evening report: wrote %s", path)
    except Exception as exc:
        logger.error("evening report: could not write the JSON (%s)", type(exc).__name__)
        ok = False
    if not sent:
        logger.error("evening report: Telegram did not accept the message")
    if ping_url:
        delivered, how = healthchecks.ping(ping_url, fail=not ok, timeout=config.HEALTHCHECK_TIMEOUT_SECONDS)
        logger.info("evening report: %s ping %s (%s)", "success" if ok else "fail",
                    "sent" if delivered else "not delivered", how)
    return 0 if ok else 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="NEXUS evening system report: Telegram + JSON, RED lines first.")
    parser.add_argument("--report-dir", default=config.REPORT_DIR, help=f"JSON directory (default {config.REPORT_DIR})")
    args = parser.parse_args(argv)
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                            format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    query, close = db_query_factory(config.DATABASE_URL)
    try:
        ctx = Context(now=datetime.now(timezone.utc), query=query)
        return run_report(ctx, Path(args.report_dir), config.HC_PING_REPORT)
    finally:
        close()


if __name__ == "__main__":
    sys.exit(main())
