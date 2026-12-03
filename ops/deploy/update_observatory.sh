#!/bin/bash
# Update the Observatory's read-only checkout from the trading checkout (Task P1b).
#
#   Run as root on the server:   bash /home/nexus/nexus/ops/deploy/update_observatory.sh
#
# Fast-forwards /home/observatory/nexus to the `main` of /home/nexus/nexus,
# gives the tree back to the observatory user, restarts nexus-observatory and
# prints the commit it now runs. REFUSES (exit 1, nothing changed) when the
# update is not a fast-forward, when the observatory checkout is not on main,
# or when it has local changes. Pull /home/nexus/nexus first: this copies
# whatever main is there, nothing newer.
#
# Both repositories belong to other users, so every git call names both as
# safe.directory (git refuses repositories owned by someone else otherwise).

set -euo pipefail

SRC=/home/nexus/nexus
DST=/home/observatory/nexus
OWNER=observatory
SERVICE=nexus-observatory.service

die() {
    echo "REFUSED: $*" >&2
    exit 1
}

g() {
    git -c safe.directory="$SRC" -c safe.directory="$DST" -C "$DST" "$@"
}

[ "$(id -u)" -eq 0 ] || die "run as root"
[ -d "$SRC/.git" ] || die "$SRC is not a git checkout"
[ -d "$DST/.git" ] || die "$DST is not a git checkout"

branch=$(g rev-parse --abbrev-ref HEAD)
[ "$branch" = "main" ] || die "$DST is on branch '$branch', not main"
[ -z "$(g status --porcelain --untracked-files=no)" ] || die "$DST has local changes; resolve them by hand"

before=$(g rev-parse HEAD)
g fetch --quiet "$SRC" main || die "could not fetch main from $SRC"
target=$(g rev-parse FETCH_HEAD)

if [ "$before" = "$target" ]; then
    echo "already up to date at $(g log -1 --format='%h %s' HEAD)"
else
    g merge-base --is-ancestor "$before" "$target" \
        || die "main in $SRC is not a fast-forward of $DST (at ${before:0:7}); nothing changed"
    g merge --ff-only --quiet "$target" || die "fast-forward merge failed; nothing changed"
fi

chown -R "$OWNER:$OWNER" "$DST"
systemctl restart "$SERVICE"
sleep 2
state=$(systemctl is-active "$SERVICE" || true)

echo "observatory checkout: ${before:0:7} -> $(g log -1 --format='%h %s' HEAD)"
echo "$SERVICE: $state"
[ "$state" = "active" ] || exit 1
