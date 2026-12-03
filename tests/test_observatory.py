"""
Tests for the Observatory (Task O2): a separate, read-only API process.

Two database identities are used, deliberately:
  * the OWNER (DATABASE_URL = nexus_dev) seeds rows and removes them by id;
  * the read-only `observatory` role is the only identity the observatory code
    ever connects as. Tests needing it skip with a pointer to
    ops/dev/local_readonly_roles.sql when the role does not exist.
No network: the API is exercised through FastAPI's TestClient. The log tests of
Task O2c also run a real uvicorn on loopback, because TestClient never runs
uvicorn's logging.
"""
import ast
import base64
import contextlib
import http.client
import io
import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import psycopg2
import psycopg2.errors
import psycopg2.extensions
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from observatory import queries
from observatory import api as api_module
from observatory.api import RedactSecrets, WsTickets, build_app, redact_secrets
from observatory.db import DatabaseUnavailable, ReadOnlyDB, jsonable
from observatory.events import Projector
from observatory.settings import MIN_TOKEN_LENGTH, Settings, SettingsError, load_settings

REPO = Path(__file__).resolve().parent.parent
PACKAGE = REPO / "observatory"
PACKAGE_FILES = sorted(PACKAGE.glob("*.py"))

TOKEN = "test-token-" + "x" * 32  # a test fixture, not a secret
AUTH = {"Authorization": f"Bearer {TOKEN}"}
SETTINGS = Settings(database_url="dbname=unused", token=TOKEN)

OWNER_URL = os.environ.get("DATABASE_URL", "")


def _observatory_dsn() -> str:
    explicit = os.environ.get("OBSERVATORY_TEST_DATABASE_URL")
    if explicit:
        return explicit
    params = psycopg2.extensions.parse_dsn(OWNER_URL)
    params.pop("password", None)
    params["user"] = "observatory"
    return psycopg2.extensions.make_dsn(**params)


@pytest.fixture(scope="module")
def owner():
    if not OWNER_URL:
        pytest.skip("DATABASE_URL not set")
    conn = psycopg2.connect(OWNER_URL)
    conn.autocommit = True
    yield conn
    conn.close()


@pytest.fixture(scope="module")
def obs_dsn(owner):
    with owner.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = 'observatory'")
        if cur.fetchone() is None:
            pytest.skip("observatory role missing: run ops/dev/local_readonly_roles.sql")
    return _observatory_dsn()


@pytest.fixture
def obs_db(obs_dsn):
    db = ReadOnlyDB(obs_dsn)
    yield db
    db.close()


class Seeder:
    """Owner-side inserts, each remembered and removed by id afterwards."""

    def __init__(self, conn):
        self.conn = conn
        self.created = []  # (table, id)

    def add(self, table, **values):
        columns = ", ".join(values)
        marks = ", ".join(["%s"] * len(values))
        params = [json.dumps(v) if isinstance(v, (dict, list)) and table != "doctrines" else v for v in values.values()]
        with self.conn.cursor() as cur:
            cur.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks}) RETURNING id", params)
            row_id = cur.fetchone()[0]
        self.created.append((table, row_id))
        return row_id

    def set(self, table, row_id, **values):
        assignments = ", ".join(f"{k} = %s" for k in values)
        with self.conn.cursor() as cur:
            cur.execute(f"UPDATE {table} SET {assignments} WHERE id = %s", [*values.values(), row_id])

    def cleanup(self):
        with self.conn.cursor() as cur:
            for table, row_id in reversed(self.created):
                cur.execute(f"DELETE FROM {table} WHERE id = %s", (row_id,))


@pytest.fixture
def seed(owner):
    seeder = Seeder(owner)
    yield seeder
    seeder.cleanup()


def _doctrine(seed, ts, bias="BOTH", source="FABLE", raw="{}", horizon=30, swing=True):
    return seed.add(
        "doctrines", ts=ts, bias=bias, conviction=5, risk_multiplier=1.0, enabled_pods=[],
        swing_signals_allowed=swing, review_horizon_min=horizon, source=source, raw_response=raw,
    )


def _signal(seed, ts, direction="LONG", status="PENDING", symbol="TST_OBS", **extra):
    return seed.add(
        "signals", ts=ts, symbol=symbol, direction=direction, status=status, grade="A",
        confidence=80, prices={"entry": 4100.0, "stop": 4090.0, "tp1": 4115.0, "tp2": 4130.0},
        thesis="observatory test", **extra,
    )


RULES = [
    "RULE0_ENTRY_DRIFT", "RULE1_EVENT_BLOCK", "RULE2_RSI_EXTREME", "RULE3_REGIME_CONFLICT",
    "RULE4_VOLATILE_CAP", "RULE5_MACRO_DIVERGENCE", "RULE6_RR_FLOOR", "RULE7_CONFIDENCE_FLOOR",
]


# ==========================================================================
# isolation: no repo imports, no write SQL, read-only role
# ==========================================================================


def _repo_top_level_modules():
    names = set()
    for path in REPO.iterdir():
        if path.name.startswith(".") or path.name == "observatory":
            continue
        if path.is_dir() and any(path.glob("*.py")):
            names.add(path.name)
        elif path.suffix == ".py":
            names.add(path.stem)
    return names


def test_observatory_imports_nothing_from_the_repo():
    forbidden = _repo_top_level_modules()
    # The guard is only meaningful if it knows the trading packages.
    assert {"config", "core", "ai", "risk", "exec_", "sensors", "fusion", "data", "ops", "link"} <= forbidden
    assert PACKAGE_FILES, "observatory package not found"

    offenders = []
    for path in PACKAGE_FILES:
        source = path.read_text()
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                roots = [(node.module or "").split(".")[0]]
            else:
                continue
            offenders += [f"{path.name}:{node.lineno} imports {r}" for r in roots if r in forbidden]
        assert "__import__" not in source and "import_module" not in source, path.name
    assert offenders == []


def test_importing_the_observatory_loads_no_trading_module():
    # A fresh interpreter with the repo on sys.path: any transitive import of a
    # trading module would succeed here, so its absence proves there is none.
    forbidden = sorted(_repo_top_level_modules())
    code = (
        "import sys, observatory.api, observatory.events, observatory.queries;"
        f"bad = sorted({{m.split('.')[0] for m in sys.modules}} & set({forbidden!r}));"
        "print(','.join(bad))"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_no_write_sql_anywhere_in_the_package():
    pattern = re.compile(r"\b(INSERT|UPDATE|DELETE|CREATE|DROP|ALTER|TRUNCATE|GRANT|REVOKE)\b", re.IGNORECASE)
    hits = [
        f"{path.name}:{lineno}: {line.strip()}"
        for path in PACKAGE_FILES
        for lineno, line in enumerate(path.read_text().splitlines(), 1)
        if pattern.search(line)
    ]
    assert hits == []


def test_a_real_write_through_the_observatory_role_fails(owner, obs_dsn, obs_db):
    with owner.cursor() as cur:
        cur.execute("SELECT count(1) FROM kernel_events")
        before = cur.fetchone()[0]

    # 1. Through the observatory's own connection: the session is read-only.
    with pytest.raises(psycopg2.Error):
        obs_db.rows("INSERT INTO kernel_events (ts, breaker, action, reason) VALUES (now(), 'T', 'T', 'T') RETURNING id")

    # 2. The role itself, with the read-only session default switched OFF:
    #    only the missing privilege stands in the way — and it does.
    raw = psycopg2.connect(obs_dsn, options="-c default_transaction_read_only=off")
    try:
        with raw.cursor() as cur:
            cur.execute("SHOW default_transaction_read_only")
            assert cur.fetchone()[0] == "off"
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cur.execute("INSERT INTO kernel_events (ts, breaker, action, reason) VALUES (now(), 'T', 'T', 'T')")
    finally:
        raw.rollback()
        raw.close()

    with owner.cursor() as cur:
        cur.execute("SELECT count(1) FROM kernel_events")
        assert cur.fetchone()[0] == before


def test_every_session_is_read_only_with_timeouts(obs_db):
    row = obs_db.one(
        "SELECT current_user AS who, current_setting('default_transaction_read_only') AS ro, "
        "current_setting('statement_timeout') AS st, current_setting('TimeZone') AS tz LIMIT 1"
    )
    assert row == {"who": "observatory", "ro": "on", "st": "5s", "tz": "UTC"}


class RecordingDB:
    """Wraps a ReadOnlyDB and records every statement the observatory runs."""

    def __init__(self, inner):
        self.inner = inner
        self.statements = []

    def rows(self, sql, params=()):
        self.statements.append(sql)
        return self.inner.rows(sql, params)

    def one(self, sql, params=()):
        found = self.rows(sql, params)
        return found[0] if found else None

    def table_exists(self, table):
        return ReadOnlyDB.table_exists(self, table)


def test_every_statement_is_a_bounded_select(obs_db):
    db = RecordingDB(obs_db)
    now = datetime.now(timezone.utc)
    queries.state(db, now)
    queries.freshness(db, now)
    queries.trades(db, now, 7)
    queries.trace_signal(db, 1)
    queries.candles(db, now, "1h", 3)
    for window in queries.WINDOWS:
        queries.perf(db, now, window)
    queries.heartbeats(db, now, 60)
    projector = Projector(db, backfill_per_table=2)
    projector.poll_once()
    assert db.statements
    for sql in db.statements:
        assert sql.lstrip().upper().startswith("SELECT"), sql
        assert re.search(r"\bLIMIT\b", sql), sql


# ==========================================================================
# settings
# ==========================================================================


@pytest.mark.parametrize(
    "env, missing",
    [
        ({}, "OBSERVATORY_DATABASE_URL, OBSERVATORY_TOKEN"),
        ({"OBSERVATORY_TOKEN": TOKEN}, "OBSERVATORY_DATABASE_URL"),
        ({"OBSERVATORY_DATABASE_URL": "dbname=x"}, "OBSERVATORY_TOKEN"),
        ({"OBSERVATORY_DATABASE_URL": "  ", "OBSERVATORY_TOKEN": TOKEN}, "OBSERVATORY_DATABASE_URL"),
    ],
)
def test_settings_refuse_to_start_without_db_url_or_token(env, missing):
    with pytest.raises(SettingsError) as info:
        load_settings(env)
    assert f"missing {missing}" in str(info.value)
    assert "no observatory" in str(info.value)


def test_settings_reject_a_short_token_and_a_bad_port():
    with pytest.raises(SettingsError, match="shorter than"):
        load_settings({"OBSERVATORY_DATABASE_URL": "dbname=x", "OBSERVATORY_TOKEN": "a" * (MIN_TOKEN_LENGTH - 1)})
    with pytest.raises(SettingsError, match="not an integer"):
        load_settings({"OBSERVATORY_DATABASE_URL": "dbname=x", "OBSERVATORY_TOKEN": TOKEN, "OBSERVATORY_PORT": "http"})


def test_settings_defaults_and_secrets_stay_out_of_repr():
    settings = load_settings({"OBSERVATORY_DATABASE_URL": "postgresql://observatory:pw@/nexus", "OBSERVATORY_TOKEN": TOKEN})
    assert (settings.bind, settings.port) == ("127.0.0.1", 8787)
    assert TOKEN not in repr(settings) and "pw" not in repr(settings)


def test_build_app_refuses_without_settings(monkeypatch):
    monkeypatch.delenv("OBSERVATORY_DATABASE_URL", raising=False)
    monkeypatch.delenv("OBSERVATORY_TOKEN", raising=False)
    with pytest.raises(SettingsError):
        build_app()


def test_main_exits_2_with_a_clear_message(monkeypatch, capsys):
    from observatory import api

    monkeypatch.delenv("OBSERVATORY_DATABASE_URL", raising=False)
    monkeypatch.delenv("OBSERVATORY_TOKEN", raising=False)
    assert api.main() == 2
    assert "refusing to start" in capsys.readouterr().err


# ==========================================================================
# auth and methods (no database needed: rejected before any query)
# ==========================================================================


def _offline_app():
    offline = ReadOnlyDB("dbname=never_opened")
    return build_app(SETTINGS, db=offline, projector=Projector(offline), start_projector=False)


def _api_paths(app):
    # Every route on the token-protected router, plus a check that nothing
    # else under /api/v1 is mounted directly on the app except health.
    paths = sorted(route.path.replace("{signal_id}", "1") for route in app.state.api_router.routes)
    direct = [r.path for r in app.routes if getattr(r, "path", None) and r.path.startswith("/api/")]
    assert direct == ["/api/v1/health"]
    assert paths == [
        "/api/v1/candles", "/api/v1/events", "/api/v1/heartbeats", "/api/v1/perf",
        "/api/v1/state", "/api/v1/trace/signal/1", "/api/v1/trades", "/api/v1/ws-ticket",
    ]
    return paths


def test_every_api_route_needs_the_token():
    app = _offline_app()
    client = TestClient(app)
    for path in _api_paths(app):
        assert client.get(path).status_code == 401, path
        assert client.get(path, headers={"Authorization": "Bearer wrong-token-" + "y" * 30}).status_code == 401, path
        assert client.get(path, headers={"Authorization": TOKEN}).status_code == 401, path  # no scheme
        assert client.get(f"{path}?token={TOKEN}").status_code == 401, path  # a query token is never accepted


def test_health_needs_no_token():
    client = TestClient(_offline_app())
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True and "projector_lag_s" in body


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_every_non_get_request_is_405(method):
    app = _offline_app()
    client = TestClient(app)
    for path in _api_paths(app) + ["/api/v1/health", "/api/v1/nope", "/"]:
        for headers in ({}, AUTH):
            response = client.request(method, path, headers=headers)
            assert response.status_code == 405, (method, path)
            assert response.headers["allow"] == "GET, HEAD"


def test_docs_and_openapi_are_not_served():
    client = TestClient(_offline_app())
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path, headers=AUTH).status_code == 404


def test_websocket_needs_a_ticket():
    projector = Projector(ReadOnlyDB("dbname=never_opened"))
    projector._publish([{"ts": "2026-09-30T00:00:00+00:00", "ring": 2, "agent": "validator",
                         "event_type": "validator_wait", "severity": "warn", "correlation_id": None,
                         "trade_id": None, "summary": "RULE0 ENTRY_DRIFT: WAIT", "payload": {}}])
    app = build_app(SETTINGS, db=ReadOnlyDB("dbname=never_opened"), projector=projector, start_projector=False)
    client = TestClient(app)

    for url, headers in (
        ("/ws/events?since_id=0", {}),
        ("/ws/events?since_id=0&token=wrong-" + "z" * 30, {}),
        (f"/ws/events?since_id=0&token={TOKEN}", {}),  # the right token no longer opens it
        ("/ws/events?since_id=0", AUTH),               # nor does the bearer header
    ):
        with pytest.raises(WebSocketDisconnect) as info:
            with client.websocket_connect(url, headers=headers) as ws:
                ws.receive_json()
        assert info.value.code == 4401

    ticket = client.get("/api/v1/ws-ticket", headers=AUTH).json()["ticket"]
    with client.websocket_connect(f"/ws/events?since_id=0&ticket={ticket}") as ws:
        event = ws.receive_json()
        assert event["summary"] == "RULE0 ENTRY_DRIFT: WAIT" and event["id"] == 1


# ==========================================================================
# JSON safety
# ==========================================================================


def test_jsonable_handles_decimal_datetime_and_friends():
    plus_two = timezone(timedelta(hours=2))
    value = {
        "price": Decimal("4409.85"),
        "nan": Decimal("NaN"),
        "inf": float("inf"),
        "aware": datetime(2026, 9, 30, 14, 0, tzinfo=plus_two),
        "naive": datetime(2026, 9, 30, 12, 0),
        "day": date(2026, 9, 30),
        "span": timedelta(minutes=2),
        "nested": [Decimal("1.5"), {"x": Decimal("2")}],
        "pods": {"S2", "S1"},
    }
    out = jsonable(value)
    assert out == {
        "price": 4409.85,
        "nan": None,
        "inf": None,
        "aware": "2026-09-30T12:00:00+00:00",
        "naive": "2026-09-30T12:00:00+00:00",
        "day": "2026-09-30",
        "span": 120.0,
        "nested": [1.5, {"x": 2.0}],
        "pods": ["S1", "S2"],
    }
    json.dumps(out)  # must not raise


def test_database_values_arrive_json_safe(obs_db):
    row = obs_db.one("SELECT 1.25::numeric AS n, timestamptz '2026-09-30 14:00+02' AS t, ARRAY[1.5::numeric] AS a LIMIT 1")
    assert row == {"n": 1.25, "t": "2026-09-30T12:00:00+00:00", "a": [1.5]}
    json.dumps(row)


# ==========================================================================
# trace
# ==========================================================================


def test_trace_signal_joins_validator_rows_and_doctrine_in_force(obs_db, seed):
    t = datetime(2001, 2, 3, 4, 5, 6, 789000, tzinfo=timezone.utc)  # a quiet, unique instant
    in_force = _doctrine(seed, t - timedelta(minutes=5))
    _doctrine(seed, t + timedelta(minutes=1), bias="FLAT", swing=False)  # after the signal: not in force
    signal_id = _signal(seed, t)
    for rule in RULES:
        seed.add("validator_log", ts=t, symbol="TST_OBS", rule_name=rule, rule_result="PASS", details={"warnings": []})
    seed.add("validator_log", ts=t + timedelta(seconds=1), symbol="TST_OBS", rule_name="RULE0_ENTRY_DRIFT",
             rule_result="WAIT", details={"warnings": ["ENTRY_DRIFT"]})  # another cycle
    orphan_id = _signal(seed, t + timedelta(minutes=10))  # F-40: no validator rows at all

    trace = queries.trace_signal(obs_db, signal_id)
    assert trace["signal"]["id"] == signal_id
    assert trace["correlation"] == {"key": "ts", "value": t.isoformat()}
    assert [v["rule_name"] for v in trace["validator"]] == RULES
    assert all(v["ts"] == t.isoformat() for v in trace["validator"])
    assert trace["doctrine_in_force"]["id"] == in_force
    assert trace["doctrine_in_force"]["expired"] is False
    assert trace["kernel_events"] is None and "kernel_events" in trace["missing"]
    assert "validator" not in trace["missing"]

    orphan = queries.trace_signal(obs_db, orphan_id)
    assert orphan["validator"] is None
    assert "F-40" in orphan["missing"]["validator"]
    assert orphan["doctrine_in_force"]["id"] != in_force  # the later FLAT doctrine
    assert orphan["doctrine_in_force"]["bias"] == "FLAT"

    assert queries.trace_signal(obs_db, -1) is None

    app = build_app(SETTINGS, db=obs_db, projector=Projector(obs_db), start_projector=False)
    client = TestClient(app)
    response = client.get(f"/api/v1/trace/signal/{orphan_id}", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["validator"] is None
    assert client.get("/api/v1/trace/signal/-1", headers=AUTH).status_code == 404


# ==========================================================================
# perf
# ==========================================================================


def test_perf_reports_rows_and_decisions_with_wilson_bounds(obs_db, seed):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    bar = lambda hours: (now - timedelta(hours=hours)).replace(minute=0, second=0)  # noqa: E731
    recent, old = now - timedelta(hours=2), now - timedelta(days=3)
    closed = [
        # bar A, LONG x2: one decision, mean -1.0 -> loss
        (bar(10), "LONG", "STOPPED", -1.0, recent),
        (bar(10), "LONG", "STOPPED", -1.0, recent),
        # bar B, SHORT x2: one decision, mean +1.0 -> win
        (bar(8), "SHORT", "TP2", 3.0, recent),
        (bar(8), "SHORT", "STOPPED", -1.0, recent),
        # bar C, SHORT x1: one decision, +0.75 -> win
        (bar(6), "SHORT", "BE", 0.75, recent),
        # bar D, LONG x1, closed three days ago: only in "week"
        (bar(80), "LONG", "TP2", 3.0, old),
    ]
    for filled_at, direction, status, r, closed_at in closed:
        _signal(seed, filled_at - timedelta(minutes=30), direction=direction, status=status,
                filled_at=filled_at, outcome_r=r, outcome_ts=closed_at)
    _signal(seed, now - timedelta(hours=3), status="EXPIRED", outcome_ts=now - timedelta(hours=1))

    day = queries.perf(obs_db, now, "day", symbol="TST_OBS")["swing"]
    # Hand-computed: rows 5, wins 2 (3.0, 0.75), R sum -1-1+3-1+0.75 = 0.75.
    assert day["rows"]["n"] == 5
    assert day["rows"]["wins"] == 2
    assert day["rows"]["r_sum"] == pytest.approx(0.75)
    assert day["rows"]["win_rate"] == pytest.approx(0.4)
    assert day["rows"]["wilson95"] == pytest.approx([0.117618, 0.769280], abs=1e-5)
    # Decisions A(-1.0), B(+1.0), C(+0.75): 3, wins 2, sum 0.75.
    assert day["decisions"]["n"] == 3
    assert day["decisions"]["wins"] == 2
    assert day["decisions"]["r_sum"] == pytest.approx(0.75)
    assert day["decisions"]["wilson95"] == pytest.approx([0.207655, 0.938510], abs=1e-5)
    assert day["statistically_meaningful"] is False
    assert "not statistically meaningful" in day["note"]
    assert day["expired_unfilled"] == 1

    week = queries.perf(obs_db, now, "week", symbol="TST_OBS")["swing"]
    assert (week["rows"]["n"], week["rows"]["wins"]) == (6, 3)
    assert week["rows"]["r_sum"] == pytest.approx(3.75)
    assert week["rows"]["wilson95"] == pytest.approx([0.187613, 0.812387], abs=1e-5)
    assert (week["decisions"]["n"], week["decisions"]["wins"]) == (4, 3)
    assert week["decisions"]["wilson95"] == pytest.approx([0.300636, 0.954414], abs=1e-5)


def test_wilson_edge_cases():
    assert queries.wilson(0, 0) == (None, None)
    low, high = queries.wilson(0, 10)
    assert low == pytest.approx(0.0, abs=1e-12) and 0 < high < 0.35


# ==========================================================================
# events
# ==========================================================================


def _seed_cycle(seed, t):
    v1 = seed.add("validator_log", ts=t, symbol="TST_OBS", rule_name="RULE0_ENTRY_DRIFT",
                  rule_result="WAIT", details={"warnings": ["ENTRY_DRIFT"]})
    v2 = seed.add("validator_log", ts=t, symbol="TST_OBS", rule_name="RULE1_EVENT_BLOCK",
                  rule_result="WAIT", details={"fix_time": "15:00", "fix_blocked": True})
    d = _doctrine(seed, t + timedelta(seconds=1), bias="FLAT", source="PARSE_FALLBACK", raw=None, swing=False,
                  horizon=15)
    s = _signal(seed, t)  # a real cycle stamps its signal with the validator rows' ts
    return v1, v2, d, s


def test_projector_normalizes_new_rows_in_order_and_advances_watermarks(obs_db, seed):
    projector = Projector(obs_db, backfill_per_table=0)
    projector.prime()
    start_id = projector.last_event_id()

    t = datetime(2001, 3, 4, 5, 6, 7, tzinfo=timezone.utc)
    v1, v2, d, s = _seed_cycle(seed, t)
    assert projector.poll_once() == 4

    events = projector.events(since_id=start_id)
    assert [(e["payload"]["table"], e["payload"]["row_id"]) for e in events] == [
        ("validator_log", v1), ("validator_log", v2), ("doctrines", d), ("signals", s),
    ]
    assert [e["id"] for e in events] == list(range(start_id + 1, start_id + 5))
    keys = {"id", "ts", "ring", "agent", "event_type", "severity", "correlation_id", "trade_id", "summary", "payload"}
    assert all(set(e) == keys for e in events)

    wait, fix, doctrine, signal = events
    assert wait["summary"] == "RULE0 ENTRY_DRIFT: WAIT — ENTRY_DRIFT"
    assert (wait["ring"], wait["agent"], wait["severity"]) == (2, "validator", "warn")
    assert wait["correlation_id"] == f"cycle:{t.isoformat()}"
    assert fix["summary"] == "RULE1 EVENT_BLOCK: WAIT — London fix 15:00 blackout"
    assert (doctrine["event_type"], doctrine["severity"]) == ("doctrine_fallback", "error")
    assert doctrine["payload"]["api_failed"] is True  # F-37
    assert (signal["event_type"], signal["trade_id"], signal["ring"]) == ("signal_persisted", f"signal:{s}", 2)
    assert signal["correlation_id"] == wait["correlation_id"]  # same cycle

    assert projector.watermarks["validator_log"] == v2
    assert projector.watermarks["doctrines"] == d
    assert projector.watermarks["signals"] == s
    assert projector.poll_once() == 0  # nothing new, nothing repeated

    # Signals change in place: the projector diffs their status.
    seed.set("signals", s, status="OPEN", filled_at=t.replace(minute=0, second=0))
    assert projector.poll_once() == 1
    filled = projector.events(since_id=start_id + 4)[0]
    assert (filled["event_type"], filled["ring"], filled["agent"]) == ("signal_filled", 1, "paper_engine")
    seed.set("signals", s, status="STOPPED", outcome_r=-1.0, outcome_ts=t + timedelta(hours=2))
    assert projector.poll_once() == 1
    stopped = projector.events(since_id=start_id + 5)[0]
    assert (stopped["event_type"], stopped["severity"]) == ("signal_closed", "warn")
    assert stopped["summary"] == f"Signal #{s} LONG closed STOPPED: -1.00R"
    assert s not in projector.active_signals


def test_event_filters_ring_severity_and_limit():
    projector = Projector(ReadOnlyDB("dbname=never_opened"))
    base = {"ts": None, "agent": "x", "event_type": "x", "correlation_id": None, "trade_id": None,
            "summary": "x", "payload": {}}
    projector._publish([
        {**base, "ring": 2, "severity": "debug"},
        {**base, "ring": 2, "severity": "warn"},
        {**base, "ring": 0, "severity": "critical"},
        {**base, "ring": 1, "severity": "info"},
    ])
    assert [e["id"] for e in projector.events(severity="warn")] == [2, 3]
    assert [e["id"] for e in projector.events(ring=2)] == [1, 2]
    assert [e["id"] for e in projector.events(since_id=2)] == [3, 4]
    assert [e["id"] for e in projector.events(limit=1)] == [1]


class FlakyDB:
    """A real read-only DB that fails on demand for statements naming a table."""

    def __init__(self, inner):
        self.inner = inner
        self.fail_on = None

    def rows(self, sql, params=()):
        if self.fail_on and f"FROM {self.fail_on}" in sql:
            raise DatabaseUnavailable("simulated outage")
        return self.inner.rows(sql, params)

    def one(self, sql, params=()):
        found = self.rows(sql, params)
        return found[0] if found else None

    def table_exists(self, table):
        return self.inner.table_exists(table)


def test_a_db_failure_mid_poll_backs_off_and_loses_nothing(obs_db, seed):
    flaky = FlakyDB(obs_db)
    projector = Projector(flaky, backfill_per_table=0)
    projector.prime()
    start_id = projector.last_event_id()

    v1, v2, d, s = _seed_cycle(seed, datetime(2001, 4, 5, 6, 7, 8, tzinfo=timezone.utc))
    flaky.fail_on = "doctrines"
    wait = projector.step()  # must not raise
    assert projector.state == "backoff" and wait >= projector.poll_seconds
    assert "DatabaseUnavailable" in projector.last_error
    # validator_log was read before the failure; its watermark moved, nothing after it did.
    assert [e["payload"]["row_id"] for e in projector.events(since_id=start_id)] == [v1, v2]
    assert projector.watermarks["doctrines"] < d

    second_wait = projector.step()
    assert second_wait > wait  # exponential backoff

    flaky.fail_on = None
    assert projector.step() == projector.poll_seconds
    assert projector.state == "running"
    assert [e["payload"]["row_id"] for e in projector.events(since_id=start_id)] == [v1, v2, d, s]


def test_run_loop_survives_a_dead_database():
    projector = Projector(ReadOnlyDB("host=127.0.0.1 port=1 dbname=nowhere connect_timeout=1"), poll_seconds=0.05)
    stop = threading.Event()
    thread = threading.Thread(target=projector.run, args=(stop,), daemon=True)
    thread.start()
    time.sleep(0.5)
    assert thread.is_alive()  # the loop is backing off, not dead
    assert projector.state == "backoff"
    stop.set()
    thread.join(timeout=35)
    assert not thread.is_alive()
    assert projector.state == "stopped"


def test_heartbeat_rows_become_events_only_when_they_change():
    projector = Projector(ReadOnlyDB("dbname=never_opened"))
    row = {"id": 1, "ts": "2026-09-30T12:00:00+00:00", "stage": "PAPER", "alive": 10, "registered": 6,
           "dead": 0, "doctrine_bias": "FLAT", "doctrine_source": "FABLE", "sensors": {}}
    assert projector._normalize("ops_heartbeats", row)["event_type"] == "heartbeat"
    assert projector._normalize("ops_heartbeats", {**row, "id": 2}) is None
    changed = projector._normalize("ops_heartbeats", {**row, "id": 3, "dead": 1})
    assert changed["severity"] == "error"
    assert projector.heartbeats_absorbed == 1


# ==========================================================================
# endpoints against the real read-only role
# ==========================================================================


def test_endpoints_answer_through_the_read_only_role(obs_db):
    app = build_app(SETTINGS, db=obs_db, projector=Projector(obs_db, backfill_per_table=5), start_projector=False)
    client = TestClient(app)

    state = client.get("/api/v1/state", headers=AUTH).json()
    assert state["kill_switch"]["state"] == "unknown"
    assert "flag file" in state["kill_switch"]["note"]
    assert {"stage", "doctrine", "heartbeat", "freshness", "missing"} <= set(state)

    trades = client.get("/api/v1/trades?days=7", headers=AUTH).json()
    assert set(trades) >= {"swing", "router", "notes"}
    assert "F-39" in trades["notes"]["bar_time"]

    perf = client.get("/api/v1/perf?window=all", headers=AUTH).json()
    assert {"rows", "decisions", "statistically_meaningful"} <= set(perf["swing"])

    assert client.get("/api/v1/candles?tf=1h&days=2", headers=AUTH).status_code == 200
    assert client.get("/api/v1/candles?tf=5m", headers=AUTH).status_code == 422
    assert client.get("/api/v1/perf?window=month", headers=AUTH).status_code == 422
    assert client.get("/api/v1/heartbeats?minutes=30", headers=AUTH).status_code == 200

    app.state.projector.poll_once()
    events = client.get("/api/v1/events?limit=5", headers=AUTH).json()
    assert events["count"] <= 5 and events["epoch"]


def test_missing_heartbeat_table_is_reported_not_raised():
    class NoHeartbeats:
        def table_exists(self, table):
            return False

    out = queries.heartbeats(NoHeartbeats(), datetime.now(timezone.utc), 60)
    assert out["rows"] is None and "migration 017" in out["missing"]


# ==========================================================================
# Task O3 — the static web app shell served by the API
# ==========================================================================

STATIC = PACKAGE / "static"
TEXT_SUFFIXES = {".html", ".js", ".css", ".txt", ".json", ".webmanifest", ".svg"}


def _static_client():
    return TestClient(_offline_app())


def test_the_web_build_is_committed():
    for name in ("index.html", "agents.html", "trades.html", "404.html", "manifest.webmanifest",
                 "icons/icon-192.png", "icons/icon-512.png", "apple-touch-icon.png"):
        assert (STATIC / name).is_file(), name


@pytest.mark.parametrize("path", ["/", "/agents", "/trades"])
def test_the_shell_loads_without_a_token(path):
    response = _static_client().get(path)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "<html" in response.text
    assert response.headers["cache-control"] == "no-store"
    csp = response.headers["content-security-policy"]
    assert "connect-src 'self'" in csp and "worker-src 'none'" in csp


def test_api_routes_still_need_the_token_next_to_the_shell():
    client = _static_client()
    for path in ("/api/v1/state", "/api/v1/trades", "/api/v1/events", "/api/v1/perf"):
        response = client.get(path)
        assert response.status_code == 401, path
        assert response.headers["content-type"].startswith("application/json"), path


@pytest.mark.parametrize("path", ["/api", "/api/", "/api/v1/nope", "/api/v2/state", "/ws", "/ws/events", "/ws/other"])
def test_api_and_ws_paths_are_never_shadowed_by_the_shell(path):
    response = _static_client().get(path)
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert "<html" not in response.text


def test_the_websocket_still_answers_behind_the_shell():
    projector = Projector(ReadOnlyDB("dbname=never_opened"))
    projector._publish([{"ts": None, "ring": 0, "agent": "kernel", "event_type": "kernel_deny", "severity": "error",
                         "correlation_id": None, "trade_id": None, "summary": "Kernel DENY", "payload": {}}])
    app = build_app(SETTINGS, db=ReadOnlyDB("dbname=never_opened"), projector=projector, start_projector=False)
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/events") as ws:
            ws.receive_json()
    ticket = client.get("/api/v1/ws-ticket", headers=AUTH).json()["ticket"]
    with client.websocket_connect(f"/ws/events?since_id=0&ticket={ticket}") as ws:
        assert ws.receive_json()["summary"] == "Kernel DENY"


def test_assets_manifest_and_route_payloads_are_served():
    client = _static_client()
    chunk = next((STATIC / "_next" / "static" / "chunks").glob("*.js"))
    response = client.get(f"/_next/static/chunks/{chunk.name}")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/javascript")
    assert "immutable" in response.headers["cache-control"]

    manifest = client.get("/manifest.webmanifest")
    assert manifest.status_code == 200
    assert manifest.headers["content-type"].startswith("application/manifest+json")
    body = manifest.json()
    assert body["display"] == "standalone" and body["start_url"] == "/"

    assert client.get("/agents.txt").status_code == 200  # client-side navigation payload
    assert client.get("/apple-touch-icon.png").headers["content-type"] == "image/png"


def test_unknown_paths_get_the_app_404_page():
    response = _static_client().get("/no-such-screen")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/html")


@pytest.mark.parametrize("path", ["/%2e%2e/api.py", "/..%2fapi.py", "/%2e%2e/%2e%2e/config.py", "/static/../api.py"])
def test_the_shell_cannot_escape_its_directory(path):
    response = _static_client().get(path)
    assert response.status_code == 404
    assert "def build_app" not in response.text and "import " not in response.text  # no source file leaked


def _static_text_files():
    return [p for p in STATIC.rglob("*") if p.is_file() and p.suffix in TEXT_SUFFIXES]


def test_the_build_contains_no_token_and_no_mock():
    files = _static_text_files()
    assert files, "observatory/static is empty"
    secrets_to_find = {TOKEN}
    if os.environ.get("OBSERVATORY_TOKEN"):
        secrets_to_find.add(os.environ["OBSERVATORY_TOKEN"])
    hex_run = re.compile(r"[0-9a-fA-F]{32,}")                      # openssl rand -hex / token_hex
    bearer_literal = re.compile(r"Bearer [A-Za-z0-9._~+/=-]{16,}")  # only `Bearer ${token}` is allowed
    mock = re.compile(r"\bmock", re.IGNORECASE)
    offenders = []
    for path in files:
        text = path.read_text(errors="ignore")
        name = str(path.relative_to(STATIC))
        if any(secret in text for secret in secrets_to_find):
            offenders.append(f"{name}: contains a token")
        if hex_run.search(text):
            offenders.append(f"{name}: 32+ hex characters")
        if bearer_literal.search(text):
            offenders.append(f"{name}: literal bearer credential")
        if mock.search(text):
            offenders.append(f"{name}: the word mock")
    assert offenders == []


def test_the_build_registers_no_service_worker():
    for path in _static_text_files():
        assert "serviceWorker" not in path.read_text(errors="ignore"), path.name
    assert not any(p.name in ("sw.js", "service-worker.js") for p in STATIC.rglob("*"))


# ==========================================================================
# Task O2b — the agent action log through the observatory
# ==========================================================================

O2B = "TST_O2B"


def _log(seed, ts, agent, level, message, logger_name="test", thread="pytest"):
    return seed.add("agent_log", ts=ts, agent=agent, logger=logger_name, level=level, message=message, thread=thread)


def _backend_agent_names():
    """The agent names in backend.AGENT_LOGGER_MAP, read from source (importing
    backend would import every trading module)."""
    tree = ast.parse((REPO / "backend.py").read_text())
    names = set()
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        ids = {getattr(t, "id", None) for t in targets}
        if "AGENT_LOGGER_MAP" in ids:
            names |= {v.value for v in node.value.values}
        if "AGENT_OTHER" in ids:
            names.add(node.value.value)
    return names


def test_known_agents_match_the_backend_map():
    backend_names = _backend_agent_names()
    assert "Price feed" in backend_names and "Other" in backend_names  # the parse found the map
    # Task A: the agent list is exactly the 11 live agents; the backend also names
    # the two non-agent log sources (Supervisor, Other) and nothing else.
    sources = {name for name, _ in queries.LOG_SOURCES}
    assert sources == {"Supervisor", "Other"}
    assert set(queries.KNOWN_AGENTS) | sources == backend_names
    assert len(queries.KNOWN_AGENTS) == 11
    assert all(ring in (0, 1, 2, 3) for _, ring in queries.AGENTS + queries.LOG_SOURCES)


RETIRED_NAMES = {"Basis", "Paper engine", "Router", "Position engine", "Pods", "Link", "Kernel",
                 "Validator", "Memory", "Stage"}


def test_no_retired_agent_is_named_anywhere_in_the_observatory_or_the_map():
    assert not RETIRED_NAMES & set(queries.AGENT_RING)
    assert not RETIRED_NAMES & _backend_agent_names()


def test_agents_report_status_and_list_silent_agents_as_never_seen(obs_db, seed):
    now = datetime(2001, 5, 6, 12, 0, tzinfo=timezone.utc)  # a clock with no other agent_log rows before it
    _log(seed, now - timedelta(minutes=10), "Analyst", "ERROR", f"{O2B} validator write failed")
    _log(seed, now - timedelta(minutes=40), "Analyst", "INFO", f"{O2B} validator pass")
    _log(seed, now - timedelta(minutes=30), "News", "INFO", f"{O2B} fetched 12 articles")
    _log(seed, now - timedelta(hours=3), "Calendar", "INFO", f"{O2B} calendar refreshed")
    _log(seed, now - timedelta(hours=20), "Calendar", "WARNING", f"{O2B} calendar slow")
    _log(seed, now + timedelta(minutes=5), "Telegram", "INFO", f"{O2B} after the clock: invisible")
    # Rows under retired or non-agent names (7-day retention) never reach the list.
    _log(seed, now - timedelta(minutes=5), "Pods", "INFO", f"{O2B} a retired agent's old row")
    _log(seed, now - timedelta(minutes=5), "Supervisor", "WARNING", f"{O2B} a supervisor row")

    report = queries.agents(obs_db, now)
    by_name = {a["agent"]: a for a in report["agents"]}
    assert set(by_name) == set(queries.KNOWN_AGENTS)  # silent agents listed too; nothing else

    assert by_name["Analyst"]["status"] == "failing"
    assert by_name["Analyst"]["counts_1h"] == {"ERROR": 1, "INFO": 1}
    assert by_name["Analyst"]["last_message"] == f"{O2B} validator write failed"
    assert by_name["News"]["status"] == "active"
    assert by_name["Calendar"]["status"] == "quiet"
    assert by_name["Calendar"]["counts_1h"] == {}
    assert by_name["Calendar"]["counts_24h"] == {"INFO": 1, "WARNING": 1}
    assert by_name["Calendar"]["last_ts"] == (now - timedelta(hours=3)).isoformat()
    assert by_name["Telegram"]["status"] == "never seen" and by_name["Telegram"]["last_ts"] is None
    assert by_name["Doctrine"]["status"] == "never seen"
    assert (by_name["Analyst"]["ring"], by_name["News"]["ring"], by_name["Telegram"]["ring"]) == (2, 3, 0)


def test_agent_log_pages_newest_first(obs_db, seed):
    agent = f"{O2B} pager"  # a name only this test uses
    t0 = datetime(2001, 6, 1, tzinfo=timezone.utc)
    ids = [_log(seed, t0 + timedelta(minutes=i), agent, "INFO", f"{O2B} page row {i}") for i in range(5)]

    now = datetime.now(timezone.utc)
    first = queries.agent_log(obs_db, now, agent, limit=2)
    assert [r["id"] for r in first["rows"]] == [ids[4], ids[3]]
    assert first["next_before_id"] == ids[3]
    second = queries.agent_log(obs_db, now, agent, limit=2, before_id=first["next_before_id"])
    assert [r["id"] for r in second["rows"]] == [ids[2], ids[1]]
    third = queries.agent_log(obs_db, now, agent, limit=2, before_id=second["next_before_id"])
    assert [r["id"] for r in third["rows"]] == [ids[0]]
    assert third["next_before_id"] is None

    assert queries.agent_log(obs_db, now, f"{O2B} nobody", limit=10) is None  # never used: unknown
    assert queries.agent_log(obs_db, now, f"{O2B} nobody", limit=10, before_id=5) is None  # paging does not change that
    silent = queries.agent_log(obs_db, now, "Telegram", limit=10)  # known, maybe silent: never None
    assert silent is not None
    future = _log(seed, now + timedelta(days=1), agent, "INFO", f"{O2B} from the future")
    assert future not in [r["id"] for r in queries.agent_log(obs_db, now, agent, limit=10)["rows"]]  # F-38

    client = TestClient(build_app(SETTINGS, db=obs_db, projector=Projector(obs_db), start_projector=False))
    response = client.get(f"/api/v1/agents/{agent}/log", params={"limit": 2}, headers=AUTH)
    assert response.status_code == 200
    assert [r["id"] for r in response.json()["rows"]] == [ids[4], ids[3]]
    assert client.get(f"/api/v1/agents/{O2B} nobody/log", headers=AUTH).status_code == 404
    assert client.get(f"/api/v1/agents/{O2B} nobody/log?before_id=5", headers=AUTH).status_code == 404
    assert client.get("/api/v1/agents/Kern%00el/log", headers=AUTH).status_code == 422  # NUL: 422, not 500
    assert client.get("/api/v1/agents/Macro (FRED)/log", headers=AUTH).status_code == 200
    assert client.get(f"/api/v1/agents/{agent}/log?limit=0", headers=AUTH).status_code == 422


def test_activity_filters_and_searches(obs_db, seed):
    t0 = datetime(2001, 7, 1, tzinfo=timezone.utc)
    alpha = _log(seed, t0, "Validator", "ERROR", f"{O2B} act alpha 100% done")
    beta = _log(seed, t0 + timedelta(minutes=1), "News", "INFO", f"{O2B} act beta")
    gamma = _log(seed, t0 + timedelta(minutes=2), "News", "WARNING", f"{O2B} act gamma_x")
    gamma_z = _log(seed, t0 + timedelta(minutes=3), "News", "INFO", f"{O2B} act gammaZx")
    delta = _log(seed, t0 + timedelta(minutes=4), "Calendar", "CRITICAL", f"{O2B} act delta")
    now = datetime.now(timezone.utc)

    def ids(**kw):
        return [r["id"] for r in queries.activity(obs_db, now, q=f"{O2B} act", **kw)["rows"]]

    assert ids() == [delta, gamma_z, gamma, beta, alpha]  # newest first
    assert ids(agent="News") == [gamma_z, gamma, beta]
    assert ids(level="WARNING") == [delta, gamma, alpha]  # a floor: WARNING and above
    assert ids(level="CRITICAL") == [delta]
    assert ids(since=t0 + timedelta(minutes=2)) == [delta, gamma_z, gamma]
    assert ids(limit=2) == [delta, gamma_z]
    page = queries.activity(obs_db, now, q=f"{O2B} act", limit=2)
    assert page["next_before_id"] == gamma_z
    assert ids(before_id=gamma_z) == [gamma, beta, alpha]

    def search(text):
        return [r["id"] for r in queries.activity(obs_db, now, q=text)["rows"] if r["message"].startswith(O2B)]

    assert search("100% done") == [alpha]          # % is literal
    assert search(f"{O2B} act gamma_x") == [gamma]  # _ is literal: gammaZx does not match
    assert search("tst_o2b ACT ALPHA") == [alpha]  # case-insensitive

    future = _log(seed, now + timedelta(days=1), "News", "INFO", f"{O2B} act from the future")
    assert future not in ids()  # never after `now` (F-38)

    client = TestClient(build_app(SETTINGS, db=obs_db, projector=Projector(obs_db), start_projector=False))
    response = client.get("/api/v1/activity", params={"q": f"{O2B} act", "level": "ERROR"}, headers=AUTH)
    assert response.status_code == 200
    assert [r["id"] for r in response.json()["rows"]] == [delta, alpha]
    assert client.get("/api/v1/activity?level=LOUD", headers=AUTH).status_code == 422
    assert client.get("/api/v1/activity?limit=501", headers=AUTH).status_code == 422
    assert client.get("/api/v1/activity?q=a%00b", headers=AUTH).status_code == 422
    assert client.get("/api/v1/activity?agent=a%00b", headers=AUTH).status_code == 422
    since = client.get("/api/v1/activity", params={"q": f"{O2B} act", "since": "2001-07-01T00:03:00"}, headers=AUTH)
    assert [r["id"] for r in since.json()["rows"]] == [delta, gamma_z]  # a naive time is read as UTC


def test_agents_endpoint_lists_every_known_agent(obs_db):
    client = TestClient(build_app(SETTINGS, db=obs_db, projector=Projector(obs_db), start_projector=False))
    body = client.get("/api/v1/agents", headers=AUTH).json()
    assert set(queries.KNOWN_AGENTS) <= {a["agent"] for a in body["agents"]}
    assert set(body["status_rules"]) == {"active", "quiet", "failing", "never seen"}


def test_every_protected_route_needs_the_token_and_rejects_writes():
    app = _offline_app()
    client = TestClient(app)
    paths = sorted(
        route.path.replace("{signal_id}", "1").replace("{agent}", "Telegram")
        for router in app.state.api_routers
        for route in router.routes
    )
    assert {"/api/v1/agents", "/api/v1/agents/Telegram/log", "/api/v1/activity"} <= set(paths)
    assert len(paths) == 11
    for path in paths:
        assert client.get(path).status_code == 401, path
        assert client.get(path, headers={"Authorization": "Bearer wrong-" + "q" * 30}).status_code == 401, path
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            assert client.request(method, path, headers=AUTH).status_code == 405, (method, path)


def test_agent_log_rows_become_feed_events(obs_db, seed):
    projector = Projector(obs_db, backfill_per_table=0)
    projector.prime()
    start = projector.last_event_id()
    t0 = datetime(2001, 8, 1, tzinfo=timezone.utc)
    news = _log(seed, t0, "News", "INFO", f"{O2B} fetched 12 articles", logger_name="sensors.news", thread="nexus-news")
    _log(seed, t0, "Supervisor", "INFO", f"heartbeat: alive=10 registered=6 dead=0 (of 16 agents) {O2B}", logger_name="backend")
    kernel = _log(seed, t0, "Supervisor", "ERROR", f"{O2B} DENY: kill file present", logger_name="risk.kernel")
    other = _log(seed, t0, "Other", "WARNING", f"{O2B} yfinance: no data", logger_name="yfinance")
    hb_warning = _log(seed, t0, "Supervisor", "WARNING", f"heartbeat: build_status_text failed {O2B}", logger_name="backend")

    assert projector.poll_once() == 4  # the routine INFO heartbeat line is not an event; the WARNING one is
    assert projector.log_lines_absorbed == 1
    events = projector.events(since_id=start)
    assert [e["payload"]["row_id"] for e in events] == [news, kernel, other, hb_warning]
    first, deny, noise, warning = events
    assert (warning["agent"], warning["ring"], warning["severity"]) == ("Supervisor", 0, "warn")
    assert (first["agent"], first["ring"], first["severity"], first["event_type"]) == ("News", 3, "info", "log_info")
    assert first["summary"] == f"{O2B} fetched 12 articles"
    assert first["payload"] == {"table": "agent_log", "row_id": news, "logger": "sensors.news", "level": "INFO", "thread": "nexus-news"}
    assert (deny["agent"], deny["ring"], deny["severity"]) == ("Supervisor", 0, "error")
    assert (noise["agent"], noise["ring"], noise["severity"]) == ("Other", 3, "warn")
    assert projector.watermarks["agent_log"] == hb_warning


def test_agent_log_queries_are_bounded_selects(obs_db):
    db = RecordingDB(obs_db)
    now = datetime.now(timezone.utc)
    queries.agents(db, now)
    queries.agent_log(db, now, "Telegram", 10)
    queries.agent_log(db, now, "Telegram", 10, before_id=5)
    queries.agent_log(db, now, f"{O2B} nobody", 10)  # exercises the existence check
    queries.activity(db, now, agent="News", level="WARNING", q="x", since=now - timedelta(hours=1), before_id=9, limit=5)
    assert db.statements
    for sql in db.statements:
        assert sql.lstrip().upper().startswith("SELECT"), sql
        assert re.search(r"\bLIMIT\b", sql), sql


def test_a_database_without_agent_log_reports_it_missing():
    class NoAgentLog:
        def table_exists(self, table):
            return False

    now = datetime.now(timezone.utc)
    report = queries.agents(NoAgentLog(), now)
    assert {a["status"] for a in report["agents"]} == {"never seen"}
    assert "migration 018" in report["missing"]
    assert queries.activity(NoAgentLog(), now)["rows"] is None
    assert queries.agent_log(NoAgentLog(), now, "Telegram", 10)["rows"] is None
    assert queries.agent_log(NoAgentLog(), now, "Nobody", 10) is None


def test_supervisor_heartbeat_events_share_the_supervisor_ring():
    # Review finding: heartbeat events (ops_heartbeats) and supervisor log lines
    # (agent_log) must sit in one ring; the brief puts the supervisor in ring 0.
    projector = Projector(ReadOnlyDB("dbname=never_opened"))
    row = {"id": 1, "ts": "2026-10-30T12:00:00+00:00", "stage": "PAPER", "alive": 10, "registered": 6,
           "dead": 0, "doctrine_bias": "FLAT", "doctrine_source": "FABLE", "sensors": {}}
    assert projector._normalize("ops_heartbeats", row)["ring"] == queries.AGENT_RING["Supervisor"] == 0


# ==========================================================================
# Task O3b — anchor=latest: windows that end at the newest row
# ==========================================================================

O3B = "TST_O3B"


def test_candles_anchor_latest_shows_old_data_and_says_how_old(obs_db, seed):
    newest = datetime(2001, 2, 11, 12, 0, tzinfo=timezone.utc)
    for hours in (0, 1, 2, 30):  # the last is outside a 1-day window even when anchored
        seed.add("candles", symbol=O3B, timeframe="1h", ts=newest - timedelta(hours=hours),
                 open=1.0, high=2.0, low=0.5, close=1.5, volume=1, is_anomaly=False)
    now = datetime(2001, 3, 1, tzinfo=timezone.utc)  # weeks after the newest candle

    default = queries.candles(obs_db, now, "1h", 1, symbol=O3B)
    assert default["count"] == 0  # unchanged default: counted back from now
    assert default["anchor"] == "now" and default["until"] == now.isoformat()
    assert default["newest_data_at"] == newest.isoformat()

    latest = queries.candles(obs_db, now, "1h", 1, symbol=O3B, anchor="latest")
    assert latest["count"] == 3
    assert latest["until"] == newest.isoformat() and latest["anchor"] == "latest"
    assert latest["candles"][-1]["ts"] == newest.isoformat()


def test_trades_anchor_latest_ends_the_window_at_the_newest_signal(obs_db, seed):
    newest = datetime(2001, 9, 2, 8, 0, tzinfo=timezone.utc)
    ids = [_signal(seed, newest - timedelta(hours=h), symbol=O3B) for h in (0, 5)]
    now = datetime(2001, 9, 10, tzinfo=timezone.utc)

    default = queries.trades(obs_db, now, 1)
    assert default["swing"]["count"] == 0 and default["newest_data_at"] == newest.isoformat()
    latest = queries.trades(obs_db, now, 1, anchor="latest")
    assert sorted(r["id"] for r in latest["swing"]["rows"]) == sorted(ids)
    assert latest["until"] == newest.isoformat()


def test_perf_anchor_latest_ends_the_window_at_the_newest_close(obs_db, seed):
    close = datetime(2001, 10, 5, 3, 0, tzinfo=timezone.utc)
    bar = close - timedelta(hours=6)
    _signal(seed, bar - timedelta(minutes=20), direction="SHORT", status="TP2", symbol=O3B,
            filled_at=bar, outcome_r=3.0, outcome_ts=close)
    _signal(seed, bar - timedelta(minutes=50), direction="SHORT", status="STOPPED", symbol=O3B,
            filled_at=bar, outcome_r=-1.0, outcome_ts=close - timedelta(hours=1))
    now = datetime(2001, 10, 20, tzinfo=timezone.utc)

    default = queries.perf(obs_db, now, "day", symbol=O3B)
    assert default["swing"]["rows"]["n"] == 0 and default["newest_data_at"] == close.isoformat()
    latest = queries.perf(obs_db, now, "day", symbol=O3B, anchor="latest")
    assert (latest["swing"]["rows"]["n"], latest["swing"]["decisions"]["n"]) == (2, 1)
    assert latest["swing"]["rows"]["r_sum"] == pytest.approx(2.0)
    assert latest["until"] == close.isoformat()


def test_anchor_on_the_api_is_optional_and_validated(obs_db):
    client = TestClient(build_app(SETTINGS, db=obs_db, projector=Projector(obs_db), start_projector=False))
    for path in ("/api/v1/candles?tf=1h&days=2", "/api/v1/trades?days=2", "/api/v1/perf?window=day"):
        plain = client.get(path, headers=AUTH)
        assert plain.status_code == 200 and plain.json()["anchor"] == "now" and "newest_data_at" in plain.json()
        anchored = client.get(f"{path}&anchor=latest", headers=AUTH)
        assert anchored.status_code == 200 and anchored.json()["anchor"] == "latest"
        assert client.get(f"{path}&anchor=oldest", headers=AUTH).status_code == 422
        assert client.get(f"{path}&anchor=latest").status_code == 401


def test_anchoring_queries_are_bounded_selects(obs_db):
    db = RecordingDB(obs_db)
    now = datetime.now(timezone.utc)
    queries.candles(db, now, "4h", 3, anchor="latest")
    queries.trades(db, now, 3, anchor="latest")
    queries.perf(db, now, "week", anchor="latest")
    for sql in db.statements:
        assert sql.lstrip().upper().startswith("SELECT") and re.search(r"\bLIMIT\b", sql), sql


def test_the_activity_screen_is_served_like_the_others():
    client = _static_client()
    response = client.get("/activity")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-store"
    assert (STATIC / "activity.html").is_file()
    assert client.get("/api/v1/activity").status_code == 401  # the shell never shadows the API


# ==========================================================================
# Task O2c: one-time WebSocket tickets, log redaction, HEAD, refused orders
# ==========================================================================


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _ws_app(tickets=None):
    projector = Projector(ReadOnlyDB("dbname=never_opened"))
    projector._publish([{"ts": None, "ring": 0, "agent": "kernel", "event_type": "kernel_deny", "severity": "error",
                         "correlation_id": None, "trade_id": None, "summary": "Kernel DENY", "payload": {}}])
    return build_app(SETTINGS, db=ReadOnlyDB("dbname=never_opened"), projector=projector, start_projector=False,
                     tickets=tickets)


def _new_ticket(client):
    return client.get("/api/v1/ws-ticket", headers=AUTH).json()["ticket"]


def _refusal_code(client, url, headers=None):
    # since_id=0: a socket accepted by mistake gets an event and the test fails,
    # rather than waiting for ever on a quiet feed.
    url += ("&" if "?" in url else "?") + "since_id=0"
    with pytest.raises(WebSocketDisconnect) as info:
        with client.websocket_connect(url, headers=headers or {}) as ws:
            ws.receive_json()
    return info.value.code


def test_ws_ticket_needs_the_bearer():
    client = TestClient(_ws_app())
    assert client.get("/api/v1/ws-ticket").status_code == 401
    assert client.get("/api/v1/ws-ticket", headers={"Authorization": "Bearer wrong-" + "q" * 30}).status_code == 401
    assert client.get(f"/api/v1/ws-ticket?token={TOKEN}").status_code == 401
    assert client.app.state.ws_tickets.outstanding() == 0  # a refused caller gets nothing issued


def test_ws_ticket_is_32_random_urlsafe_bytes_that_expires_in_30_seconds():
    client = TestClient(_ws_app())
    response = client.get("/api/v1/ws-ticket", headers=AUTH)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"ticket", "expires_in"} and body["expires_in"] == 30
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", body["ticket"])
    assert len(base64.urlsafe_b64decode(body["ticket"] + "=")) == 32
    assert _new_ticket(client) != body["ticket"]


def test_a_ticket_opens_the_websocket_once():
    client = TestClient(_ws_app())
    ticket = _new_ticket(client)
    with client.websocket_connect(f"/ws/events?since_id=0&ticket={ticket}") as ws:
        assert ws.receive_json()["summary"] == "Kernel DENY"
    assert _refusal_code(client, f"/ws/events?since_id=0&ticket={ticket}") == 4401
    # A new ticket still works: refusing one spent ticket breaks nothing else.
    with client.websocket_connect(f"/ws/events?since_id=0&ticket={_new_ticket(client)}") as ws:
        assert ws.receive_json()["id"] == 1


def test_a_ticket_expires_at_30_seconds():
    clock = _Clock()
    client = TestClient(_ws_app(WsTickets(clock=clock)))

    almost = _new_ticket(client)
    clock.now += 29.9
    with client.websocket_connect(f"/ws/events?since_id=0&ticket={almost}") as ws:
        assert ws.receive_json()["id"] == 1

    expired = _new_ticket(client)
    clock.now += 30
    assert _refusal_code(client, f"/ws/events?since_id=0&ticket={expired}") == 4401


def test_a_token_in_the_url_is_refused_with_4401():
    client = TestClient(_ws_app())
    for value in (TOKEN, "wrong-" + "z" * 30, ""):
        assert _refusal_code(client, f"/ws/events?since_id=0&token={value}") == 4401
    # Refused even beside a valid ticket and a valid bearer header.
    assert _refusal_code(client, f"/ws/events?token={TOKEN}&ticket={_new_ticket(client)}", AUTH) == 4401


@pytest.mark.parametrize("url", ["/ws/events", "/ws/events?ticket=", "/ws/events?ticket=" + "a" * 43, "/ws/events?ticket=%00"])
def test_nothing_but_a_live_ticket_opens_the_websocket(url):
    client = TestClient(_ws_app())
    _new_ticket(client)  # one exists; these are not it
    assert _refusal_code(client, url) == 4401
    assert _refusal_code(client, url, AUTH) == 4401


def test_at_most_100_tickets_are_outstanding_and_the_oldest_goes_first():
    store = WsTickets(clock=_Clock())
    issued = [store.issue() for _ in range(101)]
    assert store.outstanding() == 100
    assert store.redeem(issued[0]) is False
    assert store.redeem(issued[1]) is True
    assert store.redeem(issued[-1]) is True


def test_expired_tickets_do_not_crowd_out_new_ones():
    clock = _Clock()
    store = WsTickets(clock=clock)
    for _ in range(100):
        store.issue()
    clock.now += 30
    store.issue()
    assert store.outstanding() == 1


def test_the_store_holds_no_ticket_in_the_clear():
    store = WsTickets(clock=_Clock())
    ticket = store.issue()
    assert ticket not in repr(vars(store)) and ticket.encode() not in repr(vars(store)).encode()


# --------------------------------------------------------------------------
# logs: a real uvicorn, because TestClient never runs uvicorn's logging
# --------------------------------------------------------------------------


@contextlib.contextmanager
def _real_server(app):
    uvicorn = pytest.importorskip("uvicorn")
    pytest.importorskip("websockets")  # uvicorn's WebSocket support
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None, log_level="debug", access_log=True)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline and thread.is_alive(), "the test server did not start"
        time.sleep(0.01)
    try:
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        assert not thread.is_alive()


def _ws_first_frame(port, path):
    """A real handshake on a bare socket: a client library would log the URL itself."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall(
            (f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
             f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode()
        )
        data = b""

        def take(count):
            nonlocal data
            while len(data) < count:
                chunk = sock.recv(4096)
                assert chunk, "the server closed before the frame was complete"
                data += chunk
            taken, data = data[:count], data[count:]
            return taken

        while b"\r\n\r\n" not in data:
            chunk = sock.recv(4096)
            assert chunk, "the server closed during the handshake"
            data += chunk
        head, _, data = data.partition(b"\r\n\r\n")
        first, second = take(1)[0], take(1)[0]
        length = second & 0x7F
        if length == 126:
            length = int.from_bytes(take(2), "big")
        elif length == 127:
            length = int.from_bytes(take(8), "big")
        return head.split(b"\r\n")[0].decode(), first & 0x0F, take(length)


def _http_get(port, path, method="GET", headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.read(), dict(response.getheaders())
    finally:
        connection.close()


def _all_loggers_at_debug(caplog, monkeypatch):
    names = {"uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi", "websockets", "websockets.server",
             "observatory", "observatory.api", *logging.root.manager.loggerDict}
    caplog.set_level(logging.DEBUG)
    for name in sorted(names):
        caplog.set_level(logging.DEBUG, logger=name)
        monkeypatch.setattr(logging.getLogger(name), "propagate", True)
        monkeypatch.setattr(logging.getLogger(name), "disabled", False)


def _everything_logged(caplog, capfd):
    captured = capfd.readouterr()
    records = "\n".join(f"{r.name} {r.getMessage()} {vars(r)!r}" for r in caplog.records)
    return "\n".join((records, caplog.text, captured.out, captured.err))


def test_a_ticket_connect_logs_neither_ticket_nor_token(caplog, capfd, monkeypatch):
    _all_loggers_at_debug(caplog, monkeypatch)
    with _real_server(_ws_app()) as port:
        status, body, _ = _http_get(port, "/api/v1/ws-ticket", headers=AUTH)
        assert status == 200
        ticket = json.loads(body)["ticket"]

        line, opcode, payload = _ws_first_frame(port, f"/ws/events?since_id=0&ticket={ticket}")
        assert "101" in line and opcode == 1 and json.loads(payload)["summary"] == "Kernel DENY"
        # Spent, and the code reaches a real client over the wire.
        line, opcode, payload = _ws_first_frame(port, f"/ws/events?since_id=0&ticket={ticket}")
        assert "101" in line and opcode == 8 and int.from_bytes(payload[:2], "big") == 4401

    logged = _everything_logged(caplog, capfd)
    assert ticket not in logged and TOKEN not in logged
    assert "/ws/events?since_id=0&ticket=*" in logged  # the line WAS logged, so this proves something


def test_a_refused_token_connect_logs_no_token(caplog, capfd, monkeypatch):
    _all_loggers_at_debug(caplog, monkeypatch)
    wrong = "wrong-value-" + "w" * 30
    with _real_server(_ws_app()) as port:
        for value in (TOKEN, wrong):
            line, opcode, payload = _ws_first_frame(port, f"/ws/events?since_id=0&token={value}")
            assert "101" in line and opcode == 8 and int.from_bytes(payload[:2], "big") == 4401
        # The access log, on here, carries the query string of a plain request too.
        assert _http_get(port, f"/api/v1/health?token={wrong}&ticket={wrong}")[0] == 200

    logged = _everything_logged(caplog, capfd)
    assert TOKEN not in logged and wrong not in logged
    assert "/ws/events?since_id=0&token=*" in logged and "/api/v1/health?token=*&ticket=*" in logged


def _record(msg, args=None, exc_info=None):
    return logging.LogRecord("uvicorn.error", logging.INFO, __file__, 1, msg, args, exc_info)


@pytest.mark.parametrize(
    "msg, args, expected",
    [
        # as uvicorn logs a handshake
        ('%s - "WebSocket %s" [accepted]', ("127.0.0.1:5", "/ws/events?token=abc&ticket=xyz"),
         '127.0.0.1:5 - "WebSocket /ws/events?token=*&ticket=*" [accepted]'),
        ('%s - "WebSocket %s" 403', ("127.0.0.1:5", "/ws/events?since_id=7&ticket=xyz&x=1"),
         '127.0.0.1:5 - "WebSocket /ws/events?since_id=7&ticket=*&x=1" 403'),
        # as the websockets library logs one at DEBUG
        ("< GET %s HTTP/1.1", ("/ws/events?token=abc",), "< GET /ws/events?token=* HTTP/1.1"),
        # already formatted, bytes, a mapping, odd spellings
        ("GET /ws/events?token=abc&ticket=xyz HTTP/1.1", None, "GET /ws/events?token=*&ticket=* HTTP/1.1"),
        ("query %s", (b"token=abc",), "query b'token=*'"),
        ("%(q)s", ({"q": "ticket=xyz"},), "ticket=*"),
        ("/x?TOKEN=abc&Ticket=xyz", None, "/x?TOKEN=*&Ticket=*"),
        ("/x?access_token=abc", None, "/x?access_token=*"),
        ("/x?next=token%3Dabc", None, "/x?next=token%3D*"),
        ("token='abc' ticket=\"xyz\"", None, "token='*' ticket=\"*\""),
        # what a hand-made client could send: the app decodes these keys to token=
        ("/x?%74oken=abc&%74%6Fk%65n=xyz", None, "/x?%74oken=*&%74%6Fk%65n=*"),
        ('%s - "WebSocket %s" 403', ("127.0.0.1:5", '/ws/events?ticket=ab"xyz'),
         '127.0.0.1:5 - "WebSocket /ws/events?ticket=*" 403'),
        ('"GET /ws/events?ticket=ab"xyz" 403', None, '"GET /ws/events?ticket=*" 403'),
        ("/x?auth=Bearer%20abc", None, "/x?auth=Bearer%20*"),
        # the key in the format and the value in the arguments
        ("token=%s", ("abc",), "token=*"),
        ("ticket=%s and %d more", ("xyz", 3), "ticket=* and 3 more"),
    ],
)
def test_the_filter_redacts_a_uvicorn_style_line(msg, args, expected):
    # LogRecord unwraps a lone mapping from its tuple, as logging itself does.
    record = _record(msg, args)
    assert RedactSecrets().filter(record) is True
    assert record.getMessage() == expected
    assert "abc" not in repr(vars(record)) and "xyz" not in repr(vars(record))


def test_the_filter_leaves_everything_else_alone():
    args = ("127.0.0.1:5", "/ws/events?since_id=7")
    record = _record('%s - "WebSocket %s" [accepted]', args)
    RedactSecrets().filter(record)
    assert record.args is args and record.msg == '%s - "WebSocket %s" [accepted]'
    # The app's own refusal sentence names the token, with no value to hide.
    plain = "WebSocket refused: it carried the access token in its URL (value not logged)"
    assert redact_secrets(plain) == plain
    assert redact_secrets("token=") == "token="


def test_the_filter_keeps_access_lines_formattable():
    # uvicorn's access formatter unpacks exactly five arguments.
    from uvicorn.logging import AccessFormatter

    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:5", "GET", "/x?token=abc&ticket=xyz", "1.1", 200), None)
    RedactSecrets().filter(record)
    line = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False).format(record)
    assert "/x?token=*&ticket=*" in line and "abc" not in line and "xyz" not in line


def test_the_filter_cleans_tracebacks_and_bad_format_strings():
    try:
        raise ValueError("bad url /ws/events?token=abc")
    except ValueError:
        record = _record("failed", None, sys.exc_info())
    RedactSecrets().filter(record)
    formatted = logging.Formatter().format(record)
    assert "ValueError" in formatted and "abc" not in formatted and "token=*" in formatted

    broken = _record("%d items", ("token=abc",))  # would make logging print its raw arguments
    RedactSecrets().filter(broken)
    assert "abc" not in broken.getMessage() and "abc" not in repr(vars(broken))


@pytest.fixture
def uvicorn_logging():
    """Building a uvicorn Config rewrites its loggers: put them back afterwards."""
    names = ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi")
    root = logging.getLogger()
    saved = [(logging.getLogger(n), logging.getLogger(n).handlers[:], logging.getLogger(n).filters[:],
              logging.getLogger(n).level, logging.getLogger(n).propagate) for n in names]
    root_filters = {h: h.filters[:] for h in root.handlers}
    yield
    for logger, handlers, filters, level, propagate in saved:
        logger.handlers[:] = handlers
        logger.filters[:] = filters
        logger.setLevel(level)
        logger.propagate = propagate
    for handler, filters in root_filters.items():
        handler.filters[:] = filters


def test_the_real_server_config_redacts_through_uvicorns_own_handlers(uvicorn_logging, capfd):
    config = api_module._server_config(_offline_app(), SETTINGS)
    assert config.access_log is False and config.server_header is False

    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        assert any(isinstance(f, RedactSecrets) for f in logging.getLogger(name).filters), name
    handlers = logging.getLogger("uvicorn").handlers
    assert handlers and all(any(isinstance(f, RedactSecrets) for f in h.filters) for h in handlers)

    logging.getLogger("uvicorn.error").info('%s - "WebSocket %s" [accepted]', "127.0.0.1:5", "/ws/events?token=abc&ticket=xyz")
    # A child logger has no filter of its own: its record is cleaned at the handler.
    logging.getLogger("uvicorn.asgi").setLevel(logging.INFO)
    logging.getLogger("uvicorn.asgi").info("scope /ws/events?token=abc&ticket=xyz")
    captured = capfd.readouterr()
    output = captured.out + captured.err
    assert '"WebSocket /ws/events?token=*&ticket=*" [accepted]' in output
    assert "scope /ws/events?token=*&ticket=*" in output
    assert "abc" not in output and "xyz" not in output


def test_a_root_handler_the_app_installs_is_redacted_too():
    root = logging.getLogger()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root.addHandler(handler)
    try:
        api_module.install_log_redaction()
        api_module.install_log_redaction()  # safe to repeat
        assert len([f for f in handler.filters if isinstance(f, RedactSecrets)]) == 1
        logging.getLogger("some.library").warning("calling /x?token=abc&ticket=xyz")
    finally:
        root.removeHandler(handler)
    assert "/x?token=*&ticket=*" in stream.getvalue() and "abc" not in stream.getvalue()


def test_main_serves_through_the_redacting_config(uvicorn_logging, monkeypatch):
    uvicorn = pytest.importorskip("uvicorn")
    monkeypatch.setenv("OBSERVATORY_DATABASE_URL", "dbname=never_opened")
    monkeypatch.setenv("OBSERVATORY_TOKEN", TOKEN)
    seen = {}

    class FakeServer:
        started = True

        def __init__(self, config):
            seen["filtered"] = all(
                any(isinstance(f, RedactSecrets) for f in h.filters) for h in logging.getLogger("uvicorn").handlers
            )

        def run(self):
            seen["ran"] = True

    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    assert api_module.main() == 0
    assert seen == {"filtered": True, "ran": True}
    FakeServer.started = False  # a failed start must not look like a clean exit
    assert api_module.main() == 3


# --------------------------------------------------------------------------
# HEAD
# --------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/", "/agents", "/activity", "/trades", "/manifest.webmanifest", "/no-such-screen"])
def test_head_on_the_app_answers_like_get_without_the_body(path):
    client = _static_client()
    got = client.get(path)
    head = client.head(path)
    assert head.status_code == got.status_code
    assert head.content == b""
    assert got.content != b""
    assert head.headers["content-length"] == str(len(got.content))
    for name in ("content-type", "cache-control", "content-security-policy", "x-content-type-options"):
        assert head.headers[name] == got.headers[name], name


def test_head_on_slash_is_200_with_no_body_and_post_is_405():
    client = _static_client()
    head = client.head("/")
    assert head.status_code == 200 and head.content == b""
    post = client.post("/")
    assert post.status_code == 405 and post.headers["allow"] == "GET, HEAD"


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE"])
@pytest.mark.parametrize("path", ["/", "/agents", "/_next/static/nope.js"])
def test_every_other_method_on_the_app_is_405(method, path):
    assert _static_client().request(method, path).status_code == 405


@pytest.mark.parametrize("path", ["/api/v1/state", "/api/v1/ws-ticket", "/api/v1/health", "/api/v1/nope", "/ws/events"])
def test_head_stays_off_the_api(path):
    app = _ws_app()
    client = TestClient(app)
    for headers in ({}, AUTH):
        response = client.head(path, headers=headers)
        assert response.status_code == 405, path
        assert response.content == b""
    assert app.state.ws_tickets.outstanding() == 0  # HEAD never issues a ticket


def test_head_works_on_a_real_server(caplog):
    caplog.set_level(logging.DEBUG)
    with _real_server(_ws_app()) as port:
        status, body, headers = _http_get(port, "/", method="HEAD")
        got_status, got_body, _ = _http_get(port, "/")
        assert (status, body) == (200, b"") and got_status == 200
        assert headers["content-length"] == str(len(got_body))
        assert _http_get(port, "/", method="POST")[0] == 405
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


# --------------------------------------------------------------------------
# refused router orders
# --------------------------------------------------------------------------

O2C = "TST_O2C"


def _position(seed, order_id, state, closed_at, **extra):
    return seed.add(
        "positions", client_order_id=order_id, source="POD", pod="S1_FIXFADE", direction="LONG", lots=0.01,
        state=state, closed_at=closed_at, created_at=closed_at, **extra,
    )


def test_a_refused_router_order_is_not_a_closed_trade(obs_db, seed):
    real_close = datetime(2001, 11, 5, 3, 0, tzinfo=timezone.utc)
    refused_later = real_close + timedelta(hours=2)
    now = real_close + timedelta(hours=3)
    _position(seed, "TST-O2C-CLOSED", "CLOSED", real_close, opened_at=real_close - timedelta(hours=1),
              realized_pnl_usd=5.0, close_reason="TP2")
    # router.py stamps closed_at on a refused order, and it has no opened_at.
    _position(seed, "TST-O2C-REFUSED", "FAILED", refused_later, close_reason="KERNEL_KILL")

    perf = queries.perf(obs_db, now, "day", symbol=O2C)
    assert (perf["router"]["n"], perf["router"]["wins"]) == (1, 1)
    assert perf["router"]["pnl_usd"] == pytest.approx(5.0)
    assert perf["newest_data_at"] == real_close.isoformat()  # not the later refusal

    anchored = queries.perf(obs_db, now, "day", symbol=O2C, anchor="latest")
    assert anchored["until"] == real_close.isoformat()
    assert anchored["router"]["n"] == 1


def test_a_desk_with_only_refused_orders_has_no_closes(obs_db, seed):
    refused = datetime(2001, 11, 12, 3, 0, tzinfo=timezone.utc)
    _position(seed, "TST-O2C-ONLY-REFUSED", "FAILED", refused, close_reason="BRIDGE_FAILED")

    perf = queries.perf(obs_db, refused + timedelta(hours=1), "day", symbol=O2C)
    assert perf["router"]["n"] == 0 and perf["router"]["pnl_usd"] == 0
    # Whatever older rows the database holds, a refusal is not the newest close.
    assert perf["newest_data_at"] != refused.isoformat()


# --------------------------------------------------------------------------
# the build
# --------------------------------------------------------------------------


def _socket_url_problems(text):
    """How a built file's WebSocket URL could carry the token. [] when it cannot."""
    if "/ws/events" not in text:
        return []
    problems = []
    if re.search(r"/ws/events\?[^`\"']*token", text):
        problems.append("token in the URL literal")
    params = re.findall(r"URLSearchParams\(\{[^{}]*since_id[^{}]*\}\)", text)
    if not params:
        problems.append("the socket parameters were not found")
    for block in params:
        if "ticket" not in block:
            problems.append(f"no ticket in {block}")
        if "token" in block:
            problems.append(f"token in {block}")
    return problems


def test_the_built_static_files_have_no_token_in_the_websocket_url():
    files = _static_text_files()
    texts = {str(p.relative_to(STATIC)): p.read_text(errors="ignore") for p in files}
    assert [name for name, text in texts.items() if "token=" in text] == []

    sockets = {name: text for name, text in texts.items() if "/ws/events" in text}
    assert sockets, "the WebSocket code was not found in the build"
    assert {name: _socket_url_problems(text) for name, text in sockets.items()} == {name: [] for name in sockets}
    assert any("/api/v1/ws-ticket" in text for text in texts.values())


def test_the_build_check_catches_how_the_old_build_did_it():
    # The old build had no literal "token=": a plain string search passed on it.
    old = 'r=new URLSearchParams({since_id:String(t),token:e});return`${n}://${window.location.host}/ws/events?${r.toString()}`'
    assert "token=" not in old
    assert _socket_url_problems(old)
    new = 'r=new URLSearchParams({since_id:String(t),ticket:e});return`${n}://${window.location.host}/ws/events?${r.toString()}`'
    assert _socket_url_problems(new) == []


# ==========================================================================
# Task FIX3: the doctrine agent records a failed model call as API_UNAVAILABLE
# ==========================================================================


@pytest.mark.parametrize("source, raw_missing, api_failed", [
    ("API_UNAVAILABLE", True, True),    # Task FIX3: no reply came
    ("API_UNAVAILABLE", False, True),   # the label decides, not the raw column
    ("PARSE_FALLBACK", True, True),     # rows written before Task FIX3
    ("PARSE_FALLBACK", False, False),   # a reply arrived and could not be read
    ("TRUNCATED", False, False),        # a reply arrived, cut off at max_tokens
    ("EXPIRY_FALLBACK", True, False),
    ("FABLE", False, False),
])
def test_api_failed_recognises_api_unavailable_and_legacy_rows(source, raw_missing, api_failed):
    row = {
        "id": 1, "ts": "2026-11-18T12:00:00+00:00", "bias": "FLAT", "conviction": 0,
        "risk_multiplier": 0.0, "enabled_pods": [], "swing_signals_allowed": False,
        "source": source, "no_trade_reason": "x", "review_horizon_min": 15, "raw_missing": raw_missing,
    }
    view = queries._doctrine_view(row, datetime(2026, 11, 18, 12, 5, tzinfo=timezone.utc))
    assert view["api_failed"] is api_failed
