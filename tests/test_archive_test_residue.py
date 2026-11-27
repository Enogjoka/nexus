"""
Task P1: ops/maintenance/archive_test_residue.py.

Every test works in its OWN throwaway schemas (a source and an archive with a
random suffix), seeded with known rows and dropped afterwards — so "moves
exactly the seeded rows" is exact, and the real public tables of nexus_dev
(which hold their own 2099 residue) are never touched by --apply here.
"""
import uuid
from datetime import date, datetime, timezone

import psycopg2
import pytest

import config
from ops.maintenance import archive_test_residue as arc

requires_db = pytest.mark.skipif(not config.DATABASE_URL, reason="DATABASE_URL not set")

UTC = timezone.utc


def _conn():
    conn = psycopg2.connect(config.DATABASE_URL, connect_timeout=5)
    conn.autocommit = True
    return conn


@pytest.fixture
def schemas():
    suffix = uuid.uuid4().hex[:10]
    src, dst = f"p1_residue_src_{suffix}", f"p1_residue_arc_{suffix}"
    conn = _conn()
    with conn.cursor() as cur:
        cur.execute(f"CREATE SCHEMA {src}")
    try:
        yield conn, src, dst
    finally:
        with conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {src} CASCADE")
            cur.execute(f"DROP SCHEMA IF EXISTS {dst} CASCADE")
        conn.close()


# The seeded rows. `2099` rows are residue; every other row must stay.
EVENTS = [  # (id, ts timestamptz, note)
    (1, datetime(2099, 6, 1, 8, 0, tzinfo=UTC), "residue a"),
    (2, datetime(2099, 12, 31, 23, 59, tzinfo=UTC), "residue b (last minute of 2099)"),
    (3, datetime(2099, 1, 1, 0, 0, tzinfo=UTC), "residue c (first instant of 2099)"),
    (4, datetime(2026, 11, 27, 9, 46, tzinfo=UTC), "real"),
    (5, datetime(2100, 1, 1, 0, 0, tzinfo=UTC), "2100: not 2099"),
]
DAILY = [  # (d date, v)
    (date(2099, 6, 2), 1),
    (date(2098, 12, 31), 2),
    (date(2026, 8, 7), 3),
]
MULTI = [  # (id, created_at timestamptz, report_date date): ANY dated column in 2099 counts
    (1, datetime(2026, 9, 1, tzinfo=UTC), date(2099, 3, 3)),
    (2, datetime(2099, 3, 3, tzinfo=UTC), date(2026, 9, 1)),
    (3, datetime(2026, 9, 1, tzinfo=UTC), None),
]
PARENTS = [(10, datetime(2099, 6, 1, tzinfo=UTC)), (11, datetime(2026, 6, 1, tzinfo=UTC))]
CHILDREN = [(100, 10, datetime(2099, 6, 1, tzinfo=UTC)), (101, 11, datetime(2026, 6, 1, tzinfo=UTC))]
EXPECTED = {"events": 3, "daily": 1, "multi": 2, "parent": 1, "child": 1}


def _seed(conn, src):
    with conn.cursor() as cur:
        cur.execute(f"CREATE TABLE {src}.events (id serial PRIMARY KEY, ts timestamptz NOT NULL, note text)")
        cur.execute(f"CREATE TABLE {src}.daily (d date NOT NULL, v int)")
        cur.execute(f"CREATE TABLE {src}.multi (id int PRIMARY KEY, created_at timestamptz, report_date date)")
        cur.execute(f"CREATE TABLE {src}.nodates (id int, label text)")
        cur.execute(f"CREATE TABLE {src}.parent (id int PRIMARY KEY, ts timestamptz)")
        cur.execute(f"CREATE TABLE {src}.child (id int PRIMARY KEY, parent_id int REFERENCES {src}.parent(id), ts timestamptz)")
        cur.executemany(f"INSERT INTO {src}.events (id, ts, note) VALUES (%s, %s, %s)", EVENTS)
        cur.executemany(f"INSERT INTO {src}.daily (d, v) VALUES (%s, %s)", DAILY)
        cur.executemany(f"INSERT INTO {src}.multi (id, created_at, report_date) VALUES (%s, %s, %s)", MULTI)
        cur.executemany(f"INSERT INTO {src}.nodates (id, label) VALUES (%s, %s)", [(1, "2099"), (2, "x")])
        cur.executemany(f"INSERT INTO {src}.parent (id, ts) VALUES (%s, %s)", PARENTS)
        cur.executemany(f"INSERT INTO {src}.child (id, parent_id, ts) VALUES (%s, %s, %s)", CHILDREN)


def _rows(conn, schema, table, order="1"):
    with conn.cursor() as cur:
        cur.execute(f"SELECT * FROM {schema}.{table} ORDER BY {order}")
        return cur.fetchall()


def _snapshot(conn, src):
    return {t: _rows(conn, src, t) for t in ("events", "daily", "multi", "nodates", "parent", "child")}


def _schema_exists(conn, name):
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (name,))
        return cur.fetchone() is not None


def _run(src, dst, *flags):
    return arc.main(["--source-schema", src, "--archive-schema", dst, *flags])


@requires_db
def test_dry_run_counts_per_table_and_changes_nothing(schemas, capsys):
    conn, src, dst = schemas
    _seed(conn, src)
    before = _snapshot(conn, src)

    assert _run(src, dst) == 0

    out = capsys.readouterr().out
    assert "DRY RUN" in out
    for table, n in EXPECTED.items():
        assert f"{src}.{table}" in out and out.split(f"{src}.{table}")[1].split()[0] == str(n)
    assert "nodates" not in out
    assert f"total: {sum(EXPECTED.values())} row(s) in {len(EXPECTED)} table(s)" in out
    assert _snapshot(conn, src) == before
    assert not _schema_exists(conn, dst)


@requires_db
def test_apply_moves_exactly_the_seeded_rows_and_a_second_apply_moves_zero(schemas, capsys):
    conn, src, dst = schemas
    _seed(conn, src)
    before = _snapshot(conn, src)

    assert _run(src, dst, "--apply") == 0
    first = capsys.readouterr().out
    assert "APPLIED" in first and f"total: {sum(EXPECTED.values())} row(s)" in first

    def in_2099(*values):  # in UTC, as the script judges; the session reads back in local time
        def utc(v):
            return v.astimezone(UTC) if isinstance(v, datetime) and v.tzinfo else v

        return any(v is not None and utc(v).year == 2099 for v in values)

    expected_moved = {
        "events": [r for r in before["events"] if in_2099(r[1])],
        "daily": [r for r in before["daily"] if in_2099(r[0])],
        "multi": [r for r in before["multi"] if in_2099(r[1], r[2])],
        "parent": [r for r in before["parent"] if in_2099(r[1])],
        "child": [r for r in before["child"] if in_2099(r[2])],
    }
    for table, moved in expected_moved.items():
        assert len(moved) == EXPECTED[table]
        assert _rows(conn, dst, table) == moved  # copied, column for column
        assert _rows(conn, src, table) == [r for r in before[table] if r not in moved]  # and only those left
    assert _rows(conn, src, "nodates") == before["nodates"]
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM information_schema.tables WHERE table_schema = %s AND table_name = 'nodates'", (dst,))
        assert cur.fetchone() is None  # no archive table for a table with no residue

    after_first = {"src": _snapshot(conn, src), "dst": {t: _rows(conn, dst, t) for t in expected_moved}}

    assert _run(src, dst, "--apply") == 0
    second = capsys.readouterr().out
    assert "no rows dated 2099" in second
    assert _snapshot(conn, src) == after_first["src"]
    assert {t: _rows(conn, dst, t) for t in expected_moved} == after_first["dst"]


@requires_db
def test_a_cascading_foreign_key_refuses_and_changes_nothing(schemas):
    conn, src, dst = schemas
    with conn.cursor() as cur:
        cur.execute(f"CREATE TABLE {src}.parent (id int PRIMARY KEY, ts timestamptz)")
        cur.execute(f"CREATE TABLE {src}.child (id int PRIMARY KEY, parent_id int REFERENCES {src}.parent(id) ON DELETE CASCADE, note text)")
        cur.execute(f"INSERT INTO {src}.parent VALUES (1, '2099-06-01T00:00Z')")
        cur.execute(f"INSERT INTO {src}.child VALUES (1, 1, 'a 2026 row a cascade would delete uncopied')")
    before = {t: _rows(conn, src, t) for t in ("parent", "child")}

    assert _run(src, dst, "--apply") == 1

    assert {t: _rows(conn, src, t) for t in ("parent", "child")} == before
    assert not _schema_exists(conn, dst)


@requires_db
def test_a_blocking_reference_rolls_the_whole_move_back(schemas):
    conn, src, dst = schemas
    with conn.cursor() as cur:
        cur.execute(f"CREATE TABLE {src}.a_events (id int PRIMARY KEY, ts timestamptz)")
        cur.execute(f"CREATE TABLE {src}.parent (id int PRIMARY KEY, ts timestamptz)")
        cur.execute(f"CREATE TABLE {src}.child (id int PRIMARY KEY, parent_id int REFERENCES {src}.parent(id), ts timestamptz)")
        cur.execute(f"INSERT INTO {src}.a_events VALUES (1, '2099-06-01T00:00Z')")
        cur.execute(f"INSERT INTO {src}.parent VALUES (1, '2099-06-01T00:00Z')")
        cur.execute(f"INSERT INTO {src}.child VALUES (1, 1, '2026-06-01T00:00Z')")  # real row still uses the parent
    before = {t: _rows(conn, src, t) for t in ("a_events", "parent", "child")}

    assert _run(src, dst, "--apply") == 1

    assert {t: _rows(conn, src, t) for t in ("a_events", "parent", "child")} == before
    assert not _schema_exists(conn, dst)  # even the a_events move was rolled back


def test_move_order_puts_referencing_tables_first():
    fks = [("child", "parent", "a", "fk1"), ("grandchild", "child", "a", "fk2")]
    assert arc.move_order(["parent", "child", "grandchild", "solo"], fks) == ["grandchild", "solo", "child", "parent"]


def test_refuses_without_a_database_url(monkeypatch, caplog):
    monkeypatch.setattr(arc.config, "DATABASE_URL", None)
    assert arc.main([]) == 1
    assert "DATABASE_URL is not set" in caplog.text


def test_an_unreachable_database_is_logged_without_the_dsn(monkeypatch, caplog):
    monkeypatch.setattr(arc.config, "DATABASE_URL", "postgresql://nexus:p1SECRETpass@127.0.0.1:1/nexus_dev")
    assert arc.main(["--apply"]) == 1
    assert "cannot connect" in caplog.text
    assert "p1SECRETpass" not in caplog.text
