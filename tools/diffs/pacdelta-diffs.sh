#!/bin/sh
# Publish package diffs (`pacdelta diff`, format 2) of every repository in a
# pacdelta store, one file per version: DIR/<YYYY-MM-DD>/<YYYYMMDD-HHMM>.<repo>.x86_64.db.diff.json.zst
#
#   pacdelta-diffs.sh [SINCE [UNTIL]]
#
# SINCE defaults to two days ago (UTC), so the run after each update writes the
# new versions; files that exist are skipped. A backfill is one run with an old
# SINCE (e.g. 2026-01-01). Settings come from the environment:
set -u
STORE=${PACDELTA_STORE:-/srv/www/pacdelta}
DIR=${PACDELTA_DIFFS:-/srv/www/diffs}
CACHE=${PACDELTA_DIFFS_CACHE:-/var/cache/pacdelta-diffs}
PACDELTA=${PACDELTA:-/opt/pacdelta/bin/pacdelta}
SINCE=${1:-$(date -u -d '2 days ago' +%Y-%m-%d)}
UNTIL=${2:-}

status=0
for repo in $("$PACDELTA" repos --server "file://$STORE"); do
    # a failing repository does not stop the others
    out=$("$PACDELTA" diff "$repo" --server "file://$STORE" --cache "$CACHE" --dir "$DIR" \
        --since "$SINCE" ${UNTIL:+--until "$UNTIL"} 2>&1) || status=1
    printf '%s\n' "$out" | grep -v -e ' exists, skipped' -e '^$'
done
exit $status
