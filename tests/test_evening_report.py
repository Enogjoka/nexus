"""
Task A (P1c): the evening system report.

Each check runs against fixtures (a fake query function, a fake /proc tree, a
temporary backup directory, a fake HTTP getter). The end-to-end test uses real
read-only queries on nexus_dev and mocks Telegram at the HTTP layer
(requests.post inside ops/telegram_bot.py), so the real send path runs.
"""
import json
import os
import time
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import config
from ops.reports import evening_report as er

UTC = timezone.utc
# Thursday 3 Dec 2026, 19:00 UTC = 20:00 Europe/Tirane = 14:00 New York: market open.
NOW = datetime(2026, 12, 3, 19, 0, tzinfo=UTC)
SATURDAY = datetime(2026, 12, 5, 19, 0, tzinfo=UTC)
Usage = namedtuple("Usage", "total used free")


class FakeDB:
    """Answers by the first matching SQL fragment; records every call."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls = []

    def __call__(self, sql, params):
        self.calls.append((sql, params))
        for fragment, rows in self.answers.items():
            if fragment.replace("_", " ") in sql or fragment in sql:
                return rows(params) if callable(rows) else rows
        raise AssertionError(f"unexpected query: {sql}")


def _ctx(tmp_path, db=None, **kw):
    kw.setdefault("now", NOW)
    kw.setdefault("query", db or FakeDB())
    kw.setdefault("backup_dir", tmp_path / "backups")
    kw.setdefault("sys_root", tmp_path / "root")
    kw.setdefault("repo", Path(__file__).resolve().parents[1])
    return er.Context(**kw)


def _hb(age_s=30, alive=7, registered=4, dead=0, sensors=None):
    return [(NOW - timedelta(seconds=age_s), alive, registered, dead, sensors)]


# ---------------------------------------------------------------------------
# agents
# ---------------------------------------------------------------------------


def test_expected_agent_count_matches_the_registry():
    import backend

    assert config.REPORT_EXPECTED_AGENTS == len(backend.AGENTS)


@pytest.mark.parametrize("rows, status, words", [
    ([], er.RED, "no supervisor heartbeat"),
    (_hb(age_s=900), er.RED, "15 min old"),
    (_hb(dead=1, alive=6), er.RED, "1 agent(s) dead"),
    (_hb(alive=6, registered=4), er.RED, "10 agents running, expected 11"),
    (_hb(), er.GREEN, "all 11 agents alive or registered"),
])
def test_check_agents(tmp_path, rows, status, words):
    check = er.check_agents(_ctx(tmp_path, FakeDB(ops_heartbeats=rows)))
    assert check.status == status and words in check.reason


# ---------------------------------------------------------------------------
# agent errors
# ---------------------------------------------------------------------------


def test_agent_errors_grey_without_the_table(tmp_path):
    db = FakeDB(to_regclass=[(False,)])
    assert er.check_agent_errors(_ctx(tmp_path, db)).status == er.GREY


@pytest.mark.parametrize("rows, status, words", [
    ([], er.GREEN, "no ERROR or CRITICAL"),
    ([("News", 3, 70)], er.GREEN, "3 today, none above normal (most: News 3, 7-day avg 10.0/day)"),
    ([("News", 12, 7), ("Analyst", 1, 0)], er.RED, "News 12 (7-day avg 1.0/day)"),
    ([("Doctrine", 5, 0)], er.RED, "Doctrine 5"),          # 5 >= min and > 2 x 0
    ([("Doctrine", 4, 0)], er.GREEN, "4 today"),            # below the minimum
])
def test_agent_errors_against_the_7_day_average(tmp_path, rows, status, words):
    db = FakeDB(to_regclass=[(True,)], agent_log=rows)
    check = er.check_agent_errors(_ctx(tmp_path, db))
    assert check.status == status and words in check.reason
    sql, params = db.calls[-1]
    day_start = params[0]
    assert day_start.utcoffset() == timedelta(hours=1) and (day_start.hour, day_start.minute) == (0, 0)  # Tirane midnight
    assert params[2] == day_start - timedelta(days=7)


# ---------------------------------------------------------------------------
# candles and the market week
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ny, closed", [
    ("2026-12-04T16:59", False), ("2026-12-04T17:00", True), ("2026-12-05T12:00", True),
    ("2026-12-06T17:59", True), ("2026-12-06T18:00", False), ("2026-12-07T09:00", False),
    ("2026-07-03T17:30", True), ("2026-07-05T18:30", False),   # summer time too: always New York time
])
def test_market_closed_uses_new_york_time(ny, closed):
    from zoneinfo import ZoneInfo

    now = datetime.fromisoformat(ny).replace(tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)
    assert er.market_closed(now) is closed


def _candles(**ages_h):
    return [(tf, NOW - timedelta(hours=h)) for tf, h in ages_h.items()]


@pytest.mark.parametrize("rows, now, status, words", [
    (_candles(**{"1h": 1, "4h": 3, "1d": 20}), NOW, er.GREEN, "fresh: 1h 60 min"),
    (_candles(**{"1h": 3, "4h": 3, "1d": 20}), NOW, er.RED, "1h 3 h old (limit 2 h)"),
    (_candles(**{"1h": 1, "4h": 3}), NOW, er.RED, "1d missing"),
    (_candles(**{"1h": 30, "4h": 30, "1d": 60}), SATURDAY, er.GREEN, "market closed for the weekend"),
])
def test_check_candles(tmp_path, rows, now, status, words):
    check = er.check_candles(_ctx(tmp_path, FakeDB(candles=rows), now=now))
    assert check.status == status and words in check.reason


# ---------------------------------------------------------------------------
# sensors (from the newest heartbeat)
# ---------------------------------------------------------------------------


def test_sensor_ages_include_the_heartbeat_age_and_go_red_past_their_limit(tmp_path):
    sensors = {"macro_observations": 3600, "cot_reports": 3 * 86400, "econ_events": 40000, "news_articles": None}
    checks = er.check_sensors(_ctx(tmp_path, FakeDB(ops_heartbeats=_hb(age_s=60, sensors=sensors))))
    by = {c.name: c for c in checks}
    assert by["Macro (FRED)"].status == er.GREEN and by["Macro (FRED)"].data["age_s"] == 3660
    assert by["COT"].status == er.GREEN
    assert by["Calendar"].status == er.RED and "limit 9 h" in by["Calendar"].reason
    assert by["News"].status == er.RED and "no successful poll" in by["News"].reason


def test_sensors_red_without_a_heartbeat(tmp_path):
    checks = er.check_sensors(_ctx(tmp_path, FakeDB(ops_heartbeats=[])))
    assert [c.status for c in checks] == [er.RED] * 4


# ---------------------------------------------------------------------------
# doctrine, spend, database size
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rows, now, status, words", [
    ([("FABLE", 20), ("PARSE_FALLBACK", 2), ("EXPIRY_FALLBACK", 1)], NOW, er.GREEN,
     "OK 20, API_UNAVAILABLE 0, TRUNCATED 0, PARSE_FALLBACK 2, EXPIRY_FALLBACK 1"),
    ([("API_UNAVAILABLE", 9), ("TRUNCATED", 1)], NOW, er.RED, "no OK decision today"),
    ([], NOW, er.RED, "no doctrine decision today"),
    ([], SATURDAY, er.GREEN, "market closed"),
])
def test_check_doctrine_counts_by_label(tmp_path, rows, now, status, words):
    check = er.check_doctrine(_ctx(tmp_path, FakeDB(doctrines=rows), now=now))
    assert check.status == status and words in check.reason


def test_spend_is_grey_and_sums_daily_maxima(tmp_path):
    rows = [(datetime(2026, 12, 1), 0.40), (datetime(2026, 12, 2), 0.25), (datetime(2026, 12, 3), 0.10)]
    check = er.check_spend(_ctx(tmp_path, FakeDB(ops_heartbeats=rows)))
    assert check.status == er.GREY
    assert check.data == {"today_usd": 0.1, "month_to_date_usd": 0.75}
    assert "today $0.10, month to date $0.75" in check.reason


@pytest.mark.skipif(not config.DATABASE_URL, reason="DATABASE_URL not set")
def test_database_size_reads_nexus_dev(tmp_path):
    query, close = er.db_query_factory(config.DATABASE_URL)
    try:
        check = er.check_db_size(_ctx(tmp_path, query))
    finally:
        close()
    assert check.status == er.GREEN and check.data["bytes"] > 0


# ---------------------------------------------------------------------------
# backup and restore test
# ---------------------------------------------------------------------------


def _dump(directory, name, age_h):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(b"x" * 2048)
    stamp = NOW.timestamp() - age_h * 3600
    os.utime(path, (stamp, stamp))
    return path


def test_backup_checks(tmp_path):
    ctx = _ctx(tmp_path)
    assert er.check_backup(ctx).status == er.RED  # no directory
    (tmp_path / "backups").mkdir()
    assert "no dump yet" in er.check_backup(ctx).reason
    _dump(tmp_path / "backups", "nexus_2026-12-01.dump", 48)
    assert er.check_backup(ctx).status == er.RED
    _dump(tmp_path / "backups", "nexus_2026-12-03.dump", 19)
    check = er.check_backup(ctx)
    assert check.status == er.GREEN and "nexus_2026-12-03.dump, 19 h old" in check.reason


@pytest.mark.parametrize("content, status, words", [
    (None, er.GREY, "no restore test has run yet"),
    ("2026-12-01T03:00:00+01:00 PASS dump=nexus_2026-11-30.dump candles=9/9", er.GREEN, "PASS 65 h ago"),
    ("2026-12-01T03:00:00+01:00 FAIL dump=none  reason: no nexus_YYYY-MM-DD.dump in /x", er.RED, "FAIL 65 h ago: no nexus"),
    ("2026-10-01T03:00:00+01:00 PASS dump=nexus_2026-09-30.dump", er.RED, "limit 35 days"),
    ("garbage", er.RED, "unreadable"),
])
def test_restore_checks(tmp_path, content, status, words):
    directory = tmp_path / "backups"
    directory.mkdir()
    if content is not None:
        (directory / "LAST_RESTORE_TEST").write_text(content + "\n")
    check = er.check_restore(_ctx(tmp_path))
    assert check.status == status and words in check.reason


# ---------------------------------------------------------------------------
# the machine
# ---------------------------------------------------------------------------


def _proc(tmp_path, mem_total=2_000_000, mem_avail=800_000, swap_total=1_000_000, swap_free=900_000,
          load="0.10 0.20 0.30 1/100 4242", uptime="93784.12 180000.00", reboot=None):
    root = tmp_path / "root"
    (root / "proc").mkdir(parents=True, exist_ok=True)
    (root / "proc/meminfo").write_text(
        f"MemTotal:       {mem_total} kB\nMemFree:          100000 kB\nMemAvailable:   {mem_avail} kB\n"
        f"SwapTotal:      {swap_total} kB\nSwapFree:       {swap_free} kB\n")
    (root / "proc/loadavg").write_text(load + "\n")
    (root / "proc/uptime").write_text(uptime + "\n")
    if reboot is not None:
        (root / "var/run").mkdir(parents=True, exist_ok=True)
        (root / "var/run/reboot-required").write_text("*** System restart required ***\n")
        (root / "var/run/reboot-required.pkgs").write_text(reboot)
    return root


def test_memory_swap_load_uptime_reboot_green(tmp_path):
    ctx = _ctx(tmp_path, sys_root=_proc(tmp_path), cpu_count=2)
    memory, swap = er.check_memory(ctx)
    assert (memory.status, memory.reason) == (er.GREEN, "40% available (781 of 1953 MB)")
    assert (swap.status, swap.reason) == (er.GREEN, "10% used of 976 MB")
    assert er.check_load(ctx).status == er.GREEN
    assert er.check_uptime(ctx).reason == "26 h"
    assert er.check_reboot(ctx).status == er.GREEN


def test_memory_swap_load_reboot_red(tmp_path):
    root = _proc(tmp_path, mem_avail=100_000, swap_free=100_000, load="9.0 8.0 7.0 1/1 1",
                 reboot="linux-image-generic\nlibc6\n")
    ctx = _ctx(tmp_path, sys_root=root, cpu_count=2)
    memory, swap = er.check_memory(ctx)
    assert memory.status == er.RED and swap.status == er.RED
    assert er.check_load(ctx).status == er.RED
    reboot = er.check_reboot(ctx)
    assert reboot.status == er.RED and "libc6, linux-image-generic" in reboot.reason


def test_no_swap_is_green(tmp_path):
    ctx = _ctx(tmp_path, sys_root=_proc(tmp_path, swap_total=0, swap_free=0))
    assert er.check_memory(ctx)[1].reason == "no swap configured"


def test_disk(tmp_path):
    usages = {"/": Usage(100, 50, 50), "/home": Usage(100, 50, 50)}  # same filesystem: listed once
    ctx = _ctx(tmp_path, disk_usage=lambda p: usages[p])
    check = er.check_disk(ctx)
    assert check.status == er.GREEN and check.reason == "/ 50% used (50 B free)"
    usages["/home"] = Usage(1000, 950, 50)
    assert er.check_disk(ctx).status == er.RED


# ---------------------------------------------------------------------------
# observatory, desk key, commit
# ---------------------------------------------------------------------------


def test_observatory_health(tmp_path):
    ok = _ctx(tmp_path, http_get=lambda url, timeout: (200, b'{"ok": true, "projector_lag_s": 1}'))
    assert er.check_observatory(ok).status == er.GREEN

    def boom(url, timeout):
        raise OSError("refused")

    assert "unreachable (OSError)" in er.check_observatory(_ctx(tmp_path, http_get=boom)).reason
    bad = _ctx(tmp_path, http_get=lambda url, timeout: (500, b"{}"))
    assert er.check_observatory(bad).status == er.RED
    assert config.OBSERVATORY_HEALTH_URL == "http://100.73.239.74:8787/api/v1/health"


def test_desk_key_never_shows_the_value(tmp_path):
    assert er.check_desk_key(_ctx(tmp_path, desk_key_set=True)).reason == "HC_PING_DESK is set"
    assert er.check_desk_key(_ctx(tmp_path, desk_key_set=False)).status == er.RED


def test_deployed_commit(tmp_path):
    check = er.check_commit(_ctx(tmp_path))
    assert check.status == er.GREEN and len(check.data["commit"]) >= 7
    assert er.check_commit(_ctx(tmp_path, repo=tmp_path)).status == er.RED


# ---------------------------------------------------------------------------
# assembly
# ---------------------------------------------------------------------------


def test_a_failing_check_becomes_a_red_line_and_the_rest_still_run(tmp_path, monkeypatch):
    def boom(ctx):
        raise ValueError("bad")

    monkeypatch.setattr(er, "DB_CHECKS", (("Agents", boom),))
    monkeypatch.setattr(er, "OTHER_CHECKS", (("Desk ping", er.check_desk_key),))
    checks = er.run_checks(_ctx(tmp_path, desk_key_set=True))
    assert [(c.name, c.status, c.reason) for c in checks] == [
        ("Agents", er.RED, "check failed (ValueError)"), ("Desk ping", er.GREEN, "HC_PING_DESK is set")]


def test_render_puts_red_lines_first_and_truncates(tmp_path):
    checks = [er.Check("A", er.GREEN, "fine"), er.Check("B", er.GREY, "later"), er.Check("C", er.RED, "broken")]
    text = er.render(checks, _ctx(tmp_path))
    lines = text.splitlines()
    assert lines[0] == "NEXUS evening report, Thu 03 Dec 2026 20:00 Europe/Tirane"
    assert lines[1] == "1 RED, 1 GREEN, 1 GREY"
    assert lines[3:] == ["🔴 C: broken", "🟢 A: fine", "⚪ B: later"]
    long = er.render([er.Check(f"X{i}", er.GREEN, "y" * 300) for i in range(40)], _ctx(tmp_path))
    assert len(long) <= 4000 and long.endswith("(truncated)")


# ---------------------------------------------------------------------------
# end to end: real nexus_dev reads, Telegram mocked at HTTP
# ---------------------------------------------------------------------------


class _Resp:
    def raise_for_status(self):
        pass

    def json(self):
        return {"ok": True}


@pytest.mark.skipif(not config.DATABASE_URL, reason="DATABASE_URL not set")
@pytest.mark.parametrize("telegram_ok", [True, False])
def test_end_to_end_with_telegram_mocked(tmp_path, monkeypatch, telegram_ok):
    from ops import telegram_bot

    posts = []

    def fake_post(url, json=None, timeout=None):
        posts.append((url, json))
        if not telegram_ok:
            raise ConnectionError("telegram down")
        return _Resp()

    pings = []
    monkeypatch.setattr(telegram_bot.requests, "post", fake_post)
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "123:FAKE")
    monkeypatch.setattr(config, "TELEGRAM_CHAT_IDS", "111,222")
    monkeypatch.setattr(er.healthchecks, "ping", lambda url, fail=False, timeout=None: pings.append((url, fail)) or (True, "HTTP 200"))

    backups = tmp_path / "backups"
    _dump(backups, "nexus_2026-12-03.dump", 18)
    query, close = er.db_query_factory(config.DATABASE_URL)
    try:
        ctx = er.Context(now=NOW, query=query, backup_dir=backups, sys_root=_proc(tmp_path),
                         disk_usage=lambda p: Usage(100, 40, 60),
                         http_get=lambda url, timeout: (200, b'{"ok": true}'), desk_key_set=True)
        code = er.run_report(ctx, tmp_path / "reports", "https://hc-ping.com/p1c-SECRET-report")
    finally:
        close()

    assert code == (0 if telegram_ok else 1)
    assert [p[1]["chat_id"] for p in posts] == ["111", "222"]
    text = posts[0][1]["text"]
    assert text.startswith("NEXUS evening report, Thu 03 Dec 2026 20:00 Europe/Tirane")
    statuses = [line.split()[0] for line in text.splitlines()[3:]]
    assert statuses == sorted(statuses, key=lambda icon: {"🔴": 0, "🟢": 1, "⚪": 2}[icon])  # RED first
    report = json.loads((tmp_path / "reports/2026-12-03.json").read_text())
    assert report["date"] == "2026-12-03" and report["telegram_sent"] is telegram_ok
    names = {c["name"] for c in report["checks"]}
    assert {"Agents", "Agent errors", "Candles", "Macro (FRED)", "COT", "Calendar", "News", "Doctrine",
            "Model spend", "Database size", "Backup", "Restore test", "Disk", "Memory", "Swap", "Load",
            "Uptime", "Reboot", "Observatory", "Desk ping", "Deployed commit"} == names
    assert oct((tmp_path / "reports/2026-12-03.json").stat().st_mode & 0o777) == "0o600"
    assert pings == [("https://hc-ping.com/p1c-SECRET-report", not telegram_ok)]
    assert "SECRET" not in text and "FAKE" not in json.dumps(report)
