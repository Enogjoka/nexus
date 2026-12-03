"""
Task P1b: the supervisor's desk-alive ping to Healthchecks.io.

Pings at most once per DESK_PING_SECONDS, only while every agent is alive or
registered and the database answers; otherwise silent. Never blocks the
supervisor; a failing ping is logged at most once an hour; the URL never
appears in a log line. No HTTP request is ever sent: healthchecks.ping is
replaced.
"""
import logging
import threading
import time

import pytest

import backend
import config

URL = "https://hc-ping.com/p1b-SECRET-uuid-desk"


def _healthy_agents(stop):
    return [
        backend.Agent("looper", lambda: stop.wait(30), backend.KIND_LOOP),
        backend.Agent("subscriber", lambda: None, backend.KIND_SUBSCRIBER),
    ]


@pytest.fixture
def stop():
    event = threading.Event()
    yield event
    event.set()


@pytest.fixture
def pings(monkeypatch):
    sent = []

    def fake_ping(url, fail=False, timeout=None):
        sent.append((url, fail, timeout))
        return True, "HTTP 200"

    monkeypatch.setattr(backend.healthchecks, "ping", fake_ping)
    monkeypatch.setattr(backend, "desk_database_answers", lambda: True)
    return sent


def _supervisor(agents, **kw):
    kw.setdefault("poll_seconds", 0)
    kw.setdefault("heartbeat_telegram_hours", 0)
    kw.setdefault("desk_ping_url", URL)
    return backend.Supervisor(agents=agents, **kw)


def _poll(sup):
    counts = sup.poll_once()
    sup.wait_desk_ping()
    return counts


def test_pings_when_healthy_then_waits_for_the_interval(stop, pings):
    sup = _supervisor(_healthy_agents(stop))
    sup.start_all()
    time.sleep(0.05)
    counts = _poll(sup)
    assert counts["dead"] == 0
    assert pings == [(URL, False, config.HEALTHCHECK_TIMEOUT_SECONDS)]

    _poll(sup)  # within the 5-minute interval: no second ping
    assert len(pings) == 1

    clock = [sup._desk_last_attempt + config.DESK_PING_SECONDS]
    sup._clock = lambda: clock[0]
    _poll(sup)  # interval elapsed: ping again
    assert len(pings) == 2
    assert config.DESK_PING_SECONDS == 300


def test_silent_when_an_agent_is_dead(stop, pings):
    def dies():
        raise RuntimeError("agent crashed")

    sup = _supervisor(_healthy_agents(stop) + [backend.Agent("dier", dies, backend.KIND_LOOP)],
                      max_restarts_per_hour=0)
    sup.start_all()
    time.sleep(0.05)
    counts = _poll(sup)
    assert counts["dead"] == 1 and "dier" in sup.given_up
    assert pings == []
    assert not sup.desk_healthy({"alive": 3, "registered": 0, "dead": 0})  # an abandoned agent stays unhealthy


def test_silent_when_the_database_does_not_answer(stop, monkeypatch):
    sent = []
    monkeypatch.setattr(backend.healthchecks, "ping", lambda *a, **k: sent.append(a) or (True, "HTTP 200"))

    def down():
        raise RuntimeError("connection refused")

    monkeypatch.setattr(backend.database, "get_conn", down)
    assert backend.desk_database_answers() is False

    sup = _supervisor(_healthy_agents(stop))
    sup.start_all()
    time.sleep(0.05)
    _poll(sup)
    assert sent == []


@pytest.mark.skipif(not config.DATABASE_URL, reason="DATABASE_URL not set")
def test_the_database_probe_answers_on_nexus_dev():
    assert backend.desk_database_answers() is True


def test_no_url_means_no_ping_thread(stop, pings):
    sup = _supervisor(_healthy_agents(stop), desk_ping_url=None)
    sup.start_all()
    _poll(sup)
    assert pings == [] and sup._desk_thread is None


def test_a_hanging_ping_never_blocks_the_supervisor(stop, monkeypatch):
    release = threading.Event()
    started = []

    def hanging_ping(url, fail=False, timeout=None):
        started.append(1)
        release.wait(10)
        return True, "HTTP 200"

    monkeypatch.setattr(backend.healthchecks, "ping", hanging_ping)
    monkeypatch.setattr(backend, "desk_database_answers", lambda: True)
    sup = _supervisor(_healthy_agents(stop), desk_ping_seconds=0)
    sup.start_all()
    try:
        t0 = time.monotonic()
        sup.poll_once()
        sup.poll_once()  # the first ping is still hanging: no second thread
        sup.poll_once()
        elapsed = time.monotonic() - t0
        time.sleep(0.05)
        assert elapsed < 1.0
        assert len(started) == 1
    finally:
        release.set()
        sup.wait_desk_ping()


def test_failed_pings_are_logged_at_most_once_an_hour_without_the_url(stop, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(backend, "desk_database_answers", lambda: True)
    monkeypatch.setattr(backend.healthchecks, "ping", lambda url, fail=False, timeout=None: (False, "URLError (gaierror)"))
    sup = _supervisor(_healthy_agents(stop))
    clock = [1000.0]
    sup._clock = lambda: clock[0]

    for _ in range(5):
        assert sup._desk_ping_once() is False
        clock[0] += 60
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "desk ping" in r.getMessage()]
    assert len(warnings) == 1

    clock[0] = 1000.0 + config.DESK_PING_FAIL_LOG_SECONDS
    sup._desk_ping_once()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "desk ping" in r.getMessage()]
    assert len(warnings) == 2
    assert config.DESK_PING_FAIL_LOG_SECONDS == 3600

    monkeypatch.setattr(backend.healthchecks, "ping", lambda url, fail=False, timeout=None: (True, "HTTP 200"))
    assert sup._desk_ping_once() is True
    assert "delivered again" in caplog.text
    assert URL not in caplog.text and "SECRET" not in caplog.text


def test_the_real_ping_failure_path_logs_no_url(stop, monkeypatch, caplog):
    """The whole chain, with urllib failing on a message that quotes the URL."""
    import urllib.error

    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(backend, "desk_database_answers", lambda: True)

    def urlopen(request, timeout=None):
        raise urllib.error.URLError(f"cannot reach {request.full_url}")

    monkeypatch.setattr(backend.healthchecks.urllib.request, "urlopen", urlopen)
    sup = _supervisor(_healthy_agents(stop))
    sup.start_all()
    _poll(sup)
    assert "desk ping: not delivered" in caplog.text
    assert URL not in caplog.text and "SECRET" not in caplog.text


@pytest.mark.parametrize("url, expected", [
    (URL, "healthchecks: desk-alive ping on (every 300s while healthy)"),
    (None, "healthchecks: HC_PING_DESK not set; no desk-alive ping"),
])
def test_main_logs_one_info_line_about_the_desk_ping(monkeypatch, caplog, url, expected):
    caplog.set_level(logging.DEBUG)

    class _Log:
        def start_writer(self):
            pass

    built = {}

    class _Sup:
        def __init__(self, **kw):
            built.update(kw)

        def request_stop(self, *a):
            pass

        def start_all(self):
            pass

        def run(self):
            pass

    monkeypatch.setattr(backend.config, "HC_PING_DESK", url)
    monkeypatch.setattr(backend, "configure_logging", lambda: None)
    monkeypatch.setattr(backend, "attach_agent_log", lambda: _Log())
    monkeypatch.setattr(backend, "detach_agent_log", lambda handler: None)
    monkeypatch.setattr(backend, "boot_database", lambda: [])
    monkeypatch.setattr(backend, "build_execution_stack", lambda: None)
    monkeypatch.setattr(backend, "Supervisor", _Sup)
    monkeypatch.setattr(backend.signal, "signal", lambda *a: None)

    assert backend.main() == 0
    lines = [r.getMessage() for r in caplog.records if r.name == "backend" and "healthchecks:" in r.getMessage()]
    assert lines == [expected]
    assert built["desk_ping_url"] == url
    assert "SECRET" not in caplog.text


def test_ping_urls_are_redacted_from_the_agent_log(monkeypatch):
    for name in ("HC_PING_DESK", "HC_PING_BACKUP", "HC_PING_RESTORE"):
        assert name in backend.AGENT_LOG_SECRET_NAMES
    secrets = backend.collect_secrets({"HC_PING_DESK": URL})
    assert URL in secrets
