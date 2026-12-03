"""
Nightly backup of the production database (Task P1b).

    /home/nexus/venv/bin/python ops/maintenance/backup_db.py      # what nexus-backup.service runs

1. pg_dump --format=custom of database `nexus` into a hidden partial file in
   /home/nexus/backups (directory mode 700, file mode 600).
2. VERIFY it with pg_restore --list. A dump that does not list, or lists no
   table data, is deleted (it is this run's own partial file) and the run
   fails — before any old dump is touched.
3. Rename it to nexus_YYYY-MM-DD.dump (the date in Europe/Tirane).
4. Keep the newest 14 files whose names match exactly ^nexus_YYYY-MM-DD.dump$.
   Nothing else in the directory is ever deleted.
5. Ping HC_PING_BACKUP on success; on any failure ping HC_PING_BACKUP/fail and
   exit 1. A missing key means no ping (one INFO line). The URL is never
   printed or logged.

Connection: the host/port/user (and password, if any) come from DATABASE_URL
and reach pg_dump through PG* environment variables, never the command line.
On the server that is peer auth over /var/run/postgresql. .env is loaded from
the repository root the way ops/deploy/preflight.py loads it.
"""
import argparse
import logging
import os
import re
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

# Started by path (python ops/maintenance/backup_db.py): put the repository root
# on sys.path and load its .env without overriding the environment, as
# ops/deploy/preflight.py does. Must run before `import config`.
if __name__ == "__main__":
    _REPO_ROOT = Path(__file__).resolve().parents[2]
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    from dotenv import load_dotenv

    load_dotenv(_REPO_ROOT / ".env", override=False)

import psycopg2.extensions

import config
from ops import healthchecks

logger = logging.getLogger(__name__)

Runner = Callable[..., subprocess.CompletedProcess]

_PG_ENV = {"host": "PGHOST", "port": "PGPORT", "user": "PGUSER", "password": "PGPASSWORD", "sslmode": "PGSSLMODE"}


class BackupError(Exception):
    """A step failed. The message is safe to log (no URL, no password)."""


def dump_name(day: date) -> str:
    return f"nexus_{day.isoformat()}.dump"


def is_dump_name(name: str) -> bool:
    # fullmatch: "$" alone would also accept a name with a trailing newline.
    return re.fullmatch(config.BACKUP_NAME_PATTERN, name) is not None


def today(tz_name: str = config.BACKUP_DATE_TIMEZONE) -> date:
    return datetime.now(ZoneInfo(tz_name)).date()


def pg_env(dsn: Optional[str], base: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """
    The environment for pg_dump / pg_restore: connection parameters from
    DATABASE_URL as PG* variables (so no secret is ever on a command line);
    the database itself is always named explicitly by the caller.
    """
    env = dict(os.environ if base is None else base)
    env.pop("PGDATABASE", None)
    if dsn:
        params = psycopg2.extensions.parse_dsn(dsn)
        for key, var in _PG_ENV.items():
            if params.get(key):
                env[var] = params[key]
    return env


def _stderr_tail(result: subprocess.CompletedProcess) -> str:
    text = (result.stderr or "").strip().splitlines()
    return text[-1][:300] if text else f"exit {result.returncode}"


def ensure_dir(directory: Path) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)


def verify_dump(path: Path, env: Dict[str, str], runner: Runner = subprocess.run) -> int:
    """pg_restore --list must succeed and list at least one TABLE DATA entry. Returns that count."""
    result = runner(
        ["pg_restore", "--list", str(path)],
        env=env, capture_output=True, text=True, timeout=config.BACKUP_VERIFY_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        raise BackupError(f"verification failed: pg_restore --list: {_stderr_tail(result)}")
    tables = sum(1 for line in (result.stdout or "").splitlines() if " TABLE DATA " in line)
    if tables == 0:
        raise BackupError("verification failed: the dump lists no table data")
    return tables


def take_dump(directory: Path, day: date, database: str, env: Dict[str, str],
              runner: Runner = subprocess.run) -> Path:
    """Dump, verify, then publish under the final name. Old dumps are not touched here."""
    final = directory / dump_name(day)
    partial = directory / f".{final.name}.partial"
    old_umask = os.umask(0o077)
    try:
        result = runner(
            ["pg_dump", "--format=custom", f"--dbname={database}", f"--file={partial}"],
            env=env, capture_output=True, text=True, timeout=config.BACKUP_DUMP_TIMEOUT_SECONDS,
        )
    finally:
        os.umask(old_umask)
    try:
        if result.returncode != 0:
            raise BackupError(f"pg_dump failed: {_stderr_tail(result)}")
        if not partial.is_file():
            raise BackupError("pg_dump reported success but wrote no file")
        os.chmod(partial, 0o600)
        tables = verify_dump(partial, env, runner)
    except Exception:
        partial.unlink(missing_ok=True)  # this run's own partial file, never an old dump
        raise
    os.replace(partial, final)
    os.chmod(final, 0o600)
    logger.info("backup: %s written and verified (%d tables with data, %d bytes)",
                final.name, tables, final.stat().st_size)
    return final


def prune(directory: Path, keep: int) -> List[str]:
    """Delete all but the newest `keep` dumps. Only exact-pattern regular files are candidates."""
    names = sorted(
        (entry.name for entry in os.scandir(directory)
         if entry.is_file(follow_symlinks=False) and is_dump_name(entry.name)),
        reverse=True,  # the date is in the name, so name order is date order
    )
    removed = names[keep:]
    for name in removed:
        os.remove(directory / name)
    return removed


def run_backup(directory: Path, database: str, keep: int, dsn: Optional[str], ping_url: Optional[str],
               runner: Runner = subprocess.run, day: Optional[date] = None) -> int:
    if not ping_url:
        logger.info("backup: HC_PING_BACKUP not set; no Healthchecks ping")
    try:
        ensure_dir(directory)
        take_dump(directory, day or today(), database, pg_env(dsn), runner)
        removed = prune(directory, keep)
        logger.info("backup: retention keeps %d; removed %d: %s", keep, len(removed), ", ".join(removed) or "none")
    except Exception as exc:
        detail = str(exc) if isinstance(exc, BackupError) else type(exc).__name__
        logger.error("backup: FAILED: %s", detail)
        if ping_url:
            ok, how = healthchecks.ping(ping_url, fail=True, timeout=config.HEALTHCHECK_TIMEOUT_SECONDS)
            logger.info("backup: fail ping %s (%s)", "sent" if ok else "not delivered", how)
        return 1
    if ping_url:
        ok, how = healthchecks.ping(ping_url, timeout=config.HEALTHCHECK_TIMEOUT_SECONDS)
        if ok:
            logger.info("backup: success ping sent (%s)", how)
        else:
            logger.warning("backup: success ping not delivered (%s); the check will alert", how)
    logger.info("backup: OK")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Nightly pg_dump of the NEXUS database, verified, keep newest 14.")
    parser.add_argument("--dir", default=config.BACKUP_DIR, help=f"backup directory (default {config.BACKUP_DIR})")
    parser.add_argument("--database", default=config.BACKUP_DATABASE,
                        help=f"database to dump (default {config.BACKUP_DATABASE})")
    parser.add_argument("--keep", type=int, default=config.BACKUP_KEEP,
                        help=f"newest dumps to keep (default {config.BACKUP_KEEP})")
    args = parser.parse_args(argv)
    if args.keep < 1:
        parser.error("--keep must be at least 1")

    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                            format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return run_backup(Path(args.dir), args.database, args.keep, config.DATABASE_URL, config.HC_PING_BACKUP)


if __name__ == "__main__":
    sys.exit(main())
