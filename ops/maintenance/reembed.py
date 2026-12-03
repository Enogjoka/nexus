"""
Re-compute the RAG embedding of every existing state vector with the fixed
code (Task FIX2).

Why: until FIX2, fusion/rag.py discarded every NUMERIC column as "missing"
(psycopg2 returns them as decimal.Decimal), so the stored embeddings carry no
numeric information at all (21 distinct vectors among 1,411 on 13 Nov). FIX2
also moves the news dim from news_heat to news_heat_z. New rows are embedded
correctly by the nightly loop; this script repairs the rows already stored.

It recomputes each vector with fusion.rag.vectorize over exactly the columns
fusion.rag.embedding_columns() names, compares it with the stored embedding,
and reports how many would change. Nothing else is touched.

    python3 -m ops.maintenance.reembed            # dry run (default): counts only, writes nothing
    python3 -m ops.maintenance.reembed --apply    # writes the changed embeddings, one transaction

Run by the operator on the server, AFTER the FIX2 deploy (which applies
migration 019 at boot). The dry run also works on a database without the
news_heat_z column (it is read as absent, which is what every pre-019 row holds
anyway); --apply refuses to run until every embedding column exists.

Reads DATABASE_URL from the environment (.env when run as a module).
"""
import argparse
import json
import logging
import sys
from typing import Any, Dict, List, Optional, Tuple

# Started by path (python3 ops/maintenance/<script>.py from the repository root,
# no PYTHONPATH): put the repository root on sys.path and load its .env without
# overriding the environment, exactly as ops/deploy/preflight.py does. Must run
# before `import config` reads the environment. (Task P1b)
if __name__ == "__main__":
    from pathlib import Path as _Path

    _REPO_ROOT = _Path(__file__).resolve().parents[2]
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    from dotenv import load_dotenv

    load_dotenv(_REPO_ROOT / ".env", override=False)

from psycopg2.extras import execute_batch

from core import database
from fusion import rag

# Embeddings are compared value by value; a float written to JSONB and read back
# is exact, so anything beyond rounding noise is a real change.
_TOLERANCE = 1e-9


def _existing_columns(conn) -> set:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'state_vectors'"
        )
        return {row[0] for row in cur.fetchall()}


def _same(stored: Any, recomputed: List[float]) -> bool:
    if not isinstance(stored, list) or len(stored) != len(recomputed):
        return False
    try:
        return all(abs(float(a) - b) <= _TOLERANCE for a, b in zip(stored, recomputed))
    except (TypeError, ValueError):
        return False


def plan(conn) -> Dict[str, Any]:
    """
    Recompute every state vector's embedding and compare it with the stored one.
    Reads only; returns the counts plus the (id, vector) pairs that would change.
    """
    wanted = rag.embedding_columns()
    existing = _existing_columns(conn)
    readable = [column for column in wanted if column in existing]
    missing = [column for column in wanted if column not in existing]

    with conn.cursor() as cur:
        cur.execute(f"SELECT id, embedding, {', '.join(readable)} FROM state_vectors ORDER BY id")
        rows = cur.fetchall()

    changes: List[Tuple[int, List[float]]] = []
    without_embedding = 0
    before, after = set(), set()
    for sv_id, stored, *values in rows:
        sv_row = dict(zip(readable, values))
        for column in missing:
            sv_row[column] = None  # an absent column reads as an absent dim
        vector = rag.vectorize(sv_row)
        after.add(json.dumps(vector))
        if stored is None:
            without_embedding += 1
        else:
            before.add(json.dumps(stored))
        if not _same(stored, vector):
            changes.append((sv_id, vector))

    return {
        "rows": len(rows),
        "would_change": len(changes),
        "unchanged": len(rows) - len(changes),
        "without_embedding_before": without_embedding,
        "distinct_before": len(before),
        "distinct_after": len(after),
        "missing_columns": missing,
        "changes": changes,
    }


def apply(conn, changes: List[Tuple[int, List[float]]]) -> int:
    """Write the changed embeddings. The caller's transaction commits them all or none."""
    with conn.cursor() as cur:
        execute_batch(
            cur,
            "UPDATE state_vectors SET embedding = %s::jsonb WHERE id = %s",
            [(json.dumps(vector), sv_id) for sv_id, vector in changes],
            page_size=500,
        )
    return len(changes)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Re-compute RAG embeddings for existing state vectors (dry run unless --apply)."
    )
    parser.add_argument("--apply", action="store_true", help="write the changed embeddings")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    with database.get_conn() as conn:
        result = plan(conn)
        print(f"state vectors:              {result['rows']}")
        print(f"would change:               {result['would_change']}")
        print(f"unchanged:                  {result['unchanged']}")
        print(f"without an embedding today: {result['without_embedding_before']}")
        print(f"distinct embeddings:        {result['distinct_before']} now -> {result['distinct_after']} after")
        if result["missing_columns"]:
            print(f"columns not in this database (read as absent): {', '.join(result['missing_columns'])}")

        if not args.apply:
            print("dry run: nothing written (pass --apply to write)")
            return 0
        if result["missing_columns"]:
            print("apply refused: deploy FIX2 first so migration 019 adds the missing column(s)")
            return 2
        written = apply(conn, result["changes"])
    print(f"applied: {written} embeddings rewritten")
    return 0


if __name__ == "__main__":
    sys.exit(main())
