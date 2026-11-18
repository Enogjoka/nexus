"""
Tests for ops/maintenance/reembed.py (Task FIX2): re-compute RAG embeddings
for existing state vectors with the fixed code. Dry run by default; --apply
writes. DB-backed tests use year-2099 rows and purge them afterward.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

import config
from core import database
from fusion import rag
from ops.maintenance import reembed

requires_db = pytest.mark.skipif(not config.DATABASE_URL, reason="DATABASE_URL not set")

_FUTURE = datetime(2099, 7, 1, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    if config.DATABASE_URL:
        database.execute("DELETE FROM state_vectors WHERE ts >= %s", (datetime(2099, 1, 1, tzinfo=timezone.utc),))


def _seed(conn, ts, embedding):
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO state_vectors (ts, rsi_h1, real_yield, dxy, news_heat_z, regime_h4, session, embedding) "
            "VALUES (%s, 50, 1.0, 105.0, 0.5, 'TREND_UP', 'LONDON', %s::jsonb) RETURNING id",
            (ts, None if embedding is None else json.dumps(embedding)),
        )
        return cur.fetchone()[0]


def _correct_vector(conn, sv_id):
    columns = rag.embedding_columns()
    with conn.cursor() as cur:
        cur.execute(f"SELECT {', '.join(columns)} FROM state_vectors WHERE id = %s", (sv_id,))
        return rag.vectorize(dict(zip(columns, cur.fetchone())))


def _ours(result, ids):
    return {sv_id for sv_id, _vector in result["changes"]} & set(ids)


def test_same_compares_values_not_identity():
    assert reembed._same([0.5, 1.0], [0.5, 1.0])
    assert not reembed._same([0.5, 1.0], [0.5, 0.0])
    assert not reembed._same(None, [0.5])
    assert not reembed._same([0.5], [0.5, 1.0])
    assert not reembed._same("not a list", [0.5])


@requires_db
def test_plan_flags_only_rows_whose_embedding_is_wrong_and_writes_nothing():
    with database.get_conn() as conn:
        blank = [0.5, 0.0] * len(config.RAG_DIM_RANGES) + [0.0] * sum(
            len(v) for v in config.RAG_CATEGORICAL_VALUES.values()
        )  # what the pre-FIX2 code stored: every numeric dim "absent"
        stale = _seed(conn, _FUTURE, blank)
        missing = _seed(conn, _FUTURE + timedelta(hours=1), None)
        good = _seed(conn, _FUTURE + timedelta(hours=2), None)
        right = _correct_vector(conn, good)
        with conn.cursor() as cur:
            cur.execute("UPDATE state_vectors SET embedding = %s::jsonb WHERE id = %s", (json.dumps(right), good))

        result = reembed.plan(conn)

    assert _ours(result, [stale, missing, good]) == {stale, missing}
    assert result["missing_columns"] == []
    stored = dict(database.fetch(
        "SELECT id, embedding FROM state_vectors WHERE id = ANY(%s)", ([stale, missing, good],)
    ))
    assert stored[stale] == blank and stored[missing] is None  # the dry run wrote nothing


@requires_db
def test_apply_writes_the_fixed_vectors_and_a_second_plan_finds_nothing_of_ours():
    with database.get_conn() as conn:
        sv_id = _seed(conn, _FUTURE, [0.5, 0.0])
        result = reembed.plan(conn)
        mine = [(i, v) for i, v in result["changes"] if i == sv_id]
        assert reembed.apply(conn, mine) == 1
        expected = _correct_vector(conn, sv_id)

    stored = database.fetch("SELECT embedding FROM state_vectors WHERE id = %s", (sv_id,))[0][0]
    assert stored == expected
    assert stored[rag.RAG_DIM_ORDER.index("real_yield__present")] == 1.0  # Decimal read as present
    with database.get_conn() as conn:
        assert _ours(reembed.plan(conn), [sv_id]) == set()


@requires_db
def test_main_is_a_dry_run_unless_apply(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(reembed, "apply", lambda conn, changes: calls.append(len(changes)) or 0)
    assert reembed.main([]) == 0
    assert calls == []
    assert "dry run: nothing written" in capsys.readouterr().out

    assert reembed.main(["--apply"]) == 0
    assert len(calls) == 1


def test_apply_is_refused_while_a_column_is_missing(monkeypatch, capsys):
    from contextlib import contextmanager

    @contextmanager
    def fake_conn():
        yield None

    monkeypatch.setattr(reembed.database, "get_conn", fake_conn)
    monkeypatch.setattr(reembed, "plan", lambda conn: {
        "rows": 3, "would_change": 3, "unchanged": 0, "without_embedding_before": 0,
        "distinct_before": 1, "distinct_after": 3, "missing_columns": ["news_heat_z"], "changes": [],
    })
    monkeypatch.setattr(reembed, "apply", lambda conn, changes: pytest.fail("must not write"))

    assert reembed.main(["--apply"]) == 2
    assert "apply refused" in capsys.readouterr().out
