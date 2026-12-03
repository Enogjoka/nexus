"""
Monthly restore test (Task P1b, option B).

    /home/nexus/venv/bin/python ops/maintenance/restore_test.py   # what nexus-restore-test.service runs

A backup nobody has restored is a hope, not a backup. Once a month:

1. Pick the newest /home/nexus/backups/nexus_YYYY-MM-DD.dump.
2. Count the live rows of candles, state_vectors, signals, doctrines,
   econ_events and macro_observations in the production database.
3. Empty the scratch database nexus_restoretest (DROP SCHEMA public CASCADE;
   CREATE SCHEMA public), then pg_restore --clean --if-exists --no-owner
   --no-privileges the dump into it. The operator created that database once,
   owned by nexus (RUNBOOK-P1B); the nexus role cannot create databases and
   this script never asks it to.
4. Each restored table must be non-empty and at most 5% below its live count.
5. Empty the scratch database again — always, pass or fail.
6. Write the date and the result to /home/nexus/backups/LAST_RESTORE_TEST and
   ping HC_PING_RESTORE (HC_PING_RESTORE/fail on failure; exit 1).

SAFETY: the scratch database name is fixed in config.py and the script
refuses to run if it equals the live database's name, so it can never empty
production. pg_restore exiting non-zero fails the test, except when every
error line concerns the `public` schema itself (the harmless case the
Frankfurt runbook already documents); the row counts are the real proof.
"""
import argparse
import logging
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

# Started by path: repository root on sys.path, .env loaded as preflight does.
if __name__ == "__main__":
    _REPO_ROOT = Path(__file__).resolve().parents[2]
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    from dotenv import load_dotenv

    load_dotenv(_REPO_ROOT / ".env", override=False)

import psycopg2
import psycopg2.extensions
from psycopg2 import sql

import config
from ops import healthchecks
from ops.maintenance.backup_db import is_dump_name, pg_env

logger = logging.getLogger(__name__)

Runner = Callable[..., subprocess.CompletedProcess]
_CONNECT_TIMEOUT_SECONDS = 10
_COUNT_TIMEOUT_MS = 60000
_PUBLIC_SCHEMA_ERROR = re.compile(r'schema "?public"?', re.IGNORECASE)


class RestoreTestError(Exception):
    """A step failed. The message is safe to log (no URL, no password)."""


# --------------------------------------------------------------------------
# steps
# --------------------------------------------------------------------------


def newest_dump(directory: Path) -> Optional[Path]:
    names = sorted(
        (e.name for e in os.scandir(directory) if e.is_file(follow_symlinks=False) and is_dump_name(e.name)),
        reverse=True,
    )
    return directory / names[0] if names else None


def live_database_name(dsn: Optional[str]) -> str:
    if not dsn:
        raise RestoreTestError("DATABASE_URL is not set")
    return psycopg2.extensions.parse_dsn(dsn).get("dbname") or ""


def _connect(dsn: str, dbname: Optional[str] = None):
    kwargs = {"connect_timeout": _CONNECT_TIMEOUT_SECONDS}
    if dbname:
        kwargs["dbname"] = dbname
    try:
        return psycopg2.connect(dsn, **kwargs)
    except Exception as exc:  # the driver's message can quote the DSN: type only
        raise RestoreTestError(f"cannot connect to {dbname or 'the live database'} ({type(exc).__name__})") from None


def count_rows(dsn: str, tables, dbname: Optional[str] = None) -> Dict[str, int]:
    conn = _connect(dsn, dbname)
    try:
        conn.set_session(readonly=True)
        counts = {}
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = %s", (_COUNT_TIMEOUT_MS,))
            for table in tables:
                cur.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table)))
                counts[table] = int(cur.fetchone()[0])
        conn.rollback()
        return counts
    finally:
        conn.close()


def empty_scratch(dsn: str, scratch: str) -> None:
    """DROP SCHEMA public CASCADE; CREATE SCHEMA public — in the scratch database only."""
    conn = _connect(dsn, scratch)
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT current_database()")
            if cur.fetchone()[0] != scratch:  # belt and braces before a CASCADE drop
                raise RestoreTestError("connected to the wrong database; refusing to empty it")
            cur.execute("DROP SCHEMA IF EXISTS public CASCADE")
            cur.execute("CREATE SCHEMA public")
    finally:
        conn.close()


def restore(dump: Path, scratch: str, env: Dict[str, str], runner: Runner = subprocess.run) -> None:
    result = runner(
        ["pg_restore", "--clean", "--if-exists", "--no-owner", "--no-privileges",
         f"--dbname={scratch}", str(dump)],
        env=env, capture_output=True, text=True, timeout=config.RESTORE_TEST_RESTORE_TIMEOUT_SECONDS,
    )
    if result.returncode == 0:
        return
    errors = [line for line in (result.stderr or "").splitlines() if "error:" in line.lower()]
    if errors and all(_PUBLIC_SCHEMA_ERROR.search(line) for line in errors):
        logger.warning("restore test: pg_restore reported %d error(s), all about schema public; continuing",
                       len(errors))
        return
    detail = errors[0][:300] if errors else f"exit {result.returncode}"
    raise RestoreTestError(f"pg_restore failed: {detail}")


def compare(live: Dict[str, int], restored: Dict[str, int],
            max_shortfall: float = config.RESTORE_TEST_MAX_SHORTFALL) -> List[str]:
    """Problems, empty when every table is non-empty and at most `max_shortfall` below live."""
    problems = []
    for table, live_n in live.items():
        got = restored.get(table, 0)
        if got <= 0:
            problems.append(f"{table} is empty after restore")
        elif got < live_n * (1.0 - max_shortfall):
            problems.append(f"{table} restored {got} < {100 * (1 - max_shortfall):.0f}% of live {live_n}")
    return problems


def write_result(directory: Path, line: str) -> Path:
    path = directory / config.RESTORE_TEST_RESULT_FILE
    partial = directory / f".{config.RESTORE_TEST_RESULT_FILE}.partial"
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(line + "\n")
    os.replace(partial, path)
    os.chmod(path, 0o600)
    return path


# --------------------------------------------------------------------------
# the run
# --------------------------------------------------------------------------


def _summary(live: Dict[str, int], restored: Dict[str, int]) -> str:
    return " ".join(f"{t}={restored.get(t, 0)}/{live.get(t, 0)}" for t in live)


def run_restore_test(directory: Path, dsn: Optional[str], ping_url: Optional[str],
                     scratch: str = config.RESTORE_TEST_DATABASE,
                     tables=config.RESTORE_TEST_TABLES,
                     runner: Runner = subprocess.run,
                     counter: Callable = count_rows,
                     emptier: Callable = empty_scratch,
                     now: Optional[datetime] = None) -> int:
    if not ping_url:
        logger.info("restore test: HC_PING_RESTORE not set; no Healthchecks ping")
    stamp = (now or datetime.now(ZoneInfo(config.BACKUP_DATE_TIMEZONE))).isoformat(timespec="seconds")
    dump: Optional[Path] = None
    live: Dict[str, int] = {}
    restored: Dict[str, int] = {}
    scratch_touched = False
    try:
        live_name = live_database_name(dsn)
        if scratch in (live_name, config.BACKUP_DATABASE):
            raise RestoreTestError(f"scratch database {scratch!r} is the live database; refusing")
        dump = newest_dump(directory)
        if dump is None:
            raise RestoreTestError(f"no nexus_YYYY-MM-DD.dump in {directory}")
        live = counter(dsn, tables)
        scratch_touched = True
        emptier(dsn, scratch)
        restore(dump, scratch, pg_env(dsn), runner)
        restored = counter(dsn, tables, scratch)
        problems = compare(live, restored)
        if problems:
            raise RestoreTestError("; ".join(problems))
        ok, reason = True, ""
    except Exception as exc:
        ok = False
        reason = str(exc) if isinstance(exc, RestoreTestError) else type(exc).__name__
    finally:
        if scratch_touched:
            try:
                emptier(dsn, scratch)
            except Exception as exc:
                logger.error("restore test: could not empty %s afterwards (%s)", scratch,
                             exc if isinstance(exc, RestoreTestError) else type(exc).__name__)

    line = f"{stamp} {'PASS' if ok else 'FAIL'} dump={dump.name if dump else 'none'} {_summary(live, restored)}".rstrip()
    if not ok:
        line += f" reason: {reason}"
    try:
        write_result(directory, line)
    except Exception as exc:
        logger.error("restore test: could not write %s (%s)", config.RESTORE_TEST_RESULT_FILE, type(exc).__name__)
        ok = False
    (logger.info if ok else logger.error)("restore test: %s", line)

    if ping_url:
        sent, how = healthchecks.ping(ping_url, fail=not ok, timeout=config.HEALTHCHECK_TIMEOUT_SECONDS)
        logger.info("restore test: %s ping %s (%s)", "success" if ok else "fail",
                    "sent" if sent else "not delivered", how)
    return 0 if ok else 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=f"Restore the newest dump into {config.RESTORE_TEST_DATABASE}, check row counts, empty it again."
    )
    parser.add_argument("--dir", default=config.BACKUP_DIR, help=f"backup directory (default {config.BACKUP_DIR})")
    args = parser.parse_args(argv)

    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                            format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return run_restore_test(Path(args.dir), config.DATABASE_URL, config.HC_PING_RESTORE)


if __name__ == "__main__":
    sys.exit(main())
