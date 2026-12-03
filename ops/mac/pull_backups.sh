#!/bin/bash
# NEXUS off-server copy (Task P1b) — runs on the iMac, daily at 08:00 via
# launchd (com.nexus.pullbackups.plist). Installed by docs/ops/RUNBOOK-P1B.md
# to ~/nexus_evidence/bin/pull_backups.sh (launchd agents may not read ~/Desktop).
#
# Pulls the server's dumps over Tailscale with a dedicated key. The server
# accepts that key only for `rrsync -ro /home/nexus/backups`, so the remote
# path is the restricted root ("./"), never an absolute path.
# Keeps the newest 30 dumps here, appends to pull.log, and on success pings
# HC_PING_OFFSITE read from ~/.nexus_backup.env (mode 600, never in the repo).
# The ping URL is never printed or logged.
#
# Written for Apple's rsync 2.6.9 (protocol 29): no flags newer than that.

set -u
set -o pipefail

REMOTE="nexus@100.73.239.74"
KEY="$HOME/.ssh/nexus_backup_ed25519"
DEST="$HOME/nexus_evidence/backups"
LOG="$DEST/pull.log"
ENV_FILE="$HOME/.nexus_backup.env"
KEEP=30
DUMP_RE='^nexus_[0-9]{4}-[0-9]{2}-[0-9]{2}[.]dump$'

umask 077
mkdir -p "$DEST" || exit 1
chmod 700 "$DEST"

log() {
    printf '%s %s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$*" >> "$LOG"
}

fail() {
    log "FAIL: $*"
    exit 1
}

read_ping_url() {
    # Parsed, never sourced: the file is data, not a script.
    [ -f "$ENV_FILE" ] || return 1
    local mode
    mode=$(stat -f '%Lp' "$ENV_FILE") || return 1
    if [ "$mode" != "600" ]; then
        log "WARN: $ENV_FILE has mode $mode, expected 600; not reading it"
        return 1
    fi
    grep -E '^HC_PING_OFFSITE=' "$ENV_FILE" | tail -n 1 | cut -d= -f2-
}

log "start: pulling from $REMOTE"
[ -f "$KEY" ] || fail "key $KEY not found"

SSH_CMD="ssh -i $KEY -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=15"

# --include/--exclude keep the copy to the dumps and the restore-test result;
# the server's partial files (.nexus_...partial) are never fetched.
if ! rsync -rt --chmod=Fu=rw,Fgo=,Du=rwx,Dgo= --timeout=300 \
        --include='nexus_*.dump' --include='LAST_RESTORE_TEST' --exclude='*' \
        -e "$SSH_CMD" "$REMOTE:./" "$DEST/" >> "$LOG" 2>&1; then
    fail "rsync exited non-zero (see the lines above)"
fi

# Local retention: the newest $KEEP dumps by name (the date is in the name).
# Only exact-pattern names are ever candidates.
removed=0
while IFS= read -r name; do
    [ -n "$name" ] || continue
    rm -f -- "$DEST/$name" && removed=$((removed + 1))
done < <(ls -1 "$DEST" | grep -E "$DUMP_RE" | sort -r | tail -n +$((KEEP + 1)))

count=$(ls -1 "$DEST" | grep -cE "$DUMP_RE")
newest=$(ls -1 "$DEST" | grep -E "$DUMP_RE" | sort -r | head -n 1)
log "OK: $count dumps held (newest ${newest:-none}), $removed removed by retention"

url=$(read_ping_url) || url=""
if [ -z "$url" ]; then
    log "INFO: HC_PING_OFFSITE not set; no Healthchecks ping"
    exit 0
fi
if curl -fsS -m 10 --retry 3 -o /dev/null "$url" > /dev/null 2>&1; then
    log "ping: success ping sent"
else
    log "WARN: success ping not delivered; the check will alert"
fi
exit 0
