# Usage statistics

`stats.py` summarizes a pacdelta server's Caddy access log: per day and in
total, the clients (`pacdelta-client/*` user agents), index checks, patch
requests (served or missing, by how many versions behind the client was),
bucket updates (manifest and object fetches), history and raw downloads, and
the bytes of each, plus crawler and browser traffic. It is meant to tell
whether patches are worth computing (see `patch_versions` in
`pacdelta-server config`).

    sudo python3 stats.py [--days 7] [--json]
    sudo /opt/pacdelta/bin/python stats.py --store /srv/www/pacdelta

It runs with the system Python (3.13 or later) and needs root (or the caddy
user) to read the log. `--store` adds patch ages (how many versions behind
the client was); it reads the store's history with the pacdelta package, so
run it with the pacdelta venv's Python; `--log FILE` reads another log (default:
`/var/log/caddy/delta.archpkg.org.log` and its rotated files, gzipped or not).

A manifest fetch counts as a bucket update; `pacdelta get` also fetches one.

## Access log

In the server's Caddy site block, with client addresses truncated:

    log {
        output file /var/log/caddy/delta.archpkg.org.log {
            roll_size 100MiB
            roll_keep 30
            roll_keep_for 8760h
        }
        format filter {
            request>remote_ip ip_mask 24 48
            request>client_ip ip_mask 24 48
            request>headers>Cookie delete
            request>headers>Authorization delete
        }
    }

Clients are counted by (masked address, client version), so machines behind
one /24 or /48 count as one. The log file must be writable by the caddy user
(`caddy validate` run as root creates it owned by root).
