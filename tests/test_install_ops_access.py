"""
Task A: ops/deploy/install_ops_access.sh in a temporary root.

Privileged commands are stubs that keep their state in files (the passwd
line, which databases exist, which timers are enabled), so a second run sees
what the first one did. Idempotence is proved by snapshotting the whole
temporary root and the stub state after each run.
"""
import hashlib
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
UNITS = ["nexus-backup.service", "nexus-backup.timer", "nexus-restore-test.service", "nexus-restore-test.timer",
         "nexus-evening-report.service", "nexus-evening-report.timer"]
TIMERS = [u for u in UNITS if u.endswith(".timer")]

STUBS = {
    "id": '#!/bin/bash\n[ "$1" = "-u" ] && { echo "${FAKE_UID:-0}"; exit 0; }\nexec /usr/bin/id "$@"\n',
    "chown": "#!/bin/bash\nprintf 'chown %s\\n' \"$*\" >> \"$CALLS\"\n",
    "su": r'''#!/bin/bash
[ "$1" = "-s" ] && shift 2
user=$1; shift
[ "$1" = "-c" ] || exit 99
printf 'su %s\n' "$user" >> "$CALLS"
exec /bin/bash -c "$2"
''',
    "getent": '#!/bin/bash\ngrep "^$2:" "$STATE/passwd"\n',
    "usermod": r'''#!/bin/bash
printf 'usermod %s\n' "$*" >> "$CALLS"
sed -i.bak "s#^\($3:.*:\)[^:]*\$#\1$2#" "$STATE/passwd" && rm -f "$STATE/passwd.bak"
''',
    "psql": r'''#!/bin/bash
query=${@: -1}
case $query in
  *"SELECT 1 FROM pg_database"*) [ -f "$STATE/db_nexus_restoretest" ] && echo 1 ;;
  *pg_get_userbyid*) [ -f "$STATE/db_nexus_restoretest" ] && cat "$STATE/db_nexus_restoretest" ;;
esac
exit 0
''',
    "createdb": r'''#!/bin/bash
printf 'createdb %s\n' "$*" >> "$CALLS"
owner=${1#--owner=}
echo "$owner" > "$STATE/db_$2"
''',
    "sshd": '#!/bin/bash\necho "permitrootlogin ${FAKE_PRL:-yes}"\n',
    "systemctl": r'''#!/bin/bash
printf 'systemctl %s\n' "$*" >> "$CALLS"
case $1 in
  is-enabled) [ -f "$STATE/enabled_$2" ] && echo enabled || echo disabled ;;
  is-active) [ -f "$STATE/enabled_$2" ] && echo active || echo inactive ;;
  enable) touch "$STATE/enabled_$3" ;;
esac
exit 0
''',
    "systemd-analyze": r'''#!/bin/bash
printf 'systemd-analyze %s\n' "$*" >> "$CALLS"
[ "${FAKE_VERIFY_RC:-0}" = 0 ] || { echo "nexus-backup.service: bad setting"; exit 1; }
''',
    "tailscale": '#!/bin/bash\nprintf \'{\\n  "RunSSH": %s,\\n  "WantRunning": true\\n}\\n\' "${FAKE_TS_SSH:-false}"\n',
    "ss": '#!/bin/bash\necho "LISTEN 0      4096         0.0.0.0:22        0.0.0.0:*"\n',
}


def _write_exec(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


def _keygen(path, comment):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(path)], check=True)
    return Path(str(path) + ".pub").read_text().strip()


class Server:
    def __init__(self, tmp_path, stubs):
        self.tmp = tmp_path
        self.prefix = tmp_path / "root"
        self.state = tmp_path / "state"
        self.calls = tmp_path / "calls"
        self.state.mkdir()
        (self.state / "passwd").write_text("nexus:x:998:998::/home/nexus:/usr/sbin/nologin\n")
        deploy = self.prefix / "home/nexus/nexus/ops/deploy"
        (deploy / "systemd").mkdir(parents=True)
        shutil.copy(REPO / "ops/deploy/nexus-ops", deploy / "nexus-ops")
        for unit in UNITS:
            shutil.copy(REPO / "ops/deploy/systemd" / unit, deploy / "systemd" / unit)
        (deploy / "keys").mkdir()
        keys = tmp_path / "keys"
        keys.mkdir()
        self.ops_key = _keygen(keys / "ops", "nexus-ops")
        self.backup_key = _keygen(keys / "backup", "nexus-backup-pull")
        (deploy / "keys/mac_ops_ed25519.pub").write_text(self.ops_key + "\n")
        (deploy / "keys/mac_backup_ed25519.pub").write_text(self.backup_key + "\n")
        (self.prefix / "etc/ssh").mkdir(parents=True)
        _keygen(self.prefix / "etc/ssh/ssh_host_ed25519_key", "host")
        _write_exec(self.prefix / "usr/bin/rrsync", "#!/bin/sh\n")
        (self.prefix / "home/nexus/backups").mkdir()
        self.stubs = stubs
        text = (REPO / "ops/deploy/install_ops_access.sh").read_text()
        default_path = "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        assert text.count(default_path) == 1 and text.count('PREFIX=""') == 1
        text = text.replace(default_path, f"PATH={stubs}:/usr/bin:/bin:/usr/sbin:/sbin")
        text = text.replace('PREFIX=""', f'PREFIX="{self.prefix}"')
        self.script = tmp_path / "install_ops_access.sh"
        self.script.write_text(text)

    def run(self, **env):
        if self.calls.exists():
            self.calls.unlink()
        full = {"PATH": "/usr/bin:/bin", "HOME": str(self.tmp), "CALLS": str(self.calls), "STATE": str(self.state),
                **env}
        return subprocess.run(["bash", str(self.script)], env=full, capture_output=True, text=True, timeout=120)

    def calls_text(self):
        return self.calls.read_text() if self.calls.exists() else ""

    def snapshot(self):
        snap = {}
        for base in (self.prefix, self.state):
            for path in sorted(base.rglob("*")):
                rel = str(path.relative_to(self.tmp))
                mode = stat.S_IMODE(path.lstat().st_mode)
                digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
                snap[rel] = (mode, digest)
        return snap


@pytest.fixture(scope="module")
def stubs(tmp_path_factory):
    directory = tmp_path_factory.mktemp("install-stubs")
    for name, body in STUBS.items():
        _write_exec(directory / name, body)
    return directory


@pytest.fixture
def server(tmp_path, stubs):
    if not shutil.which("ssh-keygen"):
        pytest.skip("ssh-keygen not installed")
    return Server(tmp_path, stubs)


def test_first_run_installs_everything(server):
    result = server.run()
    out = result.stdout
    assert result.returncode == 0, out + result.stderr
    assert out.strip().endswith("SETUP OK: all 15 checks PASS")
    p = server.prefix
    ops = p / "usr/local/sbin/nexus-ops"
    assert ops.read_bytes() == (REPO / "ops/deploy/nexus-ops").read_bytes()
    assert stat.S_IMODE(ops.stat().st_mode) == 0o755
    root_keys = (p / "root/.ssh/authorized_keys").read_text().splitlines()
    assert root_keys == [f'restrict,command="/usr/local/sbin/nexus-ops" {server.ops_key}']
    nexus_keys = (p / "home/nexus/.ssh/authorized_keys").read_text().splitlines()
    assert nexus_keys == [f'command="/usr/bin/rrsync -ro /home/nexus/backups",restrict {server.backup_key}']
    for path in (p / "root/.ssh/authorized_keys", p / "home/nexus/.ssh/authorized_keys", p / "var/log/nexus-ops.log"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path
    assert stat.S_IMODE((p / "home/nexus/.ssh").stat().st_mode) == 0o700
    assert (p / "home/nexus/reports").is_dir() and (p / "home/nexus/ops").is_dir()
    for unit in UNITS:
        assert (p / "etc/systemd/system" / unit).read_bytes() == (REPO / "ops/deploy/systemd" / unit).read_bytes()
    assert (server.state / "passwd").read_text().strip().endswith(":/bin/bash")
    assert (server.state / "db_nexus_restoretest").read_text().strip() == "nexus"
    calls = server.calls_text()
    assert calls.count("systemctl daemon-reload") == 1
    for timer in TIMERS:
        assert f"systemctl enable --now {timer}" in calls
    assert "createdb --owner=nexus nexus_restoretest" in calls and "usermod -s /bin/bash nexus" in calls
    assert all(f"{p}/etc/systemd/system/{u}" in calls for u in UNITS)  # every unit verified
    assert "su nexus" in calls  # nexus-owned files written as nexus
    for words in ("PASS  nexus-ops: /usr/local/sbin/nexus-ops (installed)", "PASS  nexus shell: /bin/bash (changed from /usr/sbin/nologin)",
                  "PASS  restore database: nexus_restoretest owned by nexus (created)",
                  "PASS  tailscale ssh: off", "PASS  root key login: sshd PermitRootLogin yes",
                  "server host key (ed25519): SHA256:"):
        assert words in out, words


def test_second_run_changes_nothing(server):
    assert server.run().returncode == 0
    before = server.snapshot()
    result = server.run()
    assert result.returncode == 0, result.stdout
    assert server.snapshot() == before
    calls = server.calls_text()
    for action in ("daemon-reload", "enable --now", "usermod", "createdb"):
        assert action not in calls, action
    lines = [l for l in result.stdout.splitlines() if l.startswith(("PASS", "FAIL"))]
    assert len(lines) == 15 and all(l.startswith("PASS") for l in lines)
    assert not any(w in result.stdout for w in ("(installed)", "(created", "(changed", "(replaced)", "enabled now"))


def test_an_existing_line_for_the_same_key_is_replaced_and_other_keys_kept(server):
    ssh = server.prefix / "root/.ssh"
    ssh.mkdir(parents=True)
    other = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOtherKeyOtherKeyOtherKeyOtherKeyOther operator-laptop"
    (ssh / "authorized_keys").write_text(f"{other}\n{server.ops_key}\n")  # the ops key without restrictions
    result = server.run()
    assert "ops key: /root/.ssh/authorized_keys, forced command nexus-ops (replaced)" in result.stdout
    lines = (ssh / "authorized_keys").read_text().splitlines()
    assert lines == [other, f'restrict,command="/usr/local/sbin/nexus-ops" {server.ops_key}']


@pytest.mark.parametrize("env, words", [
    ({"FAKE_TS_SSH": "true"}, "FAIL  tailscale ssh: Tailscale SSH is ON"),
    ({"FAKE_PRL": "no"}, "FAIL  root key login: sshd PermitRootLogin is 'no'"),
    ({"FAKE_VERIFY_RC": "1"}, "FAIL  units: systemd-analyze verify: nexus-backup.service: bad setting"),
])
def test_failures_are_reported_and_the_exit_code_is_1(server, env, words):
    result = server.run(**env)
    assert result.returncode == 1
    assert words in result.stdout
    assert "SETUP INCOMPLETE: 1 of 15 checks FAIL" in result.stdout


def test_a_malformed_key_file_is_a_fail_not_an_install(server):
    key_file = server.prefix / "home/nexus/nexus/ops/deploy/keys/mac_ops_ed25519.pub"
    key_file.write_text('ssh-ed25519 AAAA" command="/bin/sh\n')
    result = server.run()
    assert result.returncode == 1
    assert "FAIL  ops key: ops/deploy/keys/mac_ops_ed25519.pub missing or not one ssh-ed25519 line" in result.stdout
    assert not (server.prefix / "root/.ssh/authorized_keys").exists()


def test_refuses_unless_root(server):
    result = server.run(FAKE_UID="1000")
    assert result.returncode == 1 and "run this as root" in result.stderr
    assert not (server.prefix / "usr/local/sbin/nexus-ops").exists()


def test_installer_passes_bash_n():
    assert subprocess.run(["bash", "-n", str(REPO / "ops/deploy/install_ops_access.sh")]).returncode == 0
