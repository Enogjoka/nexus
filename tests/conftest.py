"""
The test-database guard (F-05, F-33, F-38).

The suite writes to, and cleans up after itself in, whatever database
config.DATABASE_URL names — the same connection core.database and every test
uses. Production audit tables once filled with test residue that way, so the
suite now refuses to run at all unless that connection lands in exactly
`nexus_dev`. The NAME THE SERVER REPORTS is checked (SELECT current_database()),
not the text of the URL, so an alias, a service file or a PG* variable cannot
smuggle the suite onto another database.

Fails closed: an unset DATABASE_URL, a failed connection or any other name
stops pytest before a single test is collected. No message carries the DSN.
"""
from typing import Callable, Optional

import psycopg2
import pytest

import config as app_config

REQUIRED_DATABASE = "nexus_dev"
_CONNECT_TIMEOUT_SECONDS = 5


def connected_database_name(dsn: str, connect: Callable = psycopg2.connect) -> str:
    """The name the server reports for a connection made with `dsn`."""
    conn = connect(dsn, connect_timeout=_CONNECT_TIMEOUT_SECONDS)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT current_database()")
            return cur.fetchone()[0]
    finally:
        conn.close()


def database_guard_failure(dsn: Optional[str], connect: Callable = psycopg2.connect) -> Optional[str]:
    """None when the suite may run; otherwise the reason it must not."""
    if not dsn:
        return f"DATABASE_URL is not set; the suite runs only against {REQUIRED_DATABASE}"
    try:
        name = connected_database_name(dsn, connect)
    except Exception as exc:
        # The exception text can quote the DSN (and its password): type only.
        return f"cannot connect to DATABASE_URL to verify it is {REQUIRED_DATABASE} ({type(exc).__name__})"
    if name != REQUIRED_DATABASE:
        return f"DATABASE_URL connects to database {name!r}; the suite runs only against {REQUIRED_DATABASE}"
    return None


def pytest_configure(config):
    failure = database_guard_failure(app_config.DATABASE_URL)
    if failure:
        pytest.exit(f"REFUSED: {failure}", returncode=pytest.ExitCode.USAGE_ERROR)
