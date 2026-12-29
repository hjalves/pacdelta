# pacdelta

Fast, byte-exact updates of pacman sync databases (`core.db`, `extra.db`,
`multilib.db`, ...) over slow links, using only static file hosting. Only the
official x86_64 Arch Linux repositories are supported. The public server at
https://delta.archpkg.org publishes `core`, `extra`, `multilib`, the testing
repositories (`core-testing`, `extra-testing`, `multilib-testing`) and
`gnome-unstable` and `kde-unstable`.

- **`pacdelta-server`** fetches the official databases, splits them into
  content-addressed buckets and publishes them as static files.
  For recent versions it also publishes small binary patches to the current
  one.
- **`pacdelta`** (the client) applies a patch from its version when there is one;
  otherwise it downloads only the buckets it doesn't already have (it works
  out which ones it has by splitting its current local databases). It
  rebuilds the database and checks that it is byte-for-byte identical to the
  official file (SHA-256) before installing it. If anything doesn't match, it
  downloads the full database from a regular mirror instead.

Checking for updates downloads only `index.json`, a few hundred bytes.

## How it works

### Reproducing the official file

An official database is a gzip-compressed ustar archive with one
`<pkg>-<ver>-<rel>/` directory and one `desc` file per package, sorted
bytewise, padded to a 10240-byte record. All entries carry the owner of the
developer who last ran the repo update; that changes between updates, so the
owner fields are cleared in buckets and restored by the client.

The archive is rebuilt in memory and recompressed with GNU `gzip -6 -n`, which
reproduces the official files exactly (Python's zlib does not). The server
checks this for every snapshot before publishing it. A snapshot that can't be
reproduced is published whole in `raw/`, without a manifest, and clients use
the mirror. That is expected for empty databases (testing repositories are
sometimes empty); for anything else the server reports an error (see
[Server](#server)).

### Bucket layout

Daily, a few hundred of the ~15,000 packages in `extra` change. What a client
downloads is the total size of the buckets containing them, so the layout
decides the cost. Packages are grouped so that things that change together
share a bucket and stable packages don't share one with busy ones:

1. **By pkgbase.** Split packages from one PKGBUILD always change together
   (`firefox-i18n` has 103).
2. **Sorted by name, cut into chunks.** Related packages sit next to each
   other alphabetically (`python-*`, `haskell-*`, `perl-*`, `kf6-*`, ...) and
   tend to be rebuilt together. Cut points are content-defined (after a base
   whose hash is below a threshold, ~2 bases per chunk on average), so adding
   or removing a package only changes its own chunk.
3. **Cut where the name family changes** (the prefix before the first `-`),
   so a `python-*` rebuild doesn't drag in the neighbouring `pyside*`.
4. **Hot list.** pkgbases that changed on at least 2 different days in the
   last 4 weeks get a chunk of their own. The server learns the list from its
   own update history; it is published as a small file that clients cache.

The client needs nothing but the chunking parameters (in the manifest) and
the hot list to split its local database the same way.

Buckets are compressed with a zstd dictionary trained on `desc` files, which
the client downloads once and caches.

### Patches

For each of the last 12 versions of a database (`patch_versions`), the
server publishes a zstd patch (`--patch-from`, level 9) to the current
version, between the uncompressed archives with the owner fields cleared. A
client one version behind downloads ~6 KiB for `extra` in a single request, instead of a ~70 KiB
manifest plus a few dozen buckets. Patches are only kept to the current
version; a client without one (too old, or a version the server never saw)
falls back to the buckets.

### Published layout

    index.json                          small; what clients poll
    manifests/<id>.json.zst             per database snapshot
    objects/<dict>/<id[:2]>/<id>.zst    buckets, compressed with dictionary <dict>
    dicts/<id>.zdict                    zstd dictionaries
    hot/<id>.zst                        hot lists
    patches/<repo>/<from>-<to>.pdp      patches between versions (by SHA-256)
    history/<repo>.json                 months with versions of <repo>
    history/<repo>/<YYYY-MM>.json.zst   every version published that month
    raw/<repo>/<sha256>.db              versions that couldn't be split, whole

Everything except `index.json` and `history/` is immutable (patches are
deleted once their target is no longer current). Other files are only
deleted by `pacdelta-server gc`, together with the versions using them. IDs are truncated SHA-256 hashes
of the uncompressed content.

### Results

Replaying real history through the server and client (`tools/replay.py`,
`tools/replay_hourly.py`), for `core` + `extra` + `multilib`:

| client syncs (hourly data, Dec 1–4) | downloaded per day | requests per day | full databases |
|---|---|---|---|
| every hour | 669 KiB | 46 | 173 MiB |
| every 6 h | 329 KiB | 10 | 35 MiB |
| every 24 h | 297 KiB | 3 | 8.9 MiB |

All of these updates were done with patches. With buckets only, the same
clients downloaded 2135, 710 and 482 KiB/day in 965, 427 and 401 requests.
See [docs/findings.md](docs/findings.md) for the measurements behind the
design.

## Usage

Requires Python 3.14 (for `compression.zstd`), GNU gzip and curl.

### Server

Run periodically (e.g. every 10 minutes) and serve `OUT` with any static web
server, ideally with HTTP/2, so the client's parallel requests share one
connection:

    pacdelta-server update OUT

It keeps every version until told otherwise; to keep a year of history
(about 1.3 GB for the official repositories and their testing ones), run
weekly:

    pacdelta-server gc OUT --days 365

That deletes versions older than a year (except the one current a year ago,
so any time in the last year can still be rebuilt), the files only they use,
and their entries in the published history. `--keep N` keeps the last N
versions per repository instead.

`--repos core,extra,multilib,core-testing,...` publishes other repositories
(default: `core`, `extra` and `multilib`). Several `pacdelta-server`
commands can run at once on the same `OUT`: they wait for each other.

The first run trains the dictionary. Once there are a few weeks of history,
retrain the hot list now and then (e.g. weekly); this republishes the current
databases with the new layout:

    pacdelta-server train OUT --hot

A non-empty database that can't be rebuilt exactly (say, Arch changed how it
compresses them) is still published, whole, but `update` and `import` log an
`ERROR` and exit with status 3, so a failed systemd unit or cron mail tells
you. `pacdelta-server raw OUT` lists those versions and exits with status 3
while there are any (`--all` also lists empty databases).

`pacdelta-server config OUT` shows the layout settings; change them with
`--set key=value`. A Caddy site for serving the store (caching headers,
access log, keeping crawlers out) is in `packaging/caddy/Caddyfile.example`.
`pacdelta-server import OUT core.db extra.db ...` publishes
local files instead of fetching from a mirror.

### Client

(Before 0.5.0 the client was called `pacdelta-client`; that name still works
for now.)

    sudo pacdelta sync
    sudo pacman -Su

By default the client uses the public server at https://delta.archpkg.org;
use `--server URL` or set `PACDELTA_SERVER` for another one.
When it has to download a whole database, it says why; `-v` explains every
step (what is installed, what the mirror and the server have, which patch or
buckets were used).
`pacdelta check` only fetches `index.json` and reports which databases
are outdated (exit status 0 if any are).

The client takes pacman's database lock while it replaces the databases, and
sets their modification time to the official Last-Modified, so a later
`pacman -Sy` against a normal mirror doesn't download them again.

#### Following your mirror

The server follows a fast mirror, so it often has a newer database than the
mirror pacman downloads packages from. Installing that newer database would
make `pacman -Su` ask the mirror for packages it doesn't have yet (404). So
the client updates each database to the version on your mirror, not to the
server's latest:

- It asks your mirror for the database's Last-Modified (one HEAD request; the
  first server that answers, in pacman's order: `pacman-conf --repo REPO
  Server`, or `--mirror URL` with `$repo`/`$arch`). All Arch mirrors serve the
  official Last-Modified, which the server records for every version.
- If your database is at least as new, nothing happens (like pacman's
  If-Modified-Since): "up to date (the server is ahead of your mirror)".
- Otherwise it updates to the version the server recorded with that time:
  with a patch if that is the server's latest, from buckets if it is an older
  one. If the server never saw that version (the mirror is ahead of it, or it
  changed twice between two of the server's checks), the client downloads the
  database from the mirror.
- If no mirror answers, the database is left as is and the exit status is 1.

`--latest` restores the old behaviour: always the server's latest version.
`pacdelta check` applies the same rule.

Run as root, the client caches the dictionary and hot list in
`/var/cache/pacdelta`; as a normal user, in `~/.cache/pacdelta`. It also
reuses other copies of the databases it finds: checkupdates' temporary
databases (also those of the user who ran `sudo`) and `/var/lib/pacman/sync`
(`--seed DIR` to name others, `--no-seed` to turn this off). A copy is used
as is only if its checksum is the one the server publishes, otherwise only as
a starting point for patches and buckets; the result is always verified.

### Old versions

The server keeps the versions it published (the public server: the last ten
years; since 2026-11-05 for `core`, `extra` and `multilib`, since 2026-11-07
for the others, until those are a year old):

    pacdelta history extra --since 2026-11-30 --until 2026-12-01
    pacdelta get extra --at 2026-12-01            # -> extra-20261130-2234.db
    pacdelta get extra --at 2026-12-01T18:00 -o extra.db

`get` picks the last version published at or before the given time (UTC
unless the time has an offset), rebuilds it from buckets (reusing those of
the databases in `/var/lib/pacman/sync`, which it only reads), checks its
SHA-256 and sets the file's modification time to the official one. No root
needed.

### Package diffs

`pacdelta diff` writes which packages were added, removed and updated
between two versions of a repository database (JSON, zstd-compressed):

```json
{
  "format": 2, "repo": "extra", "arch": "x86_64",
  "from": {"time": "2026-12-04T11:51:10Z", "sha256": "d8036f1e…", "size": 9082870},
  "to":   {"time": "2026-12-11T10:01:35Z", "sha256": "60bcb2e2…", "size": 9114306},
  "summary": {"added": 21, "removed": 1, "updated": 1760,
              "bases": {"added": 20, "removed": 1, "updated": 1086}},
  "added":   {"cl-dbus": {"base": "cl-dbus", "version": "r110.g8bba6a0-1", "desc": "…", "depends": ["…"], …}},
  "removed": {"nginx-prometheus-exporter": {"base": "nginx-prometheus-exporter", "version": "1.5.3-1"}},
  "updated": {
    "dbc-parser-cpp": {
      "base": "dbc-parser-cpp", "from": "0.5.0-1", "to": "0.5.0-2",
      "changes": {"csize": {"from": 133508, "to": 99187}, "isize": {"from": 799774, "to": 247218},
                  "depends": {"added": ["glibc", "libgcc", "libstdc++"]}},
      "package": {"base": "dbc-parser-cpp", "version": "0.5.0-2", "sha256sum": "288dd400…", …}
    }
  }
}
```

Packages are keyed by name. Added and updated packages carry their full
`desc` metadata (`package`), without the PGP signature, so following the
diffs keeps every package's metadata complete. `changes` lists the metadata
that changed besides what changes on every build (version, file name,
checksum, build date): `from`/`to` for single values, `added`/`removed` for
lists such as `depends`, `provides` or `license`. An update with the same
version is a rebuild. The format is described in `src/pacdelta/diff.py`.

`--format 1` writes pub.archpkg.org's `.db.diff.json.zst` format
(archpkgdb-fetcher) instead, byte-for-byte what archpkgdb-fetcher writes for
the same two databases: keyed by `name-version`, an update being a removal
and an addition of the same name.

    pacdelta diff extra                                  # the latest version against the one before
    pacdelta diff extra --from 2026-12-11T23:16 --to 2026-12-12T00:18 -o extra.diff.json.zst
    pacdelta diff extra -o - | jq '.added | keys'        # uncompressed, to stdout
    pacdelta diff extra --since 2026-12-01 --dir diffs   # one file per version: diffs/<day>/<time>.extra.x86_64.db.diff.json.zst

delta.archpkg.org publishes these for every version of every repository since
2026-01-01, at <https://delta.archpkg.org/diffs/> (`tools/diffs`).

`--from` and `--to` pick the versions current at those times. Files are
named after the newer version's Last-Modified (UTC) and get it as their
modification time; existing ones are skipped unless `--force`. Only the
buckets the two versions don't share are downloaded (~150 KiB for two
consecutive `extra` versions, mostly their manifests). Run on the server,
`--server file:///srv/www/pacdelta` reads the store directly.

### With checkupdates

`pacdelta-checkupdates` is a drop-in replacement for `checkupdates` (from
pacman-contrib), with the same options and environment. It refreshes the
repositories the server publishes in checkupdates' temporary database with
pacdelta (`PACDELTA_REPOS="core extra"` to choose), then
runs `checkupdates --nosync` (or a normal sync, if other repositories are
configured; pacman then skips the databases pacdelta refreshed, as they are
not modified). If pacdelta fails, it runs plain `checkupdates`.

    pacdelta-checkupdates        # no root needed
    sudo pacdelta sync    # copies the databases just checked, no download
    sudo pacman -Su

## Development

    PYTHONPATH=src python3 -m unittest discover -b -v -s tests

Tools for tuning, using database snapshots from
https://archive.archlinux.org/repos/ (one directory per day with `core.db`,
`extra.db` and `multilib.db`):

- `tools/layout_research.py` compares bucket layout strategies on history
  (learn on older days, score on the last 14).
- `tools/replay.py` replays history through the real server and client and
  reports what a daily client actually downloads.
- `tools/replay_hourly.py` does the same with hourly snapshots (from
  https://pub.archpkg.org/archlinux-hourly/) for clients syncing at different
  intervals.

## Installing

Arch Linux: the `pacdelta` AUR package (see `packaging/aur/`).

## License

MIT, see [LICENSE](LICENSE).
