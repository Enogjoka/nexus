"""
Task P1b: the scripts and files the operator installs.

  * the four maintenance scripts start by path from the repo root, no PYTHONPATH;
  * shell scripts pass bash -n (shellcheck when installed; skipped otherwise);
  * pull_backups.sh and update_observatory.sh run for real against stubs
    (fake rsync/curl/systemctl/id/chown, real git) in a temporary HOME;
  * systemd units, the launchd plist and the runbook say what the brief says.
"""
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = ["archive_test_residue", "reembed", "backup_db", "restore_test"]
SHELL = [REPO / "ops/mac/pull_backups.sh", REPO / "ops/deploy/update_observatory.sh"]
URL = "https://hc-ping.com/p1b-SECRET-uuid-offsite"


def _env_without_pythonpath(**extra):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.update(extra)
    return env


# ---------------------------------------------------------------------------
# Part 5: started by path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", SCRIPTS)
def test_maintenance_script_starts_by_path_with_help(name):
    result = subprocess.run(
        [sys.executable, f"ops/maintenance/{name}.py", "--help"],
        cwd=REPO, env=_env_without_pythonpath(), capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("usage:")
    assert "ModuleNotFoundError" not in result.stderr


# ---------------------------------------------------------------------------
# shell syntax
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", SHELL, ids=lambda p: p.name)
def test_shell_scripts_pass_bash_n(path):
    result = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("path", SHELL, ids=lambda p: p.name)
def test_shell_scripts_pass_shellcheck(path):
    if not shutil.which("shellcheck"):
        pytest.skip("shellcheck not installed")
    result = subprocess.run(["shellcheck", str(path)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout


# ---------------------------------------------------------------------------
# pull_backups.sh, run against a fake rsync and curl in a temporary HOME
# ---------------------------------------------------------------------------

FAKE_RSYNC = """#!/bin/bash
printf '%s\\n' "$@" > "$HOME/rsync_args"
[ -n "${FAKE_RSYNC_FAIL:-}" ] && { echo "rsync: connection unexpectedly closed" >&2; exit 23; }
dest="${@: -1}"
for f in "$FAKE_SERVER"/nexus_*.dump "$FAKE_SERVER"/LAST_RESTORE_TEST; do
    [ -e "$f" ] && cp "$f" "$dest"
done
echo "receiving file list ... done"
exit 0
"""
FAKE_CURL = """#!/bin/bash
printf '%s\\n' "$@" > "$HOME/curl_args"
exit 0
"""


def _write_exec(path, text):
    path.write_text(text)
    path.chmod(0o755)


@pytest.fixture
def mac_home(tmp_path):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh/nexus_backup_ed25519").write_text("not a real key")
    server = tmp_path / "server"
    server.mkdir()
    for i in range(1, 34):  # 33 dumps on the "server"
        (server / f"nexus_2026-{(i - 1) // 28 + 10:02d}-{(i - 1) % 28 + 1:02d}.dump").write_bytes(b"PGDMP")
    (server / "LAST_RESTORE_TEST").write_text("PASS\n")
    (server / ".nexus_2026-12-31.dump.partial").write_text("partial")
    dest = home / "nexus_evidence/backups"
    dest.mkdir(parents=True)
    (dest / "nexus_2026-01-01.dump").write_bytes(b"old local")
    (dest / "notes.txt").write_text("keep me")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    _write_exec(stubs / "rsync", FAKE_RSYNC)
    _write_exec(stubs / "curl", FAKE_CURL)
    env_file = home / ".nexus_backup.env"
    env_file.write_text(f"HC_PING_OFFSITE={URL}\n")
    env_file.chmod(0o600)
    env = {"HOME": str(home), "PATH": f"{stubs}:/usr/bin:/bin", "FAKE_SERVER": str(server)}
    return home, dest, env


def _pull(env):
    return subprocess.run(["bash", str(REPO / "ops/mac/pull_backups.sh")], env=env,
                          capture_output=True, text=True, timeout=60)


pytestmark_mac = pytest.mark.skipif(sys.platform != "darwin", reason="the pull script runs on the iMac (BSD stat)")


@pytestmark_mac
def test_pull_copies_keeps_30_logs_and_pings(mac_home):
    home, dest, env = mac_home
    result = _pull(env)
    assert result.returncode == 0, result.stderr

    dumps = sorted(p.name for p in dest.iterdir() if re.fullmatch(r"nexus_\d{4}-\d{2}-\d{2}\.dump", p.name))
    assert len(dumps) == 30 and "nexus_2026-01-01.dump" not in dumps  # oldest 4 (incl. the local one) removed
    assert (dest / "notes.txt").exists() and (dest / "LAST_RESTORE_TEST").exists()
    assert stat.S_IMODE(dest.stat().st_mode) == 0o700

    args = (home / "rsync_args").read_text().splitlines()
    assert args[-2:] == ["nexus@100.73.239.74:./", f"{dest}/"]
    assert any(f"-i {home}/.ssh/nexus_backup_ed25519" in a and "BatchMode=yes" in a for a in args)
    assert "--include=nexus_*.dump" in args and "--exclude=*" in args
    assert URL in (home / "curl_args").read_text()  # pinged the right check

    log = (dest / "pull.log").read_text()
    assert "OK: 30 dumps held (newest nexus_2026-11-05.dump), 4 removed by retention" in log
    assert "ping: success ping sent" in log
    assert URL not in log and "SECRET" not in log
    assert URL not in result.stdout + result.stderr


@pytestmark_mac
def test_pull_refuses_an_env_file_that_is_not_600(mac_home):
    home, dest, env = mac_home
    (home / ".nexus_backup.env").chmod(0o644)
    assert _pull(env).returncode == 0
    log = (dest / "pull.log").read_text()
    assert "expected 600; not reading it" in log and "HC_PING_OFFSITE not set" in log
    assert not (home / "curl_args").exists()


@pytestmark_mac
def test_a_failed_rsync_exits_1_and_never_pings(mac_home):
    home, dest, env = mac_home
    env["FAKE_RSYNC_FAIL"] = "1"
    assert _pull(env).returncode == 1
    log = (dest / "pull.log").read_text()
    assert "FAIL: rsync exited non-zero" in log
    assert not (home / "curl_args").exists()
    assert (dest / "nexus_2026-01-01.dump").exists()  # nothing pruned after a failed pull


# ---------------------------------------------------------------------------
# update_observatory.sh with real git, stubbed root/chown/systemctl
# ---------------------------------------------------------------------------

STUB_ID = "#!/bin/bash\n[ \"$1\" = \"-u\" ] && { echo \"${FAKE_UID:-0}\"; exit 0; }\nexec /usr/bin/id \"$@\"\n"
STUB_CHOWN = "#!/bin/bash\nprintf '%s\\n' \"$*\" >> \"$CALLS\"\n"
STUB_SYSTEMCTL = "#!/bin/bash\nprintf 'systemctl %s\\n' \"$*\" >> \"$CALLS\"\n[ \"$1\" = \"is-active\" ] && echo active\nexit 0\n"
STUB_SLEEP = "#!/bin/bash\nexit 0\n"


def _git(cwd, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo, name):
    (repo / name).write_text(name)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", f"commit {name}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def obs(tmp_path):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    _git(src, "init", "-q", "-b", "main")
    _commit(src, "a")
    _git(tmp_path, "clone", "-q", "--branch", "main", str(src), str(dst))
    script = tmp_path / "update_observatory.sh"
    text = (REPO / "ops/deploy/update_observatory.sh").read_text()
    text = text.replace("SRC=/home/nexus/nexus", f"SRC={src}").replace("DST=/home/observatory/nexus", f"DST={dst}")
    script.write_text(text)
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in (("id", STUB_ID), ("chown", STUB_CHOWN), ("systemctl", STUB_SYSTEMCTL), ("sleep", STUB_SLEEP)):
        _write_exec(stubs / name, body)
    calls = tmp_path / "calls"
    env = dict(os.environ, PATH=f"{stubs}:{os.path.dirname(shutil.which('git'))}:/usr/bin:/bin", CALLS=str(calls))
    return src, dst, script, env, calls


def _update(script, env):
    return subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=60)


def test_update_observatory_fast_forwards_chowns_restarts_and_prints(obs):
    src, dst, script, env, calls = obs
    new = _commit(src, "b")
    result = _update(script, env)
    assert result.returncode == 0, result.stderr
    assert _git(dst, "rev-parse", "HEAD") == new
    assert f"-> {new[:7]} commit b" in result.stdout
    assert "nexus-observatory.service: active" in result.stdout
    recorded = calls.read_text()
    assert f"-R observatory:observatory {dst}" in recorded
    assert "systemctl restart nexus-observatory.service" in recorded


def test_update_observatory_refuses_a_non_fast_forward(obs):
    src, dst, script, env, calls = obs
    _commit(src, "b")
    local = _commit(dst, "diverged")
    result = _update(script, env)
    assert result.returncode == 1
    assert "REFUSED: main in" in result.stderr and "not a fast-forward" in result.stderr
    assert _git(dst, "rev-parse", "HEAD") == local
    assert not calls.exists()  # no chown, no restart


def test_update_observatory_refuses_another_branch_and_non_root(obs):
    src, dst, script, env, calls = obs
    _git(dst, "checkout", "-q", "-b", "other")
    result = _update(script, env)
    assert result.returncode == 1 and "is on branch 'other', not main" in result.stderr

    _git(dst, "checkout", "-q", "main")
    result = _update(script, dict(env, FAKE_UID="1000"))
    assert result.returncode == 1 and "REFUSED: run as root" in result.stderr
    assert not calls.exists()


def test_update_observatory_names_both_safe_directories():
    text = (REPO / "ops/deploy/update_observatory.sh").read_text()
    assert 'safe.directory="$SRC"' in text and 'safe.directory="$DST"' in text
    assert "SRC=/home/nexus/nexus" in text and "DST=/home/observatory/nexus" in text


# ---------------------------------------------------------------------------
# systemd units, launchd plist, runbook
# ---------------------------------------------------------------------------


def _unit(name):
    values = {}
    for line in (REPO / "ops/deploy/systemd" / name).read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            key, _, value = line.partition("=")
            values.setdefault(key.strip(), value.strip())
    return values


@pytest.mark.parametrize("service, script", [("nexus-backup.service", "backup_db.py"),
                                             ("nexus-restore-test.service", "restore_test.py")])
def test_services_run_as_nexus_by_path(service, script):
    unit = _unit(service)
    assert unit["User"] == "nexus" and unit["Group"] == "nexus" and unit["Type"] == "oneshot"
    assert unit["WorkingDirectory"] == "/home/nexus/nexus"
    assert unit["ExecStart"] == f"/home/nexus/venv/bin/python ops/maintenance/{script}"
    assert (REPO / "ops/maintenance" / script).is_file()


def test_timers_use_the_tirane_timezone():
    backup = _unit("nexus-backup.timer")
    restore = _unit("nexus-restore-test.timer")
    assert backup["OnCalendar"] == "*-*-* 00:30:00 Europe/Tirane"
    assert restore["OnCalendar"] == "Sun *-*-01..07 03:00:00 Europe/Tirane"  # the first Sunday
    assert backup["Unit"] == "nexus-backup.service" and restore["Unit"] == "nexus-restore-test.service"
    assert backup["Persistent"] == restore["Persistent"] == "true"


def test_launchd_agent_runs_daily_at_8():
    with open(REPO / "ops/mac/com.nexus.pullbackups.plist", "rb") as handle:
        plist = plistlib.load(handle)
    assert plist["Label"] == "com.nexus.pullbackups"
    assert plist["StartCalendarInterval"] == {"Hour": 8, "Minute": 0}
    assert plist["ProgramArguments"][-1] == 'exec "$HOME/nexus_evidence/bin/pull_backups.sh"'


def _runbook():
    return (REPO / "docs/ops/RUNBOOK-P1B.md").read_text()


def test_runbook_commands_have_no_asterisks_no_double_underscores_and_no_sudo():
    blocks = re.findall(r"```\n(.*?)```", _runbook(), re.S)
    assert len(blocks) >= 15
    for block in blocks:
        assert "*" not in block, block
        assert "__" not in block, block
        assert not re.search(r"\bsudo\b", block), block


def test_runbook_names_prompts_checks_and_the_restricted_key():
    text = _runbook()
    prompts = set(re.findall(r"^Prompt: (\S+)", text, re.M))
    assert prompts == {"eris@Enos-iMac", "root@ubuntu", "nexus@ubuntu"}
    for row in ("| nexus-desk | 5 minutes | 10 minutes |", "| nexus-backup | 1 day | 2 hours |",
                "| nexus-restore-test | 31 days | 2 days |", "| nexus-offsite | 1 day | 1 day |"):
        assert row in text
    assert 'command="/usr/bin/rrsync -ro /home/nexus/backups",restrict' in text
    assert 'su postgres -c "createdb --owner=nexus nexus_restoretest"' in text
    assert "usermod -s /bin/bash nexus" in text
    assert "--dry-run" in text and "nexus@100.73.239.74:./" in text
    for key in ("HC_PING_DESK=", "HC_PING_BACKUP=", "HC_PING_RESTORE=", "HC_PING_OFFSITE="):
        assert key in text
    assert "hc-ping.com/" in text and not re.search(r"hc-ping\.com/[0-9a-f]{8}-", text)  # no real UUID


# ---------------------------------------------------------------------------
# Task A: the evening report, its units, the operator's setup page
# ---------------------------------------------------------------------------


def test_evening_report_starts_by_path_with_help():
    result = subprocess.run([sys.executable, "ops/reports/evening_report.py", "--help"], cwd=REPO,
                            env=_env_without_pythonpath(), capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("usage:")


def test_evening_report_unit_and_timer():
    service = _unit("nexus-evening-report.service")
    timer = _unit("nexus-evening-report.timer")
    assert service["User"] == "nexus" and service["Type"] == "oneshot"
    assert service["ExecStart"] == "/home/nexus/venv/bin/python ops/reports/evening_report.py"
    assert timer["OnCalendar"] == "*-*-* 20:00:00 Europe/Tirane"  # weekends included
    assert timer["Persistent"] == "true" and timer["Unit"] == "nexus-evening-report.service"


def test_operator_setup_page_has_the_one_line_and_no_forbidden_characters():
    text = (REPO / "docs/ops/OPERATOR-SETUP.md").read_text()
    line = ('su -s /bin/bash - nexus -c "cd ~/nexus && git pull --ff-only" && '
            'bash /home/nexus/nexus/ops/deploy/install_ops_access.sh')
    assert line in text
    assert "*" not in text and "__" not in text
    assert not re.search(r"\bsudo\b", text)
    assert "SETUP OK: all 15 checks PASS" in text
