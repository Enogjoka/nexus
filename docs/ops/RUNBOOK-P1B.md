# RUNBOOK P1B: backups, restore test, off-server copy, outside alarm

What this sets up, once:

- a verified backup of database nexus every night at 00:30 Europe/Tirane, newest 14 kept on the server;
- a restore test on the first Sunday of every month at 03:00 Europe/Tirane;
- a copy of the backups on the iMac every morning at 08:00, newest 30 kept;
- Healthchecks.io emails when the desk goes silent or any of those jobs does not report.

Rules for this runbook:

- Each step names the prompt it runs at: `eris@Enos-iMac`, `root@ubuntu` or `nexus@ubuntu`.
- sudo is broken on the server. Become root the way you normally do. Commands that need the
  database superuser run from root with `su postgres -c "..."`. Become nexus with `su - nexus`
  (after step 2).
- Ping URLs are credentials. Paste them only into the files named below. Never into chat,
  Telegram, git or a screenshot.
- Do the steps in order. Each ends with the output that proves it worked. If you see anything
  else, stop and report the output.

The server is `100.73.239.74` on Tailscale. The repository on the iMac is `~/Desktop/nexus`.

---

## Step 1. Healthchecks.io: create the four checks

Prompt: eris@Enos-iMac (in a browser at https://healthchecks.io, logged in to your account)

1. Integrations: keep only Email, sent to your own address. Use "Send test notification" once
   and confirm the email arrives.
2. Create four checks with the Simple schedule:

| Check name | Period | Grace time | What it watches |
|---|---|---|---|
| nexus-desk | 5 minutes | 10 minutes | the backend: every agent alive and the database answering |
| nexus-backup | 1 day | 2 hours | the nightly backup at 00:30 Europe/Tirane |
| nexus-restore-test | 31 days | 2 days | the monthly restore test |
| nexus-offsite | 1 day | 1 day | the iMac copy at 08:00 |

3. Open each check and copy its ping URL (it starts with `https://hc-ping.com/`). You paste
   them in steps 4 and 14.

Proof: four checks listed, each showing "New" (never pinged).

---

## Step 2. Give the nexus user a login shell

Why: the nexus user was created with `adduser --system`, so its shell is `/usr/sbin/nologin`.
sshd runs the iMac's restricted rsync command through that shell, so the pull in step 13
cannot work until the shell is bash. nexus still has no password, and the only SSH key it will
accept is the read-only rsync key from step 12, so no one can log in as nexus over SSH.

Prompt: root@ubuntu

```
getent passwd nexus
usermod -s /bin/bash nexus
getent passwd nexus
passwd -S nexus
```

Proof: the second `getent` line ends in `:/bin/bash`. `passwd -S nexus` shows `nexus L`
(L = locked, no password).

---

## Step 3. Bring the server checkout up to date

P1b must already be merged to main on GitHub.

Prompt: root@ubuntu

```
su - nexus -c "git -C /home/nexus/nexus pull --ff-only"
su - nexus -c "git -C /home/nexus/nexus log -1 --oneline"
```

Proof: the log line is the P1b merge commit (or later). Nothing is restarted yet.

---

## Step 4. Add the three ping URLs to the server .env

Prompt: root@ubuntu

```
su - nexus
```

Prompt: nexus@ubuntu

```
nano /home/nexus/nexus/.env
```

Add three lines at the end, plain KEY=value (no quotes, no `export`, no spaces), with the
URLs from step 1:

```
HC_PING_DESK=PASTE-THE-nexus-desk-URL
HC_PING_BACKUP=PASTE-THE-nexus-backup-URL
HC_PING_RESTORE=PASTE-THE-nexus-restore-test-URL
```

Save (Ctrl-O, Enter, Ctrl-X), then:

```
chmod 600 /home/nexus/nexus/.env
cd /home/nexus/nexus && /home/nexus/venv/bin/python ops/deploy/preflight.py
exit
```

Proof: preflight prints this line and still ends in `PREFLIGHT PASSED`:

```
healthchecks keys    INFO  HC_PING_DESK SET, HC_PING_BACKUP SET, HC_PING_RESTORE SET
```

It never prints the URLs.

---

## Step 5. Create the scratch database for the restore test

The nexus role cannot create databases, and nothing grants it that right. Instead, the
superuser creates one scratch database owned by nexus, once. The monthly test restores into
it and empties it again afterwards. No extensions are needed: `migrations/` contains no
`CREATE EXTENSION`.

Prompt: root@ubuntu

```
su postgres -c "createdb --owner=nexus nexus_restoretest"
su postgres -c "psql -l"
```

Proof: the list has a row `nexus_restoretest | nexus | UTF8 ...` (the owner column says nexus).

---

## Step 6. Install the backup and restore-test timers

Prompt: root@ubuntu

```
cd /home/nexus/nexus/ops/deploy/systemd
cp nexus-backup.service nexus-backup.timer nexus-restore-test.service nexus-restore-test.timer /etc/systemd/system/
systemd-analyze verify /etc/systemd/system/nexus-backup.service /etc/systemd/system/nexus-restore-test.service
systemctl daemon-reload
systemctl enable --now nexus-backup.timer nexus-restore-test.timer
systemctl list-timers nexus-backup.timer nexus-restore-test.timer
```

Proof:

- `systemd-analyze verify` prints nothing.
- `list-timers` shows both timers. The server clock is UTC, so NEXT is shown in UTC.
  nexus-backup.timer: the next 23:30 UTC in winter (00:30 Europe/Tirane; 22:30 UTC in summer).
  nexus-restore-test.timer: Sun 2026-12-06 02:00 UTC (03:00 Europe/Tirane, the first Sunday
  of December).

---

## Step 7. Run the backup once by hand

Prompt: root@ubuntu

```
systemctl start nexus-backup.service
journalctl -u nexus-backup.service -n 20 --no-pager
ls -la /home/nexus/backups
```

Proof:

- The journal ends with these lines:
  - `backup: nexus_YYYY-MM-DD.dump written and verified (N tables with data, N bytes)`
  - `backup: retention keeps 14; removed 0: none`
  - `backup: success ping sent (HTTP 200)`
  - `backup: OK`
- `ls` shows the directory as `drwx------ nexus nexus` and the dump as `-rw------- nexus nexus`.
- On Healthchecks.io, nexus-backup turns green ("Up").

---

## Step 8. Run the restore test once by hand

This needs the dump from step 7.

Prompt: root@ubuntu

```
systemctl start nexus-restore-test.service
journalctl -u nexus-restore-test.service -n 20 --no-pager
cat /home/nexus/backups/LAST_RESTORE_TEST
```

Proof:

- `LAST_RESTORE_TEST` holds one line like:
  `2026-12-03T14:05:12+01:00 PASS dump=nexus_2026-12-03.dump candles=N/N state_vectors=N/N signals=N/N doctrines=N/N econ_events=N/N macro_observations=N/N`
  (restored/live for each table).
- The journal shows `restore test: success ping sent (HTTP 200)`.
- On Healthchecks.io, nexus-restore-test turns green.

If the line says FAIL, it gives the reason. Report it.

---

## Step 9. Restart the backend so the desk-alive ping starts

Prompt: root@ubuntu

```
systemctl restart nexus
journalctl -u nexus --since "5 min ago" --no-pager | grep -E "healthchecks|refusing"
```

Proof: the line `healthchecks: desk-alive ping on (every 300s while healthy)` appears and no
`refusing` line does. Within 5 minutes, nexus-desk turns green on Healthchecks.io.

The ping stops by itself when an agent dies or the database stops answering. Healthchecks.io
then emails you 10 minutes after the missed ping.

---

## Step 10. Prove the two maintenance scripts start by path

Prompt: root@ubuntu

```
su - nexus -c "cd /home/nexus/nexus && /home/nexus/venv/bin/python ops/maintenance/archive_test_residue.py"
su - nexus -c "cd /home/nexus/nexus && /home/nexus/venv/bin/python ops/maintenance/reembed.py --help"
```

Proof:

- The first prints `DRY RUN — nothing written.` and counts per table. It writes nothing.
- The second prints its usage text.
- Neither prints `ModuleNotFoundError`.

---

## Step 11. iMac: create the dedicated backup key

There is no passphrase, because launchd must use the key unattended. Step 12 limits what the
key can do.

Prompt: eris@Enos-iMac

```
ssh-keygen -t ed25519 -N "" -C "nexus-backup-pull" -f ~/.ssh/nexus_backup_ed25519
chmod 600 ~/.ssh/nexus_backup_ed25519
cat ~/.ssh/nexus_backup_ed25519.pub
```

Proof: one line that starts with `ssh-ed25519 AAAA` and ends with `nexus-backup-pull`. Copy
that whole line for step 12. It is the public half and safe to copy.

---

## Step 12. Server: accept that key for read-only rsync only

Prompt: root@ubuntu

```
ls -l /usr/bin/rrsync
command -v python3
install -d -m 700 -o nexus -g nexus /home/nexus/.ssh
printf '%s\n' 'command="/usr/bin/rrsync -ro /home/nexus/backups",restrict PASTE-THE-WHOLE-LINE-FROM-STEP-11' >> /home/nexus/.ssh/authorized_keys
chown nexus:nexus /home/nexus/.ssh/authorized_keys
chmod 600 /home/nexus/.ssh/authorized_keys
tail -n 1 /home/nexus/.ssh/authorized_keys
```

Replace `PASTE-THE-WHOLE-LINE-FROM-STEP-11` with the full `ssh-ed25519 AAAA... nexus-backup-pull`
line, keeping the single quotes around the whole thing.

Proof:

- `/usr/bin/rrsync` exists (it ships in the Ubuntu 24.04 rsync package) and `python3` is found.
- The last line of authorized_keys reads
  `command="/usr/bin/rrsync -ro /home/nexus/backups",restrict ssh-ed25519 AAAA... nexus-backup-pull`.

What the key can do: read files under `/home/nexus/backups`, and nothing else. It gets no
shell, no other path, no writing and no forwarding.

---

## Step 13. iMac: dry-run listing before the first real pull

The remote path is `./`, which means the restricted root `/home/nexus/backups`. rrsync roots
every path there.

Prompt: eris@Enos-iMac

```
mkdir -p ~/nexus_evidence/backups
chmod 700 ~/nexus_evidence ~/nexus_evidence/backups
rsync -rtv --dry-run -e "ssh -i $HOME/.ssh/nexus_backup_ed25519 -o IdentitiesOnly=yes" nexus@100.73.239.74:./ ~/nexus_evidence/backups/
ls -la ~/nexus_evidence/backups
```

The first time, ssh asks whether to trust the server's host key. Type `yes`. Later runs are
unattended.

Proof:

- rsync lists `nexus_YYYY-MM-DD.dump` and `LAST_RESTORE_TEST`, then the sent/received byte
  totals, and exits without error.
- `ls` still shows an empty directory, because a dry run writes nothing.

Then prove the key cannot write:

```
rsync -e "ssh -i $HOME/.ssh/nexus_backup_ed25519 -o IdentitiesOnly=yes" /etc/hosts nexus@100.73.239.74:./
```

Proof: it fails with an rrsync error about a read-only (sending not allowed) server, and
nothing is copied.

If either command answers with a Tailscale SSH message or asks for a browser login, Tailscale
SSH is intercepting port 22 and ignoring authorized_keys. Stop and report it.

---

## Step 14. iMac: the off-site ping URL file

Prompt: eris@Enos-iMac

```
printf '%s\n' 'HC_PING_OFFSITE=PASTE-THE-nexus-offsite-URL' > ~/.nexus_backup.env
chmod 600 ~/.nexus_backup.env
ls -l ~/.nexus_backup.env
```

Proof: `-rw-------` and your user as owner. The file stays outside the repository. The script
refuses to read it if the mode is not 600.

---

## Step 15. iMac: install the pull script and the launchd agent

launchd agents may not read `~/Desktop`, so the script is installed into `~/nexus_evidence/bin`.
The repository at `~/Desktop/nexus` must contain the merged P1b (main).

Prompt: eris@Enos-iMac

```
mkdir -p ~/nexus_evidence/bin
install -m 700 ~/Desktop/nexus/ops/mac/pull_backups.sh ~/nexus_evidence/bin/pull_backups.sh
cp ~/Desktop/nexus/ops/mac/com.nexus.pullbackups.plist ~/Library/LaunchAgents/
plutil -lint ~/Library/LaunchAgents/com.nexus.pullbackups.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.nexus.pullbackups.plist
launchctl print gui/$(id -u)/com.nexus.pullbackups | grep -E "state|Hour|Minute"
```

Proof: `plutil` prints `OK`. `launchctl print` shows the agent with the calendar interval
Hour 8, Minute 0.

The agent runs at 08:00. If the Mac is asleep then, it runs on wake.

---

## Step 16. iMac: run the pull once by hand, then once through launchd

Prompt: eris@Enos-iMac

```
~/nexus_evidence/bin/pull_backups.sh; echo "exit=$?"
tail -n 5 ~/nexus_evidence/backups/pull.log
ls -la ~/nexus_evidence/backups
launchctl kickstart gui/$(id -u)/com.nexus.pullbackups
tail -n 5 ~/nexus_evidence/backups/pull.log
```

Proof:

- `exit=0`.
- pull.log ends with these lines:
  - `OK: 1 dumps held (newest nexus_YYYY-MM-DD.dump), 0 removed by retention`
  - `ping: success ping sent`
- The dump and `LAST_RESTORE_TEST` are in the directory with `-rw-------`.
- After the kickstart, a second `start:` and `OK:` pair appears (give it a few seconds).
- On Healthchecks.io, nexus-offsite turns green.

---

## Step 17. Final check

On Healthchecks.io, all four checks are green: nexus-desk, nexus-backup, nexus-restore-test
and nexus-offsite.

Report back: the proof output of steps 2, 4, 5, 6, 7, 8, 9, 13 and 16, with every ping URL
removed.

---

## Later: updating the Observatory checkout

After a merge that the Observatory needs, pull `/home/nexus/nexus` first (step 3), then:

Prompt: root@ubuntu

```
bash /home/nexus/nexus/ops/deploy/update_observatory.sh
```

Proof: two lines:

- `observatory checkout: <old> -> <new> <subject>`
- `nexus-observatory.service: active`

The script refuses, and changes nothing, if the update is not a fast-forward, if the
Observatory checkout is not on main, or if it has local changes. In that case, report the
`REFUSED:` line.

## What runs when (for reference)

| Job | Where | When | Ping |
|---|---|---|---|
| desk-alive | server, inside nexus.service | every 5 minutes while healthy | HC_PING_DESK |
| backup | server, nexus-backup.timer | daily 00:30 Europe/Tirane | HC_PING_BACKUP (/fail on failure) |
| restore test | server, nexus-restore-test.timer | first Sunday 03:00 Europe/Tirane | HC_PING_RESTORE (/fail on failure) |
| off-site pull | iMac, com.nexus.pullbackups | daily 08:00 local, on wake if missed | HC_PING_OFFSITE |

Files: dumps and LAST_RESTORE_TEST in `/home/nexus/backups` (mode 700, files 600). The iMac copy
is in `~/nexus_evidence/backups` with `pull.log`.
