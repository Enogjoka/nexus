"""
Task P1b: ops/maintenance/backup_db.py and ops/healthchecks.py.

pg_dump / pg_restore are replaced by a fake runner except in one real test,
which dumps nexus_dev (read-only) into a temporary directory. No test ever
sends an HTTP request: healthchecks.ping is replaced, and its own tests mock
urllib.
"""
import os
import shutil
import stat
import subprocess
import urllib.error
from datetime import date, timedelta

import pytest

import config
from ops import healthchecks
from ops.maintenance import backup_db as bk

PING = "https://hc-ping.com/p1b-SECRET-uuid-backup"
DAY = date(2026, 12, 3)


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def _seed_dumps(directory, n, start=date(2026, 10, 1)):
    directory.mkdir(parents=True, exist_ok=True)
    names = []
    for i in range(n):
        name = bk.dump_name(start + timedelta(days=i))
        (directory / name).write_bytes(b"old dump")
        names.append(name)
    return names


class FakeRunner:
    """Stands in for subprocess.run: pg_dump writes --file, pg_restore --list answers."""

    def __init__(self, dump_rc=0, list_rc=0, list_out="; toc\n1; 0 0 TABLE DATA public candles nexus\n"):
        self.dump_rc, self.list_rc, self.list_out = dump_rc, list_rc, list_out
        self.calls = []

    def __call__(self, cmd, env=None, capture_output=True, text=True, timeout=None):
        self.calls.append((list(cmd), dict(env or {}), timeout))
        assert timeout is not None  # every external call is time-boxed
        if cmd[0] == "pg_dump":
            target = next(a.split("=", 1)[1] for a in cmd if a.startswith("--file="))
            if self.dump_rc == 0:
                with open(target, "wb") as handle:
                    handle.write(b"PGDMP fake")
            return subprocess.CompletedProcess(cmd, self.dump_rc, "", "pg_dump: error: boom" if self.dump_rc else "")
        if cmd[0] == "pg_restore":
            return subprocess.CompletedProcess(cmd, self.list_rc, self.list_out if self.list_rc == 0 else "",
                                               "pg_restore: error: bad archive" if self.list_rc else "")
        raise AssertionError(f"unexpected command {cmd}")


@pytest.fixture
def pings(monkeypatch):
    sent = []

    def fake_ping(url, fail=False, timeout=None):
        sent.append((url, fail, timeout))
        return True, "HTTP 200"

    monkeypatch.setattr(bk.healthchecks, "ping", fake_ping)
    return sent


# ---------------------------------------------------------------------------
# name pattern
# ---------------------------------------------------------------------------


def test_dump_name_pattern():
    assert bk.dump_name(DAY) == "nexus_2026-12-03.dump"
    assert bk.is_dump_name("nexus_2026-12-03.dump")
    for bad in [
        ".nexus_2026-12-03.dump.partial", "nexus_2026-12-03.dump.partial", "nexus_2026-12-3.dump",
        "nexus_dev_2026-12-03.dump", "xnexus_2026-12-03.dump", "nexus_2026-12-03.dump~",
        "nexus_2026-12-03.dump\n", "nexus_2026-12-03.sql", "LAST_RESTORE_TEST", "nexus_20261203.dump",
    ]:
        assert not bk.is_dump_name(bad), bad


def test_the_date_is_taken_in_europe_tirane():
    assert config.BACKUP_DATE_TIMEZONE == "Europe/Tirane"
    assert isinstance(bk.today(), date)


# ---------------------------------------------------------------------------
# retention
# ---------------------------------------------------------------------------


def test_retention_keeps_the_newest_14_and_deletes_only_matching_files(tmp_path):
    names = _seed_dumps(tmp_path, 20)
    keep_out = ["notes.txt", "nexus_2026-01-01.dump.bak", "nexus_dev.dump", ".nexus_2026-01-02.dump.partial",
                "LAST_RESTORE_TEST", "nexus_2026-1-01.dump"]
    for other in keep_out:
        (tmp_path / other).write_text("not a dump")
    (tmp_path / "nexus_2020-01-01.dump").mkdir()  # a directory with a matching name
    target = tmp_path / "elsewhere.bin"
    target.write_text("x")
    (tmp_path / "nexus_2019-01-01.dump").symlink_to(target)  # a symlink with a matching name

    removed = bk.prune(tmp_path, 14)

    assert removed == sorted(names, reverse=True)[14:]  # the 6 oldest
    for name in sorted(names)[6:]:
        assert (tmp_path / name).is_file()
    for name in sorted(names)[:6]:
        assert not (tmp_path / name).exists()
    for other in keep_out + ["nexus_2020-01-01.dump", "nexus_2019-01-01.dump", "elsewhere.bin"]:
        assert (tmp_path / other).exists() or (tmp_path / other).is_symlink(), other


def test_retention_with_fewer_than_14_removes_nothing(tmp_path):
    _seed_dumps(tmp_path, 5)
    assert bk.prune(tmp_path, 14) == []
    assert len(list(tmp_path.iterdir())) == 5


# ---------------------------------------------------------------------------
# the run
# ---------------------------------------------------------------------------


def test_success_writes_a_600_dump_in_a_700_dir_prunes_and_pings(tmp_path, pings, caplog):
    caplog.set_level("DEBUG")
    directory = tmp_path / "backups"
    old = _seed_dumps(directory, 15)
    os.chmod(directory, 0o755)
    runner = FakeRunner()

    assert bk.run_backup(directory, "nexus", 14, "postgresql:///nexus?host=/var/run/postgresql", PING,
                         runner=runner, day=DAY) == 0

    new = directory / "nexus_2026-12-03.dump"
    assert new.is_file() and _mode(new) == 0o600
    assert _mode(directory) == 0o700
    dumps = sorted(p.name for p in directory.iterdir() if bk.is_dump_name(p.name))
    assert len(dumps) == 14 and dumps[-1] == new.name
    assert not (directory / sorted(old)[0]).exists() and not (directory / sorted(old)[1]).exists()
    assert not list(directory.glob(".*partial"))
    assert pings == [(PING, False, config.HEALTHCHECK_TIMEOUT_SECONDS)]
    # pg_dump got the database by name and the connection through PG* variables
    dump_cmd, env, _ = runner.calls[0]
    assert dump_cmd[:3] == ["pg_dump", "--format=custom", "--dbname=nexus"]
    assert env["PGHOST"] == "/var/run/postgresql" and "PGDATABASE" not in env
    assert runner.calls[1][0][:2] == ["pg_restore", "--list"]
    assert PING not in caplog.text and "SECRET" not in caplog.text


def test_a_failed_verification_keeps_every_old_dump_and_pings_fail(tmp_path, pings):
    directory = tmp_path / "backups"
    old = _seed_dumps(directory, 16)
    before = {p.name: p.read_bytes() for p in directory.iterdir()}

    code = bk.run_backup(directory, "nexus", 14, None, PING, runner=FakeRunner(list_rc=1), day=DAY)

    assert code == 1
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == before  # all 16 old dumps, untouched
    assert len(old) == 16
    assert pings == [(PING, True, config.HEALTHCHECK_TIMEOUT_SECONDS)]


def test_a_dump_listing_no_table_data_fails_verification(tmp_path, pings):
    directory = tmp_path / "backups"
    _seed_dumps(directory, 15)
    code = bk.run_backup(directory, "nexus", 14, None, PING, runner=FakeRunner(list_out="; empty toc\n"), day=DAY)
    assert code == 1
    assert len([p for p in directory.iterdir() if bk.is_dump_name(p.name)]) == 15
    assert pings[-1][1] is True


def test_a_failed_pg_dump_keeps_old_dumps_and_pings_fail(tmp_path, pings):
    directory = tmp_path / "backups"
    _seed_dumps(directory, 15)
    before = sorted(p.name for p in directory.iterdir())
    assert bk.run_backup(directory, "nexus", 14, None, PING, runner=FakeRunner(dump_rc=1), day=DAY) == 1
    assert sorted(p.name for p in directory.iterdir()) == before
    assert pings == [(PING, True, config.HEALTHCHECK_TIMEOUT_SECONDS)]


def test_no_ping_key_means_no_ping_and_one_info_line(tmp_path, pings, caplog):
    caplog.set_level("INFO")
    assert bk.run_backup(tmp_path / "b", "nexus", 14, None, None, runner=FakeRunner(), day=DAY) == 0
    assert pings == []
    assert caplog.text.count("HC_PING_BACKUP not set") == 1


def test_a_password_in_database_url_never_reaches_the_command_line(tmp_path, pings):
    runner = FakeRunner()
    dsn = "postgresql://nexus:p1bPASSword@db.example:5433/nexus"
    assert bk.run_backup(tmp_path / "b", "nexus", 14, dsn, None, runner=runner, day=DAY) == 0
    for cmd, env, _ in runner.calls:
        assert "p1bPASSword" not in " ".join(cmd)
    assert runner.calls[0][1]["PGPASSWORD"] == "p1bPASSword"
    assert runner.calls[0][1]["PGPORT"] == "5433"


@pytest.mark.skipif(not (shutil.which("pg_dump") and shutil.which("pg_restore") and config.DATABASE_URL),
                    reason="pg_dump/pg_restore or DATABASE_URL not available")
def test_a_real_dump_of_nexus_dev_verifies(tmp_path):
    directory = tmp_path / "real"
    code = bk.run_backup(directory, "nexus_dev", 14, config.DATABASE_URL, None, day=DAY)
    assert code == 0
    dump = directory / "nexus_2026-12-03.dump"
    assert _mode(dump) == 0o600 and _mode(directory) == 0o700
    assert bk.verify_dump(dump, bk.pg_env(config.DATABASE_URL)) > 0


# ---------------------------------------------------------------------------
# ops/healthchecks.py with mocked HTTP
# ---------------------------------------------------------------------------


class _Resp:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def getcode(self):
        return self.status


def test_ping_success_and_fail_urls(monkeypatch):
    seen = []

    def urlopen(request, timeout=None):
        seen.append((request.full_url, timeout, request.get_method()))
        return _Resp(200)

    monkeypatch.setattr(healthchecks.urllib.request, "urlopen", urlopen)
    assert healthchecks.ping(PING, timeout=10) == (True, "HTTP 200")
    assert healthchecks.ping(PING + "/", fail=True, timeout=10) == (True, "HTTP 200")
    assert seen == [(PING, 10, "GET"), (PING + "/fail", 10, "GET")]


@pytest.mark.parametrize("error, expected", [
    (urllib.error.HTTPError(PING, 404, "Not Found", {}, None), "HTTP 404"),
    (urllib.error.URLError(f"could not reach {PING}"), "URLError (str)"),
    (TimeoutError(f"timed out talking to {PING}"), "timeout"),
    (ValueError(f"unknown url type: {PING}"), "ValueError"),
])
def test_ping_failures_never_carry_the_url(monkeypatch, error, expected):
    def urlopen(request, timeout=None):
        raise error

    monkeypatch.setattr(healthchecks.urllib.request, "urlopen", urlopen)
    ok, detail = healthchecks.ping(PING)
    assert ok is False and detail == expected
    assert "hc-ping" not in detail and "SECRET" not in detail


def test_ping_without_a_url_does_nothing(monkeypatch):
    monkeypatch.setattr(healthchecks.urllib.request, "urlopen", lambda *a, **k: pytest.fail("no request expected"))
    assert healthchecks.ping(None) == (False, "not configured")
    assert healthchecks.ping("") == (False, "not configured")
