# Published package diffs

`pacdelta-diffs.sh` writes a package diff (`pacdelta diff`, format 2) for
every version of every repository in a store, each against the version before
it:

    /srv/www/diffs/<YYYY-MM-DD>/<YYYYMMDD-HHMMSS>.<repo>.x86_64.db.diff.json.zst

The day and time are the version's (upstream Last-Modified, UTC, to the
second), and so is the file's modification time. Files written before
2026-12-21 are named to the minute (`<YYYYMMDD-HHMM>`); they are kept and still
count as written. Names went to the second after two `extra` versions landed in
the same minute (2026-12-20 22:09:07 and 22:09:58 UTC): the second one's diff
was skipped as already written, which broke the chain of diffs. A name taken by
a diff of another version is now an error ("name clash, not written"), and it
fails the update. On delta.archpkg.org they are at
<https://delta.archpkg.org/diffs/>. The script runs after each update
(`ExecStartPost` in the `diffs.conf` drop-in) over the last two days, so it
writes the new versions and skips the files that exist.

Install (as root):

    install -d -m 755 /opt/pacdelta/tools/diffs
    install -m 755 pacdelta-diffs.sh /opt/pacdelta/tools/diffs/
    install -d -o pacdelta -g pacdelta -m 755 /srv/www/diffs
    install -D -m 644 diffs.conf /etc/systemd/system/pacdelta-update.service.d/diffs.conf
    systemctl daemon-reload

Backfill (a few seconds per day of `extra`):

    install -d -o pacdelta -g pacdelta /var/cache/pacdelta-diffs
    runuser -u pacdelta -- nice /opt/pacdelta/tools/diffs/pacdelta-diffs.sh 2026-01-01

Serve `/diffs/` with a listing; see `packaging/caddy/Caddyfile.example`
(`root /diffs/* /srv/www`). The listing template includes the theme from
`/.index/`, so with it: `ln -s pacdelta/.index /srv/www/.index`.
`PACDELTA_STORE`, `PACDELTA_DIFFS`, `PACDELTA_DIFFS_CACHE` and `PACDELTA`
override the paths.
