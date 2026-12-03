"""
Task A: ops/mac/nexus, the operator's CLI on the iMac.

A stub ssh records its argument list and its stdin, so the tests see exactly
what would cross the wire, and prove a set-env value travels only on stdin.
"""
import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
CLI = REPO / "ops/mac/nexus"
SSH_STUB = r'''#!/bin/bash
printf '%s\n' "$@" > "$SSH_ARGS"
cat > "$SSH_STDIN"
echo "remote said ok"
exit "${FAKE_SSH_RC:-0}"
'''


@pytest.fixture(scope="module")
def stubs(tmp_path_factory):
    directory = tmp_path_factory.mktemp("cli-stubs")
    (directory / "ssh").write_text(SSH_STUB)
    (directory / "ssh").chmod(0o755)
    return directory


@pytest.fixture
def cli(tmp_path, stubs):
    def run(*args, stdin="", **extra):
        env = {"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(tmp_path),
               "SSH_ARGS": str(tmp_path / "ssh_args"), "SSH_STDIN": str(tmp_path / "ssh_stdin"), **extra}
        result = subprocess.run(["bash", str(CLI), *args], env=env, input=stdin, capture_output=True,
                                text=True, timeout=30)
        sent = (tmp_path / "ssh_args").read_text().splitlines() if (tmp_path / "ssh_args").exists() else None
        piped = (tmp_path / "ssh_stdin").read_text() if (tmp_path / "ssh_stdin").exists() else None
        return result, sent, piped
    return run


@pytest.mark.parametrize("args, remote", [
    (["status"], "status"),
    (["logs"], "logs"),
    (["logs", "500"], "logs 500"),
    (["logs", "100", "nexus-backup"], "logs 100 nexus-backup"),
    (["deploy"], "deploy"),
    (["deploy", "--force"], "deploy --force"),
    (["backup-now"], "backup-now"),
    (["restore-test"], "restore-test"),
    (["report-now"], "report-now"),
])
def test_commands_go_to_the_ops_host(cli, args, remote):
    result, sent, _ = cli(*args)
    assert result.returncode == 0 and "remote said ok" in result.stdout
    assert sent == ["-T", "nexus-ops", remote]


@pytest.mark.parametrize("key", ["HC_PING_DESK", "HC_PING_BACKUP", "HC_PING_RESTORE", "HC_PING_REPORT",
                                 "TWELVE_DATA_API_KEY"])
def test_set_env_sends_the_value_on_stdin_only(cli, key):
    value = "https://hc-ping.com/cli-SECRET-value"
    result, sent, piped = cli("set-env", key, stdin=value + "\n")
    assert result.returncode == 0
    assert sent == ["-T", "nexus-ops", f"set-env {key}"]
    assert piped == value + "\n"
    assert "SECRET" not in result.stdout + result.stderr + " ".join(sent)


def test_offsite_key_is_written_locally_600_and_replaces_the_old_line(cli, tmp_path):
    env_file = tmp_path / ".nexus_backup.env"
    env_file.write_text("HC_PING_OFFSITE=\nOTHER=1\n")
    result, sent, _ = cli("set-env", "HC_PING_OFFSITE", stdin="https://hc-ping.com/cli-OFFSITE\n")
    assert result.returncode == 0 and sent is None  # never leaves the iMac
    lines = env_file.read_text().splitlines()
    assert lines == ["OTHER=1", "HC_PING_OFFSITE=https://hc-ping.com/cli-OFFSITE"]
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert "OFFSITE" not in result.stdout.replace("HC_PING_OFFSITE", "")


@pytest.mark.parametrize("args", [
    [], ["bogus"], ["status", "extra"], ["deploy", "now"], ["deploy", "--force", "x"], ["logs", "1", "2", "3"],
    ["logs", "5;id"], ["set-env"], ["set-env", "DATABASE_URL"], ["set-env", "A", "B"],
])
def test_bad_usage_never_reaches_ssh(cli, args):
    result, sent, _ = cli(*args)
    assert result.returncode == 2 and sent is None
    assert "usage:" in result.stderr


def test_an_empty_value_changes_nothing(cli):
    result, sent, _ = cli("set-env", "HC_PING_DESK", stdin="\n")
    assert result.returncode == 1 and sent is None and "nothing entered" in result.stderr


@pytest.mark.parametrize("args", [["status"], ["deploy"], ["set-env", "HC_PING_DESK"]])
def test_the_remote_exit_code_comes_back(cli, args):
    result, _, _ = cli(*args, stdin="https://hc-ping.com/x\n", FAKE_SSH_RC="1")
    assert result.returncode == 1


def test_cli_passes_bash_n():
    assert subprocess.run(["bash", "-n", str(CLI)]).returncode == 0
