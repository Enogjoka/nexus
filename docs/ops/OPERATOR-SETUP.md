# NEXUS: the one server line

You type one line on the server, once. After that, every server job runs from the iMac
through the `nexus` command (status, logs, deploy, backups, restore test, report), and you
never type server commands again.

Before you start: P1b and Task A are merged into main on GitHub.

## Where to type it

Log in to the server as root, the way you do today. The prompt reads `root@ubuntu`.

## The line

```
su -s /bin/bash - nexus -c "cd ~/nexus && git pull --ff-only" && bash /home/nexus/nexus/ops/deploy/install_ops_access.sh
```

Type it as one line and press Enter. It takes under a minute. It does two things:

1. As the nexus user, it pulls the newest code into `/home/nexus/nexus`.
2. As root, it runs the setup script, which:
   - installs the restricted remote control `/usr/local/sbin/nexus-ops`;
   - lets the iMac's two keys in (one runs only nexus-ops, the other only reads the backups);
   - creates the restore-test database;
   - installs the backup, restore-test and evening-report timers;
   - checks that Tailscale does not take over SSH.

Running it a second time is safe and changes nothing.

## What it prints when it works

First the git pull lines (`Updating ...`, `Fast-forward`, a list of files). Then:

```
NEXUS ops setup (2026-12-04 10:00 CET)

PASS  nexus-ops: /usr/local/sbin/nexus-ops (installed)
PASS  ops log: /var/log/nexus-ops.log (created)
PASS  ops key: /root/.ssh/authorized_keys, forced command nexus-ops (installed)
PASS  root key login: sshd PermitRootLogin yes
PASS  nexus shell: /bin/bash (changed from /usr/sbin/nologin)
PASS  rrsync: /usr/bin/rrsync present (rsync package), python3 present
PASS  backup key: /home/nexus/.ssh/authorized_keys, rrsync -ro /home/nexus/backups (installed)
PASS  restore database: nexus_restoretest owned by nexus (created)
PASS  directories: /home/nexus/reports, /home/nexus/ops (reports created, ops created)
PASS  units: 6 units verified (installed)
PASS  nexus-backup.timer: enabled and active (enabled now)
PASS  nexus-restore-test.timer: enabled and active (enabled now)
PASS  nexus-evening-report.timer: enabled and active (enabled now)
PASS  tailscale ssh: off: port 22 on 100.73.239.74 is OpenSSH
PASS  sshd: listening on port 22

server host key (ed25519): SHA256:(43 characters)
SETUP OK: all 15 checks PASS
```

The last line, `SETUP OK: all 15 checks PASS`, is the proof that it worked. Some details in
brackets can differ, for example `(unchanged)` or `(changed from /bin/sh)`. Only PASS or FAIL
matters.

Then tell the builder "setup done" and paste the whole output, including the
`server host key` line. The builder compares that fingerprint with the one the iMac sees on
its first connection.

## If a line says FAIL

The line says what is wrong and how to fix it. The most likely one:

- `FAIL  tailscale ssh: Tailscale SSH is ON ...`: type `tailscale set --ssh=false`, then the
  same one line again.

For any other FAIL, paste the whole output to the builder and type nothing else.

## Why `su -s /bin/bash`

The nexus user was created without a login shell, so a plain `su - nexus` refuses to run
anything. `-s /bin/bash` runs this one command with bash anyway. The setup script then gives
nexus a bash shell for good, because the iMac's backup copy needs it.
