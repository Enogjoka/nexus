"""
Task A: ops/deploy/nexus-ops, the restricted remote control.

Runs a copy of the script whose configuration block points into a temporary
root, with stubs for su (runs the command as the test user and marks which
account it stood for), systemctl, journalctl, id, chown, sleep, free and date.
git is real; a wrapper in front of it records the account every git call ran
under, which proves root never runs git in either checkout.
"""
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SECRET = "https://hc-ping.com/aops-SECRET-desk"

STUBS = {
    "su": r'''#!/bin/bash
[ "$1" = "-s" ] && shift 2
user=$1; shift
[ "$1" = "-c" ] || { echo "su stub: expected -c" >&2; exit 99; }
printf 'su %s\n' "$user" >> "$CALLS"
export STUB_ACCOUNT=$user
exec /bin/bash -c "$2"
''',
    "systemctl": r'''#!/bin/bash
printf 'systemctl %s\n' "$*" >> "$CALLS"
case $1 in
  is-active) echo "${FAKE_ACTIVE:-active}" ;;
  show) echo "Thu 2026-12-03 10:00:00 UTC" ;;
  list-timers) echo "NEXT LEFT LAST PASSED UNIT ACTIVATES" ;;
  start) exit "${FAKE_START_RC:-0}" ;;
  restart) exit "${FAKE_RESTART_RC:-0}" ;;
esac
exit 0
''',
    "journalctl": r'''#!/bin/bash
printf 'journalctl %s\n' "$*" >> "$CALLS"
[ -n "${FAKE_JOURNAL:-}" ] && cat "$FAKE_JOURNAL"
exit 0
''',
    "id": '#!/bin/bash\n[ "$1" = "-u" ] && { echo "${FAKE_UID:-0}"; exit 0; }\nexec /usr/bin/id "$@"\n',
    "chown": "#!/bin/bash\nprintf 'chown %s\\n' \"$*\" >> \"$CALLS\"\n",
    "sleep": "#!/bin/bash\nexit 0\n",
    "free": "#!/bin/bash\necho '               total        used        free'\necho 'Mem:            1967         812         310'\n",
    "date": r'''#!/bin/bash
if [ -n "${FAKE_TIRANE:-}" ] && [ "${1:-}" = "+%u %H%M" ]; then echo "$FAKE_TIRANE"; exit 0; fi
exec /bin/date "$@"
''',
}
GIT_WRAPPER = '#!/bin/bash\nprintf "git account=%s\\n" "${STUB_ACCOUNT:-ROOT}" >> "$CALLS"\nexec REAL_GIT "$@"\n'
PY_STUB = r'''#!/bin/bash
printf 'python %s\n' "$1" >> "$CALLS"
if [ "$1" = "-c" ]; then echo "migrations applied: none"; exit "${FAKE_MIGRATE_RC:-0}"; fi
if [ "$1" = "ops/deploy/preflight.py" ]; then echo "PREFLIGHT ${FAKE_PREFLIGHT_WORD:-PASSED}"; exit "${FAKE_PREFLIGHT_RC:-0}"; fi
exit 0
'''


def _write_exec(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


def _git(cwd, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    env.pop("CALLS", None)
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo, name):
    (repo / name).write_text(name)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", f"commit {name}")
    return _git(repo, "rev-parse", "--short", "HEAD")


class Ops:
    """A temporary server root. Built once per module as a template, copied per test."""

    def __init__(self, tmp_path, template=None):
        if not shutil.which("git"):
            pytest.skip("git not installed")
        self.tmp = tmp_path
        self.prefix = tmp_path / "root"
        self.nexus_home = self.prefix / "home/nexus"
        self.repo = self.nexus_home / "nexus"
        self.obs_home = self.prefix / "home/observatory"
        self.obs_repo = self.obs_home / "nexus"
        self.backups = self.nexus_home / "backups"
        self.log = self.prefix / "var/log/nexus-ops.log"
        self.calls = tmp_path / "calls"
        self.origin = tmp_path / "origin.git"
        self.work = tmp_path / "work"
        if template is None:
            self._build()
        else:
            for name in ("root", "origin.git", "work"):
                shutil.copytree(template.tmp / name, tmp_path / name, symlinks=True)
            self.first = template.first
            _git(self.work, "remote", "set-url", "origin", str(self.origin))
            _git(self.repo, "remote", "set-url", "origin", str(self.origin))
            # Reuse the template's executables: macOS scans every NEW executable
            # on its first exec, which made each test about a second slower.
            venv_py = self.nexus_home / "venv/bin/python"
            venv_py.unlink()
            venv_py.symlink_to(template.nexus_home / "venv/bin/python")
        self.stubs = template.stubs if template is not None else self._write_stubs()
        self._install_script()

    def _build(self):
        for d in (self.backups, self.nexus_home / "ops", self.obs_home, self.prefix / "var/log",
                  self.prefix / "var/run"):
            d.mkdir(parents=True, exist_ok=True)
        self.work.mkdir()
        _git(self.work, "init", "-q", "-b", "main")
        self.first = _commit(self.work, "a")
        _git(self.tmp, "clone", "-q", "--bare", str(self.work), str(self.origin))
        _git(self.work, "remote", "add", "origin", str(self.origin))
        _git(self.tmp, "clone", "-q", "--branch", "main", str(self.origin), str(self.repo))
        _git(self.tmp, "clone", "-q", "--branch", "main", str(self.origin), str(self.obs_repo))
        (self.repo / ".env").write_text(f"DATABASE_URL=postgresql:///nexus\nHC_PING_DESK={SECRET}\n")
        (self.repo / ".env").chmod(0o600)
        _write_exec(self.nexus_home / "venv/bin/python", PY_STUB)

    def _write_stubs(self):
        stubs = self.tmp / "stubs"
        for name, body in STUBS.items():
            _write_exec(stubs / name, body)
        _write_exec(stubs / "git", GIT_WRAPPER.replace("REAL_GIT", shutil.which("git")))
        return stubs

    def _install_script(self):
        stubs = self.stubs
        text = (REPO / "ops/deploy/nexus-ops").read_text()
        config_path = "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        assert text.count(config_path) == 1 and text.count('PREFIX=""') == 1
        text = text.replace(config_path, f"PATH={stubs}:/usr/bin:/bin:/usr/sbin:/sbin")
        text = text.replace('PREFIX=""', f'PREFIX="{self.prefix}"')
        self.script = self.tmp / "nexus-ops"
        self.script.write_text(text)

    def run(self, command, stdin=None, **env):
        full = {"PATH": "/usr/bin:/bin", "HOME": str(self.tmp), "CALLS": str(self.calls),
                "SSH_ORIGINAL_COMMAND": command, **env}
        if command is None:
            full.pop("SSH_ORIGINAL_COMMAND")
        return subprocess.run(["bash", str(self.script)], env=full, input=stdin, capture_output=True,
                              text=True, timeout=120)

    def calls_text(self):
        return self.calls.read_text() if self.calls.exists() else ""

    def push_new_commit(self, name="b"):
        short = _commit(self.work, name)
        _git(self.work, "push", "-q", "origin", "main")
        return short


@pytest.fixture(scope="module")
def _template(tmp_path_factory):
    return Ops(tmp_path_factory.mktemp("nexus-ops-template"))


@pytest.fixture
def ops(tmp_path, _template):
    return Ops(tmp_path, template=_template)


# ---------------------------------------------------------------------------
# refusals
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", [
    None, "", "bash", "rm -rf /", "status; reboot", "status && id", "status extra", "STATUS",
    "deploy now", "logs $(id)", "logs 0", "logs 2001", "logs 10 sshd", "logs 10 nexus nexus-backup 5",
    "backup-now please", "set-env", "set-env HC_PING_DESK extra", "x" * 300, "scp -t /root",
])
def test_everything_else_is_refused_in_one_line_with_exit_2(ops, command):
    result = ops.run(command)
    assert result.returncode == 2, (command, result.stdout, result.stderr)
    assert result.stderr.startswith("REFUSED: ") and result.stderr.count("\n") == 1
    assert "systemctl" not in ops.calls_text() and "su " not in ops.calls_text()
    assert ops.log.read_text().strip().endswith("exit=2")


def test_refuses_unless_root(ops):
    result = ops.run("status", FAKE_UID="1000")
    assert result.returncode == 2 and "must run as root" in result.stderr


# ---------------------------------------------------------------------------
# status and logs
# ---------------------------------------------------------------------------


def test_status_reports_everything_and_never_a_key_value(ops):
    dump = ops.backups / "nexus_2026-12-03.dump"
    dump.write_bytes(b"x")
    (ops.backups / "LAST_RESTORE_TEST").write_text("2026-12-03T03:00:00+01:00 PASS dump=nexus_2026-12-02.dump\n")
    (ops.prefix / "var/run/reboot-required").write_text("*** System restart required ***\n")
    (ops.prefix / "var/run/reboot-required.pkgs").write_text("linux-image-generic\n")

    result = ops.run("status")
    out = result.stdout
    assert result.returncode == 0, result.stderr
    for words in ("nexus.service", "nexus-observatory.service", "active (since Thu 2026-12-03 10:00:00 UTC)",
                  "timers:", f"{ops.first} commit a", "last backup: nexus_2026-12-03.dump, 0 min old",
                  "last restore test: 2026-12-03T03:00:00+01:00 PASS", "reboot required: YES (linux-image-generic",
                  "healthchecks keys: HC_PING_DESK SET, HC_PING_BACKUP not set, HC_PING_RESTORE not set, "
                  "HC_PING_REPORT not set", "deploy lock: off"):
        assert words in out, words
    assert out.count(f"{ops.first} commit a") == 2  # both checkouts
    assert "SECRET" not in out and "hc-ping" not in out
    assert "systemctl list-timers --all --no-pager nexus-backup.timer nexus-restore-test.timer " \
           "nexus-evening-report.timer" in ops.calls_text()


@pytest.mark.parametrize("command, expected", [
    ("logs", "journalctl -u nexus.service -n 200 --no-pager -o short-iso"),
    ("logs 50", "journalctl -u nexus.service -n 50 --no-pager -o short-iso"),
    ("logs 2000 nexus-observatory", "journalctl -u nexus-observatory.service -n 2000 --no-pager -o short-iso"),
    ("logs nexus-backup.service 7", "journalctl -u nexus-backup.service -n 7 --no-pager -o short-iso"),
    ("logs 1 nexus-restore-test", "journalctl -u nexus-restore-test.service -n 1 --no-pager -o short-iso"),
    ("logs nexus-evening-report", "journalctl -u nexus-evening-report.service -n 200 --no-pager -o short-iso"),
])
def test_logs(ops, command, expected):
    result = ops.run(command)
    assert result.returncode == 0, result.stderr
    assert expected in ops.calls_text()


# ---------------------------------------------------------------------------
# deploy
# ---------------------------------------------------------------------------


def _journal(ops, *lines):
    path = ops.tmp / "journal"
    path.write_text("\n".join(lines) + "\n")
    return str(path)


def test_deploy_ok_end_to_end(ops):
    new = ops.push_new_commit()
    journal = _journal(ops, "2026-12-03 INFO     [MainThread] backend: starting 11 agents",
                       "2026-12-03 INFO     [MainThread] backend: agent data started (loop)",
                       "2026-12-03 INFO     [nexus-telegram] backend: agent telegram registered (subscriptions active)",
                       "2026-12-03 ERROR    [nexus-news] sensors.news: feed timed out")
    result = ops.run("deploy", FAKE_JOURNAL=journal)
    out = result.stdout
    assert result.returncode == 0, out + result.stderr
    assert out.strip().splitlines()[-1] == f"DEPLOY OK {new}"
    assert _git(ops.repo, "rev-parse", "--short", "HEAD") == new
    assert _git(ops.obs_repo, "rev-parse", "--short", "HEAD") == new
    assert not (ops.obs_home / ".nexus-deploy.bundle").exists()
    for words in ("migrations applied: none", "PREFLIGHT PASSED", "nexus.service: active after 60s",
                  "starting 11 agents", "agent data started (loop)", "agent telegram registered",
                  "ERROR    [nexus-news] sensors.news: feed timed out", "nexus-observatory.service: active"):
        assert words in out, words
    calls = ops.calls_text()
    assert calls.index("python -c") < calls.index("python ops/deploy/preflight.py") \
        < calls.index("systemctl restart nexus.service") < calls.index("systemctl restart nexus-observatory.service")
    assert f"chown -R observatory:observatory {ops.obs_repo}" in calls
    # Root never ran git: every git call happened inside su as nexus or observatory.
    git_accounts = [line.split("=", 1)[1] for line in calls.splitlines() if line.startswith("git account=")]
    assert git_accounts and set(git_accounts) <= {"nexus", "observatory"}


def test_deploy_refuses_a_non_fast_forward(ops):
    ops.push_new_commit()
    _commit(ops.repo, "local-divergence")
    result = ops.run("deploy")
    assert result.returncode == 1
    assert "origin/main is not a fast-forward of HEAD" in result.stdout
    assert result.stdout.strip().endswith("DEPLOY FAILED fetch")
    assert "systemctl restart" not in ops.calls_text()


@pytest.mark.parametrize("env, step", [
    ({"FAKE_MIGRATE_RC": "1"}, "migrations"),
    ({"FAKE_PREFLIGHT_RC": "1", "FAKE_PREFLIGHT_WORD": "FAILED"}, "preflight"),
])
def test_deploy_aborts_before_any_restart(ops, env, step):
    ops.push_new_commit()
    result = ops.run("deploy", **env)
    assert result.returncode == 1 and result.stdout.strip().endswith(f"DEPLOY FAILED {step}")
    assert "systemctl restart" not in ops.calls_text()


def test_deploy_fails_when_the_service_is_not_active_after_the_wait(ops):
    ops.push_new_commit()
    result = ops.run("deploy", FAKE_ACTIVE="failed")
    assert result.returncode == 1 and result.stdout.strip().endswith("DEPLOY FAILED restart")
    assert "nexus-observatory" not in ops.calls_text()


def test_deploy_refuses_a_diverged_observatory_checkout(ops):
    ops.push_new_commit()
    _commit(ops.obs_repo, "obs-divergence")
    result = ops.run("deploy")
    assert result.returncode == 1 and result.stdout.strip().endswith("DEPLOY FAILED observatory")
    assert "not a fast-forward of the observatory checkout" in result.stdout
    assert "systemctl restart nexus-observatory.service" not in ops.calls_text()


# ---------------------------------------------------------------------------
# the ticket-window lock
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tickets_live, now, force, allowed", [
    (True, "3 1500", False, False),    # Wednesday 15:00 Tirane: locked
    (True, "1 1400", False, False),    # Monday 14:00: locked from the first minute
    (True, "5 1959", False, False),    # Friday 19:59: still locked
    (True, "3 2000", False, True),     # 20:00: open again
    (True, "3 1359", False, True),
    (True, "6 1500", False, True),     # Saturday
    (True, "7 1500", False, True),     # Sunday
    (True, "3 1500", True, True),      # --force inside the window
    (False, "3 1500", False, True),    # no TICKETS_LIVE: deploy at any time
])
def test_ticket_window_lock(ops, tickets_live, now, force, allowed):
    if tickets_live:
        (ops.nexus_home / "ops/TICKETS_LIVE").write_text("")
    ops.push_new_commit()
    result = ops.run("deploy --force" if force else "deploy", FAKE_TIRANE=now)
    log = ops.log.read_text()
    if allowed:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "DEPLOY OK" in result.stdout
    else:
        assert result.returncode == 2 and "deploys are locked on weekdays 14:00 to 20:00" in result.stderr
        assert "su " not in ops.calls_text()  # nothing fetched
        assert "lock=refused" in log
    if force and tickets_live:
        assert "force=used-in-ticket-window" in log and "WARNING: deploying inside the ticket window" in result.stdout


# ---------------------------------------------------------------------------
# one-shot jobs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command, unit, label", [
    ("backup-now", "nexus-backup.service", "BACKUP"),
    ("restore-test", "nexus-restore-test.service", "RESTORE-TEST"),
    ("report-now", "nexus-evening-report.service", "REPORT"),
])
@pytest.mark.parametrize("rc", [0, 1])
def test_jobs_run_once_and_print_their_result(ops, command, unit, label, rc):
    (ops.backups / "LAST_RESTORE_TEST").write_text("2026-12-03T03:00:00+01:00 PASS dump=nexus_2026-12-02.dump\n")
    journal = _journal(ops, f"{label.lower()}: the job's own output")
    result = ops.run(command, FAKE_START_RC=str(rc), FAKE_JOURNAL=journal)
    assert result.returncode == rc
    assert f"systemctl start {unit}" in ops.calls_text()
    assert f"{label.lower()}: the job's own output" in result.stdout
    assert (f"{label} OK" if rc == 0 else f"{label} FAILED") in result.stdout
    if command == "restore-test":
        assert "LAST_RESTORE_TEST: 2026-12-03T03:00:00+01:00 PASS" in result.stdout


# ---------------------------------------------------------------------------
# set-env
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["HC_PING_DESK", "HC_PING_BACKUP", "HC_PING_RESTORE", "HC_PING_REPORT",
                                 "TWELVE_DATA_API_KEY"])
def test_set_env_whitelist_writes_600_and_never_echoes(ops, key):
    value = "https://hc-ping.com/aops-NEWVALUE-1234" if key.startswith("HC") else "td-NEWVALUE-0123456789abcdef"
    result = ops.run(f"set-env {key}", stdin=value + "\n")
    assert result.returncode == 0, result.stderr
    env = (ops.repo / ".env").read_text().splitlines()
    assert f"{key}={value}" in env and env.count(f"{key}={value}") == 1
    assert "DATABASE_URL=postgresql:///nexus" in env
    if key != "HC_PING_DESK":
        assert f"HC_PING_DESK={SECRET}" in env  # other keys untouched
    else:
        assert f"HC_PING_DESK={SECRET}" not in env  # replaced, not duplicated
    assert stat.S_IMODE((ops.repo / ".env").stat().st_mode) == 0o600
    assert "NEWVALUE" not in result.stdout + result.stderr + ops.log.read_text() + ops.calls_text()
    assert f"action=set-env key={key} exit=0" in ops.log.read_text()
    assert "su nexus" in ops.calls_text()  # written as nexus, not as root


@pytest.mark.parametrize("key", ["DATABASE_URL", "ANTHROPIC_API_KEY", "HC_PING_OFFSITE", "TELEGRAM_BOT_TOKEN",
                                 "PATH", "hc_ping_desk"])
def test_set_env_refuses_keys_outside_the_whitelist(ops, key):
    before = (ops.repo / ".env").read_text()
    result = ops.run(f"set-env {key}", stdin="https://example.invalid/x\n")
    assert result.returncode == 2 and "is not allowed" in result.stderr
    assert (ops.repo / ".env").read_text() == before


@pytest.mark.parametrize("value", ["", "has space", 'quote"d', "dollar$HOME", "back`tick`", "semi;colon",
                                   "x" * 513, "tab\there"])
def test_set_env_refuses_bad_values_without_echoing_them(ops, value):
    before = (ops.repo / ".env").read_text()
    result = ops.run("set-env HC_PING_BACKUP", stdin=value + "\n")
    assert result.returncode == 2 and "value rejected" in result.stderr
    assert (ops.repo / ".env").read_text() == before
    if value:
        assert value not in result.stderr + ops.log.read_text()


def test_set_env_reads_only_the_first_line(ops):
    result = ops.run("set-env HC_PING_REPORT", stdin="https://hc-ping.com/first\nSECOND_LINE=evil\n")
    assert result.returncode == 0
    env = (ops.repo / ".env").read_text()
    assert "HC_PING_REPORT=https://hc-ping.com/first" in env and "SECOND_LINE" not in env


# ---------------------------------------------------------------------------
# the call log
# ---------------------------------------------------------------------------


def test_every_call_is_logged_with_action_time_and_exit_code(ops):
    ops.run("status")
    ops.run("logs 5")
    ops.run("bogus")
    ops.run("set-env HC_PING_DESK", stdin="https://hc-ping.com/aops-LOGCHECK\n")
    lines = ops.log.read_text().splitlines()
    assert len(lines) == 4
    assert lines[0].endswith("action=status exit=0")
    assert lines[1].endswith("action=logs n=5 unit=nexus.service exit=0")
    assert lines[2].endswith("action=refused exit=2")
    assert lines[3].endswith("action=set-env key=HC_PING_DESK exit=0")
    assert all(line[:4].isdigit() and "T" in line.split()[0] for line in lines)
    assert "LOGCHECK" not in ops.log.read_text()
    assert stat.S_IMODE(ops.log.stat().st_mode) == 0o600


def test_script_passes_bash_n_and_shellcheck_when_available():
    assert subprocess.run(["bash", "-n", str(REPO / "ops/deploy/nexus-ops")]).returncode == 0
    if shutil.which("shellcheck"):
        assert subprocess.run(["shellcheck", str(REPO / "ops/deploy/nexus-ops")]).returncode == 0
