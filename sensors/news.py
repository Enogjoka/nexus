"""
NEXUS news sensor — the smallest honest version of the news pipeline: pull a
handful of RSS feeds, keep only articles that pass a cheap keyword prefilter,
persist them, and expose news_heat_z: how unusual the last 6 hours were
against the trailing 30 days, in standard deviations (Task FIX2; it replaces
the old tanh(count/10) "news heat", which sat at ~1.0 permanently).

DEFERRED (documented, not silently skipped):
  * Stage-2 AI relevance/direction scoring belongs to the fusion task -- no
    Gemini/AI wiring here; the news_articles.relevance/direction columns stay
    NULL. news_heat_z is count-based; a scored version can replace it later.
  * rapidfuzz near-duplicate title dedup is deferred; this task dedups on the
    url_hash primary-dedup key only (ON CONFLICT DO NOTHING). A one-time TODO
    is logged so the gap is visible, not hidden.

INVARIANT 6: each feed is fetched with requests (timeout 15s, try/except ->
log + []), and only the downloaded bytes are handed to feedparser.parse().
requests brings certifi's CA bundle, so TLS verification actually succeeds
where feedparser's bare-urllib fetch did not. Any feed failure is logged
(no URL in the message, Task 7 pattern) and yields an empty entry list --
one dead feed never kills the cycle or the loop.
"""
import argparse
import hashlib
import logging
import statistics
import time
from datetime import datetime, timedelta, timezone
from typing import List, Optional

import feedparser
import requests

# CLI-only: `python3 -m sensors.news --once` is a standalone entry point, so
# .env must be loaded here, BEFORE `import config` below reads the environment
# (config.py reads env vars at module-import time). A library import of this
# module does NOT hit this branch -- mirrors the other sensors.
if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv()

import config
from core import database
from core.state import BUS, STATE

logger = logging.getLogger(__name__)

_dedup_todo_logged = False


# ==========================================================================
# Stage-1 keyword prefilter
# ==========================================================================


def _count_hits(text_lower: str, keywords: List[str]) -> int:
    """Number of DISTINCT keywords from the list present as substrings."""
    return sum(1 for kw in keywords if kw in text_lower)


def passes_prefilter(text: str) -> bool:
    """
    Stage-1 keyword gate: passes if >=1 GOLD_DIRECT hit, OR >=2 distinct
    GOLD_MACRO hits, OR >=2 distinct GOLD_GEOPOLITICAL hits. Case-insensitive
    substring matching.
    """
    if not text:
        return False
    lowered = text.lower()
    direct = _count_hits(lowered, config.GOLD_DIRECT)
    macro = _count_hits(lowered, config.GOLD_MACRO)
    geo = _count_hits(lowered, config.GOLD_GEOPOLITICAL)
    return direct >= 1 or macro >= 2 or geo >= 2


# ==========================================================================
# fetch + parse
# ==========================================================================


def url_hash(url: str) -> str:
    """Stable 16-hex-char dedup key: first 16 chars of sha256(url)."""
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def fetch_feed(url: str) -> list:
    """
    Fetch one RSS feed with requests (so certifi's CA bundle is used for TLS)
    and hand the raw bytes to feedparser.parse(). Any request failure is
    logged and returns an empty list (INVARIANT 6); the URL is never logged
    (Task 7 pattern). A feed that downloads but is unparseable comes back
    from feedparser as `bozo` with zero entries -- that too is logged rather
    than silently returned as "no news".
    """
    try:
        resp = requests.get(
            url,
            timeout=config.NEWS_FETCH_TIMEOUT_SECONDS,
            headers={"User-Agent": config.NEWS_USER_AGENT},
        )
        resp.raise_for_status()
        content = resp.content
    except Exception as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        logger.error("fetch_feed: request failed status_code=%s error=%s", status_code, type(exc).__name__)
        return []

    parsed = feedparser.parse(content)
    entries = list(getattr(parsed, "entries", []) or [])
    if not entries and getattr(parsed, "bozo", False):
        bozo_exc = getattr(parsed, "bozo_exception", None)
        logger.error(
            "fetch_feed: feed unreadable (0 entries) error=%s",
            type(bozo_exc).__name__ if bozo_exc is not None else "unknown",
        )
    return entries


def _published_at(entry) -> Optional[datetime]:
    parsed_time = getattr(entry, "published_parsed", None) or getattr(entry, "updated_parsed", None)
    if parsed_time is None:
        return None
    try:
        return datetime(*parsed_time[:6], tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def persist_article(conn, source: str, entry) -> bool:
    """
    Persist one passing article to the existing news_articles table, deduped
    on url_hash (ON CONFLICT DO NOTHING). relevance/direction stay NULL --
    Stage-2 scoring is the fusion task's job. Returns True if a row was
    inserted (False if it was a duplicate or had no URL).
    """
    url = getattr(entry, "link", None)
    if not url:
        return False
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO news_articles (url_hash, url, source, title, summary, published_at) "
            "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (url_hash) DO NOTHING",
            (
                url_hash(url),
                url,
                source,
                getattr(entry, "title", None),
                getattr(entry, "summary", None),
                _published_at(entry),
            ),
        )
        return cur.rowcount > 0


# ==========================================================================
# news heat z (Task FIX2: replaces tanh(count / 10), which sat at ~1.0)
# ==========================================================================


def news_heat_z(conn, now_utc: datetime) -> Optional[float]:
    """
    How unusual the last config.NEWS_HEAT_LOOKBACK_HOURS were, in standard
    deviations: 0 = a normal 6 hours, +2 = unusually busy, -2 = unusually quiet.
    Clipped to +/- config.NEWS_HEAT_Z_CLIP.

    current  = prefilter-passing articles fetched in the last 6 h (only passing
               articles are ever persisted, so a row count IS that count). The
               rows a cycle inserts get a DB NOW() seconds to a minute AFTER the
               now_utc it captured and belong in "the last 6 h", so the upper
               bound is now_utc + one poll interval (config.NEWS_POLL_MINUTES):
               it keeps them, and it keeps a later cycle's rows out when the
               value is computed for a past moment (a replay or a backfill).
    baseline = the counts of the whole, non-overlapping 6-hour buckets that end
               where the current window starts and reach back
               config.NEWS_HEAT_Z_BASELINE_DAYS, but no further than the first
               article inside that span (a new install, or a sensor back from a
               long outage, must not read the empty time before it as "quiet").
               A bucket with no article after that point is a real 0.

    None, never a guess, when: the history inside the baseline span is shorter
    than config.NEWS_HEAT_Z_MIN_HISTORY_DAYS, fewer than 2 buckets exist, or
    every bucket is identical (no spread to measure against).
    """
    window = timedelta(hours=config.NEWS_HEAT_LOOKBACK_HOURS)
    floor = now_utc - timedelta(days=config.NEWS_HEAT_Z_BASELINE_DAYS)
    anchor = now_utc - window  # the baseline ends where the current window starts

    with conn.cursor() as cur:
        cur.execute("SELECT min(fetched_at) FROM news_articles WHERE fetched_at >= %s", (floor,))
        first = cur.fetchone()[0]
        if first is None or now_utc - first < timedelta(days=config.NEWS_HEAT_Z_MIN_HISTORY_DAYS):
            return None

        n_buckets = int((anchor - max(floor, first)) / window)
        if n_buckets < 2:
            return None
        start = anchor - n_buckets * window  # whole buckets only

        horizon = now_utc + timedelta(minutes=config.NEWS_POLL_MINUTES)
        cur.execute(
            "SELECT count(*) FROM news_articles WHERE fetched_at >= %s AND fetched_at < %s",
            (anchor, horizon),
        )
        current = int(cur.fetchone()[0])

        # Bucket k (0 = newest) holds anchor - (k+1)*window <= fetched_at < anchor - k*window:
        # every row in [start, anchor) lands in exactly one bucket, edges included once.
        cur.execute(
            "SELECT ceil(extract(epoch FROM (%s - fetched_at)) / %s)::int - 1 AS k, count(*) "
            "FROM news_articles WHERE fetched_at >= %s AND fetched_at < %s GROUP BY 1",
            (anchor, window.total_seconds(), start, anchor),
        )
        by_bucket = {int(k): int(n) for k, n in cur.fetchall()}

    counts = [by_bucket.get(k, 0) for k in range(n_buckets)]
    mean = statistics.fmean(counts)
    spread = statistics.stdev(counts)
    if spread == 0:
        return None
    z = (current - mean) / spread
    clip = config.NEWS_HEAT_Z_CLIP
    return round(max(-clip, min(clip, z)), 4)


# ==========================================================================
# cycle + loop
# ==========================================================================


def run_news_cycle(now_utc: datetime) -> dict:
    """
    One pass across all config.NEWS_FEEDS: fetch, prefilter, persist passing
    articles, then compute news heat. One dead feed is logged and skipped.
    Network happens OUTSIDE the DB checkout.
    """
    global _dedup_todo_logged
    if not _dedup_todo_logged:
        logger.info("run_news_cycle: TODO rapidfuzz near-duplicate title dedup deferred; url_hash dedup only")
        _dedup_todo_logged = True

    to_persist = []  # (source, entry) for articles that passed the prefilter
    reached_a_feed = False
    for source, url in config.NEWS_FEEDS.items():
        entries = fetch_feed(url)
        if entries:
            reached_a_feed = True
        for entry in entries:
            text = f"{getattr(entry, 'title', '') or ''} {getattr(entry, 'summary', '') or ''}"
            if passes_prefilter(text):
                to_persist.append((source, entry))

    inserted = 0
    stored = False
    try:
        with database.get_conn() as conn:
            for source, entry in to_persist:
                if persist_article(conn, source, entry):
                    inserted += 1
            heat_z = news_heat_z(conn, now_utc)
        stored = True
    except Exception:
        logger.exception("run_news_cycle: DB error while persisting/deriving")
        heat_z = None

    summary = {
        "passed_prefilter": len(to_persist),
        "inserted": inserted,
        "news_heat_z": heat_z,
        "fetched_at": now_utc.isoformat(),
    }
    STATE.update_market_data("news_heat_z", heat_z)
    STATE.update_market_data("news", _status(now_utc, reached_a_feed and stored))
    BUS.publish("news_update", summary)
    return summary


def _status(now_utc: datetime, succeeded: bool) -> dict:
    """
    Task FIX2: this sensor's own record of its last SUCCESSFUL poll, read by the
    ops heartbeat. Success = at least one feed returned entries AND they were
    stored. A failed pass keeps the prior success time rather than clearing it:
    freshness is judged on success, not on the loop still turning (the
    sensors/fred.py pattern).
    """
    prior = STATE.get_market_data("news")
    last_success = (
        now_utc.isoformat()
        if succeeded
        else (prior.get("last_success_at") if isinstance(prior, dict) else None)
    )
    return {"fetched_at": now_utc.isoformat(), "last_success_at": last_success}


def run_news_agent() -> None:
    """Poll every config.NEWS_POLL_MINUTES. The loop survives any cycle
    exception (INVARIANT 6)."""
    while True:
        try:
            run_news_cycle(datetime.now(timezone.utc))
        except Exception:
            logger.exception("run_news_agent: cycle failed; continuing")
        time.sleep(config.NEWS_POLL_MINUTES * 60)


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="NEXUS news sensor")
    parser.add_argument(
        "--once", action="store_true", help="Run a single fetch cycle, print a summary, and exit"
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.once:
        summary = run_news_cycle(datetime.now(timezone.utc))
        print(summary)
        return

    run_news_agent()


if __name__ == "__main__":
    main()
