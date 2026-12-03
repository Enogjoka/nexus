#!/bin/bash
# NEXUS one-time ops setup (Task A). Run ONCE, as root, on the server:
#
#   su -s /bin/bash - nexus -c "cd ~/nexus && git pull --ff-only" && bash /home/nexus/nexus/ops/deploy/install_ops_access.sh
#
# (docs/ops/OPERATOR-SETUP.md). Idempotent: a second run changes nothing and
# reports every item as unchanged. It:
#   1. installs ops/deploy/nexus-ops as /usr/local/sbin/nexus-ops (root:root 755)
#   2. puts the iMac's ops key in /root/.ssh/authorized_keys as
#      restrict,command="/usr/local/sbin/nexus-ops"
#   3. gives nexus a bash login shell (P1b: sshd runs forced commands through it)
#   4. puts the iMac's backup key in /home/nexus/.ssh/authorized_keys, limited
#      to rrsync -ro /home/nexus/backups (P1b design)
#   5. creates the nexus_restoretest database owned by nexus (as postgres)
#   6. creates /home/nexus/reports and /home/nexus/ops
#   7. installs, verifies and enables the backup, restore-test and evening-report timers
#   8. checks that Tailscale SSH does not intercept port 22
# and prints one PASS or FAIL line per item.
#
# Files the nexus user owns are written as nexus (su), never by root, so a
# symlink planted in /home/nexus cannot redirect a root write.

set -u
set -o pipefail
umask 077

# ---- fixed configuration (the tests rewrite only this block) ---------------
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
PREFIX=""
# ---- end of configuration ---------------------------------------------------
export PATH

REPO="$PREFIX/home/nexus/nexus"
OPS_SRC="$REPO/ops/deploy/nexus-ops"
OPS_DST="$PREFIX/usr/local/sbin/nexus-ops"
OPS_LOG="$PREFIX/var/log/nexus-ops.log"
OPS_KEY="$REPO/ops/deploy/keys/mac_ops_ed25519.pub"
BACKUP_KEY="$REPO/ops/deploy/keys/mac_backup_ed25519.pub"
ROOT_SSH="$PREFIX/root/.ssh"
NEXUS_SSH="$PREFIX/home/nexus/.ssh"
RRSYNC=/usr/bin/rrsync
SYSTEMD_DIR="$PREFIX/etc/systemd/system"
UNIT_SRC="$REPO/ops/deploy/systemd"
UNITS=(nexus-backup.service nexus-backup.timer nexus-restore-test.service nexus-restore-test.timer
       nexus-evening-report.service nexus-evening-report.timer)
TIMERS=(nexus-backup.timer nexus-restore-test.timer nexus-evening-report.timer)
TAILNET_IP=100.73.239.74
KEY_RE='^ssh-ed25519 [A-Za-z0-9+/]+={0,2}( [A-Za-z0-9@._-]+)?$'

RESULTS=()
FAILS=0
pass() { RESULTS+=("PASS  $1: $2"); }
fail() { RESULTS+=("FAIL  $1: $2"); FAILS=$((FAILS + 1)); }

as_nexus() { su -s /bin/bash nexus -c "$1"; }

# Append LINE to FILE unless it is already there verbatim; drop any older line
# carrying the same key blob first. Prints installed, replaced or unchanged.
ensure_key_line() {
    local file=$1 line=$2 blob=$3 tmp
    umask 077
    [ -f "$file" ] || : > "$file"
    if grep -qxF -- "$line" "$file"; then
        chmod 600 "$file"
        echo unchanged
        return 0
    fi
    tmp=$(mktemp "$file.XXXXXX") || return 1
    local was=installed
    grep -qF -- "$blob" "$file" && was=replaced
    grep -vF -- "$blob" "$file" > "$tmp" || true
    printf '%s\n' "$line" >> "$tmp"
    chmod 600 "$tmp"
    mv -f "$tmp" "$file"
    echo "$was"
}

read_key() {  # one validated ssh-ed25519 public key line, or nothing
    local file=$1 key
    [ -f "$file" ] || return 1
    key=$(head -n 1 "$file" | tr -d '\r')
    [[ $key =~ $KEY_RE ]] || return 1
    printf '%s' "$key"
}

install_file() {  # src dst mode -> installed | unchanged
    local src=$1 dst=$2 mode=$3 tmp
    if [ -f "$dst" ] && cmp -s "$src" "$dst"; then
        echo unchanged
        return 0
    fi
    mkdir -p "$(dirname "$dst")"
    tmp=$(mktemp "$dst.XXXXXX") || return 1
    cat "$src" > "$tmp" && chown root:root "$tmp" && chmod "$mode" "$tmp" && mv -f "$tmp" "$dst" || return 1
    echo installed
}

# ---------------------------------------------------------------------------

[ "$(id -u)" -eq 0 ] || { echo "run this as root" >&2; exit 1; }
[ -f "$OPS_SRC" ] || { echo "$OPS_SRC not found: pull the repository first" >&2; exit 1; }

echo "NEXUS ops setup ($(date '+%Y-%m-%d %H:%M %Z'))"

# 1. nexus-ops
if out=$(install_file "$OPS_SRC" "$OPS_DST" 755); then
    pass "nexus-ops" "/usr/local/sbin/nexus-ops ($out)"
else
    fail "nexus-ops" "could not install /usr/local/sbin/nexus-ops"
fi
if [ -f "$OPS_LOG" ]; then
    pass "ops log" "/var/log/nexus-ops.log (unchanged)"
else
    mkdir -p "$(dirname "$OPS_LOG")" && : > "$OPS_LOG" && chmod 600 "$OPS_LOG" && chown root:root "$OPS_LOG" \
        && pass "ops log" "/var/log/nexus-ops.log (created)" || fail "ops log" "could not create /var/log/nexus-ops.log"
fi

# 2. root's ops key
if key=$(read_key "$OPS_KEY"); then
    mkdir -p "$ROOT_SSH" && chmod 700 "$ROOT_SSH"
    blob=$(echo "$key" | cut -d' ' -f2)
    if out=$(ensure_key_line "$ROOT_SSH/authorized_keys" "restrict,command=\"/usr/local/sbin/nexus-ops\" $key" "$blob"); then
        pass "ops key" "/root/.ssh/authorized_keys, forced command nexus-ops ($out)"
    else
        fail "ops key" "could not write /root/.ssh/authorized_keys"
    fi
else
    fail "ops key" "ops/deploy/keys/mac_ops_ed25519.pub missing or not one ssh-ed25519 line"
fi
prl=$(sshd -T 2>/dev/null | awk '$1 == "permitrootlogin" {print $2}')
case $prl in
    yes | prohibit-password | without-password) pass "root key login" "sshd PermitRootLogin $prl" ;;
    *) fail "root key login" "sshd PermitRootLogin is '${prl:-unknown}': set it to prohibit-password and reload ssh" ;;
esac

# 3. nexus login shell
shell=$(getent passwd nexus | cut -d: -f7)
if [ "$shell" = /bin/bash ]; then
    pass "nexus shell" "/bin/bash (unchanged)"
elif usermod -s /bin/bash nexus; then
    pass "nexus shell" "/bin/bash (changed from ${shell:-unknown})"
else
    fail "nexus shell" "usermod -s /bin/bash nexus failed"
fi

# 4. the iMac's backup key, read-only rsync of the backups
if [ -x "$PREFIX$RRSYNC" ] && command -v python3 > /dev/null; then
    pass "rrsync" "$RRSYNC present (rsync package), python3 present"
else
    fail "rrsync" "$RRSYNC or python3 missing: apt install rsync python3"
fi
if key=$(read_key "$BACKUP_KEY"); then
    blob=$(echo "$key" | cut -d' ' -f2)
    line="command=\"$RRSYNC -ro /home/nexus/backups\",restrict $key"
    if out=$(as_nexus "$(declare -f ensure_key_line); umask 077; mkdir -p '$NEXUS_SSH'; chmod 700 '$NEXUS_SSH';
            ensure_key_line '$NEXUS_SSH/authorized_keys' '$line' '$blob'"); then
        pass "backup key" "/home/nexus/.ssh/authorized_keys, rrsync -ro /home/nexus/backups ($out)"
    else
        fail "backup key" "could not write /home/nexus/.ssh/authorized_keys"
    fi
else
    fail "backup key" "ops/deploy/keys/mac_backup_ed25519.pub missing or not one ssh-ed25519 line"
fi

# 5. the restore-test scratch database (P1b option B)
exists=$(su postgres -c "psql -XAtc \"SELECT 1 FROM pg_database WHERE datname = 'nexus_restoretest'\"" 2>/dev/null)
if [ "$exists" = 1 ]; then
    created=unchanged
elif su postgres -c "createdb --owner=nexus nexus_restoretest" 2>/dev/null; then
    created=created
else
    created=failed
fi
owner=$(su postgres -c "psql -XAtc \"SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = 'nexus_restoretest'\"" 2>/dev/null)
if [ "$created" != failed ] && [ "$owner" = nexus ]; then
    pass "restore database" "nexus_restoretest owned by nexus ($created)"
else
    fail "restore database" "nexus_restoretest missing or not owned by nexus (owner '${owner:-none}')"
fi

# 6. directories the jobs write into
if out=$(as_nexus "for d in '$PREFIX/home/nexus/reports' '$PREFIX/home/nexus/ops'; do
            if [ -d \"\$d\" ]; then echo -n \"\${d##*/} unchanged, \"; else mkdir -m 750 \"\$d\" && echo -n \"\${d##*/} created, \"; fi; done"); then
    pass "directories" "/home/nexus/reports, /home/nexus/ops (${out%, })"
else
    fail "directories" "could not create /home/nexus/reports or /home/nexus/ops"
fi

# 7. units and timers
changed=0
for unit in "${UNITS[@]}"; do
    if out=$(install_file "$UNIT_SRC/$unit" "$SYSTEMD_DIR/$unit" 644); then
        [ "$out" = installed ] && changed=1
    else
        fail "unit $unit" "could not install"
    fi
done
[ $changed -eq 1 ] && systemctl daemon-reload
unit_paths=()
for unit in "${UNITS[@]}"; do unit_paths+=("$SYSTEMD_DIR/$unit"); done
verify_out=$(systemd-analyze verify "${unit_paths[@]}" 2>&1)
if [ $? -eq 0 ]; then
    pass "units" "${#UNITS[@]} units verified ($([ $changed -eq 1 ] && echo installed || echo unchanged))"
else
    fail "units" "systemd-analyze verify: $(echo "$verify_out" | head -n 3 | tr '\n' ' ')"
fi
for timer in "${TIMERS[@]}"; do
    if [ "$(systemctl is-enabled "$timer" 2>/dev/null)" = enabled ] && [ "$(systemctl is-active "$timer" 2>/dev/null)" = active ]; then
        pass "$timer" "enabled and active (unchanged)"
    elif systemctl enable --now "$timer" > /dev/null 2>&1; then
        pass "$timer" "enabled and active (enabled now)"
    else
        fail "$timer" "systemctl enable --now failed"
    fi
done

# 8. Tailscale SSH must not intercept port 22 on the tailnet address
if ! command -v tailscale > /dev/null; then
    fail "tailscale ssh" "tailscale not found; the iMac reaches this server through $TAILNET_IP"
elif tailscale debug prefs 2>/dev/null | grep -Eq '"RunSSH": *true'; then
    fail "tailscale ssh" "Tailscale SSH is ON: it takes port 22 on $TAILNET_IP and ignores authorized_keys. Fix: tailscale set --ssh=false, then run this script again"
else
    pass "tailscale ssh" "off: port 22 on $TAILNET_IP is OpenSSH"
fi
if ss -ltnH 2>/dev/null | awk '{print $4}' | grep -Eq '(^|:)22$'; then
    pass "sshd" "listening on port 22"
else
    fail "sshd" "nothing listens on port 22"
fi

echo
printf '%s\n' "${RESULTS[@]}"
fingerprint=$(ssh-keygen -lf "$PREFIX/etc/ssh/ssh_host_ed25519_key.pub" 2>/dev/null | cut -d' ' -f2)
echo
echo "server host key (ed25519): ${fingerprint:-unknown}"
if [ $FAILS -eq 0 ]; then
    echo "SETUP OK: all ${#RESULTS[@]} checks PASS"
    exit 0
fi
echo "SETUP INCOMPLETE: $FAILS of ${#RESULTS[@]} checks FAIL (fix them and run this line again)"
exit 1
