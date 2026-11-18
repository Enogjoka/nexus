"""
Acceptance tests for Task 9 (news half): sensors/news.py.

NO network: requests.get is always monkeypatched (feedparser then runs on the
mocked bytes, which is pure/offline). DB-backed tests use url-prefixed test
rows (http://tst-news/...) with FAR-FUTURE fetched_at so news_heat_z's
windows can't pull in ambient real rows; the autouse fixture purges them
afterward.
"""
import logging
import math
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import config
from core import database
from core.state import STATE
from sensors import news

requires_db = pytest.mark.skipif(not config.DATABASE_URL, reason="DATABASE_URL not set")

_HEAT_NOW = datetime(2099, 6, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    if config.DATABASE_URL:
        database.execute("DELETE FROM news_articles WHERE url LIKE 'http://tst-news/%'")


@pytest.fixture(autouse=True)
def _reset_state():
    keys = ("news_heat", "news_heat_z", "news")  # Task FIX2: the two new keys too
    saved = {key: STATE.market_data.get(key) for key in keys}
    yield
    for key, value in saved.items():
        if value is not None:
            STATE.update_market_data(key, value)
        else:
            STATE.market_data.pop(key, None)


# --------------------------------------------------------------------------
# Stage-1 prefilter
# --------------------------------------------------------------------------


def test_prefilter_direct_single_hit_passes():
    assert news.passes_prefilter("Gold hits a record high today") is True  # 1 direct


def test_prefilter_macro_needs_two_hits():
    # one macro term alone -> fail
    assert news.passes_prefilter("The unemployment rate ticked up") is False
    # two distinct macro terms, no direct/geo -> pass
    assert news.passes_prefilter("Fed signals a rate cut amid cooling inflation") is True


def test_prefilter_geo_needs_two_hits():
    assert news.passes_prefilter("A localized conflict flared up") is False       # 1 geo
    assert news.passes_prefilter("War and fresh sanctions rattle markets") is True  # 2 geo


def test_prefilter_unrelated_text_fails():
    assert news.passes_prefilter("New smartphone launch breaks sales records") is False
    assert news.passes_prefilter("") is False


# --------------------------------------------------------------------------
# url_hash
# --------------------------------------------------------------------------


def test_url_hash_is_stable_16_hex_chars():
    h = news.url_hash("http://example.com/story")
    assert len(h) == 16
    assert h == news.url_hash("http://example.com/story")           # deterministic
    assert h != news.url_hash("http://example.com/other")           # url-sensitive
    assert all(c in "0123456789abcdef" for c in h)


# --------------------------------------------------------------------------
# fetch_feed: requests fetch -> feedparser.parse(bytes)
# --------------------------------------------------------------------------


class _FakeResp:
    def __init__(self, content=b"", status=200):
        self.content = content
        self.status_code = status

    def raise_for_status(self):
        pass


def test_fetch_feed_request_failure_returns_empty_and_logs(monkeypatch, caplog):
    def boom(url, timeout=None, headers=None):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(news.requests, "get", boom)

    with caplog.at_level(logging.ERROR):
        entries = news.fetch_feed("http://feed")

    assert entries == []
    assert "request failed" in caplog.text


def test_fetch_feed_sends_user_agent_and_parses(monkeypatch):
    rss = (
        b'<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>'
        b"<item><title>Gold rallies to record</title>"
        b"<link>http://tst-news/a</link>"
        b"<description>gold up on Fed</description></item>"
        b"</channel></rss>"
    )
    captured = {}

    def fake_get(url, timeout=None, headers=None):
        captured["headers"] = headers
        return _FakeResp(content=rss)

    monkeypatch.setattr(news.requests, "get", fake_get)

    entries = news.fetch_feed("http://feed")  # real feedparser runs on the mocked bytes

    assert captured["headers"]["User-Agent"] == config.NEWS_USER_AGENT  # UA sent on every GET
    assert len(entries) == 1
    assert entries[0].title == "Gold rallies to record"
    assert entries[0].link == "http://tst-news/a"


def test_fetch_feed_logs_bozo_feed_with_zero_entries(monkeypatch, caplog):
    # The feed downloads but is unparseable -> feedparser returns bozo=True
    # with 0 entries. That must be LOGGED (INVARIANT 6), not silently treated
    # as "no news".
    monkeypatch.setattr(
        news.requests, "get", lambda url, timeout=None, headers=None: _FakeResp(content=b"garbage")
    )
    monkeypatch.setattr(
        news.feedparser, "parse",
        lambda content: SimpleNamespace(entries=[], bozo=True, bozo_exception=OSError("bad xml")),
    )

    with caplog.at_level(logging.ERROR):
        entries = news.fetch_feed("http://feed")

    assert entries == []
    assert "unreadable" in caplog.text
    assert "OSError" in caplog.text


# --------------------------------------------------------------------------
# hash dedup on persist
# --------------------------------------------------------------------------


@requires_db
def test_persist_article_hash_dedup():
    entry = SimpleNamespace(
        link="http://tst-news/story-1", title="Gold rallies", summary="gold up on Fed",
        published_parsed=(2099, 6, 1, 12, 0, 0, 0, 0, 0),
    )
    with database.get_conn() as conn:
        first = news.persist_article(conn, "TestSrc", entry)
        second = news.persist_article(conn, "TestSrc", entry)  # same url -> ON CONFLICT DO NOTHING

    assert first is True
    assert second is False
    rows = database.fetch("SELECT count(*) FROM news_articles WHERE url = %s", ("http://tst-news/story-1",))
    assert rows[0][0] == 1


# --------------------------------------------------------------------------
# news_heat_z (Task FIX2: replaces net_news_heat's tanh(count / 10))
# --------------------------------------------------------------------------

_W = timedelta(hours=6)
_ANCHOR = _HEAT_NOW - _W  # the baseline ends where the current 6-hour window starts
_Z_TWO_SIGMA = 2 * math.sqrt(27 / 28)  # (4 - 2) / stdev of fourteen 1s and fourteen 3s


def _seed_articles(conn, times, tag):
    with conn.cursor() as cur:
        for i, ts in enumerate(times):
            url = f"http://tst-news/{tag}-{i}"
            cur.execute(
                "INSERT INTO news_articles (url_hash, url, source, title, fetched_at) "
                "VALUES (%s, %s, 'TestSrc', 'Gold', %s)",
                (news.url_hash(url), url, ts),
            )


def _baseline_times(counts):
    """counts[k] articles in whole bucket k (0 = newest), each bucket being
    [anchor - (k+1)*6h, anchor - k*6h); the oldest article sits exactly on the
    oldest edge, so the history starts there."""
    return [
        _ANCHOR - (k + 1) * _W + timedelta(minutes=10 * j)
        for k, n in enumerate(counts)
        for j in range(n)
    ]


def _now_times(n):
    return [_HEAT_NOW - timedelta(hours=1) - timedelta(minutes=10 * j) for j in range(n)]


_ONES_THEN_THREES = [1] * 14 + [3] * 14  # 28 buckets = 7 days: mean 2, stdev sqrt(28/27)


@requires_db
def test_news_heat_z_hand_computed():
    with database.get_conn() as conn:
        _seed_articles(conn, _baseline_times(_ONES_THEN_THREES), "base")
        _seed_articles(conn, _now_times(4), "now")
        z = news.news_heat_z(conn, _HEAT_NOW)
    assert z == pytest.approx(_Z_TWO_SIGMA, abs=1e-4)  # 1.9640: about two sigma busy


@requires_db
def test_news_heat_z_counts_rows_inserted_after_the_cycle_clock():
    # A cycle captures now_utc first; the rows it inserts get a DB NOW() a few
    # seconds later and still belong to "the last 6 hours".
    late = [_HEAT_NOW + timedelta(seconds=5)] * 2
    with database.get_conn() as conn:
        _seed_articles(conn, _baseline_times(_ONES_THEN_THREES), "base")
        _seed_articles(conn, _now_times(2) + late, "now")
        z = news.news_heat_z(conn, _HEAT_NOW)
    assert z == pytest.approx(_Z_TWO_SIGMA, abs=1e-4)


@requires_db
def test_news_heat_z_for_a_past_moment_ignores_later_cycles_rows():
    # Computed for a past moment (a replay or backfill), articles a LATER cycle
    # fetched must not count as "the last 6 hours".
    later_cycles = [_HEAT_NOW + timedelta(minutes=config.NEWS_POLL_MINUTES + m) for m in (1, 60, 600)]
    with database.get_conn() as conn:
        _seed_articles(conn, _baseline_times(_ONES_THEN_THREES), "base")
        _seed_articles(conn, _now_times(4) + later_cycles, "now")
        z = news.news_heat_z(conn, _HEAT_NOW)
    assert z == pytest.approx(_Z_TWO_SIGMA, abs=1e-4)  # the 4, not 7


@requires_db
def test_news_heat_z_quiet_is_negative_and_busy_is_clipped():
    with database.get_conn() as conn:
        _seed_articles(conn, _baseline_times(_ONES_THEN_THREES), "base")
        assert news.news_heat_z(conn, _HEAT_NOW) == pytest.approx(-_Z_TWO_SIGMA, abs=1e-4)  # 0 now
        _seed_articles(conn, _now_times(10), "now")
        assert news.news_heat_z(conn, _HEAT_NOW) == config.NEWS_HEAT_Z_CLIP  # 7.9 sigma -> 3.0


@requires_db
def test_news_heat_z_a_bucket_with_no_article_is_a_real_zero():
    # Zeros between the first article and now are counted, not skipped: mean 1,
    # stdev sqrt(28/27). Skipping them would leave a flat baseline of 2s (None).
    with database.get_conn() as conn:
        _seed_articles(conn, _baseline_times([0, 2] * 14), "base")
        _seed_articles(conn, _now_times(3), "now")
        z = news.news_heat_z(conn, _HEAT_NOW)
    assert z == pytest.approx(_Z_TWO_SIGMA, abs=1e-4)


@requires_db
def test_news_heat_z_is_none_with_less_than_seven_days_of_history():
    with database.get_conn() as conn:
        _seed_articles(conn, _baseline_times([1, 3] * 10), "base")  # 20 buckets = 5.25 days
        _seed_articles(conn, _now_times(4), "now")
        assert news.news_heat_z(conn, _HEAT_NOW) is None


@requires_db
def test_news_heat_z_is_none_without_spread_or_without_rows():
    with database.get_conn() as conn:
        assert news.news_heat_z(conn, _HEAT_NOW) is None  # no rows in the 30-day span
        _seed_articles(conn, _baseline_times([2] * 28), "base")
        _seed_articles(conn, _now_times(4), "now")
        assert news.news_heat_z(conn, _HEAT_NOW) is None  # every bucket identical


# --------------------------------------------------------------------------
# run_news_cycle: what it publishes, and its last-success record (Task FIX2)
# --------------------------------------------------------------------------


@contextmanager
def _no_db():
    yield None


def _quiet_cycle(monkeypatch, entries, z=1.5, db=_no_db):
    monkeypatch.setattr(news, "fetch_feed", lambda url: list(entries))
    monkeypatch.setattr(news, "persist_article", lambda conn, source, entry: True)
    monkeypatch.setattr(news, "news_heat_z", lambda conn, now_utc: z)
    monkeypatch.setattr(news.database, "get_conn", db)


_ENTRY = SimpleNamespace(title="Gold rallies", summary="", link="http://tst-news/cycle")


def test_cycle_publishes_news_heat_z_and_records_its_success(monkeypatch):
    _quiet_cycle(monkeypatch, [_ENTRY])
    now = datetime(2099, 6, 1, 12, 0, tzinfo=timezone.utc)
    summary = news.run_news_cycle(now)

    assert summary["news_heat_z"] == 1.5 and "news_heat" not in summary
    assert STATE.get_market_data("news_heat_z") == 1.5
    assert STATE.get_market_data("news") == {
        "fetched_at": now.isoformat(), "last_success_at": now.isoformat(),
    }


def test_a_cycle_that_reaches_no_feed_keeps_the_prior_success_time(monkeypatch):
    first = datetime(2099, 6, 1, 12, 0, tzinfo=timezone.utc)
    later = first + timedelta(minutes=15)
    _quiet_cycle(monkeypatch, [_ENTRY])
    news.run_news_cycle(first)
    _quiet_cycle(monkeypatch, [])  # every feed failed or was empty
    news.run_news_cycle(later)
    assert STATE.get_market_data("news") == {
        "fetched_at": later.isoformat(), "last_success_at": first.isoformat(),
    }


def test_a_cycle_whose_database_write_fails_is_not_a_success(monkeypatch):
    @contextmanager
    def broken():
        raise RuntimeError("db down")
        yield  # pragma: no cover

    _quiet_cycle(monkeypatch, [_ENTRY], db=broken)
    now = datetime(2099, 6, 1, 12, 0, tzinfo=timezone.utc)
    summary = news.run_news_cycle(now)
    assert summary["news_heat_z"] is None
    assert STATE.get_market_data("news")["last_success_at"] is None


def test_the_dead_feeds_are_gone_from_the_feed_list():
    urls = " ".join(config.NEWS_FEEDS.values())
    assert "mining.com" not in urls and "bls.gov" not in urls
    assert set(config.NEWS_FEEDS) == {"GoogleNews_Gold", "Fed", "MarketWatch"}
