"""
Move test residue — rows dated in the year 2099 — out of the live tables and
into matching tables in an `archive` schema (F-05, F-38).

Tests seed far-future rows so they sort ahead of real data; some cleanups
missed theirs, and a row dated 2099 sits inside every `ts > now() - N` window
until 2099 (688 validator_log rows on production, F-38). The audit trail is
evidence, so nothing is deleted outright: each row is COPIED into
archive.<table> first and removed from the live table second, in one
transaction, and the two row counts must agree or nothing happens at all.

    python3 -m ops.maintenance.archive_test_residue           # dry run (default): counts per table, writes nothing
    python3 -m ops.maintenance.archive_test_residue --apply   # moves the rows, one transaction

Which rows: every BASE TABLE in the source schema (public) that has a date or
timestamp column; a row is residue when ANY of those columns falls in
[2099-01-01, 2100-01-01) UTC. Running --apply twice changes nothing the second
time: there is no 2099 row left to find.

Refuses, changing nothing, when a foreign key would make the delete touch rows
it has not copied (ON DELETE CASCADE / SET NULL / SET DEFAULT into a table
being moved). A NO ACTION key that a remaining row still uses fails the delete
and rolls the whole move back.

Run pg_dump first (F-05). Reads DATABASE_URL from the environment (.env when
run as a module). The DSN is never printed.
"""
import argparse
import logging
import sys
from typing import Dict, List, Optional, Tuple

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

import psycopg2
import psycopg2.extensions
from psycopg2 import sql

import config

logger = logging.getLogger(__name__)

SOURCE_SCHEMA = "public"
ARCHIVE_SCHEMA = "archive"
RESIDUE_FROM = "2099-01-01"
RESIDUE_UNTIL = "2100-01-01"  # exclusive

_DATE_TYPES = ("date", "timestamp without time zone", "timestamp with time zone")
# pg_constraint.confdeltype values whose delete reaches rows this script did not copy.
_UNSAFE_DELETE_ACTIONS = {"c": "CASCADE", "n": "SET NULL", "d": "SET DEFAULT"}
_CONNECT_TIMEOUT_SECONDS = 10
_LOCK_TIMEOUT = "5s"
_STATEMENT_TIMEOUT = "300s"


# ==========================================================================
# discovery
# ==========================================================================


def dated_columns(conn, schema: str) -> Dict[str, List[str]]:
    """{table: [date/timestamp column, ...]} for every base table in `schema` that has one."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT c.table_name, c.column_name "
            "FROM information_schema.columns c "
            "JOIN information_schema.tables t "
            "  ON t.table_schema = c.table_schema AND t.table_name = c.table_name "
            "WHERE c.table_schema = %s AND t.table_type = 'BASE TABLE' AND c.data_type IN %s "
            "ORDER BY c.table_name, c.ordinal_position",
            (schema, _DATE_TYPES),
        )
        rows = cur.fetchall()
    found: Dict[str, List[str]] = {}
    for table, column in rows:
        found.setdefault(table, []).append(column)
    return found


def _all_columns(conn, schema: str, table: str) -> List[str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
            (schema, table),
        )
        return [row[0] for row in cur.fetchall()]


def _residue_predicate(columns: List[str]) -> sql.Composed:
    """Any dated column inside the year 2099 (UTC; the session is set to UTC)."""
    clauses = [
        sql.SQL("({col} >= {lo}::date AND {col} < {hi}::date)").format(
            col=sql.Identifier(column), lo=sql.Literal(RESIDUE_FROM), hi=sql.Literal(RESIDUE_UNTIL)
        )
        for column in columns
    ]
    return sql.SQL(" OR ").join(clauses)


def count_residue(conn, schema: str) -> Dict[str, int]:
    """{table: n} for every table in `schema` holding at least one 2099 row."""
    counts: Dict[str, int] = {}
    for table, columns in dated_columns(conn, schema).items():
        query = sql.SQL("SELECT count(*) FROM {tbl} WHERE {pred}").format(
            tbl=sql.Identifier(schema, table), pred=_residue_predicate(columns)
        )
        with conn.cursor() as cur:
            cur.execute(query)
            n = int(cur.fetchone()[0])
        if n:
            counts[table] = n
    return counts


def _foreign_keys(conn, schema: str) -> List[Tuple[str, str, str, str]]:
    """(referencing table, referenced table, delete action, constraint) for keys into `schema`."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT src.relname, dst.relname, con.confdeltype, con.conname "
            "FROM pg_constraint con "
            "JOIN pg_class src ON src.oid = con.conrelid "
            "JOIN pg_class dst ON dst.oid = con.confrelid "
            "JOIN pg_namespace dns ON dns.oid = dst.relnamespace "
            "WHERE con.contype = 'f' AND dns.nspname = %s",
            (schema,),
        )
        return [(r[0], r[1], r[2], r[3]) for r in cur.fetchall()]


def move_order(tables: List[str], foreign_keys: List[Tuple[str, str, str, str]]) -> List[str]:
    """Referencing tables before the tables they reference, so a child row leaves before its parent."""
    remaining = sorted(tables)
    ordered: List[str] = []
    while remaining:
        # A table is ready when no other remaining table still references it.
        ready = [
            t for t in remaining
            if not any(dst == t and src != t and src in remaining for src, dst, _, _ in foreign_keys)
        ]
        if not ready:  # a reference cycle: no safe order; keep the rest as-is and let the delete decide
            ordered.extend(remaining)
            break
        ordered.extend(ready)
        remaining = [t for t in remaining if t not in ready]
    return ordered


def unsafe_foreign_keys(tables: List[str], foreign_keys: List[Tuple[str, str, str, str]]) -> List[str]:
    """Keys whose ON DELETE action would change rows in another table that were never copied."""
    return [
        f"{name} ({src} -> {dst}, ON DELETE {_UNSAFE_DELETE_ACTIONS[action]})"
        for src, dst, action, name in foreign_keys
        if dst in tables and action in _UNSAFE_DELETE_ACTIONS
    ]


# ==========================================================================
# dry run / apply
# ==========================================================================


def _session_settings(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("SET LOCAL TIME ZONE 'UTC'")
        cur.execute(sql.SQL("SET LOCAL lock_timeout = {}").format(sql.Literal(_LOCK_TIMEOUT)))
        cur.execute(sql.SQL("SET LOCAL statement_timeout = {}").format(sql.Literal(_STATEMENT_TIMEOUT)))


def dry_run(conn, source: str = SOURCE_SCHEMA) -> Dict[str, int]:
    """Counts only, in a READ ONLY transaction that is rolled back."""
    conn.set_session(readonly=True)
    try:
        _session_settings(conn)
        return count_residue(conn, source)
    finally:
        conn.rollback()
        conn.set_session(readonly=False)


def apply(conn, source: str = SOURCE_SCHEMA, archive: str = ARCHIVE_SCHEMA) -> Dict[str, int]:
    """
    Copy every 2099 row into archive.<table>, then delete it from source.<table>,
    all in ONE repeatable-read transaction. Returns {table: rows moved}; empty
    when there was nothing to move (and then nothing is created either).

    REPEATABLE READ pins one snapshot for the count, the copy and the delete: a
    row inserted meanwhile is invisible to the delete (never removed uncopied),
    and a row changed meanwhile aborts the transaction.
    """
    if source == archive:
        raise ValueError("source and archive schema must differ")
    conn.set_session(isolation_level=psycopg2.extensions.ISOLATION_LEVEL_REPEATABLE_READ, readonly=False)
    try:
        _session_settings(conn)
        residue = count_residue(conn, source)
        if not residue:
            conn.rollback()
            return {}

        foreign_keys = _foreign_keys(conn, source)
        unsafe = unsafe_foreign_keys(list(residue), foreign_keys)
        if unsafe:
            raise RuntimeError("refusing: deleting would change rows it never copied: " + "; ".join(unsafe))

        columns_by_table = dated_columns(conn, source)
        moved: Dict[str, int] = {}
        with conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(archive)))
            for table in move_order(list(residue), foreign_keys):
                src = sql.Identifier(source, table)
                dst = sql.Identifier(archive, table)
                cols = sql.SQL(", ").join(sql.Identifier(c) for c in _all_columns(conn, source, table))
                pred = _residue_predicate(columns_by_table[table])

                cur.execute(sql.SQL("CREATE TABLE IF NOT EXISTS {dst} (LIKE {src})").format(dst=dst, src=src))
                cur.execute(
                    sql.SQL("INSERT INTO {dst} ({cols}) SELECT {cols} FROM {src} WHERE {pred}").format(
                        dst=dst, cols=cols, src=src, pred=pred
                    )
                )
                copied = cur.rowcount
                cur.execute(sql.SQL("DELETE FROM {src} WHERE {pred}").format(src=src, pred=pred))
                deleted = cur.rowcount
                if not (copied == deleted == residue[table]):
                    raise RuntimeError(
                        f"{table}: counted {residue[table]}, copied {copied}, deleted {deleted} — rolled back"
                    )
                moved[table] = copied
        conn.commit()
        return moved
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.set_session(isolation_level=psycopg2.extensions.ISOLATION_LEVEL_DEFAULT)


# ==========================================================================
# CLI
# ==========================================================================


def _print_counts(title: str, counts: Dict[str, int], schema: str) -> None:
    print(title)
    if not counts:
        print(f"  no rows dated {RESIDUE_FROM[:4]} in schema {schema}")
        return
    width = max(len(t) for t in counts)
    for table in sorted(counts):
        print(f"  {schema}.{table:<{width}}  {counts[table]}")
    print(f"  total: {sum(counts.values())} row(s) in {len(counts)} table(s)")


def _connect(dsn: Optional[str]):
    if not dsn:
        logger.error("archive_test_residue: DATABASE_URL is not set")
        return None
    try:
        return psycopg2.connect(dsn, connect_timeout=_CONNECT_TIMEOUT_SECONDS)
    except Exception as exc:
        # Type only: the driver's message can quote the DSN.
        logger.error("archive_test_residue: cannot connect to the database (%s)", type(exc).__name__)
        return None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Archive 2099-dated test residue (dry run by default)")
    parser.add_argument("--apply", action="store_true", help="move the rows (one transaction); default is a dry run")
    parser.add_argument("--source-schema", default=SOURCE_SCHEMA, help=argparse.SUPPRESS)
    parser.add_argument("--archive-schema", default=ARCHIVE_SCHEMA, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    conn = _connect(config.DATABASE_URL)
    if conn is None:
        return 1
    try:
        if not args.apply:
            counts = dry_run(conn, args.source_schema)
            _print_counts(f"DRY RUN — nothing written. Would move to schema {args.archive_schema}:",
                          counts, args.source_schema)
            return 0
        try:
            moved = apply(conn, args.source_schema, args.archive_schema)
        except Exception as exc:
            logger.error("archive_test_residue: --apply failed, rolled back, nothing moved: %s", exc)
            return 1
        _print_counts(f"APPLIED — moved into schema {args.archive_schema}:", moved, args.source_schema)
        return 0
    except Exception as exc:
        logger.error("archive_test_residue: failed: %s", type(exc).__name__)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
