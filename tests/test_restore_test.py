"""
Task P1b: ops/maintenance/restore_test.py (option B: the scratch database
nexus_restoretest is created once by the operator).

A real scratch database is not possible here: the suite runs only against
nexus_dev, and emptying a database is a DROP SCHEMA CASCADE. So pg_restore,
the row counter and the emptier are mocked. The one real database call is a
read-only count on nexus_dev.
"""
import os
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

import config
from ops.maintenance import restore_test as rt

PING = "https://hc-ping.com/p1b-SECRET-uuid-restore"
LIVE_DSN = "postgresql:///nexus?host=/var/run/postgresql"
NOW = datetime(2026, 12, 6, 2, 0, tzinfo=timezone.utc)
TABLES = config.RESTORE_TEST_TABLES


def _dumps(directory, *names):
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / name).write_bytes(b"PGDMP")
    return directory


class Restorer:
    def __init__(self, rc=0, stderr=""):
        self.rc, self.stderr, self.calls = rc, stderr, []

    def __call__(self, cmd, env=None, capture_output=True, text=True, timeout=None):
        assert timeout is not None
        self.calls.append((list(cmd), dict(env or {})))
        return subprocess.CompletedProcess(cmd, self.rc, "", self.stderr)


class Counter:
    def __init__(self, live, restored):
        self.live, self.restored, self.calls = live, restored, []

    def __call__(self, dsn, tables, dbname=None):
        self.calls.append(dbname)
        return dict(self.restored if dbname else self.live)


class Emptier:
    def __init__(self, fail_after=False):
        self.calls, self.fail_after = [], fail_after

    def __call__(self, dsn, scratch):
        self.calls.append(scratch)
        if self.fail_after and len(self.calls) > 1:
            raise rt.RestoreTestError("could not drop")


@pytest.fixture
def pings(monkeypatch):
    sent = []

    def fake_ping(url, fail=False, timeout=None):
        sent.append((url, fail))
        return True, "HTTP 200"

    monkeypatch.setattr(rt.healthchecks, "ping", fake_ping)
    return sent


def _run(directory, counter, runner=None, emptier=None, dsn=LIVE_DSN):
    runner = runner or Restorer()
    emptier = emptier or Emptier()
    code = rt.run_restore_test(directory, dsn, PING, runner=runner, counter=counter, emptier=emptier, now=NOW)
    result = (directory / config.RESTORE_TEST_RESULT_FILE).read_text() if (directory / config.RESTORE_TEST_RESULT_FILE).exists() else ""
    return code, result, runner, emptier


def test_pass_restores_the_newest_dump_checks_counts_and_empties_after(tmp_path, pings, caplog):
    caplog.set_level("DEBUG")
    directory = _dumps(tmp_path, "nexus_2026-11-30.dump", "nexus_2026-12-05.dump", "nexus_2026-12-04.dump",
                       ".nexus_2026-12-06.dump.partial", "zz_not_a_dump.dump")
    counter = Counter({t: 100 for t in TABLES}, {t: 95 for t in TABLES})  # exactly 5% below: allowed

    code, result, runner, emptier = _run(directory, counter)

    assert code == 0
    assert result.startswith("2026-12-06T02:00:00+00:00 PASS dump=nexus_2026-12-05.dump ")
    assert "candles=95/100" in result and "macro_observations=95/100" in result
    cmd, env = runner.calls[0]
    assert cmd == ["pg_restore", "--clean", "--if-exists", "--no-owner", "--no-privileges",
                   "--dbname=nexus_restoretest", str(directory / "nexus_2026-12-05.dump")]
    assert env["PGHOST"] == "/var/run/postgresql"
    assert emptier.calls == ["nexus_restoretest", "nexus_restoretest"]  # before the restore and after
    assert counter.calls == [None, "nexus_restoretest"]
    assert stat.S_IMODE(os.stat(directory / "LAST_RESTORE_TEST").st_mode) == 0o600
    assert pings == [(PING, False)]
    assert "SECRET" not in caplog.text


def test_fail_when_a_table_is_more_than_5_percent_below_live(tmp_path, pings):
    directory = _dumps(tmp_path, "nexus_2026-12-05.dump")
    restored = {t: 100 for t in TABLES}
    restored["signals"] = 94
    code, result, _, emptier = _run(directory, Counter({t: 100 for t in TABLES}, restored))
    assert code == 1
    assert " FAIL dump=nexus_2026-12-05.dump " in result
    assert "reason: signals restored 94 < 95% of live 100" in result
    assert emptier.calls == ["nexus_restoretest", "nexus_restoretest"]  # emptied even on failure
    assert pings == [(PING, True)]


def test_fail_when_a_table_is_empty(tmp_path, pings):
    directory = _dumps(tmp_path, "nexus_2026-12-05.dump")
    code, result, _, _ = _run(directory, Counter({t: 0 for t in TABLES}, {t: 0 for t in TABLES}))
    assert code == 1 and "candles is empty after restore" in result
    assert pings == [(PING, True)]


def test_fail_when_pg_restore_fails(tmp_path, pings):
    directory = _dumps(tmp_path, "nexus_2026-12-05.dump")
    runner = Restorer(rc=1, stderr="pg_restore: error: could not execute query: ERROR: relation candles ...\n")
    code, result, _, emptier = _run(directory, Counter({t: 10 for t in TABLES}, {t: 10 for t in TABLES}), runner)
    assert code == 1 and "pg_restore failed" in result
    assert emptier.calls == ["nexus_restoretest", "nexus_restoretest"]
    assert pings == [(PING, True)]


def test_errors_only_about_schema_public_do_not_fail_the_test(tmp_path, pings):
    directory = _dumps(tmp_path, "nexus_2026-12-05.dump")
    runner = Restorer(rc=1, stderr=(
        "pg_restore: error: could not execute query: ERROR:  must be owner of schema public\n"
        "Command was: COMMENT ON SCHEMA public IS 'standard public schema';\n"
    ))
    code, result, _, _ = _run(directory, Counter({t: 10 for t in TABLES}, {t: 10 for t in TABLES}), runner)
    assert code == 0 and " PASS " in result


def test_fail_when_there_is_no_dump(tmp_path, pings):
    directory = _dumps(tmp_path, "notes.txt")
    code, result, runner, emptier = _run(directory, Counter({}, {}))
    assert code == 1
    assert " FAIL dump=none " in result and "no nexus_YYYY-MM-DD.dump" in result
    assert runner.calls == [] and emptier.calls == []  # the scratch database is never touched
    assert pings == [(PING, True)]


def test_refuses_when_the_scratch_name_is_the_live_database(tmp_path, pings):
    directory = _dumps(tmp_path, "nexus_2026-12-05.dump")
    counter = Counter({t: 1 for t in TABLES}, {t: 1 for t in TABLES})
    code, result, runner, emptier = _run(directory, counter, dsn="postgresql:///nexus_restoretest")
    assert code == 1 and "is the live database; refusing" in result
    assert runner.calls == [] and emptier.calls == [] and counter.calls == []


def test_a_failure_to_empty_afterwards_is_logged_but_does_not_hide_the_result(tmp_path, pings, caplog):
    directory = _dumps(tmp_path, "nexus_2026-12-05.dump")
    code, result, _, _ = _run(directory, Counter({t: 5 for t in TABLES}, {t: 5 for t in TABLES}),
                              emptier=Emptier(fail_after=True))
    assert code == 0 and " PASS " in result
    assert "could not empty nexus_restoretest afterwards" in caplog.text


def test_no_ping_key_means_no_ping(tmp_path, pings, caplog):
    caplog.set_level("INFO")
    directory = _dumps(tmp_path, "nexus_2026-12-05.dump")
    code = rt.run_restore_test(directory, LIVE_DSN, None, runner=Restorer(),
                               counter=Counter({t: 1 for t in TABLES}, {t: 1 for t in TABLES}),
                               emptier=Emptier(), now=NOW)
    assert code == 0 and pings == []
    assert caplog.text.count("HC_PING_RESTORE not set") == 1


def test_empty_scratch_refuses_to_drop_anything_in_another_database(monkeypatch):
    executed = []

    class Cur:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, query, params=None):
            executed.append(query)

        def fetchone(self):
            return ("nexus_dev",)  # the server says: this is NOT the scratch database

    class Conn:
        autocommit = False

        def cursor(self):
            return Cur()

        def close(self):
            pass

    monkeypatch.setattr(rt.psycopg2, "connect", lambda dsn, **kw: Conn())
    with pytest.raises(rt.RestoreTestError, match="wrong database"):
        rt.empty_scratch("postgresql:///whatever", "nexus_restoretest")
    assert executed == ["SELECT current_database()"]  # no DROP was sent


@pytest.mark.skipif(not config.DATABASE_URL, reason="DATABASE_URL not set")
def test_count_rows_reads_nexus_dev_read_only():
    counts = rt.count_rows(config.DATABASE_URL, TABLES)
    assert set(counts) == set(TABLES) and all(isinstance(n, int) and n >= 0 for n in counts.values())


def test_the_scratch_database_and_tables_are_the_briefs():
    assert config.RESTORE_TEST_DATABASE == "nexus_restoretest"
    assert set(TABLES) == {"candles", "state_vectors", "signals", "doctrines", "econ_events", "macro_observations"}
    assert config.RESTORE_TEST_MAX_SHORTFALL == 0.05
